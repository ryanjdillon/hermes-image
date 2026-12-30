import tempfile
import unittest
from pathlib import Path

from camera_alerts import core
from camera_alerts.store import AlertStore

T0 = 1_800_000_000.0
JPEG = b"\xff\xd8 jpeg"


class FakePoster:
    def __init__(self):
        self.images, self.texts, self.edits = [], [], []
        self.fail = False
        self.count = 0

    async def post_image(self, room_id, data, filename, text, html):
        if self.fail:
            return None
        self.count += 1
        content = core.image_content(text, html, filename, len(data), url="mxc://hs/x")
        self.images.append((room_id, data, filename, text, html))
        return f"$e{self.count}", content

    async def post_text(self, room_id, text, html):
        if self.fail:
            return None
        self.count += 1
        self.texts.append((room_id, text, html))
        return f"$e{self.count}", core.text_content(text, html)

    async def edit(self, room_id, event_id, original, text, html):
        if self.fail:
            return False
        self.edits.append((room_id, event_id, core.replacement(original, event_id, text, html)))
        return True


def alert(camera="frontdoor", obj="person", received=T0, when="2026-12-30T14:03:10.5+01:00"):
    return {"kind": "alert", "camera": camera, "object": obj, "time": when, "received": received}


def summary(review_id="1767099790.1-abc", camera="frontdoor", start=T0 - 3, end=T0 + 40, **extra):
    message = {"kind": "summary", "review_id": review_id, "camera": camera, "start_time": start,
               "end_time": end, "title": "Courier at the door",
               "short_summary": "A courier leaves a parcel and walks back to a van.", "threat_level": 0}
    message.update(extra)
    return message


class ServiceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = T0 + 1
        self.snapshot = JPEG
        self.poster = FakePoster()
        self.store = AlertStore(Path(self.tmp.name) / "state.json", clock=lambda: self.now)
        self.service = core.CameraAlerts(store=self.store, poster=self.poster, room_id="!home:hs",
                                         fetch=self.fetch, clock=lambda: self.now)

    async def fetch(self, camera):
        return self.snapshot

    async def test_alert_posts_the_snapshot_with_a_short_line(self):
        self.assertTrue(await self.service.handle(alert()))
        room, data, filename, text, html = self.poster.images[0]
        self.assertEqual((room, data, filename), ("!home:hs", JPEG, "frontdoor.jpg"))
        self.assertTrue(text.startswith("Person at the front door at 14:03 while nobody is home."))
        self.assertIn(core.FOLLOWS, text)
        self.assertEqual(self.store.messages()[0]["event_id"], "$e1")

    async def test_alert_without_snapshot_posts_text(self):
        self.snapshot = None
        self.assertTrue(await self.service.handle(alert(camera="driveway", obj="car")))
        self.assertEqual(self.poster.images, [])
        self.assertIn("Car at the driveway", self.poster.texts[0][1])
        self.assertIn("snapshot is not available", self.poster.texts[0][1])

    async def test_second_alert_of_a_camera_joins_the_first(self):
        await self.service.handle(alert())
        self.assertTrue(await self.service.handle(alert(obj="person", received=T0 + 20)))
        self.assertEqual(len(self.poster.images), 1)
        await self.service.handle(alert(camera="driveway", received=T0 + 20))
        self.assertEqual(len(self.poster.images), 2)
        self.now = T0 + 120
        await self.service.handle(alert(received=T0 + 100))
        self.assertEqual(len(self.poster.images), 3)

    async def test_matrix_failure_keeps_the_alert(self):
        self.poster.fail = True
        self.assertFalse(await self.service.handle(alert()))
        self.assertEqual(self.store.messages(), [])

    async def test_old_alert_is_dropped(self):
        self.now = T0 + core.ALERT_MAX_AGE_SECONDS + 1
        self.assertTrue(await self.service.handle(alert()))
        self.assertEqual(self.poster.images, [])

    async def test_summary_edits_the_alert_message_once(self):
        await self.service.handle(alert())
        self.now = T0 + 90
        self.assertTrue(await self.service.handle(summary()))
        self.assertTrue(await self.service.handle(summary()))  # a repeated MQTT message
        self.assertEqual(len(self.poster.edits), 1)
        room, event_id, event = self.poster.edits[0]
        self.assertEqual((room, event_id), ("!home:hs", "$e1"))
        self.assertEqual(event["m.relates_to"], {"rel_type": "m.replace", "event_id": "$e1"})
        new = event["m.new_content"]
        self.assertEqual(new["msgtype"], "m.image")
        self.assertEqual(new["url"], "mxc://hs/x")
        self.assertEqual(new["body"], "Person at the front door at 14:03 while nobody is home.\n"
                                      "Courier at the door: A courier leaves a parcel and walks back to a van.\n"
                                      "Threat level 0 of 2 (normal).")
        self.assertIn("<b>Courier at the door</b>", new["formatted_body"])
        self.assertNotIn(core.FOLLOWS, new["body"])
        self.assertTrue(event["body"].startswith("* "))

    async def test_second_review_does_not_edit_a_summarised_message(self):
        await self.service.handle(alert())
        await self.service.handle(summary())
        await self.service.handle(summary(review_id="other"))
        self.assertEqual(len(self.poster.edits), 1)

    async def test_summary_of_another_camera_or_time_edits_nothing(self):
        await self.service.handle(alert())
        await self.service.handle(summary(review_id="a", camera="driveway"))
        await self.service.handle(summary(review_id="b", start=T0 + 100, end=T0 + 200))
        self.assertEqual(self.poster.edits, [])
        self.assertTrue(self.store.has_review("a"))

    async def test_summary_after_the_wait_edits_nothing(self):
        await self.service.handle(alert())
        self.now = T0 + core.SUMMARY_WAIT_SECONDS + 1
        self.assertTrue(await self.service.handle(summary()))
        self.assertEqual(self.poster.edits, [])

    async def test_failed_edit_waits_and_is_tried_again(self):
        await self.service.handle(alert())
        self.poster.fail = True
        self.assertFalse(await self.service.handle(summary()))
        self.assertFalse(self.store.has_review("1767099790.1-abc"))
        self.poster.fail = False
        self.assertTrue(await self.service.handle(summary()))
        self.assertEqual(len(self.poster.edits), 1)

    async def test_summary_text_is_escaped_and_cut(self):
        await self.service.handle(alert())
        await self.service.handle(summary(title="<script>x</script>\n@room", short_summary="y" * 1000,
                                          threat_level=7))
        new = self.poster.edits[0][2]["m.new_content"]
        self.assertIn("&lt;script&gt;", new["formatted_body"])
        self.assertNotIn("<script>", new["formatted_body"])
        self.assertEqual(new["m.mentions"], {})
        self.assertNotIn("Threat level", new["body"])
        self.assertLessEqual(len(new["body"].split("\n")[1]), core.MAX_TITLE + core.MAX_SUMMARY + 2)

    async def test_bad_messages_raise(self):
        for message in ([], {"kind": "x"}, alert(camera="../config"), alert(obj="dog"),
                        alert(received="soon"), summary(review_id="a/b"), summary(start=T0, end=T0 - 1),
                        summary(title="", short_summary=" "), {"kind": "alert"}):
            with self.subTest(message=message), self.assertRaises(core.BadMessage):
                await self.service.handle(message)


class TextTest(unittest.TestCase):
    def test_clock_time_falls_back(self):
        self.assertEqual(core.clock_time("2026-12-30T07:05:00Z", 0), "07:05")
        self.assertRegex(core.clock_time("not a time", T0), r"^\d\d:\d\d$")

    def test_summary_texts_with_only_a_title(self):
        text, html = core.summary_texts("Line.", "Title", "", 2)
        self.assertEqual(text, "Line.\nTitle\nThreat level 2 of 2 (critical threat).")
        self.assertEqual(html, "Line.<br>Title<br>Threat level 2 of 2 (critical threat).")

    def test_replacement_keeps_an_encrypted_file(self):
        original = core.image_content("a", "a", "f.jpg", 3, file={"url": "mxc://hs/e", "key": {"k": "x"}})
        event = core.replacement(original, "$e", "b", "<b>b</b>")
        self.assertEqual(event["m.new_content"]["file"], {"url": "mxc://hs/e", "key": {"k": "x"}})
        self.assertNotIn("url", event["m.new_content"])
        self.assertEqual(event["filename"], "f.jpg")
