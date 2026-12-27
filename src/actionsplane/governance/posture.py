"""Branch-protection posture + direct-push detection (W7, the differentiated read half).

``require_check_fleet`` can *write* one ruleset; this module answers the two questions an operator
actually asks before and after that write:

1. **"What protects our default branches right now?"** — a per-repo rollup of the effective rules
   (own + inherited org rulesets, plus legacy branch protection), so "we require PRs everywhere" is
   a fact instead of an assumption.
2. **"Is anything landing without review anyway?"** — a bounded sample of recent default-branch
   commits, classified by whether GitHub associates them with a pull request. Protection says what
   *should* happen; this says what *did*.

The classification functions are pure (rules in, summary out) so the interesting logic is testable
without a network; the async functions are thin I/O wrappers around them. Everything here is
read-only — no writes, no PRs, no admin grant needed.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from actionsplane.config import get_settings
from actionsplane.db.repository import get_repo, list_repos
from actionsplane.github.client import GitHubClient
from actionsplane.github.factory import TokenCache, app_jwt, client_for_installation
from actionsplane.sync.concurrency import bounded_gather

log = logging.getLogger(__name__)

# How many recent default-branch commits the direct-push scan samples per repo. Each commit costs
# one extra API call (the commit→PR association), so this is the knob that bounds the whole scan:
# it is a spot check for "is review actually happening", not an audit of all history.
DEFAULT_COMMIT_SAMPLE = 20
MAX_COMMIT_SAMPLE = 100


def summarize_branch_rules(rules: list[dict], *, legacy_protected: bool = False) -> dict[str, Any]:
    """Roll a branch's effective ruleset rules up into the posture facts the UI shows.

    ``rules`` is GitHub's ``/rules/branches/{branch}`` payload: a flat list of
    ``{"type", "ruleset_id", "parameters"}``. A repo can be protected by rulesets, by *legacy*
    branch protection, or both — ``legacy_protected`` carries the branch object's ``protected``
    flag so the old style isn't reported as "unprotected".
    """
    by_type = {str(r.get("type", "")) for r in rules}
    checks: list[str] = []
    reviews = 0
    for rule in rules:
        params = rule.get("parameters") or {}
        if rule.get("type") == "required_status_checks":
            for c in params.get("required_status_checks") or []:
                context = (c or {}).get("context") if isinstance(c, dict) else None
                if context:
                    checks.append(str(context))
        elif rule.get("type") == "pull_request":
            count = params.get("required_approving_review_count")
            if isinstance(count, int):
                reviews = max(reviews, count)

    requires_pr = "pull_request" in by_type
    blocks_force_push = "non_fast_forward" in by_type
    ruleset_ids = {r.get("ruleset_id") for r in rules if r.get("ruleset_id") is not None}
    protected = bool(rules) or legacy_protected

    # "protected" is deliberately strict: requiring a PR is the rule that makes every other control
    # (review, checks, campaigns landing as PRs) meaningful, so a branch anyone can push to is not
    # protected no matter how many status checks it declares.
    if requires_pr:
        status = "protected"
    elif protected:
        status = "partial"
    else:
        status = "unprotected"

    return {
        "protected": protected,
        "requires_pull_request": requires_pr,
        "required_approving_reviews": reviews,
        "required_checks": sorted(set(checks)),
        "blocks_force_push": blocks_force_push,
        "rulesets": len(ruleset_ids),
        "legacy_protection": legacy_protected,
        "status": status,
    }


def _http_detail(exc: httpx.HTTPStatusError) -> str:
    code = exc.response.status_code
    if code == 404:
        return "branch or repo not visible to the installation"
    if code == 403:
        return "the App lacks read access to this repo's protection settings"
    return f"GitHub returned {code}"


async def _repo_protection(gh: GitHubClient, owner: str, name: str, branch: str) -> dict[str, Any]:
    """Read one repo's effective protection. Legacy-protection lookup is best-effort: if the
    branch object isn't readable we still report the ruleset facts rather than failing the row."""
    legacy = False
    try:
        legacy = bool((await gh.get_branch(owner, name, branch)).get("protected"))
    except httpx.HTTPStatusError:
        log.debug("branch object unreadable for %s/%s@%s — rulesets only", owner, name, branch)
    rules = await gh.get_branch_rules(owner, name, branch)
    return summarize_branch_rules(rules, legacy_protected=legacy)


