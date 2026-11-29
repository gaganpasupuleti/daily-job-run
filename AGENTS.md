# JobReady collector agent instructions

Scope: `gaganpasupuleti/daily-job-run`. Read this before editing collection, lifecycle validation, audit, GitHub Actions, or production scheduling.

## Architectural ownership

- `naukri_jobs_scraper/run_all_sources.py` collects and normalizes listings. Collection is **not proof a job is open**.
- `codequest_jobs/jobready_validator.py` and `codequest_jobs/link_policy.py` own lifecycle evidence and its meaning. All runners must reuse these functions, never reimplement open/closed classification.
- `codequest_jobs/validation_benchmark.py` is a **read-only** runner with independent JSON-file and private PostgreSQL input modes.
- `codequest_jobs/audit_job_ready.py` audits an existing private catalog. A JSON collection benchmark does not need this database.
- `codequest_jobs/run_jobready_daily.py` is a separate catalog-writing production pipeline; `--sync-application` must remain OFF because catalog `active` is not equivalent to publication approval.

## Mandatory safety rules

1. Never put Railway, PostgreSQL, provider secrets, raw job payloads, or individual links in public GitHub Actions logs/artifacts. Public workflows are manual and limited to synthetic tests or bounded collection-only checks.
2. Never connect a public workflow to the production catalog or application database. The real catalog belongs on Railway private networking.
3. A discovered, scraped, or reobserved job is **not** verified open. Preserve four results: `confirmed_active`, `confirmed_expired`, `inconclusive`, `unsupported`, plus `not_attempted` for jobs not probed.
4. Treat rate limits, CAPTCHA, 403/429, timeouts and ambiguous responses as **inconclusive**. Do not bypass blocks using rotating proxies or new identities. Do not expire on a search miss alone.
5. Keep the actual job payload / validation checkpoint under gitignored `benchmark_local_reports/`. Do not commit, upload, publish, delete, or archive records during a benchmark.
6. Use an explicitly provisioned SELECT-only Postgres role for **private** catalog audits. A client's `readonly=True` session setting does not replace DB-level privileges.
7. For every behavioral change: reproduce with a failing test, implement minimal change, then run the focused tests and the full CI suite against disposable databases.
8. Quote/escape workflow user inputs as data via environment variables, never splice `${{ inputs.* }}` directly into shell code.

## Output contracts

Public or shared benchmark logs: counts, times, per-source statuses, and coarse reason codes only. Always distinguish `raw`, `unique`, `checked`, `confirmed_active`, `confirmed_expired`, `inconclusive`, `unsupported`, and `not_attempted`. Mark cost scenarios as assumptions unless verified from current provider pricing; distinguish measured execution time from host setup and billable minutes.

No production writes, workflows, repo visibility changes, PR merges, secret creation, or scheduled jobs unless the user specifically authorizes them.
