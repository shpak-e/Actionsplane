"""One shared limit on how fast campaigns write to GitHub (ADR-0002).

GitHub blocks an App that creates content too fast: about 80 writes a minute and 500 an hour. All
campaigns, lanes and worker replicas draw from the same two counters in Redis.

The counters cover fixed windows. Any minute touches at most two one-minute windows and any hour at
most seven ten-minute ones, so these numbers stay under GitHub's limits (70 and 490) however the
windows happen to fall. That is 420 writes an hour, or about 140 one-file PRs. The exception is a
repo with 34 or more changed files: it books one full minute and then writes more than that.
"""

from __future__ import annotations

import time

from arq.connections import ArqRedis

PER_MINUTE = 35
PER_TEN_MINUTES = 70


def _now() -> float:
    return time.time()


async def reserve_writes(redis: ArqRedis, count: int) -> bool:
    """Book ``count`` writes, or book nothing and return False (try again next minute).

    A repo that needs more than a whole window books the full window rather than never fitting.
    """
    booked: list[tuple[str, int]] = []
    for seconds, limit in ((60, PER_MINUTE), (600, PER_TEN_MINUTES)):
        amount = min(count, limit)
        key = f"actionsplane:campaign-writes:{seconds}:{int(_now() // seconds)}"
        used = await redis.incrby(key, amount)
        await redis.expire(key, seconds * 2)
        booked.append((key, amount))
        if used > limit:
            for k, n in booked:
                await redis.decrby(k, n)
            return False
    return True
