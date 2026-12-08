"""Channel transports. Each sends one message and returns the provider's message id.

- WhatsApp: Meta WhatsApp Cloud API (graph.facebook.com).
- Email: SMTP (works with Gmail/Workspace, Zoho, Outlook/365, Amazon SES, any host).
- Sandbox: channels in `sandbox` mode never leave the server; messages are recorded
  in SANDBOX_OUTBOX so the whole flow can be tested before Meta/SMTP are connected.

Secrets come from the environment/vault by the channel's `secret_ref` name and are
never stored in the database or logged.
"""
from __future__ import annotations

import asyncio
import os
import smtplib
import ssl
import uuid
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any

import httpx

GRAPH_VERSION = os.environ.get("WHATSAPP_GRAPH_VERSION", "v21.0")
SANDBOX_OUTBOX: list[dict[str, Any]] = []


class TransportError(RuntimeError):
    pass


@dataclass
class Outgoing:
    to: str                     # E.164 phone or email address
    body: str = ""
    subject: str | None = None
    template: dict[str, Any] | None = None  # {"name": "...", "language": "en", "components": [...]}
    in_reply_to: str | None = None


def _secret(ref: str | None) -> str:
    if not ref:
        raise TransportError("Channel has no secret configured")
    val = os.environ.get(ref)
    if not val:
        raise TransportError(f"Secret {ref} is not set in the environment/vault")
    return val


async def send(channel: dict[str, Any], msg: Outgoing) -> str:
    if channel["mode"] == "sandbox":
        ext = f"sandbox-{uuid.uuid4().hex}"
        SANDBOX_OUTBOX.append({"channel_id": str(channel["id"]), "external_id": ext, **msg.__dict__})
        return ext
    if channel["type"] == "whatsapp":
        return await _send_whatsapp(channel, msg)
    return await asyncio.to_thread(_send_smtp, channel, msg)


async def _send_whatsapp(channel: dict[str, Any], msg: Outgoing) -> str:
    token = _secret(channel["secret_ref"])
    payload: dict[str, Any] = {"messaging_product": "whatsapp", "to": msg.to.lstrip("+")}
    if msg.template:
        payload |= {"type": "template", "template": {
            "name": msg.template["name"],
            "language": {"code": msg.template.get("language", "en")},
            **({"components": msg.template["components"]} if msg.template.get("components") else {}),
        }}
    else:
        payload |= {"type": "text", "text": {"preview_url": False, "body": msg.body}}
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(
            f"https://graph.facebook.com/{GRAPH_VERSION}/{channel['address']}/messages",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )
    if r.status_code >= 400:
        try:
            err = r.json().get("error", {}).get("message", r.text)
        except ValueError:
            err = r.text
        raise TransportError(f"WhatsApp {r.status_code}: {err[:300]}")
    return r.json()["messages"][0]["id"]


def _send_smtp(channel: dict[str, Any], msg: Outgoing) -> str:
    cfg = channel["config"] or {}
    password = _secret(channel["secret_ref"])
    m = EmailMessage()
    from_addr = channel["address"]
    m["From"] = f'{cfg.get("from_name", "")} <{from_addr}>'.strip()
    m["To"] = msg.to
    m["Subject"] = msg.subject or "(no subject)"
    mid = make_msgid(domain=from_addr.split("@")[-1])
    m["Message-ID"] = mid
    if msg.in_reply_to:
        m["In-Reply-To"] = msg.in_reply_to
        m["References"] = msg.in_reply_to
    m.set_content(msg.body)
    host, port = cfg.get("smtp_host"), int(cfg.get("smtp_port", 587))
    if not host:
        raise TransportError("smtp_host missing in channel config")
    user = cfg.get("smtp_user", from_addr)
    ctx = ssl.create_default_context()
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) as s:
                s.login(user, password)
                s.send_message(m)
        else:
            with smtplib.SMTP(host, port, timeout=20) as s:
                s.starttls(context=ctx)
                s.login(user, password)
                s.send_message(m)
    except (smtplib.SMTPException, OSError) as e:
        raise TransportError(f"SMTP: {e}") from None
    return mid
