import asyncio
import datetime
import hashlib
import hmac
import http.client
import io
import json
import os
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from owner_questions import chat, fmt, matrix, outbox
from owner_questions.chat import (ChatConfig, ChatRequest, ChatStore, HttpReply, HttpTransport, OwnerChat,
                                  PluginClient, PluginError, QueueInbox)
from owner_questions.inotify import DirectoryWatcher
from owner_questions.matrix import AdapterMessenger
from owner_questions.outbox import Outbox

OWNER = "@owner:matrix.org"
OTHER = "@someone:matrix.org"
COS_ROOM = "!cos:matrix.org"
OTHER_ROOM = "!home:matrix.org"
HMAC_MATERIAL = b"outbound-test-material"
NOW = 1_765_000_000
OK = HttpReply(200, b'{"deliveryId":"d-1","status":"success"}')
REASONS = ("bad_signature", "missing_headers", "stale", "invalid", "unknown_lead", "not_found",
           "not_for_owner", "bad_choice", "not_configured")


async def no_sleep(_seconds):
    """A sleep that returns at once, so the outbox retries do not slow the tests."""


def failed(error):
    return HttpReply(502, json.dumps({"deliveryId": "d-1", "status": "failed", "error": error}).encode())


def refused(reason):
    return failed(f"owner-chat refused: {reason}")

CARD = {"type": "card", "lead": "cos", "issueId": "issue-1", "interactionId": "ia-1",
        "kind": "ask_user_questions", "prompt": "Start the POC?",
        "options": [{"index": 1, "label": "Yes"}, {"index": 2, "label": "No"}], "multi": False}


class MatrixClient:
    """The part of the mautrix client that the wiring uses (a spec for the mock)."""

    def add_event_handler(self, event_type, handler, wait_sync=True):
        raise NotImplementedError


class MatrixAdapter:
    """The part of the Hermes Matrix adapter that the wiring uses (a spec for the mock)."""

    _allowed_user_ids = None

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        raise NotImplementedError

    async def _send_reaction(self, room_id, event_id, key):
        raise NotImplementedError


class BrokenEvent:
    """An event whose fields raise, as a malformed event from the client could."""

    @property
    def sender(self):
        raise RuntimeError("malformed event")

    room_id = COS_ROOM
    content = None


def reaction(key, reacts_to, sender=OWNER, room=COS_ROOM, event_id="$tap"):
    return SimpleNamespace(room_id=room, sender=sender, event_id=event_id,
                           content={"m.relates_to": {"event_id": reacts_to, "key": key}})


def message(text, user=OWNER, room=COS_ROOM, reply_to=None, platform="matrix", event_id="$m"):
    return SimpleNamespace(
        text=text, message_id=event_id, reply_to_message_id=reply_to,
        source=SimpleNamespace(platform=SimpleNamespace(value=platform), chat_id=room, user_id=user,
                               thread_id=None))


class TmpCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.queue = self.tmp / "queue"
        self.queue.mkdir()
        self.hmac_file = self.tmp / "outbound"
        self.hmac_file.write_bytes(HMAC_MATERIAL + b"\n")
        self.config = ChatConfig(lead_rooms={"cos": COS_ROOM}, plugin_url="http://plugin/owner-chat",
                                 secret_file=self.hmac_file, queue_dir=self.queue)


