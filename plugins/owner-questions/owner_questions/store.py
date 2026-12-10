"""The durable map from a Matrix event to an owner question.

One JSON file holds the state. Each write goes to a temporary file first and
then replaces the old file, so a crash never leaves a half-written file. The
file is on the Hermes data volume, so the state survives a pod restart.

A file that is not valid JSON, or that has an unknown version, is moved aside
to ``state.json.bad-<time>`` and the store starts empty. Then Hermes sends each
open question one more time.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

VERSION = 1

logger = logging.getLogger("owner_questions")


def _empty() -> dict[str, Any]:
    return {"version": VERSION, "questions": {}, "events": {}}


class QuestionStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return _empty()
        try:
            data = json.loads(text)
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

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".state-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._data, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def get(self, issue_id: str) -> Optional[dict[str, Any]]:
        return self._data["questions"].get(issue_id)

    def by_event(self, event_id: str) -> Optional[tuple[str, dict[str, Any]]]:
        issue_id = self._data["events"].get(event_id)
        if not issue_id:
            return None
        question = self.get(issue_id)
        return (issue_id, question) if question else None

    def is_sent(self, issue_id: str) -> bool:
        question = self.get(issue_id)
        return bool(question and question.get("event_id"))

    def record_sent(
        self, issue_id: str, identifier: str, room_id: str, event_id: str, options: list[str]
    ) -> None:
        self._data["questions"][issue_id] = {
            "identifier": identifier,
            "room_id": room_id,
            "event_id": event_id,
            "options": list(options),
            "sent_at": time.time(),
            "answer": None,
            "closed": False,
        }
        self._data["events"][event_id] = issue_id
        self._save()

    def record_answer(self, issue_id: str, identifier: str, answer: str, via: str) -> None:
        question = self._data["questions"].setdefault(
            issue_id,
            {"identifier": identifier, "room_id": "", "event_id": "", "options": [],
             "sent_at": None, "answer": None, "closed": False},
        )
        question["answer"] = {"text": answer, "via": via, "at": time.time()}
        self._save()

    def set_closed(self, issue_id: str, closed: bool) -> None:
        """Record the last known state. A reopened issue becomes open again."""
        question = self.get(issue_id)
        if question is not None and bool(question.get("closed")) != closed:
            question["closed"] = closed
            self._save()
