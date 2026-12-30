"""Async sync worker (plan §4, Phase 1).

Consumes events enqueued by the ingestor, persists them (event-sourced history), and runs
the polling reconciliation loop (every ``poll_interval_seconds``) that replays anything
webhooks dropped. Built on arq so workers are async-native and share the httpx client.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import time
from collections import defaultdict
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import httpx
from arq import Retry, cron
from arq.connections import RedisSettings
from arq.worker import func
from sqlalchemy.ext.asyncio import AsyncSession

from actionsplane.audit.advisory_watch import advisory_rows, poll_advisories
from actionsplane.audit.advisory_watch import scan_fleet as advisory_scan_fleet
from actionsplane.audit.deprecation_radar import scan_fleet
from actionsplane.audit.sarif_service import upload_repo_sarif
from actionsplane.audit.service import audit_repo
from actionsplane.config import get_settings
from actionsplane.db.base import get_sessionmaker
from actionsplane.db.models import RegressionCheck, WorkflowRun
from actionsplane.db.repository import (
    beat_worker_heartbeat,
    claim_lease,
    clear_notified,
    create_binding,
    get_repo,
    list_repos,
    list_templates,
    list_unmerged_pr_targets,
    prune_deliveries,
    prune_job_payloads,
    prune_run_payloads,
    record_write_audit,
    set_regression_error,
    set_target_status,
    update_binding_drift,
    upsert_advisories,
    upsert_installation,
    upsert_job,
    upsert_repo,
    upsert_run,
    upsert_runs,
    upsert_workflow,
)
from actionsplane.drift import autobind_paths, compute_drift
from actionsplane.events import publish
from actionsplane.executor import campaign_queue, campaigns
from actionsplane.executor.service import pull_request_status
from actionsplane.github.client import GitHubClient, failure_reason, rate_limited_until
from actionsplane.github.factory import TokenCache, app_jwt, client_for_installation
from actionsplane.ingestor import events
from actionsplane.models.enums import DriftSeverity
from actionsplane.notifications import Alert, dispatch_many
from actionsplane.observability import continue_trace, setup_tracing
from actionsplane.regressions import service as regressions
from actionsplane.regressions import store as regression_store
from actionsplane.sync.concurrency import bounded_gather
from actionsplane.sync.queue import CHECKS_AT_ONCE, queue_regression_checks, wake_campaign_lanes

log = logging.getLogger(__name__)

# Lease holder identity: unique per worker process, stable within it (Phase 5.3).
_HOLDER = f"{socket.gethostname()}:{os.getpid()}"

# Hard ceiling on how long any single sweep may run (arq ``job_timeout``). Sweep leases are given
# a TTL above this so a slow-but-live holder never lets its lease lapse mid-sweep (review 3, 4d).
_SWEEP_JOB_TIMEOUT = 900  # seconds


async def _claim_sweep_lease(name: str, ttl_seconds: int, *, refresh: bool = False) -> bool:
    """Claim the single-flight lease for one cron sweep; False → another replica has it.

    Makes the sweeps safe at worker ``replicas > 1``: every replica's cron fires, but only the
    claimant proceeds. The TTL covers the tick (and clock skew between replicas) while expiring
    before the next one, so a crashed holder can never wedge a sweep permanently. ``refresh`` is
    the heartbeat self-refresh: it may extend a lease this worker already holds (and logs nothing
    on failure); a plain claim only takes a free/expired lease.
    """
    async with get_sessionmaker()() as session:
        ok = await claim_lease(
            session,
            name=f"sweep:{name}",
            holder=_HOLDER,
            ttl_seconds=ttl_seconds,
            refresh=refresh,
        )
    if not ok and not refresh:
        log.info("skipping %s sweep: lease held by another worker", name)
    return ok


# Reconcile lease: a short TTL keeps a *crashed* holder from wedging the 5-min sweep for long,
# while a heartbeat re-claims often enough that a *live* holder never lapses mid-sweep — even
# though a sweep may run up to job_timeout (900s), far past the tick (review 4, NEW-8). This
# decouples the TTL from the sweep's duration, which was the flaw in the old fixed 1020s TTL.
_RECONCILE_LEASE_TTL = 180
_RECONCILE_HEARTBEAT = 60


@contextlib.asynccontextmanager
async def _sweep_lease(
    name: str, *, ttl_seconds: int, heartbeat_seconds: int | None = None
) -> AsyncIterator[bool]:
    """Hold a sweep lease for the duration of a ``with`` block, optionally heartbeating it.

    Yields True if this worker owns the lease (proceed) or False if another replica holds it
    (skip). When ``heartbeat_seconds`` is set, a background task self-refreshes the lease on that
    cadence so a long sweep can keep a short TTL — the refresh is a no-op cost (one tiny upsert)
    and always succeeds because the holder matches. The task is cancelled on exit.
    """
    if not await _claim_sweep_lease(name, ttl_seconds):
        yield False
        return
    beat: asyncio.Task | None = None
    if heartbeat_seconds:

        async def _heartbeat() -> None:
            while True:
                await asyncio.sleep(heartbeat_seconds)
                await _claim_sweep_lease(name, ttl_seconds, refresh=True)  # self-refresh

        beat = asyncio.create_task(_heartbeat())
    try:
        yield True
    finally:
        if beat is not None:
            beat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat


class RateGate:
    """Sweep-wide circuit breaker on the per-install rate-limit budget (Phase 5.5).

    Each per-repo task ``note()``s its client after fetching; once any observed
    ``X-RateLimit-Remaining`` dips under the floor the gate trips, and tasks that haven't
    started yet return immediately. The sweep ends gracefully — no exception storm, and the
    skipped repos are simply covered by the next sweep (idempotent upserts make that free).
    """

    def __init__(self, floor: int) -> None:
        self.floor = floor
        self.tripped = False

    def note(self, gh: GitHubClient) -> None:
        if not self.tripped and gh.rate_budget.below(self.floor):
            self.tripped = True
            log.warning(
                "rate-limit budget low (remaining=%s < floor=%d): pausing sweep, "
                "remaining repos deferred to the next sweep",
                gh.rate_budget.remaining,
                self.floor,
            )


async def _maybe_upload_sarif(session, gh, repo) -> None:
    """Push the repo's findings to Code Scanning when opted in. A SARIF failure (e.g. missing
    ``security_events: write`` on some installations) is logged, never fatal to the audit."""
    if not get_settings().security_events_enabled:
        return
    try:
        result = await upload_repo_sarif(session, gh, repo)
        await record_write_audit(
            session,
            actor="worker",
            action="sarif.upload",
            target=f"{repo.owner}/{repo.name}",
            detail={"analysis_url": str(result.get("url", ""))},
        )
        await session.commit()
    except Exception:
        log.warning("SARIF upload failed for %s/%s", repo.owner, repo.name, exc_info=True)


async def process_event(
    ctx: dict, event: str, payload: dict[str, Any], _trace: dict | None = None
) -> str:
    """Persist a normalized webhook event. Idempotent via upsert (at-least-once delivery).

    ``_trace`` is the W3C carrier injected by the ingestor; ``continue_trace`` makes this span a
    child of the ingest span so the whole webhook→persist flow is one trace.
    """
    with continue_trace(_trace, "worker.process_event", **{"event": event}):
        return await _process_event(ctx, event, payload)


# A ``workflow_job`` can arrive before its ``workflow_run`` (GitHub doesn't order deliveries), and
# the job row FK-references the run. The delivery is already recorded as processed, so a failure
# here would lose the job for good (GitHub's redelivery is dropped as a duplicate and nothing
# re-polls jobs). Instead the job is retried with a growing delay while the run event lands.
_JOB_PARENT_MAX_TRIES = 5
_JOB_PARENT_RETRY_STEP = 5  # seconds, multiplied by the try number


async def _process_event(ctx: dict, event: str, payload: dict[str, Any]) -> str:
    sessionmaker = get_sessionmaker()
    live: list[tuple[str, dict[str, Any]]] = []  # published only after the commit
    alerts: list[Alert] = []  # likewise
    checks: list[RegressionCheck] = []  # likewise
    async with sessionmaker() as session:
        if event in ("pull_request", "check_run", "check_suite"):
            checks = await _note_pull_request(session, event, payload)
        elif event == "workflow_run":
            repo = events.normalize_repo(payload)
            installation_id = (payload.get("installation") or {}).get("id")
            if installation_id is not None:
                await upsert_repo(session, repo, installation_id=installation_id)
            # Create the workflow dimension row the run FK-references before inserting the run.
            wf = events.workflow_ref_from_run(payload["workflow_run"], payload["repository"]["id"])
            if wf is not None:
                await upsert_workflow(session, wf)
            run = events.normalize_workflow_run(payload)
            await upsert_run(session, run)
            live.append(("run", run))
            wr = payload["workflow_run"]
            if wr.get("status") == "completed" and wr.get("conclusion") == "failure":
                slug = (payload.get("repository") or {}).get("full_name", "?")
                repo_row = await get_repo(session, payload["repository"]["id"])
                if repo_row is None or repo_row.watched:  # a removed repo must not keep alerting
                    alerts.append(
                        Alert(
                            f"run:{wr['id']}",
                            "run.failed",
                            title=f"Workflow run failed — {slug}",
                            body=f"“{wr.get('name', 'workflow')}” run #{wr.get('run_number')} on "
                            f"{wr.get('head_branch')} concluded as failure.",
                            link=wr.get("html_url"),
                        )
                    )
        elif event == "workflow_job":
            job = events.normalize_workflow_job(payload)
            if await session.get(WorkflowRun, job["run_id"]) is None:
                tries = int(ctx.get("job_try") or 1)
                if tries < _JOB_PARENT_MAX_TRIES:
                    raise Retry(defer=tries * _JOB_PARENT_RETRY_STEP)
                log.warning("dropping job %s: run %s never arrived", job["id"], job["run_id"])
                return event
            await upsert_job(session, job)
            live.append(("job", job))
        elif event in ("installation", "installation_repositories"):
            inst = events.normalize_installation(payload)
            await upsert_installation(session, inst)
            for repo in events.installation_repos(payload):
                await upsert_repo(session, repo, installation_id=inst["id"])
        elif event == "push" and events.touches_workflows(payload):
            repo_id = payload["repository"]["id"]
            await ctx["redis"].enqueue_job("audit_repo_task", repo_id)
            branch = str(payload.get("ref", "")).removeprefix("refs/heads/")
            repo_row = await get_repo(session, repo_id)
            if repo_row is not None and repo_row.watched:
                checks = await regression_store.request_after_push(session, repo_id, branch)
        await session.commit()
    # Live ticks go out only once the write is durable, and a Redis publish error must not undo
    # it — the old order published before the commit, so a pub/sub hiccup rolled the run back.
    for kind, row in live:
        try:
            await publish(kind, row)
        except Exception:
            log.warning("live-update publish failed for %s %s", kind, row.get("id"), exc_info=True)
    if alerts:
        async with sessionmaker() as session:
            await dispatch_many(session, alerts)
    await _start_checks(ctx, checks)
    return event


# What changes the answer of a regression check, besides a new base branch.
_CHECKED_ACTIONS = frozenset({"opened", "reopened", "synchronize"})


async def _note_pull_request(
    session: AsyncSession, event: str, payload: dict[str, Any]
) -> list[RegressionCheck]:
    """Ask for the regression checks a webhook calls for. Returns them, to start after the commit.

    Only the PR's number is taken from the event, because events can arrive out of order: the check
    asks GitHub what the PR looks like now.
    """
    repo = await get_repo(session, payload["repository"]["id"])
    if repo is None or not repo.watched:
        return []
    if event == "pull_request":
        number, action = payload["pull_request"]["number"], payload.get("action")
        if action == "closed":
            await regression_store.close(session, repo.id, number)
            await session.commit()
            return await regression_store.free_left(session, repo.id, number)
        moved = action == "edited" and "base" in (payload.get("changes") or {})
        if moved or action in _CHECKED_ACTIONS:
            return [await regression_store.request(session, repo.id, number)]
        return []
    # Someone pressed "Re-run" on GitHub. A PR from a fork isn't named there, so go by the commit.
    return await regression_store.request_on_commit(session, repo.id, payload[event]["head_sha"])


async def _start_checks(ctx: dict, checks: list[RegressionCheck]) -> None:
    try:
        await queue_regression_checks(checks, ctx["redis"])
    except Exception:  # they are saved as due, so the pump starts them within a minute
        log.warning("couldn't queue regression checks", exc_info=True)


async def regression_check(ctx: dict, check_id: int) -> None:
    """Run the regression check of one pull request."""
    async with regressions.github_http() as http:
        await regressions.run(check_id, http, {})


async def regression_pump(ctx: dict) -> int:
    """Every minute: start the checks that are due and not running (a retry, a lost job, a worker
    that died, one that had to wait its turn). Returns how many."""
    async with get_sessionmaker()() as session:
        for check in await regression_store.list_left(session, limit=CHECKS_AT_ONCE):
            await regression_store.free_left(session, check.repo_id, check.pr_number)
        due = await regression_store.list_due(session, limit=CHECKS_AT_ONCE)
    await _start_checks(ctx, due)
    return len(due)


async def reconcile_regressions(ctx: dict) -> int:
    """Every 5 minutes: find open PRs whose check is missing or out of date, because a webhook got
    lost or because what it depends on changed (a campaign finished, a setting). Returns how many.

    What keeps a whole repo from being checked is saved on the repo, for people to see.
    """
    settings = get_settings()
    if not settings.github_app_id or not settings.github_app_private_key_path:
        return 0
    async with _sweep_lease(
        "regressions", ttl_seconds=_RECONCILE_LEASE_TTL, heartbeat_seconds=_RECONCILE_HEARTBEAT
    ) as held:
        if not held:
            return 0
        sessionmaker = get_sessionmaker()
        # Each installation has its own limit.
        gates: dict[int, RateGate] = defaultdict(lambda: RateGate(settings.rate_limit_floor))
        async with sessionmaker() as session:
            repos = [r for r in await list_repos(session, watched_only=True) if not r.archived]
            protected = await regression_store.protected_types(session, [r.id for r in repos])

        async def one(repo, http, tokens: TokenCache) -> list[RegressionCheck]:
            gate = gates[repo.installation_id]
            if gate.tripped:
                return []
            pulls, error = [], None
            try:
                gh = await regressions.client(repo, http, tokens)
                if regressions.can_post(gh):
                    pulls = await gh.list_open_pulls(repo.owner, repo.name)
                else:
                    error = regressions.NO_PERMISSION
                gate.note(gh)
            except Exception as exc:
                log.warning("can't check PRs of %s/%s", repo.owner, repo.name, exc_info=True)
                if rate_limited_until(exc):  # it passes, and says nothing about this repo
                    return []
                error = failure_reason(exc)
            stale = []
            async with sessionmaker() as session:
                if error != repo.regression_error:
                    await set_regression_error(session, repo.id, error)
                if error is None:
                    stale = await regression_store.request_stale(
                        session, repo, pulls, protected[repo.id]
                    )
                await session.commit()
            return stale

        async with regressions.github_http() as http:
            tokens: TokenCache = {}
            found = await bounded_gather(
                [one(r, http, tokens) for r in repos], limit=settings.fetch_concurrency
            )
        stale = [check for checks in found for check in checks]
        await _start_checks(ctx, stale)
        return len(stale)


async def reconcile(ctx: dict) -> int:
    """Polling safety net: for each watched repo, replay recent runs via the REST API, then
    refresh the status of campaign PRs that aren't merged yet.

    Runs every ``poll_interval_seconds`` to recover from any dropped webhook deliveries. Campaign
    PRs are only ever polled.
    Upserts are idempotent, so re-ingesting an already-seen run is a no-op. Returns the
    number of runs reconciled. No-ops cleanly if the GitHub App isn't configured yet.
    Lease-guarded (single-flight across replicas) and rate-budget-gated.
    """
    settings = get_settings()
    if not settings.github_app_id or not settings.github_app_private_key_path:
        return 0
    # Short TTL (crashed holder recovers fast) + heartbeat (live holder never lapses mid-sweep),
    # instead of a fixed TTL sized to the worst-case sweep duration (review 4, NEW-8).
    async with _sweep_lease(
        "reconcile", ttl_seconds=_RECONCILE_LEASE_TTL, heartbeat_seconds=_RECONCILE_HEARTBEAT
    ) as held:
        if not held:
            return 0

        jwt = app_jwt()
        gate = RateGate(settings.rate_limit_floor)
        # Only ask GitHub for runs created within the lookback window (server-side filter), and cap
        # the walk — a reconcile is a dropped-webhook safety net, so it needs no deep history (4b).
        created_floor = (
            datetime.now(UTC) - timedelta(hours=settings.reconcile_lookback_hours)
        ).strftime(">=%Y-%m-%d")
        sessionmaker = get_sessionmaker()
        async with sessionmaker() as session:
            repos = await list_repos(session, watched_only=True)

        async def reconcile_one(repo, http, cache: TokenCache) -> int:
            if gate.tripped:
                return 0  # budget exhausted mid-sweep; this repo waits for the next tick
            gh = await client_for_installation(
                repo.installation_id, http=http, jwt=jwt, token_cache=cache
            )
            runs = await gh.list_workflow_runs(
                repo.owner, repo.name, created=created_floor, max_runs=100
            )
            gate.note(gh)
            if not runs:
                return 0
            # Batch the repo's runs into one statement, and drop raw_payload: reconcile is a
            # dropped-webhook safety net, so it shouldn't store (or overwrite a webhook's) bulky
            # payload — the column is deferred and pruned anyway (review §5 H4).
            rows = []
            workflows: dict[int, dict] = {}  # distinct workflow dimension rows the runs reference
            for run in runs:
                row = events.normalize_run_object(run, repo.id)
                row.pop("raw_payload", None)
                rows.append(row)
                wf = events.workflow_ref_from_run(run, repo.id)
                if wf is not None:
                    workflows[wf["id"]] = wf
            async with sessionmaker() as s:
                for wf in workflows.values():  # parents first (FK), before the batch run upsert
                    await upsert_workflow(s, wf)
                await upsert_runs(s, rows)
                await s.commit()
            return len(runs)

        async def refresh_target(target, repo, http, cache: TokenCache) -> None:
            """Record a campaign PR that was merged, closed or reopened since the last tick."""
            if gate.tripped:
                return
            gh = await client_for_installation(
                repo.installation_id, http=http, jwt=jwt, token_cache=cache
            )
            pull = await gh.get_pull_request(repo.owner, repo.name, target.pr_number)
            gate.note(gh)
            status = pull_request_status(pull)
            if status is None:
                log.warning(
                    "unexpected PR state %r for %s/%s#%s",
                    pull.get("state"),
                    repo.owner,
                    repo.name,
                    target.pr_number,
                )
                return
            if status.value == target.status:
                return
            async with sessionmaker() as s:
                await set_target_status(s, target.id, status.value)
                await s.commit()

        async with httpx.AsyncClient(timeout=30) as http:
            cache: TokenCache = {}
            counts = await bounded_gather(
                [reconcile_one(r, http, cache) for r in repos],
                limit=settings.fetch_concurrency,
            )
            async with sessionmaker() as session:
                unmerged = await list_unmerged_pr_targets(session)
            await bounded_gather(
                [refresh_target(t, r, http, cache) for t, r in unmerged],
                limit=settings.fetch_concurrency,
            )
        return sum(counts)


async def audit_all(ctx: dict) -> int:
    """Cron task: audit every watched repo's workflows. Returns total findings written."""
    settings = get_settings()
    if not settings.github_app_id or not settings.github_app_private_key_path:
        return 0
    if not await _claim_sweep_lease("audit", ttl_seconds=3600):
        return 0
    jwt = app_jwt()
    gate = RateGate(settings.rate_limit_floor)
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        repos = await list_repos(session, watched_only=True)

    async def audit_one(repo, http, cache: TokenCache) -> int:
        if gate.tripped:
            return 0
        gh = await client_for_installation(
            repo.installation_id, http=http, jwt=jwt, token_cache=cache
        )
        async with sessionmaker() as s:
            written = await audit_repo(s, gh, repo)
            await _maybe_upload_sarif(s, gh, repo)
            gate.note(gh)
            return written

    async with httpx.AsyncClient(timeout=30) as http:
        cache: TokenCache = {}
        counts = await bounded_gather(
            [audit_one(r, http, cache) for r in repos],
            limit=settings.fetch_concurrency,
        )
    return sum(counts)


