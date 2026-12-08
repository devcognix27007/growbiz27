import asyncio
import os
import uuid

import asyncpg
import httpx
import pytest
import pytest_asyncio

ADMIN_URL = os.environ.get("TEST_ADMIN_DATABASE_URL", "postgresql://postgres@localhost:5432/postgres")
APP_PW = "app-test-pw"


@pytest.fixture(scope="session")
def database():
    name = f"growbiz_test_{uuid.uuid4().hex[:8]}"
    base = ADMIN_URL.rsplit("/", 1)[0]

    async def setup():
        c = await asyncpg.connect(ADMIN_URL)
        await c.execute(f'CREATE DATABASE "{name}"')
        await c.close()
        from app.core.migrate import migrate
        await migrate(f"{base}/{name}", APP_PW)

    asyncio.run(setup())
    host = base.split("@")[-1]
    os.environ["DATABASE_URL"] = f"postgresql://growbiz_app:{APP_PW}@{host}/{name}"
    os.environ.setdefault("JWT_SECRET", "test-secret-test-secret-test-secret-123")
    yield os.environ["DATABASE_URL"]

    async def teardown():
        c = await asyncpg.connect(ADMIN_URL)
        await c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await c.close()

    asyncio.run(teardown())


@pytest_asyncio.fixture
async def client(database):
    from app.core import db
    from app.core.config import get_settings
    from app.llm.gateway import LLMGateway
    from app.main import app

    await db.connect(database)
    app.state.llm = LLMGateway.from_yaml(get_settings().llm_providers_file)
    from app.core import jobs
    jobs.set_llm_source(lambda: app.state.llm)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c
    await db.close()


async def signup(client, email=None, org_type="business", org_name="Acme Exports"):
    email = email or f"{uuid.uuid4().hex[:8]}@example.com"
    r = await client.post("/auth/register", json={
        "email": email, "password": "Str0ngPassw0rd", "name": "Test User",
        "org_name": org_name, "org_type": org_type,
    })
    assert r.status_code == 201, r.text
    tok = r.json()
    h = {"Authorization": f"Bearer {tok['access_token']}"}
    me = (await client.get("/auth/me", headers=h)).json()
    return {"email": email, "headers": h, "tokens": tok, "ws": me["workspaces"][0]["id"], "me": me}
