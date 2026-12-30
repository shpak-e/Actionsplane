"""Run the regression check of one pull request (ADR-0003).

Compares the workflow files a PR changes with the commit it branched from, keeps the findings of a
type that a campaign already fixed in this repo, and posts the result on the PR. The files are only
read and parsed: nothing from the PR is ever run.

Anyone may be able to open a PR, so nothing in one can stop its check: a file we can't make sense of
is reported as such. Only trouble with GitHub makes a check fail, and that is retried.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from actionsplane.audit.engine import audit_workflow
from actionsplane.audit.findings import Finding, fingerprint
from actionsplane.audit.immutable import resolve_immutable_refs
from actionsplane.audit.parser import parse_workflow
from actionsplane.audit.pins import classify
from actionsplane.db.base import get_sessionmaker
from actionsplane.db.models import RegressionCheck, Repo
from actionsplane.db.repository import get_repo
from actionsplane.github.client import GitHubClient, failure_reason, rate_limited_until
from actionsplane.github.factory import TokenCache, app_jwt, client_for_installation
from actionsplane.models.enums import FindingType, PinState
from actionsplane.regressions import store
from actionsplane.regressions.compare import Located, introduced

log = logging.getLogger(__name__)

# What people pick as a required check on GitHub. Renaming it would break every such rule.
CHECK_NAME = "ActionsPlane regression check"

# What one PR may cost. Real ones stay far below; what goes over is reported as not checked.
MAX_FILES = 100
MAX_FILE_CHARS = 512 * 1024
MAX_CHARS = 4 * 1024 * 1024  # all files together
_MAX_FINDINGS = 500  # per file
MAX_LOOKUPS = 100  # distinct tags to ask GitHub about

# Regressions listed on GitHub, whose check text is limited to 65,535 characters.
_MAX_LISTED = 50
_MAX_STORED = 500

# After this many failures in a row, the PR itself says that it couldn't be checked.
_SAY_SO_AFTER = 3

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
                async with get_sessionmaker()() as session:
                    await store.finish(session, claimed, **result)
        except Exception as exc:
            log.warning("regression check %s failed", check_id, exc_info=True)
            if claimed.attempts + 1 >= _SAY_SO_AFTER:
                # While the check is still ours, so that it can't replace a newer answer.
                try:
                    async with asyncio.timeout(store.REPORT_TIMEOUT):
                        await _say_unchecked(claimed, http, tokens)
                except Exception:  # GitHub is probably down; the next failure tries again
                    log.warning("couldn't report check %s as failing", check_id, exc_info=True)
            async with get_sessionmaker()() as session:
                await store.postpone(
                    session, claimed, error=failure_reason(exc), until=rate_limited_until(exc)
                )
            return
        async with get_sessionmaker()() as session:  # the pump starts these
            await store.free_left(session, claimed.repo_id, claimed.pr_number)


async def _check(claimed: RegressionCheck, http: httpx.AsyncClient, tokens: TokenCache) -> dict:
    """Check one PR and post the result. Returns the columns to save."""
    async with get_sessionmaker()() as session:
        repo = await get_repo(session, claimed.repo_id)
        protected = (await store.protected_types(session, [repo.id]))[repo.id]
    if not repo.watched or repo.archived:
        return {}
    gh = await client(repo, http, tokens)
    if not can_post(gh):
        return {"error": NO_PERMISSION}
    gh.leave_reserve()
    pull = await gh.get_pull_request(repo.owner, repo.name, claimed.pr_number)
    if pull["state"] != "open":
        return {"open": False, "left_sha": claimed.head_sha}

    found, excused = [], False
    if protected:
        found, excused = await _regressions(gh, repo, pull, set(protected))
        found = found[:_MAX_STORED]
    head_sha = pull["head"]["sha"]
    await _post(gh, repo, claimed, head_sha, found, protected=protected)
    return {
        "title": pull.get("title"),
        "url": pull.get("html_url"),
        "base_ref": pull["base"]["ref"],
        "blocking": repo.block_regressions,
        "protected": protected,
        "excused": excused,
        "checked_at": datetime.now(UTC),
    }


async def _say_unchecked(
    claimed: RegressionCheck, http: httpx.AsyncClient, tokens: TokenCache
) -> None:
    """Tell the people on the PR that its check keeps failing, unless it has an earlier answer."""
    async with get_sessionmaker()() as session:
        repo = await get_repo(session, claimed.repo_id)
    gh = await client(repo, http, tokens)
    pull = await gh.get_pull_request(repo.owner, repo.name, claimed.pr_number)
    head_sha = pull["head"]["sha"]
    if pull["state"] == "open" and claimed.head_sha != head_sha:
        await _post(gh, repo, claimed, head_sha, None)


async def _post(
    gh: GitHubClient,
    repo: Repo,
    claimed: RegressionCheck,
    head_sha: str,
    found: list[dict] | None,
    *,
    protected: list[str] | None = None,
) -> None:
    """Post the check on a commit, and save what it was based on. ``found`` is None if we couldn't
    check the PR, which isn't the same as finding nothing.

    PRs with the same latest commit share one check on GitHub, so it says what they add up to. A PR
    that is fine can't clear one that isn't.
    """
    async with get_sessionmaker()() as session:
        on_commit = await store.on_commit(session, repo.id, head_sha)
        rows = {c.pr_number: c.regressions for c in on_commit if c.open}
        rows[claimed.pr_number] = found
        answers = [
            _Answer(number, row, set(await store.accepted_in(session, repo.id, number)))
            for number, row in sorted(rows.items())
        ]
        [own] = [a for a in answers if a.pr_number == claimed.pr_number]
        if len(answers) > 1 and not await store.is_open(session, claimed):
            answers.remove(own)  # closed while we were checking it: it no longer counts
        blocking = repo.block_regressions
        fields = {"name": CHECK_NAME, **_report(answers, protected=protected, blocking=blocking)}
        check_run_id = max((c.check_run_id for c in on_commit if c.check_run_id), default=None)
        if check_run_id is not None:
            try:
                await gh.update_check_run(repo.owner, repo.name, check_run_id, **fields)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (403, 404) or rate_limited_until(exc):
                    raise
                check_run_id = None  # it's gone, or another App's: post a new one
        if check_run_id is None:
            check_run_id = await gh.create_check_run(
                repo.owner, repo.name, head_sha=head_sha, status="completed", **fields
            )
        # Saved before anyone else may look at this commit.
        await store.record_post(
            session,
            claimed,
            head_sha=head_sha,
            check_run_id=check_run_id,
            regressions=found,
            conclusion=_conclusion([own], blocking),
        )
        await session.commit()


# --- finding them ---------------------------------------------------------------------------------


async def _regressions(
    gh: GitHubClient, repo: Repo, pull: dict, types: set[str]
) -> tuple[list[dict], bool]:
    """The regressions a PR introduces, as rows to store, and whether some were left out because the
    base branch has them too at the moment.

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
        return [], False
    removed = before.keys() - after.keys()
    skipped = changed[MAX_FILES:]
    changed = changed[:MAX_FILES]
    old_paths = [p for p in changed if p in before] + sorted(removed)[:MAX_FILES]

    new, unreadable = await _findings(gh, repo, head, changed, types)
    old, _ = await _findings(gh, repo, base, old_paths, types)
    tags = _Tags(gh)
    new, old = await tags.settle(new, old)
    left = introduced(new, old, added=after.keys() - before.keys(), removed=set(removed))
    excused = False
    if left and tip != base:
        # Someone else may have brought the same problem to the base branch since.
        there = await gh.list_workflow_blobs(repo.owner, repo.name, tip)
        paths = sorted({found.path for found in left} & there.keys())
        on_base, _ = await _findings(gh, repo, tip, paths, types)
        left, on_base = await tags.settle(left, on_base)
        still = introduced(left, on_base, added=set(), removed=set())
        excused, left = len(still) < len(left), still

    # Accepting one of these covers the contents that were there, not whatever is pushed next.
    rows = [
        _unreadable(repo, path, after[path], f"This file couldn't be checked: {why}.")
        for path, why in unreadable.items()
    ]
    if skipped:
        contents = "\n".join(f"{path} {after[path]}" for path in skipped)
        note = f"{len(skipped)} more changed workflow files weren't checked."
        rows.append(_unreadable(repo, ".github/workflows", contents, note))
    return [*rows, *(_row(repo, found) for found in left)], excused


