#!/usr/bin/env python3
"""Insert catalog active rows into the JobReady student jobs table.

Only creates rows missing external_id jobs-server:{job_id}. Browse membership
(archive/reactivate) stays in sync_job_ready_ui.py.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import psycopg2
from dotenv import load_dotenv
from psycopg2.extras import RealDictCursor

ROOT = __import__("pathlib").Path(__file__).resolve().parent
load_dotenv(ROOT.parent / "naukri_jobs_scraper" / ".env")

from sync_job_ready_ui import (  # noqa: E402
    assert_application_write_target,
    format_target_identity,
)

EXTERNAL_PREFIX = "jobs-server:"
IMPORT_CONTRACT_VERSION = "jobready-catalog-import-v1"
SLUG_MAX = 180


def _catalog_url() -> str:
    url = (os.getenv("JOB_READY_DATABASE_URL") or "").strip()
    if not url:
        raise SystemExit("APPLY_REFUSED catalog target must be configured")
    return url


def _app_url() -> str:
    url = (os.getenv("JOB_READY_APP_DATABASE_URL") or "").strip()
    if not url:
        raise SystemExit("APPLY_REFUSED application target must be configured")
    return url


def database_identity(database_url: str) -> tuple[str, int, str]:
    raw = (database_url or "").strip()
    raw = raw.replace("postgresql+asyncpg://", "postgresql://", 1)
    raw = raw.replace("postgres://", "postgresql://", 1)
    parsed = urlparse(raw)
    database = (parsed.path or "").lstrip("/").split("?")[0]
    host = (parsed.hostname or "").lower()
    if not host or not database or "@" in host:
        raise ValueError("target identity is incomplete")
    return (host, parsed.port or 5432, database)


def _connect(url: str):
    try:
        return psycopg2.connect(url, connect_timeout=20)
    except Exception:
        raise SystemExit("CATALOG_IMPORT_FAILED") from None


def _slugify(text: str) -> str:
    text = (text or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-") or "job"


def build_slug(title: str, company: str | None, job_id: str) -> str:
    parts = [_slugify(title), _slugify(company or "company"), _slugify(job_id)]
    slug = "-".join(part for part in parts if part)
    if len(slug) <= SLUG_MAX:
        return slug
    suffix = _slugify(job_id)
    keep = SLUG_MAX - len(suffix) - 1
    slug = slug[:keep].rstrip("-") + "-" + suffix
    return slug[:SLUG_MAX]


def _json_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return [value.strip()] if value.strip() else []
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    return []


def _text_block(rows: list[str]) -> str | None:
    if not rows:
        return None
    return "\n".join(f"• {line}" for line in rows)


def build_description(row: dict[str, Any]) -> str:
    jd = (row.get("jd_clean") or row.get("jd_summary") or "").strip()
    if jd:
        return jd[:8000]
    title = (row.get("title") or "Role").strip()
    company = (row.get("company") or "Employer").strip()
    location = (row.get("location") or "India").strip()
    role_name = (row.get("actual_role_name") or row.get("role_family") or "Open role").strip()
    return (
        f"{title} at {company}. Location: {location}. "
        f"Role family: {role_name}. Open the employer listing for the full job description."
    )


def content_hash(row: dict[str, Any]) -> str:
    payload = "|".join(
        [
            IMPORT_CONTRACT_VERSION,
            row.get("job_id") or "",
            row.get("title") or "",
            row.get("company") or "",
            row.get("job_url") or "",
            (row.get("jd_clean") or row.get("jd_summary") or "")[:4000],
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_experience_years(text: str | None) -> tuple[int | None, int | None]:
    if not text:
        return None, None
    match = re.search(r"(\d+)\s*[-–to]+\s*(\d+)\s*years?", text, re.IGNORECASE)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = re.search(r"(\d+)\+?\s*years?", text, re.IGNORECASE)
    if match:
        years = int(match.group(1))
        return years, years
    return None, None


def load_job_source_ids(app_url: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    with _connect(app_url) as conn:
        with conn.cursor() as cur:
            try:
                cur.execute("SELECT id::text, lower(name), slug FROM job_sources")
            except psycopg2.Error as exc:
                conn.rollback()
                if exc.pgcode == "42P01":
                    return mapping
                raise
            for source_id, name, slug in cur.fetchall():
                if slug:
                    mapping[slug.lower()] = source_id
                if name:
                    mapping[name] = source_id
    return mapping


def resolve_source_id(catalog_source: str | None, mapping: dict[str, str]) -> str | None:
    key = (catalog_source or "").strip().lower()
    if not key:
        return None
    slug_key = f"jobs-server-{key}"
    return mapping.get(slug_key) or mapping.get(key)


def catalog_row_to_job(
    row: dict[str, Any],
    *,
    slug: str,
    now: datetime,
    source_id: str | None,
) -> dict[str, Any]:
    title = (row.get("title") or "Open role").strip()[:255]
    normalized_title = title.lower()[:255]
    description = build_description(row)
    requirements = _text_block(_json_list(row.get("jd_requirements")))
    responsibilities = _text_block(_json_list(row.get("jd_responsibilities")))
    if not responsibilities and row.get("actual_role_name"):
        responsibilities = f"Source role: {row['actual_role_name']}"
    exp_min, exp_max = _parse_experience_years(row.get("experience_level") or row.get("title"))
    posted = row.get("date_posted") or row.get("scraped_created_at") or now
    seen = row.get("scraped_created_at") or row.get("synced_at") or now
    location = (row.get("location") or "").strip()[:255] or None
    is_remote = bool(location and re.search(r"\bremote\b", location, re.IGNORECASE))
    job_type = (row.get("job_type") or "").strip()[:40] or None
    return {
        "id": str(uuid.uuid4()),
        "slug": slug,
        "external_id": f"{EXTERNAL_PREFIX}{row['job_id']}",
        "source_id": source_id,
        "title": title,
        "normalized_title": normalized_title,
        "company_name_raw": (row.get("company") or "")[:255] or None,
        "description": description,
        "requirements_text": requirements,
        "responsibilities_text": responsibilities,
        "employment_type": job_type,
        "work_mode": "remote" if is_remote else None,
        "experience_min_years": exp_min,
        "experience_max_years": exp_max,
        "salary_min": row.get("salary_min"),
        "salary_max": row.get("salary_max"),
        "salary_currency": (row.get("currency") or "")[:8] or None,
        "location_text": location,
        "role_family": (row.get("role_family") or "")[:64] or None,
        "actual_role_id": (row.get("actual_role_id") or "")[:64] or None,
        "actual_role_name": (row.get("actual_role_name") or "")[:160] or None,
        "experience_bucket": (row.get("experience_bucket") or "")[:64] or None,
        "source_url": (row.get("job_url") or "")[:1000] or None,
        "apply_url": (row.get("apply_url") or row.get("job_url") or "")[:1000] or None,
        "posted_at": posted,
        "first_seen_at": seen,
        "last_seen_at": seen,
        "status": "active",
        "is_active": True,
        "is_remote": is_remote if is_remote else None,
        "content_hash": content_hash(row),
        "created_at": now,
        "updated_at": now,
    }


def _reserved_slug(cur, slug: str) -> bool:
    cur.execute("SELECT 1 FROM jobs WHERE slug = %s LIMIT 1", (slug,))
    return cur.fetchone() is not None


def unique_slug(cur, title: str, company: str | None, job_id: str) -> str:
    slug = build_slug(title, company, job_id)
    if not _reserved_slug(cur, slug):
        return slug
    for suffix in (job_id.lower(), job_id.split("-")[-1].lower()):
        candidate = build_slug(title, company, suffix)
        if len(candidate) > SLUG_MAX:
            candidate = candidate[:SLUG_MAX]
        if not _reserved_slug(cur, candidate):
            return candidate
    fallback = _slugify(job_id)[:SLUG_MAX]
    if not _reserved_slug(cur, fallback):
        return fallback
    raise SystemExit(f"SLUG_COLLISION unresolved for job_id={job_id}")


ACTIVE_CATALOG_SQL = """
SELECT v.*
FROM validated_jobs v
WHERE v.link_status = 'active'
  AND v.job_id IS NOT NULL
  AND v.job_id = ANY(%s)