async def audit_repo_task(ctx: dict, repo_id: int) -> int:
    """Enqueued on push to .github/workflows/** — re-audit a single repo."""
    settings = get_settings()
    if not settings.github_app_id or not settings.github_app_private_key_path:
        return 0
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session, httpx.AsyncClient(timeout=30) as http:
        repo = await get_repo(session, repo_id)
        if repo is None or not repo.watched:
            return 0
        # End the read transaction (objects stay loaded: expire_on_commit=False) so no pooled
        # connection sits idle-in-transaction across audit_repo's GitHub fetch phase (P1 #20).
        await session.commit()
        gh = await client_for_installation(repo.installation_id, http=http, jwt=app_jwt())
        written = await audit_repo(session, gh, repo)
        await _maybe_upload_sarif(session, gh, repo)
        return written


# Drift severities worth alerting on. "identical"/"minor" (whitespace + comments) is where most of
# a healthy fleet lives, so alerting on those would drown the signal.
_DRIFT_ALERT_SEVERITIES = frozenset(
    {DriftSeverity.CONTENT_DRIFT.value, DriftSeverity.STRUCTURAL_DRIFT.value}
)


async def drift_sweep(ctx: dict) -> int:
    """Cron task: bind each repo's workflows to matching templates and score their drift.

    Returns the number of bindings checked. No-ops if the App or templates aren't configured.
    """
    settings = get_settings()
    if not settings.github_app_id or not settings.github_app_private_key_path:
        return 0
    if not await _claim_sweep_lease("drift", ttl_seconds=3600):
        return 0
    jwt = app_jwt()
    gate = RateGate(settings.rate_limit_floor)
    sessionmaker = get_sessionmaker()
    async with sessionmaker() as session:
        templates = {t.name: t for t in await list_templates(session)}
        if not templates:
            return 0
        # snapshot the canonical YAML so concurrent tasks don't touch detached ORM objects
        canon = {name: (t.id, t.canonical_yaml) for name, t in templates.items()}
        repos = await list_repos(session, watched_only=True)

    async def drift_one(repo, http, cache: TokenCache) -> int:
        if gate.tripped:
            return 0
        gh = await client_for_installation(
            repo.installation_id, http=http, jwt=jwt, token_cache=cache
        )
        paths = await gh.list_workflow_files(repo.owner, repo.name)
        gate.note(gh)
        bound = autobind_paths(list(canon), paths)
        # Fetch + diff every candidate first (network), THEN write — so the DB connection isn't
        # held across GitHub I/O (review §5 M2), mirroring reconcile_one / the audit sweep.
        scored: list[tuple[str, int, str]] = []  # (path, template_id, severity)
        for path, tpl_name in bound.items():
            tpl_id, tpl_yaml = canon[tpl_name]
            candidate = await gh.get_file_text(repo.owner, repo.name, path)
            report = compute_drift(tpl_yaml, candidate, path=path)
            scored.append((path, tpl_id, report.severity.value))
        if not scored:
            return 0
        async with sessionmaker() as s:
            for path, tpl_id, severity in scored:
                binding = await create_binding(s, repo_id=repo.id, template_id=tpl_id, path=path)
                await update_binding_drift(s, binding, severity=severity)
            await s.commit()
            # Alert on meaningful divergence only ("minor"/"identical" is the steady state of any
            # real fleet and would be pure noise). Keyed by severity as well as path, so a binding
            # sitting at the same severity stays quiet while a *change* in how far it has drifted
            # alerts again.
            slug = f"{repo.owner}/{repo.name}"
            # A binding back at a quiet severity ends its drift episode: release its alert keys so
            # drifting again later alerts again (the ledger used to silence a path forever).
            settled = [
                f"drift:{repo.id}:{path}:{sev}"
                for path, _tpl_id, severity in scored
                if severity not in _DRIFT_ALERT_SEVERITIES
                for sev in _DRIFT_ALERT_SEVERITIES
            ]
            if settled:
                await clear_notified(s, settled)
                await s.commit()
            await dispatch_many(
                s,
                [
                    Alert(
                        f"drift:{repo.id}:{path}:{severity}",
                        "drift.detected",
                        title=f"Workflow drifted ({severity}) — {slug}",
                        body=f"{path} no longer matches its canonical template ({severity} drift).",
                    )
                    for path, _tpl_id, severity in scored
                    if severity in _DRIFT_ALERT_SEVERITIES
                ],
            )
        return len(scored)

    async with httpx.AsyncClient(timeout=30) as http:
        cache: TokenCache = {}
        counts = await bounded_gather(
            [drift_one(r, http, cache) for r in repos],
            limit=settings.fetch_concurrency,
        )
    return sum(counts)


