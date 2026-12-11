"""The durable map from a Matrix event to an owner question.

One JSON file holds the state. Each write goes to a temporary file first and
then replaces the old file, so a crash never leaves a half-written file. The
file is on the Hermes data volume, so the state survives a pod restart.
The write and the fsync run in a worker thread, so they do not stop the event
loop. A lock keeps the writes in order.

A file that is not valid JSON, or that has an unknown version, is moved aside
to ``state.json.bad-<time>`` and the store starts empty. Then Hermes sends each
open question one more time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

VERSION = 1

logger = logging.getLogger("owner_questions")


def write_atomic(path: Path, text: str) -> None:
    """Write to a temporary file in the same directory, fsync it and then
    replace ``path``. A crash never leaves a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _empty() -> dict[str, Any]:
    return {"version": VERSION, "questions": {}, "events": {}}


class QuestionStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._data: dict[str, Any] = self._load()
        self._save_lock = asyncio.Lock()

    def _load(self) -> dict[str, Any]:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return _empty()
        try:
            data = json.loads(raw.decode("utf-8"))
            valid = (isinstance(data, dict) and data.get("version") == VERSION
                     and isinstance(data.get("questions", {}), dict)
                     and isinstance(data.get("events", {}), dict))
        except ValueError:
            valid = False
        if not valid:
            aside = self.path.with_name(f"{self.path.name}.bad-{int(time.time())}")
            os.replace(self.path, aside)
            logger.error("owner-questions: bad state file moved to %s; starting empty", aside)
            return _empty()
        data.setdefault("questions", {})
        data.setdefault("events", {})
        return data

    async def _save(self) -> None:
        async with self._save_lock:
            text = json.dumps(self._data, indent=2, sort_keys=True) + "\n"
            await asyncio.to_thread(self._write, text)

    def _write(self, text: str) -> None:
        write_atomic(self.path, text)

    def get(self, issue_id: str) -> Optional[dict[str, Any]]:
        return self._data["questions"].get(issue_id)

    def by_event(self, event_id: str) -> Optional[tuple[str, dict[str, Any]]]:
        issue_id = self._data["events"].get(event_id)
        if not issue_id:
            return None
        question = self.get(issue_id)
        return (issue_id, question) if question else None

    def is_sent(self, issue_id: str) -> bool:
        """True when the picker was sent or the question has an answer. A
        question with an answer (for example a typed one) gets no picker."""
        question = self.get(issue_id)
        return bool(question and (question.get("event_id") or question.get("answer")))

    async def record_sent(
        self, issue_id: str, identifier: str, room_id: str, event_id: str, options: list[str]
    ) -> None:
        old = self.get(issue_id) or {}
        self._data["questions"][issue_id] = {
            "identifier": identifier,
            "room_id": room_id,
            "event_id": event_id,
            "options": list(options),
            "sent_at": time.time(),
            "answer": old.get("answer"),  # never drop an answer
            "closed": False,
        }
        self._data["events"][event_id] = issue_id
        await self._save()

    async def record_answer(self, issue_id: str, identifier: str, answer: str, via: str) -> None:
        question = self._data["questions"].setdefault(
            issue_id,
            {"identifier": identifier, "room_id": "", "event_id": "", "options": [],
             "sent_at": None, "answer": None, "closed": False},
        )
        question["answer"] = {"text": answer, "via": via, "at": time.time()}
        await self._save()

    async def set_closed(self, issue_id: str, closed: bool) -> None:
        """Record the last known state. A reopened issue becomes open again.
        Its answer stays: see the README, "Reopened questions"."""
        question = self.get(issue_id)
        if question is not None and bool(question.get("closed")) != closed:
            question["closed"] = closed
            await self._save()
