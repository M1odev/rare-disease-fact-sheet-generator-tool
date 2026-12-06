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
            patch.object(tool, "DISEASE_DB_PATH", self.directory / "disease.sqlite"),
        ]
        for item in self.patches:
            item.start()
        self.sources = [{"title": "Clinical overview", "url": "https://example.org/overview", "excerpt": "Source-backed passage."}]
        connection = __import__("sqlite3").connect(self.directory / "disease.sqlite")
        connection.executescript("""
            CREATE TABLE disease(disease_id TEXT PRIMARY KEY, name TEXT, inheritance TEXT, genes TEXT, gard_url TEXT);
            CREATE TABLE disease_synonym(disease_id TEXT, synonym TEXT, source TEXT);
            CREATE TABLE disease_gene(disease_id TEXT, gene_symbol TEXT, gene_name TEXT, association TEXT, status TEXT, hgnc TEXT, omim_gene TEXT);
            INSERT INTO disease VALUES('ORPHA:337','Fibrodysplasia ossificans progressiva','Autosomal dominant','ACVR1','https://example.org/fop');
            INSERT INTO disease_synonym VALUES('ORPHA:337','FOP','test');
            INSERT INTO disease_gene VALUES('ORPHA:337','ACVR1','activin A receptor type 1','causal','established','HGNC:171','102576');
        """)
        connection.commit()
        connection.close()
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
        self.assertEqual("Fibrodysplasia ossificans progressiva", cached["disease_name"])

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

    def test_sqlite_synonym_supplies_canonical_context_without_rag_sources(self):
        result = tool.generate("FOP", None, self.content)
        self.assertEqual(result["disease_name"], "Fibrodysplasia ossificans progressiva")
        self.assertEqual(result["database_context"]["disease_id"], "ORPHA:337")
        self.assertIn("ACVR1", result["database_context"]["genes"][0]["gene_symbol"])
        self.assertTrue(any(source["url"] == "https://example.org/fop" for source in result["sources"]))
        cached = tool.generate("Fibrodysplasia ossificans progressiva", [], None)
        self.assertTrue(cached["cache_hit"])
        self.assertEqual(result["version_id"], cached["version_id"])

    def test_sqlite_record_is_passed_to_the_drafter(self):
        with patch.object(tool, "call_model", return_value=self.content) as drafter:
            result = tool.generate("FOP", None, None)
        context = drafter.call_args[0][3]
        self.assertEqual(context["disease_id"], "ORPHA:337")
        self.assertEqual(context["record"]["inheritance"], "Autosomal dominant")
        self.assertEqual(result["database_context"]["disease_id"], "ORPHA:337")

    def test_unmatched_disease_requires_rag_sources(self):
        with self.assertRaises(ValueError):
            tool.generate("Not In Database", None, self.content)


if __name__ == "__main__":
    unittest.main()

