"""Workflow YAML → typed AST parser (plan §4, Phase 2).

Parses a workflow file into the ``Workflow`` / ``Job`` / ``Step`` Pydantic models the audit and
drift engines reason over. We load with ruamel in safe mode for analysis; the *editor* uses a
separate round-trip load to preserve comments when rewriting.

YAML 1.1 quirk: a bare ``on:`` key parses as the boolean ``True`` (likewise ``yes``/``no``), so we
normalise that back to the string ``"on"`` before building the model.
"""

from __future__ import annotations

import io
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.nodes import CollectionNode, MappingNode, Node

from actionsplane.models.workflow import Job, Step, Workflow

# A few lines of YAML aliases can stand for millions of values, or gigabytes of text. Real workflows
# have a few thousand values.
_MAX_NODES = 100_000
_MAX_CHARS = 4_000_000


def _load(text: str) -> Any:
    yaml = YAML(typ="safe")  # not shared: it holds the state of the file it's reading
    root = yaml.compose(io.StringIO(text))
    if root is None:
        return None
    _check_unfolded_size(root)
    return yaml.constructor.construct_document(root)


def _check_unfolded_size(root: Node) -> None:
    """Refuse a document that gets too big once every alias is written out. Building the model
    writes them out, and so does YAML's own ``<<`` merge."""
    todo, count, chars = [root], 1, 0
    while todo:
        node = todo.pop()
        if isinstance(node, CollectionNode):
            parts = node.value
            if isinstance(node, MappingNode):
                parts = [part for pair in parts for part in pair]
            count += len(parts)
        else:
            parts = []
            chars += len(node.value)
        if count > _MAX_NODES or chars > _MAX_CHARS:
            raise ValueError("workflow is too big once its aliases are written out")
        todo += parts


def _normalize_on(data: dict[Any, Any]) -> Any:
    # `on:` -> True under YAML 1.1; recover the trigger spec from either key.
    if "on" in data:
        return data["on"]
    return data.get(True)


def _build_step(raw: dict[str, Any]) -> Step:
    return Step(
        id=raw.get("id"),
        name=raw.get("name"),
        uses=raw.get("uses"),
        run=raw.get("run"),
        **{"with": raw.get("with", {}) or {}},
        env=raw.get("env", {}) or {},
    )


def _build_job(job_id: str, raw: dict[str, Any]) -> Job:
    steps = [_build_step(s) for s in _list(raw.get("steps")) if isinstance(s, dict)]
    needs = raw.get("needs") or []
    return Job(
        id=job_id,
        name=raw.get("name"),
        runs_on=raw.get("runs-on"),
        permissions=raw.get("permissions"),
        steps=steps,
        uses=raw.get("uses"),
        needs=needs if isinstance(needs, list) else [needs],
    )


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def parse_workflow(text: str, path: str) -> Workflow:
    """Parse workflow YAML text into a typed ``Workflow``. Raises on non-mapping documents."""
    try:
        data = _load(text)
    except RecursionError as exc:
        # Pathologically nested YAML (hostile input) blows the interpreter stack inside ruamel.
        # Convert to the parser's normal failure mode (ValueError) so callers' existing
        # skip-unparseable-file handling applies instead of a stack-exhaustion crash (review §4).
        raise ValueError(f"{path}: workflow nesting exceeds parser limits") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: workflow root is not a mapping")
    jobs_raw = data.get("jobs") or {}
    if not isinstance(jobs_raw, dict):
        raise ValueError(f"{path}: `jobs` is not a mapping")
    jobs = {
        str(jid): _build_job(str(jid), jraw)
        for jid, jraw in jobs_raw.items()
        if isinstance(jraw, dict)
    }
    return Workflow(
        path=path,
        name=data.get("name"),
        on=_normalize_on(data),
        permissions=data.get("permissions"),
        concurrency=data.get("concurrency"),
        jobs=jobs,
    )
