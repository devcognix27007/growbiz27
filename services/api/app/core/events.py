"""In-process event bus. Modules publish domain events (lead.created,
message.received, member.invited...) and subscribe to others' events instead of
importing each other. Swap the transport for Redis Streams without touching modules."""
from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any, Awaitable, Callable

log = logging.getLogger("growbiz.events")
Handler = Callable[[str, dict[str, Any]], Awaitable[None]]
_subs: dict[str, list[Handler]] = defaultdict(list)


def subscribe(event: str, handler: Handler) -> None:
    _subs[event].append(handler)


async def publish(event: str, payload: dict[str, Any]) -> None:
    for h in _subs.get(event, []) + _subs.get("*", []):
        try:
            await h(event, payload)
        except Exception:  # one failing subscriber never breaks the publisher
            log.exception("event handler failed for %s", event)