class ConfigTest(unittest.TestCase):
    def test_off_without_lead_rooms(self):
        self.assertIsNone(ChatConfig.from_env({}))

    def test_values_are_stripped_and_defaults_apply(self):
        config = ChatConfig.from_env({chat.LEAD_ROOMS_ENV: '{"cos": "!cos:matrix.org"}\n'})
        self.assertEqual(config.lead_rooms, {"cos": COS_ROOM})
        self.assertEqual(config.plugin_url, chat.DEFAULT_PLUGIN_URL)
        self.assertEqual(config.queue_dir, Path(chat.DEFAULT_QUEUE_DIR))
        self.assertEqual(config.lead_for_room(COS_ROOM), "cos")
        self.assertIsNone(config.lead_for_room(OTHER_ROOM))

    def test_bad_lead_rooms(self):
        for raw in ("[]", "{}", '{"cos": 1}', '{"a": "!r", "b": "!r"}', "{bad"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                ChatConfig.from_env({chat.LEAD_ROOMS_ENV: raw})


class PluginClientTest(TmpCase):
    def setUp(self):
        super().setUp()
        self.transport = mock.create_autospec(HttpTransport, instance=True)
        self.transport.post.return_value = OK
        self.sleep = mock.create_autospec(asyncio.sleep)
        self.client = PluginClient(self.config.plugin_url, self.hmac_file, self.transport,
                                   clock=lambda: NOW, sleep=self.sleep)

    def sent(self, call):
        url, body, headers = call.args
        return url, body, headers

    async def test_signature_over_timestamp_and_raw_body(self):
        await self.client.post({"type": "owner_message", "text": "hei"}, "d-1")
        url, body, headers = self.sent(self.transport.post.call_args)
        self.assertEqual(url, "http://plugin/owner-chat")
        self.assertEqual(headers[chat.TIMESTAMP_HEADER], str(NOW))
        self.assertEqual(headers[chat.DELIVERY_HEADER], "d-1")
        expected = hmac.new(HMAC_MATERIAL, f"{NOW}.".encode() + body, hashlib.sha256).hexdigest()
        self.assertEqual(headers[chat.SIGNATURE_HEADER], f"sha256={expected}")
        self.assertEqual(json.loads(body), {"type": "owner_message", "text": "hei"})

    async def test_5xx_is_tried_again_under_the_same_delivery(self):
        self.transport.post.side_effect = [HttpReply(503, b""), OSError("reset"), OK]
        await self.client.post({"type": "owner_message"}, "d-2")
        self.assertEqual(self.transport.post.call_count, 3)
        self.assertEqual({c.args[2][chat.DELIVERY_HEADER] for c in self.transport.post.call_args_list}, {"d-2"})
        self.assertEqual([c.args[0] for c in self.sleep.await_args_list], [1.0, 3.0])

    async def test_a_502_that_is_not_a_refusal_is_tried_again(self):
        self.transport.post.side_effect = [failed("connect ECONNREFUSED"), HttpReply(502, b"<html>"), OK]
        await self.client.post({"type": "owner_message"}, "d-2")
        self.assertEqual(self.transport.post.call_count, 3)
        self.assertEqual({c.args[2][chat.DELIVERY_HEADER] for c in self.transport.post.call_args_list}, {"d-2"})
        self.assertEqual([c.args[0] for c in self.sleep.await_args_list], [1.0, 3.0])

    async def test_gives_up_after_the_backoff(self):
        self.transport.post.return_value = HttpReply(502, b"")
        with self.assertRaisesRegex(PluginError, "HTTP 502"):
            await self.client.post({"type": "owner_message"}, "d-3")
        self.assertEqual(self.transport.post.call_count, 3)

    async def test_401_is_not_tried_again(self):
        self.transport.post.return_value = HttpReply(401, b"")
        with self.assertRaisesRegex(PluginError, "401") as caught:
            await self.client.post({"type": "owner_message"}, "d-4")
        self.assertEqual(caught.exception.reason, "HTTP 401")
        self.transport.post.assert_called_once()
        self.sleep.assert_not_awaited()

    async def test_success_bodies(self):
        for body in (OK.body, b'{"status":"success"}', b'{"ok":true}'):
            with self.subTest(body=body):
                self.transport.post.reset_mock()
                self.transport.post.return_value = HttpReply(200, body)
                await self.client.post({"type": "owner_message"}, "d-6")
                self.transport.post.assert_called_once()

    async def test_a_502_refusal_is_not_tried_again(self):
        for reason in REASONS:
            with self.subTest(reason=reason):
                self.transport.post.reset_mock()
                self.transport.post.return_value = refused(reason)
                with self.assertRaisesRegex(PluginError, reason) as caught:
                    await self.client.post({"type": "owner_message"}, "d-7")
                self.assertEqual(caught.exception.reason, reason)
                self.transport.post.assert_called_once()
                self.sleep.assert_not_awaited()

    async def test_a_refusal_reason_is_cut_to_a_short_token(self):
        errors = {"owner-chat refused: stale (timestamp 40 s old)": "stale",
                  "owner-chat refused:<b>bad</b>": "refused", "owner-chat refused:": "refused",
                  "owner-chat refused: " + "x" * 65: "refused"}
        for error, reason in errors.items():
            with self.subTest(error=error):
                self.transport.post.reset_mock()
                self.transport.post.return_value = failed(error)
                with self.assertRaises(PluginError) as caught:
                    await self.client.post({"type": "owner_message"}, "d-11")
                self.assertEqual(caught.exception.reason, reason)
                self.transport.post.assert_called_once()

    async def test_a_2xx_without_a_success_body_fails_closed(self):
        bodies = (b"", b"OK", b"<html></html>", b"[true]", b'{"status":"ok"}', b'{"ok":"true"}', b"\xff",
                  b'{"ok":false}', b'{"status":"failed","error":"owner-chat refused: stale"}')
        for body in bodies:
            with self.subTest(body=body):
                self.transport.post.reset_mock()
                self.transport.post.return_value = HttpReply(200, body)
                with self.assertRaises(PluginError) as caught:
                    await self.client.post({"type": "owner_message"}, "d-8")
                self.assertEqual(caught.exception.reason, "bad_reply")
                self.transport.post.assert_called_once()
                self.sleep.assert_not_awaited()

    async def test_json_nested_too_deep_fails_closed(self):
        self.transport.post.return_value = HttpReply(200, b"[" * 100_000)
        with self.assertRaises(PluginError) as caught:
            await self.client.post({"type": "owner_message"}, "d-10")
        self.assertEqual(caught.exception.reason, "bad_reply")
        self.transport.post.assert_called_once()

    async def test_502_then_success_is_signed_again_with_a_new_timestamp(self):
        self.transport.post.side_effect = [HttpReply(502, b""), OK]
        client = PluginClient(self.config.plugin_url, self.hmac_file, self.transport,
                              clock=iter([NOW, NOW + 4]).__next__, sleep=self.sleep)
        await client.post({"type": "owner_message", "text": "hei"}, "d-9")
        (_, body, first), (_, again, second) = [c.args for c in self.transport.post.call_args_list]
        self.assertEqual(body, again)
        self.assertEqual([first[chat.TIMESTAMP_HEADER], second[chat.TIMESTAMP_HEADER]], [str(NOW), str(NOW + 4)])
        self.assertEqual(first[chat.DELIVERY_HEADER], second[chat.DELIVERY_HEADER])
        for headers in (first, second):
            timestamp = headers[chat.TIMESTAMP_HEADER]
            expected = hmac.new(HMAC_MATERIAL, f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
            self.assertEqual(headers[chat.SIGNATURE_HEADER], f"sha256={expected}")
        self.assertNotEqual(first[chat.SIGNATURE_HEADER], second[chat.SIGNATURE_HEADER])

    async def test_no_secret_sends_nothing(self):
        self.hmac_file.write_text("")
        with self.assertRaisesRegex(PluginError, "no outbound secret"):
            await self.client.post({"type": "owner_message"}, "d-5")
        self.transport.post.assert_not_called()

    def test_delivery_id_is_stable_per_event(self):
        self.assertEqual(chat.delivery_id("$a"), chat.delivery_id("$a"))
        self.assertNotEqual(chat.delivery_id("$a"), chat.delivery_id("$b"))


class HttpTransportTest(unittest.TestCase):
    def setUp(self):
        self.opener = mock.create_autospec(urllib.request.urlopen)
        self.transport = HttpTransport(opener=self.opener)
        self.response = mock.create_autospec(http.client.HTTPResponse, instance=True)
        self.response.__enter__.return_value = self.response
        self.response.status = 200
        self.response.read.return_value = OK.body
        self.opener.return_value = self.response

    def test_returns_the_status_and_a_bounded_body(self):
        self.assertEqual(self.transport.post("http://plugin", b"{}", {}), OK)
        self.response.read.assert_called_once_with(chat.MAX_REPLY_BYTES)
        self.response.__exit__.assert_called_once()

    def test_a_truncated_body_is_no_response(self):
        self.response.read.side_effect = http.client.IncompleteRead(b'{"status":', 5)
        with self.assertRaises(OSError):
            self.transport.post("http://plugin", b"{}", {})

    def test_a_bad_status_line_is_no_response(self):
        self.opener.side_effect = http.client.BadStatusLine("garbage")
        with self.assertRaises(OSError):
            self.transport.post("http://plugin", b"{}", {})

    def test_an_http_error_gives_the_status_and_the_body_and_is_closed(self):
        raw = refused("stale").body + b" " * chat.MAX_REPLY_BYTES  # longer than the bound
        body = io.BytesIO(raw)
        self.opener.side_effect = urllib.error.HTTPError("http://plugin", 502, "Bad Gateway", {}, body)
        self.assertEqual(self.transport.post("http://plugin", b"{}", {}),
                         HttpReply(502, raw[:chat.MAX_REPLY_BYTES]))
        self.assertTrue(body.closed)

    def test_an_error_body_that_cannot_be_read_is_empty(self):
        body = io.BytesIO(refused("stale").body)
        body.close()  # read raises ValueError
        self.opener.side_effect = urllib.error.HTTPError("http://plugin", 502, "Bad Gateway", {}, body)
        self.assertEqual(self.transport.post("http://plugin", b"{}", {}), HttpReply(502, b""))


class ChatCase(TmpCase):
    def setUp(self):
        super().setUp()
        self.messenger = mock.create_autospec(AdapterMessenger, instance=True)
        self.messenger.send_text.return_value = "$sent"
        self.client = mock.create_autospec(PluginClient, instance=True)
        self.store_path = self.tmp / "chat.json"
        self.chat = self.make_chat()

    def make_chat(self, pending_after=0):
        # pending_after=0: ⏳ goes on at once, so the tests see it.
        return OwnerChat(config=self.config, owner_matrix_user=OWNER, messenger=self.messenger,
                         client=self.client, store=ChatStore(self.store_path), clock=lambda: NOW,
                         outbox=Outbox(self.messenger, spacing=0, sleep=no_sleep),
                         pending_after=pending_after)

    def posted(self, index=-1):
        call = self.client.post.await_args_list[index]
        return call.args[0], call.args[1]

    async def send_card(self, card=CARD, event_id="$card"):
        self.messenger.send_text.return_value = event_id
        self.assertTrue(await self.chat.deliver(card))
        self.messenger.reset_mock()
        self.messenger.send_text.return_value = "$sent"
        return event_id


class MatchTest(ChatCase):
    def test_owner_text_in_a_lead_room(self):
        self.assertEqual(self.chat.match(COS_ROOM, OWNER, "Status?"), ChatRequest("cos", "Status?"))

    def test_only_the_owner(self):
        self.assertIsNone(self.chat.match(COS_ROOM, OTHER, "Status?"))

    def test_only_lead_rooms(self):
        self.assertIsNone(self.chat.match(OTHER_ROOM, OWNER, "Status?"))

    def test_not_a_bus_answer_form(self):
        self.assertIsNone(self.chat.match(COS_ROOM, OWNER, "BUS-65 answer 2"))
        self.assertIsNone(self.chat.match(COS_ROOM, OWNER, "BUS-41 answer: later"))
        self.assertIsNotNone(self.chat.match(COS_ROOM, OWNER, "BUS-65: can you summarise it?"))

    def test_empty_text(self):
        self.assertIsNone(self.chat.match(COS_ROOM, OWNER, "  "))

    async def test_reply_to_a_card(self):
        card = await self.send_card()
        request = self.chat.match(COS_ROOM, OWNER, "2", reply_to=card)
        self.assertEqual(request.card_event, card)


class OutboundTest(ChatCase):
    def setUp(self):
        super().setUp()
        self.messenger.react.return_value = "$pending"

    def reactions(self, event_id):
        return [c.args[2] for c in self.messenger.react.await_args_list if c.args[1] == event_id]

    async def test_owner_message(self):
        self.assertTrue(await self.chat.relay(ChatRequest("cos", "Status?"), COS_ROOM, "$m1"))
        payload, delivery = self.posted()
        self.assertEqual(payload, {"type": "owner_message", "lead": "cos", "matrixEventId": "$m1",
                                   "text": "Status?"})
        self.assertEqual(delivery, chat.delivery_id("$m1"))
        self.assertEqual(self.reactions("$m1"), ["⏳", "✅"])
        self.messenger.unreact.assert_awaited_once_with(COS_ROOM, "$pending")
        self.messenger.send_text.assert_not_awaited()

    async def test_same_event_is_sent_once_also_after_a_restart(self):
        await self.chat.relay(ChatRequest("cos", "Status?"), COS_ROOM, "$m1")
        await self.chat.relay(ChatRequest("cos", "Status?"), COS_ROOM, "$m1")
        await self.make_chat().relay(ChatRequest("cos", "Status?"), COS_ROOM, "$m1")
        self.client.post.assert_awaited_once()

    async def test_failure_tells_the_owner_in_the_room_and_allows_a_retry(self):
        self.client.post.side_effect = PluginError("HTTP 503")
        with self.assertLogs("owner_questions", "WARNING"):
            self.assertFalse(await self.chat.relay(ChatRequest("cos", "Status?"), COS_ROOM, "$m1"))
        self.assertEqual(self.reactions("$m1"), ["⏳", "⚠️"])
        self.messenger.send_text.assert_awaited_once_with(
            COS_ROOM, chat.MESSAGE_FAILED, thread_id=None, reply_to="$m1")  # no thread
        self.client.post.side_effect = None
        self.assertTrue(await self.chat.relay(ChatRequest("cos", "Status?"), COS_ROOM, "$m1"))

    async def test_refusal_tells_the_owner_the_reason(self):
        self.client.post.side_effect = PluginError("plugin refused the message: stale", reason="stale")
        with self.assertLogs("owner_questions", "WARNING"):
            self.assertFalse(await self.chat.relay(ChatRequest("cos", "Status?"), COS_ROOM, "$m1"))
        self.assertEqual(self.reactions("$m1"), ["⏳", "❌"])
        self.messenger.send_text.assert_awaited_once_with(
            COS_ROOM, "Paperclip refused your message (stale).", thread_id=None, reply_to="$m1")
        self.client.post.assert_awaited_once()

    async def test_relay_never_raises(self):
        self.messenger.react.side_effect = RuntimeError("Matrix down")
        self.client.post.side_effect = RuntimeError("bug")
        self.messenger.send_text.side_effect = RuntimeError("Matrix down")
        with self.assertLogs("owner_questions", "WARNING"):
            self.assertFalse(await self.chat.relay(ChatRequest("cos", "Status?"), COS_ROOM, "$m1"))

    async def test_tap_posts_the_answer(self):
        card = await self.send_card()
        self.assertTrue(await self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[1], "$tap"))
        payload, delivery = self.posted()
        self.assertEqual(payload, {"type": "answer", "issueId": "issue-1", "interactionId": "ia-1",
                                   "choice": {"index": 2, "label": "No"}, "text": None,
                                   "matrixEventId": "$tap"})
        self.assertEqual(delivery, chat.delivery_id("$tap"))
        self.messenger.react.assert_awaited_once_with(COS_ROOM, card, "✅")

    async def test_tap_without_variation_selector(self):
        card = await self.send_card()
        key = fmt.KEYCAPS[0].replace("\ufe0f", "")
        self.assertTrue(await self.chat.handle_reaction(COS_ROOM, OWNER, card, key, "$tap"))
        self.assertEqual(self.posted()[0]["choice"], {"index": 1, "label": "Yes"})

    async def test_second_tap_posts_nothing_and_tells_the_answer(self):
        card = await self.send_card()
        await self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[0], "$tap1")
        self.assertFalse(await self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[1], "$tap2"))
        self.assertFalse(await self.make_chat().handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[1], "$tap3"))
        self.client.post.assert_awaited_once()
        self.assertEqual([c.args[1] for c in self.messenger.send_text.await_args_list],
                         ["Already answered: Yes. I did not send it again."] * 2)
        self.assertEqual(self.messenger.send_text.await_args.kwargs["reply_to"], card)

    async def test_a_second_tap_while_the_first_posts_also_tells_the_answer(self):
        card = await self.send_card()
        await asyncio.gather(
            self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[0], "$tap1"),
            self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[1], "$tap2"))
        self.assertEqual(self.messenger.send_text.await_args.args[1],
                         "Already answered: Yes. I did not send it again.")

    async def test_a_tap_that_is_not_an_option_on_an_answered_card_stays_quiet(self):
        card = await self.send_card()
        await self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[0], "$tap1")
        self.assertFalse(await self.chat.handle_reaction(COS_ROOM, OWNER, card, "👍", "$tap2"))
        self.messenger.send_text.assert_not_awaited()

    async def test_two_quick_taps_on_one_card_post_once(self):
        card = await self.send_card()
        results = await asyncio.gather(
            self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[0], "$tap1"),
            self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[1], "$tap2"))
        self.assertEqual(sorted(results), [False, True])
        self.client.post.assert_awaited_once()

    async def test_taps_on_two_cards_do_not_wait_for_each_other(self):
        first = await self.send_card(event_id="$card1")
        second = await self.send_card(dict(CARD, issueId="issue-2"), event_id="$card2")
        release = asyncio.Event()

        async def post(payload, delivery):
            if payload["issueId"] == "issue-1":
                await release.wait()

        self.client.post.side_effect = post
        slow = asyncio.ensure_future(self.chat.handle_reaction(COS_ROOM, OWNER, first, fmt.KEYCAPS[0], "$t1"))
        await asyncio.sleep(0)
        self.assertTrue(await asyncio.wait_for(
            self.chat.handle_reaction(COS_ROOM, OWNER, second, fmt.KEYCAPS[0], "$t2"), timeout=2))
        self.assertFalse(slow.done())
        release.set()
        self.assertTrue(await slow)

    async def test_taps_that_do_not_count(self):
        card = await self.send_card()
        cases = [(COS_ROOM, OTHER, card, fmt.KEYCAPS[0]),  # not the owner
                 (OTHER_ROOM, OWNER, card, fmt.KEYCAPS[0]),  # another room
                 (COS_ROOM, OWNER, "$other", fmt.KEYCAPS[0]),  # not a card
                 (COS_ROOM, OWNER, card, fmt.KEYCAPS[2]),  # not an option
                 (COS_ROOM, OWNER, card, "👍")]
        for room, sender, target, key in cases:
            with self.subTest(room=room, sender=sender, target=target, key=key):
                self.assertFalse(await self.chat.handle_reaction(room, sender, target, key, "$tap"))
        self.client.post.assert_not_awaited()

    async def test_failed_tap_tells_the_owner_in_the_room(self):
        card = await self.send_card()
        self.client.post.side_effect = PluginError("HTTP 500")
        with self.assertLogs("owner_questions", "WARNING"):
            self.assertFalse(await self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[0], "$tap"))
        self.messenger.send_text.assert_awaited_once_with(
            COS_ROOM, chat.ANSWER_FAILED, thread_id=None, reply_to=card)
        self.client.post.side_effect = None
        self.assertTrue(await self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[0], "$tap2"))

    async def test_refused_tap_tells_the_owner_the_reason(self):
        card = await self.send_card()
        self.client.post.side_effect = PluginError("plugin refused the message: unknown_lead",
                                                   reason="unknown_lead")
        with self.assertLogs("owner_questions", "WARNING"):
            self.assertFalse(await self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[0], "$tap"))
        self.messenger.send_text.assert_awaited_once_with(
            COS_ROOM, "Paperclip refused your answer (unknown_lead).", thread_id=None, reply_to=card)
        self.assertIsNone(self.chat.store.card(card)["answered"])

    async def test_reply_with_a_number_is_a_choice(self):
        card = await self.send_card()
        request = self.chat.match(COS_ROOM, OWNER, "answer 1", reply_to=card)
        self.assertTrue(await self.chat.relay(request, COS_ROOM, "$r1"))
        payload, _ = self.posted()
        self.assertEqual((payload["choice"], payload["text"], payload["matrixEventId"]),
                         ({"index": 1, "label": "Yes"}, None, "$r1"))
        self.assertEqual(self.reactions("$r1"), ["⏳", "✅"])

    async def test_reply_with_words_is_text(self):
        card = await self.send_card()
        request = self.chat.match(COS_ROOM, OWNER, "Only after the budget review", reply_to=card)
        await self.chat.relay(request, COS_ROOM, "$r1")
        self.assertEqual(self.posted()[0]["text"], "Only after the budget review")
        self.assertIsNone(self.posted()[0]["choice"])

    async def test_reply_with_a_number_that_is_not_an_option(self):
        card = await self.send_card()
        request = self.chat.match(COS_ROOM, OWNER, "7", reply_to=card)
        self.assertFalse(await self.chat.relay(request, COS_ROOM, "$r1"))
        self.client.post.assert_not_awaited()
        self.assertIn("Options are 1 to 2", self.messenger.send_text.await_args.args[1])
        self.assertEqual(self.reactions("$r1"), ["⏳", "❌"])

    async def test_multi_card_takes_numbers_by_reply_only(self):
        card = await self.send_card(dict(CARD, multi=True, options=CARD["options"] + [{"index": 3, "label": "Later"}]))
        self.assertFalse(await self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[0], "$tap"))
        request = self.chat.match(COS_ROOM, OWNER, "1, 3", reply_to=card)
        await self.chat.relay(request, COS_ROOM, "$r1")
        self.assertEqual(self.posted()[0]["text"], "1. Yes; 3. Later")

    async def test_reply_after_an_answer_tells_the_owner(self):
        card = await self.send_card()
        await self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[0], "$tap")
        request = self.chat.match(COS_ROOM, OWNER, "2", reply_to=card)
        self.assertFalse(await self.chat.relay(request, COS_ROOM, "$r1"))
        self.client.post.assert_awaited_once()
        self.assertEqual(self.messenger.send_text.await_args.args[1],
                         "Already answered: Yes. I did not send it again.")
        self.assertEqual(self.reactions("$r1")[-1], "❌")


