"""Read the queue directory that the webhook-handler sidecar writes.

The sidecar writes each file to a name that starts with a dot and then
renames it, so a file without a dot is complete. The files are read oldest
name first. A done file is deleted. A file that Matrix could not take waits
``RETRY_SECONDS`` and is then tried again, until it is ``GIVE_UP_SECONDS``
old. A file that can never be handled is renamed to ``.bad-<name>``; only the
newest ``MAX_BAD_FILES`` such files are kept.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Optional

from .core import BadMessage

logger = logging.getLogger("camera_alerts")

POLL_SECONDS = 1.0
RETRY_SECONDS = 10.0
GIVE_UP_SECONDS = 600.0
MAX_BAD_FILES = 50


class QueueReader:
    def __init__(self, directory: Path, handle: Callable[[Mapping[str, Any]], Awaitable[bool]], *,
                 clock: Callable[[], float] = time.time):
        self.directory = Path(directory)
        self.handle = handle
        self.clock = clock
        self._next_try: dict[str, float] = {}

    def _files(self) -> list[Path]:
        return sorted(p for p in self.directory.iterdir()
                      if p.is_file() and not p.name.startswith(".") and p.suffix == ".json")

    async def drain(self) -> int:
        """Handle the files that are due. Return the number done."""
        done = 0
        now = self.clock()
        for path in self._files():
            if self._next_try.get(path.name, 0.0) > now:
                continue
            try:
                message = json.loads(path.read_text(encoding="utf-8"))
                ok = await self.handle(message)
            except FileNotFoundError:
                continue
            except (BadMessage, ValueError) as exc:
                self._set_aside(path, exc)
                continue
            if ok:
                path.unlink(missing_ok=True)
                self._next_try.pop(path.name, None)
                done += 1
                continue
            try:
                age = now - path.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > GIVE_UP_SECONDS:
                logger.error("camera-alerts: Matrix did not take %s in %.0f s; dropped", path.name, age)
                path.unlink(missing_ok=True)
                self._next_try.pop(path.name, None)
            else:
                logger.warning("camera-alerts: Matrix did not take %s; it waits", path.name)
                self._next_try[path.name] = now + RETRY_SECONDS
        return done

    async def run(self, poll: float = POLL_SECONDS, rounds: Optional[int] = None) -> None:
        done = 0
        while rounds is None or done < rounds:
            try:
                await self.drain()
            except Exception as exc:
                logger.warning("camera-alerts: queue drain failed: %s", exc, exc_info=True)
            done += 1
            await asyncio.sleep(poll)

    def _set_aside(self, path: Path, exc: Exception) -> None:
        aside = path.with_name(f".bad-{path.name}")
        try:
            os.replace(path, aside)
        except OSError as move_error:
            logger.error("camera-alerts: cannot move %s aside: %s", path.name, move_error)
        logger.error("camera-alerts: %s moved to %s: %s", path.name, aside.name, exc)
        bad = sorted(p for p in self.directory.iterdir() if p.name.startswith(".bad-"))
        for old in bad[:-MAX_BAD_FILES]:
            old.unlink(missing_ok=True)
