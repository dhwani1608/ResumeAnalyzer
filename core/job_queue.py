from __future__ import annotations

import os
import time
from typing import Any

from redis.asyncio import Redis


class JobQueue:
    def __init__(self):
        self.redis = Redis.from_url(os.getenv("REDIS_URL", "redis://redis:6379/0"), decode_responses=True)

    async def enqueue(self, payload: dict[str, Any]) -> str:
        ts = int(time.time() * 1000)
        job_id = f"job_{ts}"
        await self.redis.hset(f"job:{job_id}", mapping={"status": "queued", "payload": str(payload)})
        await self.redis.rpush("jobs:queue", job_id)
        return job_id

    async def set_status(self, job_id: str, status: str, result: str = "") -> None:
        await self.redis.hset(f"job:{job_id}", mapping={"status": status, "result": result})

    async def get_status(self, job_id: str) -> dict[str, str]:
        data = await self.redis.hgetall(f"job:{job_id}")
        return data or {"status": "not_found"}
