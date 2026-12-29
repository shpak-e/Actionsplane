"""The campaign work list, and every move a target makes through it (ADR-0002).

The list *is* the ``campaign_targets`` table: a target that is ``pending`` waits for its preview and
one that is ``queued`` waits for its PR. Worker jobs carry no payload, they just claim whatever is
due, so a lost Redis or a restarted worker loses nothing.

Locking: anything that changes a campaign's status locks the campaign row first, so the last
two repos finishing together can't each see the other as still running and leave it unfinished.
Several target rows are always locked in id order.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from actionsplane.db.models import Campaign, CampaignTarget, Repo
from actionsplane.models.enums import CampaignStatus, TargetStatus

log = logging.getLogger(__name__)

# What a claim turns a waiting target into. Its inverse puts an unfinished one back.
RUNNING = {
    TargetStatus.PENDING: TargetStatus.PREVIEWING,
    TargetStatus.QUEUED: TargetStatus.OPENING,
}
WAITING = {running: waiting for waiting, running in RUNNING.items()}

# How long a claim lasts. Must exceed the time a worker may spend on one repo
# (``campaigns.TARGET_TIMEOUT``), or two workers could open the same PR.
CLAIM_TTL = timedelta(minutes=12)

# A repo whose worker died this many times in a row is probably what kills it.
MAX_INTERRUPTIONS = 3


def _due():
    return or_(CampaignTarget.retry_at.is_(None), CampaignTarget.retry_at <= datetime.now(UTC))


async def lock_campaign(session: AsyncSession, campaign_id: int) -> Campaign:
    """The campaign, freshly read and locked until the transaction ends."""
    stmt = (
        select(Campaign)
        .where(Campaign.id == campaign_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (await session.scalars(stmt)).one()


async def claim(
    session: AsyncSession,
    waiting: TargetStatus,
    *,
    admit: Callable[[CampaignTarget], Awaitable[bool]] | None = None,
) -> CampaignTarget | None:
    """Take one due target, or None. ``admit`` may still refuse a target (it stays waiting).

    The campaign is picked at random, so a 500-repo campaign can't hold up someone's one-repo fix.
    """
    due = (CampaignTarget.status == waiting.value, _due())
    campaign_ids = list(
        await session.scalars(select(CampaignTarget.campaign_id).where(*due).distinct())
    )
    random.shuffle(campaign_ids)
    for campaign_id in campaign_ids:
        target = await session.scalar(
            select(CampaignTarget)
            .where(CampaignTarget.campaign_id == campaign_id, *due)
            .order_by(CampaignTarget.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if target is None or (admit is not None and not await admit(target)):
            continue
        target.status = RUNNING[waiting].value
        target.retry_at = datetime.now(UTC) + CLAIM_TTL
        await session.commit()
        return target
    await session.rollback()
    return None


async def has_due_work(session: AsyncSession) -> bool:
    stmt = select(CampaignTarget.id).where(
        CampaignTarget.status.in_([w.value for w in RUNNING]), _due()
    )
    return (await session.scalar(stmt.limit(1))) is not None


async def _still_claimed(session: AsyncSession, target: CampaignTarget) -> bool:
    """False if this claim ran out and the target has moved on without us. The claim's expiry is
    what tells it apart from a later claim on the same target."""
    stmt = (
        select(CampaignTarget.id)
        .where(
            CampaignTarget.id == target.id,
            CampaignTarget.status == target.status,
            CampaignTarget.retry_at == target.retry_at,
        )
        .with_for_update()
    )
    return (await session.scalar(stmt)) is not None


async def finish(
    session: AsyncSession, campaign: Campaign, target: CampaignTarget, **outcome
) -> bool:
    """Record how a claimed target ended. The caller holds the campaign lock and commits, and tells
    the operators if this returns True: a round of PRs is done.

    A PR is recorded no matter what, because it exists. Anything else only counts while the claim
    does.
    """
    if "pr_url" not in outcome and not await _still_claimed(session, target):
        log.warning("campaign %s, repo %s: result came too late", campaign.id, target.repo_id)
        return False
    cleared = {"error": None, "retry_at": None, "interruptions": 0}
    await _set(session, [target.id], **{**cleared, **outcome})
    return await _refresh_status(session, campaign)


async def release(
    session: AsyncSession,
    target: CampaignTarget,
    *,
    retry_at: datetime | None = None,
    interruptions: int = 0,
) -> None:
    """Put an unfinished target back in line, or leave it stopped if someone pressed Stop."""
    campaign = await lock_campaign(session, target.campaign_id)
    if await _still_claimed(session, target):
        stopped = campaign.status == CampaignStatus.STOPPED.value
        status = TargetStatus.STOPPED if stopped else WAITING[TargetStatus(target.status)]
        await _set(
            session,
            [target.id],
            status=status.value,
            retry_at=None if stopped else retry_at,
            interruptions=interruptions,
        )
        await _refresh_status(session, campaign)
    await session.commit()


async def requeue_abandoned(session: AsyncSession) -> list[Campaign]:
    """Put back targets whose worker died: still marked as running after their claim ran out.
    Returns the campaigns whose round of PRs ended because their last repo was given up on."""
    done = []
    stmt = (
        select(CampaignTarget)
        .where(CampaignTarget.status.in_([r.value for r in WAITING]), _due())
        .execution_options(populate_existing=True)
    )
    for target in list(await session.scalars(stmt)):
        times = target.interruptions + 1
        log.warning(
            "a worker died on campaign %s, repo %s (%d in a row)",
            target.campaign_id,
            target.repo_id,
            times,
        )
        if times < MAX_INTERRUPTIONS:
            await release(session, target, interruptions=times)
            continue
        preview = target.status == TargetStatus.PREVIEWING.value
        campaign = await lock_campaign(session, target.campaign_id)
        if await finish(
            session,
            campaign,
            target,
            status=(TargetStatus.FAILED if preview else TargetStatus.CONFLICT).value,
            error=f"the background worker stopped {times} times while working on this repo",
        ):
            done.append(campaign)
        await session.commit()
    return done


async def hold_installation(
    session: AsyncSession, installation_id: int, *, until: datetime
) -> None:
    """GitHub is rate-limiting one installation: hold back everything waiting for its repos."""
    repos = select(Repo.id).where(Repo.installation_id == installation_id)
    ids = await _lock_targets(
        session,
        CampaignTarget.status.in_([w.value for w in RUNNING]),
        CampaignTarget.repo_id.in_(repos),
        or_(CampaignTarget.retry_at.is_(None), CampaignTarget.retry_at < until),
    )
    await _set(session, ids, retry_at=until)
    await session.commit()


# --- what a person can ask for. Each leaves the commit to the caller. -----------------------------


class PreviewsRunningError(Exception):
    """PRs were requested before every repo had been previewed."""


async def queue_prs(session: AsyncSession, campaign_id: int) -> int:
    """Queue a PR for every previewed repo with changes. Returns how many; repos that are already
    queued, running or done are left alone, so asking twice is harmless."""
    campaign = await lock_campaign(session, campaign_id)
    mine = CampaignTarget.campaign_id == campaign_id
    previewing = select(CampaignTarget.id).where(
        mine, CampaignTarget.status.in_([TargetStatus.PENDING.value, TargetStatus.PREVIEWING.value])
    )
    if await session.scalar(previewing.limit(1)):
        raise PreviewsRunningError("the preview is still running; wait for it to finish")
    ids = await _lock_targets(
        session,
        mine,
        CampaignTarget.status.in_([TargetStatus.DRY_RUN_OK.value, TargetStatus.STOPPED.value]),
        CampaignTarget.diff_preview.is_not(None),
    )
    await _restart(session, campaign, ids, TargetStatus.QUEUED)
    return len(ids)


async def queue_retry(session: AsyncSession, campaign_id: int) -> tuple[int, int]:
    """Queue every failed repo again, from the step that failed. Returns (previews, PRs)."""
    campaign = await lock_campaign(session, campaign_id)
    mine = CampaignTarget.campaign_id == campaign_id
    prs = await _lock_targets(session, mine, CampaignTarget.status == TargetStatus.CONFLICT.value)
    previews = await _lock_targets(
        session,
        mine,
        CampaignTarget.status.in_([TargetStatus.FAILED.value, TargetStatus.STOPPED.value]),
        CampaignTarget.diff_preview.is_(None),
    )
    await _restart(session, campaign, prs, TargetStatus.QUEUED)
    await _restart(session, campaign, previews, TargetStatus.PENDING)
    return len(previews), len(prs)


async def stop(session: AsyncSession, campaign_id: int) -> int | None:
    """Stop every repo that is still waiting and return how many, or None if the campaign wasn't
    running. A repo being worked on right now is finished."""
    campaign = await lock_campaign(session, campaign_id)
    if campaign.status not in (CampaignStatus.PENDING.value, CampaignStatus.APPLYING.value):
        return None
    ids = await _lock_targets(
        session,
        CampaignTarget.campaign_id == campaign_id,
        CampaignTarget.status.in_([w.value for w in RUNNING]),
    )
    await _set(session, ids, status=TargetStatus.STOPPED.value, retry_at=None)
    # Set directly, not worked out: a repo still running must see it if it has to go back in line.
    campaign.status = CampaignStatus.STOPPED.value
    return len(ids)


async def _restart(
    session: AsyncSession, campaign: Campaign, ids: list[int], status: TargetStatus
) -> None:
    if not ids:
        return
    await _set(session, ids, status=status.value, error=None, retry_at=None)
    campaign.status = CampaignStatus.PENDING.value  # no longer stopped
    if status == TargetStatus.QUEUED:
        campaign.opening_prs = True
    await _refresh_status(session, campaign)


async def _lock_targets(session: AsyncSession, *where) -> list[int]:
    stmt = select(CampaignTarget.id).where(*where).order_by(CampaignTarget.id).with_for_update()
    return list(await session.scalars(stmt))


async def _set(session: AsyncSession, ids: list[int], **values) -> None:
    await session.execute(
        update(CampaignTarget)
        .where(CampaignTarget.id.in_(ids))
        .values(**values)
        .execution_options(synchronize_session=False)
    )


async def _refresh_status(session: AsyncSession, campaign: Campaign) -> bool:
    """Work the campaign's status out from its targets. True if that ends a round of PRs."""
    stmt = select(CampaignTarget.status).where(CampaignTarget.campaign_id == campaign.id).distinct()
    targets = set(await session.scalars(stmt))
    campaign.status = _overall(targets, campaign).value
    if not campaign.opening_prs or targets & {*RUNNING, *WAITING}:
        return False
    campaign.opening_prs = False
    return campaign.status in (CampaignStatus.APPLIED.value, CampaignStatus.FAILED.value)


def _overall(targets: set[str], campaign: Campaign) -> CampaignStatus:
    opening = targets & {TargetStatus.QUEUED, TargetStatus.OPENING}
    previewing = targets & {TargetStatus.PENDING, TargetStatus.PREVIEWING}
    if (opening or previewing) and campaign.status == CampaignStatus.STOPPED:
        return CampaignStatus.STOPPED  # finishing the repos that were already running
    if opening:
        return CampaignStatus.APPLYING
    if previewing:
        return CampaignStatus.PENDING
    if TargetStatus.STOPPED in targets:
        return CampaignStatus.STOPPED
    if targets and targets <= {TargetStatus.FAILED, TargetStatus.CONFLICT}:
        return CampaignStatus.FAILED
    if targets <= {TargetStatus.DRY_RUN_OK, TargetStatus.FAILED}:
        # If PRs were asked for, every repo turned out to be fixed already.
        return CampaignStatus.APPLIED if campaign.opening_prs else CampaignStatus.DRY_RUN_OK
    return CampaignStatus.APPLIED
