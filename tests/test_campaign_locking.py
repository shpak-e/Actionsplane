"""The campaign queue under real concurrency. SQLite ignores row locks, so this needs a migrated,
empty Postgres: CI's migrations job provides one. Skipped everywhere else."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from actionsplane.db.models import Campaign, CampaignTarget, Installation, Repo
from actionsplane.executor import campaign_queue
from actionsplane.models.enums import TargetStatus

URL = os.environ.get("ACTIONSPLANE_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="ACTIONSPLANE_TEST_POSTGRES_URL is not set")
REPOS = 8


@pytest.fixture
async def maker():
    engine = create_async_engine(URL, pool_size=20)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    async with maker() as s:
        s.add(Installation(id=1, account_login="acme", account_type="User", installed_at=now))
        await s.flush()
        for i in range(1, REPOS + 1):
            s.add(Repo(id=i, installation_id=1, owner="acme", name=f"r{i}", watched=True))
        campaign = Campaign(
            name="c", operation="pin-shas", status="applying", opening_prs=True, created_at=now
        )
        s.add(campaign)
        await s.flush()
        for i in range(1, REPOS + 1):
            s.add(CampaignTarget(campaign_id=campaign.id, repo_id=i, status="queued"))
        await s.commit()
    yield maker
    async with maker() as s:
        for table in (CampaignTarget, Campaign, Repo, Installation):
            await s.execute(delete(table))
        await s.commit()
    await engine.dispose()


async def _claim(maker) -> CampaignTarget:
    async with maker() as s:
        target = await campaign_queue.claim(s, TargetStatus.QUEUED)
        assert target is not None
        return target


async def _finish(maker, target: CampaignTarget) -> bool:
    async with maker() as s:
        campaign = await campaign_queue.lock_campaign(s, target.campaign_id)
        done = await campaign_queue.finish(s, campaign, target, status="conflict", error="x")
        await asyncio.sleep(0.05)  # long enough for the others to be waiting on the lock
        await s.commit()
        return done


async def test_lanes_claiming_at_once_get_different_repos(maker):
    targets = await asyncio.gather(*[_claim(maker) for _ in range(REPOS)])
    assert len({t.id for t in targets}) == REPOS


async def test_repos_finishing_at_once_end_the_campaign_exactly_once(maker):
    targets = await asyncio.gather(*[_claim(maker) for _ in range(REPOS)])
    done = await asyncio.gather(*[_finish(maker, t) for t in targets])
    assert sorted(done) == [False] * (REPOS - 1) + [True]
    async with maker() as s:
        assert (await s.scalars(select(Campaign.status))).all() == ["failed"]


async def test_cleaning_up_dead_claims_does_not_deadlock_with_late_results(maker):
    for _ in range(REPOS):
        await _claim(maker)
    async with maker() as s:
        await s.execute(update(CampaignTarget).values(retry_at=datetime(2020, 1, 1, tzinfo=UTC)))
        await s.commit()
        late = list(await s.scalars(select(CampaignTarget)))

    async def requeue():
        async with maker() as s:
            await campaign_queue.requeue_abandoned(s)

    async with asyncio.timeout(20):
        await asyncio.gather(requeue(), requeue(), *[_finish(maker, t) for t in late])
    async with maker() as s:
        statuses = set(await s.scalars(select(CampaignTarget.status)))
    assert statuses <= {"queued", "conflict"}
