"""One Matrix message for each camera alert.

The webhook-handler sidecar writes two kinds of message to the queue
directory. It checked each field before the write; this module checks them
again, because a value goes into a URL and into a Matrix message.

``alert``: a presence-gated camera sensor of Home Assistant turned on::

    {"kind": "alert", "camera": "frontdoor", "object": "person",
     "time": "<Home Assistant ISO 8601 time>", "received": <unix seconds>}

Hermes pulls the camera's ``latest.jpg`` at once and posts it with one short
line that no model wrote. A second alert of the same camera within
``COALESCE_SECONDS`` gets no second message.

``summary``: Frigate's GenAI review summary of an alert, made when the alert
ended (MQTT ``frigate/reviews`` with ``type: "genai"``)::

    {"kind": "summary", "review_id": "...", "camera": "frontdoor",
     "start_time": <unix seconds>, "end_time": <unix seconds>,
     "title": "...", "short_summary": "...", "threat_level": 0}

Hermes edits (``m.replace``) each alert message of that camera whose time is
in the review, to add the title, the short summary and the threat level. A
message gets one edit only, and a review id is used one time only, so a
repeated MQTT message makes no second edit. A message that gets no summary
within ``summary_wait`` seconds keeps its first text.
"""

from __future__ import annotations

import datetime
import html as html_lib
import logging
import math
import re
import time
from typing import Any, Awaitable, Callable, Mapping, Optional, Protocol

logger = logging.getLogger("camera_alerts")

# The cameras and the names in the message. A camera that is not here is
# refused: the name goes into the snapshot URL.
CAMERAS = {"frontdoor": "front door", "driveway": "driveway"}
OBJECTS = {"person": "Person", "car": "Car"}
# Frigate's ReviewMetadata.potential_threat_level (frigate/genai, v0.18.0):
# 0 = normal, 1 = suspicious, 2 = critical threat.
THREAT_LEVELS = {0: "normal", 1: "suspicious", 2: "critical threat"}

COALESCE_SECONDS = 60
SUMMARY_WAIT_SECONDS = 1800
# Frigate widens a review by up to 5 s on each side for recordings; the
# Home Assistant sensor can turn on a few seconds after the review starts.
MATCH_SLACK_SECONDS = 30
# An alert that waited longer than this (Matrix down) is dropped, not posted.
ALERT_MAX_AGE_SECONDS = 300
MAX_TITLE = 120
MAX_SUMMARY = 600
REVIEW_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
FOLLOWS = "A summary of the clip follows when the alert ends."


class BadMessage(ValueError):
    """A queue message that can never be handled."""


class Poster(Protocol):
    async def post_image(self, room_id: str, data: bytes, filename: str, text: str,
                         html: str) -> Optional[tuple[str, dict]]: ...

    async def post_text(self, room_id: str, text: str, html: str) -> Optional[tuple[str, dict]]: ...

    async def edit(self, room_id: str, event_id: str, original: Mapping[str, Any], text: str,
                   html: str) -> bool: ...


# ------------------------------------------------------------- contents ----

def image_content(text: str, html: str, filename: str, size: int, *, url: Optional[str] = None,
                  file: Optional[Mapping[str, Any]] = None) -> dict:
    """An ``m.image`` with a caption. ``filename`` differs from ``body``, so a
    client shows ``body`` as the caption (Matrix spec v1.10, media captions).
    ``m.mentions`` is empty, so no text in the caption can ping anyone."""
    content: dict[str, Any] = {
        "msgtype": "m.image", "body": text, "format": "org.matrix.custom.html", "formatted_body": html,
        "filename": filename, "info": {"mimetype": "image/jpeg", "size": size}, "m.mentions": {}}
    if file is not None:
        content["file"] = dict(file)
    else:
        content["url"] = url
    return content


def text_content(text: str, html: str) -> dict:
    return {"msgtype": "m.text", "body": text, "format": "org.matrix.custom.html", "formatted_body": html,
            "m.mentions": {}}


def replacement(original: Mapping[str, Any], event_id: str, text: str, html: str) -> dict:
    """The ``m.replace`` event that gives ``original`` a new text. The media
    (``url`` or ``file``) stays, so the picture stays."""
    new = {k: v for k, v in original.items() if k not in ("m.relates_to", "m.new_content")}
    new.update({"body": text, "format": "org.matrix.custom.html", "formatted_body": html, "m.mentions": {}})
    event = dict(new)
    event["body"] = f"* {text}"
    event["formatted_body"] = f"* {html}"
    event["m.new_content"] = new
    event["m.relates_to"] = {"rel_type": "m.replace", "event_id": event_id}
    return event


# ---------------------------------------------------------------- texts ----

def clean(value: Any, limit: int) -> str:
    """One line of plain text: control characters and runs of white space
    become one space, and the text is cut at ``limit`` characters."""
    text = re.sub(r"[\s\x00-\x1f\x7f-\x9f]+", " ", str(value or "")).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def clock_time(iso: Any, fallback: float) -> str:
    """HH:MM of Home Assistant's ISO time, in its own offset; else of
    ``fallback`` in the local time of the container."""
    if isinstance(iso, str):
        try:
            return datetime.datetime.fromisoformat(iso.strip()).strftime("%H:%M")
        except ValueError:
            pass
    return time.strftime("%H:%M", time.localtime(fallback))


def alert_line(camera: str, obj: str, iso: Any, received: float) -> str:
    return f"{OBJECTS[obj]} at the {CAMERAS[camera]} at {clock_time(iso, received)} while nobody is home."


