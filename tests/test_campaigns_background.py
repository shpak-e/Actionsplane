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
from actionsplane.db.models import CampaignTarget, Installation, Lease, Repo
from actionsplane.db.repository import create_api_token, set_repo_watched
from actionsplane.executor import campaigns, pacing
from actionsplane.github.client import GitHubClient
from actionsplane.models.enums import TargetStatus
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
            owner, head = request.url.params["head"].split(":", 1)
            state = request.url.params.get("state", "open")
            found = [
                p
                for p in repo["pulls"]
                if owner == "acme" and p["head"] == head and state in ("all", p["state"])
            ]
            return httpx.Response(200, json=found)
        if rest == "pulls":
            if any(p["head"] == body["head"] and p["state"] == "open" for p in repo["pulls"]):
                return httpx.Response(422, json={"message": "A pull request already exists"})
            number = len(repo["pulls"]) + 1
            pull = {
                "number": number,
                "html_url": f"https://github.test/pr/{number}",
                "head": body["head"],
                "base": body["base"],
                "state": "open",
                "merged_at": None,
                "created_at": datetime.now(UTC).isoformat(),
                "body": body["body"],
            }
            repo["pulls"].append(pull)
            return httpx.Response(201, json=pull)
        return httpx.Response(404, json={"message": "Not Found"})


class FakeRedis:
    def __init__(self) -> None:
        self.jobs: list[tuple] = []
        self.counters: dict[str, int] = {}
        self.deleted: list[str] = []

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

    async def delete(self, *keys: str) -> None:
        self.deleted.extend(keys)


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


@pytest.fixture
def alerts(monkeypatch) -> list[str]:
    """The titles of the alerts that went out."""
    sent = []

    async def _dispatch(session, key, event, *, title, body, link=None):
        sent.append(title)

    monkeypatch.setattr(campaigns, "dispatch_once", _dispatch)
    return sent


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
    dates = {"created_at": "2026-01-01T00:00:00Z", "merged_at": "2026-01-01T00:00:00Z"}
    lab.github.pulls("api").append({**old, "state": "closed", **dates})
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


# --- telling the person what is going on ----------------------------------------------------------


async def test_a_waiting_campaign_says_whether_a_worker_is_there(lab):
    campaign = await lab.create(await lab.add_repos("api"))
    assert campaign["worker_seen"] is False  # nothing has ever run here

    await worker.campaign_pump({"redis": lab.redis})
    assert (await lab.get(campaign["id"]))["worker_seen"] is True

    async with lab.maker() as s:
        await s.execute(update(Lease).values(expires_at=datetime(2020, 1, 1, tzinfo=UTC)))
        await s.commit()
    assert (await lab.get(campaign["id"]))["worker_seen"] is False


async def test_a_redis_that_does_not_answer_delays_the_request_only_briefly(lab, monkeypatch):
    async def _hangs():
        await asyncio.sleep(60)

    monkeypatch.setattr(queue, "get_pool", _hangs)
    monkeypatch.setattr(queue, "WAKE_TIMEOUT", 0.05)
    ids = await lab.add_repos("api")
    campaign = await asyncio.wait_for(lab.create(ids), timeout=5)
    assert campaign["status"] == "pending"


async def test_an_alert_that_fails_does_not_turn_an_opened_pr_into_a_failure(lab, monkeypatch):
    async def _broken(*args, **kw):
        raise ConnectionError("connection is closed")

    monkeypatch.setattr(campaigns, "dispatch_once", _broken)
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")
    await lab.work()

    done = await lab.get(campaign["id"])
    assert done["status"] == "applied" and _statuses(done) == ["pr-opened"]


async def test_the_alert_does_not_say_applied_when_nothing_was(lab, alerts):
    campaign = await lab.ready("api")
    lab.github.fail("POST", "/acme/api/pulls", httpx.Response(500, json={}))
    await lab.post(campaign["id"], "apply")
    await lab.work()
    assert alerts == ["Fix campaign failed"]


async def test_a_repo_that_keeps_killing_the_worker_is_given_up_on(lab):
    campaign = await lab.create(await lab.add_repos("api"))
    async with lab.maker() as s:
        for _ in range(3):
            assert await campaigns.campaign_queue.claim(s, TargetStatus.PENDING) is not None
            await s.execute(
                update(CampaignTarget).values(retry_at=datetime(2020, 1, 1, tzinfo=UTC))
            )
            await s.commit()
            await campaigns.campaign_queue.requeue_abandoned(s)

    [target] = (await lab.get(campaign["id"]))["targets"]
    assert target["status"] == "failed" and "worker stopped 3 times" in target["error"]
    await lab.post(campaign["id"], "retry")
    await lab.work()
    assert _statuses(await lab.get(campaign["id"])) == ["dry-run-ok"]


