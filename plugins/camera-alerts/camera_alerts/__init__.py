"""camera-alerts: camera alerts on Matrix with a snapshot and Frigate's review summary (DIL-1219)."""

from __future__ import annotations


def register(ctx) -> None:
    from . import matrix

    ctx.register_platform_handler("matrix", matrix.wire)
