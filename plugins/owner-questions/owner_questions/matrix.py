"""Connect the service to the live Hermes Matrix adapter.

Hermes calls ``wire(client, adapter)`` when the Matrix adapter connects. It
adds a reaction handler next to the built-in one and starts a task that runs
a sync when the cron script asks for one. An error here never stops the
Matrix connect: the plugin logs it and stays off.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any, Optional

from . import chat as owner_chat
from . import outbox as owner_outbox
from .inotify import DirectoryWatcher
from .linear import LinearClient
from .service import OwnerQuestions
from .store import QuestionStore

logger = logging.getLogger("owner_questions")

STATE_DIR_NAME = "owner-questions"
REQUEST_FILE = "sync-request"
POLL_SECONDS = 30
FIRST_SYNC_DELAY = 60
OWNER_ID_ENV = "OWNER_QUESTIONS_LINEAR_OWNER_ID"


class AdapterMessenger:
    """Send through the Hermes Matrix adapter, so E2EE rooms work."""

    def __init__(self, adapter: Any):
        self.adapter = adapter

    async def send_text(self, room_id, text, *, thread_id=None, reply_to=None):
        metadata = {"thread_id": thread_id} if thread_id else None
        result = await self.adapter.send(room_id, text, reply_to=reply_to, metadata=metadata)
        return getattr(result, "message_id", None) if getattr(result, "success", False) else None

    async def react(self, room_id, event_id, key):
        """Return the reaction event id, or None."""
        return await self.adapter._send_reaction(room_id, event_id, key)

    async def unreact(self, room_id, reaction_event_id):
        await self.adapter.redact_message(room_id, reaction_event_id)


class ChatAdapterMessenger(AdapterMessenger):
    """The messenger of the owner chat. It raises on a failure, so the outbox
    can try the write again: ``RateLimited`` for a Matrix 429, with the
    homeserver's ``retry_after_ms`` when it is known.

    The adapter's ``_send_reaction`` and ``redact_message`` log a failure and
    return None or False, so a 429 is lost. Thus a reaction and a redaction
    use the mautrix client of the adapter directly, as those two methods do.
    A send uses the adapter, for the format and the E2EE retry; it gives
    only the error text, so ``retry_after`` is the last value that the
    capture saw.
    """

    async def send_text(self, room_id, text, *, thread_id=None, reply_to=None):
        metadata = {"thread_id": thread_id} if thread_id else None
        result = await self.adapter.send(room_id, text, reply_to=reply_to, metadata=metadata)
        if getattr(result, "success", False) and getattr(result, "message_id", None):
            return result.message_id
        error = str(getattr(result, "error", None) or "the send failed")
        if owner_outbox.is_rate_limit(error):
            raise owner_outbox.as_rate_limited(error)
        raise owner_outbox.MatrixWriteFailed(error)

    def _client(self) -> Any:
        client = getattr(self.adapter, "_client", None)
        if client is None:
            raise owner_outbox.MatrixWriteFailed("Matrix is not connected")
        return client

    async def react(self, room_id, event_id, key):
        from mautrix.types import EventType, RoomID
        content = {"m.relates_to": {"rel_type": "m.annotation", "event_id": event_id, "key": key}}
        try:
            return str(await self._client().send_message_event(RoomID(room_id), EventType.REACTION, content))
        except owner_outbox.MatrixWriteFailed:
            raise
        except Exception as exc:
            if owner_outbox.is_rate_limit(exc):
                raise owner_outbox.as_rate_limited(exc) from exc
            raise

    async def unreact(self, room_id, reaction_event_id):
        from mautrix.types import EventID, RoomID
        try:
            await self._client().redact(RoomID(room_id), EventID(reaction_event_id))
        except owner_outbox.MatrixWriteFailed:
            raise
        except Exception as exc:
            if owner_outbox.is_rate_limit(exc):
                raise owner_outbox.as_rate_limited(exc) from exc
            raise


def install_retry_after_capture() -> bool:
    """Wrap mautrix's ``make_request_error``, so a 429 error keeps the
    homeserver's ``retry_after_ms``. True when it is in place. A failure only
    logs: the outbox then waits with its own backoff."""
    try:
        import mautrix.api as mautrix_api
        mautrix_api.make_request_error = owner_outbox.capture_retry_after(mautrix_api.make_request_error)
        return True
    except Exception as exc:
        logger.warning("owner-chat: cannot read Matrix retry_after_ms; using backoff: %s", exc)
        return False


_service: Optional[OwnerQuestions] = None
_messenger: Optional[AdapterMessenger] = None
_watcher: Optional[asyncio.Task] = None
_state_dir: Optional[Path] = None

_chat: Optional[owner_chat.OwnerChat] = None
_chat_messenger: Optional[ChatAdapterMessenger] = None
_chat_inbox: Optional[owner_chat.QueueInbox] = None
_chat_watcher: Optional[DirectoryWatcher] = None


def service() -> Optional[OwnerQuestions]:
    return _service


def chat() -> Optional[owner_chat.OwnerChat]:
    return _chat


def _reset() -> None:
    """Forget the services (tests)."""
    global _service, _messenger, _watcher, _state_dir
    global _chat, _chat_messenger, _chat_inbox, _chat_watcher
    if _watcher is not None and not _watcher.done():
        _watcher.cancel()
    if _chat_watcher is not None:
        _chat_watcher.close()
    _service = _messenger = _watcher = _state_dir = None
    _chat = _chat_messenger = _chat_inbox = _chat_watcher = None


def _hermes_home() -> Path:
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home())


def _reaction_event_type() -> Any:
    from mautrix.types import EventType
    return EventType.REACTION


def _message_event_type() -> Any:
    from mautrix.types import EventType
    return EventType.ROOM_MESSAGE


def _linear_authorization() -> str:
    """The key from OWNER_QUESTIONS_LINEAR_KEY, else from the Linear MCP header.

    The Hermes config loader expands ``${NAME}`` references. In the cluster the
    seed writes the value itself into config.yaml. linear.authorization_header
    handles both.
    """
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


async def _watch(svc: OwnerQuestions, state_dir: Path, first_delay: float = FIRST_SYNC_DELAY,
                 poll: float = POLL_SECONDS, rounds: Optional[int] = None) -> None:
    """Check the Linear writer now, run a sync after ``first_delay``, and then
    each time the cron script writes the request file."""
    request = state_dir / REQUEST_FILE
    try:
        await svc.ensure_writer()
    except Exception as exc:
        logger.warning("owner-questions: writer check failed: %s", exc)
    await asyncio.sleep(first_delay)
    first = True
    done = 0
    while rounds is None or done < rounds:
        try:
            if first or request.exists():
                first = False
                request.unlink(missing_ok=True)
                sent = await svc.sync()
                if sent:
                    logger.info("owner-questions: sent %s", ", ".join(sent))
        except Exception as exc:
            logger.warning("owner-questions: sync failed: %s", exc)
        done += 1
        await asyncio.sleep(poll)


def wire(client: Any, adapter: Any) -> None:
    """The platform handler factory for Matrix. It never raises.

    The owner questions and the owner chat start one by one. A failure of one
    does not stop the other.
    """
    try:
        _wire(client, adapter)
    except Exception as exc:
        logger.error("owner-questions: not started: %s", exc, exc_info=True)
    try:
        wire_chat(client, adapter, os.environ, _hermes_home() / STATE_DIR_NAME, _reaction_event_type(),
                  message_type=_message_event_type())
    except Exception as exc:
        logger.error("owner-chat: not started: %s", exc, exc_info=True)


def _wire(client: Any, adapter: Any) -> None:
    global _service, _messenger, _watcher, _state_dir
    owner = _owner_matrix_user(adapter)
    room_id = _room_id(adapter)
    owner_id = os.environ.get(OWNER_ID_ENV, "").strip()
    authorization = _linear_authorization()
    if not (owner and room_id and owner_id and authorization):
        logger.error(
            "owner-questions: not started; owner user set=%s, room set=%s, %s set=%s, Linear key set=%s",
            bool(owner), bool(room_id), OWNER_ID_ENV, bool(owner_id), bool(authorization))
        return
    if _service is None:
        state_dir = _hermes_home() / STATE_DIR_NAME
        team = os.environ.get("OWNER_QUESTIONS_TEAM", "BUS")
        label = os.environ.get("OWNER_QUESTIONS_LABEL", "owner-question")
        messenger = AdapterMessenger(adapter)
        _service = OwnerQuestions(
            linear=LinearClient(authorization, team_key=team, label=label),
            store=QuestionStore(state_dir / "state.json"),
            messenger=messenger, owner_matrix_user=owner, room_id=room_id,
            linear_owner_id=owner_id, label=label, team_key=team)
        _messenger, _state_dir = messenger, state_dir
    else:
        _messenger.adapter = adapter  # a reconnect builds a new adapter client
    svc = _service

    async def on_reaction(event: Any) -> None:
        try:
            room, sender, reacts_to, key = reaction_fields(event)
            await svc.handle_reaction(room, reacts_to, key, sender)
        except Exception as exc:
            logger.warning("owner-questions: reaction failed: %s", exc)

    # wait_sync=False: mautrix runs the handler as a task, so the Linear calls
    # of an answer do not stop the Matrix sync loop.
    client.add_event_handler(_reaction_event_type(), on_reaction, wait_sync=False)
    if _watcher is None or _watcher.done():
        _watcher = asyncio.get_running_loop().create_task(_watch(svc, _state_dir))
    logger.info("owner-questions: wired; state %s", _state_dir / "state.json")


def wire_chat(client: Any, adapter: Any, env: Any, state_dir: Path, reaction_type: Any, *,
              message_type: Any = None) -> None:
    """Start the owner chat (DIL-1150) when OWNER_CHAT_LEAD_ROOMS is set.

    Add a handler that keeps the Matrix send time of each lead-room message
    (the decision queue compares it with the time of the current decision),
    a reaction handler for card taps, drain the queue (the files that came
    while Hermes was down or Matrix failed) and watch the queue with inotify.
    """
    global _chat, _chat_messenger, _chat_inbox, _chat_watcher
    if _chat is not None:
        _chat_messenger.adapter = adapter  # a reconnect builds a new adapter client
    else:
        config = owner_chat.ChatConfig.from_env(env)
        if config is None:
            logger.info("owner-chat: off; %s is not set", owner_chat.LEAD_ROOMS_ENV)
            return
        owner = _owner_matrix_user(adapter)
        if not owner:
            logger.error("owner-chat: not started; no owner Matrix user")
            return
        if not config.queue_dir.is_dir():
            logger.error("owner-chat: not started; no queue directory %s", config.queue_dir)
            return
        install_retry_after_capture()
        messenger = ChatAdapterMessenger(adapter)
        _chat = owner_chat.OwnerChat(
            config=config, owner_matrix_user=owner, messenger=messenger,
            client=owner_chat.PluginClient(config.plugin_url, config.secret_file, owner_chat.HttpTransport()),
            store=owner_chat.ChatStore(state_dir / "chat.json"))
        _chat_messenger = messenger
        _chat_inbox = owner_chat.QueueInbox(config.queue_dir, _chat.deliver)
    chat_service, inbox = _chat, _chat_inbox

    async def on_reaction(event: Any) -> None:
        try:
            room, sender, reacts_to, key = reaction_fields(event)
            await chat_service.handle_reaction(room, sender, reacts_to, key, str(getattr(event, "event_id", "") or ""))
        except Exception as exc:
            logger.warning("owner-chat: reaction failed: %s", exc)

    async def on_message(event: Any) -> None:
        try:
            origin = owner_chat.matrix_seconds(getattr(event, "timestamp", None))
            if origin is not None:
                await chat_service.note_origin(str(getattr(event, "room_id", "") or ""),
                                               str(getattr(event, "event_id", "") or ""), origin)
        except Exception as exc:
            logger.warning("owner-chat: message time failed: %s", exc)

    if message_type is not None:
        # wait_sync=True: a dict write, done before the gateway sees the message.
        client.add_event_handler(message_type, on_message, wait_sync=True)
    client.add_event_handler(reaction_type, on_reaction, wait_sync=False)
    loop = asyncio.get_running_loop()
    if _chat_watcher is None:
        watcher = DirectoryWatcher(chat_service.config.queue_dir, inbox.request)
        watcher.start(loop)
        _chat_watcher = watcher
    inbox.request()
    logger.info("owner-chat: wired; leads %s; queue %s", ", ".join(sorted(chat_service.config.lead_rooms)),
                chat_service.config.queue_dir)


async def pre_gateway_dispatch(event: Any = None, **_: Any) -> Optional[dict]:
    """Take a typed answer or owner chat text before the agent sees it.

    Return None for every other message, so it goes to the agent as before.
    """
    result = await _owner_questions_dispatch(event)
    if result is not None:
        return result
    return await owner_chat.dispatch(_chat, event)


async def _owner_questions_dispatch(event: Any) -> Optional[dict]:
    """Take a typed answer from the owner. None for every other message."""
    svc = _service
    try:
        if svc is None or event is None:
            return None
        source = getattr(event, "source", None)
        if getattr(getattr(source, "platform", None), "value", "") != "matrix":
            return None
        room_id = str(getattr(source, "chat_id", "") or "")
        event_id = str(getattr(event, "message_id", "") or "")
        request = svc.match_text(
            room_id, str(getattr(source, "user_id", "") or ""), str(getattr(event, "text", "") or ""),
            reply_to=getattr(event, "reply_to_message_id", None) or None,
            thread_id=getattr(source, "thread_id", None) or None)
    except Exception as exc:
        logger.warning("owner-questions: typed-answer match failed: %s", exc)
        return None
    if request is None:
        return None
    try:
        await svc.answer_text(request, room_id, event_id)
    except Exception as exc:
        logger.warning("owner-questions: typed answer for %s failed: %s", request.identifier, exc)
        try:
            await svc.messenger.send_text(
                room_id, f"Linear failed for {request.identifier}. Try again later.",
                thread_id=request.thread_id, reply_to=event_id)
        except Exception:
            pass
    return {"action": "skip", "reason": "owner-questions typed answer"}