class PendingTest(ChatCase):
    """⏳ only for a slow POST, so a quick answer costs one Matrix write (DIL-1182)."""

    def setUp(self):
        super().setUp()
        self.messenger.react.return_value = "$pending"
        self.chat = self.make_chat(pending_after=0.05)

    def reactions(self):
        return [c.args[2] for c in self.messenger.react.await_args_list]

    async def test_a_quick_post_gets_only_the_check(self):
        self.assertTrue(await self.chat.relay(ChatRequest("cos", "Status?"), COS_ROOM, "$m1"))
        self.assertEqual(self.reactions(), ["✅"])
        self.messenger.unreact.assert_not_awaited()

    async def test_a_slow_post_gets_the_hourglass_first(self):
        async def slow(payload, delivery):
            await asyncio.sleep(0.2)

        self.client.post.side_effect = slow
        self.assertTrue(await self.chat.relay(ChatRequest("cos", "Status?"), COS_ROOM, "$m1"))
        self.assertEqual(self.reactions(), ["⏳", "✅"])
        self.messenger.unreact.assert_awaited_once_with(COS_ROOM, "$pending")

    async def test_a_quick_refusal_gets_only_the_cross(self):
        self.client.post.side_effect = PluginError("refused", reason="stale")
        with self.assertLogs("owner_questions", "WARNING"):
            self.assertFalse(await self.chat.relay(ChatRequest("cos", "Status?"), COS_ROOM, "$m1"))
        self.assertEqual(self.reactions(), ["❌"])


