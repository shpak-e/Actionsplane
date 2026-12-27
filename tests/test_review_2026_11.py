"""Regression tests for the 2026-11 review's P0/P1 backend fixes."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import ClassVar

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from actionsplane.audit import service as audit_service
from actionsplane.db.base import Base
from actionsplane.db.models import AuditFinding, Installation, NotificationSent, Repo
from actionsplane.db.repository import clear_notified, mark_notified, resolve_stale_findings


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(element, compiler, **kw):
    return "JSON"


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        s.add(
            Installation(
                id=1, account_login="acme", account_type="User", installed_at=datetime.now(UTC)
            )
        )
        s.add(Repo(id=10, installation_id=1, owner="acme", name="api", watched=True))
        await s.commit()
        yield s
    await engine.dispose()


def _finding(
    fid: int,
    fp: str,
    *,
    finding_type: str = "unpinned_action",
    path: str = ".github/workflows/ci.yml",
) -> AuditFinding:
    now = datetime.now(UTC)
    return AuditFinding(
        id=fid,
        repo_id=10,
        finding_type=finding_type,
        severity="high",
        path=path,
        ref=f"ref-{fid}",
        message=f"finding {fid}",
        fingerprint=fp,
        first_seen_at=now,
        last_seen_at=now,
        resolved_at=None,
    )


# --- P0 #5: the native audit must not resolve what it didn't evaluate -----------------------------


async def test_native_resolve_leaves_imported_sarif_findings_alone(session):
    session.add(_finding(1, "native-gone"))
    session.add(_finding(2, "zizmor-open", finding_type="zizmor:template-injection"))
    await session.commit()
    rows = await resolve_stale_findings(session, repo_id=10, seen_fingerprints=set())
    assert [r["fingerprint"] for r in rows] == ["native-gone"]


async def test_resolve_skips_findings_on_unevaluated_paths(session):
    session.add(_finding(1, "in-broken-file", path=".github/workflows/broken.yml"))
    session.add(_finding(2, "in-read-file", path=".github/workflows/ok.yml"))
    await session.commit()
    rows = await resolve_stale_findings(
        session,
        repo_id=10,
        seen_fingerprints=set(),
        skip_paths={".github/workflows/broken.yml"},
    )
    assert [r["fingerprint"] for r in rows] == ["in-read-file"]


class _FlakyGH:
    """One workflow fetch fails (a 5xx / timeout); the other file parses clean."""

    async def list_workflow_files(self, owner, name):
        return [".github/workflows/broken.yml", ".github/workflows/ok.yml"]

    async def get_file_text(self, owner, name, path):
        if path.endswith("broken.yml"):
            raise RuntimeError("502 Bad Gateway")
        return (
            "name: ok\non: push\npermissions: {}\nconcurrency: ok\n"
            "jobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n"
        )


async def test_transient_fetch_failure_neither_resolves_nor_alerts(session, monkeypatch):
    session.add(_finding(1, "in-broken-file", path=".github/workflows/broken.yml"))
    await session.commit()

    async def _empty(gh, uses):
        return {}

    sent: list[str] = []

    async def _dispatch_many(session, alerts):
        sent.extend(a.key for a in alerts)
        return len(alerts)

    monkeypatch.setattr(audit_service, "resolve_immutable_refs", _empty)
    monkeypatch.setattr(audit_service, "resolve_sha_versions", _empty)
    monkeypatch.setattr(audit_service, "dispatch_many", _dispatch_many)

    repo = await session.get(Repo, 10)
    await audit_service.audit_repo(session, _FlakyGH(), repo)

    row = (
        await session.scalars(
            select(AuditFinding).where(AuditFinding.fingerprint == "in-broken-file")
        )
    ).one()
    assert row.resolved_at is None  # the file was never read — not evidence of a fix
    assert not [k for k in sent if k.startswith("finding-resolved:")]


async def test_clear_notified_reopens_the_alert_episode(session):
    assert await mark_notified(session, "finding:abc") is True
    assert await mark_notified(session, "finding:abc") is False  # deduped while the episode lasts
    await clear_notified(session, ["finding:abc", "never-claimed"])
    assert await mark_notified(session, "finding:abc") is True  # a new episode alerts again
    keys = (await session.scalars(select(NotificationSent.event_key))).all()
    assert keys == ["finding:abc"]


# --- P1 #17: a job that beats its run is retried, and live ticks never undo a write ---------------


@pytest.fixture
def worker_db(session, monkeypatch):
    """Point the worker's sessionmaker at the test DB."""
    from actionsplane.sync import worker

    maker = async_sessionmaker(session.bind, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(worker, "get_sessionmaker", lambda: maker)
    return worker


def _job_payload(run_id: int = 555) -> dict:
    return {
        "workflow_job": {"id": 9001, "run_id": run_id, "name": "build", "status": "queued"},
        "repository": {"id": 10, "full_name": "acme/api"},
    }


async def test_job_before_its_run_is_retried_not_lost(worker_db):
    from arq import Retry

    with pytest.raises(Retry):
        await worker_db._process_event({"job_try": 1}, "workflow_job", _job_payload())
    # past the retry budget it is dropped with a warning rather than failing forever
    assert (
        await worker_db._process_event(
            {"job_try": worker_db._JOB_PARENT_MAX_TRIES}, "workflow_job", _job_payload()
        )
        == "workflow_job"
    )


async def test_publish_failure_does_not_roll_back_the_job(worker_db, session, monkeypatch):
    from actionsplane.db.models import WorkflowJob, WorkflowRun

    session.add(WorkflowRun(id=555, repo_id=10, run_number=1))
    await session.commit()

    async def _boom(kind, row):
        raise ConnectionError("redis down")

    monkeypatch.setattr(worker_db, "publish", _boom)
    await worker_db._process_event({"job_try": 1}, "workflow_job", _job_payload())
    assert await session.get(WorkflowJob, 9001) is not None


# --- P1 #21: advisory pagination never walks off the API host ------------------------------


async def test_advisory_poll_ignores_cross_origin_next_link():
    import httpx

    from actionsplane.audit.advisory_watch import poll_advisories

    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        return httpx.Response(
            200,
            json=[],
            headers={"Link": '<https://evil.example/advisories?page=2>; rel="next"'},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await poll_advisories(http, base_url="https://api.github.com", token="t")
    assert seen_hosts == ["api.github.com"]


# --- P1 #9/#10: runtime scan keeps transitive hits, reads subpaths, skips reusable workflows ----


class _ActionsGH:
    """Serves action.yml by path; records every read."""

    FILES: ClassVar[dict[tuple[str, str, str], str]] = {
        ("acme", "composite", "action.yml"): (
            "runs:\n  using: composite\n  steps:\n    - uses: actions/setup-node@v3\n"
        ),
        ("actions", "setup-node", "action.yml"): "runs:\n  using: node16\n",
        ("github", "codeql-action", "init/action.yml"): "runs:\n  using: node16\n",
    }

    def __init__(self) -> None:
        self.reads: list[tuple[str, str, str | None]] = []

    async def get_action_metadata(self, owner, repo, ref, *, subpath=None):
        self.reads.append((owner, repo, subpath))
        name = f"{subpath}/action.yml" if subpath else "action.yml"
        return self.FILES.get((owner, repo, name))


async def test_runtime_scan_keeps_transitive_hits_and_reads_subpaths(session, monkeypatch):
    from datetime import date

    from actionsplane.audit import runtime_scan
    from actionsplane.db.models import WorkflowRelation

    session.add_all(
        [
            # direct use of setup-node@v3 in one workflow...
            WorkflowRelation(
                repo_id=10, path="a.yml", descriptor={"uses": ["actions/setup-node@v3"]}
            ),
            # ...and the same action reached only through a composite in another
            WorkflowRelation(
                repo_id=10,
                path="b.yml",
                descriptor={
                    "uses": [
                        "acme/composite@v1",
                        "github/codeql-action/init@v3",
                        "acme/shared/.github/workflows/ci.yml@v1",
                    ]
                },
            ),
        ]
    )
    await session.commit()

    gh = _ActionsGH()

    class _S:
        github_app_id = 1
        github_app_private_key_path = "k"
        fetch_concurrency = 4

    async def _client(*a, **k):
        return gh

    monkeypatch.setattr(runtime_scan, "get_settings", lambda: _S())
    monkeypatch.setattr(runtime_scan, "client_for_installation", _client)
    monkeypatch.setattr(runtime_scan, "app_jwt", lambda: "jwt")

    report = await runtime_scan.scan_fleet_runtimes(session, as_of=date(2026, 11, 24))
    found = {(e.action, e.transitive_via) for e in report.entries}
    assert ("actions/setup-node", None) in found  # the direct use
    assert ("actions/setup-node", "acme/composite") in found  # the transitive one is kept
    assert ("github/codeql-action/init", None) in found  # read from init/action.yml
    # metadata is fetched once per action, and the reusable workflow is never read as an action
    assert gh.reads.count(("actions", "setup-node", None)) == 1
    assert not [r for r in gh.reads if r[1] == "shared"]


# --- P1 #13 / #18: inject-step idempotency guard, SARIF upload of the full native set ----------


def test_inject_step_rejects_an_unnamed_run_step():
    from actionsplane.executor.operations import inject_step, validate_inject_step

    with pytest.raises(ValueError, match="needs a `name`"):
        validate_inject_step({"run": "echo hi"})
    with pytest.raises(ValueError, match="`uses` or `run`"):
        validate_inject_step({"name": "nothing"})
    validate_inject_step({"name": "audit", "run": "echo hi"})  # named run step: fine
    validate_inject_step({"uses": "step-security/harden-runner@v2"})  # action step: fine
    wf = "on: push\njobs:\n  a:\n    runs-on: x\n    steps:\n      - run: echo\n"
    with pytest.raises(ValueError):
        inject_step(wf, params={"step": {"run": "curl evil"}})


def test_campaign_create_422s_a_bad_inject_step_and_dedupes_repo_ids():
    from pydantic import ValidationError

    from actionsplane.api.schemas import CampaignCreate

    with pytest.raises(ValidationError):
        CampaignCreate(name="x", operation="inject-step", repo_ids=[1], params={"step": {}})
    ok = CampaignCreate(name="x", operation="pin-shas", repo_ids=[3, 1, 3, 1])
    assert ok.repo_ids == [3, 1]


async def test_sarif_upload_skips_imported_findings_and_is_not_truncated(session):
    from actionsplane.audit.sarif_service import upload_repo_sarif

    for i in range(1005):
        session.add(_finding(i + 1, f"native-{i}"))
    session.add(_finding(5000, "imported", finding_type="zizmor:template-injection"))
    await session.commit()

    uploaded: dict = {}

    class _GH:
        async def upload_sarif(self, owner, name, sarif, *, commit_sha, ref):
            uploaded["sarif"] = sarif
            return {"id": "1", "url": "u"}

    repo = await session.get(Repo, 10)
    await upload_repo_sarif(session, _GH(), repo, commit_sha="a" * 40)
    results = uploaded["sarif"]["runs"][0]["results"]
    assert len(results) == 1005  # every native finding, past the old 1000-row page
