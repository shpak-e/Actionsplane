"""Campaign targets follow their PR: the reconcile sweep records a merged or closed PR.

Driven through ``worker.reconcile`` with GitHub faked at the HTTP boundary only.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from actionsplane.config import Settings
from actionsplane.db.base import Base
from actionsplane.db.models import Campaign, CampaignTarget, Installation, Repo
from actionsplane.db.repository import list_targets, set_repo_watched
from actionsplane.github.client import GitHubClient
from actionsplane.sync import worker


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(element, compiler, **kw):
    return "JSON"


class Fleet:
    """One campaign over a watched repo, plus the GitHub it reconciles against."""

    def __init__(self, maker) -> None:
        self._maker = maker
        self.pulls: dict[int, httpx.Response] = {}  # PR number -> GitHub's answer
        self.runs = httpx.Response(200, json={"workflow_runs": []})
        self.requested: list[str] = []

    def github(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requested.append(path)
        if path == "/repos/acme/api/actions/runs":
            return self.runs
        prefix = "/repos/acme/api/pulls/"
        if path.startswith(prefix):
            return self.pulls[int(path.removeprefix(prefix))]
        return httpx.Response(404, json={})

    async def add_target(self, *, status: str, pr_number: int | None) -> None:
        async with self._maker() as s:
            s.add(CampaignTarget(campaign_id=1, repo_id=10, status=status, pr_number=pr_number))
            await s.commit()

    async def unwatch_repo(self) -> None:
        async with self._maker() as s:
            await set_repo_watched(s, 10, False)
            await s.commit()

    def polled_prs(self) -> list[int]:
        return [int(p.rsplit("/", 1)[1]) for p in self.requested if "/pulls/" in p]

    async def statuses(self) -> dict[int | None, str]:
        """Target status keyed by PR number."""
        async with self._maker() as s:
            return {t.pr_number: t.status for t in await list_targets(s, campaign_id=1)}


def _pull(*, state: str, merged: bool) -> httpx.Response:
    return httpx.Response(200, json={"number": 1, "state": state, "merged": merged})


@pytest.fixture
async def fleet(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fleet.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime.now(UTC)
    async with maker() as s:
        s.add(Installation(id=1, account_login="acme", account_type="User", installed_at=now))
        s.add(Repo(id=10, installation_id=1, owner="acme", name="api", watched=True))
        s.add(Campaign(id=1, name="pin", operation="pin-shas", created_at=now, status="applied"))
        await s.commit()

    f = Fleet(maker)
    async with httpx.AsyncClient(transport=httpx.MockTransport(f.github)) as http:

        async def _client(installation_id, **kw):
            return GitHubClient("tok", client=http, api_url="https://api.github.com")

        # One request at a time, so the rate-budget tests see a fixed order.
        settings = Settings(
            github_app_id="1", github_app_private_key_path="key.pem", fetch_concurrency=1
        )
        monkeypatch.setattr(worker, "get_settings", lambda: settings)
        monkeypatch.setattr(worker, "app_jwt", lambda: "jwt")
        monkeypatch.setattr(worker, "client_for_installation", _client)
        monkeypatch.setattr(worker, "get_sessionmaker", lambda: maker)
        yield f
    await engine.dispose()


async def test_merged_pr_marks_its_target_merged(fleet):
    await fleet.add_target(status="pr-opened", pr_number=1)
    fleet.pulls[1] = _pull(state="closed", merged=True)

    await worker.reconcile({})

    assert await fleet.statuses() == {1: "pr-merged"}


async def test_pr_closed_without_merging_marks_its_target_closed(fleet):
    await fleet.add_target(status="pr-opened", pr_number=1)
    fleet.pulls[1] = _pull(state="closed", merged=False)

    await worker.reconcile({})

    assert await fleet.statuses() == {1: "pr-closed"}


async def test_open_pr_leaves_its_target_alone(fleet):
    await fleet.add_target(status="pr-opened", pr_number=1)
    fleet.pulls[1] = _pull(state="open", merged=False)

    await worker.reconcile({})

    assert fleet.polled_prs() == [1]
    assert await fleet.statuses() == {1: "pr-opened"}


@pytest.mark.parametrize(
    ("merged", "state", "expected"),
    [(False, "open", "pr-opened"), (True, "closed", "pr-merged")],
)
async def test_reopened_pr_is_picked_up_again(fleet, merged, state, expected):
    await fleet.add_target(status="pr-closed", pr_number=1)
    fleet.pulls[1] = _pull(state=state, merged=merged)

    await worker.reconcile({})

    assert await fleet.statuses() == {1: expected}


async def test_merged_prs_and_targets_without_a_pr_are_not_polled(fleet):
    await fleet.add_target(status="pr-merged", pr_number=1)
    await fleet.add_target(status="dry-run-ok", pr_number=None)
    await fleet.add_target(status="pr-opened", pr_number=3)
    fleet.pulls[3] = _pull(state="open", merged=False)

    await worker.reconcile({})

    assert fleet.polled_prs() == [3]


async def test_prs_in_a_repo_removed_from_the_fleet_are_not_polled(fleet):
    await fleet.add_target(status="pr-opened", pr_number=1)
    fleet.pulls[1] = _pull(state="closed", merged=True)
    await fleet.unwatch_repo()

    await worker.reconcile({})

    assert fleet.polled_prs() == []


async def test_one_unreadable_pr_does_not_block_the_others(fleet):
    await fleet.add_target(status="pr-opened", pr_number=1)
    await fleet.add_target(status="pr-opened", pr_number=2)
    fleet.pulls[1] = httpx.Response(500, json={})
    fleet.pulls[2] = _pull(state="closed", merged=True)

    await worker.reconcile({})

    assert await fleet.statuses() == {1: "pr-opened", 2: "pr-merged"}


async def test_pr_status_refreshes_even_when_the_runs_fetch_fails(fleet):
    await fleet.add_target(status="pr-opened", pr_number=1)
    fleet.runs = httpx.Response(500, json={})
    fleet.pulls[1] = _pull(state="closed", merged=True)

    await worker.reconcile({})

    assert await fleet.statuses() == {1: "pr-merged"}


async def test_low_rate_budget_defers_pr_checks_to_the_next_sweep(fleet):
    await fleet.add_target(status="pr-opened", pr_number=1)
    fleet.pulls[1] = _pull(state="closed", merged=True)
    fleet.runs = httpx.Response(
        200, json={"workflow_runs": []}, headers={"x-ratelimit-remaining": "0"}
    )

    await worker.reconcile({})

    assert await fleet.statuses() == {1: "pr-opened"}


async def test_pr_checks_stop_once_they_exhaust_the_rate_budget(fleet):
    await fleet.add_target(status="pr-opened", pr_number=1)
    await fleet.add_target(status="pr-opened", pr_number=2)
    for number in (1, 2):
        fleet.pulls[number] = _pull(state="closed", merged=True)
        fleet.pulls[number].headers["x-ratelimit-remaining"] = "0"

    await worker.reconcile({})

    assert len(fleet.polled_prs()) == 1
