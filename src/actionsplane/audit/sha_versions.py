"""Resolve SHA-pinned action refs back to the version they actually are (W8 follow-up).

The Deprecation Radar's blind spot: SHA-pinning — the thing the product spends its whole security
lane pushing you toward — *hides the version*. ``actions/upload-artifact@a1b2c3…`` is invisible to
an ``actions/upload-artifact@v3`` deprecation entry, so the fleets that took the pinning advice were
exactly the ones the radar under-reported. That is backwards, and this closes it.

Approach: list the action repo's tags once (one call per distinct action repo, not per ref), build
``sha -> tag`` and resolve each pinned ref through it. Best-effort by design — an unresolvable SHA
(tag deleted, action repo private, beyond the tag page) simply stays unresolved, so the radar keeps
its current behaviour rather than guessing a version.

Resolutions are persisted on the relation descriptor (``uses_resolved``) at audit time, so the fleet
scan itself stays pure DB reads.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

from actionsplane.audit.pins import classify
from actionsplane.models.enums import PinState

if TYPE_CHECKING:
    from actionsplane.github.client import GitHubClient

log = logging.getLogger(__name__)

# Tag pages walked per action repo. Popular actions carry a long tail of patch tags; the ones a
# deprecation entry cares about (v3, v4, …) are recent, and this bounds a pathological repo.
_TAG_PAGES = 3
_TAGS_PER_PAGE = 100


def pick_version_tag(tags: list[str]) -> str | None:
    """Choose the most useful tag when several point at the same commit.

    Actions publish both a moving major (``v4``) and the exact release (``v4.1.2``) on one commit.
    Prefer the *most specific* version tag, since it carries the major anyway and is more honest
    about what is pinned; fall back to any tag if none look like versions.
    """
    if not tags:
        return None
    versions = [t for t in tags if _looks_like_version(t)]
    if versions:
        return max(versions, key=lambda t: (t.count("."), len(t), t))
    return sorted(tags)[0]


def _looks_like_version(tag: str) -> bool:
    from actionsplane.audit.pins import _VERSION_TAG_RE  # single source of truth for the shape

    return bool(_VERSION_TAG_RE.match(tag))


async def resolve_sha_versions(gh: GitHubClient, uses_refs: Iterable[str]) -> dict[str, str]:
    """Map each SHA-pinned ``uses:`` ref to the version tag pointing at that commit.

    Returns ``{raw_uses_ref: tag}``, omitting anything that couldn't be resolved. One API call
    sequence per distinct action *repo* (deduped), not per ref — a fleet that pins twelve refs of
    ``actions/checkout`` costs one lookup.
    """
    # action repo -> {sha -> raw refs using it}
    wanted: dict[tuple[str, str], dict[str, list[str]]] = {}
    for raw in uses_refs:
        u = classify(raw)
        if u.pin_state is PinState.SHA_PINNED and u.owner and u.repo and u.ref:
            wanted.setdefault((u.owner, u.repo), {}).setdefault(u.ref.lower(), []).append(raw)
    if not wanted:
        return {}

    resolved: dict[str, str] = {}
    for (owner, repo), by_sha in wanted.items():
        try:
            tags = await gh.list_tags(owner, repo, per_page=_TAGS_PER_PAGE, max_pages=_TAG_PAGES)
        except Exception:  # a private/renamed/deleted action repo must not fail the audit
            log.debug("tag lookup failed for %s/%s — leaving its SHAs unresolved", owner, repo)
            continue
        sha_to_tags: dict[str, list[str]] = {}
        for tag in tags:
            sha = str((tag.get("commit") or {}).get("sha") or "").lower()
            name = str(tag.get("name") or "")
            if sha and name:
                sha_to_tags.setdefault(sha, []).append(name)
        for sha, raw_refs in by_sha.items():
            chosen = pick_version_tag(sha_to_tags.get(sha, []))
            if chosen:
                for raw in raw_refs:
                    resolved[raw] = chosen
    return resolved
