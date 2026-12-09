"""The shape of the GitHub workflows, checked on every run.

A pull request from a fork must be able to run lint and tests, and must never
reach a job that deploys, publishes or reads a secret. These rules are easy to
break by accident in YAML, so they are tests.
"""
from pathlib import Path

import pytest
import yaml

WORKFLOWS = sorted((Path(__file__).resolve().parents[1] / ".github" / "workflows").glob("*.yml"))


def _load(path: Path) -> tuple[dict, dict]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    # PyYAML reads the bare key `on` as the boolean True.
    triggers = doc.get("on", doc.get(True)) or {}
    if isinstance(triggers, str):
        triggers = {triggers: None}
    elif isinstance(triggers, list):
        triggers = {t: None for t in triggers}
    return doc, triggers


def _privileged(job: dict) -> bool:
    """Reads a secret, or may mint an identity token (PyPI publishing)."""
    text = yaml.safe_dump(job)
    perms = job.get("permissions") or {}
    return "secrets." in text or (isinstance(perms, dict) and perms.get("id-token") == "write")


def test_there_are_workflows():
    assert WORKFLOWS, "no workflows found"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_pull_request_target(path):
    """pull_request_target runs with secrets and a write token next to fork code."""
    _, triggers = _load(path)
    assert "pull_request_target" not in triggers
    assert "pull_request_target" not in "\n".join(
        line for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#"))


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_token_is_read_only_by_default(path):
    doc, _ = _load(path)
    assert doc.get("permissions") == {"contents": "read"}, "set top-level permissions: contents: read"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_job_has_a_timeout(path):
    """GitHub's default is six hours."""
    doc, _ = _load(path)
    for name, job in doc["jobs"].items():
        assert isinstance(job.get("timeout-minutes"), int), f"{path.name}: job {name} has no timeout-minutes"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_privileged_jobs_never_run_for_a_pull_request(path):
    doc, triggers = _load(path)
    for name, job in doc["jobs"].items():
        if not _privileged(job):
            continue
        cond = str(job.get("if", ""))
        assert "github.repository == 'Mohit-Ak/herald-relay'" in cond, (
            f"{path.name}: job {name} must run only in the canonical repository")
        if "pull_request" in triggers:
            assert ("github.event_name != 'pull_request'" in cond
                    or "github.event_name == 'push'" in cond), (
                f"{path.name}: job {name} reads a secret or publishes, and can run for a pull request")


def test_ci_runs_for_pull_requests_without_secrets():
    path = next(p for p in WORKFLOWS if p.name == "ci.yml")
    doc, triggers = _load(path)
    assert "pull_request" in triggers
    # No path filter: every pull request gets lint and tests.
    assert not triggers["pull_request"]
    for name, job in doc["jobs"].items():
        assert not _privileged(job), f"ci.yml: job {name} must not need a secret"
        assert "if" not in job, f"ci.yml: job {name} must run for forks too"
