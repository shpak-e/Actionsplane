"""W7 read half: branch-protection rollup + direct-push detection.

The classification functions are pure, so they're tested directly; the client methods are tested
against a MockTransport so the URL/shape contract with GitHub is pinned without network access.
"""

from __future__ import annotations

import httpx
import pytest

from actionsplane.api.app import _parse_id_list
from actionsplane.github.client import GitHubClient
from actionsplane.governance.posture import (
    classify_commit_sample,
    rollup_protection,
    summarize_branch_rules,
)

PR_RULE = {
    "type": "pull_request",
    "ruleset_id": 7,
    "parameters": {"required_approving_review_count": 2},
}
CHECKS_RULE = {
    "type": "required_status_checks",
    "ruleset_id": 7,
    "parameters": {"required_status_checks": [{"context": "build"}, {"context": "test"}]},
}
FORCE_PUSH_RULE = {"type": "non_fast_forward", "ruleset_id": 9, "parameters": {}}


# --- rule summary ---------------------------------------------------------------------------------


def test_summarize_reports_every_control():
    out = summarize_branch_rules([PR_RULE, CHECKS_RULE, FORCE_PUSH_RULE])
    assert out["status"] == "protected"
    assert out["requires_pull_request"] is True
    assert out["required_approving_reviews"] == 2
    assert out["required_checks"] == ["build", "test"]
    assert out["blocks_force_push"] is True
    assert out["rulesets"] == 2  # two distinct ruleset ids contributed


def test_summarize_calls_no_rules_unprotected():
    out = summarize_branch_rules([])
    assert out["status"] == "unprotected"
    assert out["protected"] is False and out["requires_pull_request"] is False


def test_summarize_counts_legacy_protection_as_protected():
    """A repo protected the old way must not read as wide open — /rules only covers rulesets."""
    out = summarize_branch_rules([], legacy_protected=True)
    assert out["protected"] is True
    assert out["legacy_protection"] is True
    assert out["status"] == "partial"  # protected, but we can't prove a PR is required


def test_summarize_checks_without_pr_is_only_partial():
    """Required checks with no PR rule still lets someone push straight to the branch."""
    out = summarize_branch_rules([CHECKS_RULE])
    assert out["required_checks"] == ["build", "test"]
    assert out["requires_pull_request"] is False
    assert out["status"] == "partial"


def test_summarize_tolerates_malformed_parameters():
    junk = [
        {"type": "required_status_checks", "parameters": {"required_status_checks": [None, {}]}},
        {"type": "pull_request", "parameters": {}},
        {"type": "pull_request", "parameters": {"required_approving_review_count": "two"}},
    ]
    out = summarize_branch_rules(junk)
    assert out["required_checks"] == []
    assert out["required_approving_reviews"] == 0
    assert out["status"] == "protected"


def test_rollup_counts_by_status_and_excludes_errors():
    rows = [
        {"status": "protected", "required_checks": ["build"]},
        {"status": "protected", "required_checks": []},
        {"status": "partial", "required_checks": []},
        {"status": "unprotected", "required_checks": []},
        {"status": "error", "detail": "nope"},
    ]
    out = rollup_protection(rows)
    assert out == {
        "repos": 5,
        "scanned": 4,
        "protected": 2,
        "partial": 1,
        "unprotected": 1,
        "errors": 1,
        "requiring_checks": 1,
    }


# --- direct-push classification -------------------------------------------------------------------


def test_classify_splits_pr_landed_from_direct():
    sample = [
        {"sha": "a" * 40, "author": "alice", "message": "feat: x (#12)", "pull_requests": 1},
        {"sha": "b" * 40, "author": "bob", "message": "hotfix", "pull_requests": 0},
        {"sha": "c" * 40, "author": "bob", "message": "typo", "pull_requests": 0},
    ]
    out = classify_commit_sample(sample)
    assert out["sampled"] == 3
    assert out["direct_pushes"] == 2
    assert out["via_pull_request"] == 1
    assert out["actors"] == [{"actor": "bob", "commits": 2}]
    assert [s["sha"] for s in out["samples"]] == ["b" * 12, "c" * 12]


def test_classify_handles_missing_author_and_empty_sample():
    out = classify_commit_sample([{"sha": "d" * 40, "pull_requests": 0}])
    assert out["actors"] == [{"actor": "unknown", "commits": 1}]
    empty = classify_commit_sample([])
    assert empty["sampled"] == 0 and empty["direct_pushes"] == 0 and empty["actors"] == []


def test_classify_caps_the_sample_list():
    many = [{"sha": f"{i:040d}", "author": "a", "pull_requests": 0} for i in range(9)]
    out = classify_commit_sample(many)
    assert out["direct_pushes"] == 9  # the count is complete...
    assert len(out["samples"]) == 5  # ...even though only a few examples are shown


# --- client contract ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_reads_rules_commits_and_pulls():
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path.endswith("/rules/branches/main"):
            return httpx.Response(200, json=[PR_RULE])
        if req.url.path.endswith("/branches/main"):
            return httpx.Response(200, json={"name": "main", "protected": True})
        if req.url.path.endswith("/pulls"):
            return httpx.Response(200, json=[{"number": 3}])
        return httpx.Response(200, json=[{"sha": "f" * 40, "commit": {"message": "x"}}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        gh = GitHubClient("tok", client=c, api_url="https://api.github.com")
        assert (await gh.get_branch("acme", "api", "main"))["protected"] is True
        assert await gh.get_branch_rules("acme", "api", "main") == [PR_RULE]
        commits = await gh.list_commits("acme", "api", sha="main", per_page=5)
        assert commits[0]["sha"] == "f" * 40
        assert len(await gh.list_pulls_for_commit("acme", "api", "f" * 40)) == 1

    assert "/repos/acme/api/rules/branches/main" in seen
    assert f"/repos/acme/api/commits/{'f' * 40}/pulls" in seen


@pytest.mark.asyncio
async def test_client_tolerates_unexpected_body_shapes():
    """GHES / a proxy returning an object where a list is documented must not crash a fleet scan."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": "not a list"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        gh = GitHubClient("tok", client=c, api_url="https://api.github.com")
        assert await gh.get_branch_rules("acme", "api", "main") == []
        assert await gh.list_commits("acme", "api") == []
        assert await gh.list_pulls_for_commit("acme", "api", "f" * 40) == []


# --- endpoint plumbing ----------------------------------------------------------------------------


def test_parse_id_list_accepts_blank_rejects_junk():
    from fastapi import HTTPException

    assert _parse_id_list(None) is None
    assert _parse_id_list("  ") is None  # blank = whole fleet, not an error
    assert _parse_id_list("1, 2,3") == [1, 2, 3]
    with pytest.raises(HTTPException):
        _parse_id_list("1,abc")
    with pytest.raises(HTTPException):
        _parse_id_list(",,")  # parsed to nothing — must not silently widen to every repo


@pytest.mark.asyncio
async def test_posture_endpoints_503_without_a_github_app():
    from fastapi import HTTPException

    from actionsplane.api.app import branch_protection_endpoint, direct_pushes_endpoint

    with pytest.raises(HTTPException) as exc:
        await branch_protection_endpoint(repo_ids=None, session=None)  # type: ignore[arg-type]
    assert exc.value.status_code == 503
    with pytest.raises(HTTPException) as exc:
        await direct_pushes_endpoint(repo_ids=None, sample=5, session=None)  # type: ignore[arg-type]
    assert exc.value.status_code == 503
