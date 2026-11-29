"""Unit tests for catalog → application import helpers."""

from __future__ import annotations

import io
import os
import sys
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import import_catalog_to_app as import_app  # noqa: E402

APP_URL = os.environ.get("JOBREADY_UI_SYNC_APP_URL", "").strip()
CATALOG_URL = os.environ.get("JOBREADY_UI_SYNC_CATALOG_URL", "").strip()


class HelperTests(unittest.TestCase):
    def test_build_slug_ends_with_job_id(self) -> None:
        slug = import_app.build_slug("Business Analyst, AVP", "NatWest Group", "CQJ-20261127-1817")
        self.assertIn("cqj-20261127-1817", slug)
        self.assertLessEqual(len(slug), import_app.SLUG_MAX)

    def test_content_hash_is_stable(self) -> None:
        row = {
            "job_id": "CQJ-TEST-0001",
            "title": "Engineer",
            "company": "Acme",
            "job_url": "https://example.test/job",
            "jd_clean": "Build APIs",
        }
        self.assertEqual(import_app.content_hash(row), import_app.content_hash(row))

    def test_catalog_row_to_job_required_fields(self) -> None:
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        row = {
            "job_id": "CQJ-UNIT-0001",
            "source_id": "abc123",
            "source": "naukri",
            "title": "Jr. Developer",
            "company": "Example Co",
            "location": "Remote - India",
            "job_url": "https://example.test/listing",
            "apply_url": "https://example.test/apply",
            "actual_role_name": "Python Developer",
            "role_family": "python-dev",
            "experience_bucket": "Fresher",
        }
        payload = import_app.catalog_row_to_job(
            row,
            slug="jr-developer-example-co-cqj-unit-0001",
            now=now,
            source_id=None,
        )
        self.assertEqual(payload["external_id"], "jobs-server:CQJ-UNIT-0001")
        self.assertEqual(payload["status"], "active")
        self.assertTrue(payload["is_active"])
        self.assertTrue(payload["description"])
        self.assertIsNone(payload["source_id"])


class ImportSafetyTests(unittest.TestCase):
    def test_write_without_confirmation_is_refused(self) -> None:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = import_app.main([])
        self.assertEqual(code, 2)
        self.assertIn("APPLY_REFUSED", stdout.getvalue())