def _row(repo: Repo, found: Located) -> dict:
    finding = found.finding
    kind, ref = finding.finding_type.value, _storable(finding.ref)
    # Steps without a name share a ``ref``; what they run tells them apart. And accepting a job's
    # permissions doesn't cover wider ones.
    about = "\n".join(filter(None, (ref, finding.subject, *sorted(finding.grants))))
    return {
        "fingerprint": fingerprint(repo.id, found.path, kind, about),
        "finding_type": kind,
        "severity": finding.severity.value,
        "path": found.path,
        "ref": ref and ref[:300],
        "message": _storable(finding.message)[:500],
    }


def _unreadable(repo: Repo, path: str, contents: str, message: str) -> dict:
    return {
        "fingerprint": fingerprint(repo.id, path, UNREADABLE, contents),
        "finding_type": UNREADABLE,
        "severity": "medium",
        "path": path,
        "ref": None,
        "message": message,
    }


def _storable(text: str | None) -> str | None:
    """YAML escapes can spell characters that Postgres and JSON refuse."""
    return text and text.encode("utf-8", "replace").decode().replace("\0", "?")


async def _findings(
    gh: GitHubClient, repo: Repo, ref: str, paths: list[str], types: set[str]
) -> tuple[list[Located], dict[str, str]]:
    """The findings of ``types`` in some workflow files at a commit, and why the others can't be
    checked. A GitHub error is raised instead: that's worth another try."""
    found: list[Located] = []
    unreadable: dict[str, str] = {}
    total = 0
    for path in paths:
        try:
            text = await gh.get_file_text(repo.owner, repo.name, path, ref=ref)
        except ValueError:  # too big, or not text
            unreadable[path] = "it's too big or isn't text"
            continue
        total += len(text)
        if len(text) > MAX_FILE_CHARS or total > MAX_CHARS:
            unreadable[path] = "there is too much to read"
            continue
        try:
            # In a thread, so that a big file doesn't hold up everything else the worker does.
            findings = await asyncio.to_thread(_audit, text, path, types)
        except Exception:
            log.info("can't check %s in %s/%s", path, repo.owner, repo.name, exc_info=True)
            unreadable[path] = "it isn't a valid workflow"
            continue
        if len(findings) > _MAX_FINDINGS:
            unreadable[path] = "it has too many problems"
            continue
        found += [Located(path, finding) for finding in findings]
    return found, unreadable


