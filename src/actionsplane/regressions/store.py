"""Which pull requests need their regression check run, and what the last one said.

A check is due while ``requests`` is ahead of ``handled``. Whoever wants one asks for it here; a
worker claims it, runs it and marks the requests it saw as handled. That keeps three promises:

- nothing is lost: a request outlives a crashed worker, a failed GitHub call and a lost queue job;
- one check per PR runs at a time, so an older answer can't land on top of a newer one;
- a push or a setting that changes during a check makes it run once more.

A transaction that asks for several checks does it in the order of their PR numbers, so two of them
can't wait for each other.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from actionsplane.db.models import (
    AcceptedRegression,
    CampaignFinding,
    CampaignTarget,
    RegressionCheck,
    Repo,
)
from actionsplane.models.enums import TargetStatus

# How long one check may take, how long to report a failure on the PR, and when a worker that holds
# a check is assumed dead.
CHECK_TIMEOUT = 240  # seconds
REPORT_TIMEOUT = 30
CLAIM_TTL = CHECK_TIMEOUT + REPORT_TIMEOUT + 30

_FIRST_RETRY = 15  # seconds, doubled after every failure in a row
_MAX_RETRY = 3600


async def protected_types(session: AsyncSession, repo_ids: Iterable[int]) -> dict[int, list[str]]:
    """Per repo, the finding types that can regress: a campaign's PR was merged there, and an audit
    confirmed that it closed a finding of that type."""
    stmt = (
        select(CampaignFinding.repo_id, CampaignFinding.finding_type)
        .join(
            CampaignTarget,
            and_(
                CampaignTarget.campaign_id == CampaignFinding.campaign_id,
                CampaignTarget.repo_id == CampaignFinding.repo_id,
            ),
        )
        .where(
            CampaignFinding.verified_at.is_not(None),
            CampaignTarget.status == TargetStatus.PR_MERGED.value,
        )
        .distinct()
    )
    found: dict[int, list[str]] = {repo_id: [] for repo_id in repo_ids}
    for repo_id, finding_type in await session.execute(stmt):
        if repo_id in found:
            found[repo_id].append(finding_type)
    return {repo_id: sorted(types) for repo_id, types in found.items()}


async def request(session: AsyncSession, repo_id: int, pr_number: int) -> RegressionCheck:
    """Ask for a PR's check to be run (again). The caller commits, then queues it."""
    insert = sqlite_insert if session.bind.dialect.name == "sqlite" else pg_insert
    stmt = insert(RegressionCheck).values(
        repo_id=repo_id, pr_number=pr_number, open=True, requests=1, handled=0, attempts=0
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["repo_id", "pr_number"],
        set_={
            "open": True,
            "requests": RegressionCheck.requests + 1,
            "attempts": 0,
            "retry_at": None,
        },
    ).returning(RegressionCheck)
    options = {"populate_existing": True}
    return (await session.scalars(stmt, execution_options=options)).one()


async def request_all_open(session: AsyncSession, repo_id: int) -> list[RegressionCheck]:
    """Ask again for every open PR of a repo, because a setting changed."""
    return await _request_where(session, repo_id)


async def request_on_commit(
    session: AsyncSession, repo_id: int, head_sha: str, *, but: int | None = None
) -> list[RegressionCheck]:
    """Ask again for the open PRs at one commit (except PR ``but``): they share a check on GitHub,
    so what one of them says there depends on the others."""
    where = [RegressionCheck.head_sha == head_sha]
    if but is not None:
        where.append(RegressionCheck.pr_number != but)
    return await _request_where(session, repo_id, *where)


async def request_after_push(
    session: AsyncSession, repo_id: int, branch: str
) -> list[RegressionCheck]:
    """The workflows on ``branch`` changed: ask again for the PRs into it whose answer depends on
    that. A problem that is on the base branch too is never the PR's.

    A check that is due may be running, and have looked at the branch already. What its row says is
    from the time before, so that one is always asked for again.
    """
    stmt = select(RegressionCheck).where(
        RegressionCheck.repo_id == repo_id,
        RegressionCheck.open.is_(True),
        or_(
            RegressionCheck.base_ref == branch,
            RegressionCheck.requests > RegressionCheck.handled,
        ),
    )
    checks = (await session.scalars(stmt.order_by(RegressionCheck.pr_number))).all()
    return [
        await request(session, repo_id, c.pr_number)
        for c in checks
        if c.excused or c.regressions or c.requests > c.handled
    ]


