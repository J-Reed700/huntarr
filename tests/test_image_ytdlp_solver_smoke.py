"""ACQ-2: the image build fails unless yt-dlp's JavaScript challenge solver (yt-dlp-ejs) is installed."""
from __future__ import annotations

import re
import unittest

from tests.support.repo_files import read


class YtDlpSolverSmokeCheckTests(unittest.TestCase):
    def test_dockerfile_imports_yt_dlp_ejs_after_installing_requirements(self) -> None:
        runs = [
            line.strip()
            for line in re.sub(r"\\\n", " ", read("Dockerfile")).splitlines()
            if line.strip().startswith("RUN ")
        ]
        install = next((i for i, r in enumerate(runs) if "pip install" in r), None)
        smoke = next(
            (i for i, r in enumerate(runs) if re.search(r"""python3? -c ["']import yt_dlp_ejs["']""", r)),
            None,
        )
        self.assertIsNotNone(install, "the Dockerfile installs requirements with pip")
        self.assertIsNotNone(smoke, 'ACQ-2: the Dockerfile must RUN python -c "import yt_dlp_ejs"')
        self.assertGreater(smoke, install, "ACQ-2: the smoke check must run after the pip install")


if __name__ == "__main__":
    unittest.main()
