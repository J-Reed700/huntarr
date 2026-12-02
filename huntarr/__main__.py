"""`python -m huntarr` → the CLI (the scheduler is `python -m huntarr.scheduler`)."""
import sys

from huntarr.cli import main

sys.exit(main())
