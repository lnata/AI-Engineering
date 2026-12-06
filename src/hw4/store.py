"""Redis cache, per-key rate limit, daily token budget, and the job queue.

INCR and EXPIRE share one MULTI/EXEC transaction so a crash cannot leave a key without a TTL.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone
from typing import Any

from src.hw4.settings import Settings


def key_hash(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def normalize_question(question: str) -> str:
    return " ".join(question.split()).casefold()


def cache_key(
    *,
    question: str,
    model: str,
    prompt_version: str,
    role: str,
    context_diet: bool,
) -> str:
    raw = "\n".join(
        [
            prompt_version,
            model,
            role,
            "diet" if context_diet else "full",
            normalize_question(question),
        ]
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"cache:{digest}"


def create_redis(settings: Settings) -> Any:
    if settings.redis_url:
        from redis.asyncio import Redis

        return Redis.from_url(settings.redis_url, decode_responses=True)
    import fakeredis.aioredis

    return fakeredis.aioredis.FakeRedis(decode_responses=True)


async def take_rate_limit(redis: Any, api_key: str, limit: int, now: float | None = None) -> tuple[bool, int]:
    """Return (allowed, retry_after_seconds). Both Redis writes commit together."""
    current = time.time() if now is None else now
    window = int(current // 60)
    redis_key = f"rl:{key_hash(api_key)}:{window}"
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incr(redis_key)
        pipe.expire(redis_key, 60)
        count, _ttl_set = await pipe.execute()
    if int(count) > limit:
        retry = max(1, 60 - int(current) % 60)
        return False, retry
    return True, 0


def _budget_key(api_key: str, now: datetime | None = None) -> str:
    moment = now or datetime.now(timezone.utc)
    return f"budget:{key_hash(api_key)}:{moment.date().isoformat()}"


def seconds_until_utc_midnight(now: datetime | None = None) -> int:
    moment = now or datetime.now(timezone.utc)
    tomorrow = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    # next day
    from datetime import timedelta

    tomorrow = tomorrow + timedelta(days=1)
    return max(1, int((tomorrow - moment).total_seconds()))


async def budget_allows(redis: Any, api_key: str, limit: int) -> tuple[bool, int, int]:
    redis_key = _budget_key(api_key)
    spent = int(await redis.get(redis_key) or 0)
    if spent >= limit:
        return False, seconds_until_utc_midnight(), spent
    return True, 0, spent


async def add_budget(redis: Any, api_key: str, tokens: int) -> int:
    if tokens <= 0:
        spent = int(await redis.get(_budget_key(api_key)) or 0)
        return spent
    redis_key = _budget_key(api_key)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incrby(redis_key, int(tokens))
        pipe.expire(redis_key, 172800)
        spent, _ = await pipe.execute()
    return int(spent)


async def cache_get(redis: Any, redis_key: str) -> dict[str, Any] | None:
    raw = await redis.get(redis_key)
    if not raw:
        return None
    data = json.loads(raw)
    return data if isinstance(data, dict) else None


async def cache_set(redis: Any, redis_key: str, payload: dict[str, Any], ttl: int) -> None:
    await redis.set(redis_key, json.dumps(payload, ensure_ascii=False), ex=ttl)


QUEUE_KEY = "jobs:queue"


async def enqueue_job(
    redis: Any,
    *,
    job_id: str,
    questions: list[str],
    role: str,
    owner: str,
) -> None:
    await redis.hset(
        f"job:{job_id}",
        mapping={
            "status": "queued",
            "total": str(len(questions)),
            "processed": "0",
            "owner": owner,
            "role": role,
            "questions": json.dumps(questions, ensure_ascii=False),
            "results": "[]",
            "error": "",
        },
    )
    await redis.expire(f"job:{job_id}", 86400)
    await redis.rpush(QUEUE_KEY, job_id)


async def read_job(redis: Any, job_id: str) -> dict[str, Any] | None:
    data = await redis.hgetall(f"job:{job_id}")
    if not data:
        return None
    results_raw = data.get("results") or "[]"
    try:
        results = json.loads(results_raw)
    except json.JSONDecodeError:
        results = []
    return {
        "job_id": job_id,
        "status": data.get("status", "queued"),
        "processed": int(data.get("processed") or 0),
        "total": int(data.get("total") or 0),
        "owner": data.get("owner", ""),
        "role": data.get("role", "analytics"),
        "questions": json.loads(data.get("questions") or "[]"),
        "results": results,
        "error": data.get("error") or None,
    }


async def recover_running_jobs(redis: Any) -> int:
    """A restart moves `running` jobs back to the queue. They can run twice.

    Batch jobs are read-only, so a second run does not write a second note.
    BackgroundTasks would drop the coroutine and leave the status `running` forever.
    """
    moved = 0
    async for key in redis.scan_iter("job:*"):
        status = await redis.hget(key, "status")
        if status != "running":
            continue
        job_id = str(key).split("job:", 1)[-1]
        await redis.hset(key, "status", "queued")
        await redis.rpush(QUEUE_KEY, job_id)
        moved += 1
    return moved
