"""Campaign execution: the GitHub side of one repo's preview or PR (plan §5.4, ADR-0002).

A campaign applies one operation across many repos, always through PRs and always preview first. The
API only records what someone asked for; the worker calls :func:`run_next` until nothing is due, and
each call does one repo. Where each repo stands is ``campaign_queue``'s job.

The commit SHAs a preview resolves are kept on the campaign and reused when its PRs are opened, so a
tag that moves in between can't change what lands.

No DB transaction is held across GitHub I/O.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import httpx
from arq.connections import ArqRedis
from sqlalchemy.ext.asyncio import AsyncSession

from actionsplane.api.auth import auth_configured
from actionsplane.config import get_settings
from actionsplane.db.base import get_sessionmaker
from actionsplane.db.models import Campaign, CampaignTarget, Repo
from actionsplane.db.repository import get_campaign, get_repo, list_targets, record_write_audit
from actionsplane.executor import campaign_queue, pacing
from actionsplane.executor.service import dry_run_repo, open_pr_for_edits, pull_request_status
from actionsplane.github.client import GitHubClient, rate_limited_until
from actionsplane.github.factory import TokenCache, app_jwt, client_for_installation
from actionsplane.models.enums import CampaignStatus, TargetStatus
from actionsplane.notifications import dispatch_once

log = logging.getLogger(__name__)

# The longest one repo may take. Shorter than ``campaign_queue.CLAIM_TTL`` on purpose.
TARGET_TIMEOUT = 600  # seconds

_Resolved = dict[tuple[str, str, str], str]


def github_http() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=30)


def _dump_resolved(resolved: _Resolved) -> list[list[str]]:
    """JSONB has no tuple keys, so the tag→SHA map is stored as rows."""
    return [[o, r, ref, sha] for (o, r, ref), sha in resolved.items()]


def _load_resolved(campaign: Campaign) -> _Resolved:
    rows = (campaign.params or {}).get("resolved", [])
    return {(o, r, ref): sha for o, r, ref, sha in rows}


def _reason(exc: Exception) -> str:
    """Why a repo failed, in words a person can act on."""
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            message = exc.response.json().get("message")
        except (ValueError, AttributeError):
            message = None
        return f"GitHub answered {exc.response.status_code}: {message or 'no details'}"[:500]
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return "GitHub took too long to answer"
    return (str(exc) or type(exc).__name__)[:500]


class _RateLimitedError(Exception):
    """The installation's request budget is nearly gone; ``until`` is when it refills."""

    def __init__(self, until: datetime) -> None:
        super().__init__("GitHub's rate limit is nearly used up")
        self.until = until


async def require_bulk_edits(session: AsyncSession) -> None:
    """Fail closed: opening PRs needs the bulk-edits opt-in AND a token-protected API, so
    fleet-wide writes can't be triggered on an unauthenticated install."""
    if not get_settings().bulk_edits_enabled:
        raise PermissionError("bulk edits are disabled (set ACTIONSPLANE_BULK_EDITS_ENABLED=true)")
    if not await auth_configured(session):
        raise PermissionError("bulk edits require API auth (an env or named API token)")


async def run_next(redis: ArqRedis, http: httpx.AsyncClient, tokens: TokenCache) -> bool:
    """Do one repo's worth of campaign work. False when nothing is due.

    Previews go first: they write nothing, and someone is usually waiting for one.
    """

    async def within_write_limit(target: CampaignTarget) -> bool:
        # A branch, one commit per changed file, and the PR. Checked before any GitHub call, so a
        # campaign that is waiting its turn costs nothing.
        files = sum(line.startswith("--- a/") for line in (target.diff_preview or "").split("\n"))
        return await pacing.reserve_writes(redis, files + 2)

    maker = get_sessionmaker()
    async with maker() as session:
        target = await campaign_queue.claim(session, TargetStatus.PENDING)
        if target is None:
            target = await campaign_queue.claim(
                session, TargetStatus.QUEUED, admit=within_write_limit
            )
    if target is None:
        return False
    preview = target.status == TargetStatus.PREVIEWING.value
    try:
        async with asyncio.timeout(TARGET_TIMEOUT):
            await (_preview if preview else _open_pr)(http, tokens, target)
    except asyncio.CancelledError:  # the worker is shutting down
        async with maker() as session:
            await campaign_queue.release(session, target)
        raise
    except Exception as exc:  # one repo failing never stops the rest
        until = exc.until if isinstance(exc, _RateLimitedError) else rate_limited_until(exc)
        if until is not None:
            await _wait_for_rate_limit(target, until)
        else:
            log.warning(
                "campaign %s failed for repo %s", target.campaign_id, target.repo_id, exc_info=True
            )
            failed = TargetStatus.FAILED if preview else TargetStatus.CONFLICT
            await _record(target, status=failed.value, error=_reason(exc))
    return True


async def _wait_for_rate_limit(target: CampaignTarget, until: datetime) -> None:
    log.info("GitHub rate limit: campaign %s waits until %s", target.campaign_id, until)
    async with get_sessionmaker()() as session:
        await campaign_queue.release(session, target, retry_at=until)
        repo = await get_repo(session, target.repo_id)
        if repo is not None:
            await campaign_queue.hold_installation(session, repo.installation_id, until=until)


async def _load(target: CampaignTarget) -> tuple[Campaign, Repo]:
    async with get_sessionmaker()() as session:
        campaign = await get_campaign(session, target.campaign_id)
        repo = await get_repo(session, target.repo_id)
    if campaign is None or repo is None:
        raise RuntimeError("repository not found")
    return campaign, repo