class ExplainTest(unittest.TestCase):
    CARD = {"options": [{"index": 1, "label": "small"}, {"index": 2, "label": "large"}], "other": False}

    def test_causes(self):
        multi = dict(self.CARD, multi=True)
        words = dict(self.CARD, other=True)
        cases = [
            (self.CARD, "Thursday", '"Thursday" is not an option. This question takes only a number.'),
            (multi, "both", '"both" is not an option. This question takes only numbers, for example `1, 3`.'),
            (self.CARD, "7", "7 is not an option. The options are 1 to 2."),
            (multi, "1, 5, 9", "5 and 9 are not options. The options are 1 to 2."),
            (self.CARD, "1, 2", "This question takes one number only."),
            (self.CARD, "  ", "Your answer has no text."),
            ({"options": [], "other": False}, "yes", "This question takes no answer in your own words."),
            (words, "1, 2", "This question takes one number only."),
            (words, "something odd", chat.BAD_ANSWER),
            ({}, "x", chat.BAD_ANSWER),  # an unknown card
        ]
        for card, text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(chat.explain_bad_answer(card, text), expected)

    def test_a_long_answer_is_cut_and_kept_on_one_line(self):
        text = chat.explain_bad_answer(self.CARD, "a \"very\"\nlong answer " * 5)
        quoted = text.split(" is not an option")[0]
        self.assertLessEqual(len(quoted), chat.MAX_QUOTE + 2)
        self.assertNotIn("\n", quoted)
        self.assertTrue(quoted.endswith('…"'))

    def test_answer_label(self):
        self.assertEqual(chat.answer_label(self.CARD, " 2 "), "large")
        self.assertEqual(chat.answer_label(self.CARD, "1, 2"), "small, large")
        self.assertEqual(chat.answer_label(self.CARD, "9"), "9")
        self.assertEqual(chat.answer_label(self.CARD, "after the  review"), "after the review")

    def test_already_answered(self):
        self.assertEqual(chat.already_answered({"answer": "small"}),
                         "Already answered: small. I did not send it again.")
        self.assertEqual(chat.already_answered({"resolved": "2. No"}),
                         "Already answered: 2. No. I did not send it again.")
        self.assertEqual(chat.already_answered({"answered": "$tap"}), chat.ALREADY_ANSWERED)


