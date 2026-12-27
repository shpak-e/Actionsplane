"""Tests for the event-bus envelope builder (pure) + the fan-out hub (review §5 M6 / §4 L-5)."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from actionsplane.api.auth import ACTOR_OPEN, ROLE_OPERATOR, ROLE_VIEWER, Identity
from actionsplane.events import build_envelope
from actionsplane.events.bus import CHANNEL, EventHub, SubscriberLimit


def test_build_envelope_slims_payload():
    full = {
        "id": 1,
        "repo_id": 2,
        "workflow_id": 3,
        "status": "completed",
        "conclusion": "success",
        "head_branch": "main",
        "raw_payload": {"huge": "blob"},
        "actor": "x",
    }
    env = build_envelope("run", full)
    assert env["kind"] == "run"
    assert env["data"] == {
        "id": 1,
        "repo_id": 2,
        "workflow_id": 3,
        "status": "completed",
        "conclusion": "success",
        "head_branch": "main",
    }
    # the heavy/irrelevant fields are dropped from the live tick
    assert "raw_payload" not in env["data"]
    assert "actor" not in env["data"]


def test_build_envelope_job_with_run_id():
    env = build_envelope("job", {"id": 9, "run_id": 5001, "conclusion": "failure"})
    assert env == {"kind": "job", "data": {"id": 9, "run_id": 5001, "conclusion": "failure"}}


class _FakePubSub:
    def __init__(self) -> None:
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.closed = False
        self._queue: asyncio.Queue = asyncio.Queue()

    async def subscribe(self, channel: str) -> None:
        self.subscribed.append(channel)

    async def unsubscribe(self, channel: str) -> None:
        self.unsubscribed.append(channel)

    async def aclose(self) -> None:
        self.closed = True

    def emit(self, data: bytes) -> None:
        self._queue.put_nowait({"type": "message", "data": data})

    async def listen(self):
        yield {"type": "subscribe"}
        while True:
            yield await self._queue.get()


class _FakeConn:
    def __init__(self, pubsub: _FakePubSub) -> None:
        self._pubsub = pubsub
        self.closed = False

    def pubsub(self) -> _FakePubSub:
        return self._pubsub

    async def aclose(self) -> None:
        self.closed = True


async def _next(stream):
    return await asyncio.wait_for(stream.__anext__(), timeout=1.0)


@pytest.mark.asyncio
async def test_hub_fans_one_message_out_to_all_subscribers():
    """M6: one Redis reader, many clients — a single publish reaches every subscriber's queue."""
    ps = _FakePubSub()
    conn = _FakeConn(ps)
    hub = EventHub(conn_factory=lambda: conn)

    a = hub.subscribe()
    b = hub.subscribe()
    # prime both generators so their queues are registered before we emit
    task_a = asyncio.ensure_future(_next(a))
    task_b = asyncio.ensure_future(_next(b))
    await asyncio.sleep(0)  # let both register + the reader start
    ps.emit(b'{"kind":"run"}')

    assert await task_a == '{"kind":"run"}'
    assert await task_b == '{"kind":"run"}'
    assert ps.subscribed == [CHANNEL]  # ONE subscription shared across both clients

    await a.aclose()
    assert conn.closed is False  # one client left → reader still running
    await b.aclose()
    assert ps.unsubscribed == [CHANNEL] and conn.closed is True  # last client → reader torn down


@pytest.mark.asyncio
async def test_hub_enforces_subscriber_cap():
    """L-5: past the cap, a new subscriber is refused rather than allocating another queue."""
    ps = _FakePubSub()
    hub = EventHub(conn_factory=lambda: _FakeConn(ps), max_subscribers=1)

    first = hub.subscribe()
    task = asyncio.ensure_future(_next(first))
    await asyncio.sleep(0)  # register the first subscriber

    with pytest.raises(SubscriberLimit):
        await hub.subscribe().__anext__()

    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task  # let the cancel settle before closing the generator
    await first.aclose()


@pytest.mark.asyncio
async def test_reader_reconnects_after_a_redis_error():
    """A Redis hiccup used to end the reader for good while tabs stayed connected (P1 #19)."""

    class _FlakyPubSub(_FakePubSub):
        def __init__(self, fail: bool) -> None:
            super().__init__()
            self.fail = fail

        async def listen(self):
            if self.fail:
                raise ConnectionError("redis went away")
            async for m in super().listen():
                yield m

    pubsubs = [_FlakyPubSub(fail=True), _FlakyPubSub(fail=False)]
    made: list[_FlakyPubSub] = []

    def factory():
        ps = pubsubs[len(made)]
        made.append(ps)
        return _FakeConn(ps)

    hub = EventHub(conn_factory=factory, max_subscribers=5)
    hub._retry_base = 0.01
    stream = hub.subscribe()
    task = asyncio.create_task(_next(stream))
    for _ in range(100):  # wait for the reconnect onto the healthy pubsub
        if len(made) == 2 and made[1].subscribed:
            break
        await asyncio.sleep(0.01)
    made[1].emit(b'{"after": "reconnect"}')
    assert await task == '{"after": "reconnect"}'
    await stream.aclose()


