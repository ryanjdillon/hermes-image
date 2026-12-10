import json
import tempfile
import unittest
from pathlib import Path

from owner_questions.store import QuestionStore


class StoreTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "owner-questions" / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    async def test_empty_when_no_file(self):
        store = QuestionStore(self.path)
        self.assertIsNone(store.by_event("$e1"))
        self.assertFalse(store.is_sent("i1"))

    async def test_survives_a_restart(self):
        await QuestionStore(self.path).record_sent("i1", "BUS-65", "!room", "$e1", ["A", "B"])
        store = QuestionStore(self.path)  # a new process reads the file
        self.assertTrue(store.is_sent("i1"))
        issue_id, record = store.by_event("$e1")
        self.assertEqual(issue_id, "i1")
        self.assertEqual(record["options"], ["A", "B"])

    async def test_answer_and_close_persist(self):
        store = QuestionStore(self.path)
        await store.record_sent("i1", "BUS-65", "!room", "$e1", ["A", "B"])
        await store.record_answer("i1", "BUS-65", "Owner answer: 1. A", "reaction")
        await store.set_closed("i1", True)
        record = QuestionStore(self.path).get("i1")
        self.assertEqual(record["answer"]["text"], "Owner answer: 1. A")
        self.assertTrue(record["closed"])

    async def test_reopen(self):
        store = QuestionStore(self.path)
        await store.record_sent("i1", "BUS-65", "!room", "$e1", ["A", "B"])
        await store.set_closed("i1", True)
        await store.set_closed("i1", False)
        self.assertFalse(QuestionStore(self.path).get("i1")["closed"])
        await store.set_closed("unknown", True)  # no record: nothing to do
        self.assertIsNone(store.get("unknown"))

    async def test_answer_for_a_question_that_was_not_sent(self):
        store = QuestionStore(self.path)
        await store.record_answer("i9", "BUS-41", "Owner answer: later", "typed")
        self.assertTrue(QuestionStore(self.path).is_sent("i9"))  # no picker after an answer
        self.assertIsNone(QuestionStore(self.path).by_event(""))
        self.assertIsNotNone(QuestionStore(self.path).get("i9")["answer"])

    async def test_no_temporary_files_stay(self):
        await QuestionStore(self.path).record_sent("i1", "BUS-65", "!room", "$e1", ["A", "B"])
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["state.json"])
        self.assertEqual(json.loads(self.path.read_text())["version"], 1)

    async def _assert_moved_aside(self, content):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            self.path.write_bytes(content)
        else:
            self.path.write_text(content)
        with self.assertLogs("owner_questions", "ERROR"):
            store = QuestionStore(self.path)
        self.assertIsNone(store.by_event("$e1"))
        names = [p.name for p in self.path.parent.iterdir()]
        self.assertNotIn("state.json", names)
        self.assertEqual(len([n for n in names if n.startswith("state.json.bad-")]), 1)
        await store.record_sent("i1", "BUS-65", "!room", "$e1", ["A", "B"])
        self.assertTrue(QuestionStore(self.path).is_sent("i1"))

    async def test_corrupt_file_is_moved_aside(self):
        await self._assert_moved_aside("{not json")

    async def test_unknown_version_is_moved_aside(self):
        await self._assert_moved_aside('{"version": 99}')

    async def test_invalid_utf8_is_moved_aside(self):
        await self._assert_moved_aside(b'{"version": 1, "questions": {"\xff": 1}}')

    async def test_answer_counts_as_sent_and_is_kept(self):
        store = QuestionStore(self.path)
        await store.record_answer("i1", "BUS-65", "Owner answer: 1. A", "typed")
        self.assertTrue(store.is_sent("i1"))
        await store.record_sent("i1", "BUS-65", "!room", "$e1", ["A", "B"])
        self.assertEqual(QuestionStore(self.path).get("i1")["answer"]["text"], "Owner answer: 1. A")

    async def test_wrong_shape_is_moved_aside(self):
        await self._assert_moved_aside('{"version": 1, "questions": []}')


if __name__ == "__main__":
    unittest.main()