def rollup_protection(rows: list[dict]) -> dict[str, Any]:
    """Fleet-level counts over per-repo protection rows (the headline numbers)."""
    scanned = [r for r in rows if r.get("status") != "error"]
    return {
        "repos": len(rows),
        "scanned": len(scanned),
        "protected": sum(1 for r in scanned if r["status"] == "protected"),
        "partial": sum(1 for r in scanned if r["status"] == "partial"),
        "unprotected": sum(1 for r in scanned if r["status"] == "unprotected"),
        "errors": sum(1 for r in rows if r.get("status") == "error"),
        "requiring_checks": sum(1 for r in scanned if r.get("required_checks")),
    }


async def _select_repos(session: AsyncSession, repo_ids: list[int] | None) -> list:
    """The watched repos to inspect — an explicit id list is de-duplicated and narrowed to watched
    repos (an un-watched id must not buy GitHub calls). The read transaction is then ended so the
    pooled connection isn't held idle across the fan-out that follows."""
    if repo_ids:
        repos = []
        for rid in dict.fromkeys(repo_ids):
            repo = await get_repo(session, rid)
            if repo is not None and repo.watched:
                repos.append(repo)
    else:
        repos = await list_repos(session, watched_only=True)
    await session.commit()
    return repos


async def branch_protection_fleet(
    session: AsyncSession, *, repo_ids: list[int] | None = None
) -> dict[str, Any]:
    """Per-repo default-branch protection posture + a fleet rollup. Read-only.

    Raises ``RuntimeError`` when no GitHub App is configured (there is nothing to read against);
    per-repo failures land in that repo's row so one inaccessible repo can't blank the report.
    """
    settings = get_settings()
    if not settings.github_app_id or not settings.github_app_private_key_path:
        raise RuntimeError(
            "GitHub App not configured — branch protection needs installation access"
        )

    repos = await _select_repos(session, repo_ids)
    jwt = app_jwt()

    async def one(repo, http: httpx.AsyncClient, cache: TokenCache) -> dict[str, Any]:
        branch = repo.default_branch or "main"
        base = {"repo_id": repo.id, "repo": f"{repo.owner}/{repo.name}", "branch": branch}
        try:
            gh = await client_for_installation(
                repo.installation_id, http=http, jwt=jwt, token_cache=cache
            )
            return {**base, **await _repo_protection(gh, repo.owner, repo.name, branch)}
        except httpx.HTTPStatusError as exc:
            return {**base, "status": "error", "detail": _http_detail(exc)}
        except Exception as exc:  # one repo must never abort the fleet read
            return {**base, "status": "error", "detail": str(exc)[:200]}

    async with httpx.AsyncClient(timeout=30) as http:
        cache: TokenCache = {}
        rows = await bounded_gather(
            [one(r, http, cache) for r in repos], limit=settings.fetch_concurrency
        )
    rows.sort(key=lambda r: (r.get("status") != "unprotected", r.get("repo") or ""))
    return {"rollup": rollup_protection(rows), "repos": rows}


