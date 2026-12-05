"""The studio hands its show to every backend task as PODCLI_SHOW, so the value
meaning "no show" must never be a show's own slug."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from config.paths import NO_SHOW, _resolve_show  # noqa: E402
from services.shows import slug_for  # noqa: E402


class ShowSelectionTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        (self.home / "active-show").write_text("none")

    def test_a_show_named_none_resolves_to_its_own_folder(self):
        with mock.patch.dict(os.environ, {"PODCLI_SHOW": "none"}):
            self.assertEqual(_resolve_show(self.home), self.home / "shows" / "none")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PODCLI_SHOW", None)
            self.assertEqual(_resolve_show(self.home), self.home / "shows" / "none")

    def test_no_show_sentinel_ignores_the_marker(self):
        with mock.patch.dict(os.environ, {"PODCLI_SHOW": NO_SHOW}):
            self.assertIsNone(_resolve_show(self.home))

    def test_no_slug_can_be_the_sentinel(self):
        for name in ("None", "-", "--", " - show - ", "!!!"):
            self.assertFalse(slug_for(name).startswith(NO_SHOW), name)


if __name__ == "__main__":
    unittest.main()
