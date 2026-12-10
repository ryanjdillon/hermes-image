"""The durable map from a Matrix event to an owner question.

One JSON file holds the state. Each write goes to a temporary file first and
then replaces the old file, so a crash never leaves a half-written file. The
file is on the Hermes data volume, so the state survives a pod restart.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

VERSION = 1


class QuestionStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": VERSION, "questions": {}, "events": {}}
        if not isinstance(data, dict) or data.get("version") != VERSION:
            raise ValueError(f"{self.path}: unknown state version")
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

    def by_identifier(self, identifier: str) -> Optional[tuple[str, dict[str, Any]]]:
        for issue_id, question in self._data["questions"].items():
            if question.get("identifier") == identifier:
                return issue_id, question
        return None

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

    def record_answer(
        self, issue_id: str, identifier: str, answer: str, via: str
    ) -> None:
        question = self._data["questions"].setdefault(
            issue_id,
            {"identifier": identifier, "room_id": "", "event_id": "", "options": [],
             "sent_at": None, "answer": None, "closed": False},
        )
        question["answer"] = {"text": answer, "via": via, "at": time.time()}
        self._save()

    def record_closed(self, issue_id: str) -> None:
        question = self.get(issue_id)
        if question is not None and not question.get("closed"):
            question["closed"] = True
            self._save()
