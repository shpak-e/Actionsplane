"""W8 follow-ups: SHA→dead-version resolution, and the transitive action-runtime scan (N4)."""

from __future__ import annotations

import httpx
import pytest

from actionsplane.audit.deprecation_feed import FEED, match_facts
from actionsplane.audit.runtime_feed import (
    RUNTIME_FEED,
    classify_runtime,
    parse_action_metadata,
)
from actionsplane.audit.sha_versions import pick_version_tag, resolve_sha_versions
from actionsplane.github.client import GitHubClient

SHA_V3 = "a" * 40
SHA_V4 = "b" * 40


# --- SHA -> version ------------------------------------------------------------------------------


def test_pick_version_tag_prefers_the_most_specific_version():
    assert pick_version_tag(["v4", "v4.1.2"]) == "v4.1.2"
    assert pick_version_tag(["v4"]) == "v4"
    assert pick_version_tag(["latest", "stable"]) == "latest"  # no version-looking tag
    assert pick_version_tag([]) is None


@pytest.mark.asyncio
async def test_resolve_sha_versions_maps_pins_to_tags():
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        return httpx.Response(
            200,
            json=[
                {"name": "v3", "commit": {"sha": SHA_V3}},
                {"name": "v3.1.2", "commit": {"sha": SHA_V3}},
                {"name": "v4", "commit": {"sha": SHA_V4}},
            ],
        )

    refs = [
        f"actions/upload-artifact@{SHA_V3}",
        f"actions/upload-artifact@{SHA_V4}",
        "actions/checkout@v4",  # tag-pinned: not our business
        "./.github/actions/local",  # local: skipped for free
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        gh = GitHubClient("tok", client=c, api_url="https://api.github.com")
        out = await resolve_sha_versions(gh, refs)

    assert out[f"actions/upload-artifact@{SHA_V3}"] == "v3.1.2"
    assert out[f"actions/upload-artifact@{SHA_V4}"] == "v4"
    assert "actions/checkout@v4" not in out
    # One lookup per distinct action REPO, not per ref.
    assert len([c for c in calls if c.endswith("/tags")]) == 1


@pytest.mark.asyncio
async def test_resolve_sha_versions_survives_an_unreadable_action_repo():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        gh = GitHubClient("tok", client=c, api_url="https://api.github.com")
        assert await resolve_sha_versions(gh, [f"acme/private@{SHA_V3}"]) == {}


def test_radar_sees_a_dead_major_behind_a_sha_pin():
    """The whole point: pinning to a SHA used to hide the version from the radar, so the fleets
    that followed the pinning advice were the ones under-reported."""
    uses = [f"actions/upload-artifact@{SHA_V3}"]
    assert match_facts([], uses, FEED) == []  # unresolved: invisible, as before

    hits = match_facts([], uses, FEED, resolved={uses[0]: "v3.1.2"})
    assert [h.entry.id for h in hits] == ["upload-artifact-v3-shutdown"]
    # The match string names both the pin and what it resolved to, so the row is actionable.
    assert SHA_V3 in hits[0].matched and "v3.1.2" in hits[0].matched


def test_resolution_does_not_create_false_positives():
    uses = [f"actions/upload-artifact@{SHA_V4}"]
    assert match_facts([], uses, FEED, resolved={uses[0]: "v4.0.1"}) == []
    # A resolution for some *other* ref must not leak onto this one.
    assert match_facts([], uses, FEED, resolved={"actions/other@x": "v3"}) == []


def test_tag_pinned_refs_are_unaffected_by_the_resolved_map():
    hits = match_facts([], ["actions/cache@v2"], FEED, resolved={"actions/cache@v2": "v4"})
    assert [h.entry.id for h in hits] == ["cache-v2-deprecated"]  # the literal tag still wins


# --- action.yml runtime parsing ------------------------------------------------------------------


def test_parse_action_metadata_reads_node_runtime():
    meta = parse_action_metadata("runs:\n  using: node20\n  main: dist/index.js\n")
    assert meta.using == "node20" and meta.nested_uses == []
    assert classify_runtime("node20").replacement == "node24"


def test_parse_action_metadata_collects_composite_steps():
    text = """
name: setup
runs:
  using: composite
  steps:
    - uses: actions/setup-node@v4
    - run: echo hi
    - uses: acme/legacy-tool@v1
"""
    meta = parse_action_metadata(text)
    assert meta.using == "composite"
    assert meta.nested_uses == ["actions/setup-node@v4", "acme/legacy-tool@v1"]


def test_parse_action_metadata_is_unknown_not_safe_on_junk():
    """An unparseable metadata file must read as unknown — reporting it as fine would be a lie."""
    for junk in ("", "just a string", "runs: not-a-map", "[1, 2, 3]", "a: b:\n  - ["):
        assert parse_action_metadata(junk).using is None
    assert classify_runtime(None) is None
    assert classify_runtime("node24") is None  # current runtime, not in the feed


def test_runtime_feed_is_coherent():
    for entry in RUNTIME_FEED:
        assert entry.status in ("removed", "deprecated")
        assert entry.replacement and entry.reference.startswith("https://")
        assert classify_runtime(entry.using) is entry


# --- client: reading a consumed action's metadata -------------------------------------------------


@pytest.mark.asyncio
async def test_get_action_metadata_falls_back_to_action_yaml():
    import base64

    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path.endswith("action.yml"):
            return httpx.Response(404, json={"message": "Not Found"})
        content = base64.b64encode(b"runs:\n  using: node16\n").decode()
        return httpx.Response(200, json={"content": content, "size": 24})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        gh = GitHubClient("tok", client=c, api_url="https://api.github.com")
        text = await gh.get_action_metadata("acme", "tool", "v1")

    assert text is not None and "node16" in text
    assert any(p.endswith("action.yml") for p in seen)
    assert any(p.endswith("action.yaml") for p in seen)


@pytest.mark.asyncio
async def test_get_action_metadata_returns_none_for_an_action_less_repo():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        gh = GitHubClient("tok", client=c, api_url="https://api.github.com")
        assert await gh.get_action_metadata("acme", "just-a-repo", "v1") is None


@pytest.mark.asyncio
async def test_get_file_text_pins_the_ref():
    import base64

    seen: dict = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["query"] = dict(req.url.params)
        return httpx.Response(200, json={"content": base64.b64encode(b"x: 1").decode(), "size": 4})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        gh = GitHubClient("tok", client=c, api_url="https://api.github.com")
        await gh.get_file_text("acme", "tool", "action.yml", ref="v1")

    assert seen["query"] == {"ref": "v1"}


@pytest.mark.asyncio
async def test_runtime_scan_requires_a_github_app():
    from actionsplane.audit.runtime_scan import scan_fleet_runtimes

    with pytest.raises(RuntimeError, match="GitHub App"):
        await scan_fleet_runtimes(None, as_of=__import__("datetime").date.today())  # type: ignore[arg-type]
