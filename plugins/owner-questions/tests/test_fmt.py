import unittest

from owner_questions import fmt

FORMATTED = """From: Improvement PCL-12

**Question:** Do we start the POC for the scrap sorter?

**Options:**

1. Start (recommended): the Chief of Staff opens the POC sprint. The question gets `done`.
2. Wait: nothing starts. The question gets `cancelled`.

**Context:** PCL-90 found two funding calls.

**Deadline:** 2027-01-20

**Answer:** comment on the Linear issue with the option number or your own words.
"""

LEGACY = """Funding call for the skrap product, found in the research scan 2026-11
(PCL-90).

Name: EIC Accelerator
Status: open. \\[read\\]
"""


class ParseTest(unittest.TestCase):
    def test_formatted(self):
        question = fmt.parse(FORMATTED)
        self.assertEqual(question.question, "Do we start the POC for the scrap sorter?")
        self.assertEqual(len(question.options), 2)
        self.assertTrue(question.options[0].startswith("Start (recommended): "))
        self.assertTrue(question.options[1].startswith("Wait: "))
        self.assertEqual(question.deadline, "2027-01-20")

    def test_linear_escapes(self):
        escaped = FORMATTED.replace("1. Start (recommended)", "1\\. Start \\(recommended\\)")
        question = fmt.parse(escaped)
        self.assertEqual(question.options[0][:20], "Start (recommended):")

    def test_legacy_is_not_formatted(self):
        self.assertIsNone(fmt.parse(LEGACY))
        self.assertIsNone(fmt.parse(""))

    def test_one_option_is_not_formatted(self):
        one = FORMATTED.replace("2. Wait: nothing starts. The question gets `cancelled`.\n", "")
        self.assertIsNone(fmt.parse(one))

    def test_options_out_of_order_are_not_formatted(self):
        self.assertIsNone(fmt.parse(FORMATTED.replace("2. Wait", "3. Wait")))

    def test_picker_text(self):
        text = fmt.picker_text("BUS-65", "PCL-1: Owner decision: start POC", fmt.parse(FORMATTED))
        self.assertIn("BUS-65", text)
        self.assertIn(f"{fmt.KEYCAPS[0]} Start (recommended)", text)
        self.assertIn(f"{fmt.KEYCAPS[1]} Wait", text)
        self.assertIn("Deadline: 2027-01-20", text)

    def test_keycaps_match_the_built_in_picker(self):
        self.assertEqual(fmt.KEYCAPS[0], "1️⃣")
        self.assertEqual(fmt.KEYCAPS[9], "\U0001f51f")

    def test_answers(self):
        self.assertEqual(fmt.option_answer(2, "Wait: x"), "Owner answer: 2. Wait: x")
        self.assertEqual(fmt.text_answer("later"), "Owner answer: later")


if __name__ == "__main__":
    unittest.main()