async def prune_retention(ctx: dict) -> int:
    """Cron task: enforce the payload-retention policy (Phase 5.6). Returns rows pruned.

    Nulls ``raw_payload`` on runs/jobs older than ``raw_payload_retention_days`` (normalized
    columns stay — history remains queryable) and deletes ``processed_deliveries`` rows older
    than ``delivery_retention_days``. Both dimensions batch their writes so a large backlog
    never holds a long lock. Lease-guarded like the sweeps; 0 disables a dimension.
    """
    settings = get_settings()
    if settings.raw_payload_retention_days <= 0 and settings.delivery_retention_days <= 0:
        return 0
    if not await _claim_sweep_lease("prune", ttl_seconds=3600):
        return 0
    now = datetime.now(UTC)
    pruned = 0
    async with get_sessionmaker()() as session:
        if settings.raw_payload_retention_days > 0:
            cutoff = now - timedelta(days=settings.raw_payload_retention_days)
            pruned += await prune_run_payloads(session, cutoff=cutoff)
            pruned += await prune_job_payloads(session, cutoff=cutoff)
        if settings.delivery_retention_days > 0:
            cutoff = now - timedelta(days=settings.delivery_retention_days)
            pruned += await prune_deliveries(session, cutoff=cutoff)
    if pruned:
        log.info("retention pruning removed payloads/rows: %d", pruned)
    return pruned


