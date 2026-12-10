"""
Christian source texts printed with / around the Statenvertaling:
confessions, catechisms, liturgical forms and prayers (data/belijdenissen/)
and the metrical psalms (data/psalmen/).

Only public-domain texts. Every data file carries its provenance (source,
edition, rights) and a verification block; see bijbelapi-data/scripts/.

Layout (inside DATA_DIR, synced from the bijbelapi-data repo):
  belijdenissen/<id>.json   {"id", "name", "title", "kind", "year", "author",
                             "aliases", "section_noun", "source", "rights",
                             "verification", "sections": [{"id", "number",
                             "label", "title", "blocks": [...]}]}
  psalmen/<id>.json         {"id", "name", "year", "source", "psalms": [...],
                             "gezangen": [...]}; a psalm/gezang is {"number",
                             "heading", "melody"?, "verses": [{"verse",
                             "lines", "pauze"?}]}
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Iterable, Optional

# Short names for berijmingen: /api/psalmen/1773/...
PSALM_ALIASES = {
    "psalmen1773": "1773",
    "berijming-1773": "1773",
    "1773": "1773",
    "staatsberijming": "1773",
    "statenberijming": "1773",
}
PSALM_FILE_TO_KEY = {"psalmen1773": "1773"}


def _load_json_dir(dirs: Iterable[str], sub: str) -> tuple[dict[str, dict], Optional[str]]:
    for base in dirs:
        folder = os.path.join(base, sub)
        if not os.path.isdir(folder):
            continue
        out: dict[str, dict] = {}
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".json"):
                continue
            path = os.path.join(folder, name)
            try:
                with open(path, encoding="utf-8") as f:
                    out[name[:-5]] = json.load(f)
            except Exception as e:  # pragma: no cover - corrupt file
                logging.warning(f"Kan {path} niet laden: {e}")
        if out:
            logging.info(f"{len(out)} bestand(en) geladen uit {folder}")
            return out, folder
    return {}, None


def load_belijdenissen(dirs: Iterable[str]) -> dict[str, dict]:
    docs, _ = _load_json_dir(dirs, "belijdenissen")
    return {d.get("id", k): d for k, d in docs.items()}


def load_psalmen(dirs: Iterable[str]) -> dict[str, dict]:
    files, _ = _load_json_dir(dirs, "psalmen")
    return {PSALM_FILE_TO_KEY.get(k, k): d for k, d in files.items()}


# ---------------------------------------------------------------- lookups

def _slug(s: str) -> str:
    s = s.strip().lower().replace("_", "-").replace(" ", "-")
    return re.sub(r"-+", "-", s)


def resolve_document(docs: dict[str, dict], key: str) -> Optional[str]:
    k = _slug(key)
    if k in docs:
        return k
    for doc_id, d in docs.items():
        if k in (d.get("aliases") or []):
            return doc_id
    return None


def resolve_berijming(psalmen: dict[str, dict], key: str) -> Optional[str]:
    k = _slug(key)
    k = PSALM_ALIASES.get(k, k)
    return k if k in psalmen else None


def document_summary(d: dict) -> dict:
    src = d.get("source") or {}
    ver = d.get("verification") or {}
    return {
        "id": d.get("id"),
        "name": d.get("name"),
        "title": d.get("title"),
        "kind": d.get("kind"),
        "year": d.get("year"),
        "author": d.get("author"),
        "aliases": d.get("aliases") or [],
        "section_noun": d.get("section_noun"),
        "sections": [{"id": s.get("id"), "number": s.get("number"), "label": s.get("label"), "title": s.get("title")}
                     for s in d.get("sections", [])],
        "source": {"name": src.get("name"), "url": src.get("url"), "edition": src.get("edition")},
        "rights": d.get("rights"),
        "verified_percent": ver.get("confirmed_percent_loose"),
    }


def find_section(d: dict, key: str) -> Optional[dict]:
    """A section by id ("zondag-7"), number ("7") or label ("Zondag 7")."""
    k = _slug(key)
    sections = d.get("sections", [])
    for s in sections:
        if s.get("id") == k:
            return s
    if k.isdigit():
        for s in sections:
            if s.get("number") == int(k):
                return s
    for s in sections:
        if _slug(str(s.get("label") or "")) == k:
            return s
    # "artikel-7" / "zondag-7" style for documents whose ids use another noun
    m = re.fullmatch(r"[a-z]+-(\d+)", k)
    if m:
        for s in sections:
            if s.get("number") == int(m.group(1)):
                return s
    return None


def find_question(d: dict, number: int) -> Optional[tuple[dict, dict]]:
    """(section, qa block) for question `number` in a catechism."""
    for s in d.get("sections", []):
        for b in s.get("blocks", []):
            if b.get("type") == "qa" and b.get("number") == number:
                return s, b
    return None


def has_questions(d: dict) -> bool:
    return any(b.get("type") == "qa" for s in d.get("sections", []) for b in s.get("blocks", []))


def berijming_summary(key: str, d: dict) -> dict:
    src = d.get("source") or {}
    ver = src.get("verification") or {}
    return {
        "id": key,
        "name": d.get("name"),
        "title": d.get("title"),
        "year": d.get("year"),
        "description": d.get("description"),
        "psalm_count": len(d.get("psalms", [])),
        "gezangen": [{"number": g.get("number"), "title": g.get("title")} for g in d.get("gezangen", [])],
        "source": {"name": src.get("name"), "url": src.get("url"), "edition": src.get("edition"),
                   "license": src.get("license")},
        "verification": {k: ver.get(k) for k in ("word_agreement_percent", "psalms_words_confirmed_by_scans_percent",
                                                 "gezangen_words_confirmed_by_scans_percent", "verses_compared")} if ver else None,
    }


def song_out(key: str, kind: str, item: dict, verses: Optional[list[int]] = None) -> dict:
    """API shape of one psalm or gezang; `verses` limits to those stanzas."""
    vs = item.get("verses", [])
    if verses is not None:
        wanted = set(verses)
        vs = [v for v in vs if v.get("verse") in wanted]
    out: dict[str, Any] = {"berijming": key, kind: item.get("number")}
    if item.get("title"):
        out["title"] = item["title"]
    out["heading"] = item.get("heading")
    if item.get("melody"):
        out["melody"] = item["melody"]
    if item.get("notes"):
        out["notes"] = item["notes"]
    out["verse_count"] = len([v for v in item.get("verses", []) if v.get("verse") != 0])
    out["verses"] = [verse_out(v) for v in vs]
    return out


def verse_out(v: dict) -> dict:
    o = {"verse": v.get("verse"), "lines": v.get("lines", []), "text": "\n".join(v.get("lines", []))}
    if v.get("verse") == 0:
        o["label"] = "voorzang"
    if v.get("pauze"):
        o["pauze"] = v["pauze"]
    return o


def parse_verse_list(s: str) -> list[int]:
    """'1,5' -> [1, 5]; '3-5' -> [3, 4, 5]. Raises ValueError."""
    out: list[int] = []
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if b < a or b - a > 200:
                raise ValueError(part)
            out.extend(range(a, b + 1))
        elif part.isdigit():
            out.append(int(part))
        else:
            raise ValueError(part)
    if not out:
        raise ValueError(s)
    return out
