"""Thin arq enqueue helper (plan §4, Phase 1).

The ingestor stays hot-path-thin: it verifies, persists nothing heavy, and enqueues the raw
event for the worker. Connection pooling is handled by arq; we open a pool lazily and reuse it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from itertools import islice

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from arq.constants import result_key_prefix

from actionsplane.config import get_settings
from actionsplane.db.models import RegressionCheck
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

# A web request is waiting for the wake-up, and arq spends 10 s or more on a Redis that's down.
WAKE_TIMEOUT = 2.0  # seconds


async def wake_campaign_lanes(pool: ArqRedis | None = None) -> None:
    """Make sure the worker looks at the campaign work list. A lane that is already running keeps
    its job id, so arq drops the duplicate."""
    async with asyncio.timeout(WAKE_TIMEOUT):
        pool = pool or await get_pool()
        job_ids = [f"campaign-lane:{lane}" for lane in range(CAMPAIGN_LANES)]
        # arq ignores a job id for as long as it stores a result, and it always stores one for a job
        # it rejected (an older worker that doesn't know lanes yet, or too many retries).
        await pool.delete(*[result_key_prefix + job_id for job_id in job_ids])
        for lane, job_id in enumerate(job_ids):
            await pool.enqueue_job("campaign_lane", lane, _job_id=job_id)


# Checks started in one go. The pump starts as many every minute, so a whole fleet's pull requests
# neither fill the worker's slots nor run into GitHub's limit on writes per minute.
CHECKS_AT_ONCE = 20


async def queue_regression_checks(
    checks: Iterable[RegressionCheck], pool: ArqRedis | None = None
) -> None:
    """Start the first due checks now. Leaving some out, or losing this, is harmless:
    ``worker.regression_pump`` looks every minute.

    The job id lets a check that is still waiting for a worker be queued only once.
    """
    for check in islice(checks, CHECKS_AT_ONCE):
        async with asyncio.timeout(WAKE_TIMEOUT):
            pool = pool or await get_pool()
            job_id = f"regression-check:{check.id}:{check.requests}:{check.attempts}"
            await pool.delete(result_key_prefix + job_id)  # as in wake_campaign_lanes
            await pool.enqueue_job("regression_check", check.id, _job_id=job_id)
