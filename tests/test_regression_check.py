"""The regression check, driven the way it runs: webhooks, the worker's jobs and sweeps, the API.

Only the outside world is faked: GitHub (a small stateful one, at the HTTP boundary) and Redis.
"""

from __future__ import annotations

import base64
import hashlib
import json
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
from actionsplane.db.models import CampaignTarget, Installation, Lease, RegressionCheck, Repo
from actionsplane.db.repository import (
    create_api_token,
    create_campaign,
    set_repo_watched,
    snapshot_campaign_findings,
)
from actionsplane.github.client import GitHubClient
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
    """One repo with real history: commits, branches, PRs and check runs."""

    def __init__(self) -> None:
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

    def open_pull(self, head: str, files: dict[str, str | None], *, base: str = "main") -> int:
        self.branches[head] = self.branches[base]
        self.commit(head, files)
        number = len(self.pulls) + 1
        self.pulls[number] = {"head": head, "base": base, "state": "open", "title": f"PR {number}"}
        return number

    def pull(self, number: int) -> dict:
        p = self.pulls[number]
        return {
            "number": number,
            "title": p["title"],
            "state": p["state"],
            "merged_at": None,
            "html_url": f"https://github.test/acme/web/pull/{number}",
            "head": {"ref": p["head"], "sha": self.branches[p["head"]]},
            "base": {"ref": p["base"], "sha": self.branches[p["base"]]},
        }

    def check(self, number: int) -> dict | None:
        """What GitHub shows on the PR: the newest check run on its latest commit."""
        head = self.branches[self.pulls[number]["head"]]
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
        if path == "/repos/acme/web":
            return httpx.Response(200, json={"id": 11})
        if not path.startswith("/repos/acme/web/"):
            return missing
        rest = path.removeprefix("/repos/acme/web/")
        body = json.loads(request.content) if request.content else {}
        if rest == "pulls":
            return httpx.Response(
                200, json=[self.pull(n) for n, p in self.pulls.items() if p["state"] == "open"]
            )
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
        if rest == "check-runs":
            check_id = 900 + len(self.checks)
            self.checks[check_id] = body
            return httpx.Response(201, json={"id": check_id})
        if rest.startswith("check-runs/"):
            self.checks[int(rest.split("/")[1])].update(body)
            return httpx.Response(200, json={"id": int(rest.split("/")[1])})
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
                    "sha": hashlib.sha1(text.encode()).hexdigest(),
                }
                for p, text in files.items()
                if p.startswith(path)
            ]
            return httpx.Response(200, json=listing) if listing else None
        if path not in files:
            return None
        content = base64.b64encode(files[path].encode()).decode()
        return httpx.Response(200, json={"content": content, "sha": "x"})


class FakeRedis:
    """Refuses a job id that is still queued, like arq."""

    def __init__(self) -> None:
        self.jobs: list[tuple] = []
        self.down = False

    async def enqueue_job(self, name, *args, _job_id=None, **kw):
        if self.down:
            raise ConnectionError("redis is down")
        if _job_id is None or all(_job_id != j[2] for j in self.jobs):
            self.jobs.append((name, args, _job_id))


class Lab:
    def __init__(self, maker, github: FakeGitHub, redis: FakeRedis, api) -> None:
        self.maker, self.github, self.redis, self.api = maker, github, redis, api
        self.permissions: dict | None = {"checks": "write"}

    def client(self, http) -> GitHubClient:
        return GitHubClient(
            "tok", client=http, api_url="https://api.github.com", permissions=self.permissions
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

    async def pull_event(self, number: int, action: str = "opened", *, work: bool = True) -> None:
        await self.event(
            "pull_request", action=action, number=number, pull_request=self.github.pull(number)
        )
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

    async def sweep(self) -> None:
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
        return the_lab.client(http)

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


async def test_a_file_that_was_already_broken_does_not_count(fixed):
    fixed.github.commit("main", {DEPLOY: "jobs: [\n"})
    assert await _conclusion(fixed, {DEPLOY: "jobs: [[\n"}) == "success"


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
    await _expire_leases(fixed)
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
    await _expire_leases(fixed)
    await fixed.sweep()
    assert (await fixed.row(number)).base_ref == "release"


async def _expire_leases(lab: Lab) -> None:
    async with lab.maker() as s:
        await s.execute(update(Lease).values(expires_at=datetime(2020, 1, 1, tzinfo=UTC)))
        await s.commit()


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
