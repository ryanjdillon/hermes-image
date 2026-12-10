"""A small Linear GraphQL client. It uses the standard library only."""

from __future__ import annotations

import asyncio
import json
import urllib.request
from dataclasses import dataclass
from typing import Any, Optional

API_URL = "https://api.linear.app/graphql"
CLOSED_STATE_TYPES = ("completed", "canceled")

_ISSUE_FIELDS = "id identifier title description url state { type } labels { nodes { name } }"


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


class LinearError(RuntimeError):
    pass


def authorization_header(value: str) -> str:
    """Return the header for a key in the form that the Linear MCP header uses.

    The Hermes MCP header has the prefix "Bearer ". The GraphQL API refuses that
    prefix on a personal API key (lin_api_...), so remove it for such a key.
    """
    value = (value or "").strip()
    bare = value[7:].strip() if value.lower().startswith("bearer ") else value
    return bare if bare.startswith("lin_api_") else value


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
        except Exception as exc:  # the message never holds the key
            raise LinearError(f"Linear request failed: {type(exc).__name__} {getattr(exc, 'code', '')}") from None
        if payload.get("errors"):
            messages = "; ".join(str(e.get("message")) for e in payload["errors"])
            raise LinearError(f"Linear error: {messages}")
        return payload["data"]

    async def _call(self, query: str, variables: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        return await asyncio.to_thread(self._post, query, variables or {})

    async def viewer_id(self) -> str:
        data = await self._call("query { viewer { id } }")
        return data["viewer"]["id"]

    async def open_questions(self) -> list[Issue]:
        """Open issues of the team, with the label, that are assigned to the key's user."""
        query = (
            "query($team: String!, $label: String!, $closed: [String!]) { issues(first: 100, filter: {"
            " team: { key: { eq: $team } }, labels: { name: { eq: $label } },"
            " assignee: { isMe: { eq: true } }, state: { type: { nin: $closed } } })"
            " { nodes { " + _ISSUE_FIELDS + " } } }"
        )
        data = await self._call(
            query, {"team": self.team_key, "label": self.label, "closed": list(CLOSED_STATE_TYPES)})
        return [Issue.from_node(node) for node in data["issues"]["nodes"]]

    async def get_issue(self, issue_id: str) -> Optional[Issue]:
        """Get an issue by id or by identifier (BUS-41)."""
        query = "query($id: String!) { issue(id: $id) { " + _ISSUE_FIELDS + " } }"
        try:
            data = await self._call(query, {"id": issue_id})
        except LinearError as exc:
            if "not found" in str(exc).lower():
                return None
            raise
        node = data.get("issue")
        return Issue.from_node(node) if node else None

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
