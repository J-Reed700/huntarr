"""Domain refusal and upstream error -> HTTP response translation (Layer 5)."""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from music_scout.clients.mb import MBUnavailable
from music_scout.clients.slskd_client import SlskdError
from music_scout.clients.ytmusic.errors import YtMusicError
from music_scout.core.refusal import Refusal, Refused
from music_scout.infra.dockerctl import DockerError
from music_scout.web.http_streaming import Response

log = logging.getLogger("music_scout.webui")

# The one place a service refusal's kind becomes an HTTP status.
_REFUSAL_STATUS = {
    Refusal.INVALID: 400,
    Refusal.UNAUTHENTICATED: 401,
    Refusal.DENIED: 403,
    Refusal.NOT_FOUND: 404,
    Refusal.CONFLICT: 409,
    Refusal.TOO_LARGE: 413,
    Refusal.OVER_QUOTA: 429,
    Refusal.UNSUPPORTED: 501,
    Refusal.UPSTREAM_FAILED: 502,
    Refusal.UNAVAILABLE: 503,
    Refusal.NO_SPACE: 507,
}


def refusal_status(kind: Refusal) -> int:
    """The HTTP status that answers a refusal of *kind*."""
    return _REFUSAL_STATUS[kind]


def _json_default(o: Any) -> str:
    if isinstance(o, (bytes, bytearray)):
        return o.decode("utf-8", "replace")
    if isinstance(o, Path):
        return str(o)
    return str(o)


def _json_response(code: int, obj: Any) -> Response:
    return Response(
        code,
        json.dumps(obj, default=_json_default).encode("utf-8"),
        "application/json",
    )


def _musicbrainz_busy(exc: Exception) -> Response:
    log.info("musicbrainz deferred: %s", exc)
    return _json_response(503, {"error": "MusicBrainz is busy", "retry": True})


# The one place an upstream client's failure becomes an HTTP response, for a route
# that cannot go on without the client and so lets its error escape.
_UPSTREAM_FAILURE: dict[type[Exception], Callable[[Exception], Response]] = {
    MBUnavailable: _musicbrainz_busy,
    SlskdError: lambda exc: _json_response(502, {"error": f"slskd: {exc}"}),
    YtMusicError: lambda exc: _json_response(502, {"error": str(exc)}),
    DockerError: lambda exc: _json_response(502, {"error": str(exc)}),
}
_UPSTREAM_ERRORS = tuple(_UPSTREAM_FAILURE)


def answer(route: Callable[[Any], Response], ctx: Any) -> Response:
    """What *route* answers *ctx*. A service refusal it lets escape (routes
    leave them to this) is answered with its kind's status, its message as
    the error and its detail beside it; an upstream client's failure, with
    that client's status and message (``_UPSTREAM_FAILURE``)."""
    try:
        return route(ctx)
    except Refused as exc:
        return _json_response(refusal_status(exc.kind), {"error": str(exc), **exc.detail})
    except _UPSTREAM_ERRORS as exc:
        kind = next(k for k in _UPSTREAM_FAILURE if isinstance(exc, k))
        return _UPSTREAM_FAILURE[kind](exc)


__all__ = ["_UPSTREAM_FAILURE", "answer", "refusal_status"]
