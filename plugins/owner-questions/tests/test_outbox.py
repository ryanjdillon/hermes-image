import asyncio
import json
import sys
import types
import unittest
from types import SimpleNamespace
from unittest import mock

from owner_questions import matrix, outbox
from owner_questions.matrix import AdapterMessenger, ChatAdapterMessenger
from owner_questions.outbox import MatrixWriteFailed, Outbox, RateLimited

ROOM = "!cos:matrix.org"


class LimitError(Exception):
    """A mautrix MLimitExceeded, as far as the outbox reads it."""

    http_status = 429
    errcode = "M_LIMIT_EXCEEDED"


class Clock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class OutboxTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        outbox._forget_recent()
        self.addCleanup(outbox._forget_recent)
        self.clock = Clock()
        self.messenger = mock.create_autospec(AdapterMessenger, instance=True)
        self.messenger.send_text.return_value = "$sent"
        self.messenger.react.return_value = "$reaction"
        self.box = Outbox(self.messenger, spacing=0.5, sleep=self.clock.sleep, clock=self.clock)

    async def test_writes_are_spaced(self):
        await self.box.react(ROOM, "$m", "⏳")
        await self.box.unreact(ROOM, "$reaction")
        await self.box.send_text(ROOM, "hei", reply_to="$m")
        self.assertEqual(self.clock.sleeps, [0.5, 0.5])
        self.messenger.send_text.assert_awaited_once_with(ROOM, "hei", thread_id=None, reply_to="$m")

    async def test_no_wait_after_a_quiet_time(self):
        await self.box.react(ROOM, "$m", "✅")
        self.clock.now += 10
        await self.box.react(ROOM, "$m2", "✅")
        self.assertEqual(self.clock.sleeps, [])

    async def test_writes_go_in_the_order_of_the_calls(self):
        order = []

        async def send(room, text, **_):
            order.append(text)
            await asyncio.sleep(0)
            return "$sent"

        self.messenger.send_text.side_effect = send
        await asyncio.gather(*(self.box.send_text(ROOM, str(n)) for n in range(5)))
        self.assertEqual(order, ["0", "1", "2", "3", "4"])

    async def test_a_429_waits_the_retry_after_and_never_drops_the_send(self):
        self.messenger.send_text.side_effect = [RateLimited(retry_after=2.5)] * 6 + ["$sent"]
        with self.assertLogs("owner_questions", "INFO"):
            self.assertEqual(await self.box.send_text(ROOM, "notice"), "$sent")
        self.assertEqual(self.messenger.send_text.await_count, 7)
        self.assertEqual(self.clock.sleeps, [2.5] * 6)

    async def test_a_429_without_retry_after_backs_off(self):
        self.messenger.react.side_effect = [LimitError("Too Many Requests")] * 3 + ["$reaction"]
        with self.assertLogs("owner_questions", "INFO"):
            self.assertEqual(await self.box.react(ROOM, "$m", "❌"), "$reaction")
        self.assertEqual(self.clock.sleeps, [2.0, 4.0, 8.0])

    async def test_a_429_error_with_retry_after_ms(self):
        error = LimitError("Too Many Requests")
        error.retry_after_ms = 1200
        self.messenger.unreact.side_effect = [error, None]
        with self.assertLogs("owner_questions", "INFO"):
            await self.box.unreact(ROOM, "$reaction")
        self.assertEqual(self.clock.sleeps, [1.2])

    async def test_a_long_retry_after_is_capped(self):
        self.messenger.send_text.side_effect = [RateLimited(retry_after=900), "$sent"]
        with self.assertLogs("owner_questions", "INFO"):
            await self.box.send_text(ROOM, "x")
        self.assertEqual(self.clock.sleeps, [outbox.BACKOFF_MAX])

    async def test_gives_up_only_after_the_safety_limit(self):
        box = Outbox(self.messenger, spacing=0, sleep=self.clock.sleep, clock=self.clock, max_rate_limit_wait=10)
        self.messenger.send_text.side_effect = RateLimited(retry_after=4)
        with self.assertLogs("owner_questions", "ERROR"), self.assertRaises(RateLimited):
            await box.send_text(ROOM, "x")
        self.assertEqual(self.clock.sleeps, [4, 4])

    async def test_other_failures_are_tried_a_few_times(self):
        self.messenger.send_text.side_effect = RuntimeError("sync down")
        with self.assertLogs("owner_questions", "INFO"), self.assertRaises(RuntimeError):
            await self.box.send_text(ROOM, "x")
        self.assertEqual(self.messenger.send_text.await_count, outbox.SEND_TRIES)
        self.messenger.react.side_effect = RuntimeError("sync down")
        with self.assertRaises(RuntimeError):
            await self.box.react(ROOM, "$m", "✅")
        self.assertEqual(self.messenger.react.await_count, outbox.REACTION_TRIES)

    async def test_a_send_without_an_event_id_fails(self):
        self.messenger.send_text.return_value = None
        with self.assertLogs("owner_questions", "INFO"), self.assertRaises(MatrixWriteFailed):
            await self.box.send_text(ROOM, "x")


