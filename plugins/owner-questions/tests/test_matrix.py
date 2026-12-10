import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from owner_questions import fmt, matrix
from owner_questions.service import OwnerQuestions, TypedRequest

OWNER = "@owner:matrix.org"
ROOM = "!room:matrix.org"
ENV = {"OWNER_QUESTIONS_LINEAR_OWNER_ID": "owner-linear-id"}


def adapter():
    return SimpleNamespace(
        config=SimpleNamespace(home_channel=SimpleNamespace(chat_id=ROOM)),
        _allowed_user_ids={OWNER})


def message(text, platform="matrix", user=OWNER, room=ROOM, reply_to=None):
    return SimpleNamespace(
        text=text, message_id="$m", reply_to_message_id=reply_to,
        source=SimpleNamespace(platform=SimpleNamespace(value=platform), chat_id=room, user_id=user,
                               thread_id=None))


class WireTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        matrix._reset()
        self.addCleanup(matrix._reset)
        self.addCleanup(self.tmp.cleanup)
        for target, value in (("_hermes_home", Path(self.tmp.name)),
                              ("_linear_authorization", "Bearer lin_api_x"),
                              ("_reaction_event_type", "m.reaction")):
            patcher = mock.patch.object(matrix, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = mock.Mock()

    def wire(self, env=ENV):
        with mock.patch.dict(os.environ, env, clear=True):
            matrix.wire(self.client, adapter())

    async def test_wire_adds_the_reaction_handler(self):
        self.wire()
        self.assertIsNotNone(matrix.service())
        self.assertEqual(self.client.add_event_handler.call_args.args[0], "m.reaction")
        # The Linear calls of an answer must not stop the Matrix sync loop.
        self.assertFalse(self.client.add_event_handler.call_args.kwargs["wait_sync"])
        self.assertEqual(matrix.service().room_id, ROOM)
        self.assertEqual(matrix.service().owner, OWNER)

    async def test_wire_without_owner_id_stays_off(self):
        with self.assertLogs("owner_questions", "ERROR"):
            self.wire(env={})
        self.assertIsNone(matrix.service())
        self.client.add_event_handler.assert_not_called()

    async def test_wire_never_raises(self):
        self.client.add_event_handler.side_effect = RuntimeError("boom")
        with self.assertLogs("owner_questions", "ERROR"):
            self.wire()

    async def test_wire_with_a_corrupt_state_file(self):
        state = Path(self.tmp.name) / "owner-questions" / "state.json"
        state.parent.mkdir()
        state.write_text("{broken")
        with self.assertLogs("owner_questions", "ERROR"):
            self.wire()
        self.assertIsNotNone(matrix.service())
        self.client.add_event_handler.assert_called_once()

    async def test_reaction_handler_never_raises(self):
        self.wire()
        handler = self.client.add_event_handler.call_args.args[1]
        with mock.patch.object(OwnerQuestions, "handle_reaction", side_effect=RuntimeError("x")):
            with self.assertLogs("owner_questions", "WARNING"):
                await handler(SimpleNamespace(room_id=ROOM, sender=OWNER, content={}))

    def test_reaction_fields(self):
        event = mock.Mock(room_id=ROOM, sender=OWNER,
                          content={"m.relates_to": {"event_id": "$q", "key": fmt.KEYCAPS[0]}})
        self.assertEqual(matrix.reaction_fields(event), (ROOM, OWNER, "$q", fmt.KEYCAPS[0]))


class WatchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = Path(self.tmp.name)
        self.svc = mock.create_autospec(OwnerQuestions, instance=True)
        self.svc.sync.return_value = []

    async def run_watch(self, rounds):
        await matrix._watch(self.svc, self.state_dir, first_delay=0, poll=0, rounds=rounds)

    async def test_first_sync_then_only_on_request(self):
        await self.run_watch(rounds=3)
        self.svc.ensure_writer.assert_awaited_once()
        self.assertEqual(self.svc.sync.await_count, 1)
        (self.state_dir / matrix.REQUEST_FILE).touch()
        await self.run_watch(rounds=1)  # first round syncs and deletes the request
        self.assertFalse((self.state_dir / matrix.REQUEST_FILE).exists())

    async def test_request_file_triggers_a_sync(self):
        request = self.state_dir / matrix.REQUEST_FILE

        async def sync():
            if self.svc.sync.await_count == 1:
                request.touch()  # the cron script writes during the first sync
            return []

        self.svc.sync.side_effect = sync
        await self.run_watch(rounds=3)
        self.assertEqual(self.svc.sync.await_count, 2)
        self.assertFalse(request.exists())

    async def test_errors_do_not_stop_the_loop(self):
        self.svc.ensure_writer.side_effect = RuntimeError("no network")
        self.svc.sync.side_effect = RuntimeError("boom")
        (self.state_dir / matrix.REQUEST_FILE).touch()
        with self.assertLogs("owner_questions", "WARNING"):
            await self.run_watch(rounds=2)
        self.assertEqual(self.svc.sync.await_count, 1)

    async def test_unlink_error_is_caught(self):
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("ro")):
            with self.assertLogs("owner_questions", "WARNING"):
                await self.run_watch(rounds=1)


class HookTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.svc = mock.create_autospec(OwnerQuestions, instance=True)
        self.svc.messenger = mock.AsyncMock()
        matrix._reset()
        matrix._service = self.svc
        self.addCleanup(matrix._reset)

    async def test_no_service(self):
        matrix._service = None
        self.assertIsNone(await matrix.pre_gateway_dispatch(event=message("BUS-65 answer 1")))

    async def test_other_platform(self):
        self.assertIsNone(await matrix.pre_gateway_dispatch(event=message("BUS-65 answer 1", platform="telegram")))
        self.svc.match_text.assert_not_called()

    async def test_normal_message_goes_to_the_agent(self):
        self.svc.match_text.return_value = None
        self.assertIsNone(await matrix.pre_gateway_dispatch(event=message("hello")))
        self.svc.answer_text.assert_not_awaited()

    async def test_typed_answer_is_skipped(self):
        request = TypedRequest("BUS-65", fmt.TypedAnswer("BUS-65", number=1))
        self.svc.match_text.return_value = request
        result = await matrix.pre_gateway_dispatch(event=message("BUS-65 answer 1", reply_to="$q"))
        self.assertEqual(result["action"], "skip")
        self.svc.answer_text.assert_awaited_once_with(request, ROOM, "$m")
        self.assertEqual(self.svc.match_text.call_args.kwargs["reply_to"], "$q")

    async def test_linear_failure_tells_the_owner_and_skips(self):
        self.svc.match_text.return_value = TypedRequest("BUS-65", fmt.TypedAnswer("BUS-65", number=1))
        self.svc.answer_text.side_effect = RuntimeError("Linear down")
        with self.assertLogs("owner_questions", "WARNING"):
            result = await matrix.pre_gateway_dispatch(event=message("BUS-65 answer 1"))
        self.assertEqual(result["action"], "skip")
        self.assertIn("Linear failed for BUS-65", self.svc.messenger.send_text.await_args.args[1])

    async def test_match_error_goes_to_the_agent(self):
        self.svc.match_text.side_effect = RuntimeError("bad state")
        with self.assertLogs("owner_questions", "WARNING"):
            self.assertIsNone(await matrix.pre_gateway_dispatch(event=message("BUS-65 answer 1")))


if __name__ == "__main__":
    unittest.main()
