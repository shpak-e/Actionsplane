"""Workers racing for the same regression check. SQLite runs one writer at a time, so this needs a
migrated, empty Postgres: CI's migrations job provides one. Skipped everywhere else."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from actionsplane.db.models import AcceptedRegression, Installation, RegressionCheck, Repo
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
