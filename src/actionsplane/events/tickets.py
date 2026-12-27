"""Single-use SSE tickets (review 2026-11, P0 #2).

The browser's ``EventSource`` cannot send an ``Authorization`` header, so once any API token is
configured the live stream could never authenticate. Instead the UI first calls an authenticated
``POST /events/ticket`` and opens the stream with ``?ticket=``. A ticket is an opaque random
string that maps to the minting identity in Redis for a few seconds and is consumed (``GETDEL``) on
first use — so the value that lands in access logs / browser history is worthless once the stream
has opened. Redis (rather than process memory) keeps it correct with several API replicas behind a
load balancer; the stream already depends on Redis, so this adds no new moving part.
"""

from __future__ import annotations

import hashlib
import secrets

from actionsplane.api.auth import ROLES, Identity
from actionsplane.events.bus import _publisher_conn

TICKET_TTL_SECONDS = 60
_PREFIX = "actionsplane:sse-ticket:"


def _key(ticket: str) -> str:
    # Store a hash, not the ticket: a Redis keyspace dump never yields a redeemable value.
    return _PREFIX + hashlib.sha256(ticket.encode()).hexdigest()


async def mint_ticket(identity: Identity) -> str:
    ticket = secrets.token_urlsafe(32)
    conn = await _publisher_conn()
    await conn.set(_key(ticket), f"{identity.role}|{identity.actor}", ex=TICKET_TTL_SECONDS)
    return ticket


async def redeem_ticket(ticket: str) -> Identity | None:
    """Consume a ticket atomically; ``None`` if unknown, expired or already used."""
    if not ticket or len(ticket) > 128:
        return None
    conn = await _publisher_conn()
    raw = await conn.getdel(_key(ticket))
    if raw is None:
        return None
    role, _, actor = (raw.decode() if isinstance(raw, bytes) else raw).partition("|")
    if role not in ROLES or not actor:
        return None
    return Identity(actor, role)
