"""Campaign execution service (plan §5.4, Phase 4).

Turns a bulk-edit operation into per-repo dry-run diffs and, on explicit apply, into PRs.
Invariants from the security model: **all edits go through PRs** (never direct-to-main), apply
is gated and human-approved, and the SHA resolver is GitHub-backed but pre-resolved so the
rewrite stays a pure function.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from actionsplane.audit.immutable import resolve_immutable_refs
from actionsplane.audit.parser import parse_workflow
from actionsplane.audit.pins import classify, ref_key
from actionsplane.executor.operations import OPERATIONS, unified_diff
from actionsplane.github.client import GitHubClient
from actionsplane.models.enums import PinState, TargetStatus

log = logging.getLogger(__name__)

# Operations whose full dry-run path is implemented here. ``pin-shas`` resolves tag→SHA against the
# action repos; the parameterised ops (W3) rewrite purely from campaign ``params`` and need no
# resolution. Dispatch is guarded rather than assumed (review §4 L-1: a campaign must never silently
# run one operation under another's label) — an unimplemented op raises instead of falling through.
_PIN_OP = "pin-shas"
_PARAM_OPS = {
    "set-permissions",
    "swap-runs-on",
    "bump-action-version",
    "add-concurrency",
    "inject-step",
    "sync-template",
}
_DRY_RUN_SUPPORTED = {_PIN_OP} | _PARAM_OPS


@dataclass(frozen=True, slots=True)
class FileEdit:
    path: str
    blob_sha: str  # existing blob sha, required to update the file via the contents API
    new_text: str
    diff: str
    changes: list[str]


async def _resolve_pin_refs(
    gh: GitHubClient,
    text: str,
    path: str,
    known: dict[tuple[str, str, str], str] | None = None,
) -> dict[tuple[str, str, str], str]:
    """Resolve every mutable action ref in a workflow to a commit SHA (against the action repo).

    Refs come from the parsed AST's ``all_uses()`` (review §4 L-2) — ``jobs.*.uses`` and
    ``jobs.*.steps[].uses`` only — not a line scan, so a ``uses:`` substring buried in a ``run:``
    heredoc in an untrusted repo can't steer a ``get_commit_sha`` at an attacker-chosen action.
    If the file doesn't parse we skip resolution (the caller's pin pass is then a no-op for it).

    Refs already in ``known`` are not looked up again: besides the wasted calls, a tag that moves
    mid-campaign would otherwise pin different files to different commits (P2 #36).
    """
    resolved: dict[tuple[str, str, str], str] = {}
    try:
        wf = parse_workflow(text, path)
    except Exception:
        log.warning("skipping pin resolution for unparseable workflow %s", path)
        return resolved
    known = known or {}
    uses = {
        ref
        for ref in wf.all_uses()
        if (u := classify(ref)) and (u.owner, u.repo, u.ref) not in known
    }
    # A tag backed by an immutable release is already tamper-proof and stays updatable — leave it
    # rather than rewrite it to a raw SHA (W1). Excluding it from the resolved map means the pin
    # operation's resolver returns None for it, so neither dry-run nor apply touches it (keeping the
    # apply diff byte-identical to the dry-run one, since apply reuses this same map).
    immutable = await resolve_immutable_refs(gh, uses)
    for ref in uses:
        u = classify(ref)
        if u.pin_state in (PinState.TAG_PINNED, PinState.BRANCH_PINNED) and u.owner and u.repo:
            if u.ref and ref_key(u.owner, u.repo, u.ref) in immutable:
                continue  # proven immutable — don't resolve a SHA, so it won't be rewritten
            key = (u.owner, u.repo, u.ref)
            if key not in resolved:  # same ref via different subpaths resolves once
                try:
                    resolved[key] = await gh.get_commit_sha(*key)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code not in (404, 422):
                        raise
                    name = f"{u.owner}/{u.repo}@{u.ref}"
                    raise ValueError(f"{name} doesn't exist on GitHub") from exc
    return resolved


async def dry_run_repo(
    gh: GitHubClient,
    owner: str,
    repo: str,
    *,
    operation: str = "pin-shas",
    resolved: dict[tuple[str, str, str], str] | None = None,
    known: dict[tuple[str, str, str], str] | None = None,
    params: dict | None = None,
) -> tuple[list[FileEdit], dict[tuple[str, str, str], str]]:
    """Compute edits for ``operation`` across every workflow in a repo. No writes.

    Dispatches on ``operation`` so a campaign labeled one thing can never silently run another
    (review §4 L-1). Only ``pin-shas`` has a full dry-run path today; an unimplemented (but
    registry-known) operation raises rather than falling through to pinning. On dry-run
    (``resolved=None``) tags are resolved against the action repos' HEAD and the resolved map is
    returned. On **apply**, pass the previously-resolved map back in so the SHAs that land are
    exactly the ones the reviewer saw — a tag retargeted between preview and apply cannot change it.
    ``known`` seeds a dry-run with SHAs already resolved for earlier repos in the same campaign.
    """
    if operation not in _DRY_RUN_SUPPORTED:
        raise NotImplementedError(f"dry-run for operation {operation!r} is not implemented")
    edit_fn = OPERATIONS[operation]
    accumulated: dict[tuple[str, str, str], str] = dict(resolved or known or {})
    edits: list[FileEdit] = []
    # Path-scoped ops (e.g. sync-template, which replaces one bound file with its canonical
    # template) pass params["path"]; only that file is touched. Fleet ops leave it unset.
    only_path = (params or {}).get("path")
    for path in await gh.list_workflow_files(owner, repo):
        if only_path and path != only_path:
            continue
        f = await gh.get_file(owner, repo, path)
        # Only pin-shas needs tag→SHA resolution; the parameterised ops rewrite purely from params.
        if operation == _PIN_OP and resolved is None:
            accumulated.update(await _resolve_pin_refs(gh, f["text"], path, accumulated))
        result = edit_fn(
            f["text"],
            lambda o, r, ref, _m=accumulated: _m.get((o, r, ref)),
            params=params,
        )
        if result.changed:
            edits.append(
                FileEdit(
                    path=path,
                    blob_sha=f["sha"],
                    new_text=result.new_text,
                    diff=unified_diff(path, f["text"], result.new_text),
                    changes=result.changes,
                )
            )
    return edits, accumulated


def pull_request_status(pull: dict) -> TargetStatus | None:
    """What GitHub says became of a PR. None if the answer makes no sense."""
    if pull.get("merged") or pull.get("merged_at"):  # the list endpoint only has merged_at
        return TargetStatus.PR_MERGED
    return {"open": TargetStatus.PR_OPENED, "closed": TargetStatus.PR_CLOSED}.get(pull.get("state"))


def _md_inline(s: str) -> str:
    """Neutralize repo-controlled text before it lands in an ActionsPlane-authored PR body (§4 L-3).

    Change strings and paths derive from an untrusted repo's ``uses:`` refs, so a crafted action
    name could break out of the code span (backticks) or inject list structure (newlines). Collapse
    both rather than render attacker markdown in our own PR.
    """
    return s.replace("`", "'").replace("\r", " ").replace("\n", " ")


async def open_pr_for_edits(
    gh: GitHubClient,
    owner: str,
    repo: str,
    edits: list[FileEdit],
    *,
    base_branch: str,
    branch: str,
    operation_id: str,
    rationale: str,
) -> dict:
    """Branch, commit each edit, and open a PR. Returns {"number", "html_url"}.

    Safe to repeat after a failure part-way: an existing ``branch`` is continued, and files already
    committed on it are left alone. The caller checks for an existing PR first.
    """
    base_sha = await gh.get_ref_sha(owner, repo, base_branch)
    try:
        await gh.create_branch(owner, repo, branch, base_sha)
        resuming = False
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 422:
            raise
        # 422 = the branch exists (an earlier attempt), or GitHub rejected the name: then this 404s.
        await gh.get_ref_sha(owner, repo, branch)
        resuming = True
    skipped: set[str] = set()
    for edit in edits:
        blob_sha = edit.blob_sha
        if resuming:
            try:
                current = await gh.get_file(owner, repo, edit.path, ref=branch)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
                # Added to the base after our branch was made. Adding it here too would conflict
                # with that, so it's left for the next campaign.
                skipped.add(edit.path)
                continue
            if current["text"] == edit.new_text:
                continue
            blob_sha = current["sha"]
        await gh.put_file(
            owner,
            repo,
            edit.path,
            text=edit.new_text,
            message=f"ci: {operation_id} — {edit.path}",
            branch=branch,
            sha=blob_sha,
        )
    lines = [
        f"- `{_md_inline(e.path)}`: " + "; ".join(_md_inline(c) for c in e.changes)
        for e in edits
        if e.path not in skipped
    ]
    body = rationale + "\n\n" + "\n".join(lines)
    return await gh.create_pull_request(
        owner, repo, head=branch, base=base_branch, title=f"ci: {operation_id}", body=body
    )
