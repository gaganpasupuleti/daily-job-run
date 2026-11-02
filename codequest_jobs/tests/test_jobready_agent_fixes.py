"""Regression tests for review-only agent fix pack. No real database/network."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cost_calculator import PricingAssumptions, github_actions_runtime_estimate, github_cost_usd, railway_cost_usd
import validation_benchmark as vb


class PricingFixTests(unittest.TestCase):
    def test_railway_prices_are_per_minute(self):
        pricing = PricingAssumptions()
        self.assertEqual(railway_cost_usd(1000, pricing)["estimated_usd_assumption"], 0.69)

    def test_public_standard_runner_is_free(self):
        self.assertEqual(github_cost_usd(5000, private=False, pricing=PricingAssumptions())["estimated_extra_usd_assumption"], 0)

    def test_private_free_allowance(self):
        self.assertEqual(github_cost_usd(2100, private=True, pricing=PricingAssumptions())["estimated_extra_usd_assumption"], 0.6)

    def test_per_run_round_up(self):
        self.assertEqual(github_actions_runtime_estimate(61, runs_per_day=1)["estimated_billable_minutes_single_job_assumption"], 60)


class IsolationFixTests(unittest.TestCase):
    def test_catalog_mode_requires_dedicated_read_only_connection(self):
        from benchmark_isolation import check_validation_benchmark_environment
        with self.assertRaises(ValueError):
            check_validation_benchmark_environment({"JOB_READY_DATABASE_URL": "postgresql://writer@db/catalog"})

    def test_local_json_mode_rejects_privileged_database_env(self):
        from benchmark_isolation import check_public_collection_isolation
        with self.assertRaises(ValueError):
            check_public_collection_isolation({"JOB_READY_DATABASE_URL": "postgresql://writer@db/catalog"})

    def test_workflow_uses_env_not_shell_expression(self):
        yaml_path = ROOT.parent / ".github/workflows/jobready-live-benchmark.yml"
        content = yaml_path.read_text(encoding="utf-8")
        self.assertIn('BENCHMARK_FAMILY: ${{ inputs.family }}', content)
        self.assertIn('"$BENCHMARK_FAMILY"', content)
        self.assertNotIn('--family "${{ inputs.family }}"', content)


class JsonInputTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.path = root / "full_scale_jobs_fixture.json"
        self.path.write_text(json.dumps({"jobs": [
            {"job_id": "n1", "source": "naukri", "job_url": "https://www.naukri.com/job/n1"},
            {"job_id": "l1", "source": "linkedin", "job_url": "https://www.linkedin.com/jobs/view/123"},
            {"job_id": "i1", "source": "indeed", "job_url": "https://in.indeed.com/viewjob?jk=abc"},
        ]}), encoding="utf-8")
        self._path_guard = mock.patch.object(vb, "_private_json_path", side_effect=lambda path: Path(path))
        self._path_guard.start()
        self.addCleanup(self._path_guard.stop)

    def test_round_robin_sample_uses_three_sources(self):
        rows, _digest = vb.load_json_rows(self.path)
        self.assertEqual({row["source"] for row in rows[:3]}, {"naukri", "indeed", "linkedin"})
        self.assertTrue(all(row["link_status"] is None for row in rows))

    def test_json_mode_reuses_existing_results_without_rechecking(self):
        probes = []
        def fake_probe(row):
            probes.append(row["job_id"])
            return {"job_id": row["job_id"], "source": row["source"], "persisted_status": None,
                    "observation": vb.audit.CONFIRMED_ACTIVE, "reason": "test_open", "provider": row["source"]}
        with mock.patch.object(vb, "check_public_collection_isolation"):
            first = vb.run_local_json_benchmark(self.path, limit=2, pause_seconds=0, probe=fake_probe)
            second = vb.run_local_json_benchmark(self.path, limit=3, pause_seconds=0, probe=fake_probe)
        self.assertEqual(first["checked"], 2)
        self.assertEqual(second["checked"], 3)
        self.assertEqual(len(probes), 3)
        self.assertEqual(second["reused_from_checkpoint"], 2)

    def test_provider_url_domain_must_match_source(self):
        self.assertFalse(vb._valid_provider_url("linkedin", "https://internal.example.com/jobs/1"))
        self.assertFalse(vb._valid_provider_url("naukri", "http://www.naukri.com/jobs/1"))

    def test_rate_limit_stops_remaining_probes(self):
        def fake_probe(row):
            return {"job_id": row["job_id"], "source": row["source"], "persisted_status": None,
                    "observation": vb.audit.INCONCLUSIVE, "reason": "http_429", "provider": row["source"]}
        with mock.patch.object(vb, "check_public_collection_isolation"):
            summary = vb.run_local_json_benchmark(self.path, limit=3, pause_seconds=0, probe=fake_probe)
        self.assertEqual(summary["checked"], 1)
        self.assertEqual(summary["not_attempted"], 2)
        self.assertTrue(summary["rate_limited_stop"])


if __name__ == "__main__":
    unittest.main()