def _audit(text: str, path: str, types: set[str]) -> list[Finding]:
    findings = audit_workflow(parse_workflow(text, path))
    return [finding for finding in findings if finding.finding_type.value in types]


class _Tags:
    """Which tags can't move (immutable releases), so that using them is no problem at all.

    Only tags that make a difference are looked up, and a PR can't add more than ``MAX_LOOKUPS`` of
    them. The rest count as tags that can move, which is what almost all are.
    """

    def __init__(self, gh: GitHubClient) -> None:
        self._gh = gh
        self._known: dict[str, bool] = {}
        self._left = MAX_LOOKUPS

    async def settle(
        self, new: list[Located], old: list[Located]
    ) -> tuple[list[Located], list[Located]]:
        """Drop the findings about tags that can't move."""
        was = {(f.path, f.finding.ref) for f in old if _is_unpinned(f)}
        now = {(f.path, f.finding.ref) for f in new if _is_unpinned(f)}
        came = {ref for _, ref in now - was}
        actions = {classify(ref).action for ref in came}
        went = {ref for _, ref in was - now if classify(ref).action in actions}

        def unknown(refs: set[str]) -> list[str]:
            tags = {ref for ref in refs if classify(ref).pin_state is PinState.TAG_PINNED}
            return sorted(tags - self._known.keys())[:MAX_LOOKUPS]

        # The old ones come from the base branch and don't count, so a PR can't use up their share.
        added = unknown(came - went)[: self._left]
        self._left -= len(added)
        ask = [*unknown(went), *added]
        safe = await resolve_immutable_refs(self._gh, ask, strict=True)
        for ref in ask:
            self._known[ref] = classify(ref, immutable_refs=safe).pin_state is PinState.IMMUTABLE

        def matters(f: Located) -> bool:
            return not (_is_unpinned(f) and self._known.get(f.finding.ref))

        return [f for f in new if matters(f)], [f for f in old if matters(f)]


