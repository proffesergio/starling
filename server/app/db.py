import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from .config import Settings

log = logging.getLogger(__name__)


class Database:
    """Owns the asyncpg pool and its lifecycle.

    Held on ``app.state`` rather than a module global so tests can bind an
    isolated pool without monkeypatching import-time state.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pool: asyncpg.Pool | None = None

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("database pool accessed before connect()")
        return self._pool

    async def connect(self) -> None:
        if self._pool is not None:
            return

        s = self._settings
        self._pool = await asyncpg.create_pool(
            dsn=str(s.database_url),
            min_size=s.db_pool_min_size,
            max_size=s.db_pool_max_size,
            command_timeout=s.db_command_timeout_seconds,
            statement_cache_size=s.db_statement_cache_size,
            init=self._init_connection,
        )
        log.info(
            "database pool ready (min=%d max=%d)", s.db_pool_min_size, s.db_pool_max_size
        )

    async def disconnect(self) -> None:
        if self._pool is None:
            return
        await self._pool.close()
        self._pool = None
        log.info("database pool closed")

    @staticmethod
    async def _init_connection(conn: asyncpg.Connection) -> None:
        # Hand jsonb to the application as dict/list rather than str.
        await conn.set_type_codec(
            "jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
        )
        await conn.set_type_codec(
            "json", encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
        )

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        async with self.pool.acquire() as conn:
            yield conn

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[asyncpg.Connection]:
        async with self.pool.acquire() as conn, conn.transaction():
            yield conn

    async def fetch(self, query: str, *args: Any) -> list[asyncpg.Record]:
        async with self.acquire() as conn:
            return await conn.fetch(query, *args)

    async def fetchrow(self, query: str, *args: Any) -> asyncpg.Record | None:
        async with self.acquire() as conn:
            return await conn.fetchrow(query, *args)

    async def fetchval(self, query: str, *args: Any) -> Any:
        async with self.acquire() as conn:
            return await conn.fetchval(query, *args)

    async def execute(self, query: str, *args: Any) -> str:
        async with self.acquire() as conn:
            return await conn.execute(query, *args)

    async def healthy(self) -> bool:
        try:
            async with self.acquire() as conn:
                return await conn.fetchval("SELECT 1") == 1
        except Exception:
            log.exception("database health check failed")
            return False


LEASE_NEXT_TASK = """
WITH leased AS (
    UPDATE automation_tasks t
       SET state               = 'leased',
           leased_by_device_id = $1,
           lease_expires_at    = now() + make_interval(secs => t.timeout_seconds),
           attempt_count       = t.attempt_count + 1
     WHERE t.id = (
            SELECT c.id
              FROM automation_tasks c
             WHERE c.tenant_id = $2
               AND c.state = 'queued'
               AND (c.scheduled_for IS NULL OR c.scheduled_for <= now())
               AND (c.target_device_id IS NULL OR c.target_device_id = $1)
               AND c.attempt_count < c.max_attempts
             ORDER BY c.priority DESC, c.created_at
             FOR UPDATE SKIP LOCKED
             LIMIT 1
     )
     RETURNING t.id, t.tenant_id, t.name, t.target_package, t.spec,
               t.attempt_count, t.timeout_seconds, t.lease_expires_at
),
run AS (
    INSERT INTO task_runs (tenant_id, task_id, device_id, attempt)
    SELECT l.tenant_id, l.id, $1, l.attempt_count FROM leased l
    RETURNING id, task_id, attempt
)
SELECT run.id AS run_id, run.task_id, run.attempt,
       leased.name, leased.target_package, leased.spec,
       leased.timeout_seconds, leased.lease_expires_at
  FROM run JOIN leased ON leased.id = run.task_id;
"""

REQUEUE_EXPIRED_LEASES = """
UPDATE automation_tasks
   SET state = CASE WHEN attempt_count >= max_attempts THEN 'expired'::task_state
                    ELSE 'queued'::task_state END,
       leased_by_device_id = NULL,
       lease_expires_at    = NULL
 WHERE state = 'leased'
   AND lease_expires_at < now()
RETURNING id;
"""
