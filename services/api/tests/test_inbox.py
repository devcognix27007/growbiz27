import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from app.llm.gateway import ChatResult
from tests.conftest import signup

pytestmark = pytest.mark.asyncio
SECRET = "wa-app-secret-test"
os.environ["WHATSAPP_APP_SECRET"] = SECRET
os.environ["WHATSAPP_VERIFY_TOKEN"] = "verify-me"
os.environ["GROWBIZ_SYNC_EVENTS"] = "1"


class FakeLLM:
    def __init__(self):
        self.calls = []

    async def chat(self, messages, **kw):
        self.calls.append((messages, kw))
        return ChatResult(text="Namaste! Thank you for your enquiry. I'll confirm the price shortly.", provider="fake",
                          model="fake-1", usage={"total_tokens": 42})

    def status(self):
        return []


@pytest.fixture
def llm(client):
    from app.main import app
    old = app.state.llm
    app.state.llm = FakeLLM()
    yield app.state.llm
    app.state.llm = old


def wa_payload(pnid, wa_from, text, msg_id, name="Ravi Patil"):
    return {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": {
        "messaging_product": "whatsapp", "metadata": {"phone_number_id": pnid},
        "contacts": [{"profile": {"name": name}, "wa_id": wa_from}],
        "messages": [{"from": wa_from, "id": msg_id, "type": "text", "text": {"body": text}}]}}]}]}


async def post_wa(client, payload, secret=SECRET):
    raw = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return await client.post("/webhooks/whatsapp", content=raw, headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"})


async def setup_wa(client, pnid="1000001"):
    u = await signup(client)
    r = await client.post(f"/workspaces/{u['ws']}/inbox/channels", headers=u["headers"],
                          json={"type": "whatsapp", "name": "Sales WhatsApp", "address": pnid})
    assert r.status_code == 201, r.text
    return u, r.json()


async def test_webhook_verify(client):
    ok = await client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "42"})
    assert ok.status_code == 200 and ok.text == "42"
    bad = await client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "x", "hub.challenge": "42"})
    assert bad.status_code == 403


async def test_bad_signature_rejected(client):
    await setup_wa(client, "1000002")
    r = await post_wa(client, wa_payload("1000002", "919845000001", "hi", "wamid.bad"), secret="wrong")
    assert r.status_code == 401


async def test_inbound_creates_lead_conversation_and_draft(client, llm):
    u, ch = await setup_wa(client, "1000003")
    assert (await post_wa(client, wa_payload("1000003", "919845000002", "Price for 20 tons cotton yarn?", "wamid.A1"))).status_code == 200
    # duplicate delivery is ignored
    await post_wa(client, wa_payload("1000003", "919845000002", "Price for 20 tons cotton yarn?", "wamid.A1"))
    convs = (await client.get(f"/workspaces/{u['ws']}/inbox/conversations", headers=u["headers"])).json()
    assert len(convs) == 1 and convs[0]["contact_name"].strip() == "Ravi Patil" and convs[0]["phone"] == "+919845000002"
    cv = (await client.get(f"/workspaces/{u['ws']}/inbox/conversations/{convs[0]['id']}", headers=u["headers"])).json()
    assert cv["window_open"] is True
    # default ai_mode=draft: AI left a draft, nothing sent
    msgs = cv["messages"]
    assert [m["status"] for m in msgs] == ["received", "draft"] and msgs[1]["ai_generated"]
    assert llm.calls and llm.calls[0][1]["priority"] == "critical"
    # contact landed in CRM as a WhatsApp lead
    contacts = (await client.get(f"/workspaces/{u['ws']}/crm/contacts", headers=u["headers"])).json()
    assert contacts["items"][0]["source"] == "whatsapp" and contacts["items"][0]["whatsapp_opt_in"]
    # human edits + approves -> sent through sandbox
    from app.modules.inbox.transports import SANDBOX_OUTBOX
    n = len(SANDBOX_OUTBOX)
    sent = await client.post(f"/workspaces/{u['ws']}/inbox/messages/{msgs[1]['id']}/approve", headers=u["headers"],
                             json={"body": "Namaste Ravi ji, sharing the quote within the hour."})
    assert sent.status_code == 200 and sent.json()["status"] == "sent"
    assert SANDBOX_OUTBOX[n]["to"] == "+919845000002"
    # delivery status webhook advances the message
    st = {"entry": [{"changes": [{"value": {"metadata": {"phone_number_id": "1000003"},
                                            "statuses": [{"id": sent.json()["external_id"], "status": "read"}]}}]}]}
    await post_wa(client, st)
    cv = (await client.get(f"/workspaces/{u['ws']}/inbox/conversations/{convs[0]['id']}", headers=u["headers"])).json()
    assert cv["messages"][-1]["status"] == "read"
    usage = (await client.get(f"/workspaces/{u['ws']}/usage", headers=u["headers"])).json()
    assert usage["messages"] == 1 and usage["llm_tokens"] == 42