class TakeTest(ChatCase):
    """take(): the LLM never sees a message in a lead room."""

    async def test_other_rooms_are_not_taken(self):
        self.assertFalse(self.chat.take(OTHER_ROOM, OWNER, "hello", "$m"))
        self.assertFalse(self.chat._tasks)

    async def test_owner_text_is_relayed_in_the_background(self):
        self.assertTrue(self.chat.take(COS_ROOM, OWNER, "Status?", "$m"))
        self.client.post.assert_not_awaited()  # not yet: the hook returns first
        await self.chat.wait_idle()
        self.assertEqual(self.posted()[0]["text"], "Status?")

    async def test_text_from_another_user_is_dropped(self):
        with self.assertLogs("owner_questions", "INFO") as logs:
            self.assertTrue(self.chat.take(COS_ROOM, OTHER, "Status?", "$m"))
        self.assertIn("dropped a message", logs.output[0])
        await self.chat.wait_idle()
        self.client.post.assert_not_awaited()
        self.messenger.send_text.assert_not_awaited()

    async def test_bus_answer_form_is_kept_from_the_lead_and_the_agent(self):
        self.assertTrue(self.chat.take(COS_ROOM, OWNER, "BUS-65 answer 2", "$m"))
        await self.chat.wait_idle()
        self.client.post.assert_not_awaited()
        self.assertIn("owner-questions room", self.messenger.send_text.await_args.args[1])

    async def test_empty_text_is_kept_from_the_agent(self):
        self.assertTrue(self.chat.take(COS_ROOM, OWNER, "", "$m"))
        await self.chat.wait_idle()
        self.client.post.assert_not_awaited()
        self.assertIn("Only text", self.messenger.send_text.await_args.args[1])

    async def test_a_match_error_skips_and_tells_the_owner(self):
        broken = ChatStore(self.store_path)
        chat_with_broken_store = OwnerChat(config=self.config, owner_matrix_user=OWNER, messenger=self.messenger,
                                           client=self.client, store=broken)
        broken._data["cards"] = None  # a corrupt store makes match() raise
        with self.assertLogs("owner_questions", "WARNING"):
            self.assertTrue(chat_with_broken_store.take(COS_ROOM, OWNER, "Status?", "$m", reply_to="$x"))
        await chat_with_broken_store.wait_idle()
        self.client.post.assert_not_awaited()
        self.messenger.send_text.assert_awaited_once()
        self.assertIsNone(self.messenger.send_text.await_args.kwargs["thread_id"])

    async def test_merged_text_batch_is_relayed_whole(self):
        # The gateway merges quick messages into one event: the first event id
        # and the whole text. Two batches have two first event ids.
        await chat.dispatch(self.chat, message("first\nsecond", event_id="$first"))
        await chat.dispatch(self.chat, message("third", event_id="$third"))
        await self.chat.wait_idle()
        self.assertEqual([(c.args[0]["text"], c.args[0]["matrixEventId"], c.args[1])
                          for c in self.client.post.await_args_list],
                         [("first\nsecond", "$first", chat.delivery_id("$first")),
                          ("third", "$third", chat.delivery_id("$third"))])


DECISION = dict(
    CARD, interactionId=None, kind="owner_question", issueId="issue-oq",
    options=[{"index": 1, "label": "Start", "effect": "the CoS opens the POC sprint.", "recommended": True},
             {"index": 2, "label": "Wait", "effect": "no action until the next review."}],
    decision={"id": "oq:issue-oq", "position": 2, "total": 5, "context": "The bench test passed.", "other": True})


def queue_state(event, active=False, decision_id=None, waiting=0, decided=0, lead="cos"):
    return {"type": "queue_state", "lead": lead, "active": active, "decisionId": decision_id, "event": event,
            "waiting": waiting, "decided": decided}


