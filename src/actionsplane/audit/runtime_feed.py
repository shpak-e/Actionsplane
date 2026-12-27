"""Action-runtime deprecation feed + pure parser (N4 — the transitive half of W8).

The Deprecation Radar reads what a *workflow* declares: its runner labels and the action versions
it pins. It cannot see the thing that actually breaks a job when GitHub retires a Node runtime —
the ``runs.using`` declared inside each consumed action's own ``action.yml``. A workflow can be
fully SHA-pinned, on a current runner, using ``actions/foo@v4``, and still fail the day Node 20 is
removed because ``foo@v4`` is itself a ``node20`` action.

This module is the pure half: the runtime feed, a parser for an action's metadata file, and the
matcher. :mod:`actionsplane.audit.runtime_scan` supplies the (bounded) I/O around it.

Dates track GitHub's published runner schedule as of 2026-07; keep them reviewed — like the
deprecation feed, freshness is the product.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

import yaml


@dataclass(frozen=True, slots=True)
class RuntimeEntry:
    using: str  # the `runs.using` value, e.g. "node16"
    replacement: str
    status: str  # "removed" (jobs fail today) | "deprecated" (dated)
    deadline: date | None
    reference: str


RUNTIME_FEED: tuple[RuntimeEntry, ...] = (
    RuntimeEntry(
        "node12",
        "node24",
        "removed",
        date(2023, 9, 27),
        "https://github.blog/changelog/2023-node16-actions-transition",
    ),
    RuntimeEntry(
        "node16",
        "node24",
        "removed",
        date(2024, 10, 31),
        "https://github.blog/changelog/2024-node16-removal",
    ),
    RuntimeEntry(
        "node20",
        "node24",
        "deprecated",
        date(2026, 11, 1),  # "Fall 2026" per the Node 24 transition notice
        "https://github.blog/changelog/2026-node24-actions-transition",
    ),
)

_BY_USING = {e.using: e for e in RUNTIME_FEED}


@dataclass(frozen=True, slots=True)
class ActionMetadata:
    """What an action's ``action.yml`` says about how it runs."""

    using: str | None  # node20 | node24 | docker | composite | None (unparseable)
    # For composite actions: the `uses:` refs of their own steps — the transitive edge that makes
    # a runtime problem reachable from a workflow that never names the offending action.
    nested_uses: list[str] = field(default_factory=list)


def parse_action_metadata(text: str) -> ActionMetadata:
    """Parse an ``action.yml`` body into the runtime facts. Never raises — a malformed or
    unexpected metadata file yields ``using=None`` and is reported as unknown, not as safe."""
    try:
        data: Any = yaml.safe_load(text)
    except Exception:
        return ActionMetadata(using=None)
    if not isinstance(data, dict):
        return ActionMetadata(using=None)
    runs = data.get("runs")
    if not isinstance(runs, dict):
        return ActionMetadata(using=None)
    using = runs.get("using")
    using = str(using).strip().lower() if isinstance(using, str | int | float) else None

    nested: list[str] = []
    if using == "composite":
        for step in runs.get("steps") or []:
            if isinstance(step, dict) and isinstance(step.get("uses"), str):
                ref = step["uses"].strip()
                if ref:
                    nested.append(ref)
    return ActionMetadata(using=using, nested_uses=nested)


def classify_runtime(using: str | None) -> RuntimeEntry | None:
    """The feed entry for a runtime, or None when it isn't deprecated (or is unknown)."""
    return _BY_USING.get(using) if using else None
