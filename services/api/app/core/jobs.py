"""Durable job queue on Postgres (table job_queue).

Modules register handlers by kind and enqueue jobs; `python -m app.worker` runs them.
Priority follows the LLM rule: critical > normal > background. A handler that raises
DeferToQueue (free AI capacity is low) is re-queued for later without using up an
attempt; other errors retry with exponential backoff until max_attempts.

With GROWBIZ_SYNC_EVENTS=1 (tests, local debugging) jobs run inline right after enqueue.
"""
from __future__ import annotations

import logging
import os
from datetime import timedelta
from typing import Any, Awaitable, Callable
from uuid import UUID

from app.core import db
from app.llm.gateway import DeferToQueue

log = logging.getLogger("growbiz.jobs")

Handler = Callable[[UUID, dict[str, Any], Any], Awaitable[None]]  # (workspace_id, payload, ctx)
_handlers: dict[str, Handler] = {}
PRIORITY_ORDER = "CASE priority WHEN 'critical' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END"
DEFER_DELAY = timedelta(minutes=15)
MAX_DEFERS = 96  # ~24h of deferral before giving up
STUCK_AFTER = timedelta(minutes=15)


class JobContext:
    """What a handler may use: the LLM gateway and the job's own metadata."""

    def __init__(self, llm: Any, job: dict[str, Any]):
        self.llm = llm
        self.job = job


def register(kind: str, handler: Handler) -> None:
    _handlers[kind] = handler


def sync_mode() -> bool:
    return os.environ.get("GROWBIZ_SYNC_EVENTS") == "1"


_llm_source: Callable[[], Any] = lambda: None  # noqa: E731 - returns the app's LLM gateway for inline runs


def set_llm_source(source: Callable[[], Any]) -> None:
    global _llm_source
    _llm_source = source


async def enqueue(workspace_id: UUID | str, kind: str, payload: dict[str, Any] | None = None, *,
                  priority: str = "normal", delay: timedelta | None = None, max_attempts: int = 5) -> int:
    if kind not in _handlers:
        raise ValueError(f"No handler registered for job kind {kind!r}")
    async with db.tx() as conn:
        job_id = await conn.fetchval(
            "INSERT INTO job_queue(workspace_id, kind, payload, priority, run_after, max_attempts) "
            "VALUES ($1,$2,$3,$4, now() + $5::interval, $6) RETURNING id",
            UUID(str(workspace_id)), kind, payload or {}, priority, delay or timedelta(0), max_attempts,
        )
    if sync_mode() and not delay:
        await run_job(job_id, _llm_source())
    return job_id


async def _claim(limit: int, only_id: int | None = None) -> list[dict[str, Any]]:
    async with db.tx() as conn:
        await conn.execute(
            "UPDATE job_queue SET status='queued', locked_at=NULL, last_error='worker lost; re-queued' "
            "WHERE status='running' AND locked_at < now() - $1::interval", STUCK_AFTER)
        rows = await conn.fetch(
            f"UPDATE job_queue SET status='running', locked_at=now(), attempts=attempts+1 WHERE id IN ("
            f"  SELECT id FROM job_queue WHERE status='queued' AND run_after <= now() AND ($2::bigint IS NULL OR id=$2) "
            f"  ORDER BY {PRIORITY_ORDER}, run_after LIMIT $1 FOR UPDATE SKIP LOCKED) RETURNING *",  # nosec B608 - constant
            limit, only_id,
        )
    return [dict(r) for r in rows]


async def _finish(job: dict[str, Any], error: BaseException | None) -> None:
    async with db.tx() as conn:
        if error is None:
            await conn.execute("UPDATE job_queue SET status='done', finished_at=now(), locked_at=NULL, last_error=NULL WHERE id=$1", job["id"])
        elif isinstance(error, DeferToQueue) and job["defers"] < MAX_DEFERS:
            await conn.execute(
                "UPDATE job_queue SET status='queued', locked_at=NULL, attempts=attempts-1, defers=defers+1, "
                "run_after=now() + $2::interval, last_error=$3 WHERE id=$1", job["id"], DEFER_DELAY, f"deferred: {error}"[:500])
        elif job["attempts"] < job["max_attempts"]:
            backoff = timedelta(seconds=min(3600, 30 * 2 ** (job["attempts"] - 1)))
            await conn.execute(
                "UPDATE job_queue SET status='queued', locked_at=NULL, run_after=now() + $2::interval, last_error=$3 WHERE id=$1",
                job["id"], backoff, repr(error)[:500])
        else:
            await conn.execute("UPDATE job_queue SET status='failed', finished_at=now(), locked_at=NULL, last_error=$2 WHERE id=$1",
                               job["id"], repr(error)[:500])
            on_fail = _failure_hooks.get(job["kind"])
            if on_fail:
                try:
                    await on_fail(job["workspace_id"], job["payload"], error)
                except Exception:
                    log.exception("failure hook for %s failed", job["kind"])


_failure_hooks: dict[str, Callable[[UUID, dict[str, Any], BaseException], Awaitable[None]]] = {}


def on_failure(kind: str, hook: Callable[[UUID, dict[str, Any], BaseException], Awaitable[None]]) -> None:
    """Called once when a job of this kind fails for good (to mark its record failed)."""
    _failure_hooks[kind] = hook


async def _execute(job: dict[str, Any], llm: Any) -> None:
    handler = _handlers.get(job["kind"])
    err: BaseException | None = None
    if handler is None:
        err = RuntimeError(f"no handler for {job['kind']}")
    else:
        try:
            await handler(job["workspace_id"], job["payload"], JobContext(llm, job))
        except Exception as e:
            log.warning("job %s (%s) error: %r", job["id"], job["kind"], e)
            err = e
    await _finish(job, err)


async def run_job(job_id: int, llm: Any) -> None:
    for job in await _claim(1, job_id):
        await _execute(job, llm)


async def run_due(llm: Any, limit: int = 10) -> int:
    """Claim and run up to `limit` due jobs. Returns how many ran."""
    jobs = await _claim(limit)
    for job in jobs:
        await _execute(job, llm)
    return len(jobs)
