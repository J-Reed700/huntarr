"""Artist matching shared by every acquisition source (slskd, Prowlarr,
YouTube Music), so one rule decides whether a candidate is the wanted artist.

``artist_matches`` asks whether a haystack (a folder path or a release title)
names the wanted artist. ``artist_credited`` asks whether another artist
*name* (a YouTube Music album credit) is the wanted artist. Both read a name
the same way:

- Case, accents and punctuation are ignored. "and", "&" and "+" between words
  are one connector, so "Belle and Sebastian" is "Belle & Sebastian".
- A featured-artist tail is ignored. A leading "The" is ignored too, unless
  the name is only "The"s ("The The").
- A trailing parenthetical is an alias: "BTS (방탄소년단)" is "BTS" or
  "방탄소년단".
- In a credit of several artists ("Tony Bennett & Lady Gaga"), each credited
  name of two or more words identifies the credit. A one-word credited name
  does not, because it can't be told apart from one word of a band's name
  ("Earth" in "Earth, Wind & Fire", "Nash" in "Crosby, Stills & Nash").
"""
from __future__ import annotations

import re

from huntarr import domain

_ALIAS_RE = re.compile(r"(?P<main>.*?\S)\s*[(\[](?P<alias>[^()\[\]]+)[)\]]\s*")
_CREDIT_SEP_RE = re.compile(r",|;|&|\+|\s+x\s+|\b(?:and|feat|ft|featuring)\b\.?", re.IGNORECASE)


def _words(name: str) -> list[str]:
    """Normalized words of one name. An inner "and" is dropped ("&" and "+"
    are punctuation already), and so is a leading "the" unless only "the"s
    would remain."""
    words = domain.normalize(name).split()
    words = [w for i, w in enumerate(words) if w != "and" or i in (0, len(words) - 1)]
    if words[:1] == ["the"] and any(w != "the" for w in words):
        words = words[1:]
    return words


def _key(name: str) -> str:
    """Comparison key of one name: its words, with dotted initials joined
    ("R.E.M." -> "rem"). A name of symbols only ("!!!") is kept as written."""
    words = _words(name)
    if not words:
        return " ".join(name.casefold().split())
    if len(words) > 1 and all(len(w) == 1 for w in words):
        return "".join(words)
    return " ".join(words)


def _credited(credit: str) -> list[str]:
    """The artists a credit names, lead first ("A, B & C" -> A, B, C)."""
    return [part for part in _CREDIT_SEP_RE.split(credit) if _key(part)]


def _names(artist: str) -> list[str]:
    """The names that each identify *artist*: the name without its feat.
    tail, its parenthetical alias, and each credited name of two or more
    words."""
    base = domain.strip_feat(artist).strip()
    alias = _ALIAS_RE.fullmatch(base)
    out: list[str] = []
    for name in (alias["main"], alias["alias"]) if alias else (base,):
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
    hay = domain.normalize(candidate)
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


def artist_credited(want_artist: str, credit: str) -> bool:
    """True when the artist *credit* (another artist name) is the wanted
    artist. Unlike ``artist_matches``, a credit that merely contains the
    wanted name is another artist ("Air Supply" is not "Air"). It is the
    wanted artist when:

    - a name of the want equals a name of the credit (see the module
      docstring);
    - both credit the same artists, in any order ("Drake ft. Future" and
      "Drake & Future"); or
    - the credit leads with the wanted artist ("Drake, Future" for "Drake"),
      since a want often names only the lead artist.
    """
    wanted = {_key(n) for n in _names(want_artist)}
    if wanted & {_key(n) for n in _names(credit)}:
        return True
    credited = [_key(p) for p in _credited(credit)]
    if len(credited) < 2:
        return False
    return credited[0] in wanted or set(credited) == {_key(p) for p in _credited(want_artist)}
