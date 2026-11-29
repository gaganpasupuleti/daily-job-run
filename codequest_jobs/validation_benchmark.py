#!/usr/bin/env python3
"""Bounded read-only validation benchmark for private catalog or local scraped JSON.

Both modes call the existing canonical audit/validator. JSON mode performs no
SQL access, no catalog changes, and keeps checkpoints/report files local.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
SCRAPER = REPO / "naukri_jobs_scraper"
for _entry in (str(SCRAPER), str(ROOT)):
    while _entry in sys.path:
        sys.path.remove(_entry)
    sys.path.insert(0, _entry)

import audit_job_ready as audit  # noqa: E402
from benchmark_isolation import (  # noqa: E402
    check_public_collection_isolation,
    check_validation_benchmark_environment,
)
from benchmark_reporting import is_rate_limit_error  # noqa: E402
from cost_calculator import estimate_queue_runtime, project_costs  # noqa: E402

DB_LIMITS = (25, 100, 200)
MAX_JSON_LIMIT = 1000
SUPPORTED_JSON_SOURCES = frozenset({"naukri", "indeed", "linkedin", "greenhouse"})
SOURCE_HOSTS = {"naukri": "naukri.com", "indeed": "indeed.com", "linkedin": "linkedin.com"}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bounded read-only lifecycle validation benchmark")
    parser.add_argument("--limit", type=int, required=True)
    parser.add_argument("--input-json", type=Path, help="Local full_scale_jobs_*.json; never contacts PostgreSQL")
    parser.add_argument("--source", default=None, help="Optional source filter")
    parser.add_argument("--counts-only", action="store_true", help="Only print aggregate counters")
    parser.add_argument("--pause-seconds", type=float, default=1.0, help="Delay between JSON probes")
    parser.add_argument("--with-cost-projection", action="store_true")
    parser.add_argument("--collection-seconds", type=float, default=0.0)
    return parser.parse_args(argv)


def _private_json_path(path: Path) -> Path:
    path = path.resolve()
    allowed = (REPO / "benchmark_local_reports").resolve()
    if path.parent != allowed or not path.name.startswith("full_scale_jobs_") or path.suffix != ".json":
        raise ValueError("JSON must be a full_scale_jobs_*.json file under benchmark_local_reports")
    if not path.is_file() or path.is_symlink():
        raise ValueError("Local JSON input is missing or unsafe")
    return path


def _key(row: dict) -> str:
    return hashlib.sha256(f"{row['source']}:{row['job_url']}".encode("utf-8")).hexdigest()


def _valid_provider_url(source: str, url: str) -> bool:
    if not url or len(url) > 4096:
        return False
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        expected = SOURCE_HOSTS.get(source)
        if not expected:  # Unsupported sources can be classified without a network request.
            return parsed.scheme == "https" and bool(host)
        return parsed.scheme == "https" and (host == expected or host.endswith("." + expected))
    except ValueError:
        return False


def load_json_rows(path: Path, source_filter: str | None = None) -> tuple[list[dict], str]:
    path = _private_json_path(path)
    content = path.read_bytes()
    if len(content) > 50_000_000:
        raise ValueError("JSON benchmark input exceeds 50 MB")
    payload = json.loads(content)
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        raise ValueError("Expected JSON object with jobs array")
    rows: dict[str, dict] = {}
    for entry in payload["jobs"]:
        if not isinstance(entry, dict):
            raise ValueError("Every job must be an object")
        source = str(entry.get("source") or "").strip().lower()
        url = str(entry.get("job_url") or "").strip()
        if not source or not _valid_provider_url(source, url):
            raise ValueError("Job contains invalid source or provider URL")
        if source_filter and source != source_filter.strip().lower():
            continue
        row = {
            "job_id": str(entry.get("job_id") or _key({"source": source, "job_url": url})),
            "source": source,
            "job_url": url,
            "apply_url": str(entry.get("apply_url") or ""),
            # This JSON never had a persisted catalog status.
            "link_status": None,
        }
        rows.setdefault(_key(row), row)
    # Round-robin across providers so a 25-job smoke test has source coverage.
    buckets: dict[str, list[dict]] = defaultdict(list)
    for row in rows.values():
        buckets[row["source"]].append(row)
    for bucket in buckets.values():
        bucket.sort(key=lambda row: (row["job_id"], row["job_url"]))
    ordered: list[dict] = []
    while any(buckets.values()):
        for source in sorted(buckets):
            if buckets[source]:
                ordered.append(buckets[source].pop(0))
    return ordered, hashlib.sha256(content).hexdigest()


def _checkpoint_path(path: Path, digest: str) -> Path:
    return path.parent / f"validation_checkpoint_{digest[:16]}.json"


def _write_atomic(path: Path, payload: dict) -> None:
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    temp_path.replace(path)


def run_local_json_benchmark(path: Path, *, limit: int, source_filter: str | None = None,
                             pause_seconds: float = 1.0, probe=None) -> dict:
    """Execute *only* missing probes, using canonical audit.audit_row by default."""
    check_public_collection_isolation()
    if limit < 1 or limit > MAX_JSON_LIMIT or pause_seconds < 0 or pause_seconds > 30:
        raise ValueError("JSON limit/pacing outside safe bounds")
    path = _private_json_path(path)
    rows, digest = load_json_rows(path, source_filter)
    selected = rows[:limit]
    checkpoint = _checkpoint_path(path, digest)
    stored: dict[str, dict] = {}
    if checkpoint.exists():
        old = json.loads(checkpoint.read_text(encoding="utf-8"))
        if old.get("input_sha256") != digest or not isinstance(old.get("results"), dict):
            raise ValueError("Checkpoint does not match input")
        stored = old["results"]
    validator = probe or audit.audit_row
    started = time.monotonic()
    new_checks = 0
    stopped = False
    # Count previously checked rows, but do not probe them again.
    for row in selected:
        key = _key(row)
        if key in stored:
            continue
        if new_checks and pause_seconds:
            time.sleep(pause_seconds)
        try:
            result = validator(row)
            if result.get("observation") not in (
                audit.CONFIRMED_ACTIVE, audit.CONFIRMED_EXPIRED, audit.INCONCLUSIVE, audit.UNSUPPORTED
            ):
                raise ValueError("Unknown validator observation")
        except Exception:
            # Do not leak provider URLs/exceptions into public logs.
            result = {"job_id": row["job_id"], "source": row["source"],
                      "persisted_status": None, "observation": audit.INCONCLUSIVE,
                      "reason": "probe_error", "provider": row["source"]}
        stored[key] = result
        new_checks += 1
        _write_atomic(checkpoint, {"input_sha256": digest, "results": stored})
        if is_rate_limit_error(str(result.get("reason") or "")):
            stopped = True
            break
    results = [stored[_key(row)] for row in selected if _key(row) in stored]
    counts = audit.summarize(results)
    elapsed = round(time.monotonic() - started, 2)
    summary = {
        **counts,
        "mode": "local_json",
        "total_unique_in_file": len(rows),
        "selected": len(selected),
        "new_checks_this_run": new_checks,
        "reused_from_checkpoint": len(results) - new_checks,
        "not_attempted": len(selected) - len(results),
        "elapsed_sec_this_run": elapsed,
        "rate_limited_stop": stopped,
        "checkpoint_name": checkpoint.name,
    }
    _write_atomic(path.parent / f"validation_summary_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.json", summary)
    return summary


def format_counts_line(summary: dict) -> str:
    return (
        "BENCH_VALIDATE pass "
        f"selected={summary.get('selected', summary.get('queued', 0))} "
        f"checked={summary['checked']} "
        f"active={summary[audit.CONFIRMED_ACTIVE]} "
        f"expired={summary[audit.CONFIRMED_EXPIRED]} "
        f"inconclusive={summary[audit.INCONCLUSIVE]} "
        f"unsupported={summary[audit.UNSUPPORTED]} "
        f"not_attempted={summary.get('not_attempted', 0)} "
        f"elapsed_sec={summary.get('elapsed_sec_this_run', summary.get('elapsed_sec'))}"
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.input_json:
        try:
            summary = run_local_json_benchmark(args.input_json, limit=args.limit,
                                                source_filter=args.source, pause_seconds=args.pause_seconds)
        except (ValueError, OSError, json.JSONDecodeError):
            print("BENCH_VALIDATE fail reason=invalid_or_unsafe_local_input")
            return 3
        print(format_counts_line(summary).replace("BENCH_VALIDATE pass", "BENCH_VALIDATE partial_rate_limited" if summary["rate_limited_stop"] else "BENCH_VALIDATE pass"))
        return 4 if summary["rate_limited_stop"] else 0

    if args.limit not in DB_LIMITS:
        print("BENCH_VALIDATE fail reason=invalid_db_limit")
        return 2
    try:
        check_validation_benchmark_environment()
    except ValueError:
        print("BENCH_VALIDATE fail reason=isolation_guard")
        return 3
    audit.load_env(audit.ENV)
    report_dir = (os.environ.get("BENCHMARK_LOCAL_REPORT_DIR") or os.environ.get("RUNNER_TEMP") or "").strip()
    summary, _report_path = audit.run_readonly_audit(
        limit=args.limit,
        source_filter=args.source,
        counts_only=True,
        report_dir=report_dir or None,
        write_repo_output=False,
    )
    print(format_counts_line(summary))
    for source, bucket in sorted((summary.get("results_by_source") or {}).items()):
        print(
            f"BENCH_VALIDATE_SOURCE source={source} "
            f"active={bucket.get(audit.CONFIRMED_ACTIVE, 0)} "
            f"expired={bucket.get(audit.CONFIRMED_EXPIRED, 0)} "
            f"inconclusive={bucket.get(audit.INCONCLUSIVE, 0)} "
            f"unsupported={bucket.get(audit.UNSUPPORTED, 0)}"
        )
    estimates = estimate_queue_runtime(summary["checked"], float(summary["elapsed_sec"]))
    print(f"BENCH_VALIDATE_ESTIMATE jobs=1000 seconds={estimates[1000]} jobs=5000 seconds={estimates[5000]}")
    if args.with_cost_projection and args.collection_seconds > 0:
        costs = project_costs(
            collection_seconds=args.collection_seconds,
            validation_seconds_by_limit={args.limit: float(summary["elapsed_sec"])},
        )
        out = Path(report_dir or ROOT / "output") / "jobready_cost_projection.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(costs, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