ORDER BY v.synced_at DESC NULLS LAST, v.job_id
LIMIT %s
"""

NAMED_SQL = """
SELECT v.*
FROM validated_jobs v
WHERE v.link_status = 'active'
  AND v.job_id = ANY(%s)
ORDER BY v.job_id
"""

INSERT_SQL = """
INSERT INTO jobs (
    id, slug, external_id, source_id, title, normalized_title,
    company_name_raw, description, requirements_text, responsibilities_text,
    employment_type, work_mode, experience_min_years, experience_max_years,
    salary_min, salary_max, salary_currency, location_text, role_family,
    actual_role_id, actual_role_name, experience_bucket, source_url, apply_url,
    posted_at, first_seen_at, last_seen_at, status, is_active, is_remote,
    content_hash, created_at, updated_at
) VALUES (
    %(id)s, %(slug)s, %(external_id)s, %(source_id)s, %(title)s, %(normalized_title)s,
    %(company_name_raw)s, %(description)s, %(requirements_text)s, %(responsibilities_text)s,
    %(employment_type)s, %(work_mode)s, %(experience_min_years)s, %(experience_max_years)s,
    %(salary_min)s, %(salary_max)s, %(salary_currency)s, %(location_text)s, %(role_family)s,
    %(actual_role_id)s, %(actual_role_name)s, %(experience_bucket)s, %(source_url)s, %(apply_url)s,
    %(posted_at)s, %(first_seen_at)s, %(last_seen_at)s, %(status)s, %(is_active)s, %(is_remote)s,
    %(content_hash)s, %(created_at)s, %(updated_at)s
)
"""


def _app_job_ids(app_url: str) -> set[str]:
    with _connect(app_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT substr(external_id, length(%s) + 1)
                FROM jobs
                WHERE external_id LIKE %s
                """,
                (EXTERNAL_PREFIX, f"{EXTERNAL_PREFIX}%"),
            )
            return {row[0] for row in cur.fetchall() if row[0]}


