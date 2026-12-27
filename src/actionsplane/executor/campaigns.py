"""Campaign orchestration (plan §5.4, Phase 4).

A campaign applies one operation across many repos, always via PRs. Lifecycle is dry-run-first:
``run_dry_run`` computes per-repo diffs (no writes) and records the resolved tag→SHA map on the
campaign; ``apply_campaign`` reuses that exact map so the SHAs that land match the reviewed diff.

Fail-closed safety: bulk apply requires both ``bulk_edits_enabled`` AND configured API auth (an
env ``api_token`` or any named DB token — so org-wide writes can't be triggered on an
unauthenticated API). Per-target status tracks each repo independently.

Transactions: no DB transaction is held across GitHub I/O. Targets and repos are read up front,
that read transaction is ended, and each target's outcome is committed as soon as it is known —
so a PR that GitHub opened is recorded even if a later target hangs, the request is cancelled or
the process dies (it used to be one commit at the very end; P1 #15).
"""

from __future__ import annotations

import httpx

from actionsplane.api.auth import auth_configured
from actionsplane.config import get_settings
from actionsplane.db.models import Campaign, CampaignTarget, Repo
from actionsplane.db.repository import get_repo, list_targets
from actionsplane.executor.service import dry_run_repo, open_pr_for_edits
from actionsplane.github.factory import TokenCache, app_jwt, client_for_installation
from actionsplane.notifications import dispatch_once

# campaign.params resolved-map (de)serialization — JSONB needs string-friendly entries
_KEYSEP = "\t"


def _dump_resolved(resolved: dict[tuple[str, str, str], str]) -> list[list[str]]:
    return [[o, r, ref, sha] for (o, r, ref), sha in resolved.items()]


def _load_resolved(rows: list) -> dict[tuple[str, str, str], str]:
    return {(o, r, ref): sha for o, r, ref, sha in rows}


async def _load_targets(session, campaign: Campaign) -> list[tuple[CampaignTarget, Repo | None]]:
    """Read every target + its repo, then end the read transaction (objects stay loaded:
    ``expire_on_commit=False``) so nothing is held open across the GitHub calls that follow."""
    pairs = [
        (target, await get_repo(session, target.repo_id))
        for target in await list_targets(session, campaign_id=campaign.id)
    ]
    await session.commit()
    return pairs


async def run_dry_run(session, campaign: Campaign) -> Campaign:
    """Compute per-repo diffs for the campaign and store them + the resolved SHAs. No writes."""
    jwt = app_jwt()
    resolved_all: dict[tuple[str, str, str], str] = {}
    async with httpx.AsyncClient(timeout=30) as http:
        cache: TokenCache = {}
        for target, repo in await _load_targets(session, campaign):
            if repo is None:
                target.status, target.error = "failed", "repo not found"
                await session.commit()
                continue
            try:
                gh = await client_for_installation(
                    repo.installation_id, http=http, jwt=jwt, token_cache=cache
                )
                edits, resolved = await dry_run_repo(
                    gh,
                    repo.owner,
                    repo.name,
                    operation=campaign.operation,
                    known=resolved_all,
                    params=campaign.params,
                )
                resolved_all.update(resolved)
                target.diff_preview = "\n".join(e.diff for e in edits) or None
                target.status = "dry-run-ok"
            except Exception as exc:  # one repo failing shouldn't abort the campaign
                target.status, target.error = "failed", str(exc)[:500]
            await session.commit()
    campaign.params = {**(campaign.params or {}), "resolved": _dump_resolved(resolved_all)}
    campaign.status = "dry-run-ok"
    await session.commit()
    return campaign


async def apply_campaign(session, campaign: Campaign) -> Campaign:
    """Open PRs for each dry-run-ok target, reusing the resolved SHAs from the dry-run.

    Requires bulk edits enabled AND API auth configured (fail-closed).
    """
    settings = get_settings()
    if not settings.bulk_edits_enabled:
        raise PermissionError("bulk edits are disabled (set ACTIONSPLANE_BULK_EDITS_ENABLED=true)")
    if not await auth_configured(session):
        raise PermissionError("bulk edits require API auth (an env or named API token)")

    resolved = _load_resolved((campaign.params or {}).get("resolved", []))
    jwt = app_jwt()
    rationale = f"Automated by ActionsPlane campaign `{campaign.name}` ({campaign.operation})."
    async with httpx.AsyncClient(timeout=30) as http:
        cache: TokenCache = {}
        for target, repo in await _load_targets(session, campaign):
            if target.status != "dry-run-ok" or not target.diff_preview or repo is None:
                continue
            try:
                gh = await client_for_installation(
                    repo.installation_id, http=http, jwt=jwt, token_cache=cache
                )
                # reuse the previewed SHA map — no fresh HEAD resolution
                edits, _ = await dry_run_repo(
                    gh,
                    repo.owner,
                    repo.name,
                    operation=campaign.operation,
                    resolved=resolved,
                    params=campaign.params,
                )
                if not edits:
                    continue
                pr = await open_pr_for_edits(
                    gh,
                    repo.owner,
                    repo.name,
                    edits,
                    base_branch=repo.default_branch,
                    operation_id=f"{campaign.operation}-{campaign.id}",
                    rationale=rationale,
                )
                target.pr_number, target.pr_url, target.status = (
                    pr["number"],
                    pr["html_url"],
                    "pr-opened",
                )
            except Exception as exc:
                target.status, target.error = "conflict", str(exc)[:500]
            await session.commit()  # record this PR now, before the next target's GitHub I/O
    campaign.status = "applied"
    await session.commit()

    # Alert operators that a fleet fix landed (once per campaign apply).
    targets = await list_targets(session, campaign_id=campaign.id)
    opened = [t for t in targets if t.pr_url]
    errored = [t for t in targets if t.status == "conflict"]
    link = opened[0].pr_url if opened else None
    body = (
        f"Campaign “{campaign.name}” ({campaign.operation}) applied: "
        f"{len(opened)} PR(s) opened" + (f", {len(errored)} failed" if errored else "") + "."
    )
    await dispatch_once(
        session,
        f"campaign:{campaign.id}",
        "campaign.pr",
        title="Fix campaign applied",
        body=body,
        link=link,
    )
    return campaign
