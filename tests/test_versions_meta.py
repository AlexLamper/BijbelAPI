"""
Vertalingsmetadata: de site toont alleen vertalingen met lang == "nl", dus de
taalcode moet genormaliseerd zijn, ook als het databestand "Dutch" o.i.d. zegt.

Run from the repo root:  python -m unittest tests.test_versions_meta -v
"""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("SKIP_PRIVATE_DATA_SYNC", "1")


class VersionsMeta(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main

        cls.main = main

    def test_sv_meta_is_fixed_regardless_of_source(self):
        raw = {"name": "Staten Vertaling", "shortname": "Stve", "lang": "Dutch",
               "lang_short": "nl", "year": "", "description": "<html>...</html>"}
        meta = self.main._normalize_translation_meta("sv", raw)
        self.assertEqual(meta["lang"], "nl")
        self.assertEqual(meta["name"], "Statenvertaling")
        self.assertEqual(meta["shortname"], "sv")
        self.assertEqual(meta["year"], 1637)
        self.assertNotIn("<", meta["description"])

    def test_language_names_become_codes(self):
        norm = self.main._normalize_translation_meta
        self.assertEqual(norm("x", {"lang": "Dutch"})["lang"], "nl")
        self.assertEqual(norm("x", {"lang": "nld"})["lang"], "nl")
        self.assertEqual(norm("x", {"lang": "English", "lang_short": "en"})["lang"], "en")
        self.assertEqual(norm("x", {"lang": "de"})["lang"], "de")

    def test_sv_listed_as_dutch_when_loaded(self):
        if "sv" not in self.main.all_versions:
            self.skipTest("sv-data niet lokaal aanwezig")
        from fastapi.testclient import TestClient

        rows = TestClient(self.main.app).get("/api/versions").json()
        sv = next(r for r in rows if r["key"] == "sv")
        self.assertEqual(sv["lang"], "nl")
        self.assertEqual(sv["name"], "Statenvertaling")


if __name__ == "__main__":
    unittest.main()
