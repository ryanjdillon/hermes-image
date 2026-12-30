"""The owner chats with the Paperclip leads in Matrix (DIL-1150).

Each lead has one Matrix room. Two directions:

- Outbound. The owner's text in a lead room goes to the Paperclip plugin as
  ``owner_message``. A keycap tap on a card, or a reply to a card, goes as
  ``answer``. Each POST is signed with HMAC-SHA256.
- Inbound. The webhook-handler sidecar verifies each plugin message and
  writes it as one JSON file to a queue directory. Hermes watches the
  directory with inotify, sends each message to the lead's room and deletes
  the file.

The decision queue (contract v1.3, DIL-1158). The plugin sends the owner's
decisions one at a time to a lead room, as a ``card`` with a ``decision``
marker, and tells Hermes each change of the queue with ``queue_state``.
While the room's queue is active, every owner message in the room is the
answer to the current decision: Hermes sends ``answer`` with the decision id
and the raw text, and the plugin parses it. ``pause`` sends ``queue_pause``
and makes the room chat again; ``decide`` sends ``queue_resume``. Three
kinds of message keep their meaning in answer mode: a reply to an older
card, a ``BUS-n answer`` form, and a message that the owner sent (Matrix
``origin_server_ts``) before the current decision card came.

The reply (contract v1.2). The Paperclip host writes the whole webhook
reply, not the plugin:

- ``2xx {"status": "success"}`` (or ``{"ok": true}``): the plugin took the
  message. A 2xx with a different body, or with no JSON body, is a refusal
  (fail closed), reason ``bad_reply``.
- ``502 {"status": "failed", "error": "owner-chat refused: <reason>"}``: the
  plugin refused the message, for example ``bad_signature``, ``stale`` or
  ``unknown_lead``, and did nothing. It is not tried again.
- A different 5xx, a 502 with a different error, or no response, is a
  transient failure. It is tried again, signed again with a new timestamp.
- A different 4xx is a refusal. It is not tried again.

The owner's message gets ✅ only after the plugin took it. A refusal gets ❌
and a notice that names the cause; a refused answer to a decision also asks
the same question again. Other failures get ⚠️ and a notice (DIL-1182). All
Matrix writes go through one ``Outbox``: one at a time, spaced, and tried
again after a Matrix 429, so a notice is not lost.

No model is in the path. The module has no Matrix or Hermes imports: the
wiring in ``matrix.py`` gives it a messenger.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Optional, Protocol

from . import fmt
from .outbox import Outbox
from .service import Messenger
from .store import write_atomic

logger = logging.getLogger("owner_questions")

LEAD_ROOMS_ENV = "OWNER_CHAT_LEAD_ROOMS"
PLUGIN_URL_ENV = "OWNER_CHAT_PLUGIN_URL"
SECRET_FILE_ENV = "OWNER_CHAT_SECRET_FILE"
QUEUE_DIR_ENV = "OWNER_CHAT_QUEUE_DIR"
DEFAULT_PLUGIN_URL = (
    "http://paperclip.paperclip.svc.cluster.local:3100"
    "/api/plugins/ryanjdillon.paperclip-matrix/webhooks/owner-chat")
DEFAULT_SECRET_FILE = "/run/owner-chat-secret/outbound"
DEFAULT_QUEUE_DIR = "/run/owner-chat/queue"

TIMESTAMP_HEADER = "X-Owner-Chat-Timestamp"
DELIVERY_HEADER = "X-Owner-Chat-Delivery"
SIGNATURE_HEADER = "X-Owner-Chat-Signature"
# One namespace for the delivery ids: the same Matrix event always gives the
# same delivery id, also after a restart, so the plugin drops a repeat.
DELIVERY_NAMESPACE = uuid.UUID("5f0e7c52-6a43-4a5e-9c1e-0d2b5c1f1150")

CARD_KINDS = {
    "ask_user_questions": "Question",
    "request_confirmation": "Confirmation",
    "owner_question": "Owner question",
}
_REASON = re.compile(r"[A-Za-z0-9_.-]{1,64}")
REFUSED_PREFIX = "owner-chat refused:"
MAX_REPLY_BYTES = 64 * 1024
_NUMBER_LIST = re.compile(r"^\s*\d{1,2}(?:\s*[, ]\s*\d{1,2})+\s*$")
# ``pause`` and ``decide``: the whole message, in any case, with an optional full stop.
_COMMAND = re.compile(r"^\s*(pause|decide)\s*[.!]?\s*$", re.IGNORECASE)
COMMANDS = {"pause": "queue_pause", "decide": "queue_resume"}
QUEUE_EVENTS = ("started", "resumed", "paused", "waiting", "done", "empty")
MAX_ORIGINS = 1000


class PluginError(RuntimeError):
    """The plugin did not take a message. The text never holds the secret.

    ``reason`` is set for a refusal: the plugin did nothing, and a retry with
    the same message does not help. It is None for a transient failure.
    """

    def __init__(self, message: str, *, reason: Optional[str] = None):
        super().__init__(message)
        self.reason = reason


class InvalidMessage(ValueError):
    """An inbound message that Hermes can never send. It is not retried."""


# Config -------------------------------------------------------------------


@dataclass(frozen=True)
class ChatConfig:
    lead_rooms: Mapping[str, str]
    plugin_url: str
    secret_file: Path
    queue_dir: Path

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Optional["ChatConfig"]:
        """None when the lead rooms are not set. ValueError when they are bad.

        Each value is stripped: s6-overlay adds a newline to container env values.
        """
        raw = (env.get(LEAD_ROOMS_ENV) or "").strip()
        if not raw:
            return None
        rooms = json.loads(raw)
        if (not isinstance(rooms, dict) or not rooms
                or not all(isinstance(k, str) and isinstance(v, str) and k and v for k, v in rooms.items())):
            raise ValueError(f"{LEAD_ROOMS_ENV} must be a JSON object of lead to room id")
        if len(set(rooms.values())) != len(rooms):
            raise ValueError(f"{LEAD_ROOMS_ENV} gives one room to two leads")
        return cls(
            lead_rooms=dict(rooms),
            plugin_url=(env.get(PLUGIN_URL_ENV) or "").strip() or DEFAULT_PLUGIN_URL,
            secret_file=Path((env.get(SECRET_FILE_ENV) or "").strip() or DEFAULT_SECRET_FILE),
            queue_dir=Path((env.get(QUEUE_DIR_ENV) or "").strip() or DEFAULT_QUEUE_DIR),
        )

    def lead_for_room(self, room_id: str) -> Optional[str]:
        for lead, room in self.lead_rooms.items():
            if room == room_id:
                return lead
        return None


# Outbound -----------------------------------------------------------------


def sign(secret: bytes, timestamp: str, body: bytes) -> str:
    """``sha256=<hex>`` over ``<timestamp>.<raw body>``."""
    digest = hmac.new(secret, timestamp.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def delivery_id(matrix_event_id: str) -> str:
    return str(uuid.uuid5(DELIVERY_NAMESPACE, matrix_event_id))


@dataclass(frozen=True)
class HttpReply:
    status: int
    body: bytes


class HttpTransport:
    """POST bytes with urllib. Return the HTTP status and the first 64 KiB of
    the body. Raise OSError when no full response comes, also for an
    ``http.client.HTTPException`` such as ``IncompleteRead``."""

    def __init__(self, timeout: float = 5.0, *, opener: Callable[..., Any] = urllib.request.urlopen):
        self.timeout = timeout
        self.opener = opener

    def post(self, url: str, body: bytes, headers: Mapping[str, str]) -> HttpReply:
        request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
        try:
            with self.opener(request, timeout=self.timeout) as response:
                return HttpReply(response.status, response.read(MAX_REPLY_BYTES))
        except urllib.error.HTTPError as exc:
            try:
                return HttpReply(exc.code, _read_error_body(exc))
            finally:
                exc.close()
        except http.client.HTTPException as exc:
            raise ConnectionError(f"bad HTTP response ({type(exc).__name__})") from exc


def _read_error_body(exc: urllib.error.HTTPError) -> bytes:
    """The first 64 KiB of an error body, or b"" when it cannot be read. An
    empty 5xx body is tried again."""
    try:
        return exc.read(MAX_REPLY_BYTES) or b""
    except (OSError, http.client.HTTPException, ValueError):
        return b""


def _json_object(body: bytes) -> Optional[dict[str, Any]]:
    try:
        reply = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):  # RecursionError: JSON nested too deep
        return None
    return reply if isinstance(reply, dict) else None


def is_success(body: bytes) -> bool:
    """True when a 2xx body is ``{"status": "success"}`` or ``{"ok": true}``.
    Any other body is a refusal (fail closed)."""
    reply = _json_object(body)
    return reply is not None and (reply.get("status") == "success" or reply.get("ok") is True)


def refusal_reason(body: bytes) -> Optional[str]:
    """The reason of a 502 refusal, or None for a different 502 (tried again).

    A refusal has a JSON ``error`` that starts with ``owner-chat refused:``.
    Only a short token is kept, because the owner sees it. A different
    token is ``refused``.
    """
    reply = _json_object(body)
    error = reply.get("error") if reply is not None else None
    if not isinstance(error, str) or not error.startswith(REFUSED_PREFIX):
        return None
    words = error[len(REFUSED_PREFIX):].split()
    return words[0] if words and _REASON.fullmatch(words[0]) else "refused"


class PluginClient:
    """Send signed messages to the Paperclip plugin.

    A 5xx or no response is tried again with backoff under the same delivery
    id, with a new timestamp and signature. A refusal is not: a 502 with an
    ``owner-chat refused:`` error, a 2xx without a success body, or a
    different 4xx. The secret
    is read from the file for each message, so a rotation needs no restart.
    """

    def __init__(
        self, url: str, secret_file: Path, transport: HttpTransport, *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        backoff: tuple[float, ...] = (1.0, 3.0),
    ):
        self.url = url
        self.secret_file = Path(secret_file)
        self.transport = transport
        self.clock = clock
        self.sleep = sleep
        self.backoff = backoff

    def _secret(self) -> bytes:
        try:
            secret = self.secret_file.read_bytes().strip()
        except OSError:
            secret = b""
        if not secret:
            raise PluginError(f"no outbound secret in {self.secret_file}")
        return secret

    async def post(self, payload: Mapping[str, Any], delivery: str) -> None:
        secret = self._secret()
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        failure = ""
        for attempt in range(len(self.backoff) + 1):
            if attempt:
                await self.sleep(self.backoff[attempt - 1])
            timestamp = str(int(self.clock()))
            headers = {
                "Content-Type": "application/json",
                TIMESTAMP_HEADER: timestamp,
                DELIVERY_HEADER: delivery,
                SIGNATURE_HEADER: sign(secret, timestamp, body),
            }
            try:
                reply = await asyncio.to_thread(self.transport.post, self.url, body, headers)
            except OSError as exc:
                failure = f"no response ({type(exc).__name__})"
                continue
            status = reply.status
            if 200 <= status < 300:
                if is_success(reply.body):
                    return
                raise PluginError("plugin refused the message: bad_reply", reason="bad_reply")
            reason = refusal_reason(reply.body) if status == 502 else None
            if reason is not None:
                raise PluginError(f"plugin refused the message: {reason}", reason=reason)
            if status < 500:
                raise PluginError(f"plugin refused the message: HTTP {status}", reason=f"HTTP {status}")
            failure = f"HTTP {status}"
        raise PluginError(f"plugin did not take the message: {failure}")


# State --------------------------------------------------------------------

STATE_VERSION = 1
MAX_SENT = 2000
MAX_CARDS = 2000
CARD_MAX_AGE_SECONDS = 30 * 24 * 3600


def _empty() -> dict[str, Any]:
    return {"version": STATE_VERSION, "cards": {}, "sent": [], "queues": {}}


class ChatStore:
    """The map from a Matrix event id to a card, and the Matrix events that
    went to the plugin. One JSON file, written atomically.

    A card older than 30 days is dropped, answered or not. Above 2000 cards
    the oldest are dropped too, resolved cards first.
    """

    def __init__(self, path: Path, *, max_cards: int = MAX_CARDS, max_age: float = CARD_MAX_AGE_SECONDS):
        self.path = Path(path)
        self.max_cards = max_cards
        self.max_age = max_age
        self._data = self._load()
        # "queues" came with contract v1.3; a v1 file without it is still valid.
        if not isinstance(self._data.get("queues"), dict):
            self._data["queues"] = {}
        self._prune()
        self._sent = set(self._data["sent"])
        self._lock = asyncio.Lock()

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return _empty()
        except ValueError:
            data = None
        if not (isinstance(data, dict) and data.get("version") == STATE_VERSION
                and isinstance(data.get("cards"), dict) and isinstance(data.get("sent"), list)):
            aside = self.path.with_name(f"{self.path.name}.bad-{int(time.time())}")
            os.replace(self.path, aside)
            logger.error("owner-chat: bad state file moved to %s; starting empty", aside)
            return _empty()
        return data

    async def _save(self) -> None:
        async with self._lock:
            text = json.dumps(self._data, indent=2, sort_keys=True) + "\n"
            await asyncio.to_thread(write_atomic, self.path, text)

    def card(self, event_id: str) -> Optional[dict[str, Any]]:
        return self._data["cards"].get(event_id) if event_id else None

    def card_for(self, issue_id: str, interaction_id: Optional[str]) -> Optional[tuple[str, dict[str, Any]]]:
        """The newest card of an issue and interaction."""
        found = [(event_id, card) for event_id, card in self._data["cards"].items()
                 if card.get("issueId") == issue_id and card.get("interactionId") == interaction_id]
        return max(found, key=lambda item: item[1].get("at") or 0) if found else None

    async def record_card(self, event_id: str, card: dict[str, Any]) -> None:
        self._data["cards"][event_id] = dict(card, at=time.time(), answered=None, resolved=None)
        self._prune()
        await self._save()

    async def mark_answered(self, event_id: str, matrix_event_id: str, answer: Optional[str] = None) -> None:
        """Keep the Matrix event of the answer, and the answer as the owner
        reads it, for the "Already answered" notice."""
        card = self.card(event_id)
        if card is not None:
            card["answered"] = matrix_event_id
            if answer:
                card["answer"] = answer
            await self._save()

    async def mark_resolved(self, event_id: str, answer: str) -> None:
        card = self.card(event_id)
        if card is not None:
            card["resolved"] = answer
            await self._save()

    def card_for_decision(self, decision_id: str) -> Optional[tuple[str, dict[str, Any]]]:
        """The newest card of a decision."""
        found = [(event_id, card) for event_id, card in self._data["cards"].items()
                 if card.get("decisionId") == decision_id]
        return max(found, key=lambda item: item[1].get("at") or 0) if found else None

    def queue(self, lead: str) -> dict[str, Any]:
        """The decision queue of a lead room as the plugin last said: active,
        the decision id, and ``since``, when the current decision came (unix s)."""
        queue = self._data["queues"].get(lead)
        if not isinstance(queue, dict):
            return {"active": False, "decisionId": None, "since": None}
        since = queue.get("since")
        return {"active": bool(queue.get("active")), "decisionId": queue.get("decisionId"),
                "since": float(since) if isinstance(since, (int, float)) else None}

    async def set_queue(self, lead: str, active: bool, decision_id: Optional[str], since: float) -> None:
        """Set the mode. ``since`` counts only for a new current decision: the
        same decision keeps the time it first came."""
        current = self.queue(lead)
        if not active:
            wanted = {"active": False, "decisionId": None, "since": None}
        elif current["active"] and current["decisionId"] == decision_id and current["since"] is not None:
            wanted = current
        else:
            wanted = {"active": True, "decisionId": decision_id, "since": since}
        if current == wanted and lead in self._data["queues"]:
            return
        self._data["queues"][lead] = wanted
        await self._save()

    async def set_since(self, lead: str, decision_id: str, since: float) -> bool:
        """Set ``since`` of the current decision; False when it is not current."""
        queue = self._data["queues"].get(lead)
        if not (isinstance(queue, dict) and queue.get("active") and queue.get("decisionId") == decision_id):
            return False
        if queue.get("since") != since:
            queue["since"] = since
            await self._save()
        return True

    def was_sent(self, matrix_event_id: str) -> bool:
        return matrix_event_id in self._sent

    async def record_sent(self, matrix_event_id: str) -> None:
        sent = self._data["sent"]
        sent.append(matrix_event_id)
        del sent[:-MAX_SENT]
        self._sent = set(sent)
        await self._save()

    def _prune(self) -> None:
        cards = self._data["cards"]
        now = time.time()
        old = [e for e, c in cards.items() if now - (c.get("at") or 0) > self.max_age]
        for event_id in old:
            del cards[event_id]
        if old:
            logger.info("owner-chat: dropped %d cards older than 30 days", len(old))
        extra = len(cards) - self.max_cards
        if extra > 0:
            # Resolved cards first, then the oldest.
            order = sorted(cards, key=lambda e: (not cards[e].get("resolved"), cards[e].get("at") or 0))
            for event_id in order[:extra]:
                del cards[event_id]
            logger.info("owner-chat: dropped the %d oldest cards (more than %d)", extra, self.max_cards)


# The service ---------------------------------------------------------------

PENDING, DONE, FAILED, REFUSED, CARD_DONE = "⏳", "✅", "⚠️", "❌", "✅"
# ⏳ goes on the owner's message only when the plugin takes longer than this:
# a quick answer then costs one Matrix write (✅), not three.
PENDING_AFTER_SECONDS = 2.0
MESSAGE_FAILED = "Paperclip did not get your message. Send it again later."
ANSWER_FAILED = "Paperclip did not get your answer. Try again later."
MESSAGE_REFUSED = "Paperclip refused your message ({reason})."
ANSWER_REFUSED = "Paperclip refused your answer ({reason})."
ALREADY_ANSWERED = "This card has an answer already. I did not send it again."
ALREADY_ANSWERED_WITH = "Already answered: {answer}. I did not send it again."
PLUGIN_ALREADY_ANSWERED = "This question has an answer already. Your answer did not count."
BAD_ANSWER = "Reply with an option number or your own words."
BAD_ANSWER_NUMBER = "Reply with an option number."
NOT_CURRENT = "That decision is not open now. Send `decide` to see the current one."
NO_QUEUE = "This room has no decision queue."
MAX_QUOTE = 40


@dataclass(frozen=True)
class Problem:
    """Why a message did not go to the plugin, as the owner reads it.

    ``refused`` is True when the message was refused (by the plugin or by
    Hermes) and a retry of the same text cannot help: the owner gets ❌.
    False is a failure that can go away: the owner gets ⚠️.
    """

    text: str
    refused: bool = True
    reason: Optional[str] = None  # the plugin's refusal reason, when there is one


class ChatMessenger(Messenger, Protocol):
    async def unreact(self, room_id: str, reaction_event_id: str) -> None: ...


@dataclass(frozen=True)
class ChatRequest:
    """Owner text that goes to the plugin."""

    lead: str
    text: str
    card_event: Optional[str] = None  # set for a reply to a card
    command: Optional[str] = None  # queue_pause or queue_resume
    decision_id: Optional[str] = None  # set while the room's queue is active


def _choice(card: Mapping[str, Any], number: int) -> Optional[dict[str, Any]]:
    options = card.get("options") or []
    if 1 <= number <= len(options):
        option = options[number - 1]
        return {"index": option["index"], "label": option["label"]}
    return None


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def decision_text(lead: str, card: Mapping[str, Any]) -> str:
    """The text of the current decision of a queue: "2 of 5", the prompt, the
    options with the recommended one first and its effect, and context."""
    decision = card.get("decision") or {}
    lines = [f"**Decision {decision.get('position')} of {decision.get('total')} from {lead}**", "",
             str(card.get("prompt") or "")]
    options = card.get("options") or []
    if options:
        lines.append("")
        for position, option in enumerate(options):
            mark = fmt.KEYCAPS[position] if position < len(fmt.KEYCAPS) else f"{position + 1}."
            label = option["label"] + (" (recommended)" if option.get("recommended") else "")
            effect = option.get("effect")
            lines.append(f"{mark} {label}: {effect}" if effect else f"{mark} {label}")
    if decision.get("context"):
        lines += ["", f"Context: {decision['context']}"]
    lines.append("")
    if options and card.get("multi"):
        how = "Reply with one or more numbers, for example `1, 3`"
    elif options:
        how = "Reply with a number"
    else:
        how = "Reply with your answer"
    if options and decision.get("other"):
        how += ", or with your own words"
    lines.append(f"{how}. Send `pause` to chat.")
    return "\n".join(lines)


def queue_notice(message: Mapping[str, Any]) -> Optional[str]:
    """The line for the owner of a ``queue_state``, or None."""
    event, waiting, decided = message.get("event"), message.get("waiting", 0), message.get("decided", 0)
    if event == "done":
        return f"done: {decided} decided" if decided else "No decisions waiting."
    if event == "empty":
        return "No decisions waiting."
    if event == "paused":
        if waiting:
            return f"Paused. {_plural(waiting, 'decision')} waiting — send `decide` to go on."
        return "Paused. Send `decide` to start the decisions."
    if event == "waiting":
        return f"{_plural(waiting, 'decision')} waiting — send `decide`"
    return None


def card_text(lead: str, card: Mapping[str, Any]) -> str:
    if card.get("decision"):
        return decision_text(lead, card)
    title = CARD_KINDS.get(card.get("kind", ""), "Question")
    lines = [f"**{title} from {lead}**", "", str(card.get("prompt") or "")]
    options = card.get("options") or []
    if options:
        lines.append("")
        for position, option in enumerate(options):
            mark = fmt.KEYCAPS[position] if position < len(fmt.KEYCAPS) else f"{position + 1}."
            lines.append(f"{mark} {option['label']}")
    lines.append("")
    if card.get("multi"):
        lines.append("Reply to this message with the numbers, for example `1, 3`, or with your own words.")
    elif options:
        lines.append("Tap a number to answer. Or reply to this message with the number or your own words.")
    else:
        lines.append("Reply to this message to answer.")
    return "\n".join(lines)


class OwnerChat:
    """The chat service. The Matrix wiring gives it a messenger; the tests give
    it mocks."""

    def __init__(
        self, *, config: ChatConfig, owner_matrix_user: str, messenger: ChatMessenger,
        client: PluginClient, store: ChatStore, clock: Callable[[], float] = time.time,
        outbox: Optional[Outbox] = None, pending_after: float = PENDING_AFTER_SECONDS,
    ):
        self.config = config
        self.owner = owner_matrix_user
        self.messenger = messenger
        self.outbox = outbox if outbox is not None else Outbox(messenger)
        self.pending_after = pending_after
        self.client = client
        self.store = store
        self.clock = clock
        # Matrix origin_server_ts (unix s) of recent room messages, by event id.
        self._origin: dict[str, float] = {}
        self._tasks: set[asyncio.Task] = set()
        self._card_locks: dict[str, asyncio.Lock] = {}
        self._in_flight: set[str] = set()

    # Background tasks -------------------------------------------------------

    def spawn(self, coro: Awaitable[Any]) -> asyncio.Task:
        """Run ``coro`` in a task that is kept until it ends. A failure is logged."""
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.warning("owner-chat: background task failed: %s", task.exception())

    async def wait_idle(self) -> None:
        """Wait for the background tasks (tests and shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # Message times ----------------------------------------------------------

    async def note_origin(self, room_id: str, event_id: str, origin_ts: float) -> None:
        """Keep the Matrix send time of a message in a lead room. The gateway
        event has no ``origin_server_ts``; the Matrix wiring gives it here.

        The echo of Hermes's own decision card sets the queue's ``since`` to
        the card's ``origin_server_ts``, so the owner's messages and the card
        compare on the homeserver clock. Until the echo comes, ``since`` is
        the Hermes delivery time."""
        if not event_id or self.config.lead_for_room(room_id) is None:
            return
        self._origin[event_id] = origin_ts
        while len(self._origin) > MAX_ORIGINS:
            del self._origin[next(iter(self._origin))]
        card = self.store.card(event_id)
        if card and card.get("decisionId") and card.get("room_id") == room_id:
            await self.store.set_since(card["lead"], card["decisionId"], origin_ts)

    def origin(self, event_id: str) -> Optional[float]:
        return self._origin.get(event_id)

    # Outbound: owner text -------------------------------------------------

    def take(
        self, room_id: str, sender: str, text: str, event_id: str, *, reply_to: Optional[str] = None,
        thread_id: Optional[str] = None, sent_at: Optional[float] = None,
    ) -> bool:
        """Take a message before the gateway. Return True for each message in a
        lead room: the hook then skips it, so the agent never sees it.

        The owner's text goes to the plugin in a background task. A message
        from another user is dropped and logged.
        """
        lead = self.config.lead_for_room(room_id)
        if lead is None:
            return False
        if sender != self.owner:
            logger.info("owner-chat: dropped a message from %s in the %s room", sender, lead)
            return True
        try:
            request = self.match(room_id, sender, text, reply_to=reply_to, thread_id=thread_id, sent_at=sent_at)
        except Exception as exc:
            logger.warning("owner-chat: match failed for %s: %s", event_id, exc)
            self.spawn(self._notice(room_id, event_id, "I could not read your message. It did not go to the lead."))
            return True
        if request is None:
            if text and fmt.parse_typed(text) is not None:
                note = "Answer owner questions in the owner-questions room. This did not go to the lead."
            else:
                note = "Only text goes to the lead. This did not go to the lead."
            self.spawn(self._notice(room_id, event_id, note))
            return True
        self.spawn(self.relay(request, room_id, event_id))
        return True

    def match(
        self, room_id: str, sender: str, text: str, *, reply_to: Optional[str] = None,
        thread_id: Optional[str] = None, sent_at: Optional[float] = None,
    ) -> Optional[ChatRequest]:
        """Owner text in a lead room, or None for a message that is not for a lead.

        In this order: ``pause`` and ``decide`` are queue commands. A
        ``BUS-n answer`` form is not for a lead. A reply to a card answers
        that card; a reply to the current decision card answers the
        decision. While the room's decision queue is active, every other
        message answers the current decision, when the owner sent it
        (``sent_at``) after the decision came; an earlier message is chat.
        """
        if sender != self.owner or not text or not text.strip():
            return None
        lead = self.config.lead_for_room(room_id)
        if lead is None:
            return None
        command = _COMMAND.match(text)
        if command:
            return ChatRequest(lead, text, command=COMMANDS[command.group(1).lower()])
        if fmt.parse_typed(text) is not None:
            return None
        queue = self.store.queue(lead)
        current = queue["decisionId"] if queue["active"] else None
        for related in (reply_to, thread_id):
            card = self.store.card(related) if related else None
            if card and card.get("room_id") == room_id:
                if current and card.get("decisionId") == current:
                    return ChatRequest(lead, text, decision_id=current)
                return ChatRequest(lead, text, card_event=related)
        if current and (sent_at is None or queue["since"] is None or sent_at >= queue["since"]):
            return ChatRequest(lead, text, decision_id=current)
        return ChatRequest(lead, text)

    async def relay(self, request: ChatRequest, room_id: str, event_id: str) -> bool:
        """POST the owner's text. Return True when sent. Never raises.

        ✅ goes on the message only after the plugin took it. A refusal gets ❌
        and a notice that names the cause; other failures get ⚠️ and a notice.
        ⏳ goes on the message while the POST runs, but only when the POST
        takes longer than ``pending_after``: one answer then does not cause a
        burst of Matrix writes.
        """
        if self.pending_after <= 0:
            pending = await self._react(room_id, event_id, PENDING)
            problem = await self._relay_safely(request, room_id, event_id)
        else:
            task = asyncio.ensure_future(self._relay_safely(request, room_id, event_id))
            done, _ = await asyncio.wait({task}, timeout=self.pending_after)
            pending = None if done else await self._react(room_id, event_id, PENDING)
            problem = await task
        if pending:
            await self._unreact(room_id, pending)
        if problem is None:
            await self._react(room_id, event_id, DONE)
            return True
        await self._react(room_id, event_id, REFUSED if problem.refused else FAILED)
        await self._notice(room_id, event_id, problem.text)
        return False

    async def _relay_safely(self, request: ChatRequest, room_id: str, event_id: str) -> Optional[Problem]:
        try:
            return await self._relay(request, room_id, event_id)
        except Exception as exc:
            logger.warning("owner-chat: relay of %s failed: %s", event_id, exc)
            return Problem(MESSAGE_FAILED, refused=False)

    async def _relay(self, request: ChatRequest, room_id: str, event_id: str) -> Optional[Problem]:
        """Return None when sent, else the problem for the owner."""
        if request.command is not None:
            payload = {"type": request.command, "lead": request.lead, "matrixEventId": event_id}
            problem = await self._post(payload, event_id, MESSAGE_FAILED, MESSAGE_REFUSED,
                                       reasons={"no_queue": NO_QUEUE})
            if problem is None and request.command == "queue_pause":
                await self.store.set_queue(request.lead, False, None, self.clock())  # chat at once
            return problem
        if request.decision_id is not None:
            return await self._answer_decision(request, event_id)
        if request.card_event is None:
            payload = {"type": "owner_message", "lead": request.lead, "matrixEventId": event_id,
                       "text": request.text}
            return await self._post(payload, event_id, MESSAGE_FAILED, MESSAGE_REFUSED)
        card = self.store.card(request.card_event) or {}
        choice, text = self._reply_answer(card, request.text)
        if choice is None and text is None:
            return Problem(f"Options are 1 to {len(card.get('options') or [])}.")
        return await self._answer(request.card_event, card, choice, text, event_id)

    async def _answer_decision(self, request: ChatRequest, event_id: str) -> Optional[Problem]:
        """The owner's text answers the current decision. The plugin parses it.

        A refused answer (``bad_answer``) gets a notice that names the cause
        and asks the same question again. An accepted answer is kept on the
        decision card, so a later tap on that card gets "Already answered".
        """
        found = self.store.card_for_decision(request.decision_id)
        card_event, card = found if found else (None, {})
        payload = {"type": "answer", "decisionId": request.decision_id, "issueId": card.get("issueId"),
                   "interactionId": card.get("interactionId"), "choice": None, "text": request.text,
                   "matrixEventId": event_id}
        problem = await self._post(payload, event_id, ANSWER_FAILED, ANSWER_REFUSED,
                                   reasons={"not_current": NOT_CURRENT,
                                            "already_answered": PLUGIN_ALREADY_ANSWERED})
        if problem is None:
            if card_event is not None:
                await self.store.mark_answered(card_event, event_id, answer_label(card, request.text))
            return None
        if problem.reason == "bad_answer":
            text = explain_bad_answer(card, request.text)
            if card:
                text += "\n\n" + decision_text(str(card.get("lead") or request.lead), card)
            return Problem(text, reason="bad_answer")
        return problem

    @staticmethod
    def _reply_answer(card: Mapping[str, Any], text: str) -> tuple[Optional[dict], Optional[str]]:
        """A reply to a card: a number is an option, other text is the answer.

        Return (None, None) for a number that is not an option.
        """
        options = card.get("options") or []
        if card.get("multi") and _NUMBER_LIST.match(text):
            numbers = [int(n) for n in re.findall(r"\d+", text)]
            picked = [_choice(card, n) for n in numbers]
            if not all(picked):
                return None, None
            return None, "; ".join(f"{p['index']}. {p['label']}" for p in picked)
        reply = fmt.parse_reply(text)
        if reply is not None and reply.number is not None and options:
            choice = _choice(card, reply.number)
            return (choice, None) if choice else (None, None)
        if reply is not None and reply.text is not None:
            return None, reply.text
        return None, text.strip()

    # Outbound: tap --------------------------------------------------------

    async def handle_reaction(self, room_id: str, sender: str, reacts_to: str, key: str, event_id: str) -> bool:
        """A keycap tap on a card. Return True when the answer went to the plugin.

        A tap on a card that has an answer gets "Already answered: <answer>".
        mautrix runs the handler as a task, so the POST does not hold the sync.
        """
        if sender != self.owner or not event_id:
            return False
        card = self.store.card(reacts_to)
        if not card or card.get("room_id") != room_id or card.get("multi"):
            return False
        number = fmt.keycap_number(key, min(len(card.get("options") or []), len(fmt.KEYCAPS)))
        if number is None:
            return False
        if card.get("answered") or card.get("resolved"):
            await self._notice(room_id, reacts_to, already_answered(card))
            return False
        problem = await self._answer(reacts_to, card, _choice(card, number), None, event_id)
        if problem is None:
            await self._react(room_id, reacts_to, CARD_DONE)
            return True
        await self._notice(room_id, reacts_to, problem.text)
        return False

    async def _answer(
        self, card_event: str, card: Mapping[str, Any], choice: Optional[dict], text: Optional[str],
        event_id: str,
    ) -> Optional[Problem]:
        """POST one answer to a card. One lock for each card, so taps on two
        cards do not wait for each other. Return None when sent."""
        lock = self._card_locks.setdefault(card_event, asyncio.Lock())
        async with lock:
            current = self.store.card(card_event) or {}
            if current.get("answered") or current.get("resolved"):
                return Problem(already_answered(current))
            payload = {"type": "answer", "issueId": card.get("issueId"),
                       "interactionId": card.get("interactionId"), "choice": choice, "text": text,
                       "matrixEventId": event_id}
            reasons: dict[str, str] = {"already_answered": PLUGIN_ALREADY_ANSWERED}
            if card.get("decisionId"):
                # A tap on a decision card answers that decision (contract v1.3).
                payload = {"type": "answer", "decisionId": card["decisionId"], **{
                    k: v for k, v in payload.items() if k != "type"}}
                reasons.update(bad_answer=BAD_ANSWER_NUMBER, not_current=NOT_CURRENT)
            problem = await self._post(payload, event_id, ANSWER_FAILED, ANSWER_REFUSED, reasons=reasons)
            if problem is not None:
                return problem
            await self.store.mark_answered(card_event, event_id, choice["label"] if choice else text)
            return None

    async def _post(self, payload: dict, event_id: str, failed: str, refused: str, *,
                    reasons: Optional[Mapping[str, str]] = None) -> Optional[Problem]:
        """Return None when sent. Else the problem for the owner: the line in
        ``reasons`` for a known refusal reason, ``refused`` with the reason for
        another refusal, ``failed`` for other failures."""
        if self.store.was_sent(event_id) or event_id in self._in_flight:
            return None  # the same Matrix event again, for example after a restart
        self._in_flight.add(event_id)
        try:
            await self.client.post(payload, delivery_id(event_id))
        except Exception as exc:
            logger.warning("owner-chat: %s %s to %s failed: %s", payload["type"], event_id,
                           payload.get("lead") or payload.get("issueId"), exc)
            reason = exc.reason if isinstance(exc, PluginError) else None
            if reason is None:
                return Problem(failed, refused=False)
            if reasons and reason in reasons:
                return Problem(reasons[reason], reason=reason)
            return Problem(refused.format(reason=reason), reason=reason)
        finally:
            self._in_flight.discard(event_id)
        await self.store.record_sent(event_id)
        return None

    # Inbound ----------------------------------------------------------------

    async def deliver(self, message: Mapping[str, Any]) -> bool:
        """Send one plugin message to Matrix.

        Return True when it is sent (the file can go), False when Matrix
        failed (keep the file). Raise InvalidMessage for a message that can
        never be sent.
        """
        kind = message.get("type") if isinstance(message, Mapping) else None
        if kind == "agent_message":
            room_id = self._room(message)
            text = message.get("text")
            if not isinstance(text, str) or not text.strip():
                raise InvalidMessage("agent_message without text")
            author = str(message.get("author") or message["lead"])
            return bool(await self._send(room_id, f"**{author}:** {text}"))
        if kind == "card":
            return await self._deliver_card(message)
        if kind == "card_resolved":
            return await self._deliver_resolved(message)
        if kind == "queue_state":
            return await self._deliver_queue_state(message)
        raise InvalidMessage(f"unknown type {kind!r}")

    def _room(self, message: Mapping[str, Any]) -> str:
        room_id = self.config.lead_rooms.get(str(message.get("lead") or ""))
        if not room_id:
            raise InvalidMessage(f"no room for lead {message.get('lead')!r}")
        return room_id

    async def _deliver_card(self, message: Mapping[str, Any]) -> bool:
        room_id = self._room(message)
        issue_id = message.get("issueId")
        prompt = message.get("prompt")
        if not isinstance(issue_id, str) or not issue_id or not isinstance(prompt, str):
            raise InvalidMessage("card without issueId or prompt")
        options = []
        for option in message.get("options") or []:
            if not (isinstance(option, Mapping) and isinstance(option.get("index"), int)
                    and isinstance(option.get("label"), str)):
                raise InvalidMessage("card with a bad option")
            entry = {"index": option["index"], "label": option["label"]}
            if isinstance(option.get("effect"), str) and option["effect"].strip():
                entry["effect"] = option["effect"].strip()
            if option.get("recommended") is True:
                entry["recommended"] = True
            options.append(entry)
        card = {"lead": message["lead"], "room_id": room_id, "issueId": issue_id,
                "interactionId": message.get("interactionId"), "kind": message.get("kind"),
                "prompt": prompt, "options": options, "multi": bool(message.get("multi"))}
        decision = _decision(message.get("decision"))
        if decision is not None:
            card.update(decision=decision, decisionId=decision["id"], other=decision["other"])
        event_id = await self._send(room_id, card_text(message["lead"], card))
        if not event_id:
            return False
        await self.store.record_card(event_id, card)
        if decision is not None:
            # The current decision: each owner message sent from now on answers it.
            # The Hermes time counts until the card's echo gives the homeserver time;
            # an echo that came before this record counts at once.
            await self.store.set_queue(message["lead"], True, decision["id"], self.clock())
            echoed = self._origin.get(event_id)
            if echoed is not None:
                await self.store.set_since(message["lead"], decision["id"], echoed)
        if not card["multi"]:
            for key in fmt.KEYCAPS[: len(options)]:
                await self._react(room_id, event_id, key)
        return True

    async def _deliver_queue_state(self, message: Mapping[str, Any]) -> bool:
        """Keep the room's queue mode, and tell the owner what changed."""
        room_id = self._room(message)
        active, decision_id = message.get("active"), message.get("decisionId")
        if (not isinstance(active, bool) or message.get("event") not in QUEUE_EVENTS
                or (decision_id is not None and not isinstance(decision_id, str))
                or (active and not decision_id)
                or not all(isinstance(message.get(k, 0), int) and message.get(k, 0) >= 0
                           for k in ("waiting", "decided"))):
            raise InvalidMessage("queue_state with bad fields")
        await self.store.set_queue(message["lead"], active, decision_id, self.clock())
        notice = queue_notice(message)
        return notice is None or bool(await self._send(room_id, notice))

    async def _deliver_resolved(self, message: Mapping[str, Any]) -> bool:
        issue_id = message.get("issueId")
        if not isinstance(issue_id, str) or not issue_id:
            raise InvalidMessage("card_resolved without issueId")
        found = self.store.card_for(issue_id, message.get("interactionId"))
        if found is None:
            raise InvalidMessage(f"card_resolved for an unknown card on {issue_id}")
        event_id, card = found
        if card.get("resolved"):
            return True
        answer = str(message.get("answer") or "").strip() or "(no text)"
        if not await self._send(card["room_id"], f"Answered: {answer}", reply_to=event_id):
            return False
        await self.store.mark_resolved(event_id, answer)
        return True

    # Matrix -----------------------------------------------------------------

    async def _send(self, room_id: str, text: str, *, reply_to: Optional[str] = None) -> Optional[str]:
        """Send in the room, never in a thread, through the outbox. Return the
        event id, or None when the outbox could not send it."""
        try:
            return await self.outbox.send_text(room_id, text, thread_id=None, reply_to=reply_to)
        except Exception as exc:
            logger.warning("owner-chat: Matrix send to %s failed: %s", room_id, exc)
            return None

    async def _notice(self, room_id: str, reply_to: str, text: str) -> None:
        """A short notice for the owner: a reply in the room, not a thread.
        The outbox tries it again after a Matrix 429 until it is sent."""
        if not await self._send(room_id, text, reply_to=reply_to):
            logger.error("owner-chat: could not tell the owner in %s: %s", room_id, text)

    async def _react(self, room_id: str, event_id: str, key: str) -> Optional[str]:
        try:
            return await self.outbox.react(room_id, event_id, key)
        except Exception as exc:  # a failed reaction never stops a message
            logger.warning("owner-chat: reaction %s on %s failed: %s", key, event_id, exc)
            return None

    async def _unreact(self, room_id: str, reaction_event_id: str) -> None:
        try:
            await self.outbox.unreact(room_id, reaction_event_id)
        except Exception as exc:
            logger.warning("owner-chat: removing reaction %s failed: %s", reaction_event_id, exc)


def _decision(raw: Any) -> Optional[dict[str, Any]]:
    """The ``decision`` marker of a card, checked; None for a card without one."""
    if raw is None:
        return None
    if not (isinstance(raw, Mapping) and isinstance(raw.get("id"), str) and raw["id"]
            and isinstance(raw.get("position"), int) and isinstance(raw.get("total"), int)
            and (raw.get("context") is None or isinstance(raw.get("context"), str))):
        raise InvalidMessage("card with a bad decision marker")
    return {"id": raw["id"], "position": raw["position"], "total": raw["total"],
            "context": raw.get("context"), "other": raw.get("other") is True}


# Answers --------------------------------------------------------------------

# The option numbers of an answer, as the plugin reads them: ``1`` or ``1, 3``.
_OPTION_NUMBERS = re.compile(r"^\s*\d+(?:\s*,\s*\d+)*\s*$")


def _quote(text: str) -> str:
    """The owner's text in quotes, on one line, at most 40 characters."""
    flat = " ".join(str(text).split()).replace('"', "'")
    if len(flat) > MAX_QUOTE:
        flat = flat[: MAX_QUOTE - 1].rstrip() + "…"
    return f'"{flat}"'


def _numbers(values: list[int]) -> str:
    if len(values) == 1:
        return str(values[0])
    return ", ".join(str(v) for v in values[:-1]) + f" and {values[-1]}"


def _option_range(indexes: list[int]) -> str:
    ordered = sorted(indexes)
    if ordered == list(range(ordered[0], ordered[0] + len(ordered))):
        return f"{ordered[0]} to {ordered[-1]}" if len(ordered) > 1 else str(ordered[0])
    return _numbers(ordered)


def answer_label(card: Mapping[str, Any], text: str) -> str:
    """The answer as the owner reads it: the option labels for numbers, else the text."""
    words = " ".join(str(text or "").split())
    options = {o["index"]: o["label"] for o in card.get("options") or []}
    if options and _OPTION_NUMBERS.match(words):
        numbers = list(dict.fromkeys(int(n) for n in re.findall(r"\d+", words)))
        if all(n in options for n in numbers):
            return ", ".join(options[n] for n in numbers)
    return words


def already_answered(card: Mapping[str, Any]) -> str:
    """The notice for a second answer to a card: "Already answered: small"."""
    answer = card.get("answer") or card.get("resolved")
    if isinstance(answer, str) and answer.strip():
        return ALREADY_ANSWERED_WITH.format(answer=" ".join(answer.split()))
    return ALREADY_ANSWERED


def explain_bad_answer(card: Mapping[str, Any], text: str) -> str:
    """Why the plugin refused an answer to a decision (``bad_answer``).

    The plugin does not say why. Hermes uses the same rules as the plugin:
    numbers are options when the decision has options, and more than one
    only for a multi question; other text is the owner's own words, when the
    decision allows them.
    """
    if not card:  # Hermes does not know the decision card: no cause to name
        return BAD_ANSWER
    options = card.get("options") or []
    indexes = [o["index"] for o in options]
    multi, other = bool(card.get("multi")), bool(card.get("other"))
    words = str(text or "").strip()
    if not words:
        return "Your answer has no text."
    if options and _OPTION_NUMBERS.match(words):
        numbers = list(dict.fromkeys(int(n) for n in re.findall(r"\d+", words)))
        if len(numbers) > 1 and not multi:
            return "This question takes one number only."
        missing = [n for n in numbers if n not in indexes]
        if missing:
            verb = "is not an option" if len(missing) == 1 else "are not options"
            return f"{_numbers(missing)} {verb}. The options are {_option_range(indexes)}."
    elif options and not other:
        only = "only numbers, for example `1, 3`" if multi else "only a number"
        return f"{_quote(words)} is not an option. This question takes {only}."
    elif not options and not other:
        return "This question takes no answer in your own words."
    return BAD_ANSWER if other else BAD_ANSWER_NUMBER


# The queue ------------------------------------------------------------------

MAX_BAD_FILES = 100


class QueueInbox:
    """Send the files in the queue directory to Matrix, oldest name first.

    The sidecar writes each file to a temporary name that starts with a dot
    and then renames it, so a file without a dot is complete. A file that can
    never be sent is renamed to ``.bad-<name>`` and logged; only the newest
    100 such files are kept, so the queue volume cannot fill. When Matrix
    fails, the file stays and the drain stops; the next file event or the
    next Matrix connect drains again.
    """

    def __init__(self, directory: Path, deliver: Callable[[Mapping[str, Any]], Awaitable[bool]], *,
                 max_bad: int = MAX_BAD_FILES):
        self.directory = Path(directory)
        self.deliver = deliver
        self.max_bad = max_bad
        self._pending = False
        self._task: Optional[asyncio.Task] = None

    def request(self) -> None:
        """Ask for a drain. Cheap; never raises. Used as the inotify callback."""
        self._pending = True
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def wait(self) -> None:
        """Wait for the running drain (tests and shutdown)."""
        while self._task is not None and not self._task.done():
            await self._task

    async def _run(self) -> None:
        while self._pending:
            self._pending = False
            try:
                await self.drain()
            except Exception as exc:
                logger.warning("owner-chat: queue drain failed: %s", exc)

    def _files(self) -> list[Path]:
        return sorted(p for p in self.directory.iterdir()
                      if p.is_file() and not p.name.startswith(".") and p.suffix == ".json")

    async def drain(self) -> int:
        """Return the number of files sent."""
        done = 0
        for path in self._files():
            try:
                message = json.loads(path.read_text(encoding="utf-8"))
                sent = await self.deliver(message)
            except FileNotFoundError:
                continue
            except Exception as exc:  # bad JSON, a message that never fits, or a bug
                self._set_aside(path, exc)
                continue
            if not sent:
                logger.warning("owner-chat: Matrix send failed; %s waits", path.name)
                return done
            path.unlink(missing_ok=True)
            done += 1
        return done

    def _set_aside(self, path: Path, exc: Exception) -> None:
        aside = path.with_name(f".bad-{path.name}")
        try:
            os.replace(path, aside)
        except OSError as move_error:
            logger.error("owner-chat: cannot move %s aside: %s", path.name, move_error)
        logger.error("owner-chat: %s not sent and moved to %s: %s", path.name, aside.name, exc)
        self._trim_bad()

    def _trim_bad(self) -> None:
        bad = sorted((p for p in self.directory.glob(".bad-*") if p.is_file()), key=lambda p: p.name)
        for path in bad[: max(len(bad) - self.max_bad, 0)]:
            path.unlink(missing_ok=True)
            logger.info("owner-chat: deleted the old bad file %s", path.name)


# The gateway hook ----------------------------------------------------------


def matrix_seconds(value: Any) -> Optional[float]:
    """A Matrix ``origin_server_ts`` (ms) in unix seconds; None when missing."""
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return ts / 1000.0 if ts > 10_000_000_000 else ts


def _event_seconds(value: Any) -> Optional[float]:
    """The gateway event time: a fallback when the Matrix send time is unknown."""
    if hasattr(value, "timestamp") and callable(value.timestamp):
        try:
            return float(value.timestamp())
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    return matrix_seconds(value)


async def dispatch(chat: Optional[OwnerChat], event: Any) -> Optional[dict]:
    """The pre_gateway_dispatch part of the chat. Never raises.

    Return skip for each message in a lead room, so the agent never sees it,
    and None for every other message. The POST runs in a background task, so
    the hook does not hold the session.

    Matrix batches quick text messages: the gateway merges them into one
    event with the event id of the first and the whole text. The relay sends
    that whole text, keyed by that first event id.
    """
    if chat is None or event is None:
        return None
    try:
        source = getattr(event, "source", None)
        if getattr(getattr(source, "platform", None), "value", "") != "matrix":
            return None
        room_id = str(getattr(source, "chat_id", "") or "")
        if chat.config.lead_for_room(room_id) is None:
            return None
    except Exception as exc:
        logger.warning("owner-chat: room check failed: %s", exc)
        return None
    try:
        message_id = str(getattr(event, "message_id", "") or "")
        chat.take(
            room_id, str(getattr(source, "user_id", "") or ""), str(getattr(event, "text", "") or ""),
            message_id,
            reply_to=getattr(event, "reply_to_message_id", None) or None,
            thread_id=getattr(source, "thread_id", None) or None,
            sent_at=chat.origin(message_id) or _event_seconds(getattr(event, "timestamp", None)))
    except Exception as exc:
        logger.warning("owner-chat: take failed in %s: %s", room_id, exc)
    return {"action": "skip", "reason": "owner-chat"}
