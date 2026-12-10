"""Connect the service to the live Hermes Matrix adapter.

Hermes calls ``wire(client, adapter)`` when the Matrix adapter connects. It
adds a reaction handler next to the built-in one and starts a task that runs
a sync when the cron script asks for one.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any, Optional

from .linear import LinearClient
from .service import OwnerQuestions
from .store import QuestionStore

logger = logging.getLogger("owner_questions")

STATE_DIR_NAME = "owner-questions"
REQUEST_FILE = "sync-request"
POLL_SECONDS = 30
FIRST_SYNC_DELAY = 60


class AdapterMessenger:
    """Send through the Hermes Matrix adapter, so E2EE rooms work."""

    def __init__(self, adapter: Any):
        self.adapter = adapter

    async def send_text(self, room_id, text, *, thread_id=None, reply_to=None):
        metadata = {"thread_id": thread_id} if thread_id else None
        result = await self.adapter.send(room_id, text, reply_to=reply_to, metadata=metadata)
        return getattr(result, "message_id", None) if getattr(result, "success", False) else None

    async def react(self, room_id, event_id, key):
        await self.adapter._send_reaction(room_id, event_id, key)


_service: Optional[OwnerQuestions] = None
_messenger: Optional[AdapterMessenger] = None
_watcher: Optional[asyncio.Task] = None
_state_dir: Optional[Path] = None


def service() -> Optional[OwnerQuestions]:
    return _service


def _hermes_home() -> Path:
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home())


def _linear_authorization() -> str:
    value = os.environ.get("OWNER_QUESTIONS_LINEAR_KEY", "").strip()
    if value:
        return value
    from hermes_cli.config import load_config_readonly
    config = load_config_readonly() or {}
    headers = (((config.get("mcp_servers") or {}).get("linear") or {}).get("headers") or {})
    return str(headers.get("Authorization") or "")


def _owner_matrix_user(adapter: Any) -> str:
    value = os.environ.get("OWNER_QUESTIONS_MATRIX_USER", "").strip()
    if value:
        return value
    allowed = sorted(getattr(adapter, "_allowed_user_ids", None) or [])
    return allowed[0] if len(allowed) == 1 else ""


def _room_id(adapter: Any) -> str:
    value = os.environ.get("OWNER_QUESTIONS_MATRIX_ROOM", "").strip()
    if value:
        return value
    home = getattr(getattr(adapter, "config", None), "home_channel", None)
    return str(getattr(home, "chat_id", "") or "")


def reaction_fields(event: Any) -> tuple[str, str, str, str]:
    """Return (room_id, sender, reacts_to, key) of an m.reaction event."""
    content = getattr(event, "content", None)
    relates_to = (content.get("m.relates_to", {}) if isinstance(content, dict)
                  else getattr(content, "relates_to", None)) or {}
    if isinstance(relates_to, dict):
        reacts_to, key = relates_to.get("event_id", ""), relates_to.get("key", "")
    else:
        reacts_to, key = getattr(relates_to, "event_id", ""), getattr(relates_to, "key", "")
    return (str(getattr(event, "room_id", "")), str(getattr(event, "sender", "")),
            str(reacts_to or ""), str(key or ""))


async def _watch(state_dir: Path) -> None:
    """Run a sync at start, and then each time the cron script writes a request file."""
    request = state_dir / REQUEST_FILE
    await asyncio.sleep(FIRST_SYNC_DELAY)
    first = True
    while True:
        if first or request.exists():
            request.unlink(missing_ok=True)
            first = False
            try:
                sent = await _service.sync()
                if sent:
                    logger.info("owner-questions: sent %s", ", ".join(sent))
            except Exception as exc:
                logger.warning("owner-questions: sync failed: %s", exc)
        await asyncio.sleep(POLL_SECONDS)


def wire(client: Any, adapter: Any) -> None:
    """The platform handler factory for Matrix."""
    global _service, _messenger, _watcher, _state_dir
    from mautrix.types import EventType

    owner = _owner_matrix_user(adapter)
    room_id = _room_id(adapter)
    authorization = _linear_authorization()
    if not (owner and room_id and authorization):
        logger.error(
            "owner-questions: not started; owner user set=%s, room set=%s, Linear key set=%s",
            bool(owner), bool(room_id), bool(authorization))
        return
    if _service is None:
        _state_dir = _hermes_home() / STATE_DIR_NAME
        _messenger = AdapterMessenger(adapter)
        _service = OwnerQuestions(
            linear=LinearClient(
                authorization,
                team_key=os.environ.get("OWNER_QUESTIONS_TEAM", "BUS"),
                label=os.environ.get("OWNER_QUESTIONS_LABEL", "owner-question")),
            store=QuestionStore(_state_dir / "state.json"),
            messenger=_messenger,
            owner_matrix_user=owner,
            room_id=room_id,
            label=os.environ.get("OWNER_QUESTIONS_LABEL", "owner-question"),
            team_key=os.environ.get("OWNER_QUESTIONS_TEAM", "BUS"),
            linear_owner_id=os.environ.get("OWNER_QUESTIONS_LINEAR_OWNER_ID", "").strip(),
        )
    else:
        _messenger.adapter = adapter  # a reconnect builds a new adapter client

    async def on_reaction(event: Any) -> None:
        room, sender, reacts_to, key = reaction_fields(event)
        try:
            await _service.handle_reaction(room, reacts_to, key, sender)
        except Exception as exc:
            logger.warning("owner-questions: reaction failed: %s", exc)

    client.add_event_handler(EventType.REACTION, on_reaction, wait_sync=True)
    if _watcher is None or _watcher.done():
        _watcher = asyncio.get_running_loop().create_task(_watch(_state_dir))
    logger.info("owner-questions: wired; state %s", _state_dir / "state.json")


async def pre_gateway_dispatch(event: Any = None, **_: Any) -> Optional[dict]:
    """Take a typed answer (``BUS-41 2``) from the owner before the agent sees it."""
    if _service is None or event is None:
        return None
    source = getattr(event, "source", None)
    platform = getattr(getattr(source, "platform", None), "value", "")
    if platform != "matrix":
        return None
    handled = await _service.handle_text(
        str(getattr(source, "chat_id", "") or ""), str(getattr(event, "message_id", "") or ""),
        str(getattr(source, "user_id", "") or ""), str(getattr(event, "text", "") or ""))
    return {"action": "skip", "reason": "owner-questions typed answer"} if handled else None
