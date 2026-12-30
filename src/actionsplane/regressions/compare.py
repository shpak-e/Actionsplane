"""Which findings did a change introduce? Pure: no GitHub, no database.

Findings are matched one for one, so an old problem never hides a second, new one next to it.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from operator import attrgetter

from actionsplane.audit.findings import Finding
from actionsplane.audit.pins import classify
from actionsplane.models.enums import FindingType, Severity

_RANK = {severity: rank for rank, severity in enumerate(Severity)}


@dataclass(frozen=True, slots=True)
class Located:
    """A finding and the workflow file it's in."""

    path: str
    finding: Finding

    @property
    def subject(self) -> str | None:
        """What it's about, without labels that can change: moving an unpinned action from v4 to v5
        is still the same problem, and so is renaming the step it's in."""
        ref = self.finding.ref
        used = classify(ref) if ref and self.finding.subject is None else None
        if used is None or used.action is None:
            return self.finding.subject or ref
        return f"{used.action}/{used.subpath or ''}"

    @property
    def exact(self) -> tuple:
        """Equal for the very same problem."""
        return (self.finding.finding_type, self.finding.ref, self.finding.subject)

    @property
    def similar(self) -> tuple:
        """Equal for the same problem in another version or under another label."""
        return (self.finding.finding_type, self.subject)


def introduced(
    head: Iterable[Located], base: Iterable[Located], *, added: set[str], removed: set[str]
) -> list[Located]:
    """The findings in ``head`` that ``base`` doesn't account for.

    ``added`` and ``removed`` are the workflow files the change creates and deletes: a finding in a
    new file may have moved there from a deleted one.
    """
    known = _distinct(base)

    def same_place(new: Located, old: Located) -> bool:
        return new.path == old.path or (new.path in added and old.path in removed)

    def accounts_for(old: Located, new: Located) -> bool:
        # A tag swapped for a branch is a worse problem, not the old one, and so is a job that may
        # write to more than before.
        no_worse = _RANK[new.finding.severity] <= _RANK[old.finding.severity]
        had = old.finding.grants
        no_more = "*" in had or new.finding.grants <= had
        return no_worse and no_more and same_place(new, old)

    # What a whole workflow may write to, each of its jobs may too. So giving that to some jobs
    # instead is an improvement.
    wide = [old for old in known if _is_broad(old) and old.finding.ref is None]
    left = [
        new
        for new in _distinct(head)
        if new.finding.ref is None
        or not _is_broad(new)
        or not any(accounts_for(old, new) for old in wide)
    ]

    # Exact matches first, so a version bump can't use up the old finding of an untouched line.
    for key in (attrgetter("exact"), attrgetter("similar")):
        candidates: dict[tuple, list[Located]] = defaultdict(list)
        for old in known:
            candidates[key(old)].append(old)
        unmatched = []
        for new in left:
            same = candidates[key(new)]
            old = next((old for old in same if accounts_for(old, new)), None)
            if old is None:
                unmatched.append(new)
            else:
                same.remove(old)
        left = unmatched
        known = [old for olds in candidates.values() for old in olds]
    return left


def _is_broad(found: Located) -> bool:
    return found.finding.finding_type is FindingType.BROAD_PERMISSIONS


def _distinct(found: Iterable[Located]) -> list[Located]:
    """One per file and exact problem: the same line twice is one finding."""
    seen: dict[tuple, Located] = {}
    for f in found:
        seen.setdefault((f.path, *f.exact), f)
    return list(seen.values())