async def _client(http: httpx.AsyncClient, tokens: TokenCache, repo: Repo) -> GitHubClient:
    gh = await client_for_installation(
        repo.installation_id, http=http, jwt=app_jwt(), token_cache=tokens
    )
    budget = gh.rate_budget
    if (
        budget.below(get_settings().rate_limit_floor)
        and budget.reset_at is not None
        and budget.reset_at > datetime.now(UTC)
    ):
        raise _RateLimitedError(budget.reset_at)  # leave the rest for webhooks and sweeps
    return gh


async def _preview(http: httpx.AsyncClient, tokens: TokenCache, target: CampaignTarget) -> None:
    """Work out one repo's diff and store it. Never writes to GitHub."""
    campaign, repo = await _load(target)
    gh = await _client(http, tokens, repo)
    known = _load_resolved(campaign)
    while True:
        edits, resolved = await dry_run_repo(
            gh,
            repo.owner,
            repo.name,
            operation=campaign.operation,
            known=known,
            params=campaign.params,
        )
        async with get_sessionmaker()() as session:
            campaign = await campaign_queue.lock_campaign(session, target.campaign_id)
            # Another repo may have resolved the same tag meanwhile, to a different commit if the
            # tag moved. The first answer wins, so the whole campaign pins to one commit.
            known = {**resolved, **_load_resolved(campaign)}
            if any(known[ref] != sha for ref, sha in resolved.items()):
                continue
            campaign.params = {**(campaign.params or {}), "resolved": _dump_resolved(known)}
            await campaign_queue.finish(
                session,
                campaign,
                target,
                status=TargetStatus.DRY_RUN_OK.value,
                diff_preview="\n".join(e.diff for e in edits) or None,
            )
            await session.commit()
            return


def _branch(campaign: Campaign) -> str:
    """The campaign's branch, the same on every retry. Campaign numbers start over with a new
    database, so the creation time keeps an old install's branch and PR from being picked up."""
    created = campaign.created_at
    if created.tzinfo is None:  # sqlite
        created = created.replace(tzinfo=UTC)
    return f"actionsplane/{campaign.operation}-{campaign.id}-{int(created.timestamp()):x}"


async def _open_pr(http: httpx.AsyncClient, tokens: TokenCache, target: CampaignTarget) -> None:
    """Open one repo's PR, continuing from wherever an earlier attempt got to."""
    campaign, repo = await _load(target)
    # Checked again here: a campaign can wait for hours after someone pressed the button.
    async with get_sessionmaker()() as session:
        await require_bulk_edits(session)
    if not repo.watched:
        raise RuntimeError("the repository was removed from the fleet")
    gh = await _client(http, tokens, repo)
    branch = _branch(campaign)
    pull = await gh.find_pull_request(repo.owner, repo.name, head=branch)
    status = pull_request_status(pull) if pull else None
    if pull is None:
        edits, _ = await dry_run_repo(
            gh,
            repo.owner,
            repo.name,
            operation=campaign.operation,
            resolved=_load_resolved(campaign),  # what the reviewer saw, never looked up again
            params=campaign.params,
        )
        if not edits:  # someone fixed it in the meantime
            await _record(target, status=TargetStatus.DRY_RUN_OK.value, diff_preview=None)
            return
        pull = await open_pr_for_edits(
            gh,
            repo.owner,
            repo.name,
            edits,
            base_branch=repo.default_branch,
            branch=branch,
            operation_id=f"{campaign.operation}-{campaign.id}",
            rationale=f"Automated by ActionsPlane campaign `{campaign.name}` "
            f"({campaign.operation}).",
        )
    await _record(
        target,
        pr=(f"{repo.owner}/{repo.name}", pull["html_url"]),
        status=(status or TargetStatus.PR_OPENED).value,
        pr_number=pull["number"],
        pr_url=pull["html_url"],
    )


async def _record(target: CampaignTarget, *, pr: tuple[str, str] | None = None, **outcome) -> None:
    """Store how a repo ended, and send the alert if it was the campaign's last one."""
    async with get_sessionmaker()() as session:
        campaign = await campaign_queue.lock_campaign(session, target.campaign_id)
        before = campaign.status
        await campaign_queue.finish(session, campaign, target, **outcome)
        if pr is not None:
            repo, url = pr
            await record_write_audit(
                session,
                actor="worker",
                action="campaign.pr",
                target=repo,
                detail={"campaign": campaign.id, "pr_url": url},
            )
        after = campaign.status
        await session.commit()
        if before == CampaignStatus.APPLYING.value and after in (
            CampaignStatus.APPLIED.value,
            CampaignStatus.FAILED.value,
        ):
            await _alert_done(session, campaign)


async def _alert_done(session: AsyncSession, campaign: Campaign) -> None:
    targets = await list_targets(session, campaign_id=campaign.id)
    opened = [t for t in targets if t.pr_url]
    failed = sum(t.status == TargetStatus.CONFLICT.value for t in targets)
    await dispatch_once(
        session,
        campaign_alert_key(campaign.id),
        "campaign.pr",
        title="Fix campaign applied",
        body=f"Campaign “{campaign.name}” ({campaign.operation}) applied: "
        f"{len(opened)} PR(s) opened" + (f", {failed} failed" if failed else "") + ".",
        link=opened[0].pr_url if opened else None,
    )


def campaign_alert_key(campaign_id: int) -> str:
    return f"campaign:{campaign_id}"