async def radar_alert_sweep(ctx: dict) -> int:
    """Cron task: scan the deprecation radar and alert on entries that are overdue or urgent
    (deadline within 90 days). De-duped via the notification ledger so each entry alerts once as it
    crosses into urgency; a still-urgent entry on the next daily sweep is silent. Returns alerts.
    """
    if not get_settings().notifications_enabled:
        return 0
    if not await _claim_sweep_lease("radar_alert", ttl_seconds=3600):
        return 0
    alerts: list[Alert] = []
    async with get_sessionmaker()() as session:
        report = await scan_fleet(session, as_of=datetime.now(UTC).date())
        for entry in report.entries:
            if entry.status not in ("overdue", "urgent"):
                continue
            when = (
                f"{abs(entry.days_until)} days overdue"
                if entry.days_until is not None and entry.days_until < 0
                else f"due in {entry.days_until} days"
            )
            alerts.append(
                Alert(
                    f"radar:{entry.id}:{entry.status}",
                    "radar.deadline",
                    title=f"Deprecation {entry.status}: {entry.target}",
                    body=f"{entry.target} → {entry.replacement} ({when}), affecting "
                    f"{entry.workflows} workflow(s) in {entry.repos} repo(s).",
                    link=entry.reference,
                )
            )
        sent = await dispatch_many(session, alerts)
    if sent:
        log.info("radar alert sweep sent %d deprecation alert(s)", sent)
    return sent


