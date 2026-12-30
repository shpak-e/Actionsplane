"""Typed workflow AST.

We parse workflow YAML into these Pydantic models rather than reasoning over raw text
or regexes, because the audit/drift/edit engines need to reason structurally about
``jobs.*.steps[].uses``, ``permissions``, ``concurrency``, runner labels, etc. Round-trip
edits (preserving comments/formatting) are handled separately by ``ruamel.yaml`` in the
executor; these models are the *analysis* view.

The models accept whatever GitHub does: a number as a name, an expression in place of a mapping, a
runner group. A file we reject isn't audited at all.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, Field


def _as_text(value: object) -> object:
    """YAML reads `name: 3.12` or `run: true` as a number or a boolean. GitHub reads text."""
    return str(value) if isinstance(value, int | float | date) else value


Text = Annotated[str, BeforeValidator(_as_text)]


class Step(BaseModel):
    """A single step within a job."""

    id: Text | None = None
    name: Text | None = None
    uses: Text | None = None  # e.g. "actions/checkout@v4" — None for a `run:` step
    run: Text | None = None
    with_: object = Field(default_factory=dict, alias="with")  # a mapping, or an expression
    env: object = Field(default_factory=dict)  # likewise

    model_config = {"populate_by_name": True}


class Job(BaseModel):
    """A job within a workflow."""

    id: str  # the YAML key under `jobs:`
    name: Text | None = None
    runs_on: object = None  # a label, a list of labels, or {group, labels}
    permissions: object = None  # {scope: level}, or "read-all" / "write-all"
    steps: list[Step] = Field(default_factory=list)
    uses: Text | None = None  # reusable-workflow call at job level
    needs: list[Text] = Field(default_factory=list)


class Workflow(BaseModel):
    """A parsed ``.github/workflows/*.yml`` file."""

    path: str
    name: Text | None = None
    on: object = None  # trigger spec; kept loose, normalised by the audit engine
    permissions: object = None
    concurrency: object = None
    jobs: dict[str, Job] = Field(default_factory=dict)

    def all_uses(self) -> list[str]:
        """Every ``uses:`` reference in the workflow (step-level and job-level)."""
        refs: list[str] = []
        for job in self.jobs.values():
            if job.uses:
                refs.append(job.uses)
            refs.extend(s.uses for s in job.steps if s.uses)
        return refs