@pytest.mark.parametrize(
    ("method", "suffix", "answer", "says"),
    [
        (
            "POST",
            "/acme/api/pulls",
            httpx.Response(
                422,
                json={
                    "message": "Validation Failed",
                    "errors": [{"message": "No commits between main and x"}],
                },
            ),
            "GitHub answered 422: Validation Failed (No commits between main and x)",
        ),
        (
            "POST",
            "/acme/api/pulls",
            httpx.Response(
                422, json={"message": "Validation Failed", "errors": ["head sha is protected"]}
            ),
            "GitHub answered 422: Validation Failed (head sha is protected)",
        ),
        ("POST", "/acme/api/pulls", httpx.Response(201, json={}), "see the worker's log"),
    ],
    ids=["plain-text-details", "github-details", "unexpected"],
)
async def test_a_failed_pr_has_a_reason_a_person_can_use(lab, method, suffix, answer, says):
    campaign = await lab.ready("api")
    lab.github.fail(method, suffix, answer)
    await lab.post(campaign["id"], "apply")
    await lab.work()
    assert says in (await lab.get(campaign["id"]))["targets"][0]["error"]


async def test_a_missing_tag_is_named(lab):
    ids = await lab.add_repos("api")
    gone = httpx.Response(422, json={"message": "No commit found for SHA: v4"})
    lab.github.fail("GET", "/actions/checkout/commits/v4", gone)
    campaign = await lab.create(ids)
    await lab.work()
    [target] = (await lab.get(campaign["id"]))["targets"]
    assert target["error"] == "actions/checkout@v4 doesn't exist on GitHub"


async def test_a_file_that_is_not_text_is_named(lab):
    ids = await lab.add_repos("api")
    latin = base64.b64encode("name: caf\xe9".encode("latin-1")).decode()
    lab.github.fail("GET", CI, httpx.Response(200, json={"content": latin, "sha": "x"}))
    campaign = await lab.create(ids)
    await lab.work()
    assert (await lab.get(campaign["id"]))["targets"][0]["error"] == f"{CI} isn't UTF-8 text"


async def test_a_campaign_needs_a_repo(lab):
    resp = await lab.api.post("/api/v1/campaigns", json={"name": "x", "repo_ids": []})
    assert resp.status_code == 422


# --- found in review ------------------------------------------------------------------------------


async def test_a_pr_opened_before_branch_names_changed_is_found(lab):
    campaign = await lab.ready("api")
    lab.github.pulls("api").append(
        {
            "number": 1,
            "html_url": "https://github.test/pr/1",
            "head": f"actionsplane/pin-shas-{campaign['id']}",
            "state": "open",
            "merged_at": None,
            "created_at": (datetime.now(UTC) + timedelta(seconds=5)).isoformat(),
        }
    )
    await lab.post(campaign["id"], "apply")
    await lab.work()
    [target] = (await lab.get(campaign["id"]))["targets"]
    assert target["status"] == "pr-opened" and target["pr_number"] == 1
    assert len(lab.github.pulls("api")) == 1


async def test_a_workflow_added_since_the_first_attempt_does_not_block_the_retry(lab):
    campaign = await lab.ready("api")
    lab.github.fail("POST", "/acme/api/pulls", httpx.Response(502, json={}))
    await lab.post(campaign["id"], "apply")
    await lab.work()
    new = ".github/workflows/new.yml"
    lab.github.repos["api"]["branches"]["main"][new] = WF
    await lab.post(campaign["id"], "retry")
    await lab.work()

    assert _statuses(await lab.get(campaign["id"])) == ["pr-opened"]
    [pull] = lab.github.pulls("api")
    assert CI in pull["body"] and new not in pull["body"]  # it only claims what it changes


async def test_shutting_down_during_the_alert_does_not_reopen_a_finished_repo(lab, monkeypatch):
    async def _shut_down(*args, **kw):
        raise asyncio.CancelledError

    monkeypatch.setattr(campaigns, "dispatch_once", _shut_down)
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")
    with pytest.raises(asyncio.CancelledError):
        await lab.work()
    assert _statuses(await lab.get(campaign["id"])) == ["pr-opened"]