class DecisionQueueTest(ChatCase):
    """The decision queue of a lead room (contract v1.3, DIL-1158)."""

    def setUp(self):
        super().setUp()
        self.messenger.react.return_value = "$pending"

    async def say(self, text, event_id="$m1"):
        self.assertTrue(self.chat.take(COS_ROOM, OWNER, text, event_id))
        await self.chat.wait_idle()

    async def test_a_decision_card_shows_the_place_the_options_and_the_context(self):
        self.messenger.send_text.return_value = "$decision"
        self.assertTrue(await self.chat.deliver(DECISION))
        self.assertEqual(self.messenger.send_text.await_args.args[1], "\n".join([
            "**Decision 2 of 5 from cos**", "", "Start the POC?", "",
            f"{fmt.KEYCAPS[0]} Start (recommended): the CoS opens the POC sprint.",
            f"{fmt.KEYCAPS[1]} Wait: no action until the next review.", "",
            "Context: The bench test passed.", "",
            "Reply with a number, or with your own words. Send `pause` to chat."]))
        self.assertEqual([c.args[2] for c in self.messenger.react.await_args_list], list(fmt.KEYCAPS[:2]))
        self.assertEqual(ChatStore(self.store_path).queue("cos"),
                         {"active": True, "decisionId": "oq:issue-oq", "since": NOW})

    async def test_a_multi_decision_asks_for_numbers_and_gets_no_keycaps(self):
        multi = dict(DECISION, multi=True, decision=dict(DECISION["decision"], other=False, context=None))
        await self.chat.deliver(multi)
        self.assertTrue(self.messenger.send_text.await_args.args[1].endswith(
            "Reply with one or more numbers, for example `1, 3`. Send `pause` to chat."))
        self.messenger.react.assert_not_awaited()

    async def test_while_active_each_owner_message_answers_the_decision(self):
        await self.send_card(DECISION, event_id="$decision")
        await self.say("  1, 3 ")
        payload, delivery = self.posted()
        self.assertEqual(payload, {"type": "answer", "decisionId": "oq:issue-oq", "issueId": "issue-oq",
                                   "interactionId": None, "choice": None, "text": "  1, 3 ",
                                   "matrixEventId": "$m1"})
        self.assertEqual(delivery, chat.delivery_id("$m1"))

    async def say_at(self, text, sent_at, event_id="$m1", reply_to=None):
        self.assertTrue(self.chat.take(COS_ROOM, OWNER, text, event_id, reply_to=reply_to, sent_at=sent_at))
        await self.chat.wait_idle()

    async def test_a_message_sent_before_the_decision_came_is_chat(self):
        # The owner typed while the plugin was sending the card: the message
        # came to Hermes after the card, but Matrix says it was sent before.
        await self.send_card(DECISION, event_id="$decision")
        await self.say_at("What is the status?", NOW - 2, event_id="$early")
        self.assertEqual(self.posted()[0], {"type": "owner_message", "lead": "cos", "matrixEventId": "$early",
                                            "text": "What is the status?"})
        await self.say_at("1", NOW, event_id="$late")
        self.assertEqual(self.posted()[0]["decisionId"], "oq:issue-oq")

    async def test_the_same_decision_keeps_its_time(self):
        await self.send_card(DECISION, event_id="$decision")
        self.chat.clock = lambda: NOW + 100
        await self.chat.deliver(queue_state("resumed", True, "oq:issue-oq", waiting=1))
        self.assertEqual(self.chat.store.queue("cos")["since"], NOW)
        await self.chat.deliver(queue_state("resumed", True, "oq:other", waiting=1))
        self.assertEqual(self.chat.store.queue("cos")["since"], NOW + 100)

    async def test_the_card_echo_sets_since_on_the_homeserver_clock(self):
        # Hermes's clock is 30 s ahead of the homeserver.
        self.chat.clock = lambda: NOW + 30
        await self.send_card(DECISION, event_id="$decision")
        self.assertEqual(self.chat.store.queue("cos")["since"], NOW + 30)  # until the echo
        await self.chat.note_origin(COS_ROOM, "$decision", NOW + 1)
        self.assertEqual(ChatStore(self.store_path).queue("cos")["since"], NOW + 1)
        await self.say_at("1", NOW + 2)  # after the card on the homeserver clock
        self.assertEqual(self.posted()[0]["decisionId"], "oq:issue-oq")
        await self.say_at("Status?", NOW, event_id="$early")
        self.assertEqual(self.posted()[0]["type"], "owner_message")

    async def test_an_echo_before_the_card_record_counts(self):
        self.chat.clock = lambda: NOW + 30
        await self.chat.note_origin(COS_ROOM, "$decision", NOW + 1)
        await self.send_card(DECISION, event_id="$decision")
        self.assertEqual(self.chat.store.queue("cos")["since"], NOW + 1)

    async def test_an_echo_of_an_old_decision_card_changes_nothing(self):
        await self.send_card(DECISION, event_id="$old")
        await self.send_card(dict(DECISION, decision=dict(DECISION["decision"], id="oq:next")), event_id="$next")
        await self.chat.note_origin(COS_ROOM, "$old", NOW - 50)
        self.assertEqual(self.chat.store.queue("cos"), {"active": True, "decisionId": "oq:next", "since": NOW})

    async def test_a_bus_answer_form_keeps_its_meaning_in_answer_mode(self):
        await self.send_card(DECISION, event_id="$decision")
        await self.say("BUS-65 answer 2")
        self.client.post.assert_not_awaited()
        self.assertIn("owner-questions room", self.messenger.send_text.await_args.args[1])

    async def test_a_reply_to_an_older_card_answers_that_card(self):
        older = await self.send_card(CARD, event_id="$older")
        await self.send_card(DECISION, event_id="$decision")
        await self.say_at("2", NOW + 1, reply_to=older)
        self.assertEqual(self.posted()[0], {"type": "answer", "issueId": "issue-1", "interactionId": "ia-1",
                                            "choice": {"index": 2, "label": "No"}, "text": None,
                                            "matrixEventId": "$m1"})

    async def test_a_reply_to_the_decision_card_answers_the_decision(self):
        await self.send_card(DECISION, event_id="$decision")
        await self.say_at("Wait for the bench data", NOW + 1, reply_to="$decision")
        self.assertEqual(self.posted()[0]["decisionId"], "oq:issue-oq")
        self.assertEqual(self.posted()[0]["text"], "Wait for the bench data")

    def reactions(self, event_id):
        return [c.args[2] for c in self.messenger.react.await_args_list if c.args[1] == event_id]

    async def test_a_bad_answer_gets_x_the_cause_and_the_question_again(self):
        await self.send_card(DECISION, event_id="$decision")
        self.client.post.side_effect = PluginError("refused", reason="bad_answer")
        with self.assertLogs("owner_questions", "WARNING"):
            await self.say("7")
        self.assertEqual(self.reactions("$m1"), ["⏳", "❌"])  # never ✅
        card = self.chat.store.card("$decision")
        self.messenger.send_text.assert_awaited_once_with(
            COS_ROOM, "7 is not an option. The options are 1 to 2.\n\n" + chat.decision_text("cos", card),
            thread_id=None, reply_to="$m1")
        self.assertTrue(ChatStore(self.store_path).queue("cos")["active"])
        self.assertIsNone(self.chat.store.card("$decision")["answered"])

    async def test_free_text_on_a_numbers_only_decision_names_the_cause(self):
        # DIL-1182: "Thursday" on a question with Mon / Tue / Wed and no own words.
        days = dict(DECISION, options=[{"index": 1, "label": "Mon"}, {"index": 2, "label": "Tue"},
                                       {"index": 3, "label": "Wed"}],
                    decision=dict(DECISION["decision"], other=False))
        await self.send_card(days, event_id="$d")
        self.client.post.side_effect = PluginError("refused", reason="bad_answer")
        with self.assertLogs("owner_questions", "WARNING"):
            await self.say("Thursday")
        text = self.messenger.send_text.await_args.args[1]
        self.assertTrue(text.startswith('"Thursday" is not an option. This question takes only a number.\n\n'))
        self.assertIn("**Decision 2 of 5 from cos**", text)
        self.assertIn(f"{fmt.KEYCAPS[2]} Wed", text)
        self.assertEqual(self.reactions("$m1"), ["⏳", "❌"])
        # The corrected answer then goes as a new event and gets ✅.
        self.client.post.side_effect = None
        self.messenger.reset_mock()
        await self.say("2", event_id="$m2")
        self.assertEqual(self.posted()[0]["text"], "2")
        self.assertEqual(self.reactions("$m2"), ["⏳", "✅"])

    async def test_an_accepted_text_answer_is_kept_and_a_later_tap_is_told(self):
        await self.send_card(DECISION, event_id="$decision")
        await self.say("1")
        self.assertEqual(self.chat.store.card("$decision")["answer"], "Start")
        self.messenger.reset_mock()
        self.assertFalse(await self.chat.handle_reaction(COS_ROOM, OWNER, "$decision", fmt.KEYCAPS[1], "$tap"))
        self.client.post.assert_awaited_once()
        self.messenger.send_text.assert_awaited_once_with(
            COS_ROOM, "Already answered: Start. I did not send it again.", thread_id=None, reply_to="$decision")

    async def test_the_plugin_already_answered_refusal_is_told(self):
        await self.send_card(DECISION, event_id="$decision")
        self.client.post.side_effect = PluginError("refused", reason="already_answered")
        with self.assertLogs("owner_questions", "WARNING"):
            await self.say("1")
        self.assertEqual(self.messenger.send_text.await_args.args[1], chat.PLUGIN_ALREADY_ANSWERED)
        self.assertEqual(self.reactions("$m1"), ["⏳", "❌"])

    async def test_a_notice_waits_out_a_matrix_429_and_is_not_lost(self):
        # DIL-1182: the notice of a refusal got 429 and was dropped.
        sleeps = []

        async def sleep(seconds):
            sleeps.append(seconds)

        self.chat.outbox = Outbox(self.messenger, spacing=0, sleep=sleep)
        await self.send_card(DECISION, event_id="$decision")
        self.client.post.side_effect = PluginError("refused", reason="bad_answer")
        self.messenger.send_text.side_effect = [outbox.RateLimited(retry_after=1.5),
                                                outbox.RateLimited(retry_after=3.0), "$notice"]
        with self.assertLogs("owner_questions", "WARNING"):
            await self.say("Thursday")
        self.assertEqual(self.messenger.send_text.await_count, 3)
        self.assertEqual(sleeps, [1.5, 3.0])

    async def test_an_old_decision_gets_the_not_current_hint(self):
        await self.send_card(DECISION, event_id="$decision")
        self.client.post.side_effect = PluginError("refused", reason="not_current")
        with self.assertLogs("owner_questions", "WARNING"):
            await self.say("1")
        self.assertEqual(self.messenger.send_text.await_args.args[1], chat.NOT_CURRENT)

    async def test_pause_returns_the_room_to_chat_at_once(self):
        await self.send_card(DECISION, event_id="$decision")
        await self.say("Pause.")
        self.assertEqual(self.posted()[0], {"type": "queue_pause", "lead": "cos", "matrixEventId": "$m1"})
        self.assertFalse(ChatStore(self.store_path).queue("cos")["active"])
        await self.say("Status?", event_id="$m2")
        self.assertEqual(self.posted()[0]["type"], "owner_message")

    async def test_decide_resumes_also_when_the_queue_is_off(self):
        await self.say("decide")
        self.assertEqual(self.posted()[0], {"type": "queue_resume", "lead": "cos", "matrixEventId": "$m1"})
        self.assertFalse(ChatStore(self.store_path).queue("cos")["active"])  # the card makes it active

    async def test_a_refused_pause_keeps_the_queue(self):
        await self.send_card(DECISION, event_id="$decision")
        self.client.post.side_effect = PluginError("refused", reason="no_queue")
        with self.assertLogs("owner_questions", "WARNING"):
            await self.say("pause")
        self.assertEqual(self.messenger.send_text.await_args.args[1], chat.NO_QUEUE)
        self.assertTrue(ChatStore(self.store_path).queue("cos")["active"])

    async def test_a_command_is_the_whole_message(self):
        await self.say("pause the sprint")
        self.assertEqual(self.posted()[0]["type"], "owner_message")

    async def test_a_tap_on_the_decision_card_names_the_decision(self):
        card = await self.send_card(DECISION, event_id="$decision")
        self.assertTrue(await self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[0], "$tap"))
        self.assertEqual(self.posted()[0], {"type": "answer", "decisionId": "oq:issue-oq", "issueId": "issue-oq",
                                            "interactionId": None, "choice": {"index": 1, "label": "Start"},
                                            "text": None, "matrixEventId": "$tap"})

    async def test_queue_state_sets_the_mode_and_tells_the_owner(self):
        cases = [
            (queue_state("started", True, "oq:1", waiting=3), None, True),
            (queue_state("paused", waiting=2), "Paused. 2 decisions waiting — send `decide` to go on.", False),
            (queue_state("waiting", waiting=1), "1 decision waiting — send `decide`", False),
            (queue_state("resumed", True, "oq:1", waiting=1), None, True),
            (queue_state("done", decided=3), "done: 3 decided", False),
            (queue_state("empty"), "No decisions waiting.", False),
        ]
        for message_, notice, active in cases:
            with self.subTest(event=message_["event"]):
                self.messenger.reset_mock()
                self.assertTrue(await self.chat.deliver(message_))
                if notice is None:
                    self.messenger.send_text.assert_not_awaited()
                else:
                    self.messenger.send_text.assert_awaited_once_with(COS_ROOM, notice, thread_id=None,
                                                                      reply_to=None)
                self.assertEqual(self.chat.store.queue("cos")["active"], active)

    async def test_a_failed_notice_keeps_the_file(self):
        self.messenger.send_text.return_value = None
        self.assertFalse(await self.chat.deliver(queue_state("done", decided=1)))

    async def test_bad_queue_states_can_never_be_sent(self):
        for bad in (queue_state("done", lead="cfo"), queue_state("nope"), queue_state("started", True, None),
                    dict(queue_state("done"), active="no"), dict(queue_state("done"), waiting=-1),
                    dict(DECISION, decision={"id": "x"})):
            with self.subTest(bad=bad), self.assertRaises(chat.InvalidMessage):
                await self.chat.deliver(bad)

    async def test_the_queue_mode_survives_a_restart_and_an_old_file_loads(self):
        await self.chat.deliver(queue_state("started", True, "oq:1", waiting=1))
        self.assertEqual(ChatStore(self.store_path).queue("cos"), {"active": True, "decisionId": "oq:1", "since": NOW})
        old = self.tmp / "old.json"
        old.write_text(json.dumps({"version": 1, "cards": {}, "sent": []}))
        self.assertEqual(ChatStore(old).queue("cos"), {"active": False, "decisionId": None, "since": None})


