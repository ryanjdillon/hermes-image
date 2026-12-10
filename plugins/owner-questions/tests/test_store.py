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
        self.assertEqual(store.by_identifier("BUS-65")[0], "i1")

    def test_answer_and_close_persist(self):
        store = QuestionStore(self.path)
        store.record_sent("i1", "BUS-65", "!room", "$e1", ["A", "B"])
        store.record_answer("i1", "BUS-65", "Owner answer: 1. A", "reaction")
        store.record_closed("i1")
        record = QuestionStore(self.path).get("i1")
        self.assertEqual(record["answer"]["text"], "Owner answer: 1. A")
        self.assertTrue(record["closed"])

    def test_answer_for_a_question_that_was_not_sent(self):
        store = QuestionStore(self.path)
        store.record_answer("i9", "BUS-41", "Owner answer: later", "typed")
        self.assertFalse(QuestionStore(self.path).is_sent("i9"))
        self.assertIsNotNone(QuestionStore(self.path).get("i9")["answer"])

    def test_no_temporary_files_stay(self):
        QuestionStore(self.path).record_sent("i1", "BUS-65", "!room", "$e1", ["A", "B"])
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["state.json"])
        self.assertEqual(json.loads(self.path.read_text())["version"], 1)

    def test_unknown_version_fails(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{"version": 99}')
        with self.assertRaises(ValueError):
            QuestionStore(self.path)


if __name__ == "__main__":
    unittest.main()
