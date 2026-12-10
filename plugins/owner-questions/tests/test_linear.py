import io
import json
import os
import unittest
import urllib.error
from unittest import mock

from owner_questions.linear import (
    LinearClient, LinearError, LinearNotFound, authorization_header)


def response(payload):
    body = io.BytesIO(json.dumps(payload).encode())
    body.__enter__ = lambda self=body: self
    body.__exit__ = lambda *a: False
    return body


def http_error(code, payload):
    data = io.BytesIO(json.dumps(payload).encode() if payload is not None else b"<html>")
    return urllib.error.HTTPError("https://api.linear.app/graphql", code, "error", {}, data)


ISSUE = {"id": "u1", "identifier": "BUS-41", "title": "T", "description": "D",
         "state": {"type": "backlog"}, "labels": {"nodes": [{"name": "owner-question"}]}}


class AuthorizationTest(unittest.TestCase):
    def test_bearer_prefix(self):
        self.assertEqual(authorization_header("Bearer lin_api_x"), "lin_api_x")
        self.assertEqual(authorization_header("lin_api_x"), "lin_api_x")
        self.assertEqual(authorization_header("Bearer oauth-token"), "Bearer oauth-token")

    def test_env_reference(self):
        with mock.patch.dict(os.environ, {"LINEAR_API_KEY": "Bearer lin_api_y"}):
            self.assertEqual(authorization_header("${LINEAR_API_KEY}"), "lin_api_y")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(authorization_header("${LINEAR_API_KEY}"), "")


class PostTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = LinearClient("lin_api_secret", "BUS", "owner-question")
        patcher = mock.patch("urllib.request.urlopen")
        self.urlopen = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_get_issue(self):
        self.urlopen.return_value = response({"data": {"issue": ISSUE}})
        issue = await self.client.get_issue("BUS-41")
        self.assertEqual(issue.identifier, "BUS-41")
        self.assertTrue(issue.is_open)
        request = self.urlopen.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "lin_api_secret")

    async def test_not_found_with_http_200(self):
        self.urlopen.return_value = response(
            {"errors": [{"message": "Entity not found: Issue", "extensions": {"code": "INPUT_ERROR"}}]})
        self.assertIsNone(await self.client.get_issue("BUS-99999"))

    async def test_not_found_with_http_400(self):
        self.urlopen.side_effect = http_error(400, {"errors": [{"message": "Entity not found: Issue"}]})
        self.assertIsNone(await self.client.get_issue("BUS-99999"))

    async def test_graphql_error(self):
        self.urlopen.return_value = response({"errors": [{"message": "Argument Validation Error"}]})
        with self.assertRaises(LinearError) as caught:
            await self.client.viewer_id()
        self.assertNotIsInstance(caught.exception, LinearNotFound)
        self.assertIn("Argument Validation Error", str(caught.exception))

    async def test_http_error_without_json(self):
        self.urlopen.side_effect = http_error(502, None)
        with self.assertRaises(LinearError) as caught:
            await self.client.viewer_id()
        self.assertIn("HTTP 502", str(caught.exception))

    async def test_network_error_does_not_show_the_key(self):
        self.urlopen.side_effect = TimeoutError("timed out")
        with self.assertRaises(LinearError) as caught:
            await self.client.post_comment("u1", "Owner answer: 1. A")
        self.assertNotIn("lin_api_secret", str(caught.exception))
        self.assertIn("TimeoutError", str(caught.exception))

    async def test_no_data(self):
        self.urlopen.return_value = response({})
        with self.assertRaises(LinearError):
            await self.client.viewer_id()

    async def test_open_questions_pages(self):
        page = lambda more, cursor: response({"data": {"issues": {
            "pageInfo": {"hasNextPage": more, "endCursor": cursor}, "nodes": [ISSUE]}}})
        self.urlopen.side_effect = [page(True, "c1"), page(False, None)]
        self.assertEqual(len(await self.client.open_questions()), 2)
        second = json.loads(self.urlopen.call_args_list[1].args[0].data)
        self.assertEqual(second["variables"]["after"], "c1")

    async def test_open_questions_page_limit(self):
        self.urlopen.side_effect = lambda *a, **k: response({"data": {"issues": {
            "pageInfo": {"hasNextPage": True, "endCursor": "c"}, "nodes": [ISSUE]}}})
        with self.assertLogs("owner_questions", "WARNING"):
            self.assertEqual(len(await self.client.open_questions()), 5)

    async def test_comments(self):
        self.urlopen.return_value = response({"data": {"issue": {"comments": {"nodes": [
            {"body": "a", "user": {"id": "u"}}, {"body": "b", "user": None}]}}}})
        comments = await self.client.comments("u1")
        self.assertEqual([(c.user_id, c.body) for c in comments], [("u", "a"), ("", "b")])

    async def test_post_comment_failure(self):
        self.urlopen.return_value = response({"data": {"commentCreate": {"success": False}}})
        with self.assertRaises(LinearError):
            await self.client.post_comment("u1", "x")


if __name__ == "__main__":
    unittest.main()