async def test_a_worker_that_lost_its_claim_cannot_undo_what_the_next_one_did(lab):
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")
    async with lab.maker() as s:
        late = await campaigns.campaign_queue.claim(s, TargetStatus.QUEUED)
    await lab.time_passes()  # another worker opens the PR
    assert _statuses(await lab.get(campaign["id"])) == ["pr-opened"]

    async with lab.maker() as s:
        await campaigns.campaign_queue.release(s, late)
    await campaigns._record(late, status="conflict", error="too late")
    [target] = (await lab.get(campaign["id"]))["targets"]
    assert target["status"] == "pr-opened" and target["error"] is None


async def test_stopping_during_the_last_repo_still_alerts_when_it_is_done(lab, alerts):
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")

    async def stop(method, path):
        lab.github.on_request = None
        await lab.post(campaign["id"], "stop")

    lab.github.on_request = stop
    await lab.work()
    assert (await lab.get(campaign["id"]))["status"] == "applied"
    assert alerts == ["Fix campaign applied"]


async def test_applying_a_fleet_that_was_fixed_meanwhile_ends_as_applied(lab, alerts):
    campaign = await lab.ready("api")
    lab.github.repos["api"]["branches"]["main"][CI] = WF.replace("@v4", "@" + SHA)
    await lab.post(campaign["id"], "apply")
    await lab.work()
    assert (await lab.get(campaign["id"]))["status"] == "applied"
    assert alerts == ["Fix campaign had nothing left to change"]


async def test_giving_up_on_the_last_repo_still_alerts(lab, alerts):
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")
    for _ in range(3):
        lab.redis.jobs.clear()
        async with lab.maker() as s:
            assert await campaigns.campaign_queue.claim(s, TargetStatus.QUEUED) is not None
            await s.execute(
                update(CampaignTarget).values(retry_at=datetime(2020, 1, 1, tzinfo=UTC))
            )
            await s.commit()
        await worker.campaign_pump({"redis": lab.redis})
    assert (await lab.get(campaign["id"]))["status"] == "failed"
    assert alerts == ["Fix campaign failed"]


async def test_a_retry_whose_preview_ends_last_still_alerts(lab, alerts):
    ids = await lab.add_repos("api", "web")
    oops = httpx.Response(500, json={"message": "Oops"})
    lab.github.fail("GET", "/acme/api/contents/" + CI, oops)
    campaign = await lab.create(ids)
    await lab.work()
    lab.github.fail("POST", "/acme/web/pulls", oops)
    await lab.post(campaign["id"], "apply")
    await lab.work()
    alerts.clear()

    await lab.post(campaign["id"], "retry")

    async def another_lane_opens_the_pr(method, path):
        lab.github.on_request = None
        async with campaigns.github_http() as http:
            await campaigns.run_next(lab.redis, http, {})

    lab.github.on_request = another_lane_opens_the_pr
    await lab.work()
    assert _statuses(await lab.get(campaign["id"])) == ["dry-run-ok", "pr-opened"]
    assert alerts == ["Fix campaign applied"]


async def test_a_preview_that_fails_after_stop_does_not_alert(lab, alerts):
    ids = await lab.add_repos("api")
    lab.github.fail("GET", "/acme/api/contents/" + CI, httpx.Response(500, json={}))
    campaign = await lab.create(ids)

    async def stop(method, path):
        lab.github.on_request = None
        await lab.post(campaign["id"], "stop")

    lab.github.on_request = stop
    await lab.work()
    assert _statuses(await lab.get(campaign["id"])) == ["failed"]
    assert alerts == []


async def test_a_short_rate_limit_does_not_cut_a_longer_one_short(lab):
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")
    long = datetime.now(UTC) + timedelta(minutes=30)
    async with lab.maker() as s:
        hold = campaigns.campaign_queue.hold_installation
        await hold(s, 1, until=long)
        await hold(s, 1, until=datetime.now(UTC) + timedelta(minutes=1))
    [target] = (await lab.get(campaign["id"]))["targets"]
    assert datetime.fromisoformat(target["retry_at"]).replace(tzinfo=UTC) == long


async def test_waking_the_lanes_clears_results_that_would_block_them(lab):
    """arq stores a rejected job's result for an hour and then ignores that job id."""
    await lab.create(await lab.add_repos("api"))
    assert "arq:result:campaign-lane:0" in lab.redis.deleted


# --- which PRs may be opened, and by whom ---------------------------------------------------------


async def test_applying_one_campaign_leaves_another_alone(lab):
    mine, other = await lab.ready("api"), await lab.ready("web")
    await lab.post(mine["id"], "apply")
    await lab.work()
    assert _statuses(await lab.get(other["id"])) == ["dry-run-ok"]
    assert lab.github.pulls("web") == []


