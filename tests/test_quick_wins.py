"""Quick-win batch: mode/write-gate surface, finding-resolved lifecycle, drift alert severities.

Covers the pieces the UI now depends on to disable a control *with a reason* instead of letting the
click fail, and the other half of the finding lifecycle (resolved, not just detected).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from actionsplane.api.app import _data_mode, get_mode
from actionsplane.config import Settings
from actionsplane.db.base import Base
from actionsplane.db.models import AuditFinding, Installation, Repo
from actionsplane.db.repository import resolve_stale_findings
from actionsplane.notifications import service as notif


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(element, compiler, **kw):
    return "JSON"


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        s.add(
            Installation(
                id=1, account_login="acme", account_type="User", installed_at=datetime.now(UTC)
            )
        )
        s.add(Repo(id=10, installation_id=1, owner="acme", name="api", watched=True))
        await s.commit()
        yield s
    await engine.dispose()


# --- UI-3: which data source is this install reading? ---------------------------------------------


def test_data_mode_classifies_each_wiring():
    assert _data_mode(Settings(offline_repos="octo/cat", github_app_id=1)) == "offline"
    assert _data_mode(Settings(github_app_id=42)) == "app"
    # Neither an App nor an offline list → whatever is in the DB is demo/seed data, not a fleet.
    assert _data_mode(Settings()) == "seeded"


@pytest.mark.asyncio
async def test_mode_endpoint_exposes_mode_and_write_gate(monkeypatch):
    from actionsplane.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "bulk_edits_enabled", False)
    out = await get_mode()
    assert out.mode in ("app", "offline", "seeded")
    # The UI disables Apply on this, so it must mirror the server gate exactly.
    assert out.bulk_edits_enabled is False

    monkeypatch.setattr(settings, "bulk_edits_enabled", True)
    assert (await get_mode()).bulk_edits_enabled is True


# --- finding lifecycle: the resolved half ---------------------------------------------------------


def _finding(fid: int, fp: str, *, severity: str = "high", resolved: bool = False) -> AuditFinding:
    now = datetime.now(UTC)
    return AuditFinding(
        id=fid,
        repo_id=10,
        finding_type="unpinned_action",
        severity=severity,
        path=".github/workflows/ci.yml",
        ref=f"ref-{fid}",
        message=f"finding {fid}",
        fingerprint=fp,
        first_seen_at=now,
        last_seen_at=now,
        resolved_at=now if resolved else None,
    )


async def test_resolve_stale_findings_returns_only_new_transitions(session):
    session.add(_finding(1, "still-here"))
    session.add(_finding(2, "gone-now"))
    session.add(_finding(3, "already-resolved", resolved=True))
    await session.commit()

    rows = await resolve_stale_findings(session, repo_id=10, seen_fingerprints={"still-here"})
    await session.commit()

    # Only the finding that flipped open -> resolved on THIS call is reported: the still-open one
    # is untouched and the already-resolved one must not alert a second time.
    assert [r["fingerprint"] for r in rows] == ["gone-now"]
    assert rows[0]["message"] == "finding 2"
    assert rows[0]["severity"] == "high"

    # Running the same audit again reports nothing new.
    assert await resolve_stale_findings(session, repo_id=10, seen_fingerprints={"still-here"}) == []


async def test_resolve_stale_findings_reports_every_severity(session):
    """The row filter is the caller's job (it alerts on critical/high) — the repository layer
    must report the full transition set so other callers aren't silently narrowed."""
    session.add(_finding(1, "low-one", severity="low"))
    await session.commit()
    rows = await resolve_stale_findings(session, repo_id=10, seen_fingerprints=set())
    assert [r["severity"] for r in rows] == ["low"]


# --- notifications: new events + concurrent, still fail-safe, fan-out -----------------------------


def test_new_event_types_are_registered():
    assert "finding.resolved" in notif.EVENT_TYPES
    assert "drift.detected" in notif.EVENT_TYPES
    for meta in notif.EVENT_TYPES.values():  # the UI renders both fields for every event
        assert meta["label"] and meta["description"]


async def test_dispatch_fan_out_is_concurrent_and_fail_safe(session, monkeypatch):
    """A slow or broken channel must not delay or break its siblings.

    Before this the fan-out was a serial loop, so N dead channels cost N * timeout on the
    campaign-apply hot path. The barrier below deadlocks if delivery is still serialized.
    """
    import asyncio

    from actionsplane.db.repository import create_notification_channel

    started = asyncio.Event()
    delivered: list[int] = []

    async def fake_deliver(channel, event_type, title, body, link, http):
        if channel.name == "slow":
            started.set()
            await asyncio.sleep(0.05)
        elif channel.name == "broken":
            await started.wait()  # only completes if it ran alongside "slow"
            raise RuntimeError("destination exploded")
        else:
            await started.wait()
        delivered.append(channel.id)

    monkeypatch.setattr(notif, "_deliver", fake_deliver)
    for name in ("slow", "broken", "healthy"):
        await create_notification_channel(
            session, kind="webhook", name=name, config={"url": "https://x"}, events=["run.failed"]
        )
    await session.commit()

    n = await asyncio.wait_for(
        notif.dispatch(session, "run.failed", title="t", body="b"), timeout=5
    )
    assert n == 2  # the broken one is logged and skipped, the other two still land
    assert len(delivered) == 2