def summary_texts(line: str, title: str, summary: str, level: Optional[int]) -> tuple[str, str]:
    """The text and the HTML of an alert message with its summary."""
    esc = html_lib.escape
    text_parts, html_parts = [line], [esc(line)]
    if title and summary:
        text_parts.append(f"{title}: {summary}")
        html_parts.append(f"<b>{esc(title)}</b>: {esc(summary)}")
    elif title or summary:
        text_parts.append(title or summary)
        html_parts.append(esc(title or summary))
    if level is not None:
        threat = f"Threat level {level} of 2 ({THREAT_LEVELS[level]})."
        text_parts.append(threat)
        html_parts.append(esc(threat))
    return "\n".join(text_parts), "<br>".join(html_parts)


# ------------------------------------------------------------ messages ----

def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise BadMessage(f"bad {name}")
    return float(value)


def _camera(message: Mapping[str, Any]) -> str:
    camera = message.get("camera")
    if not isinstance(camera, str) or camera not in CAMERAS:
        raise BadMessage("unknown camera")
    return camera


def parse_alert(message: Mapping[str, Any]) -> dict:
    obj = message.get("object")
    if not isinstance(obj, str) or obj not in OBJECTS:
        raise BadMessage("unknown object")
    return {"camera": _camera(message), "object": obj, "time": message.get("time"),
            "received": _number(message.get("received"), "received")}


def parse_summary(message: Mapping[str, Any]) -> dict:
    review_id = message.get("review_id")
    if not isinstance(review_id, str) or not REVIEW_ID.match(review_id):
        raise BadMessage("bad review id")
    start, end = _number(message.get("start_time"), "start_time"), _number(message.get("end_time"), "end_time")
    if end < start:
        raise BadMessage("review ends before it starts")
    level = message.get("threat_level")
    if isinstance(level, bool) or not isinstance(level, int) or level not in THREAT_LEVELS:
        level = None
    title, summary = clean(message.get("title"), MAX_TITLE), clean(message.get("short_summary"), MAX_SUMMARY)
    if not (title or summary):
        raise BadMessage("no title and no summary")
    return {"review_id": review_id, "camera": _camera(message), "start": start, "end": end,
            "title": title, "summary": summary, "level": level}


# ------------------------------------------------------------- service ----

class CameraAlerts:
    def __init__(self, *, store: Any, poster: Poster, room_id: str,
                 fetch: Callable[[str], Awaitable[Optional[bytes]]],
                 clock: Callable[[], float] = time.time, summary_wait: float = SUMMARY_WAIT_SECONDS):
        self.store = store
        self.poster = poster
        self.room_id = room_id
        self.fetch = fetch
        self.clock = clock
        self.summary_wait = summary_wait

    async def handle(self, message: Mapping[str, Any]) -> bool:
        """True when the message is done (sent, joined or dropped); False
        when Matrix failed and the message must wait. Raises BadMessage for a
        message that can never be handled."""
        if not isinstance(message, Mapping):
            raise BadMessage("not an object")
        kind = message.get("kind")
        if kind == "alert":
            return await self._alert(parse_alert(message))
        if kind == "summary":
            return await self._summary(parse_summary(message))
        raise BadMessage("unknown kind")

    async def _alert(self, alert: dict) -> bool:
        camera, received = alert["camera"], alert["received"]
        if self.clock() - received > ALERT_MAX_AGE_SECONDS:
            logger.warning("camera-alerts: alert of %s waited too long; dropped", camera)
            return True
        last = self.store.last_message(camera)
        if last is not None and abs(received - float(last["time"])) < COALESCE_SECONDS:
            logger.info("camera-alerts: alert of %s joins the message of %.0f s ago", camera,
                        received - float(last["time"]))
            return True
        line = alert_line(camera, alert["object"], alert["time"], received)
        text, html = f"{line} {FOLLOWS}", html_lib.escape(f"{line} {FOLLOWS}")
        data = await self.fetch(camera)
        if data:
            result = await self.poster.post_image(self.room_id, data, f"{camera}.jpg", text, html)
        else:
            text = f"{line} The snapshot is not available. {FOLLOWS}"
            html = html_lib.escape(text)
            result = await self.poster.post_text(self.room_id, text, html)
        if result is None:
            return False
        event_id, content = result
        await self.store.add_message({"event_id": event_id, "room_id": self.room_id, "camera": camera,
                                      "time": received, "line": line, "content": content,
                                      "review_id": None})
        logger.info("camera-alerts: posted the alert of %s as %s", camera, event_id)
        return True

    async def _summary(self, summary: dict) -> bool:
        review_id, camera = summary["review_id"], summary["camera"]
        if self.store.has_review(review_id):
            logger.info("camera-alerts: review %s was used before; dropped", review_id)
            return True
        now = self.clock()
        matches = [m for m in self.store.messages()
                   if m["camera"] == camera and not m.get("review_id")
                   and summary["start"] - MATCH_SLACK_SECONDS <= float(m["time"]) <= summary["end"] + MATCH_SLACK_SECONDS
                   and now - float(m["time"]) <= self.summary_wait]
        if not matches:
            logger.info("camera-alerts: review %s of %s matches no alert message", review_id, camera)
        for m in matches:
            text, html = summary_texts(m["line"], summary["title"], summary["summary"], summary["level"])
            if not await self.poster.edit(m["room_id"], m["event_id"], m["content"], text, html):
                return False
            await self.store.mark_summarised(m["event_id"], review_id)
            logger.info("camera-alerts: added the summary of review %s to %s", review_id, m["event_id"])
        await self.store.add_review(review_id)
        return True
