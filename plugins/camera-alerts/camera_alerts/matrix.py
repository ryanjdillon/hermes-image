"""Connect the camera alerts to the live Hermes Matrix adapter.

Hermes calls ``wire(client, adapter)`` when the Matrix adapter connects. The
first call starts the queue reader; a reconnect only gives the poster the new
adapter. An error here never stops the Matrix connect: the plugin logs it and
stays off.

The poster uses the adapter's upload and send steps (``_room_needs_encrypted_upload``,
``_client.upload_media``, ``_send_content_event`` of Hermes v0.21.5,
plugins/platforms/matrix/adapter.py), so an encrypted room gets an encrypted
attachment. It builds the content itself, because the edit must repeat the
media of the first message, and ``send_image_file`` does not return it.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any, Mapping, Optional

from . import core
from .queue import QueueReader
from .snapshot import SnapshotFetcher
from .store import AlertStore

logger = logging.getLogger("camera_alerts")

QUEUE_ENV = "CAMERA_ALERTS_QUEUE_DIR"
STATE_DIR_NAME = "camera-alerts"


class AdapterPoster:
    def __init__(self, adapter: Any):
        self.adapter = adapter

    async def _send(self, room_id: str, content: Mapping[str, Any]) -> Optional[str]:
        result = await self.adapter._send_content_event(room_id, dict(content))
        if getattr(result, "success", False) and getattr(result, "message_id", None):
            return str(result.message_id)
        logger.warning("camera-alerts: Matrix send failed: %s", getattr(result, "error", None))
        return None

    async def post_image(self, room_id: str, data: bytes, filename: str, text: str,
                         html: str) -> Optional[tuple[str, dict]]:
        try:
            upload, encrypted = data, None
            if await self.adapter._room_needs_encrypted_upload(room_id):
                from mautrix.crypto.attachments import encrypt_attachment
                upload, encrypted_file = encrypt_attachment(data)
                encrypted = encrypted_file.serialize()
            mxc = str(await self.adapter._client.upload_media(
                upload, mime_type="image/jpeg", filename=filename, size=len(upload)))
            if encrypted is not None:
                content = core.image_content(text, html, filename, len(data), file={**encrypted, "url": mxc})
            else:
                content = core.image_content(text, html, filename, len(data), url=mxc)
            event_id = await self._send(room_id, content)
        except Exception as exc:
            logger.warning("camera-alerts: image post failed: %s", exc)
            return None
        return (event_id, content) if event_id else None

    async def post_text(self, room_id: str, text: str, html: str) -> Optional[tuple[str, dict]]:
        content = core.text_content(text, html)
        try:
            event_id = await self._send(room_id, content)
        except Exception as exc:
            logger.warning("camera-alerts: text post failed: %s", exc)
            return None
        return (event_id, content) if event_id else None

    async def edit(self, room_id: str, event_id: str, original: Mapping[str, Any], text: str,
                   html: str) -> bool:
        try:
            return await self._send(room_id, core.replacement(original, event_id, text, html)) is not None
        except Exception as exc:
            logger.warning("camera-alerts: edit failed: %s", exc)
            return False


_poster: Optional[AdapterPoster] = None
_task: Optional[asyncio.Task] = None


def _reset() -> None:
    """Forget the service (tests)."""
    global _poster, _task
    if _task is not None and not _task.done():
        _task.cancel()
    _poster = _task = None


def _hermes_home() -> Path:
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home())


def _room_id(adapter: Any, env: Mapping[str, str]) -> str:
    value = env.get("CAMERA_ALERTS_MATRIX_ROOM", "").strip()
    if value:
        return value
    home = getattr(getattr(adapter, "config", None), "home_channel", None)
    return str(getattr(home, "chat_id", "") or "")


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    try:
        return float(env.get(name, "") or default)
    except ValueError:
        logger.warning("camera-alerts: %s is not a number; using %s", name, default)
        return default


def wire(client: Any, adapter: Any) -> None:
    """The platform handler factory for Matrix. It never raises."""
    try:
        _wire(adapter, os.environ)
    except Exception as exc:
        logger.error("camera-alerts: not started: %s", exc, exc_info=True)


def _wire(adapter: Any, env: Mapping[str, str]) -> None:
    global _poster, _task
    if _poster is not None:
        _poster.adapter = adapter  # a reconnect builds a new adapter client
        return
    queue_dir = env.get(QUEUE_ENV, "").strip()
    if not queue_dir:
        logger.info("camera-alerts: off; %s is not set", QUEUE_ENV)
        return
    if not Path(queue_dir).is_dir():
        logger.error("camera-alerts: not started; no queue directory %s", queue_dir)
        return
    room_id = _room_id(adapter, env)
    if not room_id:
        logger.error("camera-alerts: not started; no Matrix room (CAMERA_ALERTS_MATRIX_ROOM or the home channel)")
        return
    snapshot_url = env.get("CAMERA_ALERTS_SNAPSHOT_URL", "").strip()
    if snapshot_url:
        fetcher = SnapshotFetcher(snapshot_url, env.get("CAMERA_ALERTS_SNAPSHOT_HOST", "").strip(),
                                  env.get("CAMERA_ALERTS_NETRC", "/run/frigate-snapshots/netrc").strip())
        fetch = fetcher.fetch
    else:
        logger.warning("camera-alerts: CAMERA_ALERTS_SNAPSHOT_URL is not set; alerts go out without a picture")

        async def fetch(_camera: str) -> Optional[bytes]:
            return None

    poster = AdapterPoster(adapter)
    service = core.CameraAlerts(
        store=AlertStore(_hermes_home() / STATE_DIR_NAME / "state.json"), poster=poster, room_id=room_id,
        fetch=fetch, summary_wait=_float(env, "CAMERA_ALERTS_SUMMARY_WAIT_SECONDS", core.SUMMARY_WAIT_SECONDS))
    reader = QueueReader(Path(queue_dir), service.handle)
    _poster = poster
    _task = asyncio.get_running_loop().create_task(reader.run())
    logger.info("camera-alerts: wired; queue %s; snapshots %s", queue_dir, "on" if snapshot_url else "off")
