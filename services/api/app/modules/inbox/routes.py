"""Unified inbox: WhatsApp + email conversations linked to CRM contacts, with
communication policy (opt-in/opt-out, WhatsApp 24-hour window), AI reply drafts with
human approval, and an optional auto-reply mode gated by an admin switch."""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, EmailStr, Field

from app.core import audit, db, events, jobs, permissions
from app.core.deps import WorkspaceAccess, client_ip, resolve_role, workspace_access
from app.core.security import new_opaque_token, sha256
from app.llm.gateway import AllProvidersFailed, DeferToQueue
from app.modules.crm.common import normalize_phone, row_out
from app.modules.inbox import transports

log = logging.getLogger("growbiz.inbox")

permissions.register("inbox.read", "agent")
permissions.register("inbox.reply", "agent")
permissions.register("inbox.configure", "admin")

router = APIRouter(tags=["inbox"])
WA_WINDOW = timedelta(hours=24)
STOP_WORDS = {"stop", "unsubscribe", "opt out", "optout", "band karo"}


def setup_module(app) -> None:
    events.subscribe("inbox.message.received", _maybe_auto_reply)


# ============================================================================ channels
class ChannelIn(BaseModel):
    type: Literal["whatsapp", "email"]
    name: str = Field(min_length=1, max_length=80)
    mode: Literal["sandbox", "live"] = "sandbox"
    address: str = Field(min_length=3, max_length=200, description="WhatsApp phone_number_id, or the email address")
    config: dict[str, Any] = {}
    secret_ref: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{2,80}$",
                                   description="Name of the env/vault secret holding the token or SMTP password")


