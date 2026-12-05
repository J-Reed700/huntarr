"""Artist matching shared by every acquisition source (slskd, Prowlarr,
YouTube Music), so one rule decides whether a candidate is the wanted artist."""
from __future__ import annotations

from huntarr import domain


def artist_matches(want_artist: str, candidate: str) -> bool:
    """True when every match token of the wanted artist appears as a whole
    token in *candidate* (an artist name, release title or folder path).

    ``norm_artist`` drops a "feat." tail and a leading "the", so "The Beatles"
    matches "Beatles" and a featured artist on either side is ignored; a
    dotted initialism ("R.E.M.") matches its joined form ("REM"). A shared
    word is not enough ("Red Hot Chili Peppers" is not "Simply Red"), and
    substrings never match ("Air" is not "Fairground Attraction"). Fails
    closed on empty input."""
    tokens = domain.extract_match_tokens(domain.norm_artist(want_artist))
    return domain.tokens_match_path(tokens, domain.normalize(candidate), require_all=True)
