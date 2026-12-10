import json
import tempfile
import unittest
from pathlib import Path

from owner_questions.store import QuestionStore


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "owner-questions" / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_empty_when_no_file(self):
        store = QuestionStore(self.path)
        self.assertIsNone(store.by_event("$e1"))
        self.assertFalse(store.is_sent("i1"))

    def test_survives_a_restart(self):
        QuestionStore(self.path).record_sent("i1", "BUS-65", "!room", "$e1", ["A", "B"])
        store = QuestionStore(self.path)  # a new process reads the file
        self.assertTrue(store.is_sent("i1"))
        issue_id, record = store.by_event("$e1")
        self.assertEqual(issue_id, "i1")
        self.assertEqual(record["options"], ["A", "B"])

    def test_answer_and_close_persist(self):
        store = QuestionStore(self.path)
        store.record_sent("i1", "BUS-65", "!room", "$e1", ["A", "B"])
        store.record_answer("i1", "BUS-65", "Owner answer: 1. A", "reaction")
        store.set_closed("i1", True)
        record = QuestionStore(self.path).get("i1")
        self.assertEqual(record["answer"]["text"], "Owner answer: 1. A")
        self.assertTrue(record["closed"])

    def test_reopen(self):
        store = QuestionStore(self.path)
        store.record_sent("i1", "BUS-65", "!room", "$e1", ["A", "B"])
        store.set_closed("i1", True)
        store.set_closed("i1", False)
        self.assertFalse(QuestionStore(self.path).get("i1")["closed"])
        store.set_closed("unknown", True)  # no record: nothing to do
        self.assertIsNone(store.get("unknown"))

    def test_answer_for_a_question_that_was_not_sent(self):
        store = QuestionStore(self.path)
        store.record_answer("i9", "BUS-41", "Owner answer: later", "typed")
        self.assertFalse(QuestionStore(self.path).is_sent("i9"))
        self.assertIsNotNone(QuestionStore(self.path).get("i9")["answer"])

    def test_no_temporary_files_stay(self):
        QuestionStore(self.path).record_sent("i1", "BUS-65", "!room", "$e1", ["A", "B"])
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["state.json"])
        self.assertEqual(json.loads(self.path.read_text())["version"], 1)

    def _assert_moved_aside(self, content):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(content)
        with self.assertLogs("owner_questions", "ERROR"):
            store = QuestionStore(self.path)
        self.assertIsNone(store.by_event("$e1"))
        names = [p.name for p in self.path.parent.iterdir()]
        self.assertNotIn("state.json", names)
        self.assertEqual(len([n for n in names if n.startswith("state.json.bad-")]), 1)
        store.record_sent("i1", "BUS-65", "!room", "$e1", ["A", "B"])
        self.assertTrue(QuestionStore(self.path).is_sent("i1"))

    def test_corrupt_file_is_moved_aside(self):
        self._assert_moved_aside("{not json")

    def test_unknown_version_is_moved_aside(self):
        self._assert_moved_aside('{"version": 99}')

    def test_wrong_shape_is_moved_aside(self):
        self._assert_moved_aside('{"version": 1, "questions": []}')


if __name__ == "__main__":
    unittest.main()
