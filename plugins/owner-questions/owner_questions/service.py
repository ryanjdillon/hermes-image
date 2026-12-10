"""Send owner questions to Matrix and post the owner's answers on Linear.

The service has no Matrix or Hermes imports. The Matrix wiring in
``matrix.py`` gives it a messenger, so the tests can run without mautrix.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional, Protocol

from . import fmt
from .linear import Issue, LinearClient, LinearError
from .store import QuestionStore

logger = logging.getLogger("owner_questions")


class Messenger(Protocol):
    async def send_text(
        self, room_id: str, text: str, *, thread_id: Optional[str] = None,
        reply_to: Optional[str] = None,
    ) -> Optional[str]: ...

    async def react(self, room_id: str, event_id: str, key: str) -> None: ...


class OwnerQuestions:
    def __init__(
        self, *, linear: LinearClient, store: QuestionStore, messenger: Messenger,
        owner_matrix_user: str, room_id: str, label: str = "owner-question",
        team_key: str = "BUS", linear_owner_id: str = "",
    ):
        self.linear = linear
        self.store = store
        self.messenger = messenger
        self.owner = owner_matrix_user
        self.room_id = room_id
        self.label = label
        self.team_key = team_key.upper()
        self.linear_owner_id = linear_owner_id
        self._sync_lock = asyncio.Lock()
        self._answer_lock = asyncio.Lock()
        self._writer_checked = False

    # Send ----------------------------------------------------------------

    async def sync(self) -> list[str]:
        """Send each open owner question in the format that was not sent yet.

        Return the identifiers that were sent. A second run sends nothing new.
        """
        sent: list[str] = []
        async with self._sync_lock:
            for issue in await self.linear.open_questions():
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
                self.store.record_sent(
                    issue.id, issue.identifier, self.room_id, event_id, list(question.options))
                for key in fmt.KEYCAPS[: len(question.options)]:
                    await self.messenger.react(self.room_id, event_id, key)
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
        if record.get("room_id") != room_id or record.get("answer") or record.get("closed"):
            return False
        options = record.get("options") or []
        keys = fmt.KEYCAPS[: len(options)]
        if key not in keys:
            return False
        number = keys.index(key) + 1
        return await self._answer(
            issue_id, record["identifier"], fmt.option_answer(number, options[number - 1]),
            via="reaction", room_id=room_id, thread_id=reacts_to, reply_to=None)

    # Answer by typed reply --------------------------------------------------

    async def handle_text(self, room_id: str, event_id: str, sender: str, text: str) -> bool:
        """Handle a typed answer: ``BUS-41 2`` or ``BUS-41: own words``.

        Return True when the text is a typed answer from the owner. The caller
        then does not give the text to the agent.
        """
        if sender != self.owner or not text:
            return False
        option_match = fmt.TYPED_OPTION.match(text)
        text_match = None if option_match else fmt.TYPED_TEXT.match(text)
        match = option_match or text_match
        if not match:
            return False
        identifier = match.group(1).upper()
        if not identifier.startswith(f"{self.team_key}-"):
            return False
        issue = await self.linear.get_issue(identifier)
        if issue is None or not self._is_owner_question(issue):
            await self._reply(room_id, event_id, f"{identifier} is not an owner question. I did not post an answer.")
            return True
        if option_match:
            question = fmt.parse(issue.description)
            number = int(option_match.group(2))
            if question is None:
                await self._reply(
                    room_id, event_id,
                    f"{identifier} has no numbered options. Type `{identifier}: <your answer>`.")
                return True
            if not 1 <= number <= len(question.options):
                await self._reply(
                    room_id, event_id, f"{identifier} has options 1 to {len(question.options)}.")
                return True
            answer = fmt.option_answer(number, question.options[number - 1])
        else:
            answer = fmt.text_answer(text_match.group(2))
        record = self.store.get(issue.id)
        if record and record.get("answer"):
            await self._reply(room_id, event_id, f"{identifier} has an answer already. I did not post again.")
            return True
        await self._answer(
            issue.id, identifier, answer, via="typed", room_id=room_id, thread_id=None,
            reply_to=event_id, issue=issue)
        return True

    # Shared -----------------------------------------------------------------

    def _is_owner_question(self, issue: Issue) -> bool:
        return self.label in issue.labels and issue.identifier.startswith(f"{self.team_key}-")

    async def _check_writer(self) -> bool:
        """The plugin imports a comment as an answer only from the owner's Linear user."""
        if not self.linear_owner_id:
            return True
        if not self._writer_checked:
            viewer = await self.linear.viewer_id()
            if viewer != self.linear_owner_id:
                logger.error("owner-questions: the Linear key is not the owner's user; no answer posted")
                return False
            self._writer_checked = True
        return True

    async def _answer(
        self, issue_id: str, identifier: str, answer: str, *, via: str, room_id: str,
        thread_id: Optional[str], reply_to: Optional[str], issue: Optional[Issue] = None,
    ) -> bool:
        async with self._answer_lock:
            record = self.store.get(issue_id)
            if record and record.get("answer"):
                return False  # a second tap while the first one was in progress
            try:
                if issue is None:
                    issue = await self.linear.get_issue(issue_id)
                if issue is None or not issue.is_open or not self._is_owner_question(issue):
                    self.store.record_closed(issue_id)
                    await self.messenger.send_text(
                        room_id, f"{identifier} is closed. I did not post an answer.",
                        thread_id=thread_id, reply_to=reply_to)
                    return False
                if not await self._check_writer():
                    await self.messenger.send_text(
                        room_id, f"I cannot post as you on Linear. Answer {identifier} in Linear.",
                        thread_id=thread_id, reply_to=reply_to)
                    return False
                await self.linear.post_comment(issue.id, answer)
            except LinearError as exc:
                logger.warning("owner-questions: %s: %s", identifier, exc)
                await self.messenger.send_text(
                    room_id, f"Linear failed for {identifier}. Try again later.",
                    thread_id=thread_id, reply_to=reply_to)
                return False
            self.store.record_answer(issue_id, identifier, answer, via)
            await self.messenger.send_text(
                room_id, f"Posted on {identifier}: {answer}", thread_id=thread_id, reply_to=reply_to)
            return True

    async def _reply(self, room_id: str, event_id: str, text: str) -> None:
        await self.messenger.send_text(room_id, text, reply_to=event_id)
