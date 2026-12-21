"""The errors every YouTube Music module raises (search, account probe, download).

Layer 3 — imports nothing from music_scout.
"""
from __future__ import annotations


class YtMusicError(RuntimeError):
    """Raised when YouTube Music search, probe, or download fails."""


class YtMusicDeferred(YtMusicError):
    """No verdict on the candidate (the pass deadline cut the download short,
    or yt-dlp could not be run): retry later without marking it tried."""


class YtMusicUnavailable(YtMusicDeferred):
    """Downloads cannot work here at all (yt-dlp missing or not executable,
    no writable drop folder): no candidate is to blame, and no other
    download would fare better until the setup is fixed."""
