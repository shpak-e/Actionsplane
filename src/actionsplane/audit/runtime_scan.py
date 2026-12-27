"""Transitive action-runtime scan (N4): read the runtime out of every action the fleet consumes.

Walks the distinct ``uses:`` refs the audit already persisted on ``workflow_relations``, fetches
each action's ``action.yml`` **at the ref the fleet pins**, and reports the ones declaring a
deprecated ``runs.using``. Composite actions are expanded one level, because that is exactly the
case a workflow author cannot see: your workflow pins a current version of a composite action, and
one of *its* steps is a dead-runtime action.

Bounded on purpose: distinct actions (not workflows) cap the request count, ``max_actions`` caps it
again, and the response reports both numbers so a truncated scan can never read as a clean bill of
health.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from actionsplane.audit.pins import classify
from actionsplane.audit.runtime_feed import (
    RUNTIME_FEED,
    RuntimeEntry,
    classify_runtime,
    parse_action_metadata,
)
from actionsplane.config import get_settings
from actionsplane.db.models import Repo
from actionsplane.db.repository import list_workflow_relations
from actionsplane.github.client import GitHubClient
from actionsplane.github.factory import TokenCache, app_jwt, client_for_installation
from actionsplane.sync.concurrency import bounded_gather

log = logging.getLogger(__name__)

DEFAULT_MAX_ACTIONS = 200
# Hard ceiling on ``max_actions`` for a request: each inspected action costs up to two GitHub
# reads from the installation's shared rate budget (P1 #8).
MAX_ACTIONS_CAP = 300
# Multiplier on ``max_actions`` for the total fetch ceiling, covering the extra reads the
# composite-action expansion adds on top of the seed set.
_TRANSITIVE_BUDGET = 3


@dataclass(frozen=True, slots=True)
class RuntimeImpact:
    action: str  # owner/repo
    ref: str  # the ref the fleet pins (or the resolved tag for a SHA pin)
    using: str
    replacement: str
    status: str  # removed | deprecated
    deadline: str | None
    days_until: int | None
    reference: str
    transitive_via: str | None  # the composite action that pulls this one in, if any
    workflows: int
    repos: int
    affected_repo_ids: list[int] = field(default_factory=list)
    samples: list[dict] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class RuntimeReport:
    as_of: str
    actions_scanned: int
    actions_total: int  # distinct actions in the fleet (> scanned when truncated)
    workflows_scanned: int
    unresolved: int  # actions whose metadata couldn't be read
    entries: list[RuntimeImpact]


def _sort_key(e: RuntimeImpact) -> tuple[int, int, str]:
    """Already-removed runtimes first (those jobs fail *today*), then soonest deadline."""
    order = {"removed": 0, "deprecated": 1}
    return (
        order.get(e.status, 2),
        e.days_until if e.days_until is not None else 10**9,
        e.action,
    )


def _pinned_ref(raw: str) -> tuple[str, str, str | None, str] | None:
    """(owner, repo, subpath, ref) for a marketplace action ref; None for local/docker refs, which
    have no ``action.yml`` we can read from the API, and for reusable-workflow refs
    (``org/repo/.github/workflows/x.yml@v1``), which are not actions at all. A SHA pin is read *at
    the SHA* — that is precisely the code the fleet runs, so it is the honest thing to inspect."""
    u = classify(raw)
    if not (u.owner and u.repo):
        return None
    sub = (u.subpath or "").strip("/") or None
    if sub and (sub.startswith(".github/workflows/") or sub.endswith((".yml", ".yaml"))):
        return None
    return (u.owner, u.repo, sub, u.ref or "HEAD")


def _action_key(owner: str, repo: str, sub: str | None, ref: str) -> str:
    return f"{owner}/{repo}{'/' + sub if sub else ''}@{ref}"


async def _fetch_metadata(gh: GitHubClient, owner: str, repo: str, sub: str | None, ref: str):
    text = await gh.get_action_metadata(owner, repo, ref, subpath=sub)
    return parse_action_metadata(text) if text is not None else None


async def scan_fleet_runtimes(
    session: AsyncSession,
    *,
    as_of: date,
    max_actions: int = DEFAULT_MAX_ACTIONS,
    sample_limit: int = 20,
    feed: tuple[RuntimeEntry, ...] = RUNTIME_FEED,
) -> RuntimeReport:
    """Which actions the fleet consumes still run on a deprecated runtime.

    Raises ``RuntimeError`` when no GitHub App is configured — reading a *consumed* action's
    metadata is inherently network work, unlike the rest of the radar.
    """
    settings = get_settings()
    if not settings.github_app_id or not settings.github_app_private_key_path:
        raise RuntimeError("GitHub App not configured — the runtime scan reads consumed actions")

    repo_full = {r.id: f"{r.owner}/{r.name}" for r in (await session.scalars(select(Repo))).all()}

    # distinct action ref -> the workflows that use it
    usage: dict[str, list[tuple[int, str]]] = {}  # key -> [(repo_id, path)]
    parts_of: dict[str, tuple[str, str, str | None, str]] = {}
    workflows_scanned = 0
    installation_id: int | None = None
    for rel in await list_workflow_relations(session):
        workflows_scanned += 1
        desc = rel.descriptor or {}
        for raw in desc.get("uses", []):
            parts = _pinned_ref(raw)
            if parts is None:
                continue
            key = _action_key(*parts)
            parts_of[key] = parts
            usage.setdefault(key, []).append((rel.repo_id, rel.path))

    if not usage:
        return RuntimeReport(
            as_of=as_of.isoformat(),
            actions_scanned=0,
            actions_total=0,
            workflows_scanned=workflows_scanned,
            unresolved=0,
            entries=[],
        )

    # Any installation can read a public action repo; take the first watched repo's.
    for rid in {rid for uses in usage.values() for rid, _ in uses}:
        repo_row = await session.get(Repo, rid)
        if repo_row is not None:
            installation_id = repo_row.installation_id
            break
    if installation_id is None:
        raise RuntimeError("no installation available to read action metadata")
    # Everything below is GitHub I/O: end the read transaction so the pooled connection isn't
    # held idle-in-transaction for the minutes a large scan can take (P1 #11).
    await session.commit()

    # Most-used actions first, so a truncated scan covers the highest-impact surface.
    ordered = sorted(usage.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:max_actions]
    fetch_budget = max_actions * _TRANSITIVE_BUDGET

    # Metadata is cached per action key, but a hit is recorded per (action, via) *pair*: the same
    # nested action reached directly and through a composite — or through two composites — is a
    # separate exposure each time. Deduping on the key alone dropped exactly the transitive case
    # this scan exists to find (P1 #9).
    meta_cache: dict[str, object] = {}
    hits: dict[str, tuple[RuntimeEntry, str, str, str | None]] = {}
    hit_usage: dict[str, list[tuple[int, str]]] = {}
    concurrency = max(1, settings.fetch_concurrency)

    async def _fetch_all(keys: list[str], gh: GitHubClient) -> None:
        async def one(key: str) -> None:
            owner, repo, sub, ref = parts_of[key]
            try:
                meta_cache[key] = await _fetch_metadata(gh, owner, repo, sub, ref)
            except Exception:  # one unreadable action must not fail the fleet scan
                meta_cache[key] = None

        await bounded_gather([one(k) for k in keys if k not in meta_cache], limit=concurrency)

    def _record(key: str, via: str | None, uses: list[tuple[int, str]]) -> None:
        meta = meta_cache.get(key)
        if meta is None or meta.using is None:
            return
        entry = classify_runtime(meta.using)
        if entry is None:
            return
        action, _, ref = key.rpartition("@")
        hit_key = f"{key}|{via or ''}"
        hits[hit_key] = (entry, action, ref, via)
        hit_usage.setdefault(hit_key, []).extend(uses)

    async with httpx.AsyncClient(timeout=30) as http:
        cache: TokenCache = {}
        gh = await client_for_installation(
            installation_id, http=http, jwt=app_jwt(), token_cache=cache
        )
        # Level 0: the actions workflows use directly, fetched with bounded concurrency.
        await _fetch_all([k for k, _ in ordered], gh)
        for key, uses in ordered:
            _record(key, None, uses)
        # Level 1 (depth 1 only): a composite action's own steps, attributed to that composite and
        # inheriting its usage. Bounded by what is left of the fetch budget.
        nested: list[tuple[str, str, list[tuple[int, str]]]] = []  # (key, via, uses)
        for key, uses in ordered:
            meta = meta_cache.get(key)
            if meta is None or meta.using != "composite":
                continue
            via = key.rpartition("@")[0]
            for nested_raw in meta.nested_uses:
                parts = _pinned_ref(nested_raw)
                if parts is None:
                    continue
                n_key = _action_key(*parts)
                parts_of.setdefault(n_key, parts)
                nested.append((n_key, via, uses))
        remaining = max(0, fetch_budget - len(meta_cache))
        pending = [k for k, _, _ in nested if k not in meta_cache]
        await _fetch_all(list(dict.fromkeys(pending))[:remaining], gh)
        for n_key, via, uses in nested:
            _record(n_key, via, uses)

    scanned = len(meta_cache)
    unresolved = sum(1 for m in meta_cache.values() if m is None or m.using is None)

    entries: list[RuntimeImpact] = []
    for hit_key, (entry, action, ref, via) in hits.items():
        uses = hit_usage.get(hit_key, [])
        repo_ids = sorted({rid for rid, _ in uses})
        days = (entry.deadline - as_of).days if entry.deadline else None
        entries.append(
            RuntimeImpact(
                action=action,
                ref=ref,
                using=entry.using,
                replacement=entry.replacement,
                status=entry.status,
                deadline=entry.deadline.isoformat() if entry.deadline else None,
                days_until=days,
                reference=entry.reference,
                transitive_via=via,
                workflows=len(uses),
                repos=len(repo_ids),
                affected_repo_ids=repo_ids,
                samples=[
                    {"repo": repo_full.get(rid, str(rid)), "path": path}
                    for rid, path in uses[:sample_limit]
                ],
            )
        )
    entries.sort(key=_sort_key)
    return RuntimeReport(
        as_of=as_of.isoformat(),
        actions_scanned=scanned,
        actions_total=len(usage),
        workflows_scanned=workflows_scanned,
        unresolved=unresolved,
        entries=entries,
    )
