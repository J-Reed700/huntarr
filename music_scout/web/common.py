"""Shared helpers for route modules: the owned-oracle cache, state/DB
context managers, and pass requests.

Request paths only read job state; the scheduler settles and finalizes jobs
and spawns every pass.
"""
from __future__ import annotations

import enum
import functools
import json
import logging
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

from music_scout.core import domain, pass_trigger
from music_scout.core.config import MusicScoutConfig
from music_scout.core.ports import LibraryOracle
from music_scout.data.library import library as library_mod
from music_scout.data.state import MusicScoutState
from music_scout.infra import http_client
from music_scout.services import system_status
from music_scout.services.jobs.manager import Jobs
from music_scout.web.context import Ctx, Response, answer

log = logging.getLogger("music_scout.webui")

ART_CLIENT = http_client.PoliteClient(
    component="music-scout-art", timeout=10.0, limiter=http_client.RateLimiter(0.0)
)


def library(cfg: MusicScoutConfig) -> LibraryOracle | None:
    return library_mod.get_cached_library(cfg)


def owned_payload(res) -> dict[str, Any]:
    return {
        "owned": True,
        "have": res.item_count,
        "expected": res.expected,
        "album_id": res.album_id,
    }


def owned_album_summary(cfg: MusicScoutConfig, album_id: int) -> dict[str, Any] | None:
    """Compact library metadata + art fields for an imported album, or None if unavailable."""
    return system_status.owned_album_summary(cfg, album_id)


def _extract_rgid(row: dict[str, Any]) -> str | None:
    rgid = row.get("rgid")
    if rgid:
        return str(rgid)
    key = str(row.get("key") or row.get("spotify_album_id") or "")
    return domain.extract_rgid_from_key(key)


def annotate_owned(
    cfg: MusicScoutConfig,
    results: list[dict[str, Any]],
    count_key: str = "tracks",
) -> list[dict[str, Any]]:
    lib = library(cfg)
    if lib is None:
        return results
    memo: dict[tuple[str | None, str, str, int | None], Any] = {}
    for r in results:
        expected = r.get(count_key) or None
        rgid = _extract_rgid(r)
        artist = r.get("artist", "")
        album = r.get("album", "")
        mkey = (rgid, artist, album, expected)
        if mkey not in memo:
            memo[mkey] = lib.lookup_owned(
                artist,
                album,
                rgid=rgid,
                expected_tracks=expected,
                min_coverage=cfg.owned_coverage,
            )
        res = memo[mkey]
        r["owned"] = res.owned
        r["have"] = res.item_count
        r["expected"] = res.expected
        r["album_id"] = res.album_id
    return results


@contextmanager
def state(cfg: MusicScoutConfig):
    st = MusicScoutState(cfg.state_db)
    try:
        yield st
    finally:
        st.close()


def jobs(cfg: MusicScoutConfig) -> Jobs:
    """A read-and-launch view of the jobs table (never reconciles)."""
    return Jobs(cfg)


def request_pass(cfg: MusicScoutConfig) -> bool:
    """Ask the scheduler for a pass: it starts one promptly, or right after
    the one in flight. Requests coalesce; False if it could not be recorded.
    Routes ask through ``PassAsker``, so that their responses say so."""
    return pass_trigger.request(cfg.state_dir)


class PassRequest(enum.StrEnum):
    """What a route did about a pass: its responses' ``pass_request``.

    The field is absent from a response the route did not make: one the
    server sends when the route never ran (an auth or CSRF rejection, a bad
    body), or its 500 when the route crashed."""

    QUEUED = "queued"          # it asked for one, and the request is recorded
    FAILED = "failed"          # it asked for one, and the request could not be recorded
    NOT_NEEDED = "not_needed"  # it did not ask: nothing changed that a pass acts on
    STARTED = "started"        # it ran a pass itself, as the job in this response


class PassAsker:
    """Asks for a pass on behalf of one request to a route, and keeps what
    came of it for that request's response."""

    def __init__(self, cfg: MusicScoutConfig) -> None:
        self._cfg = cfg
        self.outcome = PassRequest.NOT_NEEDED

    def __call__(self) -> PassRequest:
        self.outcome = PassRequest.QUEUED if request_pass(self._cfg) else PassRequest.FAILED
        return self.outcome

    def started(self) -> PassRequest:
        """The route ran a pass itself, as a job, so it asks for none."""
        self.outcome = PassRequest.STARTED
        return self.outcome


def reports_pass_request(route: Callable[[Ctx, PassAsker], Response]) -> Callable[[Ctx], Response]:
    """Decorate a route that may ask for a pass. The route is handed a
    ``PassAsker``, and every response it returns, errors, early returns and
    service refusals included, gets a ``pass_request`` field with the asker's
    outcome. The field is added to the response the route built, so no return
    in the route can leave it out; each must be a JSON object, or it is refused."""

    @functools.wraps(route)
    def handler(ctx: Ctx) -> Response:
        ask_for_pass = PassAsker(ctx.cfg)
        resp = answer(lambda c: route(c, ask_for_pass), ctx)
        payload = _json_object(resp)
        if payload is None:
            raise TypeError(
                f"{route.__qualname__}: reports_pass_request needs a JSON object response")
        payload["pass_request"] = ask_for_pass.outcome
        return Ctx.json(resp.code, payload, resp.headers)

    return handler


def _json_object(resp: object) -> dict[str, Any] | None:
    """The body of a whole (not streamed) JSON response, if it is an object."""
    if (not isinstance(resp, Response) or resp.stream is not None
            or resp.ctype.partition(";")[0].strip() != "application/json"):
        return None
    try:
        payload = json.loads(resp.body)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None