# --- SSE endpoint: the stream must open immediately, not at the first ping --------------------


@pytest.mark.asyncio
async def test_sse_stream_emits_ready_before_waiting_on_the_bus(monkeypatch):
    """A silent stream leaves response headers unflushed until the first ping, so the browser's
    ``EventSource.onopen`` — which is what turns the topbar's live indicator green — didn't fire
    for up to 15s. A healthy install showed a "Reconnect" button on every page load."""
    from actionsplane.api import app as api_app

    never_yields = asyncio.Event()

    async def fake_subscribe():
        await never_yields.wait()  # an idle fleet: nothing to publish
        yield "{}"  # pragma: no cover

    monkeypatch.setattr(api_app, "subscribe", fake_subscribe)

    async def _open_identity(_authorization):
        return Identity(ACTOR_OPEN, ROLE_VIEWER)

    monkeypatch.setattr(api_app, "resolve_identity_detached", _open_identity)

    class _Req:
        async def is_disconnected(self) -> bool:
            return False

    response = await api_app.events_stream(_Req(), ticket=None, authorization=None)  # type: ignore[arg-type]
    gen = response.body_iterator

    first = await asyncio.wait_for(anext(gen), timeout=2)
    assert first["event"] == "ready"

    # ...and the stream then blocks on the bus rather than ending.
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(anext(gen), timeout=0.2)
    with contextlib.suppress(Exception):
        await gen.aclose()


# --- SSE auth: single-use tickets (review 2026-11, P0 #2/#3) ------------------------------------


class _FakeRedis:
    """Just the two commands the ticket store uses."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttl: dict[str, int] = {}

    async def set(self, key, value, ex=None):
        self.data[key] = value
        self.ttl[key] = ex

    async def getdel(self, key):
        return self.data.pop(key, None)


@pytest.fixture
def fake_redis(monkeypatch):
    from actionsplane.events import tickets

    fake = _FakeRedis()

    async def _conn():
        return fake

    monkeypatch.setattr(tickets, "_publisher_conn", _conn)
    return fake


@pytest.mark.asyncio
async def test_ticket_is_single_use_and_stored_hashed(fake_redis):
    from actionsplane.events.tickets import TICKET_TTL_SECONDS, mint_ticket, redeem_ticket

    ticket = await mint_ticket(Identity("token:ui", ROLE_OPERATOR))
    assert all(ticket not in k for k in fake_redis.data)  # only a hash lands in Redis
    assert set(fake_redis.ttl.values()) == {TICKET_TTL_SECONDS}
    assert await redeem_ticket(ticket) == Identity("token:ui", ROLE_OPERATOR)
    assert await redeem_ticket(ticket) is None  # spent
    assert await redeem_ticket("never-minted") is None


def _stream_client(monkeypatch, *, identity):
    from fastapi.testclient import TestClient

    from actionsplane.api import app as api_app

    async def _resolve(_authorization):
        return identity

    monkeypatch.setattr(api_app, "resolve_identity_detached", _resolve)
    return api_app, TestClient(api_app.app)


def test_stream_rejects_missing_or_bad_ticket_when_auth_is_configured(monkeypatch, fake_redis):
    _, client = _stream_client(monkeypatch, identity=None)  # a configured API, no credential
    assert client.get("/api/v1/events/stream").status_code == 401
    assert client.get("/api/v1/events/stream?ticket=bogus").status_code == 401


def test_stream_answers_503_at_capacity_instead_of_a_closing_200(monkeypatch, fake_redis):
    api_app, client = _stream_client(monkeypatch, identity=Identity(ACTOR_OPEN, ROLE_VIEWER))
    monkeypatch.setattr(api_app, "at_capacity", lambda: True)
    assert client.get("/api/v1/events/stream").status_code == 503


def test_ticket_endpoint_is_null_in_open_mode(monkeypatch):
    from fastapi.testclient import TestClient

    from actionsplane.api import app as api_app
    from actionsplane.api.auth import require_identity

    api_app.app.dependency_overrides[require_identity] = lambda: Identity(ACTOR_OPEN, ROLE_VIEWER)
    try:
        resp = TestClient(api_app.app).post("/api/v1/events/ticket")
    finally:
        api_app.app.dependency_overrides.clear()
    assert resp.status_code == 200 and resp.json() == {"ticket": None, "expires_in": 0}
