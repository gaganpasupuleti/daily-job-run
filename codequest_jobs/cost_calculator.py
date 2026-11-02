"""Project monthly runtime and cost from measured benchmark seconds.

Rates are configurable; the defaults reflect published provider prices, but
estimates are *not* actual billed usage. Railway bills usage, not reserved caps.
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class PricingAssumptions:
    # Standard GitHub-hosted Actions are free for public repositories.
    github_public_minutes_included: int = 0
    # GitHub Free; other plans can override this assumption.
    github_private_minutes_included: int = 2000
    github_extra_usd_per_minute: float = 0.006
    # Railway container resource prices are USD per vCPU/GB **minute**.
    railway_vcpu_usd_per_minute: float = 0.000463
    railway_memory_gb_usd_per_minute: float = 0.000231
    railway_vcpu_count: float = 1.0
    railway_memory_gb: float = 1.0


def monthly_minutes(runs_per_day: int, seconds_per_run: float) -> float:
    if runs_per_day < 0 or seconds_per_run < 0:
        raise ValueError("runtime and frequency must not be negative")
    return runs_per_day * 30 * (seconds_per_run / 60.0)


def github_cost_usd(minutes: float, *, private: bool, pricing: PricingAssumptions) -> dict:
    if minutes < 0:
        raise ValueError("minutes must not be negative")
    # GitHub public standard runners have no minute charge.
    included = pricing.github_private_minutes_included if private else None
    billable = max(0.0, minutes - included) if private else 0.0
    return {
        "minutes_used": round(minutes, 1),
        "included_minutes_assumption": included,
        "billable_minutes_assumption": round(billable, 1),
        "estimated_extra_usd_assumption": round(billable * pricing.github_extra_usd_per_minute, 2),
        "rates_verified": False,
    }


def railway_cost_usd(minutes: float, pricing: PricingAssumptions) -> dict:
    """Compute cost for total monthly runner minutes (not minutes per day)."""
    if minutes < 0:
        raise ValueError("minutes must not be negative")
    rate = (pricing.railway_vcpu_count * pricing.railway_vcpu_usd_per_minute
            + pricing.railway_memory_gb * pricing.railway_memory_gb_usd_per_minute)
    return {
        "minutes_used": round(minutes, 1),
        "estimated_usd_assumption": round(minutes * rate, 2),
        "per_minute_rate_usd_assumption": round(rate, 6),
        "rates_verified": False,
    }


def github_actions_runtime_estimate(seconds_per_run: float, *, runs_per_day: int = 1) -> dict:
    daily_seconds = round(seconds_per_run * runs_per_day, 1)
    monthly_minutes_total = monthly_minutes(runs_per_day, seconds_per_run)
    # GitHub rounds each job's billable time up to a whole minute; assume one job/run.
    billed_monthly = runs_per_day * 30 * math.ceil(seconds_per_run / 60.0)
    return {
        "seconds_per_run_measured": round(seconds_per_run, 2),
        "runs_per_day": runs_per_day,
        "estimated_daily_runtime_seconds": daily_seconds,
        "estimated_monthly_runtime_minutes": round(monthly_minutes_total, 1),
        "estimated_monthly_runtime_hours": round(monthly_minutes_total / 60.0, 2),
        "estimated_billable_minutes_single_job_assumption": billed_monthly,
    }


def project_costs(
    *,
    collection_seconds: float,
    validation_seconds_by_limit: dict[int, float],
    pricing: PricingAssumptions | None = None,
) -> dict:
    pricing = pricing or PricingAssumptions()
    out = {"measured": {"collection_seconds": collection_seconds, "validation_seconds_by_limit": validation_seconds_by_limit},
           "assumptions": pricing.__dict__, "collection": {}, "validation": {}}
    for runs_per_day in (1, 2, 4):
        minutes = monthly_minutes(runs_per_day, collection_seconds)
        github_billed = 30 * runs_per_day * math.ceil(collection_seconds / 60.0)
        out["collection"][f"{runs_per_day}x_daily"] = {
            "github_public": github_cost_usd(github_billed, private=False, pricing=pricing),
            "github_private": github_cost_usd(github_billed, private=True, pricing=pricing),
            "railway_cron": railway_cost_usd(minutes, pricing),
        }
    for limit, seconds in sorted(validation_seconds_by_limit.items()):
        minutes = monthly_minutes(1, seconds)
        github_billed = 30 * math.ceil(seconds / 60.0)
        out["validation"][f"limit_{limit}"] = {
            "github_public": github_cost_usd(github_billed, private=False, pricing=pricing),
            "github_private": github_cost_usd(github_billed, private=True, pricing=pricing),
            "railway_cron": railway_cost_usd(minutes, pricing),
        }
    return out


def estimate_queue_runtime(checked: int, elapsed_seconds: float, targets: tuple[int, ...] = (1000, 5000)) -> dict[int, float]:
    if checked <= 0 or elapsed_seconds <= 0:
        return {target: 0.0 for target in targets}
    per_job = elapsed_seconds / checked
    return {target: round(per_job * target, 1) for target in targets}