async def advisory_watch_sweep(ctx: dict) -> int:
    """Cron task: poll GHSA for actions-ecosystem advisories, refresh the stored inventory, and
    alert on any advisory that names an action a watched workflow uses.

    The poll runs regardless of the notifications switch (it keeps the watch endpoint's data fresh);
    a poll failure is non-fatal — the fleet scan falls back to the last-known advisories. Alerts are
    gated on ``notifications_enabled`` and de-duped via the ledger so each (advisory, action) fires
    once. Returns the number of alerts sent. GHSA's ``/advisories`` is public, so this works
    unauthenticated; a configured PAT (``github_token``) only raises the rate limit.

    The App JWT is deliberately never used here: it is the most powerful credential in the system
    (it mints installation tokens for every installation) and belongs only on ``/app/*`` calls —
    not on a paginated public endpoint whose next-page links come from response headers (P1 #21).
    """
    if not await _claim_sweep_lease("advisory_watch", ttl_seconds=3600):
        return 0
    settings = get_settings()
    token = settings.github_token or None
    async with get_sessionmaker()() as session:
        try:
            async with httpx.AsyncClient(timeout=30) as http:
                records = await poll_advisories(http, base_url=settings.github_api_url, token=token)
            if records:
                await upsert_advisories(
                    session, advisory_rows(records, fetched_at=datetime.now(UTC))
                )
                await session.commit()
        except Exception:  # a poll failure must not sink the scan/alert of known advisories
            log.exception("advisory poll failed; scanning last-known advisories")

        report = await advisory_scan_fleet(session, as_of=datetime.now(UTC))
        if not settings.notifications_enabled:
            return 0
        alerts = []
        for e in report.entries:
            patched = f" Patched: {e.first_patched}." if e.first_patched else ""
            alerts.append(
                Alert(
                    f"advisory:{e.ghsa_id}:{e.package}",
                    "advisory.match",
                    title=f"Security advisory ({e.severity}): {e.package}",
                    body=f"{e.summary} Affects {e.workflows} workflow(s) in {e.repos} repo(s)."
                    f"{patched}",
                    link=e.url,
                )
            )
        sent = await dispatch_many(session, alerts)
    if sent:
        log.info("advisory watch sweep sent %d advisory alert(s)", sent)
    return sent


