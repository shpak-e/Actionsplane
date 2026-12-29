"""Thin arq enqueue helper (plan §4, Phase 1).

The ingestor stays hot-path-thin: it verifies, persists nothing heavy, and enqueues the raw
event for the worker. Connection pooling is handled by arq; we open a pool lazily and reuse it.
"""

from __future__ import annotations

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings

from actionsplane.config import get_settings
from actionsplane.observability import inject_context

_pool: ArqRedis | None = None


async def get_pool() -> ArqRedis:
    global _pool
    if _pool is None:
        _pool = await create_pool(RedisSettings.from_dsn(get_settings().effective_redis_url))
    return _pool


async def enqueue_event(event: str, payload: dict, *, job_id: str | None = None) -> None:
    """Enqueue a webhook event for the sync worker to process.

    The current trace context rides along as ``_trace`` so the worker's processing span chains to
    this ingest span — one end-to-end trace across the queue (no-op carrier when tracing is off).
    ``job_id`` (GitHub's ``X-GitHub-Delivery``) makes the enqueue idempotent: arq dedups on the job
    id, so a redelivery re-enqueued after a mid-request failure yields a single job (review 3, N4).
    """
    pool = await get_pool()
    await pool.enqueue_job("process_event", event, payload, _trace=inject_context(), _job_id=job_id)


# How many repos campaigns may work on at once, across every worker replica. The rest of the
# worker's slots (``max_jobs``) stay free for webhooks and sweeps.
CAMPAIGN_LANES = 4


async def wake_campaign_lanes(pool: ArqRedis | None = None) -> None:
    """Make sure the worker looks at the campaign work list. A lane that is already running keeps
    its job id, so arq drops the duplicate."""
    pool = pool or await get_pool()
    for lane in range(CAMPAIGN_LANES):
        await pool.enqueue_job("campaign_lane", lane, _job_id=f"campaign-lane:{lane}")