if APP_URL and CATALOG_URL:
    os.environ["JOB_READY_APP_DATABASE_URL"] = APP_URL
    os.environ["JOB_READY_DATABASE_URL"] = CATALOG_URL

    class ImportIntegrationTests(unittest.TestCase):
        @classmethod
        def setUpClass(cls) -> None:
            import psycopg2

            cls.psycopg2 = psycopg2
            try:
                cls.app = psycopg2.connect(APP_URL, connect_timeout=8)
                cls.catalog = psycopg2.connect(CATALOG_URL, connect_timeout=8)
            except Exception:
                raise unittest.SkipTest("disposable database unavailable") from None
            with cls.catalog.cursor() as cur:
                cur.execute("DROP TABLE IF EXISTS validated_jobs")
                cur.execute(
                    """
                    CREATE TABLE validated_jobs (
                        job_id text PRIMARY KEY,
                        source text,
                        source_id text,
                        title text,
                        company text,
                        location text,
                        job_type text,
                        job_url text,
                        apply_url text,
                        link_status text NOT NULL DEFAULT 'active',
                        role_family text,
                        actual_role_id text,
                        actual_role_name text,
                        experience_bucket text,
                        experience_level text,
                        jd_clean text,
                        jd_summary text,
                        jd_responsibilities jsonb,
                        jd_requirements jsonb,
                        salary_min numeric,
                        salary_max numeric,
                        currency text,
                        date_posted timestamptz,
                        scraped_created_at timestamptz,
                        synced_at timestamptz DEFAULT NOW()
                    )
                    """
                )
            cls.catalog.commit()
            with cls.app.cursor() as cur:
                cur.execute("DROP TABLE IF EXISTS jobs CASCADE")
                cur.execute("DROP TABLE IF EXISTS job_sources CASCADE")
                cur.execute(
                    """
                    CREATE TABLE job_sources (
                        id uuid PRIMARY KEY,
                        name varchar(255) NOT NULL,
                        slug varchar(255) NOT NULL
                    )
                    """
                )
                cur.execute(
                    """
                    INSERT INTO job_sources (id, name, slug)
                    VALUES (%s, 'naukri', 'jobs-server-naukri')
                    """,
                    ("16af0112-572c-4b31-8bbc-34ef94ebf868",),
                )
                cur.execute(
                    """
                    CREATE TABLE jobs (
                        id uuid PRIMARY KEY,
                        slug varchar(180) UNIQUE NOT NULL,
                        title varchar(255) NOT NULL,
                        normalized_title varchar(255) NOT NULL,
                        description text NOT NULL,
                        external_id varchar(255),
                        source_id uuid,
                        company_name_raw varchar(255),
                        requirements_text text,
                        responsibilities_text text,
                        employment_type varchar(40),
                        work_mode varchar(40),
                        experience_min_years integer,
                        experience_max_years integer,
                        salary_min numeric,
                        salary_max numeric,
                        salary_currency varchar(8),
                        location_text varchar(255),
                        role_family varchar(64),
                        actual_role_id varchar(64),
                        actual_role_name varchar(160),
                        experience_bucket varchar(64),
                        source_url varchar(1000),
                        apply_url varchar(1000),
                        posted_at timestamptz,
                        first_seen_at timestamptz NOT NULL,
                        last_seen_at timestamptz NOT NULL,
                        status varchar(40) NOT NULL,
                        is_active boolean NOT NULL,
                        is_remote boolean,
                        content_hash varchar(64) NOT NULL,
                        created_at timestamptz NOT NULL,
                        updated_at timestamptz NOT NULL
                    )
                    """
                )
            cls.app.commit()

        @classmethod
        def tearDownClass(cls) -> None:
            try:
                with cls.app.cursor() as cur:
                    cur.execute("DROP TABLE IF EXISTS jobs CASCADE")
                    cur.execute("DROP TABLE IF EXISTS job_sources CASCADE")
                cls.app.commit()
                with cls.catalog.cursor() as cur:
                    cur.execute("DROP TABLE IF EXISTS validated_jobs")
                cls.catalog.commit()
            finally:
                cls.app.close()
                cls.catalog.close()

        def setUp(self) -> None:
            with self.catalog.cursor() as cur:
                cur.execute("TRUNCATE validated_jobs")
                cur.execute(
                    """
                    INSERT INTO validated_jobs (
                        job_id, source, source_id, title, company, location, job_url, apply_url,
                        link_status, role_family, actual_role_name, experience_bucket, jd_clean
                    ) VALUES (
                        'CQJ-IMPORT-0001', 'naukri', 'sid-1', 'QA Intern', 'Test Labs', 'Bengaluru',
                        'https://example.test/qa', 'https://example.test/qa', 'active',
                        'qa-tester', 'QA Tester', 'Fresher', 'Manual and automation testing'
                    )
                    """
                )
            self.catalog.commit()
            with self.app.cursor() as cur:
                cur.execute("TRUNCATE jobs")
            self.app.commit()

        def test_import_inserts_missing_row(self) -> None:
            from sync_job_ready_ui import database_identity

            host, port, database = database_identity(APP_URL)
            confirm = f"{host}:{port}/{database}"
            result = import_app.import_batch(confirm_target=confirm, batch_size=10)
            self.assertEqual(result["inserts"], 1)
            with self.app.cursor() as cur:
                cur.execute("SELECT external_id, status, is_active FROM jobs")
                row = cur.fetchone()
            self.assertEqual(row[0], "jobs-server:CQJ-IMPORT-0001")
            self.assertEqual(row[1], "active")
            self.assertTrue(row[2])

else:

    class ImportIntegrationTests(unittest.TestCase):
        @unittest.skip("JOBREADY_UI_SYNC_APP_URL and JOBREADY_UI_SYNC_CATALOG_URL not set")
        def test_import_inserts_missing_row(self) -> None:
            pass