def _is_unpinned(found: Located) -> bool:
    return found.finding.finding_type is FindingType.UNPINNED_ACTION


# --- saying it ------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Answer:
    """What one PR contributes to the check on its commit."""

    pr_number: int
    regressions: list[dict] | None  # None: it couldn't be checked
    accepted: set[str]

    @property
    def open(self) -> list[dict]:
        return [r for r in self.regressions or [] if r["fingerprint"] not in self.accepted]


def _conclusion(answers: list[_Answer], blocking: bool) -> str:
    if all(a.regressions is not None and not a.open for a in answers):
        return "success"
    return "failure" if blocking else "neutral"


def _report(answers: list[_Answer], *, protected: list[str] | None, blocking: bool) -> dict:
    """What the check says on GitHub. Anyone who can see the PR can read it."""
    conclusion = _conclusion(answers, blocking)
    title, lines = _text(answers, protected)
    if conclusion == "neutral":
        lines += ["", "This is a warning. It doesn't stop the merge."]
    elif any(a.open for a in answers):
        lines += ["", "Fix it in the pull request, or ask an ActionsPlane operator to accept it."]
    return {"conclusion": conclusion, "output": {"title": title, "summary": "\n".join(lines)}}


def _text(answers: list[_Answer], protected: list[str] | None) -> tuple[str, list[str]]:
    # Only say which PR it's about when there is a choice.
    several = len(answers) > 1
    open_ = [(a.pr_number if several else None, row) for a in answers for row in a.open]
    back = [x for x in open_ if x[1]["finding_type"] != UNREADABLE]
    unreadable = [x for x in open_ if x[1]["finding_type"] == UNREADABLE]
    unchecked = [a.pr_number for a in answers if a.regressions is None]
    accepted = sum(len(a.regressions or []) - len(a.open) for a in answers)
    note = (
        _count(accepted, "problem was", "problems were") + " accepted by an ActionsPlane operator."
    )

    titles, lines = [], []
    if back:
        titles.append(_count(len(back), "fixed problem comes back", "fixed problems come back"))
        lines += ["A campaign already fixed this type of problem in this repository:", ""]
        lines += _list(back)
    if unreadable:
        titles.append("Some workflow files couldn't be checked")
        lines += ["", "Not checked:", "", *_list(unreadable)]
    if unchecked:
        titles.append("Couldn't be checked yet")
        which = " and ".join(f"#{n}" for n in unchecked) if several else "this pull request"
        lines += ["", f"ActionsPlane couldn't check {which}. It keeps trying."]
    if titles:
        return ". ".join(titles), [*lines, *(["", note] if accepted else [])]
    if accepted:
        return "Accepted", [note]
    if not protected:
        return "Nothing to compare with yet", [
            "No ActionsPlane campaign has fixed a problem in this repository yet, so none can come "
            "back."
        ]
    return "No fixed problem comes back", [
        "This pull request doesn't bring back a problem that a campaign already fixed."
    ]


def _list(rows: list[tuple[int | None, dict]]) -> list[str]:
    lines = [
        _line(row) + (f" in #{number}" if number else "") for number, row in rows[:_MAX_LISTED]
    ]
    if len(rows) > _MAX_LISTED:
        lines.append(f"- and {len(rows) - _MAX_LISTED} more")
    return lines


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
