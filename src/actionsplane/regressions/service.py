"""Run the regression check of one pull request (ADR-0003).

Compares the workflow files a PR changes with the commit it branched from, keeps the findings of a
type that a campaign already fixed in this repo, and posts the result on the PR. The files are only
read and parsed: nothing from the PR is ever run.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from actionsplane.audit.engine import audit_workflow
from actionsplane.audit.findings import fingerprint
from actionsplane.audit.immutable import resolve_immutable_refs
from actionsplane.audit.parser import parse_workflow
from actionsplane.db.base import get_sessionmaker
from actionsplane.db.models import RegressionCheck, Repo
from actionsplane.db.repository import get_repo
from actionsplane.github.client import GitHubClient, failure_reason, rate_limited_until
from actionsplane.github.factory import TokenCache, app_jwt, client_for_installation
from actionsplane.models.workflow import Workflow
from actionsplane.regressions import store
from actionsplane.regressions.compare import Located, introduced

log = logging.getLogger(__name__)

# What people pick as a required check on GitHub. Renaming it would break every such rule.
CHECK_NAME = "ActionsPlane regression check"

# Files read per PR. Real PRs change a few; this bounds what a hostile one can cost.
MAX_FILES = 100
# Regressions listed on GitHub, whose check text is limited to 65,535 characters.
_MAX_LISTED = 50
_MAX_STORED = 500

# Stands in the list of regressions for a file we couldn't check, so that it warns, blocks and can
# be accepted like one.
UNREADABLE = "unreadable_workflow"

_PROBLEMS = {
    "unpinned_action": "an action that isn't pinned to a commit",
    "missing_permissions": "no `permissions` for the workflow",
    "broad_permissions": "broad write permissions",
    "deprecated_action": "a deprecated action or command",
    "missing_concurrency": "no `concurrency` setting",
}

NO_PERMISSION = (
    "The GitHub App can't post checks. Give it the Checks: write permission and approve the change "
    "on the account it's installed on."
)


def github_http() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=30)


def can_post(gh: GitHubClient) -> bool:
    """False only if GitHub said that the App may not post checks."""
    return gh.permissions is None or gh.permissions.get("checks") == "write"


async def client(repo: Repo, http: httpx.AsyncClient, tokens: TokenCache) -> GitHubClient:
    return await client_for_installation(
        repo.installation_id, http=http, jwt=app_jwt(), token_cache=tokens
    )


async def run(check_id: int, http: httpx.AsyncClient, tokens: TokenCache) -> None:
    """Run a check until it isn't due any more: once, unless something changes meanwhile."""
    while True:
        async with get_sessionmaker()() as session:
            claimed = await store.claim(session, check_id)
        if claimed is None:
            return
        try:
            async with asyncio.timeout(store.CHECK_TIMEOUT):
                result = await _check(claimed, http, tokens)
        except Exception as exc:
            log.warning("regression check %s failed", check_id, exc_info=True)
            async with get_sessionmaker()() as session:
                await store.postpone(
                    session, claimed, error=failure_reason(exc), until=rate_limited_until(exc)
                )
            return
        async with get_sessionmaker()() as session:
            await store.finish(session, claimed, **result)


async def _check(claimed: RegressionCheck, http: httpx.AsyncClient, tokens: TokenCache) -> dict:
    """Check one PR and post the result. Returns the columns to save."""
    async with get_sessionmaker()() as session:
        repo = await get_repo(session, claimed.repo_id)
        protected = (await store.protected_types(session, [repo.id]))[repo.id]
        accepted = await store.accepted_in(session, repo.id, claimed.pr_number)
    if not repo.watched:
        return {}
    gh = await client(repo, http, tokens)
    if not can_post(gh):
        return {"error": NO_PERMISSION}
    pull = await gh.get_pull_request(repo.owner, repo.name, claimed.pr_number)
    if pull["state"] != "open":
        return {"open": False}

    head_sha = pull["head"]["sha"]
    found = await _regressions(gh, repo, pull, set(protected)) if protected else []
    report = _report(found, set(accepted), protected=protected, blocking=repo.block_regressions)
    fields = {"name": CHECK_NAME, "conclusion": report.conclusion, "output": report.output}
    if claimed.check_run_id and claimed.head_sha == head_sha:
        check_run_id = claimed.check_run_id
        await gh.update_check_run(repo.owner, repo.name, check_run_id, **fields)
    else:
        check_run_id = await gh.create_check_run(
            repo.owner, repo.name, head_sha=head_sha, status="completed", **fields
        )
    return {
        "title": pull.get("title"),
        "url": pull.get("html_url"),
        "base_ref": pull["base"]["ref"],
        "head_sha": head_sha,
        "check_run_id": check_run_id,
        "conclusion": report.conclusion,
        "blocking": repo.block_regressions,
        "protected": protected,
        "regressions": found[:_MAX_STORED],
        "checked_at": datetime.now(UTC),
    }


# --- finding them ---------------------------------------------------------------------------------


