import tempfile
import unittest
from pathlib import Path
from unittest import mock

from owner_questions import fmt
from owner_questions.linear import Issue, LinearClient, LinearError, authorization_header
from owner_questions.matrix import AdapterMessenger, reaction_fields
from owner_questions.service import OwnerQuestions
from owner_questions.store import QuestionStore

from test_fmt import FORMATTED, LEGACY

OWNER = "@owner:matrix.org"
ROOM = "!room:matrix.org"


def issue(identifier="BUS-65", description=FORMATTED, state="backlog", labels=("owner-question",)):
    return Issue(id=f"uuid-{identifier}", identifier=identifier, title="PCL-1: Owner decision: start POC",
                 description=description, state_type=state, labels=tuple(labels))


class ServiceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store_path = Path(self.tmp.name) / "state.json"
        self.linear = mock.create_autospec(LinearClient, instance=True)
        self.messenger = mock.create_autospec(AdapterMessenger, instance=True)
        self.messenger.send_text.return_value = "$question"
        self.service = self.make_service()

    def tearDown(self):
        self.tmp.cleanup()

    def make_service(self, **kwargs):
        return OwnerQuestions(
            linear=self.linear, store=QuestionStore(self.store_path), messenger=self.messenger,
            owner_matrix_user=OWNER, room_id=ROOM, **kwargs)

    async def send_one(self, the_issue=None):
        the_issue = the_issue or issue()
        self.linear.open_questions.return_value = [the_issue]
        self.linear.get_issue.return_value = the_issue
        await self.service.sync()
        self.messenger.reset_mock()
        self.messenger.send_text.return_value = "$reply"
        return the_issue

    # sync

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

    async def test_sync_retries_after_a_failed_send(self):
        self.linear.open_questions.return_value = [issue()]
        self.messenger.send_text.return_value = None
        self.assertEqual(await self.service.sync(), [])
        self.messenger.send_text.return_value = "$question"
        self.assertEqual(await self.service.sync(), ["BUS-65"])

    # reactions

    async def test_owner_tap_posts_the_answer(self):
        await self.send_one()
        posted = await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[1], OWNER)
        self.assertTrue(posted)
        self.linear.post_comment.assert_awaited_once()
        issue_id, body = self.linear.post_comment.await_args.args
        self.assertEqual(issue_id, "uuid-BUS-65")
        self.assertTrue(body.startswith("Owner answer: 2. Wait: "))
        kwargs = self.messenger.send_text.await_args.kwargs
        self.assertEqual(kwargs["thread_id"], "$question")
        self.assertIn("Posted on BUS-65", self.messenger.send_text.await_args.args[1])

    async def test_other_user_tap_is_ignored(self):
        await self.send_one()
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], "@x:matrix.org"))
        self.linear.post_comment.assert_not_awaited()
        self.messenger.send_text.assert_not_awaited()

    async def test_repeat_tap_is_ignored(self):
        await self.send_one()
        await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER)
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[1], OWNER))
        # Also after a restart.
        self.assertFalse(await self.make_service().handle_reaction(ROOM, "$question", fmt.KEYCAPS[1], OWNER))
        self.linear.post_comment.assert_awaited_once()

    async def test_tap_on_a_closed_issue_posts_nothing(self):
        await self.send_one()
        self.linear.get_issue.return_value = issue(state="completed")
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))
        self.linear.post_comment.assert_not_awaited()
        self.assertIn("is closed", self.messenger.send_text.await_args.args[1])
        self.assertTrue(QuestionStore(self.store_path).get("uuid-BUS-65")["closed"])

    async def test_tap_on_an_issue_without_the_label_posts_nothing(self):
        await self.send_one()
        self.linear.get_issue.return_value = issue(labels=())
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))
        self.linear.post_comment.assert_not_awaited()

    async def test_non_option_emoji_is_ignored(self):
        await self.send_one()
        for key in ("\U0001f44d", fmt.KEYCAPS[2], "\U0001f440"):
            self.assertFalse(await self.service.handle_reaction(ROOM, "$question", key, OWNER))
        self.linear.post_comment.assert_not_awaited()
        self.messenger.send_text.assert_not_awaited()

    async def test_tap_on_another_message_is_ignored(self):
        await self.send_one()
        self.assertFalse(await self.service.handle_reaction(ROOM, "$other", fmt.KEYCAPS[0], OWNER))
        self.linear.get_issue.assert_not_awaited()

    async def test_linear_error_keeps_the_question_open(self):
        await self.send_one()
        self.linear.post_comment.side_effect = LinearError("Linear request failed")
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))
        self.linear.post_comment.side_effect = None
        self.assertTrue(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))

    async def test_wrong_linear_writer_posts_nothing(self):
        self.service = self.make_service(linear_owner_id="owner-id")
        await self.send_one()
        self.linear.viewer_id.return_value = "someone-else"
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))
        self.linear.post_comment.assert_not_awaited()

    # typed replies

    async def test_typed_option(self):
        self.linear.get_issue.return_value = issue()
        self.assertTrue(await self.service.handle_text(ROOM, "$typed", OWNER, "BUS-65 2"))
        self.linear.get_issue.assert_awaited_with("BUS-65")
        self.assertTrue(self.linear.post_comment.await_args.args[1].startswith("Owner answer: 2. Wait: "))
        self.assertEqual(self.messenger.send_text.await_args.kwargs["reply_to"], "$typed")
        # The tap after the typed answer does nothing.
        self.assertFalse(await self.service.handle_reaction(ROOM, "$question", fmt.KEYCAPS[0], OWNER))
        self.linear.post_comment.assert_awaited_once()

    async def test_typed_text_for_a_legacy_question(self):
        self.linear.get_issue.return_value = issue("BUS-41", description=LEGACY)
        self.assertTrue(await self.service.handle_text(ROOM, "$typed", OWNER, "bus-41: apply in March"))
        self.assertEqual(self.linear.post_comment.await_args.args[1], "Owner answer: apply in March")

    async def test_typed_option_for_a_legacy_question_gives_a_hint(self):
        self.linear.get_issue.return_value = issue("BUS-41", description=LEGACY)
        self.assertTrue(await self.service.handle_text(ROOM, "$typed", OWNER, "BUS-41 2"))
        self.linear.post_comment.assert_not_awaited()
        self.assertIn("BUS-41: <your answer>", self.messenger.send_text.await_args.args[1])

    async def test_typed_option_out_of_range(self):
        self.linear.get_issue.return_value = issue()
        self.assertTrue(await self.service.handle_text(ROOM, "$typed", OWNER, "BUS-65 7"))
        self.linear.post_comment.assert_not_awaited()

    async def test_typed_repeat_posts_nothing(self):
        self.linear.get_issue.return_value = issue()
        await self.service.handle_text(ROOM, "$t1", OWNER, "BUS-65 1")
        self.assertTrue(await self.service.handle_text(ROOM, "$t2", OWNER, "BUS-65 2"))
        self.linear.post_comment.assert_awaited_once()

    async def test_other_text_goes_to_the_agent(self):
        for sender, text in ((OWNER, "What is BUS-65 about?"), (OWNER, "DIL-12 2"),
                             ("@x:matrix.org", "BUS-65 1"), (OWNER, "")):
            self.assertFalse(await self.service.handle_text(ROOM, "$m", sender, text))
        self.linear.get_issue.assert_not_awaited()


class HelpersTest(unittest.TestCase):
    def test_authorization_header(self):
        self.assertEqual(authorization_header("Bearer lin_api_x"), "lin_api_x")
        self.assertEqual(authorization_header("lin_api_x"), "lin_api_x")
        self.assertEqual(authorization_header("Bearer oauth-token"), "Bearer oauth-token")

    def test_reaction_fields(self):
        event = mock.Mock(room_id=ROOM, sender=OWNER,
                          content={"m.relates_to": {"event_id": "$q", "key": fmt.KEYCAPS[0]}})
        self.assertEqual(reaction_fields(event), (ROOM, OWNER, "$q", fmt.KEYCAPS[0]))


if __name__ == "__main__":
    unittest.main()