async def _request_where(
    session: AsyncSession, repo_id: int, *where: ColumnElement[bool]
) -> list[RegressionCheck]:
    stmt = select(RegressionCheck.pr_number).where(
        RegressionCheck.repo_id == repo_id, RegressionCheck.open.is_(True), *where
    )
    numbers = (await session.scalars(stmt.order_by(RegressionCheck.pr_number))).all()
    return [await request(session, repo_id, n) for n in numbers]


async def request_stale(
    session: AsyncSession, repo: Repo, pulls: list[dict], protected: list[str]
) -> list[RegressionCheck]:
    """Given a repo's open PRs on GitHub: ask for the checks that are missing or whose answer may
    have changed. A PR that isn't in the list may be closed, or may have been opened since: its
    check finds out."""
    stmt = select(RegressionCheck).where(RegressionCheck.repo_id == repo.id)
    known = {c.pr_number: c for c in (await session.scalars(stmt)).all() if c.open}
    listed = {pull["number"]: pull for pull in pulls}
    stale = []
    for number in sorted(known.keys() | listed.keys()):
        check, pull = known.get(number), listed.get(number)
        if check is None or (
            check.requests == check.handled  # otherwise it's already on its way
            and (
                pull is None
                or check.error is not None
                or check.head_sha != pull["head"]["sha"]
                or check.base_ref != pull["base"]["ref"]
                or check.blocking != repo.block_regressions
                or check.protected != protected
            )
        ):
            stale.append(await request(session, repo.id, number))
    return stale


async def close(session: AsyncSession, repo_id: int, pr_number: int) -> None:
    """The PR was merged or closed: nothing to check until it's reopened."""
    await session.execute(
        update(RegressionCheck)
        .where(RegressionCheck.repo_id == repo_id, RegressionCheck.pr_number == pr_number)
        .values(open=False, left_sha=RegressionCheck.head_sha)
    )


async def list_left(session: AsyncSession, *, limit: int) -> list[RegressionCheck]:
    """Checks of PRs that left a commit where another PR may still show their regressions."""
    stmt = select(RegressionCheck).where(RegressionCheck.left_sha.is_not(None))
    return list((await session.scalars(stmt.order_by(RegressionCheck.id).limit(limit))).all())


async def free_left(session: AsyncSession, repo_id: int, pr_number: int) -> list[RegressionCheck]:
    """Ask again for the PRs on the commit that this one left, if it left one. Commits.

    In two steps, because of the order of requests; a crash in between only repeats the first.
    """
    this = and_(RegressionCheck.repo_id == repo_id, RegressionCheck.pr_number == pr_number)
    left = await session.scalar(select(RegressionCheck.left_sha).where(this))
    if left is None:
        return []
    others = await request_on_commit(session, repo_id, left, but=pr_number)
    await session.commit()
    await session.execute(
        update(RegressionCheck).where(this, RegressionCheck.left_sha == left).values(left_sha=None)
    )
    await session.commit()
    return others


def _due(now: datetime) -> ColumnElement[bool]:
    return and_(
        RegressionCheck.open.is_(True),
        RegressionCheck.requests > RegressionCheck.handled,
        or_(RegressionCheck.retry_at.is_(None), RegressionCheck.retry_at <= now),
        or_(RegressionCheck.claimed_until.is_(None), RegressionCheck.claimed_until <= now),
    )


async def list_due(session: AsyncSession, *, limit: int) -> list[RegressionCheck]:
    stmt = select(RegressionCheck).where(_due(datetime.now(UTC))).order_by(RegressionCheck.id)
    return list((await session.scalars(stmt.limit(limit))).all())


async def claim(session: AsyncSession, check_id: int) -> RegressionCheck | None:
    """Take a check that is due; None if it isn't, or another worker has it. Commits."""
    now = datetime.now(UTC)
    stmt = (
        update(RegressionCheck)
        .where(RegressionCheck.id == check_id, _due(now))
        .values(claimed_until=now + timedelta(seconds=CLAIM_TTL))
        .returning(RegressionCheck)
        .execution_options(synchronize_session=False, populate_existing=True)
    )
    check = (await session.scalars(stmt)).one_or_none()
    await session.commit()
    return check


async def on_commit(session: AsyncSession, repo_id: int, head_sha: str) -> list[RegressionCheck]:
    """The checks last posted on one commit, of closed PRs too.

    Holds back anyone else who asks, until this transaction ends: GitHub keeps one check per commit,
    so only one PR at a time may work out what it says.
    """
    if session.bind.dialect.name == "postgresql":
        key = func.hashtextextended(f"regression:{repo_id}:{head_sha}", 0)
        await session.execute(select(func.pg_advisory_xact_lock(key)))
    stmt = (
        select(RegressionCheck)
        .where(RegressionCheck.repo_id == repo_id, RegressionCheck.head_sha == head_sha)
        .order_by(RegressionCheck.pr_number)
    )
    return list((await session.scalars(stmt)).all())


