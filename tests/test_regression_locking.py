"""Regression checks on a real Postgres: workers that race, and the migration's data step. SQLite
runs one writer at a time, so this needs a migrated, empty Postgres: CI's migrations job provides
one. Skipped everywhere else."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from actionsplane.db.models import (
    AcceptedRegression,
    CampaignFinding,
    Installation,
    RegressionCheck,
    Repo,
)
from actionsplane.regressions import store

URL = os.environ.get("ACTIONSPLANE_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="ACTIONSPLANE_TEST_POSTGRES_URL is not set")


@pytest.fixture
async def maker():
    engine = create_async_engine(URL, pool_size=20)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    async with maker() as s:
        s.add(Installation(id=1, account_login="acme", account_type="User", installed_at=now))
        await s.flush()
        s.add(Repo(id=1, installation_id=1, owner="acme", name="web", watched=True))
        await s.commit()
    yield maker
    async with maker() as s:
        for table in (AcceptedRegression, RegressionCheck, Repo, Installation):
            await s.execute(delete(table))
        await s.commit()
    await engine.dispose()


async def _request(maker) -> RegressionCheck:
    async with maker() as s:
        check = await store.request(s, 1, 7)
        await s.commit()
        return check


async def _claim(maker, check_id: int) -> RegressionCheck | None:
    async with maker() as s:
        return await store.claim(s, check_id)


async def test_requests_at_once_are_all_counted_on_one_row(maker):
    checks = await asyncio.gather(*[_request(maker) for _ in range(8)])
    assert len({c.id for c in checks}) == 1
    assert max(c.requests for c in checks) == 8


async def test_workers_claiming_at_once_get_it_once(maker):
    check = await _request(maker)
    claims = await asyncio.gather(*[_claim(maker, check.id) for _ in range(8)])
    assert len([c for c in claims if c is not None]) == 1


async def test_a_request_during_a_check_keeps_it_due(maker):
    claimed = await _claim(maker, (await _request(maker)).id)
    await _request(maker)
    assert await _claim(maker, claimed.id) is None  # still running
    async with maker() as s:
        await store.finish(s, claimed)
    assert await _claim(maker, claimed.id) is not None


async def test_accepting_at_once_is_recorded_once(maker):
    check = await _request(maker)

    async def accept(who: str) -> bool:
        async with maker() as s:
            done = await store.accept(s, check, fingerprint="f", reason="r", actor=who)
            await s.commit()
            return done

    assert sum(await asyncio.gather(*[accept(f"p{i}") for i in range(6)])) == 1


async def test_prs_on_one_commit_post_one_at_a_time(maker):
    """GitHub keeps one check per commit, so the second has to see what the first one saved."""
    await _request(maker)
    order = []

    async def post(who: str) -> None:
        async with maker() as s:
            seen = await store.on_commit(s, 1, "abc")
            order.append((who, [c.check_run_id for c in seen]))
            await asyncio.sleep(0.2)
            if not seen:
                await s.execute(text("UPDATE regression_checks SET head_sha='abc', check_run_id=5"))
            await s.commit()

    await asyncio.gather(post("a"), post("b"))
    assert [seen for _, seen in order] == [[], [5]]


def _alembic(*args: str) -> None:
    env = {**os.environ, "ACTIONSPLANE_DATABASE_URL": URL}
    done = subprocess.run(
        [sys.executable, "-m", "alembic", *args], env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr


async def test_upgrading_protects_what_campaigns_fixed_before(maker):
    now = datetime.now(UTC)
    await asyncio.to_thread(_alembic, "downgrade", "0017_campaign_targets_retry_at")
    try:
        async with maker() as s:
            await s.execute(
                text(
                    "INSERT INTO campaigns (id, name, operation, status, created_at) "
                    "VALUES (1, 'fix', 'pin-shas', 'completed', :now)"
                ),
                {"now": now},
            )
            for name, resolved in (("fixed", now), ("open", None)):
                row = {"f": name, "now": now, "resolved": resolved}
                await s.execute(
                    text(
                        "INSERT INTO audit_findings (repo_id, finding_type, severity, message, "
                        "fingerprint, first_seen_at, last_seen_at, resolved_at) "
                        "VALUES (1, 'unpinned_action', 'high', 'm', :f, :now, :now, :resolved)"
                    ),
                    row,
                )
                await s.execute(
                    text(
                        "INSERT INTO campaign_findings (campaign_id, repo_id, finding_type, "
                        "severity, fingerprint) VALUES (1, 1, 'unpinned_action', 'high', :f)"
                    ),
                    row,
                )
            await s.commit()
    finally:
        await asyncio.to_thread(_alembic, "upgrade", "head")
    async with maker() as s:
        stmt = select(CampaignFinding.fingerprint, CampaignFinding.verified_at)
        verified = {f: at is not None for f, at in await s.execute(stmt)}
        for table in ("campaign_findings", "audit_findings", "campaigns"):
            await s.execute(text(f"DELETE FROM {table}"))
        await s.commit()
    assert verified == {"fixed": True, "open": False}
