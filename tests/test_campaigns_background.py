"""Campaigns run in the background worker, driven through the API and the worker's own job.

Only the outside world is faked: GitHub (a small stateful one, at the HTTP boundary) and Redis.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from actionsplane.api import app as api_app
from actionsplane.api import auth
from actionsplane.config import Settings
from actionsplane.db.base import Base, get_session
from actionsplane.db.models import CampaignTarget, Installation, Repo
from actionsplane.db.repository import set_repo_watched
from actionsplane.executor import campaigns, pacing
from actionsplane.github.client import GitHubClient
from actionsplane.sync import queue, worker

CI = ".github/workflows/ci.yml"
WF = """\
name: ci
on: [push]
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
"""
SHA = "a" * 40
SHA2 = "b" * 40


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(element, compiler, **kw):
    return "JSON"


def _blob(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


class FakeGitHub:
    """Enough of GitHub to hold branches, files and PRs, and to refuse what the real one refuses."""

    def __init__(self) -> None:
        self.repos: dict[str, dict] = {}
        self.tag_sha = SHA
        self.failures: dict[str, list[httpx.Response]] = {}  # "METHOD path-suffix" -> answers
        self.requests: list[tuple[str, str]] = []
        self.on_request = None

    def add_repo(self, name: str, files: dict[str, str] | None = None) -> None:
        self.repos[name] = {"branches": {"main": dict(files or {CI: WF})}, "pulls": []}

    def fail(self, method: str, suffix: str, *answers: httpx.Response) -> None:
        self.failures.setdefault(f"{method} {suffix}", []).extend(answers)

    def writes(self) -> list[tuple[str, str]]:
        return [r for r in self.requests if r[0] != "GET"]

    def pulls(self, name: str) -> list[dict]:
        return self.repos[name]["pulls"]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        self.requests.append((request.method, path))
        if self.on_request:
            await self.on_request(request.method, path)
        for key, answers in self.failures.items():
            method, suffix = key.split(" ", 1)
            if method == request.method and path.endswith(suffix) and answers:
                return answers.pop(0)
        if "/actions/checkout/commits/" in path:
            return httpx.Response(200, text=self.tag_sha)
        parts = path.split("/")  # "", repos, acme, name, ...
        repo = self.repos.get(parts[3]) if len(parts) > 3 else None
        if repo is None:
            return httpx.Response(404, json={"message": "Not Found"})
        rest = "/".join(parts[4:])
        body = json.loads(request.content) if request.content else {}
        return self._repo(request, repo, rest, body)

    def _repo(self, request, repo, rest, body) -> httpx.Response:
        branches = repo["branches"]
        if rest == "contents/.github/workflows":
            return httpx.Response(
                200,
                json=[
                    {"type": "file", "name": p.rsplit("/", 1)[1], "path": p}
                    for p in branches["main"]
                ],
            )
        if rest.startswith("contents/"):
            path = rest.removeprefix("contents/")
            if request.method == "GET":
                files = branches.get(request.url.params.get("ref", "main"), {})
                if path not in files:
                    return httpx.Response(404, json={"message": "Not Found"})
                text = files[path]
                content = base64.b64encode(text.encode()).decode()
                return httpx.Response(200, json={"content": content, "sha": _blob(text)})
            files = branches[body["branch"]]
            if body["sha"] != _blob(files[path]):
                return httpx.Response(409, json={"message": f"{path} does not match"})
            files[path] = base64.b64decode(body["content"]).decode()
            return httpx.Response(200, json={"commit": {"sha": "c1"}})
        if rest.startswith("git/ref/heads/"):
            name = rest.removeprefix("git/ref/heads/")
            if name not in branches:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"object": {"sha": "base"}})
        if rest == "git/refs":
            name = body["ref"].removeprefix("refs/heads/")
            if name in branches:
                return httpx.Response(422, json={"message": "Reference already exists"})
            branches[name] = dict(branches["main"])
            return httpx.Response(201, json={})
        if rest == "pulls" and request.method == "GET":
            head = request.url.params["head"].split(":", 1)[1]
            return httpx.Response(200, json=[p for p in repo["pulls"] if p["head"] == head])
        if rest == "pulls":
            number = len(repo["pulls"]) + 1
            pull = {
                "number": number,
                "html_url": f"https://github.test/pr/{number}",
                "head": body["head"],
                "state": "open",
                "merged_at": None,
                "body": body["body"],
            }
            repo["pulls"].append(pull)
            return httpx.Response(201, json=pull)
        return httpx.Response(404, json={"message": "Not Found"})


class FakeRedis:
    def __init__(self) -> None:
        self.jobs: list[tuple] = []
        self.counters: dict[str, int] = {}

    async def enqueue_job(self, name, *args, _job_id=None, **kw):
        if (name, args) not in self.jobs:
            self.jobs.append((name, args))

    async def incrby(self, key: str, n: int) -> int:
        self.counters[key] = self.counters.get(key, 0) + n
        return self.counters[key]

    async def decrby(self, key: str, n: int) -> int:
        return await self.incrby(key, -n)

    async def expire(self, key: str, seconds: int) -> None:
        pass


class Lab:
    """The API, the worker, one GitHub and one database."""

    def __init__(self, maker, github: FakeGitHub, redis: FakeRedis, api, settings) -> None:
        self.maker, self.github, self.redis = maker, github, redis
        self.api, self.settings = api, settings

    async def add_repos(self, *names: str) -> list[int]:
        ids = []
        async with self.maker() as s:
            for name in names:
                self.github.add_repo(name)
                repo_id = 10 + len(self.github.repos)
                s.add(Repo(id=repo_id, installation_id=1, owner="acme", name=name, watched=True))
                ids.append(repo_id)
            await s.commit()
        return ids

    async def create(self, repo_ids: list[int], **extra) -> dict:
        body = {"name": "pin", "operation": "pin-shas", "repo_ids": repo_ids, **extra}
        resp = await self.api.post("/api/v1/campaigns", json=body)
        assert resp.status_code == 201, resp.text
        return resp.json()

    async def post(self, campaign_id: int, action: str, *, expect: int = 200) -> dict:
        resp = await self.api.post(f"/api/v1/campaigns/{campaign_id}/{action}")
        assert resp.status_code == expect, resp.text
        return resp.json()

    async def get(self, campaign_id: int, **params) -> dict:
        resp = await self.api.get(f"/api/v1/campaigns/{campaign_id}", params=params)
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def work(self) -> None:
        """Run every queued worker job, as the real worker would."""
        while self.redis.jobs:
            name, args = self.redis.jobs.pop(0)
            await getattr(worker, name)({"redis": self.redis}, *args)

    async def minute_passes(self) -> None:
        await worker.campaign_pump({"redis": self.redis})
        await self.work()

    async def time_passes(self) -> None:
        """Every wait (a rate limit, a dead worker's claim) runs out."""
        async with self.maker() as s:
            await s.execute(
                update(CampaignTarget)
                .where(CampaignTarget.retry_at.is_not(None))
                .values(retry_at=datetime(2020, 1, 1, tzinfo=UTC))
            )
            await s.commit()
        await self.minute_passes()

    async def ready(self, *names: str) -> dict:
        """A campaign over fresh repos, previewed and waiting for someone to press Open PRs."""
        campaign = await self.create(await self.add_repos(*names))
        await self.work()
        return await self.get(campaign["id"])


def _statuses(campaign: dict) -> list[str]:
    return [t["status"] for t in campaign["targets"]]


@pytest.fixture
async def lab(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'lab.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        s.add(
            Installation(
                id=1, account_login="acme", account_type="User", installed_at=datetime.now(UTC)
            )
        )
        await s.commit()

    github, redis = FakeGitHub(), FakeRedis()
    settings = Settings(
        github_app_id="1",
        github_app_private_key_path="key.pem",
        api_token="secret",
        bulk_edits_enabled=True,
    )
    transport = httpx.MockTransport(github)
    real_client = httpx.AsyncClient

    async def _client(installation_id, *, http, **kw):
        return GitHubClient("tok", client=http, api_url="https://api.github.com")

    async def _session():
        async with maker() as s:
            yield s

    async def _pool():
        return redis

    for module in (api_app, auth, campaigns):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    for module in (api_app, campaigns):
        monkeypatch.setattr(module, "app_jwt", lambda: "jwt")
        monkeypatch.setattr(module, "client_for_installation", _client)
    for module in (campaigns, worker):
        monkeypatch.setattr(module, "get_sessionmaker", lambda: maker)
    monkeypatch.setattr(campaigns, "github_http", lambda: real_client(transport=transport))
    monkeypatch.setattr(queue, "get_pool", _pool)

    monkeypatch.setitem(api_app.app.dependency_overrides, get_session, _session)
    async with real_client(
        transport=httpx.ASGITransport(app=api_app.app),
        base_url="http://test",
        headers={"Authorization": "Bearer secret"},
    ) as api:
        yield Lab(maker, github, redis, api, settings)
    await engine.dispose()


# --- preview --------------------------------------------------------------------------------------


async def test_create_answers_before_any_github_call_and_the_worker_previews(lab):
    created = await lab.create(await lab.add_repos("api", "web"))

    assert created["status"] == "pending"
    assert _statuses(created) == ["pending", "pending"]
    assert lab.github.requests == []

    await lab.work()

    done = await lab.get(created["id"])
    assert done["status"] == "dry-run-ok"
    assert _statuses(done) == ["dry-run-ok", "dry-run-ok"]
    assert all(f"actions/checkout@{SHA}" in t["diff_preview"] for t in done["targets"])
    assert lab.github.writes() == []


async def test_one_repo_failing_to_preview_does_not_stop_the_rest(lab):
    ids = await lab.add_repos("api", "web")
    lab.github.fail(
        "GET", "/acme/api/contents/" + CI, httpx.Response(500, json={"message": "Oops"})
    )
    campaign = await lab.create(ids)
    await lab.work()

    done = await lab.get(campaign["id"])
    assert done["status"] == "dry-run-ok"
    assert _statuses(done) == ["failed", "dry-run-ok"]
    assert done["targets"][0]["error"] == "GitHub answered 500: Oops"


async def test_a_campaign_whose_every_preview_failed_is_failed(lab):
    [repo_id] = await lab.add_repos("api")
    del lab.github.repos["api"]
    campaign = await lab.create([repo_id])
    await lab.work()

    assert (await lab.get(campaign["id"]))["status"] == "failed"


async def test_a_tag_that_moves_while_two_repos_preview_pins_both_to_one_commit(lab):
    campaign = await lab.create(await lab.add_repos("api", "web"))

    async def other_repo_previews_first(method, path):
        if "/actions/checkout/commits/" in path:
            lab.github.on_request = None
            async with campaigns.github_http() as http:
                await campaigns.run_next(lab.redis, http, {})
            lab.github.tag_sha = SHA2

    lab.github.on_request = other_repo_previews_first
    await lab.work()

    diffs = [t["diff_preview"] for t in (await lab.get(campaign["id"]))["targets"]]
    assert all(SHA in d and SHA2 not in d for d in diffs)


async def test_without_a_github_app_create_fails_at_once_and_leaves_nothing_behind(
    lab, monkeypatch
):
    def _unconfigured():
        raise RuntimeError("GitHub App is not configured")

    monkeypatch.setattr(api_app, "app_jwt", _unconfigured)
    ids = await lab.add_repos("api")
    resp = await lab.api.post("/api/v1/campaigns", json={"name": "x", "repo_ids": ids})

    assert resp.status_code == 503
    assert "GitHub App is not configured" in resp.json()["detail"]
    assert (await lab.api.get("/api/v1/campaigns")).json() == []


async def test_a_caller_cannot_choose_the_commit_a_tag_is_pinned_to(lab):
    evil = {"resolved": [["actions", "checkout", "v4", "e" * 40]]}
    campaign = await lab.create(await lab.add_repos("api"), params=evil)
    await lab.work()

    diff = (await lab.get(campaign["id"]))["targets"][0]["diff_preview"]
    assert SHA in diff and "e" * 40 not in diff


async def test_details_can_leave_the_diffs_out(lab):
    campaign = await lab.ready("api")

    [target] = (await lab.get(campaign["id"], diffs="false"))["targets"]
    assert target["diff_preview"] is None and target["has_diff"] is True
    full = await lab.api.get(f"/api/v1/campaigns/{campaign['id']}/targets/{target['id']}")
    assert SHA in full.json()["diff_preview"]
    other = await lab.api.get(f"/api/v1/campaigns/999/targets/{target['id']}")
    assert other.status_code == 404


# --- opening PRs ----------------------------------------------------------------------------------


async def test_apply_answers_before_any_write_and_the_worker_opens_the_prs(lab):
    campaign = await lab.ready("api", "web")

    applying = await lab.post(campaign["id"], "apply")
    assert applying["status"] == "applying"
    assert _statuses(applying) == ["queued", "queued"]
    assert lab.github.writes() == []

    await lab.work()

    done = await lab.get(campaign["id"])
    assert done["status"] == "applied"
    assert _statuses(done) == ["pr-opened", "pr-opened"]
    assert done["targets"][0]["pr_url"] == "https://github.test/pr/1"
    [pull] = lab.github.pulls("api")
    assert f"actions/checkout@{SHA}" in lab.github.repos["api"]["branches"][pull["head"]][CI]
    assert lab.github.repos["api"]["branches"]["main"][CI] == WF


async def test_applying_twice_opens_each_pr_once(lab):
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")
    await lab.post(campaign["id"], "apply")
    await lab.work()
    again = await lab.post(campaign["id"], "apply")
    await lab.work()

    assert again["status"] == "applied"
    assert len(lab.github.pulls("api")) == 1
    log = (await lab.api.get("/api/v1/audit-log")).json()
    assert [e["action"] for e in log].count("campaign.apply") == 1


async def test_apply_waits_for_every_preview(lab):
    campaign = await lab.create(await lab.add_repos("api"))
    resp = await lab.api.post(f"/api/v1/campaigns/{campaign['id']}/apply")
    assert resp.status_code == 409
    assert "preview" in resp.json()["detail"]


async def test_apply_is_refused_at_once_when_bulk_edits_are_off(lab):
    campaign = await lab.ready("api")
    lab.settings.bulk_edits_enabled = False
    await lab.post(campaign["id"], "apply", expect=403)
    assert _statuses(await lab.get(campaign["id"])) == ["dry-run-ok"]


async def test_turning_bulk_edits_off_stops_prs_that_are_still_waiting(lab):
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")
    lab.settings.bulk_edits_enabled = False
    await lab.work()

    [target] = (await lab.get(campaign["id"]))["targets"]
    assert target["status"] == "conflict" and "bulk edits are disabled" in target["error"]
    assert lab.github.writes() == []


async def test_a_repo_removed_from_the_fleet_while_waiting_gets_no_pr(lab):
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")
    async with lab.maker() as s:
        await set_repo_watched(s, campaign["targets"][0]["repo_id"], False)
        await s.commit()
    await lab.work()

    [target] = (await lab.get(campaign["id"]))["targets"]
    assert target["status"] == "conflict" and "removed from the fleet" in target["error"]
    assert lab.github.writes() == []


async def test_a_repo_fixed_in_the_meantime_gets_no_pr(lab):
    campaign = await lab.ready("api")
    lab.github.repos["api"]["branches"]["main"][CI] = WF.replace("@v4", "@" + SHA)
    await lab.post(campaign["id"], "apply")
    await lab.work()

    [target] = (await lab.get(campaign["id"]))["targets"]
    assert target["status"] == "dry-run-ok" and target["diff_preview"] is None
    assert lab.github.pulls("api") == []


async def test_each_opened_pr_is_in_the_audit_log(lab):
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")
    await lab.work()

    log = (await lab.api.get("/api/v1/audit-log")).json()
    [entry] = [e for e in log if e["action"] == "campaign.pr"]
    assert entry["target"] == "acme/api"
    assert entry["detail"] == {"campaign": campaign["id"], "pr_url": "https://github.test/pr/1"}


async def test_an_old_pr_from_a_reset_database_is_not_mistaken_for_this_campaigns(lab):
    campaign = await lab.ready("api")
    old = {"number": 9, "html_url": "old", "head": f"actionsplane/pin-shas-{campaign['id']}"}
    lab.github.pulls("api").append({**old, "state": "closed", "merged_at": "2026-01-01T00:00:00Z"})
    await lab.post(campaign["id"], "apply")
    await lab.work()

    [target] = (await lab.get(campaign["id"]))["targets"]
    assert target["status"] == "pr-opened" and target["pr_url"] != "old"


async def test_alert_goes_out_once_when_the_last_pr_is_done(lab, monkeypatch):
    sent = []

    async def _dispatch(session, key, event, *, title, body, link=None):
        sent.append((key, body))

    monkeypatch.setattr(campaigns, "dispatch_once", _dispatch)
    campaign = await lab.ready("api", "web")
    lab.github.fail("POST", "/acme/web/pulls", httpx.Response(500, json={"message": "Oops"}))
    await lab.post(campaign["id"], "apply")
    await lab.work()

    assert len(sent) == 1
    assert "1 PR(s) opened, 1 failed" in sent[0][1]


# --- retry ----------------------------------------------------------------------------------------


async def test_retry_finishes_a_half_done_repo_without_repeating_what_worked(lab):
    campaign = await lab.ready("api", "web")
    lab.github.fail("POST", "/acme/api/pulls", httpx.Response(502, json={"message": "Bad gateway"}))
    await lab.post(campaign["id"], "apply")
    await lab.work()
    failed = await lab.get(campaign["id"])
    assert _statuses(failed) == ["conflict", "pr-opened"]
    assert failed["targets"][0]["error"] == "GitHub answered 502: Bad gateway"

    lab.github.requests.clear()
    retried = await lab.post(campaign["id"], "retry")
    assert retried["status"] == "applying"
    assert _statuses(retried) == ["queued", "pr-opened"]
    assert retried["targets"][0]["error"] is None
    await lab.work()

    done = await lab.get(campaign["id"])
    assert done["status"] == "applied" and _statuses(done) == ["pr-opened", "pr-opened"]
    assert not any(m == "PUT" for m, _ in lab.github.writes())  # the commit was already there
    assert len(lab.github.pulls("api")) == len(lab.github.pulls("web")) == 1


async def test_retry_commits_only_the_files_that_are_missing(lab):
    second = ".github/workflows/release.yml"
    [repo_id] = await lab.add_repos("api")
    lab.github.add_repo("api", {CI: WF, second: WF})
    campaign = await lab.create([repo_id])
    await lab.work()
    lab.github.fail("PUT", second, httpx.Response(500, json={"message": "Oops"}))
    await lab.post(campaign["id"], "apply")
    await lab.work()
    lab.github.requests.clear()
    await lab.post(campaign["id"], "retry")
    await lab.work()

    assert [p for m, p in lab.github.writes() if m == "PUT"] == [
        f"/repos/acme/api/contents/{second}"
    ]
    [pull] = lab.github.pulls("api")
    assert all(SHA in t for t in lab.github.repos["api"]["branches"][pull["head"]].values())


async def test_retry_previews_again_without_needing_bulk_edits(lab):
    ids = await lab.add_repos("api")
    lab.github.fail("GET", "/acme/api/contents/" + CI, httpx.Response(500, json={}))
    campaign = await lab.create(ids)
    await lab.work()
    lab.settings.bulk_edits_enabled = False

    assert _statuses(await lab.post(campaign["id"], "retry")) == ["pending"]
    await lab.work()
    assert _statuses(await lab.get(campaign["id"])) == ["dry-run-ok"]


async def test_retrying_a_failed_pr_needs_bulk_edits(lab):
    campaign = await lab.ready("api")
    lab.github.fail("POST", "/acme/api/pulls", httpx.Response(502, json={}))
    await lab.post(campaign["id"], "apply")
    await lab.work()
    lab.settings.bulk_edits_enabled = False

    await lab.post(campaign["id"], "retry", expect=403)
    assert _statuses(await lab.get(campaign["id"])) == ["conflict"]


async def test_a_worker_that_died_after_opening_the_pr_does_not_open_a_second_one(lab):
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")

    async def dies(*args, **kw):
        raise SystemExit

    real, campaigns.campaign_queue.finish = campaigns.campaign_queue.finish, dies
    try:
        with pytest.raises(SystemExit):
            await lab.work()
    finally:
        campaigns.campaign_queue.finish = real
    assert len(lab.github.pulls("api")) == 1
    assert _statuses(await lab.get(campaign["id"])) == ["opening"]

    await lab.minute_passes()  # its claim hasn't run out yet, so nobody else touches the repo
    assert _statuses(await lab.get(campaign["id"])) == ["opening"]
    await lab.time_passes()

    done = await lab.get(campaign["id"])
    assert done["status"] == "applied" and _statuses(done) == ["pr-opened"]
    assert len(lab.github.pulls("api")) == 1


async def test_a_worker_shutting_down_hands_its_repo_back_at_once(lab):
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")

    async def shut_down(method, path):
        lab.github.on_request = None
        raise asyncio.CancelledError

    lab.github.on_request = shut_down
    with pytest.raises(asyncio.CancelledError):
        await lab.work()
    assert _statuses(await lab.get(campaign["id"])) == ["queued"]
    await lab.minute_passes()
    assert _statuses(await lab.get(campaign["id"])) == ["pr-opened"]


# --- rate limits ----------------------------------------------------------------------------------


def _primary_limit() -> httpx.Response:
    reset = int((datetime.now(UTC) + timedelta(minutes=30)).timestamp())
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)}
    return httpx.Response(403, headers=headers, json={"message": "API rate limit exceeded"})


