"""Artist matching shared by every acquisition source (slskd, Prowlarr,
YouTube Music), so one rule decides whether a candidate is the wanted artist."""
from __future__ import annotations

import itertools

from huntarr import domain


def artist_matches(want_artist: str, candidate: str) -> bool:
    """True when every match token of the wanted artist appears as a whole
    token in *candidate* (an artist name, release title or folder path).

    ``norm_artist`` drops a "feat." tail and a leading "the", so "The Beatles"
    matches "Beatles" and a featured artist on either side is ignored; a
    dotted initialism ("R.E.M.") matches its joined form ("REM"). A shared
    word is not enough ("Red Hot Chili Peppers" is not "Simply Red"), and
    substrings never match ("Air" is not "Fairground Attraction"). A name
    that is only an article ("The The") must appear whole, since nearly every
    band name contains "the". Fails closed on empty input."""
    wanted = domain.norm_artist(want_artist)
    hay = domain.normalize(candidate)
    if wanted == "the":
        # The name without its "feat." tail is "the" or "the the": the
        # leading run of "the" words (a feat. tail starts with "feat"/"ft").
        name = " ".join(itertools.takewhile("the".__eq__, domain.normalize(want_artist).split()))
        return f" {name} " in f" {hay} "
    return domain.tokens_match_path(domain.extract_match_tokens(wanted), hay, require_all=True)
