import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from owner_questions import fmt
from owner_questions.linear import Comment, Issue, LinearClient, LinearError
from owner_questions.matrix import AdapterMessenger
from owner_questions.service import OwnerQuestions
from owner_questions.store import QuestionStore

from test_fmt import FORMATTED, LEGACY

OWNER = "@owner:matrix.org"
OWNER_ID = "owner-linear-id"
ROOM = "!room:matrix.org"


def issue(identifier="BUS-65", description=FORMATTED, state="backlog", labels=("owner-question",)):
    return Issue(id=f"uuid-{identifier}", identifier=identifier, title="PCL-1: Owner decision: start POC",
                 description=description, state_type=state, labels=tuple(labels))


class ServiceCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store_path = Path(self.tmp.name) / "state.json"
        self.linear = mock.create_autospec(LinearClient, instance=True)
        self.linear.viewer_id.return_value = OWNER_ID
        self.linear.comments.return_value = []
        self.messenger = mock.create_autospec(AdapterMessenger, instance=True)
        self.messenger.send_text.return_value = "$question"
        self.service = self.make_service()

    def tearDown(self):
        self.tmp.cleanup()

    def make_service(self, **kwargs):
        args = dict(linear=self.linear, store=QuestionStore(self.store_path), messenger=self.messenger,
                    owner_matrix_user=OWNER, room_id=ROOM, linear_owner_id=OWNER_ID)
        args.update(kwargs)
        return OwnerQuestions(**args)

    async def send_one(self, the_issue=None):
        the_issue = the_issue or issue()
        self.linear.open_questions.return_value = [the_issue]
        self.linear.get_issue.return_value = the_issue
        await self.service.sync()
        self.messenger.reset_mock()
        self.messenger.send_text.return_value = "$reply"
        return the_issue

    def said(self):
        return self.messenger.send_text.await_args.args[1]


class SyncTest(ServiceCase):
    def test_owner_id_is_required(self):
        with self.assertRaises(ValueError):
            self.make_service(linear_owner_id="")

    async def test_sync_sends_once_with_keycaps(self):
        self.linear.open_questions.return_value = [issue()]
        self.assertEqual(await self.service.sync(), ["BUS-65"])
        self.messenger.send_text.assert_awaited_once()
        self.assertEqual(
            [c.args[2] for c in self.messenger.react.await_args_list], list(fmt.KEYCAPS[:2]))
        self.assertEqual(await self.service.sync(), [])
        # A restart reads the same file and sends nothing again.
        self.assertEqual(await self.make_service().sync(), [])
        self.messenger.send_text.assert_awaited_once()

    async def test_sync_skips_legacy_questions(self):
        self.linear.open_questions.return_value = [issue("BUS-41", description=LEGACY)]
        self.assertEqual(await self.service.sync(), [])
        self.messenger.send_text.assert_not_awaited()

    async def test_failed_keycap_does_not_stop_the_sync(self):
        self.linear.open_questions.return_value = [issue(), issue("BUS-66")]
        self.messenger.react.side_effect = [RuntimeError("rate limited"), None, None, None]
        with self.assertLogs("owner_questions", "WARNING"):
            self.assertEqual(await self.service.sync(), ["BUS-65", "BUS-66"])
        self.assertEqual(self.messenger.react.await_count, 4)

    async def test_typed_answer_then_sync_sends_no_picker(self):
        self.linear.get_issue.return_value = issue()
        self.assertTrue(await self.service.handle_text(ROOM, "$typed", OWNER, "BUS-65 answer 1"))
        self.messenger.reset_mock()
        self.linear.open_questions.return_value = [issue()]
        self.assertEqual(await self.service.sync(), [])
        self.messenger.send_text.assert_not_awaited()
        self.assertIsNotNone(QuestionStore(self.store_path).get("uuid-BUS-65")["answer"])

    async def test_sync_retries_after_a_failed_send(self):
        self.linear.open_questions.return_value = [issue()]
        self.messenger.send_text.return_value = None
        self.assertEqual(await self.service.sync(), [])
        self.messenger.send_text.return_value = "$question"
        self.assertEqual(await self.service.sync(), ["BUS-65"])

    async def test_sync_is_off_for_another_linear_user(self):
        self.linear.viewer_id.return_value = "someone-else"
        self.linear.open_questions.return_value = [issue()]
        with self.assertLogs("owner_questions", "ERROR"):
            self.assertEqual(await self.service.sync(), [])
        self.linear.open_questions.assert_not_awaited()

    async def test_writer_check_is_tried_again_after_a_linear_error(self):
        self.linear.viewer_id.side_effect = [LinearError("Linear request failed: URLError"), OWNER_ID]
        self.linear.open_questions.return_value = []
        self.assertFalse(await self.service.ensure_writer())
        self.assertTrue(await self.service.ensure_writer())
        self.assertTrue(await self.service.ensure_writer())
        self.assertEqual(self.linear.viewer_id.await_count, 2)

    async def test_reopened_question_is_open_again(self):
        await self.send_one()
        self.linear.get_issue.return_value = issue(state="completed")
        await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER)
        self.assertTrue(QuestionStore(self.store_path).get("uuid-BUS-65")["closed"])
        await self.service.sync()  # the issue is in the open list again
        self.assertFalse(QuestionStore(self.store_path).get("uuid-BUS-65")["closed"])
        self.linear.get_issue.return_value = issue()
        self.assertTrue(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))