async def test_retrying_one_campaign_leaves_another_alone(lab):
    mine, other = await lab.ready("api"), await lab.ready("web")
    for name in ("api", "web"):
        lab.github.fail("POST", f"/acme/{name}/pulls", httpx.Response(502, json={}))
    for c in (mine, other):
        await lab.post(c["id"], "apply")
    await lab.work()
    await lab.post(mine["id"], "retry")
    await lab.work()
    assert _statuses(await lab.get(other["id"])) == ["conflict"]
    assert lab.github.pulls("web") == []


async def test_stopping_one_campaign_leaves_another_alone(lab):
    mine, other = await lab.ready("api"), await lab.ready("web")
    for c in (mine, other):
        await lab.post(c["id"], "apply")
    await lab.post(mine["id"], "stop")
    assert _statuses(await lab.get(other["id"])) == ["queued"]


async def test_retry_does_not_open_the_prs_someone_stopped(lab):
    campaign = await lab.ready("api", "web")
    lab.github.fail("POST", "/acme/api/pulls", httpx.Response(502, json={}))

    async def stop(method, path):
        if method == "POST":
            lab.github.on_request = None
            await lab.post(campaign["id"], "stop")

    lab.github.on_request = stop
    await lab.post(campaign["id"], "apply")
    await lab.work()
    assert _statuses(await lab.get(campaign["id"])) == ["conflict", "stopped"]
    await lab.post(campaign["id"], "retry")
    await lab.work()
    assert _statuses(await lab.get(campaign["id"])) == ["pr-opened", "stopped"]
    assert lab.github.pulls("web") == []


async def test_a_pr_closed_before_its_repo_is_picked_up_again_is_not_reopened(lab):
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")
    await lab.work()
    [pull] = lab.github.pulls("api")
    pull["state"] = "closed"
    async with lab.maker() as s:  # as if the worker died before it saved the result
        await s.execute(
            update(CampaignTarget).values(
                status="opening",
                pr_number=None,
                pr_url=None,
                retry_at=datetime(2020, 1, 1, tzinfo=UTC),
            )
        )
        await s.commit()
    await lab.minute_passes()
    assert len(lab.github.pulls("api")) == 1
    assert _statuses(await lab.get(campaign["id"])) == ["pr-closed"]


async def test_a_tag_that_moves_after_the_preview_does_not_change_the_pr(lab):
    campaign = await lab.ready("api")
    lab.github.tag_sha = SHA2
    await lab.post(campaign["id"], "apply")
    await lab.work()
    [pull] = lab.github.pulls("api")
    text = lab.github.repos["api"]["branches"][pull["head"]][CI]
    assert SHA in text and SHA2 not in text


async def test_pr_targets_the_repos_default_branch(lab):
    campaign = await lab.ready("api")
    async with lab.maker() as s:
        await s.execute(update(Repo).values(default_branch="develop"))
        await s.commit()
    lab.github.repos["api"]["branches"]["develop"] = {CI: WF}
    await lab.post(campaign["id"], "apply")
    await lab.work()
    assert [p["base"] for p in lab.github.pulls("api")] == ["develop"]


def test_claim_outlives_the_time_a_repo_may_take():
    assert campaigns.campaign_queue.CLAIM_TTL.total_seconds() > campaigns.TARGET_TIMEOUT


async def test_apply_waits_for_a_preview_in_progress(lab):
    campaign = await lab.create(await lab.add_repos("api", "web"))
    seen = []

    async def press_apply(method, path):
        lab.github.on_request = None
        async with campaigns.github_http() as http:  # the other lane does the other repo
            await campaigns.run_next(lab.redis, http, {})
        resp = await lab.api.post(f"/api/v1/campaigns/{campaign['id']}/apply")
        seen.append(resp.status_code)

    lab.github.on_request = press_apply
    await lab.work()
    assert seen == [409]


async def test_a_hung_repo_is_given_up(lab, monkeypatch):
    monkeypatch.setattr(campaigns, "TARGET_TIMEOUT", 0.05)
    campaign = await lab.create(await lab.add_repos("api"))

    async def hang(method, path):
        lab.github.on_request = None
        await asyncio.sleep(1)

    lab.github.on_request = hang
    await lab.work()
    [t] = (await lab.get(campaign["id"]))["targets"]
    assert t["status"] == "failed" and "too long" in t["error"]


def test_worker_runs_the_lane_and_the_pump():
    fns = {
        getattr(f, "name", getattr(f, "__name__", "")): f for f in worker.WorkerSettings.functions
    }
    assert fns["campaign_lane"].keep_result_s == 0
    assert fns["campaign_lane"].timeout_s > campaigns.TARGET_TIMEOUT
    assert any("campaign_pump" in c.name for c in worker.WorkerSettings.cron_jobs)