async def _regressions(gh: GitHubClient, repo: Repo, pull: dict, types: set[str]) -> list[dict]:
    """The regressions a PR introduces, as rows to store.

    The PR is compared with the commit it branched from, not with the tip of the base branch: an
    old PR still carries what the base has fixed since, and merging it doesn't bring that back.
    """
    head = pull["head"]["sha"]
    tip = await gh.get_ref_sha(repo.owner, repo.name, pull["base"]["ref"])
    base = await gh.get_merge_base(repo.owner, repo.name, tip, head) or tip
    before = await gh.list_workflow_blobs(repo.owner, repo.name, base)
    after = await gh.list_workflow_blobs(repo.owner, repo.name, head)
    changed = sorted(path for path, sha in after.items() if before.get(path) != sha)
    if not changed:
        return []
    removed = before.keys() - after.keys()
    skipped = changed[MAX_FILES:]
    changed = changed[:MAX_FILES]
    old_paths = [p for p in changed if p in before] + sorted(removed)[:MAX_FILES]

    async def findings(ref: str, paths: list[str]) -> tuple[list[Located], dict[str, str]]:
        return await _findings(gh, repo, ref, paths, types)

    new, unreadable = await findings(head, changed)
    old, unreadable_before = await findings(base, old_paths)
    left = introduced(new, old, added=after.keys() - before.keys(), removed=set(removed))
    if left and tip != base:
        # Someone else may have brought the same problem to the base branch since.
        there = await gh.list_workflow_blobs(repo.owner, repo.name, tip)
        paths = sorted({found.path for found in left} & there.keys())
        on_base, _ = await findings(tip, paths)
        left = introduced(left, on_base, added=set(), removed=set())

    rows = [
        {
            "fingerprint": fingerprint(
                repo.id, x.path, x.finding.finding_type.value, x.finding.ref
            ),
            "finding_type": x.finding.finding_type.value,
            "severity": x.finding.severity.value,
            "path": x.path,
            "ref": x.finding.ref,
            "message": x.finding.message,
        }
        for x in left
    ]
    for path, why in unreadable.items():
        if path not in unreadable_before:
            rows.append(_unreadable(repo, path, f"This file couldn't be checked: {why}."))
    if skipped:
        note = f"{len(skipped)} more changed workflow files weren't checked."
        rows.append(_unreadable(repo, ".github/workflows", note))
    return rows


def _unreadable(repo: Repo, path: str, message: str) -> dict:
    return {
        "fingerprint": fingerprint(repo.id, path, UNREADABLE, None),
        "finding_type": UNREADABLE,
        "severity": "medium",
        "path": path,
        "ref": None,
        "message": message,
    }


async def _findings(
    gh: GitHubClient, repo: Repo, ref: str, paths: list[str], types: set[str]
) -> tuple[list[Located], dict[str, str]]:
    """The findings of ``types`` in some workflow files at a commit, and the files that can't be
    read at all. A GitHub error is raised instead: that's worth another try."""
    workflows: list[tuple[str, Workflow]] = []
    unreadable: dict[str, str] = {}
    for path in paths:
        try:
            text = await gh.get_file_text(repo.owner, repo.name, path, ref=ref)
        except ValueError:  # too big, or not text
            unreadable[path] = "it's too big or isn't text"
            continue
        try:
            workflows.append((path, parse_workflow(text, path)))
        except Exception:
            unreadable[path] = "it isn't a valid workflow"
    immutable = await resolve_immutable_refs(gh, {u for _, wf in workflows for u in wf.all_uses()})
    found = [
        Located(path, finding)
        for path, wf in workflows
        for finding in audit_workflow(wf, immutable_refs=immutable)
        if finding.finding_type.value in types
    ]
    return found, unreadable


# --- saying it ------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Report:
    conclusion: str
    output: dict[str, str]


def _report(found: list[dict], accepted: set[str], *, protected: list, blocking: bool) -> _Report:
    """What the check says on GitHub. Anyone who can see the PR can read it."""
    if not protected:
        return _Report(
            "success",
            {
                "title": "Nothing to compare with yet",
                "summary": "No ActionsPlane campaign has fixed a problem in this repository yet, "
                "so none can come back.",
            },
        )
    open_ = [r for r in found if r["fingerprint"] not in accepted]
    note = _count(len(found) - len(open_), "was accepted", "were accepted")
    if not open_:
        summary = "This pull request doesn't bring back a problem that a campaign already fixed."
        if found:
            summary = f"{note} by an ActionsPlane operator."
        return _Report("success", {"title": "No fixed problem comes back", "summary": summary})

    lines = [
        "A campaign already fixed this type of problem in this repository:",
        "",
        *[_line(row) for row in open_[:_MAX_LISTED]],
    ]
    if len(open_) > _MAX_LISTED:
        lines.append(f"- and {len(open_) - _MAX_LISTED} more")
    if len(found) > len(open_):
        lines += ["", f"{note} by an ActionsPlane operator."]
    lines += [
        "",
        "Fix it in this pull request, or ask an ActionsPlane operator to accept it."
        if blocking
        else "This is a warning. It doesn't stop the merge.",
    ]
    return _Report(
        "failure" if blocking else "neutral",
        {
            "title": _count(len(open_), "fixed problem comes back", "fixed problems come back"),
            "summary": "\n".join(lines),
        },
    )


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _line(row: dict) -> str:
    """One regression. Built from our own words plus cleaned names, because a message quotes the
    PR and could smuggle in Markdown of its own."""
    path = f"`{_name(row['path'])}`"
    if row["finding_type"] == UNREADABLE:
        return f"- {path}: {row['message']}"
    problem = _PROBLEMS.get(row["finding_type"], row["finding_type"].replace("_", " "))
    subject = f" (`{_name(row['ref'])}`)" if row["ref"] else ""
    return f"- {path}: {problem}{subject}"


def _name(text: str) -> str:
    """A name from the PR that is safe inside a code span: it can't end the span or the line."""
    return " ".join(text.replace("`", "'").split())[:200]