class ReactionTest(ServiceCase):
    async def test_owner_tap_posts_the_answer(self):
        await self.send_one()
        self.assertTrue(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[1], OWNER))
        self.linear.post_comment.assert_awaited_once()
        issue_id, body = self.linear.post_comment.await_args.args
        self.assertEqual(issue_id, "uuid-BUS-65")
        self.assertTrue(body.startswith("Owner answer: 2. Wait: "))
        self.assertEqual(self.messenger.send_text.await_args.kwargs["thread_id"], "$question")
        self.assertIn("Posted on BUS-65", self.said())

    async def test_tap_without_the_variation_selector(self):
        await self.send_one()
        key = fmt.KEYCAPS[1].replace("\ufe0f", "")
        self.assertTrue(await self.service.handle_reaction(ROOM, "$question", key, OWNER))

    async def test_other_user_tap_is_ignored(self):
        await self.send_one()
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], "@x:matrix.org"))
        self.linear.post_comment.assert_not_awaited()
        self.messenger.send_text.assert_not_awaited()

    async def test_repeat_tap_is_ignored(self):
        await self.send_one()
        await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER)
        self.messenger.reset_mock()
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[1], OWNER))
        # Also after a restart.
        self.assertFalse(await self.make_service().handle_reaction(ROOM, "$question", fmt.KEYCAPS[1], OWNER))
        self.linear.post_comment.assert_awaited_once()
        self.messenger.send_text.assert_not_awaited()

    async def test_two_concurrent_taps_post_one_answer(self):
        await self.send_one()

        async def slow_post(*_):
            await asyncio.sleep(0.01)
            return "c1"

        self.linear.post_comment.side_effect = slow_post
        results = await asyncio.gather(
            self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER),
            self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[1], OWNER))
        self.assertEqual(sorted(results), [False, True])
        self.linear.post_comment.assert_awaited_once()

    async def test_tap_on_a_closed_issue_posts_nothing(self):
        await self.send_one()
        self.linear.get_issue.return_value = issue(state="canceled")
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))
        self.linear.post_comment.assert_not_awaited()
        self.assertIn("is closed", self.said())
        self.assertTrue(QuestionStore(self.store_path).get("uuid-BUS-65")["closed"])

    async def test_tap_on_an_issue_without_the_label_posts_nothing(self):
        await self.send_one()
        self.linear.get_issue.return_value = issue(labels=())
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))
        self.linear.post_comment.assert_not_awaited()
        self.assertIn("does not have the label owner-question", self.said())
        self.assertFalse(QuestionStore(self.store_path).get("uuid-BUS-65")["closed"])

    async def test_tap_on_a_deleted_issue_posts_nothing(self):
        await self.send_one()
        self.linear.get_issue.return_value = None
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))
        self.assertIn("did not find BUS-65", self.said())

    async def test_non_option_emoji_is_ignored(self):
        await self.send_one()
        for key in ("\U0001f44d", fmt.KEYCAPS[2], "\U0001f440", ""):
            self.assertFalse(await self.service.handle_reaction(ROOM, "$question", key, OWNER))
        self.linear.get_issue.assert_not_awaited()
        self.messenger.send_text.assert_not_awaited()

    async def test_tap_on_another_message_or_room_is_ignored(self):
        await self.send_one()
        self.assertFalse(await self.service.handle_reaction(ROOM, "$other", fmt.KEYCAPS[0], OWNER))
        self.assertFalse(await self.service.handle_reaction("!other:x", "$question", fmt.KEYCAPS[0], OWNER))
        self.linear.get_issue.assert_not_awaited()

    async def test_get_issue_error_keeps_the_question_open(self):
        await self.send_one()
        self.linear.get_issue.side_effect = LinearError("Linear request failed: TimeoutError")
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))
        self.assertIn("Linear failed for BUS-65", self.said())
        self.linear.get_issue.side_effect = None
        self.assertTrue(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))

    async def test_existing_owner_answer_comment_blocks_the_post(self):
        await self.send_one()
        self.linear.comments.return_value = [Comment(user_id=OWNER_ID, body="Owner answer: 1. Start")]
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[1], OWNER))
        self.linear.post_comment.assert_not_awaited()
        self.assertIn("has an owner answer on Linear already", self.said())
        self.assertEqual(QuestionStore(self.store_path).get("uuid-BUS-65")["answer"]["via"], "linear")

    async def test_owner_question_comment_does_not_block_a_tap(self):
        await self.send_one()
        self.linear.comments.return_value = [Comment(user_id=OWNER_ID, body="What does option 2 cost?")]
        self.assertTrue(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[1], OWNER))
        self.linear.post_comment.assert_awaited_once()

    async def test_existing_answer_comment_by_another_user_blocks_the_post(self):
        await self.send_one()
        self.linear.comments.return_value = [
            Comment(user_id="agent", body="Plan: wait."), Comment(user_id="", body="Owner answer: 1. Start")]
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[1], OWNER))
        self.linear.post_comment.assert_not_awaited()

    async def test_retry_after_a_post_timeout_checks_comments_first(self):
        await self.send_one()
        self.linear.post_comment.side_effect = LinearError("Linear request failed: TimeoutError")
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))
        # The post reached Linear before the timeout.
        self.linear.comments.return_value = [Comment(user_id=OWNER_ID, body="Owner answer: 1. Start")]
        self.linear.post_comment.side_effect = None
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))
        self.linear.post_comment.assert_awaited_once()

    async def test_wrong_linear_writer_posts_nothing(self):
        await self.send_one()
        self.service = self.make_service()
        self.linear.viewer_id.return_value = "someone-else"
        with self.assertLogs("owner_questions", "ERROR"):
            self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))
        self.linear.post_comment.assert_not_awaited()
        self.assertIn("cannot post as you", self.said())