async def is_open(session: AsyncSession, check: RegressionCheck) -> bool:
    stmt = select(RegressionCheck.open).where(RegressionCheck.id == check.id)
    return bool(await session.scalar(stmt))


async def record_post(
    session: AsyncSession, claimed: RegressionCheck, *, head_sha: str, **values
) -> None:
    """Save what was posted on a commit, and which one that leaves behind. The caller commits."""
    moved = and_(RegressionCheck.head_sha.is_not(None), RegressionCheck.head_sha != head_sha)
    left = case((moved, RegressionCheck.head_sha), else_=RegressionCheck.left_sha)
    await session.execute(
        update(RegressionCheck)
        .where(RegressionCheck.id == claimed.id)
        .values(left_sha=left, head_sha=head_sha, **values)
    )


async def finish(session: AsyncSession, claimed: RegressionCheck, **result) -> None:
    """Save a finished check. Requests that came in meanwhile keep it due. Commits."""
    await session.execute(
        update(RegressionCheck)
        .where(RegressionCheck.id == claimed.id)
        .values(
            handled=claimed.requests,
            attempts=0,
            retry_at=None,
            claimed_until=None,
            **{"error": None, **result},
        )
    )
    await session.commit()


async def postpone(
    session: AsyncSession, claimed: RegressionCheck, *, error: str, until: datetime | None
) -> None:
    """Try a failed check again later: at ``until``, or a little later after every failure."""
    wait = timedelta(seconds=min(_FIRST_RETRY * 2 ** min(claimed.attempts, 10), _MAX_RETRY))
    await session.execute(
        update(RegressionCheck)
        .where(RegressionCheck.id == claimed.id)
        .values(
            attempts=RegressionCheck.attempts + 1,
            retry_at=until or datetime.now(UTC) + wait,
            claimed_until=None,
            error=error,
        )
    )
    await session.commit()


async def accept(
    session: AsyncSession, check: RegressionCheck, *, fingerprint: str, reason: str, actor: str
) -> bool:
    """Let one regression through in one PR. False if it already was."""
    insert = sqlite_insert if session.bind.dialect.name == "sqlite" else pg_insert
    stmt = (
        insert(AcceptedRegression)
        .values(
            repo_id=check.repo_id,
            pr_number=check.pr_number,
            fingerprint=fingerprint,
            reason=reason,
            accepted_by=actor,
            accepted_at=datetime.now(UTC),
        )
        .on_conflict_do_nothing(index_elements=["repo_id", "pr_number", "fingerprint"])
        .returning(AcceptedRegression.id)
    )
    return (await session.execute(stmt)).first() is not None


async def accepted_in(
    session: AsyncSession, repo_id: int, pr_number: int
) -> dict[str, AcceptedRegression]:
    """The regressions an operator accepted in this PR, by fingerprint."""
    stmt = select(AcceptedRegression).where(
        AcceptedRegression.repo_id == repo_id, AcceptedRegression.pr_number == pr_number
    )
    return {a.fingerprint: a for a in (await session.scalars(stmt)).all()}


async def accepted_in_open(
    session: AsyncSession,
) -> dict[tuple[int, int], dict[str, AcceptedRegression]]:
    """What was accepted in every open PR, by repo and PR number, then by fingerprint."""
    stmt = select(AcceptedRegression).join(
        RegressionCheck,
        and_(
            RegressionCheck.repo_id == AcceptedRegression.repo_id,
            RegressionCheck.pr_number == AcceptedRegression.pr_number,
            RegressionCheck.open.is_(True),
        ),
    )
    found: dict[tuple[int, int], dict[str, AcceptedRegression]] = {}
    for a in (await session.scalars(stmt)).all():
        found.setdefault((a.repo_id, a.pr_number), {})[a.fingerprint] = a
    return found


async def list_open(session: AsyncSession) -> list[tuple[RegressionCheck, Repo]]:
    """Open PRs of watched repos whose check found something or couldn't be run, newest first."""
    stmt = (
        select(RegressionCheck, Repo)
        .join(Repo, Repo.id == RegressionCheck.repo_id)
        .where(RegressionCheck.open.is_(True), Repo.watched.is_(True))
        .order_by(RegressionCheck.checked_at.desc(), RegressionCheck.id.desc())
    )
    rows = (await session.execute(stmt)).all()
    return [(check, repo) for check, repo in rows if check.regressions or check.error]
