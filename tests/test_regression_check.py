"""The regression check, driven the way it runs: webhooks, the worker's jobs and sweeps, the API.

Only the outside world is faked: GitHub (a small stateful one, at the HTTP boundary) and Redis.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from actionsplane.api import app as api_app
from actionsplane.api import auth
from actionsplane.audit.service import audit_repo
from actionsplane.config import Settings
from actionsplane.db.base import Base, get_session
from actionsplane.db.models import (
    CampaignFinding,
    CampaignTarget,
    Installation,
    Lease,
    RegressionCheck,
    Repo,
)
from actionsplane.db.repository import (
    create_api_token,
    create_campaign,
    set_repo_watched,
    snapshot_campaign_findings,
)
from actionsplane.github.client import GitHubClient, InstallationCache, RateBudget
from actionsplane.regressions import service, store
from actionsplane.sync import queue, worker

CI = ".github/workflows/ci.yml"
DEPLOY = ".github/workflows/deploy.yml"
SHA = "a" * 40
PINNED = f"actions/checkout@{SHA}"


def wf(*uses: str, permissions: str | None = "read-all", extra: str = "") -> str:
    head = f"permissions: {permissions}\n" if permissions else ""
    steps = "".join(f"      - uses: {u}\n" for u in uses)
    return (
        f"name: ci\non: [push]\n{head}jobs:\n  build:\n    runs-on: ubuntu-latest\n"
        f"    steps:\n      - run: echo hi\n{steps}{extra}"
    )


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(element, compiler, **kw):
    return "JSON"


class FakeGitHub:
    """One repo with real history: commits, branches, PRs and check runs. ``others`` are more repos
    behind the same API."""

    def __init__(self, name: str = "web", repo_id: int = 11) -> None:
        self.name, self.repo_id = name, repo_id
        self.others: list[FakeGitHub] = []
        self.commits: dict[str, dict] = {}  # sha -> {"files", "parents"}
        self.branches: dict[str, str] = {}
        self.pulls: dict[int, dict] = {}
        self.checks: dict[int, dict] = {}
        self.immutable: set[str] = set()
        self.failures: dict[str, list[httpx.Response]] = {}  # "METHOD path-part" -> answers
        self.requests: list[tuple[str, str]] = []
        self.on_request = None

    def commit(self, branch: str, files: dict[str, str | None], *parents: str) -> str:
        """Commit ``files`` (None deletes one) on ``branch``; extra ``parents`` make it a merge."""
        parent = self.branches.get(branch)
        tree = dict(self.commits[parent]["files"]) if parent else {}
        for path, text in files.items():
            if text is None:
                tree.pop(path)
            else:
                tree[path] = text
        sha = f"{len(self.commits) + 1:040x}"
        self.commits[sha] = {"files": tree, "parents": [p for p in (parent, *parents) if p]}
        self.branches[branch] = sha
        return sha

    def open_pull(
        self, head: str, files: dict[str, str | None], *, base: str = "main", fork: bool = False
    ) -> int:
        """A PR from a fork has its commit here, but not its branch."""
        self.branches[head] = self.branches[base]
        sha = self.commit(head, files)
        if fork:
            del self.branches[head]
        number = len(self.pulls) + 1
        self.pulls[number] = {"head": head, "base": base, "state": "open", "title": f"PR {number}"}
        if fork:
            self.pulls[number]["fork_sha"] = sha
        return number

    def head_sha(self, number: int) -> str:
        p = self.pulls[number]
        return p.get("fork_sha") or self.branches[p["head"]]

    def pull(self, number: int) -> dict:
        p = self.pulls[number]
        return {
            "number": number,
            "title": p["title"],
            "state": p["state"],
            "merged_at": None,
            "html_url": f"https://github.test/acme/{self.name}/pull/{number}",
            "head": {
                "ref": "main" if "fork_sha" in p else p["head"],
                "sha": self.head_sha(number),
                "repo": None if "fork_sha" in p else {"id": self.repo_id},
            },
            "base": {"ref": p["base"], "sha": self.branches[p["base"]]},
        }

    def check(self, number: int) -> dict | None:
        """What GitHub shows on the PR: the newest check run on its latest commit."""
        head = self.head_sha(number)
        found = [c for _, c in sorted(self.checks.items()) if c["head_sha"] == head]
        return found[-1] if found else None

    def _ancestors(self, sha: str) -> list[str]:
        seen, todo = [], [sha]
        while todo:
            c = todo.pop(0)
            if c not in seen:
                seen.append(c)
                todo += self.commits[c]["parents"]
        return seen

    def _sha(self, ref: str) -> str | None:
        return self.branches.get(ref) or (ref if ref in self.commits else None)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        for other in self.others:
            if path.startswith(f"/repos/acme/{other.name}/"):
                return await other(request)
        self.requests.append((request.method, path))
        if self.on_request:
            await self.on_request(request.method, path)
        for key, answers in self.failures.items():
            method, part = key.split(" ", 1)
            if method == request.method and part in path and answers:
                return answers.pop(0)
        missing = httpx.Response(404, json={"message": "Not Found"})
        if "/releases/tags/" in path:
            owner, repo, tag = path.split("/")[2], path.split("/")[3], path.rsplit("/", 1)[1]
            if f"{owner}/{repo}@{tag}" in self.immutable:
                return httpx.Response(200, json={"immutable": True})
            return missing
        if path == f"/repos/acme/{self.name}":
            return httpx.Response(200, json={"id": self.repo_id})
        if not path.startswith(f"/repos/acme/{self.name}/"):
            return missing
        rest = path.removeprefix(f"/repos/acme/{self.name}/")
        body = json.loads(request.content) if request.content else {}
        if rest == "pulls":
            pulls = [self.pull(n) for n, p in self.pulls.items() if p["state"] == "open"]
            size = int(request.url.params["per_page"])
            page = int(request.url.params.get("page", 1))
            more = request.url.copy_set_param("page", page + 1)
            link = {"link": f'<{more}>; rel="next"'} if len(pulls) > page * size else {}
            return httpx.Response(200, json=pulls[(page - 1) * size : page * size], headers=link)
        if rest.startswith("pulls/"):
            return httpx.Response(200, json=self.pull(int(rest.split("/")[1])))
        if rest.startswith("git/ref/heads/"):
            sha = self.branches.get(rest.removeprefix("git/ref/heads/"))
            return httpx.Response(200, json={"object": {"sha": sha}}) if sha else missing
        if rest.startswith("commits/"):
            sha = self._sha(rest.removeprefix("commits/"))
            return httpx.Response(200, text=sha) if sha else missing
        if rest.startswith("compare/"):
            base, head = rest.removeprefix("compare/").split("...")
            ours = self._ancestors(base)
            common = next((c for c in self._ancestors(head) if c in ours), None)
            if common is None:
                return httpx.Response(404, json={"message": "No common ancestor"})
            return httpx.Response(200, json={"merge_base_commit": {"sha": common}})
        if rest.startswith("contents/"):
            return self._contents(rest.removeprefix("contents/"), request) or missing
        if len(((body.get("output") or {}).get("summary") or "").encode()) > 65_535:
            return httpx.Response(422, json={"message": "Invalid request: summary is too long"})
        if rest == "check-runs":
            check_id = max(self.checks, default=899) + 1
            self.checks[check_id] = body
            return httpx.Response(201, json={"id": check_id})
        if rest.startswith("check-runs/"):
            check_id = int(rest.split("/")[1])
            if check_id not in self.checks:
                return missing
            self.checks[check_id].update(body)
            return httpx.Response(200, json={"id": check_id})
        return missing

    def _contents(self, path: str, request: httpx.Request) -> httpx.Response | None:
        sha = self._sha(request.url.params.get("ref", "main"))
        if sha is None:
            return None
        files = self.commits[sha]["files"]
        if path == ".github/workflows":
            listing = [
                {
                    "type": "file",
                    "name": p.rsplit("/", 1)[1],
                    "path": p,
                    "sha": hashlib.sha1(text.encode("utf-8", "surrogateescape")).hexdigest(),
                }
                for p, text in files.items()
                if p.startswith(path)
            ]
            return httpx.Response(200, json=listing) if listing else None
        if path not in files:
            return None
        data = files[path].encode("utf-8", "surrogateescape")
        content = base64.b64encode(data).decode()
        return httpx.Response(200, json={"content": content, "sha": "x", "size": len(data)})


class FakeRedis:
    """Refuses a job id that is still queued, like arq."""

    def __init__(self) -> None:
        self.jobs: list[tuple] = []
        self.deleted: list[str] = []
        self.down = False

    async def enqueue_job(self, name, *args, _job_id=None, **kw):
        if self.down:
            raise ConnectionError("redis is down")
        if _job_id is None or all(_job_id != j[2] for j in self.jobs):
            self.jobs.append((name, args, _job_id))

    async def delete(self, *keys: str) -> None:
        self.deleted += keys


class Lab:
    def __init__(self, maker, github: FakeGitHub, redis: FakeRedis, api) -> None:
        self.maker, self.github, self.redis, self.api = maker, github, redis, api
        self.permissions: dict | None = {"checks": "write"}
        self.budgets: dict[int, RateBudget] = defaultdict(RateBudget)  # per installation

    def client(self, http, installation: int = 1) -> GitHubClient:
        return GitHubClient(
            "tok",
            client=http,
            api_url="https://api.github.com",
            cache=InstallationCache(rate_budget=self.budgets[installation]),
            permissions=self.permissions,
        )

    async def audit(self) -> None:
        transport = httpx.MockTransport(self.github)
        async with self.maker() as s, httpx.AsyncClient(transport=transport) as http:
            await audit_repo(s, self.client(http), await s.get(Repo, 11))

    async def campaign_fixes(
        self,
        before: dict[str, str],
        after: dict[str, str],
        *,
        types: tuple[str, ...] = ("unpinned_action",),
        status: str = "pr-merged",
    ) -> None:
        """A campaign targets what's wrong in ``before``, ``after`` lands, and an audit looks."""
        self.github.commit("main", before)
        await self.audit()
        async with self.maker() as s:
            campaign = await create_campaign(
                s, name="fix", operation="pin-shas", params=None, repo_ids=[11]
            )
            await snapshot_campaign_findings(
                s, campaign_id=campaign.id, repo_ids=[11], finding_types=set(types)
            )
            await s.execute(update(CampaignTarget).values(status=status))
            await s.commit()
        self.github.commit("main", after)
        await self.audit()

    async def event(self, name: str, **payload) -> None:
        payload = {"repository": {"id": 11, "full_name": "acme/web"}, **payload}
        await worker.process_event({"redis": self.redis}, name, payload)

    async def pull_event(
        self, number: int, action: str = "opened", *, work: bool = True, **more
    ) -> None:
        pull = self.github.pull(number)
        await self.event("pull_request", action=action, number=number, pull_request=pull, **more)
        if work:
            await self.work()

    async def work(self) -> None:
        while self.redis.jobs:
            name, args, _ = self.redis.jobs.pop(0)
            await getattr(worker, name)({"redis": self.redis}, *args)

    async def minute_passes(self) -> None:
        await worker.regression_pump({"redis": self.redis})
        await self.work()

    async def time_passes(self) -> None:
        """Every wait (a retry, a dead worker's claim) runs out."""
        past = datetime(2020, 1, 1, tzinfo=UTC)
        async with self.maker() as s:
            for column in ("retry_at", "claimed_until"):
                await s.execute(
                    update(RegressionCheck)
                    .where(getattr(RegressionCheck, column).is_not(None))
                    .values({column: past})
                )
            await s.commit()
        await self.minute_passes()

    async def push_event(self, branch: str = "main") -> None:
        commits = [{"modified": [CI]}]
        await self.event("push", ref=f"refs/heads/{branch}", commits=commits)
        self.redis.jobs = [j for j in self.redis.jobs if j[0] != "audit_repo_task"]
        await self.work()

    async def sweep(self) -> None:
        async with self.maker() as s:
            await s.execute(update(Lease).values(expires_at=datetime(2020, 1, 1, tzinfo=UTC)))
            await s.commit()
        await worker.reconcile_regressions({"redis": self.redis})
        await self.work()

    async def row(self, number: int) -> RegressionCheck:
        async with self.maker() as s:
            stmt = select(RegressionCheck).where(RegressionCheck.pr_number == number)
            return (await s.scalars(stmt)).one()

    async def block(self, enabled: bool = True, *, expect: int = 200) -> None:
        resp = await self.api.post(
            "/api/v1/repos/11/regression-blocking", json={"enabled": enabled}
        )
        assert resp.status_code == expect, resp.text
        await self.work()

    async def listed(self) -> list[dict]:
        resp = await self.api.get("/api/v1/regressions")
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def accept(self, regression: dict, check: dict, *, reason="known", expect=200) -> dict:
        resp = await self.api.post(
            f"/api/v1/regressions/{check['id']}/accept",
            json={"fingerprint": regression["fingerprint"], "reason": reason},
        )
        assert resp.status_code == expect, resp.text
        await self.work()
        return resp.json()


