"""
Belijdenisgeschriften, formulieren en psalmberijming (bronnen.py and the
/api/belijdenissen and /api/psalmen endpoints).

The endpoint tests use small synthetic fixtures (placeholder text, not the real
works). The data checks at the bottom run against the real files when they are
present locally (DATA_DIR / data / private-data, synced from bijbelapi-data)
and are skipped otherwise.

Run from the repo root:  python -m unittest tests.test_bronnen -v
"""

import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("SKIP_PRIVATE_DATA_SYNC", "1")

import bronnen  # noqa: E402


def _fixture_dir() -> str:
    """A data dir with one catechism, one confession and a small psalter (placeholder text)."""
    base = tempfile.mkdtemp(prefix="bronnen-")
    os.makedirs(os.path.join(base, "belijdenissen"))
    os.makedirs(os.path.join(base, "psalmen"))
    catechism = {
        "id": "test-catechismus", "name": "Test Catechismus", "title": "Test Catechismus", "kind": "catechismus",
        "year": "1563", "author": None, "lang": "nl", "aliases": ["tc"], "section_noun": "Zondag",
        "source": {"name": "fixture", "url": "https://example.org/a", "edition": "fixture"}, "rights": "fixture",
        "verification": {"confirmed_percent_loose": 99.9},
        "sections": [
            {"id": "zondag-1", "number": 1, "label": "Zondag 1", "title": None, "blocks": [
                {"type": "qa", "number": 1, "question": "Vraag een?", "answer": "Antwoord een.", "refs": ["Rom. 1:1"]},
                {"type": "qa", "number": 2, "question": "Vraag twee?", "answer": "Antwoord twee."},
            ]},
            {"id": "zondag-2", "number": 2, "label": "Zondag 2", "title": None, "blocks": [
                {"type": "heading", "text": "Het eerste deel"},
                {"type": "qa", "number": 3, "question": "Vraag drie?", "answer": "Antwoord drie."},
            ]},
        ],
    }
    confession = {
        "id": "test-belijdenis", "name": "Test Belijdenis", "title": "Test Belijdenis", "kind": "geloofsbelijdenis",
        "year": "1561", "author": None, "lang": "nl", "aliases": ["tb"], "section_noun": "Artikel",
        "source": {"name": "fixture", "url": "https://example.org/b"}, "rights": "fixture", "verification": None,
        "sections": [
            {"id": "artikel-1", "number": 1, "label": "Artikel 1", "title": "Eerste", "blocks": [
                {"type": "paragraph", "text": "Tekst van artikel een."}]},
            {"id": "besluit", "number": None, "label": "Besluit", "title": None, "blocks": [
                {"type": "paragraph", "text": "Slot."}]},
        ],
    }
    psalter = {
        "id": "psalmen1773", "name": "Test psalter", "title": "Test psalter", "year": 1773, "lang": "nl",
        "source": {"name": "fixture", "url": "https://example.org/p", "verification": {"word_agreement_percent": 97.0}},
        "psalms": [
            {"number": n, "heading": f"De {n}. Psalm.", "verses": [
                {"verse": 1, "lines": [f"regel a{n}", f"regel b{n}"]},
                {"verse": 2, "lines": [f"regel c{n}", f"regel d{n}"], "pauze": "PAUZE."},
                {"verse": 3, "lines": [f"regel e{n}", f"regel f{n}"]},
            ]} for n in range(1, 151)
        ],
        "gezangen": [
            {"number": 1, "title": "Eerste gezang", "heading": "Eerste gezang.", "melody": "Stem Psalm 140.",
             "verses": [{"verse": 1, "lines": ["g1", "g2"]}, {"verse": 2, "lines": ["g3", "g4"]}]},
        ],
    }
    psalter["psalms"][17]["verses"].insert(0, {"verse": 0, "lines": ["voorzang"]})
    for sub, name, obj in (("belijdenissen", "test-catechismus", catechism),
                           ("belijdenissen", "test-belijdenis", confession),
                           ("psalmen", "psalmen1773", psalter)):
        with open(os.path.join(base, sub, name + ".json"), "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
    return base


class Helpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = _fixture_dir()
        cls.docs = bronnen.load_belijdenissen([os.path.join(cls.dir, "missing"), cls.dir])
        cls.psalmen = bronnen.load_psalmen([cls.dir])

    def test_loading_uses_first_dir_with_data(self):
        self.assertEqual(set(self.docs), {"test-catechismus", "test-belijdenis"})
        self.assertEqual(set(self.psalmen), {"1773"})
        self.assertEqual(bronnen.load_belijdenissen([os.path.join(self.dir, "missing")]), {})

    def test_document_aliases(self):
        self.assertEqual(bronnen.resolve_document(self.docs, "tc"), "test-catechismus")
        self.assertEqual(bronnen.resolve_document(self.docs, "Test_Catechismus"), "test-catechismus")
        self.assertIsNone(bronnen.resolve_document(self.docs, "onbekend"))

    def test_berijming_aliases(self):
        for k in ("1773", "psalmen1773", "berijming-1773", "Statenberijming"):
            self.assertEqual(bronnen.resolve_berijming(self.psalmen, k), "1773", k)
        self.assertIsNone(bronnen.resolve_berijming(self.psalmen, "2013"))

    def test_find_section_by_id_number_label(self):
        d = self.docs["test-catechismus"]
        for k in ("zondag-2", "2", "Zondag 2", "zondag 2"):
            self.assertEqual(bronnen.find_section(d, k)["id"], "zondag-2", k)
        self.assertEqual(bronnen.find_section(self.docs["test-belijdenis"], "besluit")["id"], "besluit")
        self.assertEqual(bronnen.find_section(self.docs["test-belijdenis"], "artikel-1")["number"], 1)
        self.assertIsNone(bronnen.find_section(d, "99"))

    def test_find_question(self):
        section, block = bronnen.find_question(self.docs["test-catechismus"], 3)
        self.assertEqual(section["id"], "zondag-2")
        self.assertEqual(block["answer"], "Antwoord drie.")
        self.assertIsNone(bronnen.find_question(self.docs["test-catechismus"], 4))
        self.assertFalse(bronnen.has_questions(self.docs["test-belijdenis"]))

    def test_parse_verse_list(self):
        self.assertEqual(bronnen.parse_verse_list("1,5"), [1, 5])
        self.assertEqual(bronnen.parse_verse_list("2-4, 7"), [2, 3, 4, 7])
        for bad in ("", "a", "5-2", "1-999"):
            with self.assertRaises(ValueError, msg=bad):
                bronnen.parse_verse_list(bad)


class Endpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main
        from fastapi.testclient import TestClient

        cls.main = main
        cls._saved = (main.ALL_BELIJDENISSEN, main.ALL_PSALMEN, main.BILLING_ENFORCED)
        d = _fixture_dir()
        main.ALL_BELIJDENISSEN = bronnen.load_belijdenissen([d])
        main.ALL_PSALMEN = bronnen.load_psalmen([d])
        main.BILLING_ENFORCED = False  # plans are covered in test_plans
        cls.c = TestClient(main.app)

    @classmethod
    def tearDownClass(cls):
        cls.main.ALL_BELIJDENISSEN, cls.main.ALL_PSALMEN, cls.main.BILLING_ENFORCED = cls._saved

    def test_list(self):
        rows = self.c.get("/api/belijdenissen").json()
        ids = {r["id"] for r in rows}
        self.assertEqual(ids, {"test-catechismus", "test-belijdenis"})
        cat = next(r for r in rows if r["id"] == "test-catechismus")
        self.assertEqual([s["id"] for s in cat["sections"]], ["zondag-1", "zondag-2"])
        self.assertEqual(cat["source"]["url"], "https://example.org/a")
        self.assertEqual(cat["verified_percent"], 99.9)

    def test_document_and_alias(self):
        r = self.c.get("/api/belijdenissen/tc")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["id"], "test-catechismus")
        self.assertEqual(len(r.json()["sections"]), 2)
        r = self.c.get("/api/belijdenissen/bestaat-niet")
        self.assertEqual(r.status_code, 404)
        self.assertIn("test-catechismus", r.json()["message"])

    def test_section(self):
        body = self.c.get("/api/belijdenissen/tc/2").json()
        self.assertEqual(body["id"], "test-catechismus")
        self.assertEqual(body["section"]["id"], "zondag-2")
        self.assertEqual(body["section"]["blocks"][0], {"type": "heading", "text": "Het eerste deel"})
        self.assertEqual(self.c.get("/api/belijdenissen/tb/artikel-1").json()["section"]["title"], "Eerste")
        self.assertEqual(self.c.get("/api/belijdenissen/tc/zondag-9").status_code, 404)

    def test_question(self):
        body = self.c.get("/api/belijdenissen/test-catechismus/vraag/1").json()
        self.assertEqual(body["question"], "Vraag een?")
        self.assertEqual(body["refs"], ["Rom. 1:1"])
        self.assertEqual(body["section"]["label"], "Zondag 1")
        self.assertEqual(self.c.get("/api/belijdenissen/tc/vraag/99").status_code, 404)
        self.assertEqual(self.c.get("/api/belijdenissen/tb/vraag/1").status_code, 404)
        self.assertEqual(self.c.get("/api/belijdenissen/tc/vraag/0").status_code, 422)

    def test_psalm_list_and_overview(self):
        rows = self.c.get("/api/psalmen").json()
        self.assertEqual(rows[0]["id"], "1773")
        self.assertEqual(rows[0]["psalm_count"], 150)
        overview = self.c.get("/api/psalmen/psalmen1773").json()
        self.assertEqual(len(overview["psalms"]), 150)
        self.assertEqual(overview["psalms"][17]["verse_count"], 3)  # voorzang (0) not counted
        self.assertEqual(overview["gezangen"][0]["melody"], "Stem Psalm 140.")

    def test_psalm(self):
        body = self.c.get("/api/psalmen/1773/23").json()
        self.assertEqual(body["psalm"], 23)
        self.assertEqual(body["verse_count"], 3)
        self.assertEqual(body["verses"][0]["lines"], ["regel a23", "regel b23"])
        self.assertEqual(body["verses"][0]["text"], "regel a23\nregel b23")
        self.assertEqual(body["verses"][1]["pauze"], "PAUZE.")
        sel = self.c.get("/api/psalmen/1773/23?verzen=1,3").json()
        self.assertEqual([v["verse"] for v in sel["verses"]], [1, 3])
        self.assertEqual(self.c.get("/api/psalmen/1773/23?verzen=x").status_code, 422)
        self.assertEqual(self.c.get("/api/psalmen/1773/151").status_code, 422)
        self.assertEqual(self.c.get("/api/psalmen/2013/23").status_code, 404)

    def test_psalm_verse(self):
        body = self.c.get("/api/psalmen/1773/42/2").json()
        self.assertEqual([v["verse"] for v in body["verses"]], [2])
        voorzang = self.c.get("/api/psalmen/1773/18/0").json()["verses"][0]
        self.assertEqual(voorzang["label"], "voorzang")
        self.assertEqual(self.c.get("/api/psalmen/1773/42/9").status_code, 404)

    def test_gezang(self):
        body = self.c.get("/api/psalmen/1773/gezangen/1").json()
        self.assertEqual(body["gezang"], 1)
        self.assertEqual(body["title"], "Eerste gezang")
        self.assertEqual(len(body["verses"]), 2)
        self.assertEqual(self.c.get("/api/psalmen/1773/gezangen/1/2").json()["verses"][0]["lines"], ["g3", "g4"])
        self.assertEqual(self.c.get("/api/psalmen/1773/gezangen/2").status_code, 404)
        self.assertEqual(self.c.get("/api/psalmen/1773/gezangen/1/5").status_code, 404)

    def test_quota_path_groups_dynamic_urls(self):
        qp = self.main._quota_path
        self.assertEqual(qp("/api/psalmen/1773/23"), qp("/api/psalmen/1773/42/1"))
        self.assertEqual(qp("/api/belijdenissen/hc/vraag/1"), qp("/api/belijdenissen/ngb/37"))
        self.assertEqual(qp("/api/parse/reference/Joh%203:16"), "/api/parse/reference")
        self.assertEqual(qp("/api/verse"), "/api/verse")

    def test_documented_in_openapi(self):
        paths = self.c.get("/openapi.json").json()["paths"]
        for p in ("/api/belijdenissen", "/api/belijdenissen/{id}", "/api/belijdenissen/{id}/{onderdeel}",
                  "/api/belijdenissen/{id}/vraag/{nummer}", "/api/psalmen", "/api/psalmen/{berijming}",
                  "/api/psalmen/{berijming}/{psalm}", "/api/psalmen/{berijming}/{psalm}/{vers}",
                  "/api/psalmen/{berijming}/gezangen/{nummer}", "/api/psalmen/{berijming}/gezangen/{nummer}/{vers}"):
            self.assertIn(p, paths)
            self.assertTrue(paths[p]["get"].get("description"), p)