class TypedTest(ServiceCase):
    async def test_explicit_option(self):
        self.linear.get_issue.return_value = issue()
        self.assertTrue(await self.service.handle_text(ROOM, "$typed", OWNER, "BUS-65 answer 2"))
        self.linear.get_issue.assert_awaited_with("BUS-65")
        self.assertTrue(self.linear.post_comment.await_args.args[1].startswith("Owner answer: 2. Wait: "))
        self.assertEqual(self.messenger.send_text.await_args.kwargs["reply_to"], "$typed")

    async def test_tap_after_a_typed_answer_does_nothing(self):
        await self.send_one()
        self.assertTrue(await self.service.handle_text(ROOM, "$typed", OWNER, "BUS-65 answer 1"))
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[1], OWNER))
        self.linear.post_comment.assert_awaited_once()

    async def test_reply_to_the_question_message(self):
        await self.send_one()
        self.assertTrue(await self.service.handle_text(ROOM, "$r", OWNER, "2", reply_to="$question"))
        self.linear.get_issue.assert_awaited_with("uuid-BUS-65")
        self.assertTrue(self.linear.post_comment.await_args.args[1].startswith("Owner answer: 2. "))
        self.assertEqual(self.messenger.send_text.await_args.kwargs["thread_id"], "$question")

    async def test_thread_message_with_own_words(self):
        await self.send_one()
        self.assertTrue(await self.service.handle_text(
            ROOM, "$r", OWNER, "answer: start after the fair", thread_id="$question"))
        self.assertEqual(self.linear.post_comment.await_args.args[1], "Owner answer: start after the fair")

    async def test_question_in_a_reply_goes_to_the_agent(self):
        await self.send_one()
        self.assertFalse(await self.service.handle_text(
            ROOM, "$r", OWNER, "What does option 2 cost?", reply_to="$question"))
        self.linear.get_issue.assert_not_awaited()

    async def test_explicit_text_for_a_legacy_question(self):
        self.linear.get_issue.return_value = issue("BUS-41", description=LEGACY)
        self.assertTrue(await self.service.handle_text(ROOM, "$typed", OWNER, "bus-41 answer: apply in March"))
        self.assertEqual(self.linear.post_comment.await_args.args[1], "Owner answer: apply in March")

    async def test_option_for_a_legacy_question_gives_a_hint(self):
        self.linear.get_issue.return_value = issue("BUS-41", description=LEGACY)
        self.assertTrue(await self.service.handle_text(ROOM, "$typed", OWNER, "BUS-41 answer 2"))
        self.linear.post_comment.assert_not_awaited()
        self.assertIn("BUS-41 answer: <your answer>", self.said())

    async def test_option_out_of_range(self):
        self.linear.get_issue.return_value = issue()
        self.assertTrue(await self.service.handle_text(ROOM, "$typed", OWNER, "BUS-65 answer 7"))
        self.linear.post_comment.assert_not_awaited()
        self.assertIn("options 1 to 2", self.said())

    async def test_unknown_issue(self):
        self.linear.get_issue.return_value = None
        self.assertTrue(await self.service.handle_text(ROOM, "$typed", OWNER, "BUS-999 answer 1"))
        self.assertIn("not an owner question", self.said())

    async def test_typed_repeat_posts_nothing(self):
        self.linear.get_issue.return_value = issue()
        await self.service.handle_text(ROOM, "$t1", OWNER, "BUS-65 answer 1")
        self.assertTrue(await self.service.handle_text(ROOM, "$t2", OWNER, "BUS-65 answer 2"))
        self.linear.post_comment.assert_awaited_once()
        self.assertIn("has an answer already", self.said())

    async def test_get_issue_error_goes_to_the_caller(self):
        self.linear.get_issue.side_effect = LinearError("Linear request failed: URLError")
        with self.assertRaises(LinearError):
            await self.service.handle_text(ROOM, "$typed", OWNER, "BUS-65 answer 1")

    async def test_other_text_goes_to_the_agent(self):
        cases = (
            (ROOM, OWNER, "BUS-65: can you summarise the options?"),
            (ROOM, OWNER, "BUS-65 2"),
            (ROOM, OWNER, "What is BUS-65 about?"),
            (ROOM, OWNER, "DIL-12 answer 2"),
            (ROOM, "@x:matrix.org", "BUS-65 answer 1"),
            ("!other:matrix.org", OWNER, "BUS-65 answer 1"),
            (ROOM, OWNER, ""),
        )
        for room, sender, text in cases:
            self.assertFalse(await self.service.handle_text(room, "$m", sender, text), text)
        self.linear.get_issue.assert_not_awaited()
        self.messenger.send_text.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