@router.post("/workspaces/{workspace_id}/inbox/channels", status_code=201)
async def create_channel(body: ChannelIn, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("inbox.configure")
    if body.mode == "live" and not body.secret_ref:
        raise HTTPException(422, "A live channel needs secret_ref (the token or SMTP password stays in the vault)")
    forbidden = {"token", "password", "secret", "api_key", "access_token"}
    if forbidden & {k.lower() for k in body.config}:
        raise HTTPException(422, "Put secrets in the vault and reference them with secret_ref, never in config")
    token = token_hash = None
    if body.type == "email":
        token, token_hash = new_opaque_token()
    async with db.tenant_tx(acc.workspace_id) as conn:
        try:
            r = await conn.fetchrow(
                "INSERT INTO inbox_channels(workspace_id, type, name, mode, address, config, secret_ref, inbound_token_hash) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8) RETURNING *",
                acc.workspace_id, body.type, body.name, body.mode, body.address.strip(), body.config, body.secret_ref, token_hash,
            )
        except asyncpg.UniqueViolationError:
            raise HTTPException(409, "That number or address is already connected") from None
        await audit.record(conn, acc.workspace_id, "inbox.channel.created", actor_id=str(acc.user.id), target=str(r["id"]),
                           detail={"type": body.type, "mode": body.mode}, ip=client_ip(request))
    out = _channel_out(r)
    if token:
        out["inbound_webhook_path"] = f"/webhooks/email/{token}"  # shown once
    return out


def _channel_out(r) -> dict[str, Any]:
    o = row_out(r)
    o.pop("inbound_token_hash", None)
    return o


@router.get("/workspaces/{workspace_id}/inbox/channels")
async def list_channels(acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("inbox.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        return [_channel_out(r) for r in await conn.fetch("SELECT * FROM inbox_channels ORDER BY created_at")]


# ============================================================================ conversations
@router.get("/workspaces/{workspace_id}/inbox/conversations")
async def list_conversations(
    status_: Literal["open", "pending", "closed"] | None = Query(default=None, alias="status"),
    mine: bool = False,
    limit: int = 50,
    offset: int = 0,
    acc: WorkspaceAccess = Depends(workspace_access),
):
    acc.require("inbox.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        rows = await conn.fetch(
            "SELECT cv.*, ch.type AS channel_type, ch.name AS channel_name, "
            "  (ct.first_name || ' ' || coalesce(ct.last_name,'')) AS contact_name, ct.phone, ct.email, "
            "  (SELECT body FROM inbox_messages m WHERE m.conversation_id=cv.id AND m.status<>'draft' ORDER BY created_at DESC LIMIT 1) AS preview "
            "FROM inbox_conversations cv JOIN inbox_channels ch ON ch.id=cv.channel_id JOIN crm_contacts ct ON ct.id=cv.contact_id "
            "WHERE ($1::text IS NULL OR cv.status=$1) AND (NOT $2 OR cv.assignee_id=$3) "
            "ORDER BY cv.last_message_at DESC LIMIT $4 OFFSET $5",
            status_, mine, acc.user.id, min(max(limit, 1), 200), max(offset, 0),
        )
    return [row_out(r) for r in rows]


@router.get("/workspaces/{workspace_id}/inbox/conversations/{conversation_id}")
async def get_conversation(conversation_id: UUID, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("inbox.read")
    async with db.tenant_tx(acc.workspace_id) as conn:
        cv = row_out(await conn.fetchrow("SELECT * FROM inbox_conversations WHERE id=$1", conversation_id))
        cv["messages"] = [row_out(m) for m in await conn.fetch(
            "SELECT * FROM inbox_messages WHERE conversation_id=$1 AND status<>'discarded' ORDER BY created_at", conversation_id)]
        await conn.execute("UPDATE inbox_conversations SET unread_count=0 WHERE id=$1", conversation_id)
        cv["window_open"] = _window_open(cv)
    return cv


class ConversationPatch(BaseModel):
    status: Literal["open", "pending", "closed"] | None = None
    assignee_id: UUID | None = None
    ai_mode: Literal["off", "draft", "auto"] | None = None


@router.patch("/workspaces/{workspace_id}/inbox/conversations/{conversation_id}")
async def update_conversation(conversation_id: UUID, body: ConversationPatch, request: Request,
                              acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("inbox.reply")
    ch = body.model_dump(exclude_unset=True)
    if not ch:
        raise HTTPException(400, "Nothing to update")
    if ch.get("assignee_id") and not await resolve_role(ch["assignee_id"], acc.workspace_id):
        raise HTTPException(422, "Assignee must be a member of this workspace")
    if ch.get("ai_mode") == "auto":
        acc.require("inbox.configure")  # only admins can let AI send on its own
    cols = list(ch)
    sets = ", ".join(f"{c}=${i + 2}" for i, c in enumerate(cols))
    async with db.tenant_tx(acc.workspace_id) as conn:
        r = await conn.fetchrow(f"UPDATE inbox_conversations SET {sets} WHERE id=$1 RETURNING *",  # nosec B608 - whitelisted cols
                                conversation_id, *[ch[c] for c in cols])
        if r and "ai_mode" in ch:
            await audit.record(conn, acc.workspace_id, "inbox.ai_mode_changed", actor_id=str(acc.user.id),
                               target=str(conversation_id), detail={"ai_mode": ch["ai_mode"]}, ip=client_ip(request))
    return row_out(r)


class StartIn(BaseModel):
    contact_id: UUID
    channel_id: UUID
    subject: str | None = None


@router.post("/workspaces/{workspace_id}/inbox/conversations", status_code=201)
async def start_conversation(body: StartIn, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("inbox.reply")
    async with db.tenant_tx(acc.workspace_id) as conn:
        chan = await conn.fetchrow("SELECT * FROM inbox_channels WHERE id=$1", body.channel_id)
        ct = await conn.fetchrow("SELECT * FROM crm_contacts WHERE id=$1", body.contact_id)
        if not chan or not ct:
            raise HTTPException(404, "Contact or channel not found")
        if chan["type"] == "whatsapp" and not ct["phone"]:
            raise HTTPException(422, "Contact has no phone number")
        if chan["type"] == "email" and not ct["email"]:
            raise HTTPException(422, "Contact has no email")
        cid = await _upsert_conversation(conn, acc.workspace_id, chan["id"], ct["id"], body.subject, inbound=False)
        return row_out(await conn.fetchrow("SELECT * FROM inbox_conversations WHERE id=$1", cid))


# ============================================================================ sending
class SendIn(BaseModel):
    body: str = Field(default="", max_length=4096)
    subject: str | None = Field(default=None, max_length=300)
    template: dict[str, Any] | None = Field(default=None, description='WhatsApp template: {"name": "...", "language": "en"}')


def _window_open(cv) -> bool:
    last = cv["last_inbound_at"]
    if isinstance(last, str):
        last = datetime.fromisoformat(last)
    return bool(last and datetime.now(timezone.utc) - last < WA_WINDOW)


async def _check_policy(conn, cv, chan, contact, msg: SendIn) -> None:
    """Communication policy. Raises 422 with a plain reason when a send isn't allowed."""
    if chan["type"] == "email":
        if contact["email_opt_out"]:
            raise HTTPException(422, "This contact unsubscribed from email")
        if not msg.body.strip():
            raise HTTPException(422, "Message is empty")
        return
    if msg.template:
        if not contact["whatsapp_opt_in"] and not _window_open(cv):
            raise HTTPException(422, "WhatsApp templates need the contact's opt-in")
        if not msg.template.get("name"):
            raise HTTPException(422, "Template needs a name")
        return
    if not msg.body.strip():
        raise HTTPException(422, "Message is empty")
    if not _window_open(cv):
        raise HTTPException(422, "WhatsApp's 24-hour reply window is closed; send an approved template instead")


async def _deliver(workspace_id: UUID, message_id: UUID) -> dict[str, Any]:
    """Send a queued message through its channel and record the outcome."""
    async with db.tenant_tx(workspace_id) as conn:
        m = await conn.fetchrow(
            "SELECT m.*, cv.contact_id, cv.channel_id, ct.phone, ct.email, "
            "  (SELECT external_id FROM inbox_messages x WHERE x.conversation_id=m.conversation_id AND x.direction='in' "
            "   ORDER BY created_at DESC LIMIT 1) AS reply_to "
            "FROM inbox_messages m JOIN inbox_conversations cv ON cv.id=m.conversation_id JOIN crm_contacts ct ON ct.id=cv.contact_id "
            "WHERE m.id=$1", message_id)
        chan = dict(await conn.fetchrow("SELECT * FROM inbox_channels WHERE id=$1", m["channel_id"]))
    out = transports.Outgoing(
        to=m["phone"] if chan["type"] == "whatsapp" else m["email"],
        body=m["body"], subject=m["subject"], template=m["template"], in_reply_to=m["reply_to"] if chan["type"] == "email" else None,
    )
    try:
        ext = await transports.send(chan, out)
        st, err = "sent", None
    except transports.TransportError as e:
        ext, st, err = None, "failed", str(e)
    async with db.tenant_tx(workspace_id) as conn:
        r = await conn.fetchrow(
            "UPDATE inbox_messages SET status=$2, external_id=$3, error=$4, sent_at=CASE WHEN $2='sent' THEN now() END "
            "WHERE id=$1 RETURNING *", message_id, st, ext, err)
        await conn.execute("UPDATE inbox_conversations SET last_message_at=now() WHERE id=$1", m["conversation_id"])
        if st == "sent":
            await conn.execute("INSERT INTO usage_records(workspace_id, meter, quantity, detail) VALUES ($1,'messages',1,$2)",
                               workspace_id, {"channel": chan["type"]})
            await conn.execute(
                "INSERT INTO crm_activities(workspace_id, type, subject, body, contact_id, actor_type, actor_id) VALUES ($1,$2,$3,$4,$5,$6,$7)",
                workspace_id, chan["type"], m["subject"] or f"{chan['type'].title()} sent", m["body"][:2000], m["contact_id"],
                "agent" if m["actor_type"] == "agent" else "user", m["actor_id"])
    await events.publish("inbox.message.sent" if st == "sent" else "inbox.message.failed",
                         {"workspace_id": str(workspace_id), "message_id": str(message_id)})
    return row_out(r)


async def _load(conn, conversation_id: UUID):
    cv = await conn.fetchrow("SELECT * FROM inbox_conversations WHERE id=$1", conversation_id)
    if not cv:
        raise HTTPException(404, "Conversation not found")
    chan = await conn.fetchrow("SELECT * FROM inbox_channels WHERE id=$1", cv["channel_id"])
    contact = await conn.fetchrow("SELECT * FROM crm_contacts WHERE id=$1", cv["contact_id"])
    return cv, chan, contact


@router.post("/workspaces/{workspace_id}/inbox/conversations/{conversation_id}/messages", status_code=201)
async def send_message(conversation_id: UUID, body: SendIn, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("inbox.reply")
    async with db.tenant_tx(acc.workspace_id) as conn:
        cv, chan, contact = await _load(conn, conversation_id)
        await _check_policy(conn, cv, chan, contact, body)
        mid = await conn.fetchval(
            "INSERT INTO inbox_messages(workspace_id, conversation_id, direction, kind, subject, body, template, status, actor_type, actor_id) "
            "VALUES ($1,$2,'out',$3,$4,$5,$6,'queued','user',$7) RETURNING id",
            acc.workspace_id, conversation_id, "template" if body.template else ("email" if chan["type"] == "email" else "text"),
            body.subject or (cv["subject"] and f"Re: {cv['subject']}"), body.body, body.template, str(acc.user.id))
    return await _deliver(acc.workspace_id, mid)


# ============================================================================ AI drafts
SYSTEM_PROMPT = """You are a sales assistant replying on behalf of {business} to a customer over {channel}.
Business profile: {profile}
Rules:
- Reply in the customer's language and tone. Be brief, warm and specific.
- Never invent prices, stock, delivery dates, certifications or discounts. If they are not in the
  business profile or the conversation, say you will confirm and get back shortly.
- Never promise anything legally binding. No links unless they appear in the profile.
- Output only the message text, with no preamble."""


async def _generate(workspace_id: UUID, conversation_id: UUID, llm, *, actor_type: str, actor_id: str | None) -> dict[str, Any]:
    async with db.tenant_tx(workspace_id) as conn:
        cv, chan, contact = await _load(conn, conversation_id)
        ws = await conn.fetchrow("SELECT name FROM workspaces WHERE id=$1", workspace_id)
        settings = await conn.fetchval("SELECT settings FROM workspace_settings WHERE workspace_id=$1", workspace_id) or {}
        deals = await conn.fetch("SELECT d.title, s.name AS stage, d.value, d.currency FROM crm_deals d JOIN crm_stages s ON s.id=d.stage_id "
                                 "WHERE d.contact_id=$1 AND d.status='open' LIMIT 5", contact["id"])
        hist = await conn.fetch("SELECT direction, body FROM inbox_messages WHERE conversation_id=$1 AND status NOT IN ('draft','discarded','failed') "
                                "ORDER BY created_at DESC LIMIT 12", conversation_id)
    profile = str(settings.get("business_profile", "Not provided."))[:4000]
    ctx = f"Customer: {contact['first_name']} {contact['last_name'] or ''}".strip()
    if deals:
        ctx += "\nOpen deals: " + "; ".join(f"{d['title']} ({d['stage']}, {d['currency']} {d['value']})" for d in deals)
    messages = [{"role": "system", "content": SYSTEM_PROMPT.format(business=ws["name"], channel=chan["type"], profile=profile)},
                {"role": "system", "content": ctx}]
    for h in reversed(hist):
        messages.append({"role": "user" if h["direction"] == "in" else "assistant", "content": h["body"][:3000]})
    if not hist or hist[0]["direction"] != "in":
        messages.append({"role": "user", "content": "(Write a short, polite follow-up message to this customer.)"})
    try:
        res = await llm.chat(messages, tier="smart", priority="critical", temperature=0.4, max_tokens=400)
    except (AllProvidersFailed, DeferToQueue) as e:
        raise HTTPException(503, f"AI is unavailable right now: {e}") from None
    async with db.tenant_tx(workspace_id) as conn:
        r = await conn.fetchrow(
            "INSERT INTO inbox_messages(workspace_id, conversation_id, direction, kind, subject, body, status, actor_type, actor_id, "
            "ai_generated, ai_meta) VALUES ($1,$2,'out',$3,$4,$5,'draft',$6,$7,true,$8) RETURNING *",
            workspace_id, conversation_id, "email" if chan["type"] == "email" else "text",
            cv["subject"] and f"Re: {cv['subject']}", res.text.strip(), actor_type, actor_id,
            {"provider": res.provider, "model": res.model, "usage": res.usage})
        tokens = (res.usage or {}).get("total_tokens")
        if tokens:
            await conn.execute("INSERT INTO usage_records(workspace_id, meter, quantity, detail) VALUES ($1,'llm_tokens',$2,$3)",
                               workspace_id, tokens, {"provider": res.provider, "purpose": "inbox_draft"})
    return row_out(r)


@router.post("/workspaces/{workspace_id}/inbox/conversations/{conversation_id}/ai-draft", status_code=201)
async def ai_draft(conversation_id: UUID, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("inbox.reply")
    return await _generate(acc.workspace_id, conversation_id, request.app.state.llm, actor_type="user", actor_id=str(acc.user.id))


class ApproveIn(BaseModel):
    body: str | None = Field(default=None, max_length=4096, description="Edited text, if changed")


@router.post("/workspaces/{workspace_id}/inbox/messages/{message_id}/approve")
async def approve_draft(message_id: UUID, body: ApproveIn, request: Request, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("inbox.reply")
    async with db.tenant_tx(acc.workspace_id) as conn:
        m = await conn.fetchrow("SELECT * FROM inbox_messages WHERE id=$1 AND status='draft' FOR UPDATE", message_id)
        if not m:
            raise HTTPException(404, "Draft not found")
        cv, chan, contact = await _load(conn, m["conversation_id"])
        text = body.body if body.body is not None else m["body"]
        await _check_policy(conn, cv, chan, contact, SendIn(body=text))
        await conn.execute("UPDATE inbox_messages SET body=$2, status='queued', approved_by=$3 WHERE id=$1", message_id, text, acc.user.id)
        await audit.record(conn, acc.workspace_id, "inbox.ai_draft.approved", actor_id=str(acc.user.id), target=str(message_id),
                           detail={"edited": text != m["body"]}, ip=client_ip(request))
    return await _deliver(acc.workspace_id, message_id)


@router.post("/workspaces/{workspace_id}/inbox/messages/{message_id}/discard", status_code=204)
async def discard_draft(message_id: UUID, acc: WorkspaceAccess = Depends(workspace_access)):
    acc.require("inbox.reply")
    async with db.tenant_tx(acc.workspace_id) as conn:
        if not await conn.fetchval("UPDATE inbox_messages SET status='discarded' WHERE id=$1 AND status='draft' RETURNING id", message_id):
            raise HTTPException(404, "Draft not found")


async def auto_reply(workspace_id: UUID, conversation_id: UUID, llm) -> dict[str, Any] | None:
    """AI sends on its own only when BOTH an admin enabled auto-reply for the workspace
    (settings.inbox.auto_reply_enabled) AND the conversation's ai_mode is 'auto', and
    only inside policy. Otherwise, in 'draft' mode, it leaves a draft for a human."""
    async with db.tenant_tx(workspace_id) as conn:
        mode = await conn.fetchval("SELECT ai_mode FROM inbox_conversations WHERE id=$1", conversation_id)
        settings = await conn.fetchval("SELECT settings FROM workspace_settings WHERE workspace_id=$1", workspace_id) or {}
    if mode not in ("draft", "auto"):
        return None
    draft = await _generate(workspace_id, conversation_id, llm, actor_type="agent", actor_id="inbox-agent")
    if mode != "auto" or not (settings.get("inbox") or {}).get("auto_reply_enabled"):
        return draft
    async with db.tenant_tx(workspace_id) as conn:
        cv, chan, contact = await _load(conn, conversation_id)
        try:
            await _check_policy(conn, cv, chan, contact, SendIn(body=draft["body"]))
        except HTTPException:
            return draft
        await conn.execute("UPDATE inbox_messages SET status='queued' WHERE id=$1", UUID(draft["id"]))
        await audit.record(conn, workspace_id, "inbox.ai_auto_reply", actor_type="agent", actor_id="inbox-agent", target=draft["id"])
    return await _deliver(workspace_id, UUID(draft["id"]))


async def _maybe_auto_reply(_event: str, payload: dict[str, Any]) -> None:
    if payload.get("opted_out"):
        return
    # Customer replies are critical priority on the durable job queue (worker process).
    await jobs.enqueue(payload["workspace_id"], "inbox.auto_reply", {"conversation_id": payload["conversation_id"]},
                       priority="critical", max_attempts=3)


async def _auto_reply_job(workspace_id: UUID, payload: dict[str, Any], ctx) -> None:
    try:
        await auto_reply(workspace_id, UUID(payload["conversation_id"]), ctx.llm)
    except HTTPException as e:  # AI unavailable: retried by the queue
        raise RuntimeError(e.detail) from None


jobs.register("inbox.auto_reply", _auto_reply_job)


# ============================================================================ inbound
async def _upsert_conversation(conn, workspace_id, channel_id, contact_id, subject, *, inbound: bool) -> UUID:
    return await conn.fetchval(
        "INSERT INTO inbox_conversations(workspace_id, channel_id, contact_id, subject, last_inbound_at, unread_count) "
        "VALUES ($1,$2,$3,$4, CASE WHEN $5 THEN now() END, CASE WHEN $5 THEN 1 ELSE 0 END) "
        "ON CONFLICT (channel_id, contact_id) DO UPDATE SET "
        "  last_inbound_at = CASE WHEN $5 THEN now() ELSE inbox_conversations.last_inbound_at END, "
        "  unread_count = inbox_conversations.unread_count + CASE WHEN $5 THEN 1 ELSE 0 END, "
        "  status = CASE WHEN $5 THEN 'open' ELSE inbox_conversations.status END, "
        "  subject = coalesce(inbox_conversations.subject, EXCLUDED.subject), last_message_at = now() "
        "RETURNING id",
        workspace_id, channel_id, contact_id, subject, inbound)


async def _find_or_create_contact(conn, workspace_id, *, phone=None, email=None, name=None, source: str) -> UUID:
    cid = await conn.fetchval(
        "SELECT id FROM crm_contacts WHERE ($1::text IS NOT NULL AND phone=$1) OR ($2::citext IS NOT NULL AND email=$2) LIMIT 1", phone, email)
    if cid:
        return cid
    first, _, last = (name or phone or email or "Unknown").partition(" ")
    cid = await conn.fetchval(
        "INSERT INTO crm_contacts(workspace_id, first_name, last_name, phone, email, source, whatsapp_opt_in) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7) RETURNING id",
        workspace_id, first[:100], last[:100] or None, phone, email, source, phone is not None)  # messaging us first = opt-in
    await events.publish("crm.contact.created", {"workspace_id": str(workspace_id), "contact_id": str(cid), "lifecycle": "lead",
                                                 "source": source})
    return cid


async def _receive(workspace_id: UUID, channel_id: UUID, *, phone=None, email=None, name=None, subject=None, body: str,
                   external_id: str | None, kind="text", media=None, source: str) -> UUID | None:
    async with db.tenant_tx(workspace_id) as conn:
        if external_id and await conn.fetchval("SELECT 1 FROM inbox_messages WHERE external_id=$1", external_id):
            return None  # duplicate webhook delivery
        contact_id = await _find_or_create_contact(conn, workspace_id, phone=phone, email=email, name=name, source=source)
        conv_id = await _upsert_conversation(conn, workspace_id, channel_id, contact_id, subject, inbound=True)
        await conn.execute(
            "INSERT INTO inbox_messages(workspace_id, conversation_id, direction, kind, subject, body, media, external_id, status, "
            "actor_type) VALUES ($1,$2,'in',$3,$4,$5,$6,$7,'received','contact')",
            workspace_id, conv_id, kind, subject, body, media, external_id)
        opted_out = body.strip().lower() in STOP_WORDS
        if opted_out:
            col = "whatsapp_opt_in=false" if phone else "email_opt_out=true"
            await conn.execute(f"UPDATE crm_contacts SET {col} WHERE id=$1", contact_id)  # nosec B608 - constant
            await conn.execute("UPDATE inbox_conversations SET ai_mode='off' WHERE id=$1", conv_id)
            await audit.record(conn, workspace_id, "inbox.contact_opted_out", actor_type="system", target=str(contact_id))
    await events.publish("inbox.message.received", {"workspace_id": str(workspace_id), "conversation_id": str(conv_id),
                                                    "contact_id": str(contact_id), "opted_out": opted_out})
    return conv_id


def _verify_meta_signature(raw: bytes, header: str | None) -> None:
    secret = os.environ.get("WHATSAPP_APP_SECRET")
    if not secret:
        raise HTTPException(503, "WhatsApp webhook is not configured")
    expected = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not header or not hmac.compare_digest(expected, header):
        raise HTTPException(401, "Bad signature")


@router.get("/webhooks/whatsapp")
async def whatsapp_verify(mode: str = Query(alias="hub.mode"), token: str = Query(alias="hub.verify_token"),
                          challenge: str = Query(alias="hub.challenge")):
    expected = os.environ.get("WHATSAPP_VERIFY_TOKEN")
    if mode == "subscribe" and expected and hmac.compare_digest(token, expected):
        return Response(challenge, media_type="text/plain")
    raise HTTPException(403, "Verification failed")


@router.post("/webhooks/whatsapp")
async def whatsapp_webhook(request: Request):
    raw = await request.body()
    _verify_meta_signature(raw, request.headers.get("X-Hub-Signature-256"))
    data = await request.json()
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            v = change.get("value", {})
            pnid = (v.get("metadata") or {}).get("phone_number_id")
            if not pnid:
                continue
            async with db.tx() as conn:
                route = await conn.fetchrow("SELECT * FROM inbox_route_whatsapp($1)", pnid)
            if not route:
                log.warning("WhatsApp webhook for unknown phone_number_id")
                continue
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in v.get("contacts", [])}
            for m in v.get("messages", []):
                t = m.get("type", "text")
                if t == "text":
                    body = (m.get("text") or {}).get("body", "")
                elif t == "button":
                    body = (m.get("button") or {}).get("text", "")
                elif t == "interactive":
                    it = m.get("interactive") or {}
                    body = (it.get("button_reply") or it.get("list_reply") or {}).get("title", "")
                else:
                    body = (m.get(t) or {}).get("caption") or f"[{t}]"
                try:
                    phone = normalize_phone("+" + m["from"])
                except HTTPException:
                    continue
                await _receive(route["workspace_id"], route["channel_id"], phone=phone, name=names.get(m["from"]), body=body,
                               external_id=m.get("id"), kind="text" if t in ("text", "button", "interactive") else "media",
                               media=None if t in ("text", "button", "interactive") else {"type": t, **(m.get(t) or {})},
                               source="whatsapp")
            for s in v.get("statuses", []):
                st = s.get("status")
                if st in ("sent", "delivered", "read", "failed"):
                    async with db.tenant_tx(route["workspace_id"]) as conn:
                        err = (s.get("errors") or [{}])[0].get("title") if st == "failed" else None
                        await conn.execute(
                            "UPDATE inbox_messages SET status=$2, error=coalesce($3, error) WHERE external_id=$1 AND direction='out' "
                            "AND (array_position(ARRAY['queued','sent','delivered','read'], status) "
                            "     < array_position(ARRAY['queued','sent','delivered','read'], $2) OR $2='failed')",
                            s.get("id"), st, err)
    return {"ok": True}  # always 200 so Meta doesn't retry valid-but-ignored payloads


class EmailInbound(BaseModel):
    from_email: EmailStr = Field(alias="from")
    from_name: str | None = None
    subject: str | None = None
    text: str = ""
    message_id: str | None = None


@router.post("/webhooks/email/{token}")
async def email_webhook(token: str, body: EmailInbound):
    """Inbound email in a simple JSON shape. Point your provider's inbound-parse /
    forwarding (SendGrid, Mailgun, Postmark, SES, Cloudflare Email Workers) here."""
    async with db.tx() as conn:
        route = await conn.fetchrow("SELECT * FROM inbox_route_email($1)", sha256(token))
    if not route:
        raise HTTPException(404, "Unknown inbox")
    await _receive(route["workspace_id"], route["channel_id"], email=str(body.from_email), name=body.from_name,
                   subject=body.subject, body=body.text[:20000], external_id=body.message_id, kind="email", source="email")
    return {"ok": True}