# A lane stops taking new repos after this long; the pump starts it again within a minute.
_LANE_BUDGET = 300  # seconds


async def campaign_lane(ctx: dict, lane: int) -> int:
    """Work through campaign repos one at a time until none is due. Returns how many it did."""
    started, done, tokens = time.monotonic(), 0, {}
    async with campaigns.github_http() as http:
        while time.monotonic() - started < _LANE_BUDGET and await campaigns.run_next(
            ctx["redis"], http, tokens
        ):
            done += 1
    return done


async def campaign_pump(ctx: dict) -> bool:
    """Every minute: report that a worker is alive, and start the lanes if a campaign has work
    that is due."""
    async with get_sessionmaker()() as session:
        await beat_worker_heartbeat(session)
        finished = await campaign_queue.requeue_abandoned(session)
        due = await campaign_queue.has_due_work(session)
    if due:
        await wake_campaign_lanes(ctx["redis"])
    for campaign in finished:
        await campaigns.alert_done(campaign)
    return due


async def _on_startup(ctx: dict) -> None:
    """Configure tracing (so worker spans export too), and report that a worker is up."""
    setup_tracing("actionsplane-worker")
    try:
        async with get_sessionmaker()() as session:
            await beat_worker_heartbeat(session)
    except Exception:  # the pump reports it within a minute anyway
        log.warning("couldn't report that the worker is up", exc_info=True)