def _real(kind):
    import main

    return main.ALL_BELIJDENISSEN if kind == "b" else main.ALL_PSALMEN


class RealData(unittest.TestCase):
    """Invariants of the shipped texts; skipped when the data repo is not synced locally."""

    def _doc(self, doc_id):
        docs = _real("b")
        if doc_id not in docs:
            self.skipTest("belijdenissen-data niet lokaal aanwezig")
        return docs[doc_id]

    def test_every_document_has_provenance_and_verification(self):
        docs = _real("b")
        if not docs:
            self.skipTest("belijdenissen-data niet lokaal aanwezig")
        for d in docs.values():
            self.assertTrue(d["source"].get("url"), d["id"])
            self.assertTrue(d["source"].get("edition"), d["id"])
            self.assertTrue(d.get("rights"), d["id"])
            self.assertGreaterEqual(d["verification"]["confirmed_percent_loose"], 99.0, d["id"])
            for s in d["sections"]:
                for b in s["blocks"]:
                    self.assertIn(b["type"], ("heading", "paragraph", "qa"))
                    for k in ("text", "question", "answer"):
                        if k in b:
                            self.assertTrue(b[k].strip())
                            self.assertNotIn("<", b[k])

    def test_heidelberg_52_sundays_129_questions(self):
        d = self._doc("heidelbergse-catechismus")
        self.assertEqual([s["number"] for s in d["sections"]], list(range(1, 53)))
        numbers = [b["number"] for s in d["sections"] for b in s["blocks"] if b["type"] == "qa"]
        self.assertEqual(numbers, list(range(1, 130)))

    def test_ngb_37_articles(self):
        d = self._doc("nederlandse-geloofsbelijdenis")
        self.assertEqual([s["number"] for s in d["sections"]], list(range(1, 38)))

    def test_dordt_five_chapters_with_rejections(self):
        d = self._doc("dordtse-leerregels")
        self.assertEqual([s["id"] for s in d["sections"]], ["hoofdstuk-1", "hoofdstuk-2", "hoofdstuk-3-4", "hoofdstuk-5", "besluit"])
        for s in d["sections"][:4]:
            headings = [b.get("text", "") for b in s["blocks"] if b["type"] == "heading"]
            self.assertTrue(any(h.startswith("Verwerping der dwalingen") for h in headings), s["id"])

    def test_creeds(self):
        self.assertEqual(len(self._doc("apostolische-geloofsbelijdenis")["sections"][0]["blocks"]), 12)
        self.assertEqual(len(self._doc("geloofsbelijdenis-van-athanasius")["sections"][0]["blocks"]), 44)
        self._doc("geloofsbelijdenis-van-nicea")

    def test_psalter_1773(self):
        ps = _real("p")
        if "1773" not in ps:
            self.skipTest("psalmen-data niet lokaal aanwezig")
        d = ps["1773"]
        self.assertEqual([p["number"] for p in d["psalms"]], list(range(1, 151)))
        self.assertEqual(len(d["gezangen"]), 12)
        counts = {p["number"]: len([v for v in p["verses"] if v["verse"] != 0]) for p in d["psalms"]}
        self.assertEqual(sum(counts.values()), 1431)
        self.assertEqual((counts[117], counts[119], counts[136]), (1, 88, 26))
        self.assertEqual(d["psalms"][17]["verses"][0]["verse"], 0)  # Ps. 18 voorzang
        for item in d["psalms"] + d["gezangen"]:
            nums = [v["verse"] for v in item["verses"]]
            self.assertEqual(nums, sorted(nums))
            for v in item["verses"]:
                self.assertTrue(v["lines"])
                for line in v["lines"]:
                    self.assertTrue(line.strip())
                    self.assertNotRegex(line, r"PAUZE|<|\w-\x00")
        ver = d["source"]["verification"]
        self.assertEqual(ver["verse_count_mismatches"], [])
        self.assertEqual(ver["line_count_mismatches"], [])


if __name__ == "__main__":
    unittest.main()
