"""Repository layer — async upsert + query helpers (plan §7, Phase 1).

Thin functions over the ORM so the ingestor/worker/API don't hand-roll SQL. Upserts use the
Postgres ``ON CONFLICT`` so replayed webhook deliveries (at-least-once) are idempotent — the
same run id simply updates the existing row. Queries return ORM instances; the API layer maps
them to response models.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import (
    Integer,
    and_,
    case,
    column,
    delete,
    func,
    null,
    or_,
    select,
    true,
    update,
    values,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from actionsplane.db.models import (
    Advisory,
    ApiToken,
    AuditFinding,
    Campaign,
    CampaignFinding,
    CampaignTarget,
    Installation,
    Lease,
    NotificationChannel,
    NotificationSent,
    ProcessedDelivery,
    Repo,
    TemplateBinding,
    Workflow,
    WorkflowJob,
    WorkflowRelation,
    WorkflowRun,
    WorkflowTemplate,
    WriteAuditLog,
)
from actionsplane.metrics.compute import percentile
from actionsplane.models.enums import FindingType, TargetStatus

# Postgres caps a statement at 65,535 bind parameters; an ``IN (...)`` over a whole fleet's worth
# of ids can approach that. Chunk id lists well under the ceiling and union the results in Python
# (review 4, NEW-4). 900 leaves ample headroom for the query's other params on either dialect.
_IN_CHUNK = 900
# Rows per multi-row INSERT. asyncpg caps a statement at 32,767 bind parameters, so an unchunked
# insert of N rows x 5 columns failed outright at ~6.5k rows (review 2026-11, P2 #31).
_INSERT_CHUNK = 500


def in_watched_repo(repo_id_col):
    """Predicate: the row's repo is not un-watched. Removing a repo only flips ``watched`` (rows are
    kept), so every fleet-wide read has to exclude them or a removed repo keeps showing up in
    radar, advisories, posture and campaign targets (review 2026-11, P2 #30)."""
    return repo_id_col.not_in(select(Repo.id).where(Repo.watched.is_(False)))


def _in_chunks[T](ids: Sequence[T], size: int = _IN_CHUNK) -> Iterator[list[T]]:
    """Yield ``ids`` in chunks small enough to stay under the DB's bind-parameter ceiling."""
    for i in range(0, len(ids), size):
        yield list(ids[i : i + size])


def _conflict_insert(session: AsyncSession):
    """Return the dialect-appropriate INSERT construct factory.

    ``ON CONFLICT ... DO UPDATE`` is dialect-specific. Postgres in production; sqlite for
    hermetic tests of the upsert paths. Both support ``DO UPDATE ... WHERE``, which the
    conditional run upsert relies on.
    """
    return sqlite_insert if session.bind.dialect.name == "sqlite" else pg_insert


async def _upsert(
    session: AsyncSession, model: type, values: dict[str, Any], pk: str = "id"
) -> None:
    """Insert ``values`` or, on PK conflict, update the non-PK columns."""
    stmt = _conflict_insert(session)(model).values(**values)
    update_cols = {c: stmt.excluded[c] for c in values if c != pk}
    stmt = stmt.on_conflict_do_update(index_elements=[pk], set_=update_cols)
    await session.execute(stmt)


async def upsert_repo(
    session: AsyncSession, values: dict[str, Any], *, installation_id: int
) -> None:
    await _upsert(session, Repo, {**values, "installation_id": installation_id})


def _run_upsert_where(stmt):
    """The strict ordering guard shared by the single- and batch-run upserts (review 3, 4a).

    Apply the update only when the incoming event is strictly newer, or exactly as new **and**
    actually changes ``status``/``conclusion`` (an equal-timestamp conclusion correction — the same
    nuance as the job gate). An identical redelivery matches nothing and writes 0 rows, so an idle
    repo churns no rows and dirties no indexes. Legacy rows (``updated_at IS NULL``) still update.
    """
    return or_(
        WorkflowRun.updated_at.is_(None),
        WorkflowRun.updated_at < stmt.excluded["updated_at"],  # strictly newer → apply
        and_(  # same timestamp, but a real status/conclusion change (correction) → apply
            WorkflowRun.updated_at == stmt.excluded["updated_at"],
            or_(
                WorkflowRun.status.is_distinct_from(stmt.excluded["status"]),
                WorkflowRun.conclusion.is_distinct_from(stmt.excluded["conclusion"]),
            ),
        ),
    )


async def upsert_workflow(session: AsyncSession, values: dict[str, Any]) -> None:
    """Upsert the ``workflows`` dimension row a run/finding references (its GitHub workflow id).

    Ingest must create this parent before inserting a run (FK ``workflow_runs.workflow_id`` →
    ``workflows.id``); only the seed did so previously, so every live run violated the constraint.
    Only the columns passed here are updated on conflict, so a later, sparser event never clobbers
    a richer stored row — and ``parsed_ast``/``last_modified_sha`` (owned by the audit sweep, which
    keys on ``workflow_relations`` not this table) are left untouched.
    """
    await _upsert(session, Workflow, values)


async def upsert_run(session: AsyncSession, values: dict[str, Any]) -> int:
    """Upsert a run, never letting a stale event overwrite a fresher row. Returns rows written.

    GitHub delivers ``workflow_run`` events at-least-once and out of order, so a late
    ``in_progress`` redelivery can arrive *after* the ``completed`` event for the same run id.
    An unconditional upsert would regress the row from completed back to in-progress. The run's
    ``updated_at`` (monotonic across GitHub state transitions) gates the update — see
    ``_run_upsert_where``. Staying in SQL keeps the check-and-write atomic under concurrency.
    """
    stmt = _conflict_insert(session)(WorkflowRun).values(**values)
    update_cols = {c: stmt.excluded[c] for c in values if c != "id"}
    stmt = stmt.on_conflict_do_update(
        index_elements=["id"], set_=update_cols, where=_run_upsert_where(stmt)
    )
    result = await session.execute(stmt)
    return result.rowcount


async def upsert_runs(session: AsyncSession, rows: list[dict[str, Any]]) -> int:
    """Batch-upsert many runs in ONE statement, same strict guard as ``upsert_run`` (review §5 H4).

    Reconcile replays every recent run for every repo each tick; a per-run statement is up to ~50k
    no-op statements (the guard writes 0 rows for unchanged runs, but the round trips still cost).
    A single multi-VALUES ``INSERT ... ON CONFLICT DO UPDATE ... WHERE`` collapses a repo's runs to
    one statement. Rows are de-duplicated by id first — Postgres refuses to let one ``ON CONFLICT``
    statement touch the same row twice. All rows must share the same columns (the caller ensures it,
    e.g. by dropping ``raw_payload`` uniformly). Returns rows actually written.
    """
    if not rows:
        return 0
    deduped = list({r["id"]: r for r in rows}.values())  # last snapshot of a repeated id wins
    stmt = _conflict_insert(session)(WorkflowRun).values(deduped)
    update_cols = {c: stmt.excluded[c] for c in deduped[0] if c != "id"}
    stmt = stmt.on_conflict_do_update(
        index_elements=["id"], set_=update_cols, where=_run_upsert_where(stmt)
    )
    result = await session.execute(stmt)
    return result.rowcount


async def upsert_installation(session: AsyncSession, values: dict[str, Any]) -> None:
    await _upsert(session, Installation, values)


# workflow_job lifecycle order. GitHub's job payloads carry no monotonic timestamp (unlike the
# run's updated_at), so ordering is gated on the status itself: queued < in_progress < completed.
_JOB_STATUS_RANK: dict[str | None, int] = {
    "queued": 0,
    "waiting": 0,
    "pending": 0,
    "in_progress": 1,
    "completed": 2,
}


async def upsert_job(session: AsyncSession, values: dict[str, Any]) -> None:
    """Upsert a job, but never let a stale event regress a fresher row (Phase 5.4).

    ``workflow_job`` events are delivered at-least-once and out of order, and — unlike runs —
    the payload has no monotonic ``updated_at`` to gate on. Instead the job *status* is ranked
    (queued=0 < in_progress=1 < completed=2) and the conditional upsert only applies when the
    incoming rank is >= the stored rank: a late ``in_progress`` redelivery can't reopen a
    ``completed`` job, while an equal-rank ``completed`` redelivery still lands (that's how a
    conclusion update on an already-completed row gets through). The stored rank is computed
    inline with a CASE so no extra column is needed, and the whole check-and-write stays one
    atomic SQL statement — mirroring the run guard from migration 0008. Dialect-portable
    (``ON CONFLICT ... DO UPDATE ... WHERE`` on both PG and sqlite).
    """
    stmt = _conflict_insert(session)(WorkflowJob).values(**values)
    update_cols = {c: stmt.excluded[c] for c in values if c != "id"}
    incoming_rank = _JOB_STATUS_RANK.get(values.get("status"), 0)
    stored_rank = case(
        (WorkflowJob.status == "completed", 2),
        (WorkflowJob.status == "in_progress", 1),
        else_=0,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["id"], set_=update_cols, where=stored_rank <= incoming_rank
    )
    await session.execute(stmt)


async def list_jobs(session: AsyncSession, *, run_id: int) -> list[WorkflowJob]:
    # undefer raw_payload: the API serializes the step list out of it (deferred by default, H1).
    stmt = (
        select(WorkflowJob)
        .where(WorkflowJob.run_id == run_id)
        .options(undefer(WorkflowJob.raw_payload))
    )
    return list((await session.scalars(stmt)).all())


async def list_all_workflows(session: AsyncSession) -> list[Workflow]:
    """Every workflow row across all repos (used to map (repo_id, path) → workflow id)."""
    return list((await session.scalars(select(Workflow))).all())


async def fleet_cost_records(
    session: AsyncSession, *, since: datetime | None = None
) -> list[dict[str, Any]]:
    """Lightweight per-run records across the whole fleet for the cost/time view — derives run
    duration + queue time in SQL projection (no ``raw_payload``). The endpoint groups these by
    workflow to rank the longest-running / most-expensive workflows."""
    stmt = select(
        WorkflowRun.workflow_id,
        WorkflowRun.repo_id,
        WorkflowRun.conclusion,
        WorkflowRun.created_at,
        WorkflowRun.started_at,
        WorkflowRun.completed_at,
    ).where(WorkflowRun.workflow_id.is_not(None))
    if since is not None:
        stmt = stmt.where(WorkflowRun.created_at >= since)
    out: list[dict[str, Any]] = []
    for row in (await session.execute(stmt)).all():
        duration_s = queue_s = None
        if row.started_at and row.completed_at:
            duration_s = (row.completed_at - row.started_at).total_seconds()
        if row.created_at and row.started_at:
            queue_s = (row.started_at - row.created_at).total_seconds()
        out.append(
            {
                "workflow_id": row.workflow_id,
                "repo_id": row.repo_id,
                "conclusion": row.conclusion,
                "duration_s": duration_s,
                "queue_s": queue_s,
                "created_at": row.created_at,
            }
        )
    return out


def _fleet_cost_stmt(since: datetime):
    """Postgres per-workflow cost rollup. ``percentile_cont`` interpolates linearly, the same
    definition as ``metrics.percentile``."""
    duration = func.extract("epoch", WorkflowRun.completed_at - WorkflowRun.started_at)
    queue = func.extract("epoch", WorkflowRun.started_at - WorkflowRun.created_at)
    return (
        select(
            WorkflowRun.workflow_id,
            func.count().label("runs"),
            func.count().filter(WorkflowRun.conclusion == "failure").label("failures"),
            func.coalesce(func.sum(duration), 0).label("total_s"),
            func.count(duration).label("timed_runs"),
            func.percentile_cont(0.95).within_group(duration).label("p95_duration_s"),
            func.percentile_cont(0.95).within_group(queue).label("p95_queue_s"),
            func.max(WorkflowRun.created_at).label("last_run_at"),
        )
        .where(WorkflowRun.workflow_id.is_not(None), WorkflowRun.created_at >= since)
        .group_by(WorkflowRun.workflow_id)
    )


async def fleet_cost_rollup(session: AsyncSession, *, since: datetime) -> list[dict[str, Any]]:
    """One row of cost/time stats per workflow since ``since``.

    Aggregated in Postgres, so a 365-day window returns O(workflows) rows instead of loading every
    run into Python (review 2026-11, P2 #34). sqlite (tests) has no ``percentile_cont`` and folds
    the per-run records in Python to the same shape.
    """
    if session.bind.dialect.name == "postgresql":
        out = []
        for row in (await session.execute(_fleet_cost_stmt(since))).mappings():
            stats = dict(row)
            for key in ("total_s", "p95_duration_s", "p95_queue_s"):
                stats[key] = float(stats[key]) if stats[key] is not None else None
            out.append(stats)
        return out

    by_workflow: dict[int, list[dict[str, Any]]] = {}
    for rec in await fleet_cost_records(session, since=since):
        by_workflow.setdefault(rec["workflow_id"], []).append(rec)
    out = []
    for workflow_id, recs in by_workflow.items():
        durations = [r["duration_s"] for r in recs if r["duration_s"] is not None]
        queues = [r["queue_s"] for r in recs if r["queue_s"] is not None]
        out.append(
            {
                "workflow_id": workflow_id,
                "runs": len(recs),
                "failures": sum(1 for r in recs if r["conclusion"] == "failure"),
                "total_s": sum(durations),
                "timed_runs": len(durations),
                "p95_duration_s": percentile(durations, 95),
                "p95_queue_s": percentile(queues, 95),
                "last_run_at": max(
                    (r["created_at"] for r in recs if r["created_at"]), default=None
                ),
            }
        )
    return out


class LatestRun(NamedTuple):
    """The few run columns the Pipelines graph needs — deliberately *not* the whole ORM row, so
    the heavy ``raw_payload`` JSONB is never fetched for a status annotation (Phase 5.3 / review 3).
    """

    id: int
    workflow_id: int
    status: str | None
    conclusion: str | None
    run_number: int


_LATEST_RUN_COLS = (
    WorkflowRun.id,
    WorkflowRun.workflow_id,
    WorkflowRun.status,
    WorkflowRun.conclusion,
    WorkflowRun.run_number,
)


def _latest_runs_stmt(dialect: str, chunk: list[int]):
    """Build the newest-run-per-workflow query for one id chunk, dialect-appropriately (§5 H2).

    Postgres: a ``JOIN LATERAL (… ORDER BY created_at DESC LIMIT 1)`` fetches exactly ONE row per
    workflow via the ``(workflow_id, created_at DESC)`` index — O(workflows), not O(history), so it
    doesn't degrade as run history grows. sqlite (tests) has no LATERAL, so it falls back to the
    portable ``ROW_NUMBER()`` window; correctness is identical, only the row-read cost differs, and
    the hermetic suite exercises the same result shape.
    """
    if dialect == "postgresql":
        w = values(column("workflow_id", Integer), name="w").data([(i,) for i in chunk])
        newest = (
            select(*_LATEST_RUN_COLS)
            .where(WorkflowRun.workflow_id == w.c.workflow_id)
            .order_by(WorkflowRun.created_at.desc(), WorkflowRun.id.desc())  # id breaks ties
            .limit(1)
            .lateral("lr")
        )
        return select(
            newest.c.id,
            newest.c.workflow_id,
            newest.c.status,
            newest.c.conclusion,
            newest.c.run_number,
        ).select_from(w.join(newest, true()))
    rn = func.row_number().over(
        partition_by=WorkflowRun.workflow_id,
        order_by=(WorkflowRun.created_at.desc(), WorkflowRun.id.desc()),
    )
    ranked = select(*_LATEST_RUN_COLS, rn.label("rn")).where(WorkflowRun.workflow_id.in_(chunk))
    ranked = ranked.subquery()
    return select(
        ranked.c.id, ranked.c.workflow_id, ranked.c.status, ranked.c.conclusion, ranked.c.run_number
    ).where(ranked.c.rn == 1)


async def latest_runs_for(session: AsyncSession, workflow_ids: list[int]) -> dict[int, LatestRun]:
    """The most recent run per workflow id (by ``created_at``), for the given workflow ids.

    O(workflows) on Postgres via a lateral top-1 join; a portable window fallback on sqlite (see
    ``_latest_runs_stmt``). Only the status columns are selected — never ``raw_payload``. The id
    list is chunked under the bind-param ceiling (NEW-4), so a small fleet is still one query.
    Returns ``{workflow_id: LatestRun}``.
    """
    out: dict[int, LatestRun] = {}
    dialect = session.bind.dialect.name
    for chunk in _in_chunks(workflow_ids):
        stmt = _latest_runs_stmt(dialect, chunk)
        for row in (await session.execute(stmt)).all():
            out[row.workflow_id] = LatestRun(
                row.id, row.workflow_id, row.status, row.conclusion, row.run_number
            )
    return out


async def list_failing_jobs(session: AsyncSession, run_ids: list[int]) -> list[WorkflowJob]:
    """All failed jobs across the given runs, in one query, ordered ``(run_id, id)`` (review 3).

    Replaces the per-run job fetch behind the Pipelines "which step failed?" annotation: the caller
    groups by ``run_id`` and takes the first failing job per run. ``raw_payload`` is loaded (the
    step list lives there) but only for *failed* jobs of *failed* runs, so it stays bounded. The
    run-id list is chunked under the bind-param ceiling (NEW-4).
    """
    out: list[WorkflowJob] = []
    for chunk in _in_chunks(run_ids):
        stmt = (
            select(WorkflowJob)
            .where(WorkflowJob.run_id.in_(chunk), WorkflowJob.conclusion == "failure")
            .order_by(WorkflowJob.run_id, WorkflowJob.id)
            # undefer raw_payload: _failing_steps_for reads the step list out of it (H1).
            .options(undefer(WorkflowJob.raw_payload))
        )
        out.extend((await session.scalars(stmt)).all())
    return out


async def get_repo(session: AsyncSession, repo_id: int) -> Repo | None:
    return await session.get(Repo, repo_id)


async def list_repos(session: AsyncSession, *, watched_only: bool = True) -> list[Repo]:
    stmt = select(Repo)
    if watched_only:
        stmt = stmt.where(Repo.watched.is_(True))
    return list((await session.scalars(stmt)).all())


async def get_repo_by_owner_name(session: AsyncSession, owner: str, name: str) -> Repo | None:
    """Case-insensitive lookup — the add-repo flow keys on owner/name, not the GitHub numeric id."""
    stmt = select(Repo).where(
        func.lower(Repo.owner) == owner.lower(), func.lower(Repo.name) == name.lower()
    )
    return (await session.scalars(stmt)).first()


async def set_repo_watched(session: AsyncSession, repo_id: int, watched: bool) -> None:
    """Toggle a repo's watched flag — the soft add/remove for the fleet (no row deletion, so a
    webhook or reconcile sweep can't resurrect a removed repo: neither path writes ``watched``)."""
    await session.execute(update(Repo).where(Repo.id == repo_id).values(watched=watched))


async def set_block_regressions(session: AsyncSession, repo_id: int, enabled: bool) -> None:
    await session.execute(update(Repo).where(Repo.id == repo_id).values(block_regressions=enabled))


async def set_regression_error(session: AsyncSession, repo_id: int, error: str | None) -> None:
    await session.execute(update(Repo).where(Repo.id == repo_id).values(regression_error=error))


async def list_workflows(session: AsyncSession, *, repo_id: int) -> list[Workflow]:
    stmt = select(Workflow).where(Workflow.repo_id == repo_id)
    return list((await session.scalars(stmt)).all())


async def list_runs(
    session: AsyncSession,
    *,
    repo_id: int | None = None,
    workflow_id: int | None = None,
    branch: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> list[WorkflowRun]:
    stmt = select(WorkflowRun)
    if repo_id is not None:
        stmt = stmt.where(WorkflowRun.repo_id == repo_id)
    if workflow_id is not None:
        stmt = stmt.where(WorkflowRun.workflow_id == workflow_id)
    if branch is not None:
        stmt = stmt.where(WorkflowRun.head_branch == branch)
    if status is not None:
        stmt = stmt.where(WorkflowRun.status == status)
    stmt = stmt.order_by(WorkflowRun.created_at.desc()).limit(limit)
    return list((await session.scalars(stmt)).all())


async def metrics_records(
    session: AsyncSession, *, workflow_id: int, limit: int
) -> list[dict[str, Any]]:
    """The lightweight run records the metrics functions need — projected in SQL, newest first.

    ``get_workflow_metrics`` only reads conclusion / head_sha / duration / queue time, so selecting
    those five columns (deriving the two durations here) avoids hydrating full ORM rows — and, at
    the metrics limit of up to 2000 runs, avoids dragging the heavy ``raw_payload`` JSONB across the
    wire for every one (review 3, P1.1). The pure ``summarize_runs`` still owns the maths.
    """
    stmt = (
        select(
            WorkflowRun.conclusion,
            WorkflowRun.head_sha,
            WorkflowRun.created_at,
            WorkflowRun.started_at,
            WorkflowRun.completed_at,
        )
        .where(WorkflowRun.workflow_id == workflow_id)
        .order_by(WorkflowRun.created_at.desc())
        .limit(limit)
    )
    records: list[dict[str, Any]] = []
    for row in (await session.execute(stmt)).all():
        duration_s = queue_s = None
        if row.started_at and row.completed_at:
            duration_s = (row.completed_at - row.started_at).total_seconds()
        if row.created_at and row.started_at:
            queue_s = (row.started_at - row.created_at).total_seconds()
        records.append(
            {
                "conclusion": row.conclusion,
                "head_sha": row.head_sha,
                "duration_s": duration_s,
                "queue_s": queue_s,
            }
        )
    return records


def _open_findings_filter(stmt, *, repo_id, severity, finding_type):
    """Apply the open-findings predicate shared by the list / count / paginate paths."""
    stmt = stmt.where(AuditFinding.resolved_at.is_(None))
    if repo_id is not None:
        stmt = stmt.where(AuditFinding.repo_id == repo_id)
    else:  # fleet-wide: must describe the same population as the scorecard
        stmt = stmt.where(in_watched_repo(AuditFinding.repo_id))
    if severity is not None:
        stmt = stmt.where(AuditFinding.severity == severity)
    if finding_type is not None:
        stmt = stmt.where(AuditFinding.finding_type == finding_type)
    return stmt


async def open_findings(
    session: AsyncSession,
    *,
    repo_id: int | None = None,
    severity: str | None = None,
    finding_type: str | None = None,
    limit: int | None = 1000,
    offset: int = 0,
) -> list[AuditFinding]:
    """A page of open (unresolved) findings, filtered in SQL, newest first. ``limit=None`` returns
    them all — for callers that need the complete set (e.g. a SARIF upload, where a truncated set
    makes Code Scanning *close* the alerts left out)."""
    stmt = _open_findings_filter(
        select(AuditFinding), repo_id=repo_id, severity=severity, finding_type=finding_type
    )
    stmt = stmt.order_by(AuditFinding.last_seen_at.desc(), AuditFinding.id.desc()).offset(offset)
    if limit is not None:
        stmt = stmt.limit(limit)
    return list((await session.scalars(stmt)).all())


async def count_open_findings(
    session: AsyncSession,
    *,
    repo_id: int | None = None,
    severity: str | None = None,
    finding_type: str | None = None,
) -> int:
    """Total open findings matching the filters — the ``total`` for a paginated ``/findings``."""
    stmt = _open_findings_filter(
        select(func.count()).select_from(AuditFinding),
        repo_id=repo_id,
        severity=severity,
        finding_type=finding_type,
    )
    return int((await session.scalar(stmt)) or 0)


async def workflow_ids_with_open_finding(session: AsyncSession, finding_type: str) -> set[int]:
    """The distinct workflow ids that have an open finding of ``finding_type`` — unbounded.

    Used where a capped ``open_findings`` page would silently drop workflows (e.g. the cost view's
    add-concurrency advice must see every workflow that lacks a concurrency block, not a 1000-row
    slice). Only non-null workflow ids are returned.
    """
    stmt = (
        select(AuditFinding.workflow_id)
        .where(
            AuditFinding.resolved_at.is_(None),
            AuditFinding.finding_type == finding_type,
            AuditFinding.workflow_id.is_not(None),
        )
        .distinct()
    )
    return {wid for (wid,) in await session.execute(stmt)}


async def count_open_findings_grouped(session: AsyncSession) -> list[tuple[str, str, int]]:
    """``(severity, finding_type, count)`` for all open findings — grouped in SQL (review 3, P1.4).

    The scorecard rolls these counts up instead of fetching (and capping) rows, so it stays exact
    no matter how many findings are open. Rides the 0007 partial index on ``resolved_at IS NULL``.
    """
    stmt = (
        select(AuditFinding.severity, AuditFinding.finding_type, func.count().label("n"))
        .where(AuditFinding.resolved_at.is_(None), in_watched_repo(AuditFinding.repo_id))
        .group_by(AuditFinding.severity, AuditFinding.finding_type)
    )
    return [(r.severity, r.finding_type, r.n) for r in (await session.execute(stmt)).all()]


async def upsert_finding(session: AsyncSession, row: dict[str, Any]) -> None:
    """Insert a finding or, if its fingerprint already exists, bump last_seen and reopen it."""
    now = datetime.now(UTC)
    values = {**row, "first_seen_at": now, "last_seen_at": now}
    stmt = _conflict_insert(session)(AuditFinding).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=["fingerprint"],
        set_={
            "last_seen_at": now,
            "severity": values["severity"],
            "message": values["message"],
            "resolved_at": None,  # a finding seen again is no longer resolved
        },
    )
    await session.execute(stmt)


# The finding types the native audit engine produces. Imported SARIF findings are typed
# ``"{tool}:{ruleId}"`` and have their own lifecycle (each ingest resolves its own tool's stale
# rows), so a native audit must never resolve them.
NATIVE_FINDING_TYPES: frozenset[str] = frozenset(t.value for t in FindingType)


async def resolve_stale_findings(
    session: AsyncSession,
    *,
    repo_id: int,
    seen_fingerprints: set[str],
    skip_paths: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Mark open *native* findings for a repo that were NOT seen this run as resolved.

    ``skip_paths`` are workflow files this audit could not fetch or parse: their findings were not
    re-evaluated, so not seeing them is no evidence of a fix — they stay open (review 2026-11, P0
    #5). Imported SARIF findings are never touched here (see ``NATIVE_FINDING_TYPES``).

    Returns one dict per row that *transitioned* to resolved by this call (RETURNING, so a finding
    already resolved on an earlier sweep is not reported again) — which is what lets the caller
    alert on `finding.resolved` exactly once per fix.
    """
    conditions = [
        AuditFinding.repo_id == repo_id,
        AuditFinding.resolved_at.is_(None),
        AuditFinding.fingerprint.notin_(seen_fingerprints or [""]),
        AuditFinding.finding_type.in_(NATIVE_FINDING_TYPES),
    ]
    if skip_paths:
        conditions.append(or_(AuditFinding.path.is_(None), AuditFinding.path.notin_(skip_paths)))
    stmt = (
        update(AuditFinding)
        .where(*conditions)
        .values(resolved_at=datetime.now(UTC))
        .returning(
            AuditFinding.fingerprint,
            AuditFinding.finding_type,
            AuditFinding.severity,
            AuditFinding.message,
            AuditFinding.path,
        )
    )
    rows = (await session.execute(stmt)).mappings().all()
    fingerprints = [r["fingerprint"] for r in rows]
    for chunk in _in_chunks(fingerprints):  # the campaigns that set out to fix these did
        await session.execute(
            update(CampaignFinding)
            .where(CampaignFinding.fingerprint.in_(chunk), CampaignFinding.verified_at.is_(None))
            .values(verified_at=datetime.now(UTC))
        )
    return [dict(r) for r in rows]


async def resolve_stale_findings_for_source(
    session: AsyncSession, *, repo_id: int, type_prefix: str, seen_fingerprints: set[str]
) -> int:
    """Resolve a repo's open findings whose ``finding_type`` starts with ``type_prefix`` and that
    weren't seen this run — so re-ingesting one scanner's SARIF (D1) lifecycles only that scanner's
    findings (``zizmor:%``), never the native ones or another tool's. Returns rows resolved."""
    stmt = (
        update(AuditFinding)
        .where(
            AuditFinding.repo_id == repo_id,
            AuditFinding.resolved_at.is_(None),
            AuditFinding.finding_type.like(f"{type_prefix}%"),
            AuditFinding.fingerprint.notin_(seen_fingerprints or [""]),
        )
        .values(resolved_at=datetime.now(UTC))
    )
    return (await session.execute(stmt)).rowcount


async def upsert_workflow_relation(
    session: AsyncSession, *, repo_id: int, path: str, name: str | None, descriptor: dict[str, Any]
) -> None:
    """Insert/replace a workflow's relation descriptor, keyed by (repo_id, path)."""
    stmt = _conflict_insert(session)(WorkflowRelation).values(
        repo_id=repo_id, path=path, name=name, descriptor=descriptor
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["repo_id", "path"],
        set_={"name": name, "descriptor": descriptor},
    )
    await session.execute(stmt)


async def list_workflow_relations(session: AsyncSession) -> list[WorkflowRelation]:
    """Every analysed workflow in the *watched* fleet — the shared source for the pipelines graph,
    radar, advisory, runtime and policy scans."""
    stmt = select(WorkflowRelation).where(in_watched_repo(WorkflowRelation.repo_id))
    return list((await session.scalars(stmt)).all())


async def prune_workflow_relations(
    session: AsyncSession, *, repo_id: int, keep_paths: Iterable[str]
) -> int:
    """Drop relation rows for workflow files that no longer exist in the repo. ``keep_paths`` is the
    repo's full current listing (including files that failed to fetch or parse). Returns rows
    removed."""
    result = await session.execute(
        delete(WorkflowRelation).where(
            WorkflowRelation.repo_id == repo_id, WorkflowRelation.path.not_in(list(keep_paths))
        )
    )
    return result.rowcount


async def list_templates(session: AsyncSession) -> list[WorkflowTemplate]:
    return list((await session.scalars(select(WorkflowTemplate))).all())


async def list_bindings(
    session: AsyncSession, *, repo_id: int | None = None
) -> list[TemplateBinding]:
    stmt = select(TemplateBinding)
    if repo_id is not None:
        stmt = stmt.where(TemplateBinding.repo_id == repo_id)
    return list((await session.scalars(stmt)).all())


async def upsert_template(
    session: AsyncSession, *, name: str, canonical_yaml: str
) -> WorkflowTemplate:
    """Create or replace a canonical template by name (bumps version on replace)."""
    existing = (
        await session.scalars(select(WorkflowTemplate).where(WorkflowTemplate.name == name))
    ).first()
    if existing is not None:
        existing.canonical_yaml = canonical_yaml
        existing.version += 1
        await session.flush()
        return existing
    tpl = WorkflowTemplate(name=name, canonical_yaml=canonical_yaml, version=1)
    session.add(tpl)
    await session.flush()
    return tpl


async def get_binding(session: AsyncSession, *, repo_id: int, path: str) -> TemplateBinding | None:
    stmt = select(TemplateBinding).where(
        TemplateBinding.repo_id == repo_id, TemplateBinding.path == path
    )
    return (await session.scalars(stmt)).first()


async def create_binding(
    session: AsyncSession, *, repo_id: int, template_id: int, path: str
) -> TemplateBinding:
    existing = await get_binding(session, repo_id=repo_id, path=path)
    if existing is not None:
        existing.template_id = template_id
        await session.flush()
        return existing
    binding = TemplateBinding(repo_id=repo_id, template_id=template_id, path=path)
    session.add(binding)
    await session.flush()
    return binding


async def update_binding_drift(
    session: AsyncSession, binding: TemplateBinding, *, severity: str
) -> None:
    binding.drift_severity = severity
    binding.last_drift_check_at = datetime.now(UTC)
    await session.flush()


async def create_campaign(
    session: AsyncSession,
    *,
    name: str,
    operation: str,
    params: dict | None,
    repo_ids: list[int],
    created_by: str | None = None,
) -> Campaign:
    campaign = Campaign(
        name=name,
        operation=operation,
        params=params,
        created_by=created_by,
        created_at=datetime.now(UTC),
        status="pending",
    )
    session.add(campaign)
    await session.flush()
    for rid in repo_ids:
        session.add(CampaignTarget(campaign_id=campaign.id, repo_id=rid, status="pending"))
    await session.flush()
    return campaign


async def get_campaign(session: AsyncSession, campaign_id: int) -> Campaign | None:
    return await session.get(Campaign, campaign_id)


async def list_campaigns(session: AsyncSession, *, limit: int = 100) -> list[Campaign]:
    """Campaigns newest-first, for the Campaigns tab list view."""
    stmt = select(Campaign).order_by(Campaign.created_at.desc(), Campaign.id.desc()).limit(limit)
    return list((await session.scalars(stmt)).all())


async def list_targets(session: AsyncSession, *, campaign_id: int) -> list[CampaignTarget]:
    stmt = select(CampaignTarget).where(CampaignTarget.campaign_id == campaign_id)
    return list((await session.scalars(stmt)).all())


async def list_unmerged_pr_targets(session: AsyncSession) -> list[tuple[CampaignTarget, Repo]]:
    """Targets in watched repos whose PR isn't merged yet, with their repo. Closed PRs count too:
    they can be reopened, so merged is the only final state."""
    stmt = (
        select(CampaignTarget, Repo)
        .join(Repo, Repo.id == CampaignTarget.repo_id)
        .where(
            CampaignTarget.status.in_([TargetStatus.PR_OPENED.value, TargetStatus.PR_CLOSED.value]),
            CampaignTarget.pr_number.is_not(None),
            Repo.watched.is_(True),
        )
    )
    return [(target, repo) for target, repo in (await session.execute(stmt)).all()]


async def set_target_status(session: AsyncSession, target_id: int, status: str) -> None:
    await session.execute(
        update(CampaignTarget).where(CampaignTarget.id == target_id).values(status=status)
    )


async def campaign_target_counts(
    session: AsyncSession, campaign_ids: list[int]
) -> dict[int, tuple[int, int, int]]:
    """Per-campaign ``(total, opened, errored)`` target counts in one grouped query (no N+1).

    ``opened`` = targets that reached an opened PR (``pr_number`` set); ``errored`` = targets
    carrying an error. Campaigns with no targets are simply absent from the returned map.
    """
    if not campaign_ids:
        return {}
    opened = func.count(CampaignTarget.pr_number)  # COUNT ignores NULLs → only opened PRs
    errored = func.count(CampaignTarget.error)
    stmt = (
        select(CampaignTarget.campaign_id, func.count(), opened, errored)
        .where(CampaignTarget.campaign_id.in_(campaign_ids))
        .group_by(CampaignTarget.campaign_id)
    )
    rows = await session.execute(stmt)
    return {cid: (total, op, err) for cid, total, op, err in rows}


async def snapshot_campaign_findings(
    session: AsyncSession,
    *,
    campaign_id: int,
    repo_ids: list[int],
    finding_types: set[str],
) -> int:
    """Record the open findings this campaign's operation targets (the verified-closed snapshot).

    Selects every currently-open finding in ``repo_ids`` whose type the operation is expected to
    close, and stores its fingerprint against the campaign. Idempotent per (campaign, fingerprint).
    Returns how many were snapshotted. No-op (0) if the operation isn't finding-backed.
    """
    if not repo_ids or not finding_types:
        return 0
    findings = []
    for i in range(0, len(repo_ids), _IN_CHUNK):
        stmt = select(
            AuditFinding.repo_id,
            AuditFinding.fingerprint,
            AuditFinding.finding_type,
            AuditFinding.severity,
        ).where(
            AuditFinding.resolved_at.is_(None),
            AuditFinding.repo_id.in_(repo_ids[i : i + _IN_CHUNK]),
            AuditFinding.finding_type.in_(finding_types),
        )
        findings.extend((await session.execute(stmt)).all())
    # Idempotent per (campaign, fingerprint) via the unique constraint — a re-snapshot (retry) skips
    # rows already recorded rather than raising IntegrityError.
    rows = [
        {
            "campaign_id": campaign_id,
            "repo_id": f.repo_id,
            "fingerprint": f.fingerprint,
            "finding_type": f.finding_type,
            "severity": f.severity,
        }
        for f in findings
    ]
    for i in range(0, len(rows), _INSERT_CHUNK):
        await session.execute(
            _conflict_insert(session)(CampaignFinding)
            .values(rows[i : i + _INSERT_CHUNK])
            .on_conflict_do_nothing(index_elements=["campaign_id", "fingerprint"])
        )
    return len(findings)


async def campaign_verification(session: AsyncSession, campaign_id: int) -> dict:
    """Verified-closed rollup: of the findings a campaign targeted, how many are now resolved.

    Joins the snapshot fingerprints to the live ``audit_findings`` rows; a targeted finding counts
    as closed when its row is now ``resolved_at``-stamped (the re-audit stopped seeing it). Returns
    ``{targeted, resolved, by_repo: [...], by_type: {...}}`` — a zeroed rollup with ``targeted=0``
    when the operation wasn't finding-backed (nothing snapshotted).
    """
    resolved_flag = case((AuditFinding.resolved_at.is_not(None), 1), else_=0)
    stmt = (
        select(
            CampaignFinding.repo_id,
            CampaignFinding.finding_type,
            func.count().label("targeted"),
            func.coalesce(func.sum(resolved_flag), 0).label("resolved"),
        )
        .join(AuditFinding, AuditFinding.fingerprint == CampaignFinding.fingerprint)
        .where(CampaignFinding.campaign_id == campaign_id)
        .group_by(CampaignFinding.repo_id, CampaignFinding.finding_type)
    )
    rows = list(await session.execute(stmt))
    targeted = sum(r.targeted for r in rows)
    resolved = sum(int(r.resolved) for r in rows)
    by_repo: dict[int, dict[str, int]] = {}
    by_type: dict[str, dict[str, int]] = {}
    for r in rows:
        rr = by_repo.setdefault(r.repo_id, {"targeted": 0, "resolved": 0})
        rr["targeted"] += r.targeted
        rr["resolved"] += int(r.resolved)
        tt = by_type.setdefault(r.finding_type, {"targeted": 0, "resolved": 0})
        tt["targeted"] += r.targeted
        tt["resolved"] += int(r.resolved)
    return {
        "targeted": targeted,
        "resolved": resolved,
        "by_repo": [{"repo_id": rid, **v} for rid, v in by_repo.items()],
        "by_type": by_type,
    }


async def campaign_verification_counts(
    session: AsyncSession, campaign_ids: list[int]
) -> dict[int, tuple[int, int]]:
    """Per-campaign ``(targeted, resolved)`` finding counts in one grouped query (list view).

    Campaigns whose operation wasn't finding-backed (nothing snapshotted) are simply absent.
    """
    if not campaign_ids:
        return {}
    resolved_flag = case((AuditFinding.resolved_at.is_not(None), 1), else_=0)
    stmt = (
        select(
            CampaignFinding.campaign_id,
            func.count().label("targeted"),
            func.coalesce(func.sum(resolved_flag), 0).label("resolved"),
        )
        .join(AuditFinding, AuditFinding.fingerprint == CampaignFinding.fingerprint)
        .where(CampaignFinding.campaign_id.in_(campaign_ids))
        .group_by(CampaignFinding.campaign_id)
    )
    return {cid: (int(t), int(r)) for cid, t, r in await session.execute(stmt)}


async def campaign_finding_details(session: AsyncSession, campaign_id: int) -> list[dict]:
    """Per-finding rows for a campaign's targeted findings — the evidence-export detail.

    Joins the create-time snapshot to the live ``audit_findings`` row (same join the verified-closed
    rollup uses, so counts agree) and returns one dict per targeted finding with its live path/ref/
    message and resolution state. Ordered resolved-last so an export lists what's still open first.
    """
    stmt = (
        select(
            CampaignFinding.repo_id,
            CampaignFinding.fingerprint,
            CampaignFinding.finding_type,
            CampaignFinding.severity,
            AuditFinding.path,
            AuditFinding.ref,
            AuditFinding.message,
            AuditFinding.first_seen_at,
            AuditFinding.resolved_at,
        )
        .join(AuditFinding, AuditFinding.fingerprint == CampaignFinding.fingerprint)
        .where(CampaignFinding.campaign_id == campaign_id)
        .order_by(AuditFinding.resolved_at.is_(None).desc(), CampaignFinding.repo_id)
    )
    rows = await session.execute(stmt)
    return [
        {
            "repo_id": r.repo_id,
            "fingerprint": r.fingerprint,
            "finding_type": r.finding_type,
            "severity": r.severity,
            "path": r.path,
            "ref": r.ref,
            "message": r.message,
            "first_seen_at": r.first_seen_at,
            "resolved_at": r.resolved_at,
            "resolved": r.resolved_at is not None,
        }
        for r in rows
    ]


async def upsert_advisories(session: AsyncSession, rows: list[dict]) -> int:
    """Upsert polled GHSA advisories, keyed on ``(ghsa_id, package)``. Idempotent: a re-poll
    refreshes mutable fields (severity/summary/patched/fetched_at) rather than duplicating. Returns
    how many rows were written. ``rows`` are plain dicts matching the ``advisories`` columns."""
    if not rows:
        return 0
    stmt = _conflict_insert(session)(Advisory).values(rows)
    update_cols = {
        c: stmt.excluded[c]
        for c in ("severity", "summary", "url", "vulnerable_range", "first_patched", "fetched_at")
    }
    stmt = stmt.on_conflict_do_update(index_elements=["ghsa_id", "package"], set_=update_cols)
    await session.execute(stmt)
    return len(rows)


async def list_advisories(session: AsyncSession) -> list[Advisory]:
    """All stored advisories (the advisory-watch inventory), newest published first."""
    stmt = select(Advisory).order_by(Advisory.published_at.desc(), Advisory.ghsa_id)
    return list((await session.scalars(stmt)).all())


async def create_api_token(
    session: AsyncSession,
    *,
    name: str,
    role: str,
    token_hash: str,
    prefix: str,
    created_by: str | None,
) -> ApiToken:
    """Insert a named API token (RBAC). Only the hash is stored; the caller shows the secret."""
    token = ApiToken(
        name=name,
        role=role,
        token_hash=token_hash,
        prefix=prefix,
        created_by=created_by,
        created_at=datetime.now(UTC),
    )
    session.add(token)
    await session.flush()
    return token


async def list_api_tokens(session: AsyncSession) -> list[ApiToken]:
    """All API tokens, newest first (never includes the secret — only prefix/role/metadata)."""
    stmt = select(ApiToken).order_by(ApiToken.created_at.desc(), ApiToken.id.desc())
    return list((await session.scalars(stmt)).all())


async def get_api_token_by_hash(session: AsyncSession, token_hash: str) -> ApiToken | None:
    """Look a presented token up by its SHA-256 hash (the auth path)."""
    return (
        await session.scalars(select(ApiToken).where(ApiToken.token_hash == token_hash))
    ).first()


async def count_api_tokens(session: AsyncSession, *, role: str | None = None) -> int:
    """How many API tokens exist (optionally of one ``role``) — lets auth tell 'open mode' from
    'configured, deny', and token revocation refuse to remove the last admin."""
    stmt = select(func.count()).select_from(ApiToken)
    if role is not None:
        stmt = stmt.where(ApiToken.role == role)
    return int((await session.scalar(stmt)) or 0)


async def get_api_token(session: AsyncSession, token_id: int) -> ApiToken | None:
    return await session.get(ApiToken, token_id)


async def delete_api_token(session: AsyncSession, token_id: int) -> bool:
    """Revoke (delete) a token by id. Returns True if a row was removed."""
    result = await session.execute(delete(ApiToken).where(ApiToken.id == token_id))
    return bool(result.rowcount)


async def list_notification_channels(
    session: AsyncSession, *, enabled_only: bool = False
) -> list[NotificationChannel]:
    stmt = select(NotificationChannel).order_by(NotificationChannel.id)
    if enabled_only:
        stmt = stmt.where(NotificationChannel.enabled.is_(True))
    return list((await session.scalars(stmt)).all())


async def get_notification_channel(
    session: AsyncSession, channel_id: int
) -> NotificationChannel | None:
    return await session.get(NotificationChannel, channel_id)


async def create_notification_channel(
    session: AsyncSession, *, kind: str, name: str, config: dict, events: list[str]
) -> NotificationChannel:
    channel = NotificationChannel(
        kind=kind,
        name=name,
        config=config,
        events=events,
        enabled=True,
        created_at=datetime.now(UTC),
    )
    session.add(channel)
    await session.flush()
    return channel


async def mark_notified(session: AsyncSession, event_key: str) -> bool:
    """Claim ``event_key`` for a one-time alert. Returns True if this call claimed it (caller should
    send), False if already claimed (skip — de-dupes re-seen findings / still-urgent radar)."""
    stmt = (
        _conflict_insert(session)(NotificationSent)
        .values(event_key=event_key, sent_at=datetime.now(UTC))
        .on_conflict_do_nothing(index_elements=["event_key"])
        .returning(NotificationSent.event_key)
    )
    return (await session.execute(stmt)).first() is not None


async def clear_notified(session: AsyncSession, event_keys: Iterable[str]) -> None:
    """Release one-time alert claims so the event can fire again. Used when the state an alert
    described flips back (a resolved finding reopens, a drift returns to clean): the ledger then
    tracks *episodes* instead of silencing a fingerprint forever."""
    keys = list(event_keys)
    for i in range(0, len(keys), 500):
        await session.execute(
            delete(NotificationSent).where(NotificationSent.event_key.in_(keys[i : i + 500]))
        )


async def delivery_seen(session: AsyncSession, delivery_id: str) -> bool:
    """True if this ``X-GitHub-Delivery`` was already recorded — the fast-ack cache the ingestor
    checks to short-circuit a redelivery without re-running side effects (review 3, N4)."""
    stmt = select(ProcessedDelivery.delivery_id).where(ProcessedDelivery.delivery_id == delivery_id)
    return (await session.scalar(stmt)) is not None


async def try_record_delivery(
    session: AsyncSession, *, delivery_id: str, event_type: str | None
) -> bool:
    """Atomically record a webhook delivery id. Returns True if newly recorded, False if duplicate.

    Backs the at-least-once → exactly-once dedup in the ingestor (review-2 #1). The unique
    primary key + ON CONFLICT DO NOTHING means even a TOCTOU race between two ingestor pods
    sees one True and one False.
    """
    stmt = (
        pg_insert(ProcessedDelivery)
        .values(delivery_id=delivery_id, event_type=event_type, seen_at=datetime.now(UTC))
        .on_conflict_do_nothing(index_elements=["delivery_id"])
    )
    result = await session.execute(stmt)
    await session.commit()
    return result.rowcount == 1


async def record_write_audit(
    session: AsyncSession,
    *,
    actor: str,
    action: str,
    target: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Append one row to the write-audit trail (Phase 5.2). Insert-only — no update path exists.

    The caller owns the commit so the audit row lands in the same transaction as the write it
    describes where possible. ``detail`` must be JSON-serializable.
    """
    session.add(
        WriteAuditLog(
            occurred_at=datetime.now(UTC), actor=actor, action=action, target=target, detail=detail
        )
    )
    await session.flush()


async def list_write_audit(
    session: AsyncSession, *, limit: int = 100, offset: int = 0
) -> list[WriteAuditLog]:
    """The audit trail, newest first, paginated for the API."""
    stmt = (
        select(WriteAuditLog)
        .order_by(WriteAuditLog.occurred_at.desc(), WriteAuditLog.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return list((await session.scalars(stmt)).all())


async def claim_lease(
    session: AsyncSession, *, name: str, holder: str, ttl_seconds: int, refresh: bool = False
) -> bool:
    """Atomically claim/refresh a named lease. True iff ``holder`` now owns it (Phase 5.3).

    One conditional upsert: insert the lease, or take it over iff it has expired — or, with
    ``refresh=True`` (a heartbeat), iff it is already held by this claimant, which extends the
    TTL. A *fresh* claim never succeeds against a live lease, even the caller's own: otherwise a
    cron that fires again inside the TTL (same process → same holder) re-enters a sweep that is
    still running or just finished. The condition lives in the ``ON CONFLICT ... WHERE`` so two
    workers racing on the same tick see exactly one True — the same atomicity argument as
    ``try_record_delivery``. Dialect-portable.
    """
    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=ttl_seconds)
    stmt = _conflict_insert(session)(Lease).values(name=name, holder=holder, expires_at=expires_at)
    stmt = stmt.on_conflict_do_update(
        index_elements=["name"],
        set_={"holder": holder, "expires_at": expires_at},
        where=or_(Lease.expires_at <= now, Lease.holder == holder)
        if refresh
        else Lease.expires_at <= now,
    )
    result = await session.execute(stmt)
    await session.commit()
    return result.rowcount == 1


# How the API knows a worker is running. Renewed every minute (``worker.campaign_pump``).
_WORKER_HEARTBEAT = "worker:heartbeat"


async def beat_worker_heartbeat(session: AsyncSession) -> None:
    # One fixed holder: any replica being alive is enough.
    await claim_lease(
        session, name=_WORKER_HEARTBEAT, holder="worker", ttl_seconds=180, refresh=True
    )


async def worker_seen(session: AsyncSession) -> bool:
    """True if a background worker was alive in the last three minutes."""
    stmt = select(Lease.name).where(
        Lease.name == _WORKER_HEARTBEAT, Lease.expires_at > datetime.now(UTC)
    )
    return (await session.scalar(stmt)) is not None


async def prune_run_payloads(
    session: AsyncSession, *, cutoff: datetime, batch_size: int = 500
) -> int:
    """Null ``raw_payload`` on workflow_runs created before ``cutoff`` (Phase 5.6).

    The normalized columns stay, so run history remains queryable — only the bulky JSONB goes.
    Batched (select ids LIMIT n → targeted UPDATE → commit, repeat) so a first run over a large
    backlog never holds a long lock. Returns the number of rows pruned.
    """
    pruned = 0
    while True:
        ids = (
            await session.scalars(
                select(WorkflowRun.id)
                .where(WorkflowRun.raw_payload.is_not(None), WorkflowRun.created_at < cutoff)
                .limit(batch_size)
            )
        ).all()
        if not ids:
            return pruned
        # null() forces SQL NULL — a bare None would bind as the JSON 'null' *value*
        # (none_as_null=False), leaving the row IS NOT NULL and this loop spinning forever.
        await session.execute(
            update(WorkflowRun).where(WorkflowRun.id.in_(ids)).values(raw_payload=null())
        )
        await session.commit()
        pruned += len(ids)


async def prune_job_payloads(
    session: AsyncSession, *, cutoff: datetime, batch_size: int = 500
) -> int:
    """Null ``raw_payload`` on workflow_jobs that finished (or started) before ``cutoff``.

    Jobs have no created_at; age is judged by ``completed_at``, falling back to ``started_at``.
    Rows with neither timestamp are left alone — they can't be aged. Batched like the run prune.
    """
    # Spelled exactly like the ``ix_workflow_jobs_completed_prune`` index expression (0011):
    # Postgres matches those structurally, so the equivalent CASE scanned the table (P2 #35).
    age = func.coalesce(WorkflowJob.completed_at, WorkflowJob.started_at)
    pruned = 0
    while True:
        ids = (
            await session.scalars(
                select(WorkflowJob.id)
                .where(WorkflowJob.raw_payload.is_not(None), age < cutoff)
                .limit(batch_size)
            )
        ).all()
        if not ids:
            return pruned
        await session.execute(
            update(WorkflowJob).where(WorkflowJob.id.in_(ids)).values(raw_payload=null())
        )
        await session.commit()
        pruned += len(ids)


async def prune_deliveries(
    session: AsyncSession, *, cutoff: datetime, batch_size: int = 500
) -> int:
    """Delete processed webhook delivery ids seen before ``cutoff`` (dedup horizon, Phase 5.6).

    GitHub redeliveries arrive within days, not months — old ids only bloat the table. Batched
    deletes for the same no-long-locks reason as the payload prunes.
    """
    pruned = 0
    while True:
        ids = (
            await session.scalars(
                select(ProcessedDelivery.delivery_id)
                .where(ProcessedDelivery.seen_at < cutoff)
                .limit(batch_size)
            )
        ).all()
        if not ids:
            return pruned
        await session.execute(
            delete(ProcessedDelivery).where(ProcessedDelivery.delivery_id.in_(ids))
        )
        await session.commit()
        pruned += len(ids)
