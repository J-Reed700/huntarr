"""Artist matching shared by every acquisition source (slskd, Prowlarr,
YouTube Music), so one rule decides whether a candidate is the wanted artist.

``artist_matches`` asks whether a haystack (a folder path or a release title)
names the wanted artist. ``credit_match`` asks whether a release's artist
credits (the list of names YouTube Music returns) are the wanted artist. Both
read a name the same way:

- Case, accents and punctuation are ignored. "and", "&" and "+" between words
  are one connector, so "Belle and Sebastian" is "Belle & Sebastian".
- A featured-artist tail is ignored. A leading "The" is ignored too, unless
  the name is only "The"s ("The The").
- A trailing parenthetical is an alias when it is written in another script:
  "BTS (방탄소년단)" is "BTS" or "방탄소년단". One in the same script is a
  disambiguation, not a name: "Genesis (band)" is not "The Band".

A haystack has no structure, so ``artist_matches`` also accepts each
credited name of two or more words of a collaboration want ("Tony Bennett"
for "Tony Bennett & Lady Gaga"); a one-word credited name does not count,
because it can't be told apart from one word of a band's name ("Earth" in
"Earth, Wind & Fire"). Credits keep their structure (a band is one entry, a
collaboration one entry per artist), so ``credit_match`` never splits an
entry: "Tina Turner" is not "Ike & Tina Turner".
"""
from __future__ import annotations

import re
import unicodedata
from typing import Literal

from music_scout.core import domain

_ALIAS_RE = re.compile(r"(?P<main>.*?\S)\s*[(\[](?P<alias>[^()\[\]]+)[)\]]\s*")
_CREDIT_SEP_RE = re.compile(r",|;|&|\+|\s+x\s+|\b(?:and|feat|ft|featuring)\b\.?", re.IGNORECASE)


def _read(text: str) -> str:
    """*text* (a name or a haystack) as matching reads it: connectors folded to
    "and" (``domain.fold_and``), then normalized."""
    return domain.normalize(domain.fold_and(text))


def _words(name: str) -> list[str]:
    """Normalized words of one name. An inner connector is dropped, so a
    haystack that lost one to punctuation ("Hall_&_Oates") still matches, and
    so is a leading "the" unless only "the"s would remain."""
    words = _read(name).split()
    words = [w for i, w in enumerate(words) if w != "and" or i in (0, len(words) - 1)]
    if words[:1] == ["the"] and any(w != "the" for w in words):
        words = words[1:]
    return words


def _key(name: str) -> str:
    """Identity key of one name: two names are the same name when their keys
    are equal. Its words (so "&", "and" and "+" between words are alike),
    with dotted initials joined ("R.E.M." -> "rem"). A name of symbols only
    ("!!!") is kept as written."""
    words = _words(name)
    if not words:
        return " ".join(name.casefold().split())
    if len(words) > 1 and all(len(w) == 1 for w in words):
        return "".join(words)
    return " ".join(words)


def _credited(name: str) -> list[str]:
    """The artists *name* credits when read as a collaboration, lead first
    ("A, B & C" -> A, B, C)."""
    return [part for part in _CREDIT_SEP_RE.split(name) if _key(part)]


def _scripts(text: str) -> frozenset[str]:
    """The scripts (LATIN, HANGUL, CYRILLIC...) of *text*'s letters."""
    return frozenset(unicodedata.name(c, "?").split()[0] for c in text if c.isalpha())


def _aliases(name: str) -> tuple[str, ...]:
    """The names *name* goes by: itself without its feat. tail, or both
    halves of "Main (Alias)" when they are written in different scripts.
    A parenthetical in the main name's script ("Nirvana (UK)") is a
    disambiguation, so the name is its main half alone."""
    base = domain.strip_feat(name).strip()
    alias = _ALIAS_RE.fullmatch(base)
    if not alias:
        return (base,)
    if _scripts(alias["main"]) != _scripts(alias["alias"]):
        return (alias["main"], alias["alias"])
    return (alias["main"],)


def _names(artist: str) -> list[str]:
    """The names that each identify *artist* in a haystack: its aliases and
    each credited name of two or more words."""
    out: list[str] = []
    for name in _aliases(artist):
        out.append(name)
        parts = _credited(name)
        if len(parts) > 1:
            out.extend(p for p in parts if len(_words(p)) > 1)
    return [n for n in out if _key(n)]


def artist_matches(want_artist: str, candidate: str) -> bool:
    """True when *candidate* (a folder path or release title) names the
    wanted artist: every match word of one of the want's names appears in it
    as a whole word. One shared word is not enough ("Red Hot Chili Peppers"
    is not "Simply Red"), substrings never match ("Air" is not "Fairground
    Attraction"), and a dotted initialism matches its joined form ("REM").
    A name of only "the"s must appear as written, since nearly every band
    name contains "the". Fails closed on empty input."""
    hay = _read(candidate)
    for name in _names(want_artist):
        words = _words(name)
        if set(words) == {"the"}:
            found = f" {' '.join(words)} " in f" {hay} "
        else:
            tokens = domain.extract_match_tokens(" ".join(words))
            found = domain.tokens_match_path(tokens, hay, require_all=True)
        if found:
            return True
    return False


def _identities(name: str) -> set[str]:
    """Keys that each identify one artist *name*: those of its aliases. Never
    split on "&", "," or "and", which join the words of a band's name."""
    return {key for key in map(_key, _aliases(name)) if key}


def credit_match(want_artist: str, credits: tuple[str, ...]) -> Literal["same", "collab"] | None:
    """How a release's artist *credits* (one entry per credited artist, as
    YouTube Music lists them) relate to the wanted artist:

    - ``"same"``: the release credits only the wanted artist;
    - ``"collab"``: the wanted artist is one of several credited artists, or
      the credits are the want's own collaborators ("Drake" and "Future" for
      "Drake & Future");
    - ``None``: another artist, even one whose name contains the wanted one
      ("Air Supply" for "Air", "Ike & Tina Turner" for "Tina Turner").

    *credits* is a tuple, so a type checker refuses one joined string; the
    runtime check refuses it too.
    """
    if isinstance(credits, str):
        raise TypeError("credits must be a tuple of artist names, not one string")
    wanted = _identities(want_artist)
    if len(credits) == 1 and _identities(credits[0]) & wanted:
        return "same"
    if any(_identities(credit) & wanted for credit in credits):
        return "collab"
    if len(credits) >= 2 and {_key(c) for c in credits} == {_key(p) for p in _credited(want_artist)}:
        return "collab"
    return None