@pytest.fixture
async def lab(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'lab.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        now = datetime.now(UTC)
        s.add(Installation(id=1, account_login="acme", account_type="User", installed_at=now))
        s.add(Repo(id=11, installation_id=1, owner="acme", name="web", watched=True))
        await s.commit()

    github, redis = FakeGitHub(), FakeRedis()
    settings = Settings(
        github_app_id="1", github_app_private_key_path="key.pem", api_token="secret"
    )
    real_client = httpx.AsyncClient

    async def _client(installation_id, *, http, **kw):
        return the_lab.client(http, installation_id)

    async def _session():
        async with maker() as s:
            yield s

    async def _pool():
        return redis

    for module in (api_app, auth, worker):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(service, "app_jwt", lambda: "jwt")
    monkeypatch.setattr(service, "client_for_installation", _client)
    monkeypatch.setattr(
        service, "github_http", lambda: real_client(transport=httpx.MockTransport(github))
    )
    for module in (service, worker):
        monkeypatch.setattr(module, "get_sessionmaker", lambda: maker)
    monkeypatch.setattr(queue, "get_pool", _pool)
    monkeypatch.setitem(api_app.app.dependency_overrides, get_session, _session)
    async with real_client(
        transport=httpx.ASGITransport(app=api_app.app),
        base_url="http://test",
        headers={"Authorization": "Bearer secret"},
    ) as api:
        the_lab = Lab(maker, github, redis, api)
        the_lab.settings = settings
        yield the_lab
    await engine.dispose()


@pytest.fixture
async def fixed(lab) -> Lab:
    """A repo where a campaign already pinned its actions."""
    await lab.campaign_fixes({CI: wf("actions/checkout@v4")}, {CI: wf(PINNED)})
    return lab


# --- what counts ----------------------------------------------------------------------------------


async def test_a_pr_that_brings_back_a_fixed_problem_gets_a_warning(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})

    await fixed.pull_event(number)

    check = fixed.github.check(number)
    assert check["name"] == "ActionsPlane regression check"
    assert check["conclusion"] == "neutral"  # GitHub lets a neutral check through
    assert check["output"]["title"] == "1 fixed problem comes back"
    assert "actions/checkout@v5" in check["output"]["summary"]
    assert CI in check["output"]["summary"]


async def test_a_pr_that_brings_nothing_back_passes(fixed):
    number = fixed.github.open_pull("docs", {"README.md": "hi"})
    await fixed.pull_event(number)
    assert fixed.github.check(number)["conclusion"] == "success"


async def test_a_type_no_campaign_fixed_here_does_not_count(fixed):
    number = fixed.github.open_pull("perms", {CI: wf(PINNED, permissions=None)})
    await fixed.pull_event(number)
    assert fixed.github.check(number)["conclusion"] == "success"


async def test_it_counts_in_a_new_workflow_file_too(fixed):
    number = fixed.github.open_pull("deploy", {DEPLOY: wf("aws/deploy@v1")})
    await fixed.pull_event(number)
    check = fixed.github.check(number)
    assert check["conclusion"] == "neutral"
    assert DEPLOY in check["output"]["summary"]