class StoreTest(TmpCase):
    def test_cards_older_than_30_days_are_dropped(self):
        old = time.time() - chat.CARD_MAX_AGE_SECONDS - 60
        self.tmp.joinpath("chat.json").write_text(json.dumps({
            "version": 1, "sent": [],
            "cards": {"$old": {"at": old, "issueId": "a"}, "$new": {"at": time.time(), "issueId": "b"}}}))
        with self.assertLogs("owner_questions", "INFO") as logs:
            store = ChatStore(self.tmp / "chat.json")
        self.assertIsNone(store.card("$old"))
        self.assertIsNotNone(store.card("$new"))
        self.assertIn("older than 30 days", logs.output[0])

    async def test_the_number_of_cards_is_bounded(self):
        store = ChatStore(self.tmp / "chat.json", max_cards=3)
        with self.assertLogs("owner_questions", "INFO"):
            for n in range(4):
                await store.record_card(f"$c{n}", {"issueId": str(n)})
        self.assertIsNone(store.card("$c0"))
        self.assertIsNotNone(store.card("$c3"))


class InboundTest(ChatCase):
    async def test_agent_message_goes_to_the_lead_room(self):
        self.assertTrue(await self.chat.deliver({"type": "agent_message", "lead": "cos", "issueId": "i",
                                                 "commentId": "c", "author": "Chief of Staff", "text": "Done."}))
        self.messenger.send_text.assert_awaited_once_with(COS_ROOM, "**Chief of Staff:** Done.",
                                                          thread_id=None, reply_to=None)

    async def test_card_gets_keycaps_and_a_record(self):
        self.messenger.send_text.return_value = "$card"
        self.assertTrue(await self.chat.deliver(CARD))
        text = self.messenger.send_text.await_args.args[1]
        self.assertIn("Start the POC?", text)
        self.assertIn(f"{fmt.KEYCAPS[1]} No", text)
        self.assertEqual([c.args[2] for c in self.messenger.react.await_args_list], list(fmt.KEYCAPS[:2]))
        self.assertEqual(ChatStore(self.store_path).card("$card")["issueId"], "issue-1")

    async def test_owner_question_card_gets_the_same_keycaps(self):
        await self.chat.deliver(dict(CARD, kind="owner_question", interactionId=None))
        self.assertIn("Owner question from cos", self.messenger.send_text.await_args.args[1])
        self.assertEqual(self.messenger.react.await_count, 2)

    async def test_card_resolved_replies_to_the_card(self):
        card = await self.send_card()
        resolved = {"type": "card_resolved", "issueId": "issue-1", "interactionId": "ia-1", "answer": "2. No"}
        self.assertTrue(await self.chat.deliver(resolved))
        self.messenger.send_text.assert_awaited_once_with(COS_ROOM, "Answered: 2. No", thread_id=None,
                                                          reply_to=card)
        self.assertTrue(await self.chat.deliver(resolved))  # a repeat sends nothing
        self.messenger.send_text.assert_awaited_once()
        self.assertFalse(await self.chat.handle_reaction(COS_ROOM, OWNER, card, fmt.KEYCAPS[0], "$tap"))

    async def test_matrix_failure_keeps_the_message(self):
        self.messenger.send_text.side_effect = RuntimeError("sync down")
        with self.assertLogs("owner_questions", "WARNING"):
            self.assertFalse(await self.chat.deliver(CARD))
        self.messenger.send_text.side_effect = None
        self.messenger.send_text.return_value = None
        self.assertFalse(await self.chat.deliver({"type": "agent_message", "lead": "cos", "text": "x"}))

    async def test_messages_that_can_never_be_sent(self):
        for bad in ({"type": "nope"}, {"type": "agent_message", "lead": "cfo", "text": "x"},
                    {"type": "agent_message", "lead": "cos", "text": ""},
                    dict(CARD, options=[{"index": "1", "label": "x"}]),
                    {"type": "card_resolved", "issueId": "unknown", "interactionId": None}, ["list"]):
            with self.subTest(bad=bad), self.assertRaises(chat.InvalidMessage):
                await self.chat.deliver(bad)


