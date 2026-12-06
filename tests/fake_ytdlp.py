"""Fake ``yt-dlp`` executable for hermetic ytmusic subprocess tests.

The fake is a script run by this interpreter; it never touches the network
or YouTube.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Body snippet: writes one finished track into the ``-o`` staging folder and
# prints the ``--print after_move:`` line ``download_album`` parses.
WRITE_ONE_TRACK = """
import pathlib, sys
_args = sys.argv[1:]
_out = pathlib.Path(_args[_args.index("-o") + 1]).parent
_track = _out / "01 - Track.m4a"
_track.write_bytes(b"m4a")
print(f"141\\t256\\tm4a\\t{_track}")
"""


def install_fake_ytdlp(
    bin_dir: Path, body: str, *, interpreter: str = sys.executable
) -> dict[str, str]:
    """Write an executable ``bin_dir/yt-dlp`` running *body*; return the
    environment entries that make it the only ``yt-dlp`` on ``PATH`` (a
    failing exec must never fall through to a real yt-dlp)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "yt-dlp"
    exe.write_text(f"#!{interpreter}\n{body}", encoding="utf-8")
    exe.chmod(0o755)
    return {"PATH": str(bin_dir)}
