"""One queue for the Matrix writes of the owner chat (DIL-1182).

Each send, reaction and redaction of the owner chat goes through one
``Outbox``. The outbox does one write at a time, in the order of the calls,
with a minimum time between two writes. Thus one answer does not cause a
burst of writes.

When Matrix answers 429 (``M_LIMIT_EXCEEDED``), the outbox waits for the
``retry_after_ms`` of the homeserver and tries the same write again. It does
not drop the write. When the homeserver gives no ``retry_after_ms``, the
outbox waits 2 s, then 4 s, and so on to 60 s. Other failures are tried again
a small number of times.

mautrix does not keep ``retry_after_ms`` in its error. ``capture_retry_after``
wraps the mautrix function that makes the error, so the error gets the value
as the attribute ``retry_after_ms``. The Hermes adapter's ``send`` returns
only the error text, so the outbox also keeps the last value that it saw
(``recent_retry_after``).

The module has no Matrix or Hermes imports: the wiring in ``matrix.py``
gives it a messenger that raises ``RateLimited``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger("owner_questions")

SPACING_SECONDS = 0.5
BACKOFF_FIRST = 2.0
BACKOFF_MAX = 60.0
# A safety limit only: the outbox gives up a write after this much waiting for 429s.
MAX_RATE_LIMIT_WAIT = 3600.0
SEND_TRIES = 3
REACTION_TRIES = 2
RECENT_SECONDS = 10.0

_recent: Optional[tuple[float, float]] = None  # (monotonic time, seconds) of the last 429


class RateLimited(Exception):
    """Matrix answered 429. ``retry_after`` is in seconds, or None when unknown."""

    def __init__(self, message: str = "Too Many Requests", retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


class MatrixWriteFailed(RuntimeError):
    """A write that failed for a reason other than 429."""


def retry_after_ms(text: Any) -> Optional[int]:
    """``retry_after_ms`` from the JSON body of a 429, or None."""
    try:
        body = json.loads(text) if isinstance(text, (str, bytes, bytearray)) else None
    except (ValueError, RecursionError):
        return None
    value = body.get("retry_after_ms") if isinstance(body, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return int(value)


def note_retry_after(seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
    global _recent
    _recent = (clock(), seconds)


def recent_retry_after(*, clock: Callable[[], float] = time.monotonic,
                       within: float = RECENT_SECONDS) -> Optional[float]:
    """The ``retry_after`` of the last 429, when it came in the last 10 s."""
    if _recent is None or clock() - _recent[0] > within:
        return None
    return _recent[1]


def _forget_recent() -> None:
    """Forget the last 429 (tests)."""
    global _recent
    _recent = None


def capture_retry_after(make_request_error: Callable[..., Exception]) -> Callable[..., Exception]:
    """Wrap mautrix's ``make_request_error``: a 429 error gets ``retry_after_ms``."""
    if getattr(make_request_error, "_owner_chat_capture", False):
        return make_request_error

    def make(http_status: int, text: str, errcode: Optional[str], message: Optional[str],
             unstable_errcode: Optional[str] = None) -> Exception:
        error = make_request_error(http_status=http_status, text=text, errcode=errcode, message=message,
                                   unstable_errcode=unstable_errcode)
        if http_status == 429 or errcode == "M_LIMIT_EXCEEDED":
            ms = retry_after_ms(text)
            if ms is not None:
                try:
                    error.retry_after_ms = ms
                except AttributeError:
                    pass
                note_retry_after(ms / 1000.0)
        return error

    make._owner_chat_capture = True  # type: ignore[attr-defined]
    return make


def is_rate_limit(exc: Any) -> bool:
    """True for a 429 error from mautrix, or for the text of one."""
    if isinstance(exc, RateLimited):
        return True
    if getattr(exc, "http_status", None) == 429 or getattr(exc, "errcode", None) == "M_LIMIT_EXCEEDED":
        return True
    text = str(exc or "")
    return "M_LIMIT_EXCEEDED" in text or "Too Many Requests" in text


def as_rate_limited(exc: Any) -> RateLimited:
    """A ``RateLimited`` for a 429 error or its text, with its ``retry_after``."""
    if isinstance(exc, RateLimited):
        return exc
    ms = getattr(exc, "retry_after_ms", None)
    seconds = ms / 1000.0 if isinstance(ms, (int, float)) and not isinstance(ms, bool) else recent_retry_after()
    return RateLimited(str(exc or "Too Many Requests"), seconds)


class Outbox:
    """Do the Matrix writes of the owner chat one at a time, spaced, and
    try a write again after a 429 until it is done."""

    def __init__(
        self, messenger: Any, *, spacing: float = SPACING_SECONDS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        max_rate_limit_wait: float = MAX_RATE_LIMIT_WAIT,
    ):
        self.messenger = messenger
        self.spacing = spacing
        self.sleep = sleep
        self.clock = clock
        self.max_rate_limit_wait = max_rate_limit_wait
        self._lock = asyncio.Lock()
        self._last: Optional[float] = None

    async def send_text(self, room_id: str, text: str, *, thread_id: Optional[str] = None,
                        reply_to: Optional[str] = None) -> str:
        """Send a message. Return its event id. Raise when the send failed."""
        async def send() -> str:
            event_id = await self.messenger.send_text(room_id, text, thread_id=thread_id, reply_to=reply_to)
            if not event_id:
                raise MatrixWriteFailed("the send gave no event id")
            return event_id
        return await self._run(send, f"send to {room_id}", SEND_TRIES)

    async def react(self, room_id: str, event_id: str, key: str) -> Optional[str]:
        """Put a reaction. Return the reaction event id. Raise when it failed."""
        return await self._run(lambda: self.messenger.react(room_id, event_id, key),
                               f"reaction {key} on {event_id}", REACTION_TRIES)

    async def unreact(self, room_id: str, reaction_event_id: str) -> None:
        """Remove a reaction (a redaction). Raise when it failed."""
        await self._run(lambda: self.messenger.unreact(room_id, reaction_event_id),
                        f"redaction of {reaction_event_id}", REACTION_TRIES)

    async def _run(self, write: Callable[[], Awaitable[Any]], what: str, tries: int) -> Any:
        async with self._lock:
            failures = 0
            waited = 0.0
            backoff = BACKOFF_FIRST
            while True:
                await self._space()
                try:
                    return await write()
                except Exception as exc:
                    if is_rate_limit(exc):
                        limited = as_rate_limited(exc)
                        delay = limited.retry_after if limited.retry_after is not None else backoff
                        delay = min(max(delay, self.spacing), BACKOFF_MAX)
                        backoff = min(backoff * 2, BACKOFF_MAX)
                        if waited + delay > self.max_rate_limit_wait:
                            logger.error("owner-chat: %s gave up after %.0f s of 429", what, waited)
                            raise
                        logger.info("owner-chat: Matrix 429 on %s; again in %.1f s", what, delay)
                        waited += delay
                        await self.sleep(delay)
                        continue
                    failures += 1
                    if failures >= tries:
                        raise
                    logger.info("owner-chat: %s failed (%s); again in %.1f s", what, exc, backoff)
                    await self.sleep(backoff)
                    backoff = min(backoff * 2, BACKOFF_MAX)

    async def _space(self) -> None:
        now = self.clock()
        if self._last is not None:
            wait = self._last + self.spacing - now
            if wait > 0:
                await self.sleep(wait)
                now = self.clock()
        self._last = now
