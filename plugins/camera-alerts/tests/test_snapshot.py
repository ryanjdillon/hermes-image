import io
import tempfile
import unittest
import urllib.error
from pathlib import Path

from camera_alerts import snapshot

BASE = "http://gateway.example.svc.cluster.local"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, body=b"\xff\xd8jpeg", error=None):
        self.body, self.error, self.requests = body, error, []

    def open(self, request, timeout):
        self.requests.append(request)
        if self.error:
            raise self.error
        return FakeResponse(self.body)


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.netrc = Path(self.tmp.name) / "netrc"
        self.netrc.write_text("machine gateway.example.svc.cluster.local login hermes password s3cret\n")

    def fetcher(self, opener):
        return snapshot.SnapshotFetcher(BASE, "frigate-snapshots.lan", str(self.netrc), opener=opener)

    def test_fetch_sends_host_and_basic_auth(self):
        opener = FakeOpener()
        self.assertEqual(self.fetcher(opener).fetch_sync("frontdoor"), b"\xff\xd8jpeg")
        request = opener.requests[0]
        self.assertEqual(request.full_url, f"{BASE}/api/frontdoor/latest.jpg?h=720")
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Host"), "frigate-snapshots.lan")
        self.assertEqual(request.get_header("Authorization"), "Basic aGVybWVzOnMzY3JldA==")

    def test_entry_of_the_host_name_is_used_as_fallback(self):
        self.netrc.write_text("machine frigate-snapshots.lan login a password b\n")
        opener = FakeOpener()
        self.assertIsNotNone(self.fetcher(opener).fetch_sync("driveway"))

    def test_unknown_camera_is_not_fetched(self):
        opener = FakeOpener()
        self.assertIsNone(self.fetcher(opener).fetch_sync("../config"))
        self.assertEqual(opener.requests, [])

    def test_errors_and_non_jpeg_give_none(self):
        error = urllib.error.HTTPError(f"{BASE}/api/x", 401, "no", {}, None)
        for opener in (FakeOpener(error=error), FakeOpener(body=b"<html>"), FakeOpener(error=OSError("down"))):
            with self.subTest(opener=opener), self.assertLogs("camera_alerts", "WARNING") as logs:
                self.assertIsNone(self.fetcher(opener).fetch_sync("frontdoor"))
            self.assertNotIn("s3cret", "".join(logs.output))

    def test_missing_netrc_gives_none(self):
        self.netrc.unlink()
        opener = FakeOpener()
        with self.assertLogs("camera_alerts", "WARNING"):
            self.assertIsNone(self.fetcher(opener).fetch_sync("frontdoor"))
        self.assertEqual(opener.requests, [])

    def test_the_default_opener_follows_no_redirect(self):
        handler = snapshot._NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {}, "http://elsewhere/"))