def classify_commit_sample(sample: list[dict]) -> dict[str, Any]:
    """Split a sampled commit list into PR-landed vs directly pushed.

    ``sample`` entries are ``{"sha", "author", "message", "committed_at", "pull_requests": int}``.
    A commit GitHub associates with no pull request reached the default branch without review —
    which is the thing branch protection is supposed to make impossible.
    """
    direct = [c for c in sample if not c.get("pull_requests")]
    actors: dict[str, int] = {}
    for c in direct:
        actor = str(c.get("author") or "unknown")
        actors[actor] = actors.get(actor, 0) + 1
    return {
        "sampled": len(sample),
        "direct_pushes": len(direct),
        "via_pull_request": len(sample) - len(direct),
        "actors": [
            {"actor": a, "commits": n}
            for a, n in sorted(actors.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "samples": [
            {
                "sha": str(c.get("sha") or "")[:12],
                "author": c.get("author"),
                "message": str(c.get("message") or "").split("\n", 1)[0][:120],
                "committed_at": c.get("committed_at"),
            }
            for c in direct[:5]
        ],
    }


async def _repo_direct_pushes(
    gh: GitHubClient, owner: str, name: str, branch: str, sample_size: int
) -> dict[str, Any]:
    commits = await gh.list_commits(owner, name, sha=branch, per_page=sample_size)
    sample: list[dict] = []
    for c in commits[:sample_size]:
        sha = str(c.get("sha") or "")
        if not sha:
            continue
        commit = c.get("commit") or {}
        author = (c.get("author") or {}).get("login") or (commit.get("author") or {}).get("name")
        pulls = await gh.list_pulls_for_commit(owner, name, sha)
        sample.append(
            {
                "sha": sha,
                "author": author,
                "message": commit.get("message"),
                "committed_at": (commit.get("committer") or {}).get("date"),
                "pull_requests": len(pulls),
            }
        )
    return classify_commit_sample(sample)


async def direct_push_fleet(
    session: AsyncSession, *, repo_ids: list[int] | None = None, sample: int = DEFAULT_COMMIT_SAMPLE
) -> dict[str, Any]:
    """Which repos have commits on the default branch that never went through a pull request.

    Bounded on purpose: ``sample`` commits per repo, and one commit→PR call each, so the cost is
    ``repos * (1 + sample)`` requests. It is a spot check, not a history audit — the report says
    how many it looked at so the number is never mistaken for "all of them".
    """
    settings = get_settings()
    if not settings.github_app_id or not settings.github_app_private_key_path:
        raise RuntimeError(
            "GitHub App not configured — direct-push detection needs installation access"
        )
    sample = max(1, min(int(sample), MAX_COMMIT_SAMPLE))

    repos = await _select_repos(session, repo_ids)
    jwt = app_jwt()

    async def one(repo, http: httpx.AsyncClient, cache: TokenCache) -> dict[str, Any]:
        branch = repo.default_branch or "main"
        base = {"repo_id": repo.id, "repo": f"{repo.owner}/{repo.name}", "branch": branch}
        try:
            gh = await client_for_installation(
                repo.installation_id, http=http, jwt=jwt, token_cache=cache
            )
            return {
                **base,
                "status": "ok",
                **await _repo_direct_pushes(gh, repo.owner, repo.name, branch, sample),
            }
        except httpx.HTTPStatusError as exc:
            return {**base, "status": "error", "detail": _http_detail(exc)}
        except Exception as exc:
            return {**base, "status": "error", "detail": str(exc)[:200]}

    async with httpx.AsyncClient(timeout=30) as http:
        cache: TokenCache = {}
        rows = await bounded_gather(
            [one(r, http, cache) for r in repos], limit=settings.fetch_concurrency
        )
    rows.sort(key=lambda r: (-int(r.get("direct_pushes") or 0), r.get("repo") or ""))
    scanned = [r for r in rows if r.get("status") == "ok"]
    return {
        "sample_size": sample,
        "rollup": {
            "repos": len(rows),
            "scanned": len(scanned),
            "repos_with_direct_pushes": sum(1 for r in scanned if r.get("direct_pushes")),
            "direct_pushes": sum(int(r.get("direct_pushes") or 0) for r in scanned),
            "commits_sampled": sum(int(r.get("sampled") or 0) for r in scanned),
            "errors": sum(1 for r in rows if r.get("status") == "error"),
        },
        "repos": rows,
    }
