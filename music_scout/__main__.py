"""`python -m music_scout` → the CLI (the scheduler is `python -m music_scout.scheduler`)."""
import sys

from music_scout.cli import main

sys.exit(main())