def _catalog_missing_job_ids(catalog_url: str, app_url: str, *, limit: int) -> list[str]:
    present = _app_job_ids(app_url)
    with _connect(catalog_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT job_id
                FROM validated_jobs
                WHERE link_status = 'active' AND job_id IS NOT NULL
                ORDER BY synced_at DESC NULLS LAST, job_id
                """
            )
            missing: list[str] = []
            for (job_id,) in cur.fetchall():
                if job_id not in present:
                    missing.append(job_id)
                    if len(missing) >= limit:
                        break
    return missing


def count_missing(catalog_url: str, app_url: str) -> int:
    present = _app_job_ids(app_url)
    with _connect(catalog_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) FROM validated_jobs
                WHERE link_status = 'active' AND job_id IS NOT NULL
                """
            )
            active = int(cur.fetchone()[0])
    return max(0, active - len(present))


def fetch_candidates(
    catalog_url: str,
    app_url: str,
    *,
    limit: int,
    named_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    with _connect(catalog_url) as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if named_ids:
                cur.execute(NAMED_SQL, (named_ids,))
            else:
                missing_ids = _catalog_missing_job_ids(catalog_url, app_url, limit=limit)
                if not missing_ids:
                    return []
                cur.execute(ACTIVE_CATALOG_SQL, (missing_ids, limit))
            rows = [dict(row) for row in cur.fetchall()]
    return rows


def import_batch(
    *,
    dry_run: bool = False,
    confirm_target: str = "",
    batch_size: int = 100,
    named_ids: list[str] | None = None,
) -> dict[str, Any]:
    catalog_url = _catalog_url()
    app_url = _app_url()
    if database_identity(catalog_url) == database_identity(app_url):
        raise SystemExit("APPLY_REFUSED target is the catalog database")

    if dry_run:
        print(f"TARGET {format_target_identity(app_url)}", flush=True)
    else:
        print(f"TARGET {assert_application_write_target(confirm_target)}", flush=True)

    mode = "named-batch" if named_ids else "missing-batch"
    print(f"MODE {mode}", flush=True)
    candidates = fetch_candidates(catalog_url, app_url, limit=batch_size, named_ids=named_ids)
    print(f"CANDIDATES {len(candidates)}", flush=True)

    inserts = 0
    updates = 0
    eligible: list[tuple[str, str]] = []
    now = datetime.now(timezone.utc)

    if not candidates:
        print("INSERTS 0", flush=True)
        print("UPDATES 0", flush=True)
        return {"candidates": 0, "inserts": 0, "updates": 0, "mode": mode}

    source_map = load_job_source_ids(app_url)

    with _connect(app_url) as app:
        with app.cursor() as cur:
            for row in candidates:
                job_id = row["job_id"]
                external_id = f"{EXTERNAL_PREFIX}{job_id}"
                cur.execute("SELECT id, status, is_active FROM jobs WHERE external_id = %s", (external_id,))
                existing = cur.fetchone()
                if existing:
                    job_row_id, status, is_active = existing
                    if status != "active" or not is_active:
                        updates += 1
                        eligible.append((f"{row.get('source')}/{job_id}", "update"))
                        if not dry_run:
                            cur.execute(
                                """
                                UPDATE jobs
                                SET status = 'active',
                                    is_active = true,
                                    updated_at = %s
                                WHERE id = %s
                                """,
                                (now, job_row_id),
                            )
                    continue
                slug = unique_slug(cur, row.get("title") or "", row.get("company"), job_id)
                payload = catalog_row_to_job(
                    row,
                    slug=slug,
                    now=now,
                    source_id=resolve_source_id(row.get("source"), source_map),
                )
                eligible.append((f"{row.get('source')}/{job_id}", "insert"))
                inserts += 1
                if not dry_run:
                    try:
                        cur.execute(INSERT_SQL, payload)
                    except psycopg2.Error as exc:
                        app.rollback()
                        raise SystemExit(f"APPLY_FAILED {exc.pgcode or exc.__class__.__name__}") from exc
        if dry_run:
            app.rollback()
        else:
            app.commit()

    print(f"INSERTS {inserts}", flush=True)
    print(f"UPDATES {updates}", flush=True)
    if eligible:
        print("ELIGIBLE_IDS", flush=True)
        for label, action in eligible:
            print(f"  {label} {action}", flush=True)
    return {"candidates": len(candidates), "inserts": inserts, "updates": updates, "mode": mode}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Import active catalog rows into JobReady browse")
    parser.add_argument("--dry-run", action="store_true", help="Plan inserts without writing")
    parser.add_argument(
        "--confirm-target",
        default="",
        help="Application target as host:port/database. Required for a write.",
    )
    parser.add_argument("--batch-size", type=int, default=100, help="Max rows per batch (default 100)")
    parser.add_argument(
        "--job-id",
        action="append",
        default=[],
        dest="job_ids",
        help="Import specific catalog job_id values (repeatable)",
    )
    args = parser.parse_args(argv)
    if args.batch_size < 1 or args.batch_size > 500:
        print("APPLY_REFUSED batch-size must be between 1 and 500", flush=True)
        return 2
    if not args.dry_run and not (args.confirm_target or "").strip():
        print("APPLY_REFUSED explicit target confirmation is required", flush=True)
        return 2
    named = [jid.strip() for jid in args.job_ids if jid.strip()] or None
    limit = len(named) if named else args.batch_size
    try:
        import_batch(
            dry_run=args.dry_run,
            confirm_target=args.confirm_target,
            batch_size=limit,
            named_ids=named,
        )
    except SystemExit as exc:
        if exc.code in (0, None):
            return 0
        if isinstance(exc.code, str):
            print(exc.code, flush=True)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())