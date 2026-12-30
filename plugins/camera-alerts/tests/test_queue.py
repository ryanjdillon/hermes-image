import json
import os
import tempfile
import unittest
from pathlib import Path

from camera_alerts import queue
from camera_alerts.core import BadMessage


class QueueTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.now = 1_800_000_000.0
        self.seen, self.answer = [], True
        self.reader = queue.QueueReader(self.dir, self.handle, clock=lambda: self.now)

    async def handle(self, message):
        self.seen.append(message)
        if message.get("bad"):
            raise BadMessage("bad")
        return self.answer

    def put(self, name, body):
        path = self.dir / name
        path.write_text(body if isinstance(body, str) else json.dumps(body))
        os.utime(path, (self.now, self.now))
        return path

    async def test_files_are_handled_oldest_first_and_deleted(self):
        self.put("2.json", {"n": 2})
        self.put("1.json", {"n": 1})
        self.put(".3.json.tmp", {"n": 3})
        self.assertEqual(await self.reader.drain(), 2)
        self.assertEqual(self.seen, [{"n": 1}, {"n": 2}])
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), [".3.json.tmp"])

    async def test_bad_files_are_set_aside(self):
        self.put("1.json", "{nope")
        self.put("2.json", {"bad": True})
        with self.assertLogs("camera_alerts", "ERROR"):
            await self.reader.drain()
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), [".bad-1.json", ".bad-2.json"])

    async def test_failed_file_waits_then_is_dropped(self):
        path = self.put("1.json", {"n": 1})
        self.answer = False
        await self.reader.drain()
        await self.reader.drain()
        self.assertEqual(len(self.seen), 1)  # waits RETRY_SECONDS
        self.now += queue.RETRY_SECONDS + 1
        await self.reader.drain()
        self.assertEqual(len(self.seen), 2)
        self.assertTrue(path.exists())
        self.now += queue.GIVE_UP_SECONDS
        with self.assertLogs("camera_alerts", "ERROR"):
            await self.reader.drain()
        self.assertFalse(path.exists())
