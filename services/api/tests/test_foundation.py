import asyncpg
import pytest

from tests.conftest import signup

pytestmark = pytest.mark.asyncio


async def test_health(client):
    assert (await client.get("/health")).json() == {"status": "ok"}


async def test_register_login_me(client):
    u = await signup(client)
    assert u["me"]["workspaces"][0]["role"] == "owner"
    r = await client.post("/auth/login", json={"email": u["email"], "password": "Str0ngPassw0rd"})
    assert r.status_code == 200 and r.json()["access_token"]
    assert (await client.post("/auth/register", json={
        "email": u["email"], "password": "Str0ngPassw0rd", "name": "x", "org_name": "y"})).status_code == 409


async def test_weak_password_rejected(client):
    for pw in ("abcdefghijk", "12345678901", "short1"):
        r = await client.post("/auth/register", json={"email": "w@example.com", "password": pw, "name": "x", "org_name": "y"})
        assert r.status_code == 422


async def test_unauthenticated_and_bad_token(client):
    assert (await client.get("/auth/me")).status_code == 401
    assert (await client.get("/auth/me", headers={"Authorization": "Bearer nope"})).status_code == 401


async def test_lockout_after_failed_logins(client):
    u = await signup(client)
    for _ in range(5):
        r = await client.post("/auth/login", json={"email": u["email"], "password": "wrong-Passw0rd"})
        assert r.status_code == 401
    r = await client.post("/auth/login", json={"email": u["email"], "password": "Str0ngPassw0rd"})
    assert r.status_code == 429


async def test_refresh_rotation_and_reuse_detection(client):
    u = await signup(client)
    rt = u["tokens"]["refresh_token"]
    r1 = await client.post("/auth/refresh", json={"refresh_token": rt})
    assert r1.status_code == 200
    new_rt = r1.json()["refresh_token"]
    # reusing the old token signs out everywhere
    assert (await client.post("/auth/refresh", json={"refresh_token": rt})).status_code == 401
    assert (await client.post("/auth/refresh", json={"refresh_token": new_rt})).status_code == 401


async def test_tenant_isolation_api(client):
    a = await signup(client, org_name="A Corp")
    b = await signup(client, org_name="B Corp")
    # B cannot see A's workspace, members or audit — and gets 404, not 403
    for path in ("", "/members", "/audit"):
        assert (await client.get(f"/workspaces/{a['ws']}{path}", headers=b["headers"])).status_code == 404
    audit = (await client.get(f"/workspaces/{a['ws']}/audit", headers=a["headers"])).json()
    assert [e["action"] for e in audit] == ["org.created"]


async def test_rls_blocks_cross_tenant_rows_at_db_level(client, database):
    a = await signup(client, org_name="A Corp")
    b = await signup(client, org_name="B Corp")
    conn = await asyncpg.connect(database)  # app role, not owner: RLS enforced
    try:
        # No workspace set: sees nothing
        assert await conn.fetchval("SELECT count(*) FROM audit_log") == 0
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.workspace_id', $1, true)", b["ws"])
            rows = await conn.fetch("SELECT workspace_id FROM audit_log")
            assert rows and all(str(r["workspace_id"]) == b["ws"] for r in rows)
            # Writing into another tenant is refused by the policy
            with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                await conn.execute(
                    "INSERT INTO usage_records(workspace_id, meter, quantity) VALUES ($1, 'llm_tokens', 1)",
                    __import__("uuid").UUID(a["ws"]),
                )
        # Audit log is append-only for the app role
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.workspace_id', $1, true)", a["ws"])
            with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
                await conn.execute("DELETE FROM audit_log")
    finally:
        await conn.close()


async def test_invite_accept_and_roles(client):
    owner = await signup(client)
    r = await client.post(f"/workspaces/{owner['ws']}/invitations", headers=owner["headers"], json={"email": "rep@example.com", "role": "agent"})
    assert r.status_code == 201
    token = r.json()["token"]
    rep = await signup(client, email="rep@example.com", org_name="Rep's own")
    # wrong user cannot accept
    other = await signup(client)
    assert (await client.post("/invitations/accept", headers=other["headers"], json={"token": token})).status_code == 403
    assert (await client.post("/invitations/accept", headers=rep["headers"], json={"token": token})).status_code == 200
    assert (await client.post("/invitations/accept", headers=rep["headers"], json={"token": token})).status_code == 400
    members = (await client.get(f"/workspaces/{owner['ws']}/members", headers=owner["headers"])).json()
    assert {m["role"] for m in members} == {"owner", "agent"}
    # agent can read but cannot invite, view audit, or change settings
    assert (await client.get(f"/workspaces/{owner['ws']}", headers=rep["headers"])).status_code == 200
    assert (await client.post(f"/workspaces/{owner['ws']}/invitations", headers=rep["headers"], json={"email": "x@example.com", "role": "viewer"})).status_code == 403
    assert (await client.get(f"/workspaces/{owner['ws']}/audit", headers=rep["headers"])).status_code == 403
    assert (await client.put(f"/workspaces/{owner['ws']}/settings", headers=rep["headers"], json={"settings": {}})).status_code == 403
    # owner promotes agent to manager -> can view audit now
    rep_id = next(m["id"] for m in members if m["role"] == "agent")
    assert (await client.patch(f"/workspaces/{owner['ws']}/members/{rep_id}", headers=owner["headers"], json={"role": "manager"})).status_code == 200
    assert (await client.get(f"/workspaces/{owner['ws']}/audit", headers=rep["headers"])).status_code == 200


async def test_agency_client_workspaces(client):
    agency = await signup(client, org_type="agency", org_name="Growth Agency")
    biz = await signup(client, org_type="business")
    assert (await client.post(f"/workspaces/{biz['ws']}/clients", headers=biz["headers"], json={"name": "X"})).status_code == 400
    r = await client.post(f"/workspaces/{agency['ws']}/clients", headers=agency["headers"], json={"name": "Belagavi Sugars", "industry_pack": "manufacturer"})
    assert r.status_code == 201
    cid = r.json()["id"]
    # agency owner reaches the client workspace as admin (via agency)
    w = (await client.get(f"/workspaces/{cid}", headers=agency["headers"])).json()
    assert w["kind"] == "client" and w["your_role"] == "admin"
    me = (await client.get("/auth/me", headers=agency["headers"])).json()
    assert {x["name"] for x in me["workspaces"]} == {"Growth Agency", "Belagavi Sugars"}
    # outsiders cannot
    assert (await client.get(f"/workspaces/{cid}", headers=biz["headers"])).status_code == 404
    # client-of-client is not allowed
    assert (await client.post(f"/workspaces/{cid}/clients", headers=agency["headers"], json={"name": "Y"})).status_code == 400


async def test_llm_status_requires_login(client):
    assert (await client.get("/llm/status")).status_code == 401
    u = await signup(client)
    st = (await client.get("/llm/status", headers=u["headers"])).json()
    assert any(p["provider"] == "ollama-local" for p in st)
