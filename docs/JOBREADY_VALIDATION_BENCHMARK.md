# JobReady local JSON validation benchmark (measured)

**Date:** 2026-11-02 (UTC)  
**Branch:** `feat/jobready-live-benchmark` (PR #28, not merged)  
**Input:** `benchmark_local_reports/full_scale_jobs_20261101_141255.json` (gitignored)  
**Engine:** `jobready_validator.py` via `audit_job_ready.audit_row` — no duplicate validator, no PostgreSQL in JSON mode  
**Isolation:** Production/catalog database env vars stripped before run; checkpoint and summaries under gitignored `benchmark_local_reports/`

## Input file counts (verified before validation)

| Source | Jobs in file |
|--------|-------------:|
| naukri | 272 |
| linkedin | 112 |
| indeed | 91 |
| **Total unique links** | **475** |

## Progressive run (checkpoint reuse)

Commands (same checkpoint file for increasing `--limit`):

```text
python codequest_jobs/validation_benchmark.py --input-json benchmark_local_reports/full_scale_jobs_20261101_141255.json --limit 25
python codequest_jobs/validation_benchmark.py --input-json ... --limit 100
python codequest_jobs/validation_benchmark.py --input-json ... --limit 200
python codequest_jobs/validation_benchmark.py --input-json ... --limit 475
```

| Batch limit | Exit | New probes this step | Cumulative checked | Not attempted (cap) | Wall time (s) |
|------------:|-----:|---------------------:|-------------------:|--------------------:|--------------:|
| 25 | 0 | 25 | 25 | 0 | 42.7 |
| 100 | 4 (partial rate limit) | 19 | 44 | 56 | 33.6 |
| 200 | 4 | 93 | 137 | 63 | 157.5 |
| 475 | 4 | 42 | **179** | **296** | 70.4 |

**Total validation wall time (four steps):** **304.2 s** (~5.1 min)  
**Checkpoint:** `validation_checkpoint_19d6a31f3e62293f.json` (local only)

Runs stopped early when a probe returned a rate-limit reason (`linkedin_http_429`); remaining rows in that step were left `not_attempted`, not classified as expired.

## Cumulative lifecycle results (179 probed jobs)

| Outcome | Count |
|---------|------:|
| confirmed_active | 39 |
| confirmed_expired | 4 |
| inconclusive | 136 |
| unsupported | 0 |
| **checked (probed)** | **179** |
| **not_attempted** | **296** |

### By source (checked rows only)

| Source | active | expired | inconclusive |
|--------|-------:|--------:|-------------:|
| linkedin | 39 | 4 | 17 |
| naukri | 0 | 0 | 59 |
| indeed | 0 | 0 | 60 |

### Top reason codes (no URLs)

| Count | Reason |
|------:|--------|
| 60 | inconclusive: `indeed_missing_api_key` |
| 59 | inconclusive: `naukri_empty_detail` |
| 39 | confirmed_active: `linkedin_identity_apply` |
| 13 | inconclusive: `linkedin_apply_nonfunctional` |
| 3 | confirmed_expired: `linkedin_closed_marker` |
| 3 | inconclusive: `linkedin_http_429` |
| 1 | inconclusive: `linkedin_no_apply_evidence` |
| 1 | confirmed_expired: `linkedin_guest_gone` |

**Rate-limit-related rows:** 3 (`linkedin_http_429`). Indeed/Naukri inconclusive rows are mostly missing Indeed API credentials and empty Naukri detail responses, not confirmed closures.

## Runtime projection (from 179 checks in 304.2 s)

Linear extrapolation to 475 checks at the same pace: **~807 s** (~13.5 min) if providers stay reachable — **not measured** for the full queue because probing stopped on rate limits and Indeed requires `INDEED_API_KEY` for authoritative Indeed results.

## Cost estimates (assumptions, not invoices)

Measured collection time from the 2026-11-01 full-scale run: **273.8 s**.  
Measured validation aggregate above: **304.2 s** for partial (179/475) JSON validation.

Using `cost_calculator.project_costs()` defaults (GitHub public standard runners **$0** extra; GitHub Free private **2,000** min/mo included; Railway **per-minute** vCPU+memory rates):

| Scenario | Collection 1×/day Railway est. USD/mo | Validation limit 475 Railway est. USD/mo |
|----------|--------------------------------------:|-----------------------------------------:|
| Assumption | ~0.10 | ~0.21 |

GitHub billable minutes use **one job rounded up per run** in the updated calculator; treat all dollar figures as **assumptions** (`rates_verified: false`).

## Security checks (this change set)

- JSON mode calls `check_public_collection_isolation()` — rejects production/catalog DB env vars (including `JOB_READY_DATABASE_URL` fallback).
- Catalog mode requires **`JOBREADY_AUDIT_READONLY_URL` only**; refuses GitHub Actions runners.
- Workflow passes `family` via `BENCHMARK_FAMILY` env, not inline `${{ inputs.family }}` in shell.
- Local payloads, checkpoints, and validation summaries remain under gitignored `benchmark_local_reports/`.
- Benchmark logs print aggregate counts only (no job URLs or response bodies).

## Remaining issues

- **Incomplete 475/475 probe:** Provider rate limits (LinkedIn 429) and missing `INDEED_API_KEY` block finishing the queue without pausing or credentials.
- **`audit_job_ready.py`:** Still loads full catalog before SQL-side `LIMIT` (catalog mode).
- **`jobspy_client.py`:** JobSpy 429/CAPTCHA not always surfaced in structured `source_health`.
- **Naukri `empty_detail`:** Needs follow-up (blocking vs parser vs session) before scaling validation load.