class WorkerSettings:
    """arq worker entrypoint: ``arq actionsplane.sync.worker.WorkerSettings``."""

    on_startup: ClassVar = _on_startup
    functions: ClassVar[list] = [
        process_event,
        audit_repo_task,
        # keep_result=0 for the same reason as below: a check that failed must be able to run again.
        func(regression_check, keep_result=0, timeout=900),
        # keep_result=0: arq refuses a job id whose result is still stored, so a lane couldn't be
        # started again for an hour. wake_campaign_lanes covers the results arq stores regardless.
        func(
            campaign_lane,
            keep_result=0,
            timeout=_LANE_BUDGET + campaigns.TARGET_TIMEOUT + 60,
        ),
    ]
    cron_jobs: ClassVar[list] = [
        cron(campaign_pump, minute=set(range(60))),  # every minute: due campaign work
        cron(regression_pump, minute=set(range(60))),  # every minute: due regression checks
        cron(reconcile, minute=set(range(0, 60, 5))),  # every 5 min
        cron(reconcile_regressions, minute=set(range(2, 60, 5))),  # every 5 min, after reconcile
        # minute={0} is load-bearing: arq treats an omitted minute as "every minute", so without
        # it the fleet audit re-fired 60x per window (review 2026-11, P0 #1).
        cron(audit_all, hour=set(range(0, 24, 6)), minute={0}),  # every 6 h: org-wide audit
        cron(drift_sweep, hour=set(range(0, 24, 6)), minute={30}),  # every 6 h: drift sweep
        cron(prune_retention, hour={4}, minute={45}),  # daily: payload retention (Phase 5.6)
        cron(radar_alert_sweep, hour={6}, minute={15}),  # daily: deprecation-deadline alerts
        cron(
            advisory_watch_sweep, hour={6}, minute={45}
        ),  # daily: GHSA advisory watch (roadmap #7)
    ]

    # Explicit runtime bounds (review 3, 4d): sweeps over many repos can run minutes, so give jobs
    # a generous timeout; cap concurrency; keep results briefly for debuggability. Defaults left
    # implicit before this made a slow sweep's behaviour (and lease TTL sizing) unclear.
    job_timeout: ClassVar[int] = _SWEEP_JOB_TIMEOUT  # 900s
    max_jobs: ClassVar[int] = 10
    keep_result: ClassVar[int] = 3600  # seconds

    # arq reads this as a RedisSettings *instance* (not a callable). Resolved at import from the
    # env-driven DSN, which is set before the arq worker loads WorkerSettings.
    redis_settings: ClassVar[RedisSettings] = RedisSettings.from_dsn(
        get_settings().effective_redis_url
    )
