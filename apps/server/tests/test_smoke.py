import sys
from importlib import import_module
from importlib.metadata import requires
from importlib.util import find_spec
from subprocess import run

from packaging.requirements import Requirement


def test_server_package_is_independent():
    assert import_module("app").__package__ == "app"
    assert find_spec("noinxtrace") is None
    dependencies = requires("noinxtrace-server") or []
    assert all(
        Requirement(dependency).name.lower() != "noinxtrace"
        for dependency in dependencies
    )


def test_database_import_without_configuration(monkeypatch):
    monkeypatch.delenv("NOINXTRACE_DATABASE_URL", raising=False)
    run(
        [
            sys.executable,
            "-B",
            "-c",
            """
from unittest.mock import patch

with patch(
    "socket.socket.connect",
    side_effect=AssertionError("unexpected database connection"),
):
    import app.db
    from app.db import models

    assert set(models.Base.metadata.tables) == {
        "projects",
        "traces",
        "spans",
        "ingest_keys",
        "ingest_quota_buckets",
        "principals",
        "memberships",
        "sessions",
        "auth_throttles",
        "jobs",
        "prices",
        "usage_estimates",
        "project_job_budgets",
        "span_search_text",
        "datasets",
        "dataset_revisions",
        "dataset_cases",
        "dataset_capture_content",
        "replay_results",
        "eval_runs",
        "eval_run_outputs",
        "eval_results",
        "eval_summaries",
        "trace_deletions",
        "deleted_spans",
        "retention_events",
        "eval_judgements",
        "project_keys",
    }
""",
        ],
        check=True,
    )
