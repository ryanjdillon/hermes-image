import json
import tempfile
import unittest
from pathlib import Path

from camera_alerts.store import KEEP_SECONDS, AlertStore

T0 = 1_800_000_000.0


class StoreTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "camera-alerts" / "state.json"
        self.now = T0

    def store(self):
        return AlertStore(self.path, clock=lambda: self.now)

    async def test_state_survives_a_restart(self):
        store = self.store()
        await store.add_message({"event_id": "$a", "camera": "frontdoor", "time": T0})
        await store.mark_summarised("$a", "r1")
        await store.add_review("r1")
        again = self.store()
        self.assertEqual(again.messages()[0]["review_id"], "r1")
        self.assertTrue(again.has_review("r1"))
        self.assertEqual(again.last_message("frontdoor")["event_id"], "$a")
        self.assertIsNone(again.last_message("driveway"))

    async def test_old_entries_are_pruned(self):
        store = self.store()
        await store.add_message({"event_id": "$a", "camera": "frontdoor", "time": T0})
        await store.add_review("r1")
        self.now = T0 + KEEP_SECONDS + 1
        await store.add_message({"event_id": "$b", "camera": "frontdoor", "time": self.now})
        self.assertEqual([m["event_id"] for m in store.messages()], ["$b"])
        self.assertFalse(store.has_review("r1"))

    def test_bad_file_is_moved_aside(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json")
        with self.assertLogs("camera_alerts", "ERROR"):
            store = self.store()
        self.assertEqual(store.messages(), [])
        self.assertTrue((self.path.parent / f"state.json.bad-{int(T0)}").exists())

    def test_unknown_version_is_moved_aside(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"version": 99}))
        with self.assertLogs("camera_alerts", "ERROR"):
            self.assertEqual(self.store().messages(), [])
