"""Regression tests for the P2 items of the 2026-11-24 review (#30-#39)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from actionsplane.api import app as api_app
from actionsplane.audit import service as audit_service
from actionsplane.audit.deprecation_radar import scan_fleet
from actionsplane.db import repository
from actionsplane.db.base import Base
from actionsplane.db.models import (
    AuditFinding,
    CampaignFinding,
    Installation,
    NotificationSent,
    Repo,
    WorkflowRelation,
)
from actionsplane.executor.service import dry_run_repo
from actionsplane.github.client import GitHubClient
from actionsplane.github.recorder import install_recorder
from actionsplane.notifications import Alert, service
from actionsplane.offline import sync as offline_sync


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(element, compiler, **kw):
    return "JSON"


NOW = datetime.now(UTC)


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        s.add(Installation(id=1, account_login="acme", account_type="User", installed_at=NOW))
        s.add(Repo(id=10, installation_id=1, owner="acme", name="kept", watched=True))
        s.add(Repo(id=11, installation_id=1, owner="acme", name="removed", watched=False))
        await s.commit()
        yield s
    await engine.dispose()


def _finding(i: int, repo_id: int = 10) -> AuditFinding:
    return AuditFinding(
        repo_id=repo_id,
        path=".github/workflows/ci.yml",
        finding_type="unpinned_action",
        severity="high",
        message="m",
        fingerprint=f"fp-{repo_id}-{i}",
        first_seen_at=NOW,
        last_seen_at=NOW,
    )


def _relation(repo_id: int, path: str) -> WorkflowRelation:
    return WorkflowRelation(
        repo_id=repo_id, path=path, name="x", descriptor={"runs_on": ["ubuntu-20.04"], "uses": []}
    )


# --- #30: removed repos and deleted workflows leave the fleet views -------------------------------


async def test_unwatched_repos_leave_fleet_reads_but_stay_directly_readable(session):
    session.add_all([_finding(1), _finding(2, repo_id=11)])
    session.add_all([_relation(10, "a.yml"), _relation(11, "b.yml")])
    await session.commit()

    report = await scan_fleet(session, as_of=date(2026, 12, 28))
    assert report.workflows_scanned == 1
    assert {r for e in report.entries for r in e.fixable_repo_ids} == {10}
    assert await repository.count_open_findings_grouped(session) == [("high", "unpinned_action", 1)]
    assert await repository.count_open_findings(session) == 1
    assert [f.repo_id for f in await repository.open_findings(session)] == [10]
    assert await repository.count_open_findings(session, repo_id=11) == 1


class _OneWorkflowGH:
    async def list_workflow_files(self, owner, name):
        return ["ok.yml", "unfetchable.yml"]

    async def get_file_text(self, owner, name, path):
        if path == "unfetchable.yml":
            raise RuntimeError("502")
        return "on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: hi\n"


async def test_audit_prunes_relations_of_deleted_workflows_only(session):
    session.add_all([_relation(10, p) for p in ("ok.yml", "unfetchable.yml", "deleted.yml")])
    session.add(_relation(11, "deleted.yml"))  # another repo's row is not this audit's business
    await session.commit()
    await audit_service.audit_repo(session, _OneWorkflowGH(), await session.get(Repo, 10))
    rows = (await session.execute(select(WorkflowRelation.repo_id, WorkflowRelation.path))).all()
    assert sorted(map(tuple, rows)) == [
        (10, "ok.yml"),
        (10, "unfetchable.yml"),
        (11, "deleted.yml"),
    ]


# --- #31: snapshot size -------------------------------------------------------------------------


async def test_snapshot_is_inserted_in_chunks(session, monkeypatch):
    monkeypatch.setattr(repository, "_INSERT_CHUNK", 3)
    session.add_all([_finding(i) for i in range(8)])
    await session.commit()
    args = {"campaign_id": 1, "repo_ids": [10], "finding_types": {"unpinned_action"}}
    assert await repository.snapshot_campaign_findings(session, **args) == 8
    assert await repository.snapshot_campaign_findings(session, **args) == 8  # still idempotent
    assert await session.scalar(select(func.count()).select_from(CampaignFinding)) == 8


def test_insert_chunk_stays_under_the_asyncpg_parameter_limit():
    assert repository._INSERT_CHUNK * len(CampaignFinding.__table__.columns) < 32_767


# --- #32: one bad repo must not poison the offline sync -----------------------------------------


async def test_offline_sync_recovers_after_a_db_error(session, monkeypatch):
    async def fake_sync_repo(s, gh, owner, name):
        if name == "bad":
            s.add(Repo(id=10, installation_id=1, owner="dup", name="dup"))
            await s.flush()  # IntegrityError leaves the session needing a rollback
        await s.execute(select(Repo))
        return 1, 0

    monkeypatch.setattr(offline_sync, "sync_repo", fake_sync_repo)
    monkeypatch.setattr(offline_sync.get_settings(), "offline_repos", "acme/bad,acme/good")
    result = await offline_sync.sync_offline(session)
    assert result["runs"] == 1
    assert len(result["errors"]) == 1


# --- #33: notification delivery -------------------------------------------------------------------


async def _channel(session, name="a", events=("finding.high",)):
    channel = await repository.create_notification_channel(
        session, kind="webhook", name=name, config={"url": "https://x"}, events=list(events)
    )
    await session.commit()
    return channel


def _alerts(n: int) -> list[Alert]:
    return [Alert(f"k{i}", "finding.high", f"t{i}", "b") for i in range(n)]


def _http_error(status: int, headers: dict | None = None) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://x")
    return httpx.HTTPStatusError("x", request=req, response=httpx.Response(status, headers=headers))


@pytest.fixture
def sleeps(monkeypatch):
    waits: list[float] = []

    async def fake_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(service.asyncio, "sleep", fake_sleep)
    return waits


async def test_batch_reads_channels_once_and_holds_no_transaction(session, monkeypatch):
    await _channel(session)
    reads = 0
    real = service.list_notification_channels

    async def counting(*a, **kw):
        nonlocal reads
        reads += 1
        return await real(*a, **kw)

    async def deliver(*a):
        assert not session.in_transaction()

    monkeypatch.setattr(service, "list_notification_channels", counting)
    monkeypatch.setattr(service, "_deliver", deliver)
    assert await service.dispatch_many(session, _alerts(5)) == 5
    assert reads == 1
    assert await service.dispatch_many(session, _alerts(5)) == 0  # each alert fires once


async def test_rate_limited_delivery_waits_and_retries(session, monkeypatch, sleeps):
    await _channel(session)
    tries: list[str] = []

    async def deliver(channel, event_type, title, body, link, http):
        tries.append(title)
        if len(tries) == 1:
            raise _http_error(429, {"retry-after": "7"})

    monkeypatch.setattr(service, "_deliver", deliver)
    assert await service.dispatch_many(session, _alerts(1)) == 1
    assert tries == ["t0", "t0"] and sleeps == [7.0]


def test_retry_only_when_the_message_was_clearly_not_accepted():
    assert service._retry_delay(_http_error(429, {"retry-after": "9999"}), 1) == 30.0
    assert service._retry_delay(httpx.ConnectError("x"), 2) == 2.0
    assert service._retry_delay(_http_error(500), 1) is None
    assert service._retry_delay(httpx.ReadTimeout("x"), 1) is None


async def test_undelivered_alert_is_released_and_a_partly_delivered_one_is_not(
    session, monkeypatch
):
    await _channel(session, "down", ("finding.high", "run.failed"))
    await _channel(session, "up", ("run.failed",))

    async def deliver(channel, *a):
        if channel.name == "down":
            raise _http_error(500)

    monkeypatch.setattr(service, "_deliver", deliver)
    alerts = [Alert("lost", "finding.high", "t", "b"), Alert("seen", "run.failed", "t", "b")]
    assert await service.dispatch_many(session, alerts) == 1
    assert (await session.scalars(select(NotificationSent.event_key))).all() == ["seen"]


async def test_dead_channel_is_abandoned_for_the_rest_of_the_batch(session, monkeypatch):
    await _channel(session)
    tries = 0

    async def deliver(*a):
        nonlocal tries
        tries += 1
        raise _http_error(500)

    monkeypatch.setattr(service, "_deliver", deliver)
    assert await service.dispatch_many(session, _alerts(50)) == 0
    assert tries == service._CHANNEL_FAILURE_LIMIT


# --- #34 / #35: queries ---------------------------------------------------------------------------


async def test_fleet_cost_cache_is_bounded(session):
    api_app._fleet_cost_cache.clear()
    for days in range(1, 80):
        await api_app.fleet_cost_metrics(days=days, limit=50, session=session)
    assert len(api_app._fleet_cost_cache) <= api_app._FLEET_COST_CACHE_MAX
    api_app._fleet_cost_cache.clear()


def test_fleet_cost_is_aggregated_in_postgres():
    sql = str(repository._fleet_cost_stmt(NOW).compile(dialect=postgresql.dialect()))
    assert "percentile_cont" in sql and "GROUP BY workflow_runs.workflow_id" in sql


# --- #36: one SHA per ref per campaign ------------------------------------------------------------


async def test_a_moving_tag_pins_every_file_and_repo_to_one_sha():
    lookups = 0

    class GH:
        async def list_workflow_files(self, owner, repo):
            return ["a.yml", "b.yml"]

        async def get_file(self, owner, repo, path):
            uses = "      - uses: acme/tool@v1\n      - uses: acme/tool/sub@v1\n"
            return {"text": f"on: push\njobs:\n  j:\n    steps:\n{uses}", "sha": "blob"}

        async def is_immutable_release(self, *a, **kw):
            return False

        async def get_commit_sha(self, *a):
            nonlocal lookups
            lookups += 1
            return f"{lookups:040x}"  # the tag "moves" on every lookup

    edits, resolved = await dry_run_repo(GH(), "acme", "one")
    more, _ = await dry_run_repo(GH(), "acme", "two", known=resolved)
    assert lookups == 1
    assert len(edits) == len(more) == 2
    assert all(e.new_text.count(f"{1:040x}") == 2 for e in edits + more)


async def test_immutable_release_lookup_uses_the_etag_cache():
    conditional: list[bool] = []

    def handler(req: httpx.Request) -> httpx.Response:
        conditional.append("if-none-match" in req.headers)
        if conditional[-1]:
            return httpx.Response(304)
        return httpx.Response(200, json={"immutable": True}, headers={"etag": '"x"'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        gh = GitHubClient("tok", client=client)
        assert await gh.is_immutable_release("acme", "tool", "v1") is True
        assert await gh.is_immutable_release("acme", "tool", "v1") is True
    assert conditional == [False, True]


# --- #37 / #38 / #39: hardening -------------------------------------------------------------------


@pytest.mark.parametrize(
    "ip",
    [
        "100.100.100.200",  # carrier-grade NAT range; Alibaba Cloud metadata
        "169.254.169.254",
        "10.0.0.1",
        "127.0.0.1",
        "224.0.0.1",
        "::1",
        "::ffff:10.0.0.1",
        "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
        "2002:a9fe:a9fe::",  # 6to4 of 169.254.169.254
        "not-an-ip",
    ],
)
def test_non_public_destinations_are_blocked(ip):
    assert service._is_public(ip) is False


@pytest.mark.parametrize("ip", ["8.8.8.8", "2606:4700:4700::1111", "64:ff9b::808:808"])
def test_public_destinations_are_allowed(ip):
    assert service._is_public(ip) is True


async def test_slack_text_cannot_mention_or_disguise_links(monkeypatch):
    sent: dict = {}

    async def fake_post(http, url, *, json):
        sent.update(json)

    monkeypatch.setattr(service, "_pinned_post", fake_post)
    await service._send_slack("https://x", "<!channel>", "a & <https://evil|ok>", None)
    assert sent["text"] == "*&lt;!channel&gt;*\na &amp; &lt;https://evil|ok&gt;"


async def test_recorder_redacts_tokens_in_bodies(tmp_path):
    token = "ghs_" + "A1b2" * 9
    body = {"token": token, "note": f"clone https://x:{token}@github.com", "expires_at": "2026"}
    transport = httpx.MockTransport(lambda r: httpx.Response(201, json=body))
    async with httpx.AsyncClient(transport=transport) as client:
        install_recorder(client, str(tmp_path))
        await client.post("https://api.github.com/app/installations/1/access_tokens")
    (cassette,) = tmp_path.glob("*.json")
    text = cassette.read_text(encoding="utf-8")
    assert token not in text
    assert json.loads(json.loads(text)["response"]["body"])["expires_at"] == "2026"