@pytest.mark.parametrize(
    ("answer", "minutes"),
    [
        (_primary_limit, 30),
        (lambda: httpx.Response(429, headers={"retry-after": "600"}, json={}), 10),
        (
            lambda: httpx.Response(
                403, json={"message": "You have exceeded a secondary rate limit."}
            ),
            1,
        ),
    ],
    ids=["primary", "retry-after", "secondary"],
)
async def test_a_rate_limited_repo_waits_and_then_finishes(lab, answer, minutes):
    campaign = await lab.ready("api", "web")
    lab.github.fail("POST", "/acme/api/git/refs", answer())
    lab.github.requests.clear()
    await lab.post(campaign["id"], "apply")
    await lab.work()

    waiting = await lab.get(campaign["id"])
    assert waiting["status"] == "applying"
    assert _statuses(waiting) == ["queued", "queued"]  # the same App can't write to "web" either
    for target in waiting["targets"]:
        left = datetime.fromisoformat(target["retry_at"]).replace(tzinfo=UTC) - datetime.now(UTC)
        assert abs(left - timedelta(minutes=minutes)) < timedelta(seconds=10)
    assert len(lab.github.writes()) == 1

    await lab.minute_passes()
    assert len(lab.github.writes()) == 1  # still waiting
    await lab.time_passes()
    assert _statuses(await lab.get(campaign["id"])) == ["pr-opened", "pr-opened"]


