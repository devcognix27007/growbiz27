import pytest

from app.core import db, jobs
from tests.conftest import signup

pytestmark = pytest.mark.asyncio
ran: list[str] = []


async def _ok(ws, payload, ctx):
    ran.append(payload["tag"])


async def _boom(ws, payload, ctx):
    raise ValueError("boom")


jobs.register("test.ok", _ok)
jobs.register("test.boom", _boom)


async def test_priority_order_backoff_and_final_failure(client, monkeypatch):
    monkeypatch.setenv("GROWBIZ_SYNC_EVENTS", "0")
    u = await signup(client)
    ran.clear()
    await jobs.enqueue(u["ws"], "test.ok", {"tag": "background"}, priority="background")
    await jobs.enqueue(u["ws"], "test.ok", {"tag": "normal"}, priority="normal")
    await jobs.enqueue(u["ws"], "test.ok", {"tag": "critical"}, priority="critical")
    while await jobs.run_due(None, limit=1):
        pass
    assert ran[-3:] == ["critical", "normal", "background"]

    jid = await jobs.enqueue(u["ws"], "test.boom", {}, max_attempts=2)
    await jobs.run_due(None)
    async with db.tx() as conn:
        j = await conn.fetchrow("SELECT * FROM job_queue WHERE id=$1", jid)
        assert j["status"] == "queued" and j["attempts"] == 1 and j["run_after"] > j["created_at"]
        await conn.execute("UPDATE job_queue SET run_after=now() WHERE id=$1", jid)
    await jobs.run_due(None)
    async with db.tx() as conn:
        j = await conn.fetchrow("SELECT * FROM job_queue WHERE id=$1", jid)
    assert j["status"] == "failed" and "boom" in j["last_error"]

    with pytest.raises(ValueError):
        await jobs.enqueue(u["ws"], "no.such.kind")
