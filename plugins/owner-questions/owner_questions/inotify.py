"""Watch a directory with Linux inotify, through ctypes (standard library only).

The watcher adds the inotify file descriptor to the event loop. The loop
calls back when the kernel reports a change. There is no timer and no poll
interval: a file that arrives is handled at once.
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import logging
import os
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("owner_questions")

IN_CLOSE_WRITE = 0x00000008
IN_MOVED_TO = 0x00000080
IN_NONBLOCK = os.O_NONBLOCK
IN_CLOEXEC = os.O_CLOEXEC


class InotifyError(OSError):
    pass


class DirectoryWatcher:
    """Call ``on_change`` each time a file is moved into, or written and
    closed in, ``directory``. ``on_change`` must be cheap and must not raise."""

    def __init__(self, directory: Path, on_change: Callable[[], None]):
        self.directory = Path(directory)
        self.on_change = on_change
        self._fd: Optional[int] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    @staticmethod
    def _libc() -> ctypes.CDLL:
        return ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        libc = self._libc()
        fd = libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
        if fd < 0:
            raise InotifyError(ctypes.get_errno(), "inotify_init1 failed")
        mask = IN_MOVED_TO | IN_CLOSE_WRITE
        if libc.inotify_add_watch(fd, os.fsencode(str(self.directory)), mask) < 0:
            errno = ctypes.get_errno()
            os.close(fd)
            raise InotifyError(errno, f"inotify_add_watch failed for {self.directory}")
        self._fd, self._loop = fd, loop
        loop.add_reader(fd, self._readable)

    def _readable(self) -> None:
        # Read all queued events. The names are not needed: the callback lists
        # the directory, so one call covers any number of events.
        try:
            while os.read(self._fd, 65536):
                pass
        except BlockingIOError:
            pass
        except OSError as exc:
            logger.warning("owner-chat: inotify read failed: %s", exc)
        try:
            self.on_change()
        except Exception as exc:
            logger.warning("owner-chat: inotify callback failed: %s", exc)

    def close(self) -> None:
        if self._fd is None:
            return
        try:
            if self._loop is not None:
                self._loop.remove_reader(self._fd)
        finally:
            os.close(self._fd)
            self._fd = self._loop = None
