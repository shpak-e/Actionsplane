"""Which findings did a change introduce? Pure: no GitHub, no database.

Findings are matched one for one, so an old problem never hides a second, new one next to it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from actionsplane.audit.findings import Finding
from actionsplane.audit.pins import classify
from actionsplane.models.enums import Severity

_RANK = {severity: rank for rank, severity in enumerate(Severity)}


@dataclass(frozen=True, slots=True)
class Located:
    """A finding and the workflow file it's in."""

    path: str
    finding: Finding

    @property
    def subject(self) -> str | None:
        """What it's about, without the action's version: moving an unpinned action from v4 to v5
        is still the same problem."""
        ref = self.finding.ref
        used = classify(ref) if ref else None
        if used is None or used.action is None:
            return ref
        return f"{used.action}/{used.subpath or ''}"


def introduced(
    head: Iterable[Located], base: Iterable[Located], *, added: set[str], removed: set[str]
) -> list[Located]:
    """The findings in ``head`` that ``base`` doesn't account for.

    ``added`` and ``removed`` are the workflow files the change creates and deletes: a finding in a
    new file may have moved there from a deleted one.
    """
    left = _distinct(head)
    known = _distinct(base)

    def same_place(new: Located, old: Located) -> bool:
        return new.path == old.path or (new.path in added and old.path in removed)

    def same_ref(new: Located, old: Located) -> bool:
        return new.finding.ref == old.finding.ref

    def same_subject(new: Located, old: Located) -> bool:
        # A tag swapped for a branch is a worse problem, not the old one.
        no_worse = _RANK[new.finding.severity] <= _RANK[old.finding.severity]
        return new.subject == old.subject and no_worse

    # Exact matches first, so a version bump can't use up the old finding of an untouched line.
    rules: tuple[Callable[[Located, Located], bool], ...] = (same_ref, same_subject)
    for same_problem in rules:
        unmatched = []
        for new in left:
            for old in known:
                if (
                    new.finding.finding_type is old.finding.finding_type
                    and same_place(new, old)
                    and same_problem(new, old)
                ):
                    known.remove(old)
                    break
            else:
                unmatched.append(new)
        left = unmatched
    return left


def _distinct(found: Iterable[Located]) -> list[Located]:
    """One per file, type and reference: the same line twice is one finding."""
    seen: dict[tuple, Located] = {}
    for f in found:
        seen.setdefault((f.path, f.finding.finding_type, f.finding.ref), f)
    return list(seen.values())
