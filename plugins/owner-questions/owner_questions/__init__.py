"""owner-questions: the owner answers Linear owner questions on Matrix with one tap (DIL-1139)."""

from __future__ import annotations


def register(ctx) -> None:
    from . import matrix

    ctx.register_platform_handler("matrix", matrix.wire)
    ctx.register_hook("pre_gateway_dispatch", matrix.pre_gateway_dispatch)