# --- old problems never count ---------------------------------------------------------------------

OLD = "acme/tool@v1"


@pytest.fixture
async def partly_fixed(lab) -> Lab:
    """A campaign pinned one action, and another unpinned one is still there."""
    await lab.campaign_fixes({CI: wf("actions/checkout@v4", OLD)}, {CI: wf(PINNED, OLD)})
    return lab


async def _conclusion(lab: Lab, files: dict[str, str | None]) -> str:
    number = lab.github.open_pull(f"b{len(lab.github.pulls)}", files)
    await lab.pull_event(number)
    return lab.github.check(number)["conclusion"]


async def test_editing_a_file_with_an_old_problem_passes(partly_fixed):
    edited = wf(PINNED, OLD, extra="      - run: echo more\n")
    assert await _conclusion(partly_fixed, {CI: edited}) == "success"


async def test_an_old_problem_with_a_new_version_passes(partly_fixed):
    assert await _conclusion(partly_fixed, {CI: wf(PINNED, "acme/tool@v2")}) == "success"


async def test_an_old_problem_that_gets_worse_counts(partly_fixed):
    assert await _conclusion(partly_fixed, {CI: wf(PINNED, "acme/tool@main")}) == "neutral"


async def test_an_old_problem_does_not_hide_a_second_one(partly_fixed):
    assert await _conclusion(partly_fixed, {CI: wf(PINNED, OLD, "acme/tool@v2")}) == "neutral"


async def test_it_names_the_new_problem_and_not_the_old_one(partly_fixed):
    number = partly_fixed.github.open_pull("b", {CI: wf(PINNED, "acme/tool@v2", OLD)})
    await partly_fixed.pull_event(number)
    summary = partly_fixed.github.check(number)["output"]["summary"]
    assert "acme/tool@v2" in summary
    assert OLD not in summary


async def test_renaming_a_file_with_an_old_problem_passes(partly_fixed):
    assert await _conclusion(partly_fixed, {CI: None, DEPLOY: wf(PINNED, OLD)}) == "success"


async def test_a_copied_file_is_a_new_problem(partly_fixed):
    assert await _conclusion(partly_fixed, {DEPLOY: wf(PINNED, OLD)}) == "neutral"


async def test_a_branch_from_before_the_fix_is_not_blamed(lab):
    lab.github.commit("main", {CI: wf("actions/checkout@v4")})
    number = lab.github.open_pull("old", {CI: wf("actions/checkout@v4", extra="      - run: x\n")})
    await lab.campaign_fixes({CI: wf("actions/checkout@v4")}, {CI: wf(PINNED)})

    await lab.pull_event(number)

    assert lab.github.check(number)["conclusion"] == "success"


async def test_a_problem_the_base_branch_got_meanwhile_does_not_count(fixed):
    number = fixed.github.open_pull("same", {CI: wf("actions/checkout@v5")})
    fixed.github.commit("main", {CI: wf("actions/checkout@v5")})
    await fixed.pull_event(number)
    assert fixed.github.check(number)["conclusion"] == "success"


async def test_a_branch_without_shared_history_is_compared_with_the_base(fixed):
    number = fixed.github.open_pull("orphan", {})
    del fixed.github.branches["orphan"]
    fixed.github.commit("orphan", {CI: wf("actions/checkout@v5")})
    await fixed.pull_event(number)
    assert fixed.github.check(number)["conclusion"] == "neutral"


async def test_a_tag_that_can_not_move_is_fine(fixed):
    fixed.github.immutable.add("actions/checkout@v5")
    assert await _conclusion(fixed, {CI: wf("actions/checkout@v5")}) == "success"


# --- what a campaign fixed ------------------------------------------------------------------------


async def test_nothing_is_protected_before_a_campaign_fixed_something(lab):
    lab.github.commit("main", {CI: wf(PINNED)})
    number = lab.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    await lab.pull_event(number)
    check = lab.github.check(number)
    assert check["conclusion"] == "success"  # still posted: GitHub may be told to require it
    assert check["output"]["title"] == "Nothing to compare with yet"


async def test_a_fix_whose_pr_was_not_merged_protects_nothing(lab):
    await lab.campaign_fixes({CI: wf("actions/checkout@v4")}, {CI: wf(PINNED)}, status="dry-run-ok")
    assert await _conclusion(lab, {CI: wf("actions/checkout@v5")}) == "success"


async def test_a_fix_no_audit_confirmed_protects_nothing(lab):
    still_there = {CI: wf("actions/checkout@v4")}
    await lab.campaign_fixes(still_there, still_there)
    assert await _conclusion(lab, {DEPLOY: wf("aws/deploy@v1")}) == "success"


async def test_a_regression_that_got_through_does_not_end_the_protection(fixed):
    fixed.github.commit("main", {CI: wf("actions/checkout@v4")})
    await fixed.audit()  # the very finding the campaign closed is open again
    assert await _conclusion(fixed, {DEPLOY: wf("aws/deploy@v1")}) == "neutral"


# --- blocking and accepting -----------------------------------------------------------------------


@pytest.fixture
async def blocked(fixed) -> Lab:
    """Blocking is on, and PR 1 brings back two problems."""
    await fixed.block()
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5", "aws/deploy@v1")})
    await fixed.pull_event(number)
    return fixed


async def test_a_blocking_repo_fails_the_check(blocked):
    check = blocked.github.check(1)
    assert check["conclusion"] == "failure"
    assert "ask an ActionsPlane operator" in check["output"]["summary"]


async def test_switching_blocking_updates_open_prs(blocked):
    await blocked.block(False)
    assert blocked.github.check(1)["conclusion"] == "neutral"
    await blocked.block()
    assert blocked.github.check(1)["conclusion"] == "failure"
    assert len(blocked.github.checks) == 1  # updated in place, not posted again


async def test_accepting_every_regression_releases_the_pr(blocked):
    [listed] = await blocked.listed()
    first, second = listed["regressions"]

    after = await blocked.accept(first, listed, reason="vendor needs it")
    assert after["updating"] is True
    check = blocked.github.check(1)
    assert check["conclusion"] == "failure"  # the other one still blocks
    assert check["output"]["title"] == "1 fixed problem comes back"

    await blocked.accept(second, listed)
    check = blocked.github.check(1)
    assert check["conclusion"] == "success"
    assert "vendor needs it" not in json.dumps(check)  # the reason stays in ActionsPlane

    [listed] = await blocked.listed()
    accepted = listed["regressions"][0]["accepted"]
    assert accepted["reason"] == "vendor needs it"
    log = (await blocked.api.get("/api/v1/audit-log")).json()
    entry = next(e for e in log if (e["detail"] or {}).get("reason") == "vendor needs it")
    assert (entry["action"], entry["target"]) == ("regression.accept", "acme/web#1")


async def test_an_accepted_regression_stays_accepted_after_a_push(blocked):
    [listed] = await blocked.listed()
    for regression in listed["regressions"]:
        await blocked.accept(regression, listed)
    blocked.github.commit("bump", {"README.md": "x"})
    await blocked.pull_event(1, "synchronize")
    assert blocked.github.check(1)["conclusion"] == "success"


async def test_accepting_covers_one_pr_only(blocked):
    [listed] = await blocked.listed()
    for regression in listed["regressions"]:
        await blocked.accept(regression, listed)
    assert await _conclusion(blocked, {CI: wf("actions/checkout@v5")}) == "failure"


async def test_accepting_needs_a_reason_and_a_regression_that_is_there(blocked):
    [listed] = await blocked.listed()
    regression = listed["regressions"][0]
    await blocked.accept(regression, listed, reason="  ", expect=422)
    await blocked.accept({"fingerprint": "nope"}, listed, expect=404)
    await blocked.accept(regression, {"id": 999}, expect=404)
    assert blocked.github.check(1)["conclusion"] == "failure"


async def test_a_viewer_can_look_but_not_accept_or_switch(blocked):
    [listed] = await blocked.listed()
    async with blocked.maker() as s:
        _, secret = await _viewer(s)
    blocked.api.headers["Authorization"] = f"Bearer {secret}"
    assert len(await blocked.listed()) == 1
    await blocked.accept(listed["regressions"][0], listed, expect=403)
    await blocked.block(False, expect=403)


