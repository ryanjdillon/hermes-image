"""Pull a camera's latest.jpg through the read-only snapshot route.

The route is ``frigate-snapshots`` on the k3s edge gateway: GET only, a few
paths only, Basic auth with a credential that fetches stills and nothing else.
This is the same route and the same netrc as the camera-snapshot skill. There
is no path to Frigate's port 5000.

The request follows no redirect and uses no proxy, so the credential goes
only to the gateway.
"""

from __future__ import annotations

import asyncio
import logging
import netrc
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64encode
from typing import Any, Optional

from .core import CAMERAS

logger = logging.getLogger("camera_alerts")

MAX_BYTES = 8 * 1024 * 1024
TIMEOUT_SECONDS = 10
JPEG_MAGIC = b"\xff\xd8"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


class SnapshotFetcher:
    def __init__(self, base_url: str, host: str, netrc_path: str, *, opener: Any = None,
                 timeout: float = TIMEOUT_SECONDS):
        self.base_url = base_url.rstrip("/")
        self.host = host
        self.netrc_path = netrc_path
        self.opener = opener or _opener()
        self.timeout = timeout

    def _authorization(self) -> Optional[str]:
        """Read the netrc at each pull, so a rotated secret works without a
        restart. The entry of the URL host, else of the Host header name."""
        try:
            entries = netrc.netrc(self.netrc_path)
        except (OSError, netrc.NetrcParseError) as exc:
            logger.warning("camera-alerts: cannot read the snapshot netrc: %s", type(exc).__name__)
            return None
        for name in (urllib.parse.urlsplit(self.base_url).hostname or "", self.host):
            found = entries.authenticators(name) if name else None
            if found:
                login, _, password = found
                return "Basic " + b64encode(f"{login}:{password or ''}".encode()).decode()
        logger.warning("camera-alerts: the snapshot netrc has no entry for the gateway")
        return None

    def fetch_sync(self, camera: str) -> Optional[bytes]:
        if camera not in CAMERAS:
            return None
        authorization = self._authorization()
        if authorization is None:
            return None
        request = urllib.request.Request(f"{self.base_url}/api/{camera}/latest.jpg?h=720", method="GET")
        if self.host:
            request.add_header("Host", self.host)
        request.add_header("Authorization", authorization)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                data = response.read(MAX_BYTES + 1)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            # The text of an HTTPError can carry the URL; the class and the
            # code are enough.
            logger.warning("camera-alerts: snapshot of %s failed: %s %s", camera, type(exc).__name__,
                           getattr(exc, "code", ""))
            return None
        if len(data) > MAX_BYTES or not data.startswith(JPEG_MAGIC):
            logger.warning("camera-alerts: snapshot of %s is not a JPEG of at most %d bytes", camera, MAX_BYTES)
            return None
        return data

    async def fetch(self, camera: str) -> Optional[bytes]:
        return await asyncio.to_thread(self.fetch_sync, camera)
