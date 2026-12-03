import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import factsheet_tool as tool


class FactSheetToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.patches = [
            patch.object(tool, "SHEET_DIR", self.directory),
            patch.object(tool, "DB_PATH", self.directory / "index.sqlite3"),
        ]
        for item in self.patches:
            item.start()
        self.sources = [{"title": "Clinical overview", "url": "https://example.org/overview", "excerpt": "Source-backed passage."}]
        self.content = {
            "At a glance": "A source-supported overview for a general audience.",
            "Common features": "The supplied source describes several common features.",
            "Diagnosis": "The supplied source describes clinical evaluation and testing.",
            "Care and support": "The supplied source describes coordinated supportive care.",
        }

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_generation_creates_two_page_pdf_and_cache_hit(self):
        first = tool.generate("Example Disease", self.sources, self.content)
        self.assertFalse(first["cache_hit"])
        self.assertTrue((self.directory / first["pdf_name"]).is_file())
        cached = tool.generate("Example Disease", [], None)
        self.assertTrue(cached["cache_hit"])
        self.assertEqual(first["version_id"], cached["version_id"])
        self.assertFalse(cached["human_reviewed"])

    def test_regeneration_creates_new_unreviewed_version(self):
        first = tool.generate("Example Disease", self.sources, self.content)
        second = tool.generate("Example Disease", self.sources, self.content, force=True)
        self.assertEqual(second["version"], first["version"] + 1)
        self.assertFalse(second["human_reviewed"])

    def test_alias_resolves_to_existing_canonical_sheet(self):
        first = tool.generate("Fibrodysplasia Ossificans Progressiva", self.sources, self.content, aliases=["FOP"])
        cached = tool.generate("FOP", [], None)
        self.assertTrue(cached["cache_hit"])
        self.assertEqual(first["version_id"], cached["version_id"])
        self.assertEqual("Fibrodysplasia Ossificans Progressiva", cached["disease_name"])

    def test_alias_input_must_be_a_bounded_list(self):
        with self.assertRaises(ValueError):
            tool.generate("Example Disease", self.sources, self.content, aliases="FOP")

    def test_review_requires_name_and_can_be_revoked(self):
        first = tool.generate("Example Disease", self.sources, self.content)
        with self.assertRaises(ValueError):
            tool.mark_reviewed(first["slug"], first["version_id"], True, "")
        approved = tool.mark_reviewed(first["slug"], first["version_id"], True, "Reviewer")
        self.assertTrue(approved["human_reviewed"])
        revoked = tool.mark_reviewed(first["slug"], first["version_id"], False)
        self.assertFalse(revoked["human_reviewed"])

    def test_missing_source_excerpt_is_rejected(self):
        with self.assertRaises(ValueError):
            tool.normalize_sources([{"title": "Source"}])


if __name__ == "__main__":
    unittest.main()

