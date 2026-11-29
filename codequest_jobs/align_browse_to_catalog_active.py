#!/usr/bin/env python3
"""Import missing catalog-active jobs, then optional browse membership sync."""

from __future__ import annotations

import argparse
import sys

import import_catalog_to_app as import_app
import sync_job_ready_ui as sync_ui


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Push catalog actives missing from browse; optional membership sync",
    )
    parser.add_argument("--batch-size", type=int, default=100)
    parser.add_argument(
        "--max-batches",
        type=int,
        default=1,
        help="Import loops per invocation (default 1 for scheduled runners)",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--confirm-target", default="")
    parser.add_argument(
        "--skip-membership",
        action="store_true",
        help="Only import; do not archive/reactivate browse membership",
    )
    parser.add_argument(
        "--job-id",
        action="append",
        default=[],
        dest="job_ids",
        help="Import specific catalog job_id values",
    )
    args = parser.parse_args(argv)

    if args.max_batches < 1 or args.max_batches > 50:
        print("APPLY_REFUSED max-batches must be between 1 and 50", flush=True)
        return 2

    named = [jid.strip() for jid in args.job_ids if jid.strip()] or None
    loops = 1 if named else args.max_batches
    total_inserts = 0
    total_updates = 0

    for index in range(loops):
        result = import_app.import_batch(
            dry_run=args.dry_run,
            confirm_target=args.confirm_target,
            batch_size=args.batch_size,
            named_ids=named,
        )
        total_inserts += int(result["inserts"])
        total_updates += int(result["updates"])
        if named or result["candidates"] == 0:
            break
        if args.dry_run:
            break

    print(
        f"ALIGN_IMPORT batches={loops} inserts={total_inserts} updates={total_updates} "
        f"dry_run={args.dry_run}",
        flush=True,
    )

    if args.skip_membership or args.dry_run:
        return 0

    if not (args.confirm_target or "").strip():
        print("APPLY_REFUSED explicit target confirmation is required for membership sync", flush=True)
        return 2

    try:
        sync_ui.archive_ui_jobs_not_in_catalog(
            dry_run=False,
            confirm_target=args.confirm_target,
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