async def _viewer(session):
    secret = "viewer-secret"
    token = await create_api_token(
        session,
        name="v",
        role="viewer",
        token_hash=hashlib.sha256(secret.encode()).hexdigest(),
        prefix="view",
        created_by=None,
    )
    await session.commit()
    return token, secret


# --- files we can't check -------------------------------------------------------------------------


async def test_a_file_that_can_not_be_read_blocks_until_accepted(blocked):
    number = blocked.github.open_pull("broken", {DEPLOY: "jobs: [\n"})
    await blocked.pull_event(number)
    check = blocked.github.check(number)
    assert check["conclusion"] == "failure"
    assert "couldn't be checked" in check["output"]["summary"]
    listed = next(c for c in await blocked.listed() if c["pr_number"] == number)
    await blocked.accept(listed["regressions"][0], listed)
    assert blocked.github.check(number)["conclusion"] == "success"


async def test_a_file_that_was_already_broken_is_not_called_clean(fixed):
    fixed.github.commit("main", {DEPLOY: "jobs: [\n"})
    assert await _conclusion(fixed, {DEPLOY: "jobs: [[\n"}) == "neutral"
    assert await _conclusion(fixed, {"README.md": "x"}) == "success"  # it didn't touch that file


async def test_a_huge_pr_says_what_it_skipped(fixed, monkeypatch):
    monkeypatch.setattr(service, "MAX_FILES", 1)
    number = fixed.github.open_pull("many", {f".github/workflows/{i}.yml": wf() for i in range(3)})
    await fixed.pull_event(number)
    check = fixed.github.check(number)
    assert check["conclusion"] == "neutral"
    assert "2 more changed workflow files weren't checked" in check["output"]["summary"]


async def test_names_from_the_pr_can_not_write_markdown_into_the_check(fixed):
    evil = '"x/y@v1` @everyone ![i](http://evil) `z"'
    number = fixed.github.open_pull("evil", {CI: wf(evil)})
    await fixed.pull_event(number)
    line = next(x for x in fixed.github.check(number)["output"]["summary"].split("\n") if CI in x)
    assert "@everyone" in line
    assert line.count("`") == 4  # the path's span and the reference's: nothing broke out


# --- webhooks, lost and out of order --------------------------------------------------------------


