"""A small Linear GraphQL client. It uses the standard library only."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Optional

API_URL = "https://api.linear.app/graphql"
CLOSED_STATE_TYPES = ("completed", "canceled")
PAGE_SIZE = 100
MAX_PAGES = 5  # 500 open owner questions; the sync logs a warning above that

_ISSUE_FIELDS = "id identifier title description url state { type } labels { nodes { name } }"
_ENV_REFERENCE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Za-z_][A-Za-z0-9_]*")

logger = logging.getLogger("owner_questions")


@dataclass(frozen=True)
class Issue:
    id: str
    identifier: str
    title: str
    description: str
    state_type: str
    labels: tuple[str, ...]

    @property
    def is_open(self) -> bool:
        return self.state_type not in CLOSED_STATE_TYPES

    @classmethod
    def from_node(cls, node: dict[str, Any]) -> "Issue":
        return cls(
            id=node["id"],
            identifier=node["identifier"],
            title=node.get("title") or "",
            description=node.get("description") or "",
            state_type=(node.get("state") or {}).get("type") or "",
            labels=tuple(label["name"] for label in (node.get("labels") or {}).get("nodes", [])),
        )


@dataclass(frozen=True)
class Comment:
    user_id: str
    body: str


class LinearError(RuntimeError):
    pass


class LinearNotFound(LinearError):
    pass


def authorization_header(value: str) -> str:
    """Return the header for a key in the form that the Linear MCP header uses.

    The value can hold a ``${NAME}`` reference that the config loader did not
    expand; expand it from the environment. A reference that stays unexpanded
    gives an empty value. The Hermes MCP header has the prefix "Bearer ". The
    GraphQL API refuses that prefix on a personal API key (lin_api_...), so
    remove it for such a key.
    """
    value = os.path.expandvars((value or "").strip())
    if _ENV_REFERENCE.search(value):
        return ""
    bare = value[7:].strip() if value.lower().startswith("bearer ") else value
    return bare if bare.startswith("lin_api_") else value


def _errors(payload: Any) -> list[dict[str, Any]]:
    errors = payload.get("errors") if isinstance(payload, dict) else None
    return [e for e in errors if isinstance(e, dict)] if isinstance(errors, list) else []


def _raise_for(errors: list[dict[str, Any]], status: Any = "") -> None:
    messages = "; ".join(str(e.get("message")) for e in errors) or f"HTTP {status}"
    if any("not found" in str(e.get("message", "")).lower() for e in errors):
        raise LinearNotFound(f"Linear: {messages}")
    raise LinearError(f"Linear error: {messages}")


class LinearClient:
    def __init__(self, authorization: str, team_key: str, label: str, timeout: float = 20.0):
        self._authorization = authorization_header(authorization)
        self.team_key = team_key
        self.label = label
        self._timeout = timeout

    def _post(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            API_URL,
            data=json.dumps({"query": query, "variables": variables}).encode("utf-8"),
            headers={"Authorization": self._authorization, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            # Linear sends GraphQL errors with HTTP 400 too, for example "Entity not found".
            try:
                payload = json.load(exc)
            except Exception:
                payload = None
            _raise_for(_errors(payload), exc.code)
        except Exception as exc:  # the message never holds the key
            raise LinearError(f"Linear request failed: {type(exc).__name__}") from None
        if _errors(payload):
            _raise_for(_errors(payload))
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise LinearError("Linear error: no data")
        return payload["data"]

    async def _call(self, query: str, variables: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        return await asyncio.to_thread(self._post, query, variables or {})

    async def viewer_id(self) -> str:
        data = await self._call("query { viewer { id } }")
        return data["viewer"]["id"]

    async def open_questions(self) -> list[Issue]:
        """Open issues of the team, with the label, that are assigned to the key's user."""
        query = (
            "query($team: String!, $label: String!, $closed: [String!], $after: String) {"
            " issues(first: " + str(PAGE_SIZE) + ", after: $after, filter: {"
            " team: { key: { eq: $team } }, labels: { name: { eq: $label } },"
            " assignee: { isMe: { eq: true } }, state: { type: { nin: $closed } } })"
            " { pageInfo { hasNextPage endCursor } nodes { " + _ISSUE_FIELDS + " } } }"
        )
        issues: list[Issue] = []
        after = None
        for _ in range(MAX_PAGES):
            data = await self._call(query, {
                "team": self.team_key, "label": self.label,
                "closed": list(CLOSED_STATE_TYPES), "after": after})
            page = data["issues"]
            issues += [Issue.from_node(node) for node in page["nodes"]]
            if not page["pageInfo"]["hasNextPage"]:
                return issues
            after = page["pageInfo"]["endCursor"]
        logger.warning("owner-questions: more than %d open questions; the rest wait", len(issues))
        return issues

    async def get_issue(self, issue_id: str) -> Optional[Issue]:
        """Get an issue by id or by identifier (BUS-41). None when it does not exist."""
        query = "query($id: String!) { issue(id: $id) { " + _ISSUE_FIELDS + " } }"
        try:
            data = await self._call(query, {"id": issue_id})
        except LinearNotFound:
            return None
        node = data.get("issue")
        return Issue.from_node(node) if node else None

    async def comments(self, issue_id: str) -> list[Comment]:
        query = "query($id: String!) { issue(id: $id) { comments(first: 100) { nodes { body user { id } } } } }"
        data = await self._call(query, {"id": issue_id})
        nodes = ((data.get("issue") or {}).get("comments") or {}).get("nodes") or []
        return [Comment(user_id=(n.get("user") or {}).get("id") or "", body=n.get("body") or "")
                for n in nodes]

    async def post_comment(self, issue_id: str, body: str) -> str:
        query = (
            "mutation($input: CommentCreateInput!) { commentCreate(input: $input)"
            " { success comment { id } } }"
        )
        data = await self._call(query, {"input": {"issueId": issue_id, "body": body}})
        result = data["commentCreate"]
        if not result.get("success"):
            raise LinearError("Linear did not create the comment")
        return result["comment"]["id"]