async def test_a_refusal_that_is_not_a_rate_limit_fails_the_repo(lab):
    campaign = await lab.ready("api")
    forbidden = httpx.Response(403, json={"message": "Resource not accessible by integration"})
    lab.github.fail("POST", "/acme/api/git/refs", forbidden)
    await lab.post(campaign["id"], "apply")
    await lab.work()

    [target] = (await lab.get(campaign["id"]))["targets"]
    assert target["status"] == "conflict"
    assert target["error"] == "GitHub answered 403: Resource not accessible by integration"


async def test_a_rate_limited_preview_waits_too(lab):
    ids = await lab.add_repos("api")
    lab.github.fail("GET", "/acme/api/contents/" + CI, _primary_limit())
    campaign = await lab.create(ids)
    await lab.work()
    assert _statuses(await lab.get(campaign["id"])) == ["pending"]
    await lab.time_passes()
    assert _statuses(await lab.get(campaign["id"])) == ["dry-run-ok"]


async def test_writes_are_paced_and_a_paced_campaign_costs_no_github_calls(lab, monkeypatch):
    clock = [1_800_000_000.0]
    monkeypatch.setattr(pacing, "_now", lambda: clock[0])
    campaign = await lab.ready(*[f"repo-{i}" for i in range(30)])  # 30 PRs = 90 writes
    await lab.post(campaign["id"], "apply")
    lab.github.requests.clear()
    await lab.work()
    first = len(lab.github.writes())
    assert 0 < first <= pacing.PER_MINUTE

    calls = len(lab.github.requests)
    await lab.minute_passes()
    assert len(lab.github.requests) == calls

    for _ in range(12):  # nothing is lost, it just takes longer
        clock[0] += 60
        await lab.minute_passes()
    assert set(_statuses(await lab.get(campaign["id"]))) == {"pr-opened"}
    assert len(lab.github.writes()) == 90


