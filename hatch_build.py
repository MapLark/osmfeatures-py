"""Build the preview page before an sdist or wheel is packed.

``pip install -e`` does not run this. ``make setup`` and ``make test`` do.
Shipping does not need a separate step: ``python
-m build`` and ``hatch build`` call this hook, and the HTML is packed into the
sdist. Installing that sdist later does not need Node.

The image build sets ``OSMFEATURES_PREVIEW_DIST=1`` after a Node stage has
written the pages, so that install does not need npm either.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

_PAGES = ("browser.html", "app.html")


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version: str, _build_data: dict) -> None:
        if version == "editable":
            return
        preview = Path(self.root) / "src" / "osmfeatures" / "mcp" / "preview"
        html = [preview / "dist" / name for name in _PAGES]
        ready = all(path.is_file() for path in html)
        # Unpacked sdist, or the image build's Node stage.
        prebuilt = os.environ.get("OSMFEATURES_PREVIEW_DIST") == "1" and ready
        vendored = (Path(self.root) / "PKG-INFO").is_file() and ready
        if not (vendored or prebuilt):
            npm = shutil.which("npm")
            if npm is None:
                raise RuntimeError(
                    "npm is required to build the preview page for this package. "
                    "Install Node.js and run the build again."
                )
            subprocess.run([npm, "ci"], cwd=preview, check=True)
            subprocess.run([npm, "run", "build"], cwd=preview, check=True)
        missing = [path.name for path in html if not path.is_file()]
        if missing:
            raise RuntimeError("preview build did not produce " + ", ".join(missing))