async def test_24h_window_and_templates(client, database):
    u, ch = await setup_wa(client, "1000004")
    ct = (await client.post(f"/workspaces/{u['ws']}/crm/contacts", headers=u["headers"],
                            json={"first_name": "Meena", "phone": "9845000003"})).json()
    cv = (await client.post(f"/workspaces/{u['ws']}/inbox/conversations", headers=u["headers"],
                            json={"contact_id": ct["id"], "channel_id": ch["id"]})).json()
    url = f"/workspaces/{u['ws']}/inbox/conversations/{cv['id']}/messages"
    # no inbound yet: free text blocked, template blocked without opt-in
    assert (await client.post(url, headers=u["headers"], json={"body": "Hi"})).status_code == 422
    assert (await client.post(url, headers=u["headers"], json={"template": {"name": "intro"}})).status_code == 422
    await client.patch(f"/workspaces/{u['ws']}/crm/contacts/{ct['id']}", headers=u["headers"], json={"whatsapp_opt_in": True})
    r = await client.post(url, headers=u["headers"], json={"template": {"name": "intro", "language": "en"}})
    assert r.status_code == 201 and r.json()["kind"] == "template"
    # an inbound older than 24h keeps the window closed
    import asyncpg
    conn = await asyncpg.connect(database)
    async with conn.transaction():
        await conn.execute("SELECT set_config('app.workspace_id', $1, true)", u["ws"])
        await conn.execute("UPDATE inbox_conversations SET last_inbound_at=$1", datetime.now(timezone.utc) - timedelta(hours=25))
    await conn.close()
    assert (await client.post(url, headers=u["headers"], json={"body": "Hi"})).status_code == 422


async def test_stop_opts_out_and_disables_ai(client, llm):
    u, ch = await setup_wa(client, "1000005")
    await post_wa(client, wa_payload("1000005", "919845000004", "STOP", "wamid.S1"))
    convs = (await client.get(f"/workspaces/{u['ws']}/inbox/conversations", headers=u["headers"])).json()
    assert convs[0]["ai_mode"] == "off"
    contact = (await client.get(f"/workspaces/{u['ws']}/crm/contacts", headers=u["headers"])).json()["items"][0]
    assert contact["whatsapp_opt_in"] is False
    assert llm.calls == []


async def test_auto_reply_needs_admin_switch(client, llm):
    u, ch = await setup_wa(client, "1000006")
    await post_wa(client, wa_payload("1000006", "919845000005", "Hello", "wamid.B1"))
    cid = (await client.get(f"/workspaces/{u['ws']}/inbox/conversations", headers=u["headers"])).json()[0]["id"]
    await client.patch(f"/workspaces/{u['ws']}/inbox/conversations/{cid}", headers=u["headers"], json={"ai_mode": "auto"})
    # workspace switch off: still only drafts
    await post_wa(client, wa_payload("1000006", "919845000005", "Any update?", "wamid.B2"))
    msgs = (await client.get(f"/workspaces/{u['ws']}/inbox/conversations/{cid}", headers=u["headers"])).json()["messages"]
    assert not any(m["status"] == "sent" for m in msgs)
    # admin turns it on: AI replies by itself
    await client.put(f"/workspaces/{u['ws']}/settings", headers=u["headers"], json={"settings": {"inbox": {"auto_reply_enabled": True}}})
    await post_wa(client, wa_payload("1000006", "919845000005", "Hello again", "wamid.B3"))
    msgs = (await client.get(f"/workspaces/{u['ws']}/inbox/conversations/{cid}", headers=u["headers"])).json()["messages"]
    assert msgs[-1]["status"] == "sent" and msgs[-1]["actor_type"] == "agent"
    audit = (await client.get(f"/workspaces/{u['ws']}/audit", headers=u["headers"])).json()
    assert any(a["action"] == "inbox.ai_auto_reply" for a in audit)


async def test_email_inbound_and_reply(client, llm):
    u = await signup(client)
    r = await client.post(f"/workspaces/{u['ws']}/inbox/channels", headers=u["headers"],
                          json={"type": "email", "name": "Sales mail", "address": "sales@example.in"})
    path = r.json()["inbound_webhook_path"]
    assert (await client.post("/webhooks/email/wrong-token", json={"from": "a@b.com", "text": "x"})).status_code == 404
    ok = await client.post(path, json={"from": "buyer@importer.de", "from_name": "Hans Weber", "subject": "Enquiry: castings",
                                       "text": "Please send your catalogue.", "message_id": "<m1@importer.de>"})
    assert ok.status_code == 200
    cid = (await client.get(f"/workspaces/{u['ws']}/inbox/conversations", headers=u["headers"])).json()[0]["id"]
    sent = await client.post(f"/workspaces/{u['ws']}/inbox/conversations/{cid}/messages", headers=u["headers"],
                             json={"body": "Catalogue attached."})
    assert sent.json()["status"] == "sent" and sent.json()["subject"] == "Re: Enquiry: castings"
    from app.modules.inbox.transports import SANDBOX_OUTBOX
    assert SANDBOX_OUTBOX[-1]["in_reply_to"] == "<m1@importer.de>"


async def test_secrets_never_in_config_and_live_needs_secret_ref(client):
    u = await signup(client)
    h = u["headers"]
    url = f"/workspaces/{u['ws']}/inbox/channels"
    assert (await client.post(url, headers=h, json={"type": "whatsapp", "name": "x", "address": "777",
                                                    "config": {"access_token": "EAAG..."}})).status_code == 422
    assert (await client.post(url, headers=h, json={"type": "whatsapp", "name": "x", "address": "777", "mode": "live"})).status_code == 422


async def test_inbox_cross_tenant(client):
    a, cha = await setup_wa(client, "1000007")
    b = await signup(client)
    await post_wa(client, wa_payload("1000007", "919845000006", "secret order", "wamid.C1"))
    cid = (await client.get(f"/workspaces/{a['ws']}/inbox/conversations", headers=a["headers"])).json()[0]["id"]
    assert (await client.get(f"/workspaces/{b['ws']}/inbox/conversations/{cid}", headers=b["headers"])).status_code == 404
    assert (await client.get(f"/workspaces/{b['ws']}/inbox/conversations", headers=b["headers"])).json() == []
    # B cannot claim A's WhatsApp number
    r = await client.post(f"/workspaces/{b['ws']}/inbox/channels", headers=b["headers"],
                          json={"type": "whatsapp", "name": "x", "address": "1000007"})
    assert r.status_code == 409