class QueueTest(ChatCase):
    def write(self, name, payload):
        path = self.queue / name
        path.write_text(json.dumps(payload) if not isinstance(payload, str) else payload)
        return path

    async def test_queue_to_room_in_name_order(self):
        self.write("2-b.json", {"type": "agent_message", "lead": "cos", "author": "cos", "text": "second"})
        self.write("1-a.json", {"type": "agent_message", "lead": "cos", "author": "cos", "text": "first"})
        self.write(".tmp-c.json", {"type": "agent_message", "lead": "cos", "text": "partial"})
        inbox = QueueInbox(self.queue, self.chat.deliver)
        self.assertEqual(await inbox.drain(), 2)
        self.assertEqual([c.args[1] for c in self.messenger.send_text.await_args_list],
                         ["**cos:** first", "**cos:** second"])
        self.assertEqual(sorted(p.name for p in self.queue.iterdir()), [".tmp-c.json"])

    async def test_failed_send_keeps_the_file_and_stops(self):
        self.write("1-a.json", {"type": "agent_message", "lead": "cos", "text": "first"})
        self.write("2-b.json", {"type": "agent_message", "lead": "cos", "text": "second"})
        self.messenger.send_text.return_value = None
        inbox = QueueInbox(self.queue, self.chat.deliver)
        with self.assertLogs("owner_questions", "WARNING"):
            self.assertEqual(await inbox.drain(), 0)
        self.assertEqual(self.messenger.send_text.await_count, outbox.SEND_TRIES)  # the first file only
        self.assertEqual({c.args[1] for c in self.messenger.send_text.await_args_list}, {"**cos:** first"})
        self.assertEqual(len(list(self.queue.iterdir())), 2)

    async def test_bad_files_are_set_aside(self):
        self.write("1-a.json", "{broken")
        self.write("2-b.json", {"type": "agent_message", "lead": "cfo", "text": "x"})
        self.write("3-c.json", {"type": "agent_message", "lead": "cos", "text": "ok"})
        inbox = QueueInbox(self.queue, self.chat.deliver)
        with self.assertLogs("owner_questions", "ERROR"):
            self.assertEqual(await inbox.drain(), 1)
        self.assertEqual(sorted(p.name for p in self.queue.iterdir()), [".bad-1-a.json", ".bad-2-b.json"])

    async def test_only_the_newest_bad_files_are_kept(self):
        for n in range(3):
            self.write(f"{n}-x.json", "{broken")
        inbox = QueueInbox(self.queue, self.chat.deliver, max_bad=2)
        with self.assertLogs("owner_questions", "INFO"):
            await inbox.drain()
        self.assertEqual(sorted(p.name for p in self.queue.iterdir()), [".bad-1-x.json", ".bad-2-x.json"])

    async def test_an_error_in_deliver_does_not_escape(self):
        deliver = mock.create_autospec(OwnerChat.deliver)
        deliver.side_effect = RuntimeError("bug")
        self.write("1-a.json", {"type": "agent_message"})
        inbox = QueueInbox(self.queue, lambda m: deliver(self.chat, m))
        with self.assertLogs("owner_questions", "ERROR"):
            inbox.request()
            await inbox.wait()
        self.assertEqual([p.name for p in self.queue.iterdir()], [".bad-1-a.json"])

    async def test_inotify_drains_a_file_that_arrives(self):
        inbox = QueueInbox(self.queue, self.chat.deliver)
        delivered = asyncio.Event()
        self.messenger.send_text.side_effect = lambda *a, **k: delivered.set() or "$sent"
        watcher = DirectoryWatcher(self.queue, inbox.request)
        watcher.start(asyncio.get_running_loop())
        self.addCleanup(watcher.close)
        tmp = self.queue / ".tmp-1.json"
        tmp.write_text(json.dumps({"type": "agent_message", "lead": "cos", "text": "hei"}))
        os.replace(tmp, self.queue / "1-a.json")  # the sidecar's rename
        await asyncio.wait_for(delivered.wait(), timeout=5)
        await inbox.wait()
        self.assertEqual(list(self.queue.iterdir()), [])


class DispatchTest(TmpCase):
    """The hook: skip each message in a lead room, at once; None elsewhere."""

    def setUp(self):
        super().setUp()
        self.chat = mock.create_autospec(OwnerChat, instance=True)
        self.chat.config = self.config
        self.chat.origin.return_value = None

    async def test_the_matrix_send_time_goes_with_the_message(self):
        self.chat.origin.return_value = 1_765_000_123.0
        await chat.dispatch(self.chat, message("1"))
        self.assertEqual(self.chat.take.call_args.kwargs["sent_at"], 1_765_000_123.0)
        self.chat.origin.return_value = None
        event = message("1")
        event.timestamp = datetime.datetime.fromtimestamp(NOW, tz=datetime.timezone.utc)
        await chat.dispatch(self.chat, event)
        self.assertEqual(self.chat.take.call_args.kwargs["sent_at"], NOW)

    async def test_each_lead_room_message_is_skipped(self):
        for user, text in ((OWNER, "Status?"), (OTHER, "Hi bot"), (OWNER, "")):
            with self.subTest(user=user, text=text):
                result = await chat.dispatch(self.chat, message(text, user=user, reply_to="$x"))
                self.assertEqual(result, {"action": "skip", "reason": "owner-chat"})
        self.chat.take.assert_called_with(COS_ROOM, OWNER, "", "$m", reply_to="$x", thread_id=None, sent_at=None)

    async def test_other_messages_go_to_the_agent(self):
        self.assertIsNone(await chat.dispatch(self.chat, message("hello", room=OTHER_ROOM)))
        self.assertIsNone(await chat.dispatch(self.chat, message("hello", platform="telegram")))
        self.assertIsNone(await chat.dispatch(None, message("hello")))
        self.chat.take.assert_not_called()

    async def test_no_exception_escapes_and_the_message_is_still_skipped(self):
        self.chat.take.side_effect = RuntimeError("bug")
        with self.assertLogs("owner_questions", "WARNING"):
            result = await chat.dispatch(self.chat, message("Status?"))
        self.assertEqual(result["action"], "skip")


class WireChatTest(TmpCase):
    def setUp(self):
        super().setUp()
        matrix._reset()
        self.addCleanup(matrix._reset)
        self.client = mock.create_autospec(MatrixClient, instance=True)
        self.adapter = mock.create_autospec(MatrixAdapter, instance=True)
        self.adapter._allowed_user_ids = {OWNER}
        self.adapter.send.return_value = SimpleNamespace(success=True, message_id="$sent")
        self.env = {chat.LEAD_ROOMS_ENV: json.dumps({"cos": COS_ROOM}), chat.QUEUE_DIR_ENV: str(self.queue),
                    chat.SECRET_FILE_ENV: str(self.hmac_file)}

    def wire(self, env=None):
        matrix.wire_chat(self.client, self.adapter, self.env if env is None else env, self.tmp, "m.reaction")

    async def test_off_without_lead_rooms(self):
        self.wire(env={})
        self.assertIsNone(matrix.chat())
        self.client.add_event_handler.assert_not_called()

    async def test_off_without_the_queue_directory(self):
        with self.assertLogs("owner_questions", "ERROR"):
            self.wire(env=dict(self.env, **{chat.QUEUE_DIR_ENV: str(self.tmp / "missing")}))
        self.assertIsNone(matrix.chat())

    async def test_wire_adds_a_reaction_handler_and_drains_the_backlog(self):
        (self.queue / "1-a.json").write_text('{"type": "agent_message", "lead": "cos", "text": "x"}')
        self.wire()
        self.assertIsNotNone(matrix.chat())
        args, kwargs = self.client.add_event_handler.call_args
        self.assertEqual(args[0], "m.reaction")
        self.assertFalse(kwargs["wait_sync"])
        await matrix._chat_inbox.wait()
        self.assertEqual(list(self.queue.iterdir()), [])
        self.adapter.send.assert_awaited_once()

    async def test_wire_keeps_the_matrix_send_time_of_lead_room_messages(self):
        matrix.wire_chat(self.client, self.adapter, self.env, self.tmp, "m.reaction", message_type="m.room.message")
        calls = {c.args[0]: c for c in self.client.add_event_handler.call_args_list}
        self.assertTrue(calls["m.room.message"].kwargs["wait_sync"])
        on_message = calls["m.room.message"].args[1]
        await on_message(SimpleNamespace(room_id=COS_ROOM, event_id="$m", timestamp=1_765_000_000_500))
        await on_message(SimpleNamespace(room_id=OTHER_ROOM, event_id="$o", timestamp=1_765_000_000_500))
        self.assertEqual(matrix.chat().origin("$m"), 1_765_000_000.5)
        self.assertIsNone(matrix.chat().origin("$o"))
        await on_message(object())  # no fields: nothing kept, nothing raised

    async def test_reaction_handler_never_raises(self):
        self.wire()
        handler = self.client.add_event_handler.call_args.args[1]
        with self.assertLogs("owner_questions", "WARNING"):
            await handler(BrokenEvent())
        await handler(object())  # no fields at all: not a tap, nothing logged

    async def test_hook_routes_lead_room_text_to_the_chat(self):
        chat_service = mock.create_autospec(OwnerChat, instance=True)
        chat_service.config = self.config
        matrix._chat = chat_service
        result = await matrix.pre_gateway_dispatch(event=message("Status?"))
        self.assertEqual(result["reason"], "owner-chat")


if __name__ == "__main__":
    unittest.main()