# --- stop -----------------------------------------------------------------------------------------


async def test_stop_keeps_opened_prs_and_the_rest_can_be_opened_later(lab):
    campaign = await lab.ready("api", "web", "docs")
    await lab.post(campaign["id"], "apply")

    async def stop_during_the_first_repo(method, path):
        if method == "POST":
            lab.github.on_request = None
            stopped = await lab.post(campaign["id"], "stop")
            assert stopped["status"] == "stopped"

    lab.github.on_request = stop_during_the_first_repo
    await lab.work()

    stopped = await lab.get(campaign["id"])
    assert stopped["status"] == "stopped"
    assert sorted(_statuses(stopped)) == ["pr-opened", "stopped", "stopped"]
    await lab.minute_passes()
    assert (await lab.get(campaign["id"]))["status"] == "stopped"

    await lab.post(campaign["id"], "apply")
    await lab.work()
    done = await lab.get(campaign["id"])
    assert done["status"] == "applied" and set(_statuses(done)) == {"pr-opened"}


async def test_a_repo_that_hits_a_rate_limit_after_stop_stays_stopped(lab):
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")
    lab.github.fail("POST", "/acme/api/git/refs", _primary_limit())

    async def stop(method, path):
        lab.github.on_request = None
        await lab.post(campaign["id"], "stop")

    lab.github.on_request = stop
    await lab.work()
    await lab.time_passes()

    stopped = await lab.get(campaign["id"])
    assert stopped["status"] == "stopped" and _statuses(stopped) == ["stopped"]
    assert lab.github.pulls("api") == []


async def test_stopping_after_the_last_repo_changes_nothing(lab):
    campaign = await lab.ready("api")
    assert (await lab.post(campaign["id"], "stop"))["status"] == "dry-run-ok"


async def test_a_stopped_preview_can_be_retried(lab):
    campaign = await lab.create(await lab.add_repos("api"))
    assert _statuses(await lab.post(campaign["id"], "stop")) == ["stopped"]
    await lab.work()
    assert (await lab.get(campaign["id"]))["status"] == "stopped"
    await lab.post(campaign["id"], "retry")
    await lab.work()
    assert (await lab.get(campaign["id"]))["status"] == "dry-run-ok"


@pytest.mark.parametrize("action", ["apply", "retry", "stop"])
async def test_an_unknown_campaign_is_a_404(lab, action):
    await lab.post(999, action, expect=404)
