"""The alert messages that can still get a summary, and the review ids used.

One JSON file on the Hermes volume, so a restart between an alert and its
summary still gives the edit. Each write goes to a temporary file first and
then replaces the old file. Entries older than ``KEEP_SECONDS`` are removed at
each write. A file that is not valid JSON is moved aside and the store starts
empty: then a summary that comes later finds no message and is dropped.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

VERSION = 1
KEEP_SECONDS = 24 * 3600

logger = logging.getLogger("camera_alerts")


def _write_atomic(path: Path, text: str) -> None:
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
    return {"version": VERSION, "messages": [], "reviews": {}}


class AlertStore:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.clock = clock
        self._data = self._load()
        self._lock = asyncio.Lock()

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if (isinstance(data, dict) and data.get("version") == VERSION
                    and isinstance(data.get("messages"), list) and isinstance(data.get("reviews"), dict)):
                return data
            raise ValueError("unknown layout")
        except FileNotFoundError:
            return _empty()
        except (OSError, ValueError) as exc:
            aside = self.path.with_name(f"{self.path.name}.bad-{int(self.clock())}")
            try:
                os.replace(self.path, aside)
            except OSError:
                pass
            logger.error("camera-alerts: state file not usable, moved to %s: %s", aside.name, exc)
            return _empty()

    def messages(self) -> list[dict]:
        return list(self._data["messages"])

    def last_message(self, camera: str) -> Optional[dict]:
        found = [m for m in self._data["messages"] if m.get("camera") == camera]
        return max(found, key=lambda m: float(m["time"])) if found else None

    def has_review(self, review_id: str) -> bool:
        return review_id in self._data["reviews"]

    async def add_message(self, message: dict) -> None:
        self._data["messages"].append(message)
        await self._save()

    async def mark_summarised(self, event_id: str, review_id: str) -> None:
        for message in self._data["messages"]:
            if message.get("event_id") == event_id:
                message["review_id"] = review_id
        await self._save()

    async def add_review(self, review_id: str) -> None:
        self._data["reviews"][review_id] = self.clock()
        await self._save()

    def _prune(self) -> None:
        floor = self.clock() - KEEP_SECONDS
        self._data["messages"] = [m for m in self._data["messages"] if float(m.get("time", 0)) >= floor]
        self._data["reviews"] = {k: v for k, v in self._data["reviews"].items() if float(v) >= floor}

    async def _save(self) -> None:
        async with self._lock:
            self._prune()
            text = json.dumps(self._data, sort_keys=True)
            await asyncio.to_thread(_write_atomic, self.path, text)