async def test_a_viewer_cannot_change_a_campaign(lab):
    secret, digest, prefix = auth.generate_token()
    async with lab.maker() as s:
        await create_api_token(
            s, name="v", role=auth.ROLE_VIEWER, token_hash=digest, prefix=prefix, created_by="t"
        )
        await s.commit()
    campaign = await lab.ready("api")
    lab.api.headers["Authorization"] = f"Bearer {secret}"
    assert (await lab.api.get(f"/api/v1/campaigns/{campaign['id']}")).status_code == 200
    for action in ("apply", "retry", "stop"):
        assert (
            await lab.api.post(f"/api/v1/campaigns/{campaign['id']}/{action}")
        ).status_code == 403


async def test_removing_the_api_token_stops_waiting_prs(lab):
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")
    lab.settings.api_token = None
    await lab.work()
    assert lab.github.writes() == []


async def test_retry_after_main_moved_commits_onto_the_branch(lab):
    second = ".github/workflows/release.yml"
    [repo_id] = await lab.add_repos("api")
    lab.github.add_repo("api", {CI: WF, second: WF})
    campaign = await lab.create([repo_id])
    await lab.work()
    lab.github.fail("PUT", second, httpx.Response(500, json={"message": "Oops"}))
    await lab.post(campaign["id"], "apply")
    await lab.work()
    lab.github.repos["api"]["branches"]["main"][second] = WF + "# edited\n"
    await lab.post(campaign["id"], "retry")
    await lab.work()
    assert _statuses(await lab.get(campaign["id"])) == ["pr-opened"]


async def test_writes_stay_under_githubs_limits(lab, monkeypatch):
    """In numbers, not the constants: GitHub allows about 80 a minute and 500 an hour."""
    clock = [1_800_000_000.0]
    monkeypatch.setattr(pacing, "_now", lambda: clock[0])
    campaign = await lab.ready(*[f"repo-{i}" for i in range(30)])
    await lab.post(campaign["id"], "apply")
    await lab.work()
    assert len(lab.github.writes()) <= 40
    for _ in range(9):
        clock[0] += 60
        await lab.minute_passes()
    assert len(lab.github.writes()) <= 80


async def test_multi_file_repo_books_all_its_writes(lab, monkeypatch):
    booked = []

    async def reserve(redis, count):
        booked.append(count)
        return True

    monkeypatch.setattr(pacing, "reserve_writes", reserve)
    [repo_id] = await lab.add_repos("api")
    lab.github.add_repo(
        "api", {CI: WF, ".github/workflows/r.yml": WF, ".github/workflows/s.yml": WF}
    )
    campaign = await lab.create([repo_id])
    await lab.work()
    await lab.post(campaign["id"], "apply")
    await lab.work()
    assert booked == [5] and len(lab.github.writes()) == 5


async def test_another_campaigns_state_does_not_leak(lab):
    done = await lab.ready("api")
    waiting = await lab.create(await lab.add_repos("web"))
    await lab.post(done["id"], "apply")
    async with campaigns.github_http() as http:
        await campaigns.run_next(lab.redis, http, {})  # web's preview
        await campaigns.run_next(lab.redis, http, {})  # api's PR
    assert (await lab.get(done["id"]))["status"] == "applied"
    assert (await lab.get(waiting["id"]))["status"] == "dry-run-ok"


async def test_leaves_the_rate_budget_floor_alone(lab, monkeypatch):
    campaign = await lab.ready("api")
    real = campaigns.client_for_installation

    async def low(*a, **kw):
        gh = await real(*a, **kw)
        gh._cache.rate_budget = type(gh.rate_budget)(
            remaining=5, limit=5000, reset_at=datetime.now(UTC) + timedelta(minutes=20)
        )
        return gh

    monkeypatch.setattr(campaigns, "client_for_installation", low)
    lab.github.requests.clear()
    await lab.post(campaign["id"], "apply")
    await lab.work()
    assert lab.github.requests == []
    assert _statuses(await lab.get(campaign["id"])) == ["queued"]


async def test_a_new_round_may_alert_again(lab, monkeypatch):
    cleared = []
    real = api_app.clear_notified

    async def spy(session, keys):
        cleared.extend(keys)
        return await real(session, keys)

    monkeypatch.setattr(api_app, "clear_notified", spy)
    campaign = await lab.ready("api")
    await lab.post(campaign["id"], "apply")
    assert cleared == [f"campaign:{campaign['id']}"]