class RateLimitTest(unittest.TestCase):
    def setUp(self):
        outbox._forget_recent()
        self.addCleanup(outbox._forget_recent)

    def test_retry_after_ms_from_the_body(self):
        self.assertEqual(outbox.retry_after_ms('{"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": 2000}'), 2000)
        for body in ("", "{bad", "[]", '{"retry_after_ms": "2"}', '{"retry_after_ms": -1}',
                     '{"retry_after_ms": true}', None):
            with self.subTest(body=body):
                self.assertIsNone(outbox.retry_after_ms(body))

    def test_is_rate_limit(self):
        self.assertTrue(outbox.is_rate_limit(LimitError()))
        self.assertTrue(outbox.is_rate_limit("Too Many Requests"))
        self.assertTrue(outbox.is_rate_limit(RateLimited()))
        self.assertFalse(outbox.is_rate_limit(RuntimeError("Forbidden")))

    def test_capture_puts_retry_after_ms_on_the_error(self):
        def make_request_error(http_status, text, errcode, message, unstable_errcode=None):
            return LimitError(message) if http_status == 429 else RuntimeError(message)

        make = outbox.capture_retry_after(make_request_error)
        self.assertIs(outbox.capture_retry_after(make), make)  # once only
        error = make(http_status=429, text=json.dumps({"retry_after_ms": 1500}), errcode="M_LIMIT_EXCEEDED",
                     message="Too Many Requests", unstable_errcode=None)
        self.assertEqual(error.retry_after_ms, 1500)
        self.assertEqual(outbox.recent_retry_after(), 1.5)
        self.assertEqual(outbox.as_rate_limited(error).retry_after, 1.5)
        other = make(http_status=403, text="{}", errcode="M_FORBIDDEN", message="no", unstable_errcode=None)
        self.assertFalse(hasattr(other, "retry_after_ms"))

    def test_a_send_error_text_uses_the_recent_retry_after(self):
        self.assertIsNone(outbox.as_rate_limited("Too Many Requests").retry_after)
        outbox.note_retry_after(0.8)
        self.assertEqual(outbox.as_rate_limited("Too Many Requests").retry_after, 0.8)
        self.assertIsNone(outbox.recent_retry_after(clock=lambda: 1e12))  # too old


def fake_mautrix(api=None):
    """A mautrix stand-in: the image has mautrix, the test job does not."""
    root = types.ModuleType("mautrix")
    mtypes = types.ModuleType("mautrix.types")
    mtypes.EventType = SimpleNamespace(REACTION="m.reaction")
    mtypes.RoomID = mtypes.EventID = str
    modules = {"mautrix": root, "mautrix.types": mtypes}
    if api is not None:
        modules["mautrix.api"] = api
        root.api = api
    return mock.patch.dict(sys.modules, modules)


class ChatAdapterMessengerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        outbox._forget_recent()
        self.addCleanup(outbox._forget_recent)
        self.client = mock.AsyncMock()
        self.adapter = SimpleNamespace(_client=self.client, send=mock.AsyncMock())
        self.messenger = ChatAdapterMessenger(self.adapter)

    async def test_send_returns_the_event_id_or_raises(self):
        self.adapter.send.return_value = SimpleNamespace(success=True, message_id="$e")
        self.assertEqual(await self.messenger.send_text(ROOM, "x", reply_to="$m"), "$e")
        self.adapter.send.return_value = SimpleNamespace(success=False, error="Too Many Requests")
        outbox.note_retry_after(2.0)
        with self.assertRaises(RateLimited) as caught:
            await self.messenger.send_text(ROOM, "x")
        self.assertEqual(caught.exception.retry_after, 2.0)
        self.adapter.send.return_value = SimpleNamespace(success=False, error="Forbidden")
        with self.assertRaises(MatrixWriteFailed):
            await self.messenger.send_text(ROOM, "x")

    async def test_a_reaction_429_is_not_lost(self):
        error = LimitError("Too Many Requests")
        error.retry_after_ms = 700
        self.client.send_message_event.side_effect = error
        with fake_mautrix(), self.assertRaises(RateLimited) as caught:
            await self.messenger.react(ROOM, "$m", "❌")
        self.assertEqual(caught.exception.retry_after, 0.7)
        self.client.send_message_event.side_effect = None
        self.client.send_message_event.return_value = "$r"
        with fake_mautrix():
            self.assertEqual(await self.messenger.react(ROOM, "$m", "❌"), "$r")
        self.client.send_message_event.assert_awaited_with(
            ROOM, "m.reaction", {"m.relates_to": {"rel_type": "m.annotation", "event_id": "$m", "key": "❌"}})

    async def test_a_redaction_429_is_not_lost(self):
        self.client.redact.side_effect = LimitError("Too Many Requests")
        with fake_mautrix(), self.assertRaises(RateLimited):
            await self.messenger.unreact(ROOM, "$r")
        self.client.redact.side_effect = RuntimeError("Forbidden")
        with fake_mautrix(), self.assertRaises(RuntimeError):
            await self.messenger.unreact(ROOM, "$r")

    async def test_not_connected(self):
        self.adapter._client = None
        with fake_mautrix(), self.assertRaises(MatrixWriteFailed):
            await self.messenger.react(ROOM, "$m", "✅")

    def test_install_the_capture(self):
        api = types.ModuleType("mautrix.api")
        api.make_request_error = lambda **kw: LimitError()
        with fake_mautrix(api):
            self.assertTrue(matrix.install_retry_after_capture())
            self.assertTrue(matrix.install_retry_after_capture())
            error = api.make_request_error(http_status=429, text='{"retry_after_ms": 300}', errcode=None,
                                           message=None, unstable_errcode=None)
        self.assertEqual(error.retry_after_ms, 300)


if __name__ == "__main__":
    unittest.main()
