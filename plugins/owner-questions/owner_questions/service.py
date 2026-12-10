"""Send owner questions to Matrix and post the owner's answers on Linear.

The service has no Matrix or Hermes imports. The Matrix wiring in
``matrix.py`` gives it a messenger, so the tests can run without mautrix.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Optional, Protocol

from . import fmt
from .linear import Issue, LinearClient, LinearError
from .store import QuestionStore

logger = logging.getLogger("owner_questions")

ANSWER_PREFIX = "Owner answer:"


class Messenger(Protocol):
    async def send_text(
        self, room_id: str, text: str, *, thread_id: Optional[str] = None,
        reply_to: Optional[str] = None,
    ) -> Optional[str]: ...

    async def react(self, room_id: str, event_id: str, key: str) -> None: ...


@dataclass(frozen=True)
class TypedRequest:
    """A typed answer that matched. Linear is not read yet."""

    identifier: str
    answer: fmt.TypedAnswer
    issue_id: Optional[str] = None  # set for a reply to a question message
    thread_id: Optional[str] = None


class OwnerQuestions:
    def __init__(
        self, *, linear: LinearClient, store: QuestionStore, messenger: Messenger,
        owner_matrix_user: str, room_id: str, linear_owner_id: str,
        label: str = "owner-question", team_key: str = "BUS",
    ):
        if not linear_owner_id:
            raise ValueError("linear_owner_id is required")
        self.linear = linear
        self.store = store
        self.messenger = messenger
        self.owner = owner_matrix_user
        self.room_id = room_id
        self.linear_owner_id = linear_owner_id
        self.label = label
        self.team_key = team_key.upper()
        self.writer_ok: Optional[bool] = None
        self._sync_lock = asyncio.Lock()
        self._answer_lock = asyncio.Lock()

    # Writer check -------------------------------------------------------------

    async def ensure_writer(self) -> bool:
        """Fail closed: answer only when the Linear key is the owner's user.

        The paperclip-linear plugin takes only a comment by the owner's Linear
        user as the answer. A failed check is tried again on the next call.
        """
        if self.writer_ok is None:
            try:
                viewer = await self.linear.viewer_id()
            except LinearError as exc:
                logger.warning("owner-questions: Linear viewer check failed: %s", exc)
                return False
            self.writer_ok = viewer == self.linear_owner_id
            if self.writer_ok:
                logger.info("owner-questions: Linear key writes as %s (the owner)", viewer)
            else:
                logger.error(
                    "owner-questions: Linear key writes as %s, not the owner %s; answers are off",
                    viewer, self.linear_owner_id)
        return self.writer_ok

    # Send -----------------------------------------------------------------

    async def sync(self) -> list[str]:
        """Send each open owner question in the format that was not sent yet.

        Return the identifiers that were sent. A second run sends nothing new.
        """
        sent: list[str] = []
        async with self._sync_lock:
            if not await self.ensure_writer():
                return sent
            for issue in await self.linear.open_questions():
                await self.store.set_closed(issue.id, False)  # a reopened question is open again
                if self.store.is_sent(issue.id):
                    continue
                question = fmt.parse(issue.description)
                if question is None:
                    continue  # an older question: the briefing lists it with a typed hint
                text = fmt.picker_text(issue.identifier, issue.title, question)
                event_id = await self.messenger.send_text(self.room_id, text)
                if not event_id:
                    logger.warning("owner-questions: Matrix send failed for %s", issue.identifier)
                    continue
                await self.store.record_sent(
                    issue.id, issue.identifier, self.room_id, event_id, list(question.options))
                for key in fmt.KEYCAPS[: len(question.options)]:
                    try:
                        await self.messenger.react(self.room_id, event_id, key)
                    except Exception as exc:  # one failed keycap does not stop the sync
                        logger.warning("owner-questions: keycap %s on %s failed: %s",
                                       key, issue.identifier, exc)
                sent.append(issue.identifier)
        return sent

    # Answer by reaction -----------------------------------------------------

    async def handle_reaction(self, room_id: str, reacts_to: str, key: str, sender: str) -> bool:
        """Handle one reaction. Return True when it posted an answer."""
        if sender != self.owner:
            return False
        found = self.store.by_event(reacts_to)
        if not found:
            return False
        issue_id, record = found
        if record.get("room_id") != room_id or record.get("answer"):
            return False
        options = record.get("options") or []
        number = fmt.keycap_number(key, len(options))
        if number is None:
            return False
        return await self._answer(
            issue_id, record["identifier"], fmt.option_answer(number, options[number - 1]),
            via="reaction", room_id=room_id, thread_id=reacts_to, reply_to=None, quiet_repeat=True)

    # Answer by typed reply --------------------------------------------------

    def match_text(
        self, room_id: str, sender: str, text: str, *, reply_to: Optional[str] = None,
        thread_id: Optional[str] = None,
    ) -> Optional[TypedRequest]:
        """Return the typed answer, or None for a message that goes to the agent.

        Only the owner, only in the owner-questions room. Two forms:
        a reply (or a thread message) to a question message with ``2``,
        ``answer 2`` or ``answer: <text>``; or ``BUS-65 answer 2`` and
        ``BUS-41 answer: <text>`` anywhere in the room.
        """
        if sender != self.owner or room_id != self.room_id or not text:
            return None
        for related in (reply_to, thread_id):
            found = self.store.by_event(related) if related else None
            if found:
                answer = fmt.parse_reply(text)
                if answer:
                    issue_id, record = found
                    return TypedRequest(record["identifier"], answer, issue_id, record.get("event_id"))
        answer = fmt.parse_typed(text)
        if answer and answer.identifier.startswith(f"{self.team_key}-"):
            return TypedRequest(answer.identifier, answer)
        return None

    async def answer_text(self, request: TypedRequest, room_id: str, event_id: str) -> bool:
        """Post a typed answer. A LinearError from the issue lookup goes to the caller."""
        identifier = request.identifier
        thread_id = request.thread_id
        issue = await self.linear.get_issue(request.issue_id or identifier)
        if issue is None or not issue.identifier.startswith(f"{self.team_key}-"):
            await self._say(room_id, f"{identifier} is not an owner question. I did not post an answer.",
                            thread_id, event_id)
            return False
        answer = request.answer
        if answer.number is not None:
            question = fmt.parse(issue.description)
            if question is None:
                await self._say(
                    room_id, f"{identifier} has no numbered options. Type `{identifier} answer: <your answer>`.",
                    thread_id, event_id)
                return False
            if not 1 <= answer.number <= len(question.options):
                await self._say(room_id, f"{identifier} has options 1 to {len(question.options)}.",
                                thread_id, event_id)
                return False
            body = fmt.option_answer(answer.number, question.options[answer.number - 1])
        else:
            body = fmt.text_answer(answer.text or "")
        return await self._answer(
            issue.id, issue.identifier, body, via="typed", room_id=room_id, thread_id=thread_id,
            reply_to=event_id, issue=issue, quiet_repeat=False)

    async def handle_text(
        self, room_id: str, event_id: str, sender: str, text: str, *,
        reply_to: Optional[str] = None, thread_id: Optional[str] = None,
    ) -> bool:
        """Match and post. Return True when the text was a typed answer."""
        request = self.match_text(room_id, sender, text, reply_to=reply_to, thread_id=thread_id)
        if request is None:
            return False
        await self.answer_text(request, room_id, event_id)
        return True

    # Shared -----------------------------------------------------------------

    @staticmethod
    def _has_answer(comments) -> Optional[str]:
        """Only an ``Owner answer:`` comment counts. Another comment by the
        owner, for example a question about an option, does not block a tap."""
        for comment in comments:
            if comment.body.lstrip().startswith(ANSWER_PREFIX):
                return comment.body
        return None

    async def _answer(
        self, issue_id: str, identifier: str, answer: str, *, via: str, room_id: str,
        thread_id: Optional[str], reply_to: Optional[str], issue: Optional[Issue] = None,
        quiet_repeat: bool,
    ) -> bool:
        async with self._answer_lock:
            record = self.store.get(issue_id)
            if record and record.get("answer"):
                if not quiet_repeat:
                    await self._say(room_id, f"{identifier} has an answer already. I did not post again.",
                                    thread_id, reply_to)
                return False
            if not await self.ensure_writer():
                await self._say(room_id, f"I cannot post as you on Linear now. Answer {identifier} in Linear.",
                                thread_id, reply_to)
                return False
            try:
                if issue is None:
                    issue = await self.linear.get_issue(issue_id)
                if issue is None:
                    await self._say(room_id, f"I did not find {identifier} in Linear. I did not post an answer.",
                                    thread_id, reply_to)
                    return False
                if not issue.is_open:
                    await self.store.set_closed(issue_id, True)
                    await self._say(room_id, f"{identifier} is closed. I did not post an answer.",
                                    thread_id, reply_to)
                    return False
                if self.label not in issue.labels:
                    await self._say(
                        room_id, f"{identifier} does not have the label {self.label} now. I did not post an answer.",
                        thread_id, reply_to)
                    return False
                # Before each post, also after a failed or timed-out post: the
                # answer can be on Linear already.
                existing = self._has_answer(await self.linear.comments(issue.id))
                if existing is not None:
                    await self.store.record_answer(issue_id, identifier, existing, "linear")
                    await self._say(
                        room_id, f"{identifier} has an owner answer on Linear already. I did not post again.",
                        thread_id, reply_to)
                    return False
                await self.linear.post_comment(issue.id, answer)
            except LinearError as exc:
                logger.warning("owner-questions: %s: %s", identifier, exc)
                await self._say(room_id, f"Linear failed for {identifier}. Try again later.", thread_id, reply_to)
                return False
            await self.store.record_answer(issue_id, identifier, answer, via)
            await self._say(room_id, f"Posted on {identifier}: {answer}", thread_id, reply_to)
            return True

    async def _say(self, room_id: str, text: str, thread_id: Optional[str], reply_to: Optional[str]) -> None:
        await self.messenger.send_text(room_id, text, thread_id=thread_id, reply_to=reply_to)