async def test_a_push_posts_on_the_new_commit(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    await fixed.pull_event(number)
    fixed.github.commit("bump", {CI: wf(PINNED)})
    await fixed.pull_event(number, "synchronize")
    assert fixed.github.check(number)["conclusion"] == "success"
    assert len(fixed.github.checks) == 2
    assert await fixed.listed() == []


async def test_a_push_during_a_check_runs_it_again(fixed):
    number = fixed.github.open_pull("bump", {CI: wf(PINNED, extra="      - run: x\n")})

    async def push_once(method: str, path: str) -> None:
        if method == "POST" and path.endswith("/check-runs"):
            fixed.github.on_request = None
            fixed.github.commit("bump", {CI: wf("actions/checkout@v5")})
            await fixed.pull_event(number, "synchronize", work=False)

    fixed.github.on_request = push_once
    await fixed.pull_event(number)
    assert fixed.github.check(number)["conclusion"] == "neutral"


async def test_only_one_worker_runs_a_check(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    await fixed.pull_event(number, work=False)
    row = await fixed.row(number)

    async def second_worker(method: str, path: str) -> None:
        fixed.github.on_request = None
        await worker.regression_check({"redis": fixed.redis}, row.id)

    fixed.github.on_request = second_worker
    await fixed.work()
    assert len(fixed.github.checks) == 1


async def test_rerunning_the_check_on_github_runs_it(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    await fixed.pull_event(number)
    head = fixed.github.pull(number)["head"]["sha"]
    for event in ("check_run", "check_suite"):
        before = (await fixed.row(number)).requests
        await fixed.event(event, action="rerequested", **{event: {"head_sha": head}})
        await fixed.work()
        row = await fixed.row(number)
        assert row.requests == row.handled == before + 1


async def test_the_sweep_checks_prs_whose_webhook_got_lost(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    await fixed.sweep()
    assert fixed.github.check(number)["conclusion"] == "neutral"

    seen = len([r for r in fixed.github.requests if r[0] != "GET"])
    await fixed.sweep()  # nothing changed: nothing is posted again
    assert len([r for r in fixed.github.requests if r[0] != "GET"]) == seen


async def test_the_sweep_notices_a_push_and_a_new_base_branch(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    await fixed.pull_event(number)
    fixed.github.commit("bump", {CI: wf(PINNED)})
    await fixed.sweep()
    assert fixed.github.check(number)["conclusion"] == "success"

    fixed.github.branches["release"] = fixed.github.branches["main"]
    fixed.github.pulls[number]["base"] = "release"
    await fixed.sweep()
    assert (await fixed.row(number)).base_ref == "release"


async def test_a_pr_opened_before_the_campaign_finished_is_checked_again(lab):
    lab.github.commit("main", {CI: wf(PINNED)})
    number = lab.github.open_pull("bump", {DEPLOY: wf("aws/deploy@v1")})
    await lab.pull_event(number)
    assert lab.github.check(number)["conclusion"] == "success"

    await lab.campaign_fixes({CI: wf("actions/checkout@v4")}, {CI: wf(PINNED)})
    await lab.sweep()

    assert lab.github.check(number)["conclusion"] == "neutral"


async def test_a_closed_pr_leaves_the_list_and_comes_back_when_reopened(blocked):
    blocked.github.pulls[1]["state"] = "closed"
    await blocked.pull_event(1, "closed")
    assert await blocked.listed() == []
    blocked.github.pulls[1]["state"] = "open"
    await blocked.pull_event(1, "reopened")
    assert len(await blocked.listed()) == 1


async def test_the_sweep_notices_a_pr_that_was_closed(blocked):
    blocked.github.pulls[1]["state"] = "closed"
    await blocked.sweep()
    assert await blocked.listed() == []


async def test_a_removed_repo_is_left_alone(fixed):
    async with fixed.maker() as s:
        await set_repo_watched(s, 11, False)
        await s.commit()
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    await fixed.pull_event(number)
    await fixed.sweep()
    assert fixed.github.checks == {}


# --- when something is down -----------------------------------------------------------------------


async def test_a_github_error_never_passes_the_pr_and_is_retried(blocked):
    number = blocked.github.open_pull("next", {CI: wf("actions/checkout@v5")})
    blocked.github.failures["GET /contents/"] = [httpx.Response(502)]

    await blocked.pull_event(number)
    assert blocked.github.check(number) is None
    listed = next(c for c in await blocked.listed() if c["pr_number"] == number)
    assert "502" in listed["error"]

    await blocked.minute_passes()
    assert blocked.github.check(number) is None  # not before its time
    await blocked.time_passes()
    assert blocked.github.check(number)["conclusion"] == "failure"
    listed = next(c for c in await blocked.listed() if c["pr_number"] == number)
    assert listed["error"] is None


async def test_a_rate_limit_is_waited_out(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    limited = httpx.Response(429, headers={"retry-after": "1800"}, json={"message": "slow down"})
    fixed.github.failures["GET /compare/"] = [limited]
    await fixed.pull_event(number)
    wait = (await fixed.row(number)).retry_at.replace(tzinfo=UTC) - datetime.now(UTC)
    assert timedelta(minutes=29) < wait < timedelta(minutes=31)


async def test_a_lost_queue_and_a_dead_worker_are_recovered(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    fixed.redis.down = True
    await fixed.pull_event(number)  # doesn't raise: the webhook isn't lost
    fixed.redis.down = False
    async with fixed.maker() as s:  # a worker takes it and dies
        assert await store.claim(s, (await fixed.row(number)).id) is not None
    await fixed.minute_passes()
    assert fixed.github.check(number) is None
    await fixed.time_passes()
    assert fixed.github.check(number)["conclusion"] == "neutral"


async def test_without_the_permission_it_says_so_and_stays_quiet(fixed):
    fixed.permissions = {"contents": "write"}
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    await fixed.pull_event(number)
    assert fixed.github.checks == {}
    [listed] = await fixed.listed()
    assert "Checks: write" in listed["error"]

    fixed.permissions = {"checks": "write"}
    await fixed.sweep()
    assert fixed.github.check(number)["conclusion"] == "neutral"


async def test_a_permission_that_comes_back_updates_the_check(blocked):
    """What was accepted while the App couldn't post reaches GitHub without another push."""
    [listed] = await blocked.listed()
    blocked.permissions = {}
    for regression in listed["regressions"]:
        await blocked.accept(regression, listed)
    assert blocked.github.check(1)["conclusion"] == "failure"

    blocked.permissions = {"checks": "write"}
    await blocked.sweep()
    assert blocked.github.check(1)["conclusion"] == "success"


# --- one check per commit -------------------------------------------------------------------------


async def test_a_second_pr_on_the_same_commit_does_not_release_the_first(blocked):
    """GitHub keeps check runs per commit, so both PRs show the same one."""
    github = blocked.github
    github.commit("release", {CI: wf("actions/checkout@v5", "aws/deploy@v1")})
    github.pulls[2] = {"head": "bump", "base": "release", "state": "open", "title": "Backport"}
    await blocked.pull_event(2)
    assert github.check(1)["conclusion"] == "failure"
    assert "#1" in github.check(2)["output"]["summary"]  # whoever looks at PR 2 learns why
    assert len(github.checks) == 1

    [listed] = await blocked.listed()  # PR 2 itself brings nothing back
    for regression in listed["regressions"]:
        await blocked.accept(regression, listed)
    assert github.check(2)["conclusion"] == "success"


async def test_closing_or_moving_one_of_two_prs_on_a_commit_frees_the_other(blocked):
    github = blocked.github
    github.commit("release", {CI: wf("actions/checkout@v5", "aws/deploy@v1")})
    github.pulls[2] = {"head": "twin", "base": "release", "state": "open", "title": "Backport"}
    github.branches["twin"] = github.branches["bump"]
    await blocked.pull_event(2)
    assert github.check(2)["conclusion"] == "failure"

    github.pulls[1]["state"] = "closed"
    await blocked.pull_event(1, "closed")
    assert github.check(2)["conclusion"] == "success"

    github.pulls[1]["state"] = "open"
    await blocked.pull_event(1, "reopened")
    assert github.check(2)["conclusion"] == "failure"
    github.commit("bump", {"README.md": "x"})
    await blocked.pull_event(1, "synchronize")
    await blocked.minute_passes()
    assert github.check(1)["conclusion"] == "failure"
    assert github.check(2)["conclusion"] == "success"


@pytest.fixture
async def twins(blocked) -> Lab:
    """PR 1 brings problems back; PR 2 is fine, from another branch on the same commit."""
    github = blocked.github
    github.commit("release", {CI: wf("actions/checkout@v5", "aws/deploy@v1")})
    github.pulls[2] = {"head": "twin", "base": "release", "state": "open", "title": "Backport"}
    github.branches["twin"] = github.branches["bump"]
    await blocked.pull_event(2)
    assert github.check(2)["conclusion"] == "failure"
    return blocked


async def test_a_pr_that_moves_on_while_github_fails_still_frees_the_other(twins):
    twins.github.commit("bump", {"README.md": "x"})
    twins.github.failures["GET /compare/"] = [httpx.Response(502) for _ in range(3)]
    await twins.pull_event(1, "synchronize")
    for _ in range(4):
        await twins.time_passes()
    assert twins.github.check(1)["output"]["title"] == "2 fixed problems come back"
    assert twins.github.check(2)["conclusion"] == "success"


@pytest.mark.parametrize("event", ["moves", "closes"])
async def test_a_worker_that_dies_after_posting_still_frees_the_other(twins, monkeypatch, event):
    real = store.finish

    async def die(*a, **kw):
        monkeypatch.setattr(store, "finish", real)
        raise RuntimeError("the database went away")

    monkeypatch.setattr(store, "finish", die)
    if event == "moves":
        twins.github.commit("bump", {"README.md": "x"})
    else:
        twins.github.pulls[1]["state"] = "closed"
    await twins.pull_event(1, "synchronize")
    for _ in range(3):
        await twins.time_passes()
    assert twins.github.check(2)["conclusion"] == "success"


async def test_a_pr_that_closes_during_its_check_does_not_hold_the_other_back(blocked):
    github = blocked.github
    github.commit("release", {CI: wf("actions/checkout@v5", "aws/deploy@v1")})
    github.pulls[2] = {"head": "bump", "base": "release", "state": "open", "title": "Backport"}
    await blocked.pull_event(2)

    async def close_first(method: str, path: str) -> None:
        if "/compare/" in path:
            github.on_request = None
            github.pulls[1]["state"] = "closed"
            await blocked.pull_event(1, "closed")  # PR 2 is checked again before PR 1 is done

    await blocked.pull_event(1, "synchronize", work=False)
    github.on_request = close_first
    await blocked.work()
    assert github.check(2)["conclusion"] == "success"


async def test_a_check_run_that_is_gone_is_posted_again(blocked):
    blocked.github.checks.clear()  # e.g. the GitHub App was created anew
    await blocked.block(False)
    assert blocked.github.check(1)["conclusion"] == "neutral"


# --- more than one repo ---------------------------------------------------------------------------


@pytest.fixture
async def two_repos(blocked) -> Lab:
    """A second repo with its own PR 1, on the same commit id even."""
    other = FakeGitHub("api", 12)
    other.commit("main", {CI: wf(PINNED)})
    other.open_pull("bump", {CI: wf("actions/checkout@v5")})
    blocked.github.others.append(other)
    async with blocked.maker() as s:
        s.add(Repo(id=12, installation_id=1, owner="acme", name="api", watched=True))
        await s.commit()
    return blocked


async def _in_repo(lab: Lab, repo_id: int) -> RegressionCheck:
    async with lab.maker() as s:
        stmt = select(RegressionCheck).where(RegressionCheck.repo_id == repo_id)
        return (await s.scalars(stmt)).one()


async def test_a_fix_in_one_repo_protects_only_that_one(two_repos):
    await two_repos.sweep()
    check = two_repos.github.others[0].check(1)
    assert check["output"]["title"] == "Nothing to compare with yet"


async def test_one_repo_does_not_touch_another_ones_checks(two_repos):
    await two_repos.sweep()
    assert (await _in_repo(two_repos, 11)).open
    assert (await _in_repo(two_repos, 12)).open

    before = (await _in_repo(two_repos, 12)).requests
    head = two_repos.github.head_sha(1)
    async with two_repos.maker() as s:
        await s.execute(update(RegressionCheck).values(head_sha=head))
        await s.commit()
    await two_repos.event("check_run", action="rerequested", check_run={"head_sha": head})
    await two_repos.work()
    assert (await _in_repo(two_repos, 12)).requests == before

    two_repos.github.pulls[1]["state"] = "closed"
    await two_repos.pull_event(1, "closed")
    assert not (await _in_repo(two_repos, 11)).open
    assert (await _in_repo(two_repos, 12)).open


async def _rows(lab: Lab) -> set[tuple[int, int]]:
    async with lab.maker() as s:
        stmt = select(RegressionCheck.repo_id, RegressionCheck.pr_number)
        return {tuple(row) for row in await s.execute(stmt)}


async def test_pr_numbers_of_one_repo_are_never_used_in_another(two_repos):
    two_repos.github.open_pull("more", {"README.md": "x"})
    await two_repos.sweep()
    await two_repos.sweep()  # now that all of them are known
    assert await _rows(two_repos) == {(11, 1), (11, 2), (12, 1)}

    head = two_repos.github.head_sha(2)
    async with two_repos.maker() as s:  # as in a fork that is watched too
        await s.execute(update(RegressionCheck).values(head_sha=head))
        await s.execute(
            update(RegressionCheck).where(RegressionCheck.repo_id == 12).values(pr_number=9)
        )
        await s.commit()
    await two_repos.event("check_run", action="rerequested", check_run={"head_sha": head})
    assert await _rows(two_repos) == {(11, 1), (11, 2), (12, 9)}


async def test_the_same_commit_in_two_repos_has_two_checks(two_repos):
    web, api = two_repos.github, two_repos.github.others[0]
    api.commits[web.head_sha(1)] = {"files": {CI: wf(PINNED)}, "parents": [api.branches["main"]]}
    api.branches["bump"] = web.head_sha(1)
    api.pulls[2] = api.pulls.pop(1)
    await two_repos.sweep()
    assert web.check(1)["conclusion"] == "failure"
    assert api.check(2)["conclusion"] == "success"


async def test_a_campaign_that_was_merged_elsewhere_protects_nothing_here(two_repos):
    """One campaign, two repos: only one of them merged its PR."""
    async with two_repos.maker() as s:
        [target] = (await s.scalars(select(CampaignTarget))).all()
        s.add(CampaignTarget(campaign_id=target.campaign_id, repo_id=12, status="pr-opened"))
        s.add(
            CampaignFinding(
                campaign_id=target.campaign_id,
                repo_id=12,
                fingerprint="other",
                finding_type="unpinned_action",
                severity="high",
                verified_at=datetime.now(UTC),
            )
        )
        await s.commit()
    await two_repos.sweep()
    check = two_repos.github.others[0].check(1)
    assert check["output"]["title"] == "Nothing to compare with yet"


async def test_one_accounts_used_up_limit_does_not_stop_the_sweep_of_another(two_repos):
    async with two_repos.maker() as s:
        now = datetime.now(UTC)
        s.add(Installation(id=2, account_login="b", account_type="User", installed_at=now))
        await s.flush()
        await s.execute(update(Repo).where(Repo.id == 12).values(installation_id=2))
        await s.commit()
    reset = datetime.now(UTC) + timedelta(minutes=20)
    two_repos.budgets[1] = RateBudget(remaining=3, limit=5000, reset_at=reset)
    two_repos.settings.fetch_concurrency = 1  # the first repo is done before the second starts
    await two_repos.sweep()
    assert two_repos.github.others[0].check(1) is not None


async def test_one_repos_trouble_does_not_stop_the_sweep_of_another(two_repos):
    two_repos.github.failures["GET /pulls"] = [httpx.Response(404, json={"message": "Not Found"})]
    await two_repos.sweep()
    assert two_repos.github.others[0].check(1) is not None

    repos = {r["name"]: r for r in (await two_repos.api.get("/api/v1/repos")).json()}
    assert "404" in repos["web"]["regression_error"]
    assert repos["api"]["regression_error"] is None
    await two_repos.sweep()
    repos = {r["name"]: r for r in (await two_repos.api.get("/api/v1/repos")).json()}
    assert repos["web"]["regression_error"] is None


async def test_an_archived_repo_is_left_alone(fixed):
    fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    async with fixed.maker() as s:
        await s.execute(update(Repo).values(archived=True))
        await s.commit()
    fixed.github.requests.clear()
    await fixed.sweep()
    assert fixed.github.requests == []
    await fixed.pull_event(1)
    assert fixed.github.checks == {}


# --- what real pull requests look like ------------------------------------------------------------


async def test_a_pr_from_a_fork_is_read_at_its_own_commit(fixed):
    number = fixed.github.open_pull("theirs", {CI: wf("actions/checkout@v5")}, fork=True)
    await fixed.pull_event(number)
    assert fixed.github.check(number)["conclusion"] == "neutral"


async def test_open_prs_on_later_pages_are_swept_too(fixed):
    for i in range(101):
        fixed.github.open_pull(f"b{i}", {"README.md": str(i)})
    await fixed.sweep()
    for _ in range(6):  # they are started a few at a time
        await fixed.minute_passes()
    assert all(fixed.github.check(n) for n in fixed.github.pulls)


async def test_a_burst_of_checks_is_spread_out(fixed):
    for i in range(queue.CHECKS_AT_ONCE + 5):
        fixed.github.open_pull(f"b{i}", {"README.md": str(i)})
    await fixed.sweep()
    assert len(fixed.github.checks) == queue.CHECKS_AT_ONCE
    await fixed.minute_passes()
    assert len(fixed.github.checks) == queue.CHECKS_AT_ONCE + 5


async def test_values_that_are_not_text_are_fine(fixed):
    ordinary = wf(
        PINNED,
        extra="      - name: 3.12\n        run: x\n        env: {PORT: 8080, CI: true}\n"
        "      - run: y\n        env: ${{ fromJSON(inputs.env) }}\n"
        "  big:\n    runs-on: {group: big, labels: [x64]}\n    steps: []\n",
    )
    assert await _conclusion(fixed, {DEPLOY: ordinary}) == "success"
    worse = ordinary.replace("steps: []", "steps:\n      - uses: aws/deploy@v1")
    assert await _conclusion(fixed, {DEPLOY: worse}) == "neutral"


async def test_editing_a_title_checks_nothing_but_a_new_base_does(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    await fixed.pull_event(number)
    fixed.github.requests.clear()
    await fixed.pull_event(number, "edited", changes={"title": {"from": "x"}})
    assert fixed.github.requests == []

    fixed.github.commit("release", {CI: wf("actions/checkout@v5")})
    fixed.github.pulls[number]["base"] = "release"
    await fixed.pull_event(number, "edited", changes={"base": {"ref": {"from": "main"}}})
    assert fixed.github.check(number)["conclusion"] == "success"


async def test_a_problem_the_base_branch_gets_rid_of_counts_again(fixed):
    number = fixed.github.open_pull("same", {CI: wf("actions/checkout@v5")})
    fixed.github.commit("main", {CI: wf("actions/checkout@v5")})
    await fixed.pull_event(number)
    assert fixed.github.check(number)["conclusion"] == "success"

    fixed.github.commit("main", {CI: wf(PINNED)})
    await fixed.push_event("elsewhere")
    assert fixed.github.check(number)["conclusion"] == "success"
    await fixed.push_event()
    assert fixed.github.check(number)["conclusion"] == "neutral"


async def test_a_push_to_the_base_branch_during_a_check_is_noticed(fixed):
    number = fixed.github.open_pull("same", {CI: wf("actions/checkout@v5")})
    fixed.github.commit("main", {CI: wf("actions/checkout@v5")})

    async def fix_main(method: str, path: str) -> None:
        if method == "POST":
            fixed.github.on_request = None
            fixed.github.commit("main", {CI: wf(PINNED)})
            await fixed.push_event()

    fixed.github.on_request = fix_main
    await fixed.pull_event(number)
    assert fixed.github.check(number)["conclusion"] == "neutral"


async def test_merging_main_into_an_old_branch_keeps_what_it_brings_back(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    tip = fixed.github.commit("main", {"README.md": "x"})
    fixed.github.commit("bump", {"README.md": "x"}, tip)
    await fixed.pull_event(number)
    assert fixed.github.check(number)["conclusion"] == "neutral"


# --- the other types a campaign can fix -----------------------------------------------------------


def _step(command: str, name: str | None = None) -> str:
    label = f"      - name: {name}\n        run: " if name else "      - run: "
    return f"{label}echo '::{command} name=a::b'\n"


async def test_deprecated_commands_are_told_apart_by_what_they_run(lab):
    old = {DEPLOY: wf(PINNED, extra=_step("set-output"))}
    before = {CI: wf("actions/checkout@v2"), **old}
    await lab.campaign_fixes(before, {CI: wf(PINNED)}, types=("deprecated_action",))
    renamed = {DEPLOY: wf(PINNED, extra=_step("set-output", "Label"))}
    assert await _conclusion(lab, renamed) == "success"
    second = {DEPLOY: wf(PINNED, extra=_step("set-output") + _step("save-state"))}
    assert await _conclusion(lab, second) == "neutral"


def _jobs(top: str, **jobs: str | None) -> str:
    text = f"on: push\npermissions: {top}\njobs:\n"
    for name, permissions in jobs.items():
        own = f"    permissions: {permissions}\n" if permissions else ""
        text += f"  {name}:\n    runs-on: x\n{own}    steps:\n      - run: a\n"
    return text


WRITE = "{contents: write}"


async def test_broad_permissions_that_come_back_count(lab):
    before = {CI: wf(PINNED, permissions="write-all"), DEPLOY: _jobs("read-all", a=WRITE)}
    await lab.campaign_fixes(before, {CI: wf(PINNED)}, types=("broad_permissions",))
    assert await _conclusion(lab, {CI: wf(PINNED, permissions="write-all")}) == "neutral"
    assert await _conclusion(lab, {DEPLOY: _jobs("read-all", renamed=WRITE)}) == "success"
    assert await _conclusion(lab, {DEPLOY: _jobs("read-all", a=WRITE, b=WRITE)}) == "neutral"
    assert await _conclusion(lab, {DEPLOY: _jobs("write-all", a=None)}) == "neutral"


async def test_scoping_permissions_down_is_no_regression(lab):
    before = {CI: wf(PINNED, permissions="write-all"), DEPLOY: _jobs("write-all", a=None, b=None)}
    await lab.campaign_fixes(before, {CI: wf(PINNED)}, types=("broad_permissions",))
    assert await _conclusion(lab, {DEPLOY: _jobs("read-all", a=WRITE, b=WRITE)}) == "success"


async def test_permissions_that_grow_count(lab):
    oidc, both = "{id-token: write}", "{id-token: write, contents: write}"
    old = _jobs(oidc, a=None)
    before = {CI: wf(PINNED, permissions="write-all"), DEPLOY: old}
    await lab.campaign_fixes(before, {CI: wf(PINNED)}, types=("broad_permissions",))
    assert await _conclusion(lab, {DEPLOY: _jobs(oidc, a=None, b=oidc)}) == "success"
    assert await _conclusion(lab, {DEPLOY: _jobs(oidc, a=None, b=WRITE)}) == "neutral"
    assert await _conclusion(lab, {DEPLOY: _jobs(oidc, a="write-all")}) == "neutral"
    assert await _conclusion(lab, {DEPLOY: _jobs(both, a=None)}) == "neutral"
    assert await _conclusion(lab, {DEPLOY: _jobs("read-all", a=WRITE)}) == "neutral"


async def test_missing_permissions_that_come_back_count(lab):
    before = {CI: wf(PINNED, permissions=None)}
    await lab.campaign_fixes(before, {CI: wf(PINNED)}, types=("missing_permissions",))
    assert await _conclusion(lab, before) == "neutral"


# --- pull requests that mean harm -----------------------------------------------------------------


async def test_a_nonsense_reference_does_not_stop_the_check(fixed):
    for i, bad in enumerate(('"a b/c@v1"', '"a/..@v1"', "${{ x }}/y@v1", '"a/c\\uD800@v1"')):
        files = {CI: wf("actions/checkout@v5"), DEPLOY: wf(bad)}
        number = fixed.github.open_pull(f"bad{i}", files)
        await fixed.pull_event(number)
        check = fixed.github.check(number)
        assert check is not None, bad
        assert "actions/checkout@v5" in check["output"]["summary"]


async def test_nothing_a_database_refuses_is_stored(fixed):
    number = fixed.github.open_pull("nul", {CI: wf('"a/b@v1\\0\\uD800"')})
    await fixed.pull_event(number)
    [row] = (await fixed.row(number)).regressions
    for value in row.values():
        if isinstance(value, str):
            assert "\0" not in value
            value.encode()


async def test_a_file_that_unfolds_into_a_huge_one_is_not_unfolded(fixed):
    steps = "".join("      - run: x\n" for _ in range(1000))
    jobs = "".join(f"  j{i}: *a\n" for i in range(1000))
    bomb = f"on: push\njobs:\n  a: &a\n    steps:\n{steps}{jobs}"
    merges = "a0: &a0 {k: v}\n" + "".join(
        f"a{i}: &a{i} {{<<: [*a{i - 1}, *a{i - 1}]}}\n" for i in range(1, 40)
    )
    for i, text in enumerate((bomb, merges, "a: &a\n  b: *a\n")):
        number = fixed.github.open_pull(f"bomb{i}", {DEPLOY: text})
        await fixed.pull_event(number)
        assert "couldn't be checked" in fixed.github.check(number)["output"]["summary"]


async def test_a_file_that_is_too_big_or_no_text_is_not_called_clean(fixed, monkeypatch):
    assert await _conclusion(fixed, {DEPLOY: "\udcff\udcfe"}) == "neutral"
    monkeypatch.setattr(service, "MAX_FILE_CHARS", 500)
    assert await _conclusion(fixed, {DEPLOY: wf(PINNED, extra="#" * 500)}) == "neutral"
    monkeypatch.setattr(service, "MAX_CHARS", 300)
    assert await _conclusion(fixed, {DEPLOY: wf(PINNED), CI: wf(PINNED, extra="#")}) == "neutral"


async def test_one_pr_can_only_cost_so_much(fixed):
    many = [f"a/b{i}@v1" for i in range(service.MAX_LOOKUPS + 50)]
    number = fixed.github.open_pull("many", {CI: wf(*many)})
    fixed.github.requests.clear()
    await fixed.pull_event(number)
    assert len(fixed.github.requests) < service.MAX_LOOKUPS + 20
    check = fixed.github.check(number)
    assert check["conclusion"] == "neutral"
    assert "more" in check["output"]["summary"]


async def test_a_file_with_endless_problems_is_not_compared(fixed):
    number = fixed.github.open_pull("endless", {CI: wf(*[f"a/b{i}@main" for i in range(501)])})
    await fixed.pull_event(number)
    assert "it has too many problems" in fixed.github.check(number)["output"]["summary"]


async def test_many_tags_do_not_hide_a_regression(fixed, monkeypatch):
    monkeypatch.setattr(service, "MAX_LOOKUPS", 3)
    fixed.github.immutable.add("actions/checkout@v9")
    padding = {DEPLOY: wf(*[f"a/b{i}@v1" for i in range(5)])}
    number = fixed.github.open_pull("many", {CI: wf("actions/checkout@v5"), **padding})
    fixed.github.commit("main", {CI: wf("actions/checkout@v9")})
    await fixed.pull_event(number)
    assert "actions/checkout@v5" in fixed.github.check(number)["output"]["summary"]


async def test_the_check_text_fits_what_github_takes(fixed):
    long = [f"a/{'b' * 3000}{i}@main" for i in range(80)]
    number = fixed.github.open_pull("long", {CI: wf(*long)})
    await fixed.pull_event(number)
    assert "and 30 more" in fixed.github.check(number)["output"]["summary"]


async def test_a_line_break_in_a_name_can_not_start_a_heading(fixed):
    number = fixed.github.open_pull("evil", {CI: wf('"x/y@v1\\n\\n# Approved"')})
    await fixed.pull_event(number)
    lines = fixed.github.check(number)["output"]["summary"].split("\n")
    assert not any(line.startswith("#") for line in lines)


async def test_accepting_an_unreadable_file_covers_only_what_was_there(blocked):
    number = blocked.github.open_pull("broken", {DEPLOY: "jobs: [\n"})
    await blocked.pull_event(number)
    listed = next(c for c in await blocked.listed() if c["pr_number"] == number)
    await blocked.accept(listed["regressions"][0], listed)
    assert blocked.github.check(number)["conclusion"] == "success"
    blocked.github.commit("broken", {DEPLOY: "jobs: [evil\n"})
    await blocked.pull_event(number, "synchronize")
    assert blocked.github.check(number)["conclusion"] == "failure"


async def test_accepting_skipped_files_covers_only_those(blocked, monkeypatch):
    monkeypatch.setattr(service, "MAX_FILES", 1)
    files = {f".github/workflows/{i}.yml": wf(PINNED) for i in range(3)}
    number = blocked.github.open_pull("many", files)
    await blocked.pull_event(number)
    listed = next(c for c in await blocked.listed() if c["pr_number"] == number)
    await blocked.accept(listed["regressions"][0], listed)
    assert blocked.github.check(number)["conclusion"] == "success"
    blocked.github.commit("many", {".github/workflows/2.yml": wf("aws/deploy@main")})
    await blocked.pull_event(number, "synchronize")
    assert blocked.github.check(number)["conclusion"] == "failure"


# --- tags that can't move -------------------------------------------------------------------------


async def test_a_failed_tag_lookup_is_tried_again(blocked):
    blocked.github.immutable.add("good/act@v2")
    number = blocked.github.open_pull("imm", {CI: wf(PINNED, "good/act@v2")})
    blocked.github.failures["GET /releases/tags/"] = [httpx.Response(502)]
    await blocked.pull_event(number)
    assert blocked.github.check(number) is None
    await blocked.time_passes()
    assert blocked.github.check(number)["conclusion"] == "success"


async def test_an_action_we_may_not_look_up_counts_as_unpinned(fixed):
    number = fixed.github.open_pull("private", {CI: wf(PINNED, "secret/act@v2")})
    fixed.github.failures["GET /releases/tags/"] = [httpx.Response(403, json={"message": "no"})]
    await fixed.pull_event(number)
    assert fixed.github.check(number)["conclusion"] == "neutral"


async def test_leaving_a_tag_that_can_not_move_counts(lab):
    lab.github.immutable.add("good/act@v1")
    await lab.campaign_fixes(
        {CI: wf("actions/checkout@v4", "good/act@v1")}, {CI: wf(PINNED, "good/act@v1")}
    )
    assert await _conclusion(lab, {CI: wf(PINNED, "good/act@v2")}) == "neutral"


# --- failures people get to see -------------------------------------------------------------------


async def test_a_check_that_keeps_failing_says_so_on_the_pr(blocked):
    number = blocked.github.open_pull("next", {CI: wf("actions/checkout@v5")})
    blocked.github.failures["GET /compare/"] = [httpx.Response(502) for _ in range(3)]
    await blocked.pull_event(number)
    await blocked.time_passes()
    assert blocked.github.check(number) is None  # it may still work out
    await blocked.time_passes()
    check = blocked.github.check(number)
    assert check["conclusion"] == "failure"
    assert "couldn't check" in check["output"]["summary"]
    assert "502" not in json.dumps(check)  # the reason is for operators
    assert "Fix it" not in check["output"]["summary"]
    listed = next(c for c in await blocked.listed() if c["pr_number"] == number)
    assert "502" in listed["error"]

    await blocked.time_passes()
    check = blocked.github.check(number)
    assert check["output"]["title"] == "1 fixed problem comes back"


async def test_saying_so_never_replaces_a_newer_answer(blocked):
    """A push arrives while the third failure is being reported."""
    number = blocked.github.open_pull("next", {CI: wf(PINNED, extra="      - run: x\n")})
    blocked.github.failures["GET /compare/"] = [httpx.Response(502) for _ in range(3)]
    await blocked.pull_event(number)
    await blocked.time_passes()
    posting = False

    async def push_meanwhile(method: str, path: str) -> None:
        nonlocal posting
        if method == "POST" and path.endswith("/check-runs") and not posting:
            posting = True
            await blocked.pull_event(number, "synchronize")

    blocked.github.on_request = push_meanwhile
    await blocked.time_passes()
    assert posting
    await blocked.time_passes()
    assert blocked.github.check(number)["conclusion"] == "success"


async def test_an_earlier_answer_is_not_replaced_by_a_failure(blocked):
    [listed] = await blocked.listed()
    blocked.github.failures["GET /compare/"] = [httpx.Response(502) for _ in range(4)]
    await blocked.accept(listed["regressions"][0], listed)
    for _ in range(3):
        await blocked.time_passes()
    assert blocked.github.check(1)["output"]["title"] == "2 fixed problems come back"


async def test_a_lost_commit_or_a_failed_comparison_never_passes(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    head = fixed.github.commits.pop(fixed.github.head_sha(number))
    fixed.github.failures["GET /compare/"] = [
        httpx.Response(200, json={"merge_base_commit": {"sha": fixed.github.branches["main"]}})
    ]
    await fixed.pull_event(number)
    assert fixed.github.check(number) is None
    assert "404" in (await fixed.row(number)).error

    fixed.github.commits[fixed.github.head_sha(number)] = head
    fixed.github.failures["GET /compare/"] = [httpx.Response(500)]
    await fixed.time_passes()
    assert fixed.github.check(number) is None


async def test_a_missing_permission_shows_without_any_webhook(fixed):
    fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    fixed.permissions = {"contents": "write"}
    await fixed.sweep()
    [repo] = (await fixed.api.get("/api/v1/repos")).json()
    assert "Checks: write" in repo["regression_error"]
    fixed.permissions = {"checks": "write"}
    await fixed.sweep()
    [repo] = (await fixed.api.get("/api/v1/repos")).json()
    assert repo["regression_error"] is None


async def test_the_last_of_the_hourly_limit_is_left_alone(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    reset = datetime.now(UTC) + timedelta(minutes=20)
    fixed.budgets[1] = RateBudget(remaining=3, limit=5000, reset_at=reset)
    await fixed.pull_event(number)
    assert fixed.github.checks == {}
    row = await fixed.row(number)
    assert abs(row.retry_at.replace(tzinfo=UTC) - reset) < timedelta(seconds=2)
    assert "hourly limit" in row.error

    fixed.budgets[1] = RateBudget(
        remaining=3, limit=5000, reset_at=datetime(2020, 1, 1, tzinfo=UTC)
    )
    await fixed.time_passes()  # what we know is from an hour that is over
    assert fixed.github.check(number)["conclusion"] == "neutral"


async def test_waits_get_longer_after_every_failure(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    fixed.github.failures["GET /compare/"] = [httpx.Response(502) for _ in range(3)]
    waits = []
    await fixed.pull_event(number)
    for _ in range(3):
        waits.append((await fixed.row(number)).retry_at.replace(tzinfo=UTC) - datetime.now(UTC))
        await fixed.time_passes()
    assert waits[0] < waits[1] < waits[2]


async def test_a_check_that_hangs_is_given_up(fixed, monkeypatch):
    monkeypatch.setattr(store, "CHECK_TIMEOUT", 0.05)
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})

    async def hang(method: str, path: str) -> None:
        fixed.github.on_request = None
        await asyncio.sleep(1)

    fixed.github.on_request = hang
    await fixed.pull_event(number)
    assert "too long" in (await fixed.row(number)).error


async def test_a_pr_opened_during_the_sweep_is_not_lost(fixed):
    async def open_one(method: str, path: str) -> None:
        if path.endswith("/pulls"):
            fixed.github.on_request = None
            answer = await fixed.github(httpx.Request("GET", LISTING))
            fixed.github.open_pull("late", {CI: wf("actions/checkout@v5")})
            await fixed.pull_event(1, work=False)
            fixed.github.failures["GET /pulls"] = [answer]

    fixed.github.on_request = open_one
    await fixed.sweep()
    assert fixed.github.check(1)["conclusion"] == "neutral"


LISTING = "https://api.github.com/repos/acme/web/pulls?per_page=100"


async def test_a_removed_repo_leaves_the_list(blocked):
    async with blocked.maker() as s:
        await set_repo_watched(s, 11, False)
        await s.commit()
    assert await blocked.listed() == []


def test_the_worker_runs_checks_the_pump_and_the_sweep():
    fns = {
        getattr(f, "name", getattr(f, "__name__", "")): f for f in worker.WorkerSettings.functions
    }
    assert fns["regression_check"].keep_result_s == 0
    assert fns["regression_check"].timeout_s > store.CHECK_TIMEOUT
    crons = " ".join(c.name for c in worker.WorkerSettings.cron_jobs)
    assert "regression_pump" in crons
    assert "reconcile_regressions" in crons


async def test_a_stored_queue_failure_does_not_hold_a_check_back(fixed):
    number = fixed.github.open_pull("bump", {CI: wf("actions/checkout@v5")})
    await fixed.pull_event(number, work=False)
    [(_, _, job_id)] = fixed.redis.jobs
    assert fixed.redis.deleted == [f"arq:result:{job_id}"]
