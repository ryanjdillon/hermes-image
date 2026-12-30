import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from camera_alerts import matrix

ROOM = "!home:hs"


def adapter(encrypted=False, fail=False):
    sent = []

    async def needs(room_id):
        return encrypted

    async def upload(data, mime_type, filename, size):
        return "mxc://hs/upload"

    async def send(room_id, content):
        sent.append((room_id, content))
        if fail:
            return SimpleNamespace(success=False, error="M_LIMIT_EXCEEDED")
        return SimpleNamespace(success=True, message_id=f"$s{len(sent)}")

    return SimpleNamespace(
        config=SimpleNamespace(home_channel=SimpleNamespace(chat_id=ROOM)),
        _room_needs_encrypted_upload=needs, _client=SimpleNamespace(upload_media=upload),
        _send_content_event=send, sent=sent)


class PosterTest(unittest.IsolatedAsyncioTestCase):
    async def test_plain_room_gets_a_url(self):
        a = adapter()
        event_id, content = await matrix.AdapterPoster(a).post_image(ROOM, b"\xff\xd8x", "frontdoor.jpg", "t", "h")
        self.assertEqual(event_id, "$s1")
        self.assertEqual(content["url"], "mxc://hs/upload")
        self.assertEqual(a.sent[0][1]["msgtype"], "m.image")

    async def test_encrypted_room_gets_an_encrypted_file(self):
        fake = types.ModuleType("mautrix.crypto.attachments")
        encrypted = SimpleNamespace(serialize=lambda: {"v": "v2", "key": {"k": "x"}, "iv": "i", "hashes": {}})
        fake.encrypt_attachment = lambda data: (b"cipher", encrypted)
        modules = {"mautrix": types.ModuleType("mautrix"), "mautrix.crypto": types.ModuleType("mautrix.crypto"),
                   "mautrix.crypto.attachments": fake}
        with mock.patch.dict(sys.modules, modules):
            event_id, content = await matrix.AdapterPoster(adapter(encrypted=True)).post_image(
                ROOM, b"\xff\xd8x", "frontdoor.jpg", "t", "h")
        self.assertEqual(content["file"]["url"], "mxc://hs/upload")
        self.assertEqual(content["file"]["v"], "v2")
        self.assertNotIn("url", content)

    async def test_failures_give_none_and_false(self):
        poster = matrix.AdapterPoster(adapter(fail=True))
        with self.assertLogs("camera_alerts", "WARNING"):
            self.assertIsNone(await poster.post_text(ROOM, "t", "h"))
        with self.assertLogs("camera_alerts", "WARNING"):
            self.assertFalse(await poster.edit(ROOM, "$e", {"msgtype": "m.text"}, "t", "h"))

    async def test_edit_sends_a_replacement(self):
        a = adapter()
        self.assertTrue(await matrix.AdapterPoster(a).edit(ROOM, "$e", {"msgtype": "m.text", "body": "x"}, "y", "y"))
        self.assertEqual(a.sent[0][1]["m.relates_to"]["rel_type"], "m.replace")


class WireTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        matrix._reset()
        self.addCleanup(matrix._reset)
        patcher = mock.patch.object(matrix, "_hermes_home", return_value=Path(self.tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_off_without_the_queue_setting(self):
        with mock.patch.dict("os.environ", {}, clear=True), self.assertLogs("camera_alerts", "INFO"):
            matrix.wire(None, adapter())
        self.assertIsNone(matrix._poster)

    async def test_wire_starts_once_and_a_reconnect_swaps_the_adapter(self):
        env = {"CAMERA_ALERTS_QUEUE_DIR": self.tmp.name, "CAMERA_ALERTS_SNAPSHOT_URL": "http://gw"}
        with mock.patch.dict("os.environ", env, clear=True):
            matrix.wire(None, adapter())
            first_task = matrix._task
            second = adapter()
            matrix.wire(None, second)
        self.assertIs(matrix._task, first_task)
        self.assertIs(matrix._poster.adapter, second)
        await asyncio.sleep(0)

    async def test_missing_queue_directory_logs_an_error(self):
        env = {"CAMERA_ALERTS_QUEUE_DIR": str(Path(self.tmp.name) / "nope")}
        with mock.patch.dict("os.environ", env, clear=True), self.assertLogs("camera_alerts", "ERROR"):
            matrix.wire(None, adapter())
        self.assertIsNone(matrix._poster)
