# main.py
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi import Security, Depends
from fastapi.security import APIKeyHeader
from bson import ObjectId

import billing_mongo as billing_db
import bronnen
import tiers
import json
import time
import os
import re
import gzip
import random
import hashlib
import hmac
import functools
import math
from datetime import date, datetime, timezone
from xml.sax.saxutils import escape as xml_escape
from typing import Any, Optional
from dotenv import load_dotenv
import stripe
import uuid
from parsing.book_normalization import resolve_book_name_for_data
import daytext

# SlowAPI imports voor rate limiting
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

import logging

# Configure logging for analytics
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

# Define Base Directory for absolute paths
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# .env = gedeelde secrets; .env.local = lokale overrides (o.a. Stripe test) — niet committen
load_dotenv(os.path.join(BASE_DIR, ".env"))
load_dotenv(os.path.join(BASE_DIR, ".env.local"), override=True)
DEFAULT_DATA_DIR = os.path.join(BASE_DIR, "data")
# Sync script (Render) schrijft standaard naar private-data onder project root
PRIVATE_DATA_FALLBACK = os.path.join(BASE_DIR, "private-data")
DATA_DIR = os.getenv("DATA_DIR", DEFAULT_DATA_DIR)

app = FastAPI(
    title="BijbelAPI",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc"
)

# SlowAPI limiter setup
limiter = Limiter(key_func=lambda request: tiers.client_ip(request))
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# API key headers must be defined before route declarations
api_key_header = APIKeyHeader(name="x-api-key")
optional_api_key_header = APIKeyHeader(name="x-api-key", auto_error=False)

# Custom error handler for better error messages
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request, exc):
    logging.warning(f"HTTPException: {exc.status_code} {exc.detail} - {request.url}")
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.status_code, "message": exc.detail},
    )

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc):
    logging.warning(f"ValidationError: {exc.errors()} - {request.url}")
    return JSONResponse(
        status_code=422,
        content={"error": 422, "message": "Validatiefout", "details": exc.errors()},
    )

STRIPE_SECRET_KEY = os.getenv("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.getenv("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PRICE_ID_PRO_MONTHLY = os.getenv("STRIPE_PRICE_ID_PRO_MONTHLY", "")
STRIPE_PRICE_ID_PRO_YEARLY = os.getenv("STRIPE_PRICE_ID_PRO_YEARLY", "")
STRIPE_PRICE_ID_HOBBY_MONTHLY = os.getenv("STRIPE_PRICE_ID_HOBBY_MONTHLY", "")
BIJBELAPI_PLANS = ("pro_monthly", "pro_yearly", "hobby_monthly")
APP_BASE_URL = os.getenv("APP_BASE_URL", "http://127.0.0.1:8081")
BILLING_ENFORCED = os.getenv("BILLING_ENFORCED", "false").lower() == "true"
DEBUG_BILLING = os.getenv("DEBUG_BILLING", "false").lower() == "true"
# Uitgebreide billing-/Stripe-stappen in logs (Render: zet aan tijdens testen; geen volledige secrets).
BILLING_TRACE_LOG = os.getenv("BILLING_TRACE_LOG", "false").lower() == "true"
# Optioneel: log elke geslaagde API-request met Pro-key (veel logvolume; alleen tijdelijk aanzetten).
BILLING_TRACE_REQUESTS = os.getenv("BILLING_TRACE_REQUESTS", "false").lower() == "true"
# Optioneel diagnostisch endpoint voor Mongo-connectiviteit — standaard uit (niet voor publiek gebruik).
EXPOSE_MONGO_STATUS = os.getenv("EXPOSE_MONGO_STATUS", "false").lower() == "true"


def _billing_should_trace() -> bool:
    return BILLING_TRACE_LOG or DEBUG_BILLING


def _mask_secret(value: str, visible: int = 4) -> str:
    if not value:
        return ""
    if len(value) <= visible * 2:
        return "*" * len(value)
    return f"{value[:visible]}...{value[-visible:]}"


def _mask_email_for_log(email: Optional[str]) -> str:
    if not email or "@" not in email:
        return "(geen)"
    local, _, domain = email.partition("@")
    if len(local) <= 1:
        return f"*@{domain}"
    return f"{local[0]}***@{domain}"


def _mask_api_key_for_log(key: Optional[str]) -> str:
    if not key:
        return "(geen)"
    if len(key) <= 8:
        return "***"
    return f"{key[:6]}…{key[-4:]}"


def billing_trace(msg: str, **kwargs: Any) -> None:
    if not _billing_should_trace():
        return
    if kwargs:
        tail = " ".join(f"{k}={v}" for k, v in kwargs.items())
        logging.info(f"[billing-trace] {msg} | {tail}")
    else:
        logging.info(f"[billing-trace] {msg}")


def public_base_url() -> str:
    """Canonical origin for sitemap, robots, OG URLs (override with CANONICAL_PUBLIC_URL)."""
    return (os.getenv("CANONICAL_PUBLIC_URL") or os.getenv("APP_BASE_URL") or "https://bijbelapi.com").rstrip("/")


# (path, priority 0..1, changefreq) — keep tight; no infinite API query URLs
_SITEMAP_ENTRIES = (
    ("/", "1.0", "weekly"),
    ("/docs", "0.85", "weekly"),
    ("/privacy.html", "0.35", "yearly"),
    ("/bron.html", "0.45", "yearly"),
)

_HTML_INCLUDE_PATTERN = re.compile(r"<!--\s*include:\s*([a-zA-Z0-9_./-]+)\s*-->")


def _expand_html_includes(html: str, site_dir: str, *, depth: int = 0) -> str:
    """
    Inline <!-- include: path/relative/to/site/dir.html --> markers (recursive).
    Paths must stay under site_dir; used for splitting large pages like index.html.
    """
    if depth > 16:
        raise HTTPException(status_code=500, detail="HTML-include keten te diep")
    site_root = os.path.abspath(site_dir)

    def _replace(match: re.Match[str]) -> str:
        rel = match.group(1).strip().replace("\\", "/")
        if not rel.endswith(".html") or rel.startswith("/") or ".." in rel.split("/"):
            raise HTTPException(status_code=500, detail="Ongeldige HTML-include")
        full_path = os.path.abspath(os.path.join(site_root, *rel.split("/")))
        if not full_path.startswith(site_root + os.sep):
            raise HTTPException(status_code=500, detail="HTML-include buiten site-map")
        if not os.path.isfile(full_path):
            raise HTTPException(status_code=500, detail=f"Ontbrekende partial: {rel}")
        with open(full_path, encoding="utf-8") as inc_f:
            inner = inc_f.read()
        return _expand_html_includes(inner, site_dir, depth=depth + 1)

    return _HTML_INCLUDE_PATTERN.sub(_replace, html)


def _inject_canonical_html(relative_path: str) -> HTMLResponse:
    path = os.path.join(BASE_DIR, "site", relative_path)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Pagina niet gevonden")
    with open(path, encoding="utf-8") as f:
        html = f.read()
    site_dir = os.path.join(BASE_DIR, "site")
    if "<!-- include:" in html:
        html = _expand_html_includes(html, site_dir)
    html = html.replace("{{CANONICAL_ORIGIN}}", public_base_url())
    def _fmt(n: int) -> str:
        return f"{n:,}".replace(",", ".")
    html = html.replace("{{FREE_TIER_DAILY_LIMIT}}", _fmt(tiers.DAILY_LIMITS[tiers.PLAN_ANON]))
    html = html.replace("{{ANON_DAILY_LIMIT}}", _fmt(tiers.DAILY_LIMITS[tiers.PLAN_ANON]))
    html = html.replace("{{HOBBY_DAILY_LIMIT}}", _fmt(tiers.DAILY_LIMITS[tiers.PLAN_HOBBY]))
    html = html.replace("{{PRO_TIER_DAILY_LIMIT}}", _fmt(tiers.DAILY_LIMITS[tiers.PLAN_PRO]))
    return HTMLResponse(content=html, media_type="text/html; charset=utf-8")


stripe.api_key = STRIPE_SECRET_KEY

FREE_ROUTE_LIMITS_PER_MINUTE: dict[str, int] = {
    "/api/random": 20,
    "/api/verse": 30,
    "/api/passage": 10,
    "/api/books": 30,
    "/api/chapters": 30,
    "/api/verses": 30,
    "/api/search": 10,
    "/api/daytext": 5,
    "/api/chapter": 20,
    "/api/commentary": 20,
    "/api/study": 20,
    "/api/parse/reference": 20,
    "/api/parse/references": 10,
    "/api/commentaries": 10,
    "/api/belijdenissen/*": 30,
    "/api/psalmen/*": 30,
}


def _quota_path(path: str) -> str:
    """One per-minute counter per endpoint family, not per URL (so varying the
    path parameters does not reset the limit)."""
    if path.startswith("/api/parse/reference/"):
        return "/api/parse/reference"
    for prefix in ("/api/belijdenissen/", "/api/psalmen/"):
        if path.startswith(prefix):
            return prefix + "*"
    return path

# CORS settings
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Plan", "X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset", "X-Total-Count", "X-Search-Truncated", "Retry-After"],
)

# Serve static files from /site
app.mount("/site", __import__("fastapi.staticfiles", fromlist=["StaticFiles"]).StaticFiles(directory=os.path.join(BASE_DIR, "site")), name="site")
app.mount("/public", __import__("fastapi.staticfiles", fromlist=["StaticFiles"]).StaticFiles(directory=os.path.join(BASE_DIR, "public")), name="public")

# Simple analytics middleware (log endpoint and IP)
@app.middleware("http")
async def log_requests(request: Request, call_next):
    ip = tiers.client_ip(request)
    path = request.url.path
    logging.info(f"Request: {ip} {path}")
    response = await call_next(request)
    plan = getattr(request.state, "plan", None)
    if plan:
        response.headers["X-Plan"] = plan
    limit = getattr(request.state, "quota_limit", None)
    if limit is not None:
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(getattr(request.state, "quota_remaining", 0))
        response.headers["X-RateLimit-Reset"] = str(tiers.seconds_until_reset())
        if response.status_code == 429 and getattr(request.state, "quota_remaining", 1) == 0:
            response.headers["Retry-After"] = str(tiers.seconds_until_reset())
    return response

# --- Multi-version support for Bible texts ---
DEFAULT_TRANSLATION = "sv"
SUPPORTED_TRANSLATIONS = {"sv", "hs1917", "canisius", "web", "kjv", "luth1912", "lsg1910", "blivre", "rv1909", "ov"}
LEGACY_TRANSLATIONS = {"asv"}
ENGLISH_COMMENTARY_KEYS = {"matthew-henry"}
TRANSLATION_ALIASES = {
    "statenvertaling": "sv",
    "staten vertaling": "sv",
    "stve": "sv",
    "heilige-schrift": "hs1917",
    "heilige-schrift-1917": "hs1917",
    "heilige_schrift_1917": "hs1917",
    "canisiusbijbel": "canisius",
    "world-english-bible": "web",
    "king-james": "kjv",
    "king-james-version": "kjv",
    "luther-1912": "luth1912",
    "lutherbibel": "luth1912",
    "louis-segond": "lsg1910",
    "lsg": "lsg1910",
    "biblia-livre": "blivre",
    "almeida-livre": "blivre",
    "reina-valera-1909": "rv1909",
    "rv09": "rv1909",
    "rvr1909": "rv1909",
    "openvertaling": "ov",
    "open-vertaling": "ov",
    "open_vertaling": "ov",
}
COMMENTARY_SOURCE_ALIASES = {
    "matthew-henry": "matthew_henry_nl",
    "matthew-henry-nl": "matthew_henry_nl",
    "dachsel": "dachsel",
    "calvijn": "calvijn_nl",
    "calvijn-nl": "calvijn_nl",
    "john-calvin": "calvijn_nl",
}
FOLDER_TRANSLATIONS = {
    "heilige_schrift_1917": {
        "key": "hs1917",
        "meta": {
            "name": "De Heilige Schrift (1917)",
            "shortname": "hs1917",
            "module": "hs1917",
            "lang": "nl",
            "year": 1917,
            "description": "Rooms-Katholieke bijbelvertaling uit 1917",
        },
    },
    "canisiusbijbel": {
        "key": "canisius",
        "meta": {
            "name": "Canisiusbijbel",
            "shortname": "canisius",
            "module": "canisius",
            "lang": "nl",
            "year": 1939,
            "description": "Rooms-Katholieke Canisiusbijbel vertaling",
        },
    },
}
FOLDER_COMMENTARIES = {
    "dachsel": {
        "key": "dachsel",
        "meta": {
            "id": "dachsel",
            "name": "Karl August Dachsel Bijbelcommentaar",
            "lang": "nl",
            "description": "Uitgebreid 19e-eeuws Luthers bijbelcommentaar door Karl August Dachsel, vertaald naar het Nederlands. Bevat theologische uitleg, kruisverwijzingen en voetnoten per vers.",
        },
    },
}

# Vaste metadata per vertaling: wint van wat er in het databestand staat, zodat de
# API (en de site, die op lang == "nl" filtert) niet afhangt van rommelige bronmetadata.
# De sv-bron (Unbound Bible) heeft bijv. lang "Dutch", shortname "Stve", lege year en HTML.
TRANSLATION_META_OVERRIDES: dict[str, dict] = {
    "sv": {
        "name": "Statenvertaling",
        "shortname": "sv",
        "module": "sv",
        "lang": "nl",
        "year": 1637,
        "description": "De Statenvertaling uit 1637, vertaald in opdracht van de Staten-Generaal "
                       "na de Synode van Dordrecht (1618-1619). Publiek domein.",
    },
}

LANGUAGE_NAME_TO_CODE = {
    "dutch": "nl", "nederlands": "nl", "nld": "nl", "dut": "nl",
    "english": "en", "eng": "en",
    "german": "de", "deutsch": "de", "deu": "de", "ger": "de",
    "french": "fr", "francais": "fr", "fra": "fr", "fre": "fr",
    "spanish": "es", "espanol": "es", "spa": "es",
    "portuguese": "pt", "portugues": "pt", "por": "pt",
}


def _normalize_translation_meta(key: str, meta: dict | None) -> dict:
    """Kopie van de metadata met genormaliseerde taalcode en vaste overrides."""
    out = dict(meta or {})
    lang = str(out.get("lang") or "").strip()
    if lang and len(lang) != 2:
        short = str(out.get("lang_short") or "").strip().lower()
        out["lang"] = short if len(short) == 2 else LANGUAGE_NAME_TO_CODE.get(lang.lower(), lang)
    out.update(TRANSLATION_META_OVERRIDES.get(key, {}))
    return out


COMMENTARY_META_OVERRIDES: dict[str, dict] = {
    "matthew_henry_nl": {
        "name": "Matthew Henry Commentaar (NL)",
        "lang": "nl",
        "description": "Nederlandse vertaling van het klassieke Engelstalige bijbelcommentaar van Matthew Henry (1662–1714). Bevat praktisch-devotionele uitleg voor elk bijbelboek.",
    },
    "calvijn_nl": {
        "name": "Johannes Calvijn",
        "lang": "nl",
        "description": "Nederlandse vertaling van de bijbelcommentaren van Johannes Calvijn "
                       "(1509–1564), vertaald uit de publiek-domein Engelse uitgave van de "
                       "Calvin Translation Society. De vertaling wordt hoofdstuk voor "
                       "hoofdstuk aangevuld; nog niet vertaalde hoofdstukken tonen een "
                       "tijdelijke melding.",
    },
}

def _bible_data_candidate_dirs() -> list[str]:
    out: list[str] = []
    for d in [DATA_DIR, DEFAULT_DATA_DIR, PRIVATE_DATA_FALLBACK]:
        if d not in out:
            out.append(d)
    return out


def _any_bible_json_locally() -> bool:
    for d in _bible_data_candidate_dirs():
        try:
            if os.path.isdir(d) and any(name.endswith(".json") for name in os.listdir(d)):
                return True
        except OSError:
            continue
    return False


def _maybe_sync_private_repo_bible_data() -> None:
    """
    Als er nog geen .json bijbelbestanden lokaal staan maar GITHUB_DATA_REPO wel gezet is,
    voer sync_private_data.py uit (zelfde als op Render vóór uvicorn).
    Vereist voor private repos: GITHUB_TOKEN in .env.
    """
    if os.getenv("SKIP_PRIVATE_DATA_SYNC", "").strip().lower() in ("1", "true", "yes", "on"):
        return
    if _any_bible_json_locally():
        return
    repo = os.getenv("GITHUB_DATA_REPO", "").strip()
    if not repo:
        logging.info(
            "Geen lokale bijbel-JSON en GITHUB_DATA_REPO ontbreekt — sync overgeslagen. "
            "Zet GITHUB_DATA_REPO (+ GITHUB_TOKEN) of plaats .json in data/ of private-data/."
        )
        return
    script_path = os.path.join(BASE_DIR, "scripts", "sync_private_data.py")
    if not os.path.isfile(script_path):
        logging.warning("[data-sync] Script niet gevonden: %s", script_path)
        return
    logging.info("[data-sync] Geen lokale JSON; start sync uit GitHub-repo %s", repo)
    import importlib.util

    spec = importlib.util.spec_from_file_location("bijbelapi_sync_private_data", script_path)
    if spec is None or spec.loader is None:
        logging.error("[data-sync] Kan module niet laden")
        return
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
        rc = int(mod.main())
        if rc != 0:
            logging.warning("[data-sync] Script exit code %s (controleer token, repo, branch, subdir)", rc)
        else:
            logging.info("[data-sync] Klaar.")
    except Exception as e:
        logging.exception("[data-sync] Sync mislukt: %s", e)


def _load_folder_based_translation(trans_dir: str) -> dict:
    """Load a translation stored as one folder per book, one JSON file per chapter."""
    structured = {}
    if not os.path.isdir(trans_dir):
        return structured
    for book_name in os.listdir(trans_dir):
        book_dir = os.path.join(trans_dir, book_name)
        if not os.path.isdir(book_dir):
            continue
        chapters: dict = {}
        for fname in os.listdir(book_dir):
            if fname == "chapters.json" or not fname.endswith(".json"):
                continue
            match = re.search(r'(\d+)$', fname[:-5])
            if not match:
                continue
            chapter_num = match.group(1)
            path = os.path.join(book_dir, fname)
            try:
                with open(path, encoding="utf-8") as f:
                    verses = json.load(f)
                chapters[chapter_num] = {str(k): str(v) for k, v in verses.items()}
            except Exception as e:
                logging.warning(f"Failed to load chapter file {path}: {e}")
        if chapters:
            structured[book_name] = chapters
    return structured


def load_folder_based_versions() -> dict:
    """Load all translations defined in FOLDER_TRANSLATIONS from candidate data dirs."""
    candidate_dirs = _bible_data_candidate_dirs()
    new_versions: dict = {}
    for folder_name, info in FOLDER_TRANSLATIONS.items():
        key = info["key"]
        meta = info["meta"]
        for base_dir in candidate_dirs:
            trans_dir = os.path.join(base_dir, folder_name)
            if os.path.isdir(trans_dir):
                data = _load_folder_based_translation(trans_dir)
                if data:
                    new_versions[key] = {"meta": meta, "data": data}
                    logging.info(f"Loaded folder-based translation '{key}' from {trans_dir} ({len(data)} books)")
                    break
        else:
            logging.warning(f"Folder-based translation '{folder_name}' not found in: {candidate_dirs}")
    return new_versions


def load_all_versions():
    candidate_dirs = _bible_data_candidate_dirs()

    versions_dir = None
    for d in candidate_dirs:
        if not os.path.isdir(d):
            continue
        has_json = any(name.endswith(".json") for name in os.listdir(d))
        if has_json:
            versions_dir = d
            break

    if versions_dir is None:
        # Keep previous behavior but with explicit warning: no usable data dir found.
        versions_dir = DATA_DIR if os.path.isdir(DATA_DIR) else DEFAULT_DATA_DIR
        logging.warning(
            f"Geen bruikbare data-map met JSON-bestanden gevonden. "
            f"Geprobeerd: {candidate_dirs}. Gebruik: '{versions_dir}'."
        )
    elif versions_dir != DATA_DIR:
        logging.warning(
            f"DATA_DIR '{DATA_DIR}' is leeg of onbruikbaar, fallback naar '{versions_dir}'."
        )

    versions = {}
    if not os.path.isdir(versions_dir):
        logging.warning(f"Versions dir '{versions_dir}' not found.")
        return versions
    for filename in os.listdir(versions_dir):
        if filename.endswith(".json"):
            version_name = filename.replace(".json", "")
            path = os.path.join(versions_dir, filename)
            try:
                with open(path, encoding="utf-8") as f:
                    raw_data = json.load(f)
            except Exception as e:
                logging.warning(f"Failed to load version file {path}: {e}")
                continue
            structured_data = {}
            books = raw_data.get("books")
            if isinstance(books, dict) and books:
                # Standard wrapped format: {"books": {Book: {"chapters": {ch: {"verses": {v: text}}}}}}
                for book_name, book_obj in books.items():
                    structured_data[book_name] = {}
                    chapters = book_obj.get("chapters") or {}
                    if not isinstance(chapters, dict):
                        continue
                    for ch_key, ch_obj in chapters.items():
                        ch = str(ch_key)
                        structured_data[book_name][ch] = {}
                        verses_map = (ch_obj or {}).get("verses") or {}
                        if not isinstance(verses_map, dict):
                            continue
                        for v_key, text in verses_map.items():
                            structured_data[book_name][ch][str(v_key)] = text
            elif raw_data.get("verses"):
                # Old flat array format: {"verses": [{book_name, chapter, verse, text}]}
                for verse in raw_data["verses"]:
                    book = verse.get("book_name")
                    chapter = str(verse.get("chapter"))
                    verse_number = str(verse.get("verse"))
                    text = verse.get("text")
                    if book not in structured_data:
                        structured_data[book] = {}
                    if chapter not in structured_data[book]:
                        structured_data[book][chapter] = {}
                    structured_data[book][chapter][verse_number] = text
            else:
                # New flat format: {BookName: {chapterNum: {verseNum: text}}}
                first_val = next(iter(raw_data.values()), None) if raw_data else None
                if isinstance(first_val, dict):
                    for book_name, chapters_dict in raw_data.items():
                        if not isinstance(chapters_dict, dict):
                            continue
                        structured_data[book_name] = {}
                        for ch_key, verses_dict in chapters_dict.items():
                            if not isinstance(verses_dict, dict):
                                continue
                            structured_data[book_name][str(ch_key)] = {
                                str(v): str(t) for v, t in verses_dict.items()
                            }
            normalized_name = version_name.lower()
            canonical_name = TRANSLATION_ALIASES.get(normalized_name, normalized_name)
            if normalized_name in LEGACY_TRANSLATIONS:
                logging.info(f"Sla legacy vertaling over: {version_name}")
                continue
            if canonical_name not in SUPPORTED_TRANSLATIONS:
                logging.info(f"Sla niet-ondersteunde vertaling over: {version_name}")
                continue
            meta = raw_data.get("metadata")
            if meta:
                meta_out = meta
            else:
                # For flat-format files, pull metadata from FOLDER_TRANSLATIONS config
                folder_info = next(
                    (info for info in FOLDER_TRANSLATIONS.values() if info["key"] == canonical_name),
                    None,
                )
                if folder_info:
                    meta_out = folder_info["meta"]
                else:
                    meta_out = {}
                    if raw_data.get("name"):
                        meta_out["name"] = raw_data["name"]
                    if raw_data.get("id"):
                        meta_out["shortname"] = raw_data["id"]
                        meta_out["module"] = raw_data["id"]
                    if raw_data.get("name") or raw_data.get("id"):
                        meta_out["lang"] = "nl"
            versions[canonical_name] = {
                "meta": _normalize_translation_meta(canonical_name, meta_out),
                "data": structured_data
            }
    folder_based_keys = {info["key"] for info in FOLDER_TRANSLATIONS.values()}
    missing_translations = [
        code for code in sorted(SUPPORTED_TRANSLATIONS)
        if code not in folder_based_keys and not any(key.lower() == code for key in versions.keys())
    ]
    if missing_translations:
        logging.warning(f"Ontbrekende verplichte vertalingen: {', '.join(missing_translations)}")
    return versions

_maybe_sync_private_repo_bible_data()
all_versions = load_all_versions()
for _k, _v in load_folder_based_versions().items():
    if _k not in all_versions:
        all_versions[_k] = _v

def get_version_key(version: str):
    version = version.lower()
    version = TRANSLATION_ALIASES.get(version, version)
    if version in LEGACY_TRANSLATIONS:
        return None
    for key, v in all_versions.items():
        if key.lower() not in SUPPORTED_TRANSLATIONS:
            continue
        meta = v.get("meta", {})
        if (
            key.lower() == version
            or meta.get("shortname", "").lower() == version
            or meta.get("module", "").lower() == version
            or meta.get("name", "").lower() == version
        ):
            return key
    return None

def resolve_version_key(version: str):
    """
    Resolve requested translation with safe fallbacks.
    Avoids unnecessary 404s when requested/default translation is missing.
    """
    version_key = get_version_key(version)
    if version_key:
        return version_key

    default_key = get_version_key(DEFAULT_TRANSLATION)
    if default_key:
        logging.info(f"Gevraagde vertaling '{version}' niet gevonden; fallback naar default '{default_key}'.")
        return default_key

    if all_versions:
        fallback_key = next(iter(all_versions.keys()))
        logging.warning(f"Gevraagde vertaling '{version}' niet gevonden; fallback naar beschikbare vertaling '{fallback_key}'.")
        return fallback_key

    raise HTTPException(status_code=503, detail="Geen vertalingen beschikbaar")

def normalize_book_name(version_key, book_name):
    data = all_versions.get(version_key, {}).get("data", {})
    return resolve_book_name_for_data(book_name, data)

# --- Commentary loading (Matthew Henry, etc.) ---
COMMENTARIES_DIR = os.path.join(BASE_DIR, "commentaries")


def _commentary_candidate_dirs() -> list[str]:
    out: list[str] = []
    for d in [
        os.path.join(DATA_DIR, "commentaries"),
        os.path.join(DEFAULT_DATA_DIR, "commentaries"),
        os.path.join(PRIVATE_DATA_FALLBACK, "commentaries"),
        COMMENTARIES_DIR,
    ]:
        if d not in out:
            out.append(d)
    return out

def load_commentaries():
    commentaries = {}
    candidate_dirs = _commentary_candidate_dirs()
    found_any_dir = False

    folder_commentary_names = set(FOLDER_COMMENTARIES.keys())

    # Walk through all candidate directories to find JSON files
    for base_dir in candidate_dirs:
        if not os.path.isdir(base_dir):
            continue
        found_any_dir = True
        for root, dirs, files in os.walk(base_dir):
            # Skip directories that are handled as folder-based commentaries
            dirs[:] = [d for d in dirs if d not in folder_commentary_names]
            for fname in files:
                path = os.path.join(root, fname)
                raw = None
                # Sidecar metadata (e.g. calvijn_nl.coverage.json, written by the
                # Calvijn translation pipeline) is not a commentary source.
                if ".coverage." in fname:
                    continue
                try:
                    if fname.endswith(".json"):
                        with open(path, encoding="utf-8") as f:
                            raw = json.load(f)
                    elif fname.endswith(".json.gz"):
                        with gzip.open(path, "rt", encoding="utf-8") as f:
                            raw = json.load(f)
                    else:
                        continue

                    if raw:
                        # identify key: meta.id or filename without ext
                        key = raw.get("meta", {}).get("id") or fname.replace(".json", "").replace(".gz", "")
                        if key in ENGLISH_COMMENTARY_KEYS or "\\en\\" in path.replace("/", "\\"):
                            logging.info(f"Sla Engelse commentary over: {key}")
                            continue
                        if key in commentaries:
                            logging.info(f"Sla duplicate commentary over: {key} ({path})")
                            continue
                        # Normalize flat format {Book: {ch: {v: text}}} → standard wrapped format
                        if not raw.get("books") and not raw.get("meta"):
                            first_val = next(iter(raw.values()), None)
                            if isinstance(first_val, dict):
                                books_norm: dict = {}
                                for bk, chs in raw.items():
                                    if not isinstance(chs, dict):
                                        continue
                                    books_norm[bk] = {"chapters": {
                                        str(ch): ({str(v): str(t) for v, t in vv.items()} if isinstance(vv, dict) else {})
                                        for ch, vv in chs.items()
                                    }}
                                fc_meta = FOLDER_COMMENTARIES.get(key, {}).get("meta", {"id": key})
                                raw = {"meta": fc_meta, "books": books_norm}
                        commentaries[key] = raw
                        logging.info(f"Loaded commentary '{key}' from {path}")
                except Exception as e:
                    logging.warning(f"Failed to load commentary file {path}: {e}")

    # Load folder-based commentaries (e.g. dachsel: one folder per book, one file per chapter)
    for base_dir in candidate_dirs:
        if not os.path.isdir(base_dir):
            continue
        for folder_name, info in FOLDER_COMMENTARIES.items():
            source_key = info["key"]
            if source_key in commentaries:
                continue
            folder_path = os.path.join(base_dir, folder_name)
            if not os.path.isdir(folder_path):
                continue
            books: dict = {}
            for book_name in os.listdir(folder_path):
                book_dir = os.path.join(folder_path, book_name)
                if not os.path.isdir(book_dir):
                    continue
                chapters: dict = {}
                for fname in os.listdir(book_dir):
                    if fname == "chapters.json" or not fname.endswith(".json"):
                        continue
                    match = re.search(r'(\d+)$', fname[:-5])
                    if not match:
                        continue
                    chapter_num = match.group(1)
                    path = os.path.join(book_dir, fname)
                    try:
                        with open(path, encoding="utf-8") as f:
                            verses = json.load(f)
                        chapters[chapter_num] = {str(k): str(v) for k, v in verses.items()}
                    except Exception as e:
                        logging.warning(f"Failed to load commentary file {path}: {e}")
                if chapters:
                    books[book_name] = {"chapters": chapters}
            if books:
                commentaries[source_key] = {"meta": info["meta"], "books": books}
                logging.info(f"Loaded folder-based commentary '{source_key}' from {folder_path} ({len(books)} books)")

    if not found_any_dir:
        logging.warning(
            f"Geen commentaries-map gevonden. Geprobeerd: {candidate_dirs}"
        )
    return commentaries

all_commentaries = load_commentaries()
for _ck, _cm in COMMENTARY_META_OVERRIDES.items():
    if _ck in all_commentaries:
        all_commentaries[_ck].setdefault("meta", {}).update(_cm)

def normalize_commentary_book(source_key: str, book_name: str):
    """
    Try to match book_name (e.g. Dutch 'Johannes' or English 'John') to an entry in the commentary file.
    Uses the same token/id resolution as bible text endpoints; commentary JSON keys are often English.
    Returns the stored book key (e.g. 'John') or None.
    """
    src = all_commentaries.get(source_key)
    if not src:
        return None
    books = src.get("books", {})
    resolved = resolve_book_name_for_data(book_name, books)
    if resolved:
        return resolved
    # Fallback: explicit id field in commentary entries
    for name, info in books.items():
        if info.get("id", "").lower() == book_name.lower():
            return name
    return None

# --- SEO: crawlers expect these at site root (not only under /site/)
@app.get("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
@app.head("/robots.txt", response_class=PlainTextResponse, include_in_schema=False)
def robots_txt():
    base = public_base_url()
    body = "\n".join(
        [
            "User-agent: *",
            "Allow: /",
            "",
            f"Sitemap: {base}/sitemap.xml",
            "",
        ]
    )
    return PlainTextResponse(body, media_type="text/plain; charset=utf-8")


@app.get("/sitemap.xml", include_in_schema=False)
@app.head("/sitemap.xml", include_in_schema=False)
def sitemap_xml():
    base = public_base_url()
    lastmod = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for path, priority, changefreq in _SITEMAP_ENTRIES:
        loc = f"{base}{path}"
        lines.append("  <url>")
        lines.append(f"    <loc>{xml_escape(loc)}</loc>")
        lines.append(f"    <lastmod>{lastmod}</lastmod>")
        lines.append(f"    <changefreq>{changefreq}</changefreq>")
        lines.append(f"    <priority>{priority}</priority>")
        lines.append("  </url>")
    lines.append("</urlset>")
    xml_body = "\n".join(lines)
    return Response(content=xml_body, media_type="application/xml; charset=utf-8")


@app.get("/humans.txt", response_class=PlainTextResponse, include_in_schema=False)
@app.head("/humans.txt", response_class=PlainTextResponse, include_in_schema=False)
def humans_txt():
    path = os.path.join(BASE_DIR, "site", "humans.txt")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="humans.txt niet gevonden")
    with open(path, encoding="utf-8") as f:
        return PlainTextResponse(f.read(), media_type="text/plain; charset=utf-8")


@app.get("/favicon.ico", include_in_schema=False)
@app.head("/favicon.ico", include_in_schema=False)
def favicon():
    """
    Serve favicon from a stable root path expected by browsers.
    """
    candidate_paths = [
        os.path.join(BASE_DIR, "public", "favicon", "favicon.ico"),
        os.path.join(BASE_DIR, "favicon.ico"),
    ]
    for path in candidate_paths:
        if os.path.exists(path):
            return FileResponse(path, media_type="image/x-icon")
    raise HTTPException(status_code=404, detail="favicon.ico niet gevonden")


# --- Serve index.html on /
# HEAD is required for Cloudflare and many probes; GET-only returns 405.
@app.get("/", response_class=HTMLResponse, include_in_schema=False)
@app.head("/", response_class=HTMLResponse, include_in_schema=False)
def serve_index():
    return _inject_canonical_html("index.html")


@app.get("/privacy.html", response_class=HTMLResponse, include_in_schema=False)
@app.head("/privacy.html", response_class=HTMLResponse, include_in_schema=False)
def privacy_page():
    return _inject_canonical_html("privacy.html")


@app.get("/bron.html", response_class=HTMLResponse, include_in_schema=False)
@app.head("/bron.html", response_class=HTMLResponse, include_in_schema=False)
def bron_page():
    return _inject_canonical_html("bron.html")


@app.get("/health")
@app.head("/health")
def health():
    return {"status": "ok"}


@app.get("/api/mongo-status", include_in_schema=False)
@app.head("/api/mongo-status", include_in_schema=False)
@limiter.limit("20/minute")
def mongo_status_public(request: Request):
    """MongoDB-connectiviteit; alleen actief bij EXPOSE_MONGO_STATUS=true (niet voor publiek scraping)."""
    if not EXPOSE_MONGO_STATUS:
        raise HTTPException(status_code=404, detail="Niet gevonden")
    return billing_db.ping_mongo()

# --- Existing Bible endpoints (unchanged) ---
@app.get("/api/random")
def get_random_verse(request: Request, version: str = DEFAULT_TRANSLATION, x_api_key: Optional[str] = Security(optional_api_key_header)):
    ensure_paid_access(request, x_api_key)
    version_key = resolve_version_key(version)
    data = all_versions[version_key]["data"]
    book = random.choice(list(data.keys()))
    chapter = random.choice(list(data[book].keys()))
    verse = random.choice(list(data[book][chapter].keys()))
    return {
        "version": version_key,
        "book": book,
        "chapter": chapter,
        "verse": verse,
        "text": data[book][chapter][verse],
    }

@app.get("/api/verse")
def get_verse(book: str, chapter: str, verse: str, request: Request, version: str = DEFAULT_TRANSLATION, x_api_key: Optional[str] = Security(optional_api_key_header)):
    ensure_paid_access(request, x_api_key)
    version_key = resolve_version_key(version)
    data = all_versions[version_key]["data"]
    book_key = normalize_book_name(version_key, book)
    if not book_key:
        raise HTTPException(status_code=404, detail="Boek niet gevonden")
    try:
        text = data[book_key][chapter][verse]
        return {
            "version": version_key,
            "book": book_key,
            "chapter": chapter,
            "verse": verse,
            "text": text,
        }
    except KeyError:
        raise HTTPException(status_code=404, detail="Vers niet gevonden")

@app.get("/api/passage")
def get_passage(book: str, chapter: str, start: int, end: int, request: Request, version: str = DEFAULT_TRANSLATION, x_api_key: Optional[str] = Security(optional_api_key_header)):
    ensure_paid_access(request, x_api_key)
    version_key = resolve_version_key(version)
    data = all_versions[version_key]["data"]
    book_key = normalize_book_name(version_key, book)
    if not book_key:
        raise HTTPException(status_code=404, detail="Boek niet gevonden")
    try:
        verses = []
        for i in range(start, end + 1):
            verses.append({"verse": str(i), "text": data[book_key][str(chapter)][str(i)]})
        return {
            "version": version_key,
            "book": book_key,
            "chapter": chapter,
            "verses": verses,
        }
    except KeyError:
        raise HTTPException(status_code=404, detail="Passage niet gevonden")

@app.get("/api/books")
def get_books(request: Request, version: str = DEFAULT_TRANSLATION, x_api_key: Optional[str] = Security(optional_api_key_header)):
    ensure_paid_access(request, x_api_key)
    version_key = resolve_version_key(version)
    return list(all_versions[version_key]["data"].keys())

@app.get("/api/chapters")
def get_chapters(book: str, request: Request, version: str = DEFAULT_TRANSLATION, x_api_key: Optional[str] = Security(optional_api_key_header)):
    ensure_paid_access(request, x_api_key)
    version_key = resolve_version_key(version)
    data = all_versions[version_key]["data"]
    book_key = normalize_book_name(version_key, book)
    if not book_key:
        raise HTTPException(status_code=404, detail="Boek niet gevonden")
    return list(data[book_key].keys())

@app.get("/api/verses")
def get_verses(book: str, chapter: str, request: Request, version: str = DEFAULT_TRANSLATION, x_api_key: Optional[str] = Security(optional_api_key_header)):
    ensure_paid_access(request, x_api_key)
    version_key = resolve_version_key(version)
    data = all_versions[version_key]["data"]
    book_key = normalize_book_name(version_key, book)
    if not book_key:
        raise HTTPException(status_code=404, detail="Boek niet gevonden")
    try:
        return list(data[book_key][chapter].keys())
    except KeyError:
        raise HTTPException(status_code=404, detail="Hoofdstuk niet gevonden")

@app.get("/api/search")
def search_verses(
    request: Request,
    response: Response,
    query: str = Query(..., min_length=1),
    version: str = DEFAULT_TRANSLATION,
    limit: Optional[int] = Query(None, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    x_api_key: Optional[str] = Security(optional_api_key_header),
):
    """
    Search the text. Without a paid plan (Hobby/Pro) at most UNPAID_SEARCH_CAP
    results are returned; X-Total-Count always holds the full number of hits.
    """
    ensure_paid_access(request, x_api_key)
    version_key = resolve_version_key(version)
    data = all_versions[version_key]["data"]
    needle = query.lower()
    results = []
    for book, chapters in data.items():
        for chapter, verses in chapters.items():
            for verse_number, text in verses.items():
                if needle in text.lower():
                    results.append({
                        "book": book,
                        "chapter": chapter,
                        "verse": verse_number,
                        "text": text,
                    })
    response.headers["X-Total-Count"] = str(len(results))
    cap = limit
    if request_plan(request) not in tiers.PAID_PLANS | {tiers.PLAN_INTERNAL}:
        cap = min(cap or tiers.UNPAID_SEARCH_CAP, tiers.UNPAID_SEARCH_CAP)
        if len(results) - offset > cap:
            response.headers["X-Search-Truncated"] = "true"
    end = offset + cap if cap else None
    return results[offset:end]

DAYTEXT_POOL = daytext.load_pool()


def build_daytext(seed: Optional[str], version_key: str) -> Optional[dict]:
    """
    The verse of the day from the curated pool (see daytext/__init__.py).

    Same response keys and types as before (`version, book, chapter, verse,
    text`, chapter/verse as strings) plus `verse_end`, which equals `verse`
    for a single verse. For a short passage `verse` is its first verse and
    `text` the verses joined. A reference the requested translation lacks is
    served from the default translation (labelled as such in `version`);
    only if that fails too does the next entry in the day's order step in.
    """
    order, index = daytext.selection(DAYTEXT_POOL, seed)
    default_key = get_version_key(DEFAULT_TRANSLATION)
    keys = [version_key] + ([default_key] if default_key and default_key != version_key else [])
    for offset in range(len(order)):
        entry = order[(index + offset) % len(order)]
        for key in keys:
            found = daytext.resolve_entry(all_versions[key]["data"], entry, resolve_book_name_for_data)
            if found:
                return {"version": key, **found}
    return None


@app.get("/api/daytext")
def get_daytext(request: Request, seed: str = None, version: str = DEFAULT_TRANSLATION, x_api_key: Optional[str] = Security(optional_api_key_header)):
    ensure_paid_access(request, x_api_key)
    version_key = resolve_version_key(version)
    result = build_daytext(seed, version_key)
    if not result:
        raise HTTPException(status_code=503, detail="Tekst van de dag niet beschikbaar")
    return result

@app.get("/api/versions")
@limiter.limit("10/minute")
def get_versions(request: Request):
    # Return metadata for all versions
    return [
        {
            "key": k,
            "name": v.get("meta", {}).get("name", k),
            "shortname": v.get("meta", {}).get("shortname"),
            "module": v.get("meta", {}).get("module"),
            "lang": v.get("meta", {}).get("lang"),
            "year": v.get("meta", {}).get("year"),
            "description": v.get("meta", {}).get("description"),
        }
        for k, v in all_versions.items()
    ]

@app.get("/api/commentaries")
@limiter.limit("10/minute")
def get_commentaries(request: Request):
    result = []
    for k, v in all_commentaries.items():
        meta = v.get("meta", {})
        books = v.get("books", {})
        result.append({
            "key": k,
            "name": meta.get("name", k),
            "lang": meta.get("lang"),
            "book_count": len(books),
            "description": meta.get("description"),
        })
    return result

@app.get("/api/chapter")
def get_chapter(book: str, chapter: str, request: Request, version: str = DEFAULT_TRANSLATION, x_api_key: Optional[str] = Security(optional_api_key_header)):
    ensure_paid_access(request, x_api_key)
    version_key = resolve_version_key(version)
    data = all_versions[version_key]["data"]
    book_key = normalize_book_name(version_key, book)
    if not book_key:
        raise HTTPException(status_code=404, detail="Boek niet gevonden")
    try:
        return {
            "version": version_key,
            "book": book_key,
            "chapter": chapter,
            "verses": data[book_key][chapter],
        }
    except KeyError:
        raise HTTPException(status_code=404, detail="Hoofdstuk niet gevonden")

# --- COMMENTARY ENDPOINT ---
@app.get("/api/commentary")
def get_commentary(request: Request, source: str, book: str, chapter: str, verse: str = None, x_api_key: Optional[str] = Security(optional_api_key_header)):
    """Pro: commentary for a chapter or a single verse."""
    ensure_paid_access(request, x_api_key, premium=True)
    """
    Returns commentary for a chapter or specific verse.

    Example:
    /api/commentary?source=matthew-henry&book=Genesis&chapter=5
    -> { "1": "...", "2": "...", ... }

    /api/commentary?source=matthew-henry&book=Genesis&chapter=5&verse=3
    -> { "3": "..." }
    """
    source_key = COMMENTARY_SOURCE_ALIASES.get(source, source)
    src = all_commentaries.get(source_key)
    if not src:
        raise HTTPException(status_code=404, detail="Broncommentaar niet gevonden")
    book_key = normalize_commentary_book(source_key, book)
    if not book_key:
        raise HTTPException(status_code=404, detail="Boek niet gevonden in commentaar")
    chapters = src.get("books", {}).get(book_key, {}).get("chapters", {})
    if chapter not in chapters:
        raise HTTPException(status_code=404, detail="Hoofdstuk niet gevonden in commentaar")
    verses = chapters[chapter]  # dict of verse -> text
    if verse:
        if verse not in verses:
            raise HTTPException(status_code=404, detail="Vers niet gevonden in commentaar")
        return {verse: verses[verse]}
    return verses

# --- STUDY LAYER (OpenVertaling kanttekeningen, cross references, headings) ---
# One JSON file per book in <data>/studie/openvertaling/, read lazily so the
# ~37 MB of notes do not sit in memory until somebody asks for them.
STUDY_SOURCES = {"ov": "openvertaling"}


def _study_index() -> dict[str, dict[str, str]]:
    index: dict[str, dict[str, str]] = {}
    for version_key, folder in STUDY_SOURCES.items():
        for base in _bible_data_candidate_dirs():
            study_dir = os.path.join(base, "studie", folder)
            if not os.path.isdir(study_dir):
                continue
            books: dict[str, str] = {}
            for fname in sorted(os.listdir(study_dir)):
                if not fname.endswith(".json"):
                    continue
                path = os.path.join(study_dir, fname)
                try:
                    with open(path, encoding="utf-8") as f:
                        head = f.read(300)
                    m = re.match(r'\{"book":"([^"]+)"', head)
                    if m:
                        books[m.group(1)] = path
                except OSError:
                    continue
            if books:
                index[version_key] = books
                logging.info(f"Study layer '{version_key}' gevonden in {study_dir} ({len(books)} boeken)")
                break
    return index


STUDY_INDEX = _study_index()


@functools.lru_cache(maxsize=12)
def _load_study_book(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


@app.get("/api/study")
def get_study(
    request: Request,
    book: str,
    chapter: str,
    verse: Optional[str] = None,
    version: str = "ov",
    include_text: bool = True,
    x_api_key: Optional[str] = Security(optional_api_key_header),
):
    """
    Pro: study layer for a chapter or one verse - kanttekeningen (current
    wording plus the original 1888 wording in `sv1888`), cross references
    resolved to book/chapter/verse, section headings, the chapter summary and,
    for a whole chapter, the book introduction. Currently available for the
    OpenVertaling (`version=ov`, CC0).
    """
    ensure_paid_access(request, x_api_key, premium=True)
    version_key = get_version_key(version) or version.lower()
    books = STUDY_INDEX.get(version_key)
    if not books:
        raise HTTPException(
            status_code=404,
            detail=f"Geen studie-gegevens voor vertaling '{version}'. Beschikbaar: {', '.join(sorted(STUDY_INDEX)) or 'geen'}.",
        )
    book_key = resolve_book_name_for_data(book, books)
    if not book_key:
        raise HTTPException(status_code=404, detail="Boek niet gevonden")
    data = _load_study_book(books[book_key])
    ch = data.get("chapters", {}).get(str(chapter))
    if ch is None:
        raise HTTPException(status_code=404, detail="Hoofdstuk niet gevonden")
    text = all_versions.get(version_key, {}).get("data", {}).get(book_key, {}).get(str(chapter), {})

    def _verse_entry(v: str) -> dict:
        entry = {"verse": v}
        if include_text:
            entry["text"] = text.get(v)
        extra = ch.get("verses", {}).get(v, {})
        entry["notes"] = extra.get("notes", [])
        entry["references"] = extra.get("references", [])
        return entry

    out: dict[str, Any] = {
        "version": version_key,
        "book": book_key,
        "book_nl": data.get("name_nl"),
        "chapter": str(chapter),
        "summary": ch.get("summary"),
        "headings": ch.get("headings", []),
        "license": "CC0 1.0",
        "source": "OpenVertaling, https://openvertaling.nl",
    }
    if verse is not None:
        if verse not in text and verse not in ch.get("verses", {}):
            raise HTTPException(status_code=404, detail="Vers niet gevonden")
        out["headings"] = [h for h in out["headings"] if h.get("verse") == str(verse)]
        out["verses"] = [_verse_entry(str(verse))]
    else:
        out["intro"] = data.get("intro")
        numbers = list(text.keys()) or list(ch.get("verses", {}).keys())
        out["verses"] = [_verse_entry(v) for v in numbers]
    return out

# --- BELIJDENISGESCHRIFTEN, FORMULIEREN EN PSALMBERIJMING ---
# Public-domain texts printed with / around the Statenvertaling (data in
# <data>/belijdenissen/ and <data>/psalmen/, see bronnen.py). Free plan, like
# the Bible text: counted against the daily quota, not a Pro feature.
ALL_BELIJDENISSEN = bronnen.load_belijdenissen(_bible_data_candidate_dirs())
ALL_PSALMEN = bronnen.load_psalmen(_bible_data_candidate_dirs())


def _get_belijdenis(id: str) -> dict:
    doc_id = bronnen.resolve_document(ALL_BELIJDENISSEN, id)
    if not doc_id:
        raise HTTPException(
            status_code=404,
            detail=f"Belijdenis/document '{id}' niet gevonden. Beschikbaar: {', '.join(sorted(ALL_BELIJDENISSEN)) or 'geen'}.",
        )
    return ALL_BELIJDENISSEN[doc_id]


def _get_berijming(berijming: str) -> tuple[str, dict]:
    key = bronnen.resolve_berijming(ALL_PSALMEN, berijming)
    if not key:
        raise HTTPException(
            status_code=404,
            detail=f"Berijming '{berijming}' niet gevonden. Beschikbaar: {', '.join(sorted(ALL_PSALMEN)) or 'geen'}.",
        )
    return key, ALL_PSALMEN[key]


def _verse_selection(verzen: Optional[str]) -> Optional[list[int]]:
    if verzen is None:
        return None
    try:
        return bronnen.parse_verse_list(verzen)
    except ValueError:
        raise HTTPException(status_code=422, detail="Ongeldige verzen: gebruik bijv. '1,5' of '2-4'.")


@app.get("/api/belijdenissen")
@limiter.limit("10/minute")
def list_belijdenissen(request: Request):
    """
    Alle beschikbare belijdenisgeschriften, catechismussen, formulieren en
    gebeden (publiek domein), met hun onderdelen en bronvermelding.

    Ids (aliassen tussen haakjes): `apostolische-geloofsbelijdenis` (apostolicum),
    `geloofsbelijdenis-van-nicea` (nicea), `geloofsbelijdenis-van-athanasius`
    (athanasius), `nederlandse-geloofsbelijdenis` (ngb), `heidelbergse-catechismus`
    (hc), `dordtse-leerregels` (dl), `kort-begrip`, `liturgische-formulieren`,
    `christelijke-gebeden`, `ziekentroost`.
    """
    return [bronnen.document_summary(d) for d in ALL_BELIJDENISSEN.values()]


@app.get("/api/belijdenissen/{id}")
def get_belijdenis(
    request: Request,
    id: str = PathParam(..., description="Id of alias, bijv. `heidelbergse-catechismus` of `hc`"),
    x_api_key: Optional[str] = Security(optional_api_key_header),
):
    """
    Een heel document: metadata, bron (uitgave, URL, verantwoording),
    rechten, verificatie en alle onderdelen (`sections`). Elk onderdeel heeft
    `blocks` van het type `heading`, `paragraph` (`text`, soms `number`) of
    `qa` (`number`, `question`, `answer`, `refs` met bewijsteksten).
    """
    ensure_paid_access(request, x_api_key)
    return _get_belijdenis(id)


@app.get("/api/belijdenissen/{id}/vraag/{nummer}")
def get_belijdenis_vraag(
    request: Request,
    id: str = PathParam(..., description="Catechismus: `heidelbergse-catechismus` (hc) of `kort-begrip`"),
    nummer: int = PathParam(..., ge=1, description="Vraagnummer, bijv. 1 (HC: 1-129)"),
    x_api_key: Optional[str] = Security(optional_api_key_header),
):
    """Eén vraag met antwoord (en bewijsteksten) uit een catechismus, met de zondag/het deel waarin ze staat."""
    ensure_paid_access(request, x_api_key)
    d = _get_belijdenis(id)
    if not bronnen.has_questions(d):
        raise HTTPException(status_code=404, detail=f"'{d['id']}' bestaat niet uit vragen en antwoorden.")
    found = bronnen.find_question(d, nummer)
    if not found:
        raise HTTPException(status_code=404, detail="Vraag niet gevonden")
    section, block = found
    return {
        "id": d["id"],
        "name": d.get("name"),
        "section": {"id": section.get("id"), "number": section.get("number"), "label": section.get("label")},
        **block,
    }


@app.get("/api/belijdenissen/{id}/{onderdeel}")
def get_belijdenis_onderdeel(
    request: Request,
    id: str = PathParam(..., description="Id of alias, bijv. `ngb`"),
    onderdeel: str = PathParam(..., description="Id, nummer of label van het onderdeel, bijv. `7`, `zondag-7`, `artikel-37`, `hoofdstuk-3-4`, `doop-kinderen`"),
    x_api_key: Optional[str] = Security(optional_api_key_header),
):
    """
    Eén onderdeel: een zondag (HC), artikel (NGB), hoofdstuk (DL, met de
    verwerping der dwalingen), deel (Kort Begrip), formulier of gebed.
    """
    ensure_paid_access(request, x_api_key)
    d = _get_belijdenis(id)
    section = bronnen.find_section(d, onderdeel)
    if not section:
        raise HTTPException(status_code=404, detail="Onderdeel niet gevonden")
    return {"id": d["id"], "name": d.get("name"), "section_noun": d.get("section_noun"), "section": section}


@app.get("/api/psalmen")
@limiter.limit("10/minute")
def list_psalmen(request: Request):
    """
    Beschikbare psalmberijmingen (publiek domein). Nu: `1773`, de
    staatsberijming van 1773 met de twaalf Enige Gezangen, in de spelling van
    de eerste uitgave (1774), met bron en verificatie.
    """
    return [bronnen.berijming_summary(k, d) for k, d in ALL_PSALMEN.items()]


@app.get("/api/psalmen/{berijming}")
def get_berijming(
    request: Request,
    berijming: str = PathParam(..., description="Berijming, bijv. `1773`"),
    x_api_key: Optional[str] = Security(optional_api_key_header),
):
    """Overzicht van een berijming: bron, verificatie en per psalm/gezang het opschrift, de melodie en het aantal verzen."""
    ensure_paid_access(request, x_api_key)
    key, d = _get_berijming(berijming)
    out = bronnen.berijming_summary(key, d)
    out["source"] = d.get("source")
    out["psalms"] = [
        {"psalm": p["number"], "heading": p.get("heading"), "melody": p.get("melody"),
         "verse_count": len([v for v in p["verses"] if v["verse"] != 0])}
        for p in d.get("psalms", [])
    ]
    out["gezangen"] = [
        {"gezang": g["number"], "title": g.get("title"), "melody": g.get("melody"), "notes": g.get("notes"),
         "verse_count": len(g["verses"])}
        for g in d.get("gezangen", [])
    ]
    return out


@app.get("/api/psalmen/{berijming}/gezangen/{nummer}")
def get_gezang(
    request: Request,
    berijming: str = PathParam(..., description="Berijming, bijv. `1773`"),
    nummer: int = PathParam(..., ge=1, description="Nummer van het gezang (1-12: Tien Geboden, Lofzang van Maria, ...)"),
    verzen: Optional[str] = Query(None, description="Alleen deze verzen, bijv. `1,3` of `2-4`"),
    x_api_key: Optional[str] = Security(optional_api_key_header),
):
    """Een van de Enige Gezangen (achter de psalmen), alle verzen of een selectie."""
    ensure_paid_access(request, x_api_key)
    key, d = _get_berijming(berijming)
    items = {g["number"]: g for g in d.get("gezangen", [])}
    if nummer not in items:
        raise HTTPException(status_code=404, detail="Gezang niet gevonden")
    return bronnen.song_out(key, "gezang", items[nummer], _verse_selection(verzen))


@app.get("/api/psalmen/{berijming}/gezangen/{nummer}/{vers}")
def get_gezang_vers(
    request: Request,
    berijming: str = PathParam(..., description="Berijming, bijv. `1773`"),
    nummer: int = PathParam(..., ge=1, description="Nummer van het gezang"),
    vers: int = PathParam(..., ge=1, description="Versnummer"),
    x_api_key: Optional[str] = Security(optional_api_key_header),
):
    """Eén vers van een gezang."""
    ensure_paid_access(request, x_api_key)
    key, d = _get_berijming(berijming)
    items = {g["number"]: g for g in d.get("gezangen", [])}
    if nummer not in items:
        raise HTTPException(status_code=404, detail="Gezang niet gevonden")
    out = bronnen.song_out(key, "gezang", items[nummer], [vers])
    if not out["verses"]:
        raise HTTPException(status_code=404, detail="Vers niet gevonden")
    return out


@app.get("/api/psalmen/{berijming}/{psalm}")
def get_psalm(
    request: Request,
    berijming: str = PathParam(..., description="Berijming, bijv. `1773`"),
    psalm: int = PathParam(..., ge=1, le=150, description="Psalmnummer 1-150"),
    verzen: Optional[str] = Query(None, description="Alleen deze verzen, bijv. `1,5` of `2-4` (vers 0 = voorzang van psalm 18)"),
    x_api_key: Optional[str] = Security(optional_api_key_header),
):
    """
    Een berijmde psalm: opschrift, melodie-aanwijzing ('Stem ...') en de
    verzen (strofen), elk als `lines` en als `text` met regeleinden. `pauze`
    geeft de PAUZE-aanwijzing van de uitgave na dat vers.
    """
    ensure_paid_access(request, x_api_key)
    key, d = _get_berijming(berijming)
    items = {p["number"]: p for p in d.get("psalms", [])}
    if psalm not in items:
        raise HTTPException(status_code=404, detail="Psalm niet gevonden")
    return bronnen.song_out(key, "psalm", items[psalm], _verse_selection(verzen))


@app.get("/api/psalmen/{berijming}/{psalm}/{vers}")
def get_psalm_vers(
    request: Request,
    berijming: str = PathParam(..., description="Berijming, bijv. `1773`"),
    psalm: int = PathParam(..., ge=1, le=150, description="Psalmnummer 1-150"),
    vers: int = PathParam(..., ge=0, description="Versnummer (0 = voorzang van psalm 18)"),
    x_api_key: Optional[str] = Security(optional_api_key_header),
):
    """Eén vers van een berijmde psalm, bijv. `/api/psalmen/1773/42/1`."""
    ensure_paid_access(request, x_api_key)
    key, d = _get_berijming(berijming)
    items = {p["number"]: p for p in d.get("psalms", [])}
    if psalm not in items:
        raise HTTPException(status_code=404, detail="Psalm niet gevonden")
    out = bronnen.song_out(key, "psalm", items[psalm], [vers])
    if not out["verses"]:
        raise HTTPException(status_code=404, detail="Vers niet gevonden")
    return out

@app.on_event("startup")
def _startup_billing_mongo():
    config_error = billing_db.mongo_config_error()
    if config_error:
        logging.warning("%s", config_error)
        return
    try:
        billing_db.ensure_billing_indexes()
        source = billing_db.get_mongo_uri_source() or "MONGODB_URI"
        logging.info("MongoDB billing indexes OK (%s, via %s)", billing_db.get_mongo_db_name(), source)
    except Exception as e:
        logging.exception("MongoDB index-init mislukt: %s", e)


def _require_mongo_configured():
    config_error = billing_db.mongo_config_error()
    if config_error:
        raise HTTPException(
            status_code=503,
            detail=config_error,
        )


def is_valid_key_in_db(key: str):
    if not billing_db.get_mongo_uri():
        return False
    try:
        billing_db.ensure_billing_indexes()
        db = billing_db.get_billing_db()
        return billing_db.mongo_find_active_api_key_by_secret(db, key) is not None
    except Exception as e:
        logging.warning("is_valid_key_in_db: %s", e)
        return False


def verify_api_key(key: str = Security(api_key_header)):
    _require_mongo_configured()
    if not is_valid_key_in_db(key):
        raise HTTPException(status_code=403, detail="Ongeldige of verlopen sleutel")


def _request_client_ip(request: Request) -> str:
    return tiers.client_ip(request)


def _route_minute_limit(path: str) -> int:
    path = _quota_path(path)
    if path in FREE_ROUTE_LIMITS_PER_MINUTE:
        return FREE_ROUTE_LIMITS_PER_MINUTE[path]
    return 30


# Developer keys: the owner's own projects, which must not be billed or
# quota-limited. Comma-separated secrets in INTERNAL_API_KEYS (set in Render,
# never committed). Works for new keys and for an existing paid key, which then
# keeps working after its Stripe subscription is cancelled. Only send these from
# server code, never from a browser or app bundle.
INTERNAL_API_KEYS = tuple(k.strip() for k in os.getenv("INTERNAL_API_KEYS", "").split(",") if k.strip())


def _is_internal_key(key: Optional[str]) -> bool:
    if not key or not INTERNAL_API_KEYS:
        return False
    return any(hmac.compare_digest(key, k) for k in INTERNAL_API_KEYS)


# The owner's own accounts (SHA-256 of the lower-cased e-mail). The API key on
# such an account is a developer key: no subscription, no limits. Every other
# account pays as usual. Checkout and portal are closed for these addresses, so
# nobody else can use them to obtain or manage the owner's key.
OWNER_EMAIL_HASHES = frozenset({
    "27aa6787b851c4b73dd14c4e573d004c5bd1c3408bc6d288d643ac8363e7ca55",
    "9c572136d575203609066f7f1f322e572e53a41ed4c752faab5de40444ad491a",
})


def _is_owner_email(email: Optional[str]) -> bool:
    digest = hashlib.sha256(str(email or "").strip().lower().encode("utf-8")).hexdigest()
    return digest in OWNER_EMAIL_HASHES


def _reject_owner_email(email: Optional[str]) -> None:
    if _is_owner_email(email):
        raise HTTPException(status_code=403, detail="Dit account heeft geen abonnement nodig.")


def _usage_db():
    """Billing DB when MongoDB is configured, else None (memory counters)."""
    if billing_db.mongo_config_error():
        return None
    try:
        db = billing_db.get_billing_db()
        tiers.ensure_usage_indexes(db)
        return db
    except Exception:
        return None


def _lookup_key(key: str) -> dict:
    """Plan for an API key, cached briefly. Raises 403 for unknown or revoked keys."""
    info = tiers.cached_key_info(key)
    if info is not None:
        if info.get("invalid"):
            raise HTTPException(status_code=403, detail="Ongeldige of ingetrokken API-sleutel")
        return info
    _require_mongo_configured()
    billing_db.ensure_billing_indexes()
    db = billing_db.get_billing_db()
    doc = billing_db.mongo_find_api_key_by_secret(db, key)
    if not doc or doc.get("revoked"):
        tiers.store_key_info(key, {"invalid": True})
        billing_trace("ensure_paid_access: geweigerd ongeldige_sleutel", api_key=_mask_api_key_for_log(key))
        raise HTTPException(status_code=403, detail="Ongeldige of ingetrokken API-sleutel")
    subscription = billing_db.mongo_find_latest_subscription_by_api_key_id(db, doc["_id"])
    info = {
        "id": str(doc["_id"]),
        "email": doc.get("user_email"),
        "plan": tiers.PLAN_INTERNAL if _is_owner_email(doc.get("user_email")) else tiers.plan_from_subscription(subscription),
    }
    tiers.store_key_info(key, info)
    return info


def _upgrade_hint(plan: str) -> str:
    base = public_base_url().rstrip("/")
    if plan in (tiers.PLAN_ANON, tiers.PLAN_FREE):
        return f"Upgrade naar Hobby of Pro op {base}/#pricing voor meer requests."
    if plan == tiers.PLAN_HOBBY:
        return f"Upgrade naar Pro op {base}/#pricing voor {tiers.DAILY_LIMITS[tiers.PLAN_PRO]:,} requests per dag.".replace(",", ".")
    return "Neem contact op bij structureel hogere load."


def request_plan(request: Request) -> str:
    """Plan resolved by ensure_paid_access for this request (anon when billing is off)."""
    return getattr(request.state, "plan", tiers.PLAN_PRO if not BILLING_ENFORCED else tiers.PLAN_ANON)


def ensure_paid_access(request: Request, key: Optional[str], premium: bool = False) -> None:
    """
    Resolve the caller's plan, enforce its per-minute and daily quota and, for
    premium endpoints, require Pro. Sets request.state.plan / quota info, which
    the middleware turns into X-Plan and X-RateLimit-* headers.
    """
    if _is_internal_key(key):
        request.state.plan = tiers.PLAN_INTERNAL
        return
    if not BILLING_ENFORCED:
        request.state.plan = tiers.PLAN_PRO
        return

    if key:
        info = _lookup_key(key)
        plan = info["plan"]
        if plan == tiers.PLAN_INTERNAL:
            request.state.plan = plan
            return
        subject = f"key:{info['id']}"
    else:
        info = None
        plan = tiers.PLAN_ANON
        subject = f"ip:{tiers.client_ip(request)}"
    request.state.plan = plan

    if premium and plan not in tiers.PREMIUM_PLANS:
        raise HTTPException(
            status_code=402,
            detail=(
                "Dit endpoint (commentaren en kanttekeningen) is onderdeel van BijbelAPI Pro. "
                f"Bekijk de plannen op {public_base_url().rstrip('/')}/#pricing."
            ),
        )

    path = _quota_path(str(request.url.path))
    minute_limit = _route_minute_limit(path) * tiers.MINUTE_MULTIPLIER[plan]
    if tiers.incr_minute(subject, path) > minute_limit:
        raise HTTPException(
            status_code=429,
            detail=f"Limiet bereikt: {minute_limit} requests per minuut voor dit endpoint ({tiers.PLAN_LABELS[plan]}-plan). {_upgrade_hint(plan)}",
        )

    daily_limit = tiers.DAILY_LIMITS[plan]
    db = _usage_db()
    count = tiers.incr_daily(db, subject)
    request.state.quota_limit = daily_limit
    request.state.quota_remaining = max(0, daily_limit - count)
    if info is not None:
        tiers.maybe_send_quota_warning(db, info, count, daily_limit, public_base_url())
    if count > daily_limit:
        billing_trace("daglimiet_bereikt", plan=plan, count=count, limiet=daily_limit, path=path)
        raise HTTPException(
            status_code=429,
            detail=f"Daglimiet bereikt ({daily_limit} requests per dag, {tiers.PLAN_LABELS[plan]}-plan). {_upgrade_hint(plan)}",
        )
    if BILLING_TRACE_REQUESTS and key:
        billing_trace("ensure_paid_access: ok", path=path, api_key=_mask_api_key_for_log(key), plan=plan)

@app.get("/secure-data", include_in_schema=False)
@limiter.limit("10/minute")
def secure_data(request: Request, _: str = Depends(verify_api_key)):
    return {"message": "Je bent geauthenticeerd!"}
# --- einde authenticatie ---

# Import parsing modules
from parsing.reference_parser import ReferenceParser
from pydantic import BaseModel

# Pydantic models for parsing requests
class ParseRequest(BaseModel):
    reference: str
    version: str = DEFAULT_TRANSLATION

class ParseMultipleRequest(BaseModel):
    references: list[str]
    version: str = DEFAULT_TRANSLATION


class CheckoutSessionRequest(BaseModel):
    email: str
    plan: str = "pro_monthly"


class PortalSessionRequest(BaseModel):
    email: str

# Parsing endpoints
@app.post("/api/parse/reference")
def parse_reference(request: Request, parse_req: ParseRequest, x_api_key: Optional[str] = Security(optional_api_key_header)):
    """Parse a single Bible reference with complex parsing support."""
    try:
        ensure_paid_access(request, x_api_key)
        version_key = resolve_version_key(parse_req.version)
        parser = ReferenceParser(all_versions=all_versions, version=version_key)
        result = parser.parse(parse_req.reference, version_key)
        return result
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/parse/reference/{reference}")
def parse_single_reference(request: Request, reference: str, version: str = DEFAULT_TRANSLATION, x_api_key: Optional[str] = Security(optional_api_key_header)):
    """Parse a single Bible reference via GET request."""
    try:
        ensure_paid_access(request, x_api_key)
        version_key = resolve_version_key(version)
        parser = ReferenceParser(all_versions=all_versions, version=version_key)
        result = parser.parse(reference, version_key)
        return result
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/parse/references")
def parse_multiple_references(request: Request, parse_req: ParseMultipleRequest, x_api_key: Optional[str] = Security(optional_api_key_header)):
    """Parse multiple Bible references with complex parsing support."""
    try:
        ensure_paid_access(request, x_api_key)
        version_key = resolve_version_key(parse_req.version)
        parser = ReferenceParser(all_versions=all_versions, version=version_key)
        results = []
        for reference in parse_req.references:
            result = parser.parse(reference, version_key)
            results.append(result)
        return {"references": results}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


def get_price_id_for_plan(plan: str) -> str:
    plan_map = {
        "pro_monthly": STRIPE_PRICE_ID_PRO_MONTHLY,
        "pro_yearly": STRIPE_PRICE_ID_PRO_YEARLY,
        "hobby_monthly": STRIPE_PRICE_ID_HOBBY_MONTHLY,
    }
    price_id = plan_map.get(plan)
    if not price_id:
        raise HTTPException(status_code=400, detail="Onbekend of niet geconfigureerd prijsplan")
    return price_id


def _ensure_local_billing_debug_access(request: Request) -> None:
    if not DEBUG_BILLING:
        raise HTTPException(status_code=404, detail="Niet gevonden")
    host = _request_client_ip(request)
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise HTTPException(status_code=403, detail="Alleen lokaal beschikbaar")


def record_processed_event(event_id: str, event_type: str) -> bool:
    """True wanneer event al eerder verwerkt is."""
    _require_mongo_configured()
    billing_db.ensure_billing_indexes()
    db = billing_db.get_billing_db()
    return billing_db.mongo_record_webhook_event(db, event_id, event_type)


@app.post("/billing/checkout-session", include_in_schema=False)
@limiter.limit("10/minute")
def create_checkout_session(request: Request, payload: CheckoutSessionRequest):
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe is niet geconfigureerd")
    _reject_owner_email(payload.email)
    price_id = get_price_id_for_plan(payload.plan)
    billing_trace(
        "checkout_session:start",
        email=_mask_email_for_log(payload.email),
        plan=payload.plan,
        price_id=price_id,
    )
    try:
        session = stripe.checkout.Session.create(
            mode="subscription",
            payment_method_types=["card"],
            line_items=[{"price": price_id, "quantity": 1}],
            customer_email=payload.email,
            metadata={"plan": payload.plan},
            success_url=f"{APP_BASE_URL.rstrip('/')}/?checkout=success&session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{APP_BASE_URL.rstrip('/')}/?checkout=cancelled",
        )
        logging.info(f"Stripe checkout session created: id={session.id} email={payload.email} plan={payload.plan}")
        billing_trace(
            "checkout_session:stripe_ok",
            stripe_session_id=session.id,
            email=_mask_email_for_log(payload.email),
            plan=payload.plan,
            heeft_checkout_url=bool(session.url),
        )
        return {"checkout_url": session.url, "session_id": session.id}
    except Exception as exc:
        billing_trace(
            "checkout_session:stripe_fout",
            email=_mask_email_for_log(payload.email),
            plan=payload.plan,
            fout=str(exc)[:300],
        )
        logging.exception(f"Stripe checkout failed for email={payload.email} plan={payload.plan}")
        raise HTTPException(status_code=400, detail=f"Stripe checkout mislukt: {exc}")


PORTAL_MESSAGE = (
    "Als dit e-mailadres bij ons bekend is, ontvang je binnen enkele minuten een e-mail "
    "met een link naar het klantportaal."
)
_PORTAL_COOLDOWN_SECONDS = 120
_portal_last_sent: dict[str, float] = {}


def _send_portal_link(email: str) -> None:
    """Mail a Stripe portal link to the address itself; never hand it to the caller."""
    try:
        customers = stripe.Customer.list(email=email, limit=1)
        if not customers.data:
            billing_trace("portal_session:geen_stripe_klant", email=_mask_email_for_log(email))
            return
        portal = stripe.billing_portal.Session.create(
            customer=customers.data[0].id,
            return_url=APP_BASE_URL.rstrip("/"),
        )
        tiers.send_email(
            email,
            "Je link naar het BijbelAPI-klantportaal",
            (
                "Hoi,\n\nVia deze link beheer je je BijbelAPI-abonnement en facturen:\n"
                f"{portal.url}\n\nDe link is maar kort geldig. Verlopen? Vraag op de website een nieuwe aan.\n"
                "Heb je dit niet zelf aangevraagd, dan hoef je niets te doen.\n\nGroet,\nBijbelAPI"
            ),
            background=False,
        )
    except Exception:
        logging.exception("Stripe portal e-mail failed")


@app.post("/billing/portal-session", include_in_schema=False)
@limiter.limit("10/minute")
def create_portal_session(request: Request, payload: PortalSessionRequest, background_tasks: BackgroundTasks):
    """
    Anyone can type any address here, so the portal link only goes to that inbox.
    The answer is the same whether or not the address is a customer.
    """
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe is niet geconfigureerd")
    email = payload.email.strip()
    billing_trace("portal_session:start", email=_mask_email_for_log(email))
    _reject_owner_email(email)
    if not tiers.email_configured():
        raise HTTPException(status_code=503, detail="Het klantportaal is tijdelijk niet beschikbaar.")
    now = time.time()
    if now - _portal_last_sent.get(email.lower(), 0) >= _PORTAL_COOLDOWN_SECONDS:
        if len(_portal_last_sent) > 5000:
            _portal_last_sent.clear()
        _portal_last_sent[email.lower()] = now
        background_tasks.add_task(_send_portal_link, email)
    return {"message": PORTAL_MESSAGE}


@app.get("/billing/checkout-success", include_in_schema=False)
@limiter.limit("30/minute")
def billing_checkout_success(request: Request, session_id: str = Query(..., min_length=10, max_length=200)):
    """Poll na redirect van Stripe: levert API-sleutel zodra webhook + Mongo klaar zijn."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe is niet geconfigureerd")
    sid = session_id.strip()
    if not sid.startswith("cs_"):
        raise HTTPException(status_code=400, detail="Ongeldige checkout-sessie")
    billing_trace("checkout_success:poll_start", session_id_tail=sid[-14:])
    try:
        sess = stripe.checkout.Session.retrieve(sid)
    except Exception as exc:
        logging.warning("checkout-success retrieve failed: %s", exc)
        billing_trace("checkout_success:stripe_retrieve_fout", session_id_tail=sid[-14:], fout=str(exc)[:180])
        raise HTTPException(status_code=400, detail="Sessie niet gevonden of verlopen")
    plain = _stripe_to_plain(sess)
    if not isinstance(plain, dict):
        raise HTTPException(status_code=500, detail="Kon Stripe-sessie niet verwerken")
    if plain.get("mode") != "subscription":
        raise HTTPException(status_code=400, detail="Geen abonnements-checkout")
    if plain.get("payment_status") != "paid" or plain.get("status") != "complete":
        billing_trace(
            "checkout_success:nog_niet_betaald_of_complete",
            payment_status=str(plain.get("payment_status")),
            status=str(plain.get("status")),
            session_id_tail=sid[-14:],
        )
        return {
            "ready": False,
            "message": "Betaling nog niet afgerond. Vernieuw over een moment.",
        }
    email = _checkout_session_email(plain)
    if not email:
        billing_trace("checkout_success:geen_email_op_sessie", session_id_tail=sid[-14:])
        raise HTTPException(status_code=400, detail="Geen e-mailadres op de sessie")
    _require_mongo_configured()
    billing_db.ensure_billing_indexes()
    db = billing_db.get_billing_db()
    api_key_obj = billing_db.mongo_find_api_key_by_email(db, email)
    if not api_key_obj:
        billing_trace("checkout_success:api_key_nog_niet_gekoppeld", email=_mask_email_for_log(email))
        return {
            "ready": False,
            "message": "Je betaling wordt gekoppeld. Vernieuw over enkele seconden.",
        }
    sub = billing_db.mongo_find_latest_subscription_by_api_key_id(db, api_key_obj["_id"])
    active = bool(sub and sub.get("status") in {"active", "trialing"})
    if not active:
        billing_trace(
            "checkout_success:abonnement_nog_niet_actief",
            email=_mask_email_for_log(email),
            status=(sub or {}).get("status"),
        )
        return {
            "ready": False,
            "message": "Abonnement wordt nog geactiveerd. Vernieuw over enkele seconden.",
        }
    billing_trace(
        "checkout_success:ready",
        email=_mask_email_for_log(email),
        plan=(sub or {}).get("plan_name"),
        session_id_tail=sid[-14:],
    )
    return {
        "ready": True,
        "api_key": api_key_obj["api_key"],
        "email_masked": _mask_email_public(str(email)),
        "billing_email": str(email),
        "plan": sub.get("plan_name") if sub else None,
    }


def _developer_status() -> dict:
    return {
        "active": True,
        "plan": "developer",
        "tier": tiers.PLAN_PRO,
        "daily_request_limit": None,
        "status": "active",
        "email_masked": "",
    }


@app.get("/billing/status", include_in_schema=False)
@limiter.limit("30/minute")
def billing_status(request: Request, key: str = Security(api_key_header)):
    billing_trace("billing_status:request", api_key=_mask_api_key_for_log(key))
    if _is_internal_key(key):
        return _developer_status()
    _require_mongo_configured()
    billing_db.ensure_billing_indexes()
    db = billing_db.get_billing_db()
    api_key = billing_db.mongo_find_api_key_by_secret(db, key)
    if not api_key:
        billing_trace("billing_status:onbekende_sleutel", api_key=_mask_api_key_for_log(key))
        raise HTTPException(status_code=404, detail="API-sleutel niet gevonden")
    if _is_owner_email(api_key.get("user_email")):
        return _developer_status()
    subscription = billing_db.mongo_find_latest_subscription_by_api_key_id(db, api_key["_id"])
    if not subscription:
        billing_trace(
            "billing_status:geen_subscription_row",
            email=_mask_email_for_log(api_key.get("user_email")),
        )
        return {
            "active": False,
            "plan": "free",
            "tier": tiers.PLAN_FREE,
            "daily_request_limit": tiers.DAILY_LIMITS[tiers.PLAN_FREE],
            "status": "inactive",
            "email_masked": _mask_email_public(str(api_key.get("user_email") or "")),
        }
    cpe = subscription.get("current_period_end")
    raw_email = str(api_key.get("user_email") or "")
    body = {
        "active": subscription.get("status") in {"active", "trialing"},
        "plan": subscription.get("plan_name"),
        "tier": tiers.plan_from_subscription(subscription),
        "daily_request_limit": tiers.DAILY_LIMITS[tiers.plan_from_subscription(subscription)],
        "status": subscription.get("status"),
        "current_period_end": cpe.isoformat() if hasattr(cpe, "isoformat") else (cpe if isinstance(cpe, str) else None),
        "email_masked": _mask_email_public(raw_email) if raw_email else "",
    }
    billing_trace(
        "billing_status:response",
        email=_mask_email_for_log(api_key.get("user_email")),
        active=body["active"],
        plan=body["plan"],
        status=body["status"],
    )
    return body


@app.get("/billing/plans", include_in_schema=False)
@limiter.limit("30/minute")
def billing_plans(request: Request):
    L = tiers.DAILY_LIMITS
    return {
        "currency": "eur",
        "anon": {
            "price_monthly": 0,
            "daily_request_limit": L[tiers.PLAN_ANON],
            "requires_api_key": False,
            "premium": False,
            "description": "Gratis, zonder sleutel, per IP-adres.",
        },
        "hobby_monthly": {
            "price_monthly": 4.99,
            "available": bool(STRIPE_PRICE_ID_HOBBY_MONTHLY),
            "daily_request_limit": L[tiers.PLAN_HOBBY],
            "requires_api_key": True,
            "premium": False,
        },
        "pro_monthly": {
            "price_monthly": 9.99,
            "available": bool(STRIPE_PRICE_ID_PRO_MONTHLY),
            "daily_request_limit": L[tiers.PLAN_PRO],
            "requires_api_key": True,
            "premium": True,
        },
        "pro_yearly": {
            "price_yearly": 99.99,
            "available": bool(STRIPE_PRICE_ID_PRO_YEARLY),
            "daily_request_limit": L[tiers.PLAN_PRO],
            "requires_api_key": True,
            "premium": True,
        },
        "premium_endpoints": ["/api/commentary", "/api/study"],
        "unpaid_search_cap": tiers.UNPAID_SEARCH_CAP,
        "developer_accounts": True,
        "billing_enforced": BILLING_ENFORCED,
    }


def _stripe_to_plain(value: Any) -> Any:
    """Stripe Webhook.construct_event returns nested StripeObject; normalize for dict-style .get()."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_stripe_to_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _stripe_to_plain(v) for k, v in value.items()}
    raw = getattr(value, "_data", None)
    if isinstance(raw, dict):
        return {k: _stripe_to_plain(v) for k, v in raw.items()}
    return value


def _normalize_stripe_expandable_id(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, str):
        return val
    if isinstance(val, dict) and val.get("id"):
        return str(val["id"])
    return None


def _webhook_subscription_id_from_object(data: dict) -> Optional[str]:
    """Resolve Stripe subscription id from webhook object; never use invoice id as subscription id."""
    if not isinstance(data, dict):
        return None
    obj = data.get("object")
    sub = _normalize_stripe_expandable_id(data.get("subscription"))
    if sub:
        return sub
    if obj == "subscription":
        return _normalize_stripe_expandable_id(data.get("id"))
    if obj == "invoice" and data.get("id") and STRIPE_SECRET_KEY:
        try:
            inv = stripe.Invoice.retrieve(str(data["id"]))
            inv_plain = _stripe_to_plain(inv)
            if isinstance(inv_plain, dict):
                return _normalize_stripe_expandable_id(inv_plain.get("subscription"))
        except Exception as ex:
            billing_trace("stripe_webhook:invoice_subscription_lookup", err=str(ex)[:200])
        return None
    return None


def _mask_email_public(email: str) -> str:
    if not email or "@" not in email:
        return ""
    local, _, domain = email.partition("@")
    if not local:
        return f"***@{domain}"
    if len(local) <= 2:
        return f"{local[0]}***@{domain}"
    return f"{local[0]}***{local[-1]}@{domain}"


def _checkout_session_email(data: dict) -> Optional[str]:
    """Stripe zet niet altijd `customer_email`; val terug op customer_details.email."""
    if not isinstance(data, dict):
        return None
    em = data.get("customer_email")
    if em:
        return str(em)
    details = data.get("customer_details")
    if isinstance(details, dict) and details.get("email"):
        return str(details["email"])
    return None


@app.post("/stripe/webhook", include_in_schema=False)
@limiter.limit("500/minute")
async def stripe_webhook(request: Request):
    if not STRIPE_WEBHOOK_SECRET:
        raise HTTPException(status_code=500, detail="STRIPE_WEBHOOK_SECRET ontbreekt")
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature")
    try:
        event = stripe.Webhook.construct_event(
            payload, sig_header, STRIPE_WEBHOOK_SECRET
        )
    except Exception as e:
        billing_trace("stripe_webhook:handtekening_mislukt", fout=str(e)[:200])
        logging.warning(f"Stripe webhook signature verify failed: {e}")
        raise HTTPException(status_code=400, detail=str(e))

    event = _stripe_to_plain(event)
    if not isinstance(event, dict):
        raise HTTPException(status_code=500, detail="Ongeldig Stripe event-formaat")

    _require_mongo_configured()
    billing_db.ensure_billing_indexes()
    db = billing_db.get_billing_db()

    event_id = event.get("id")
    event_type = event.get("type")
    if not event_id or not event_type:
        raise HTTPException(status_code=400, detail="Ongeldig Stripe event")
    logging.info(f"Stripe webhook received: id={event_id} type={event_type}")
    billing_trace("stripe_webhook:parsed", event_id=event_id, event_type=event_type)
    if record_processed_event(event_id, event_type):
        billing_trace("stripe_webhook:duplicate_skip", event_id=event_id, event_type=event_type)
        return {"status": "al_verwerkt"}

    data = event.get("data", {}).get("object", {})
    if not isinstance(data, dict):
        data = {}

    stripe_customer_id = data.get("customer")
    if isinstance(stripe_customer_id, dict) and stripe_customer_id.get("id"):
        stripe_customer_id = stripe_customer_id["id"]
    stripe_subscription_id = _webhook_subscription_id_from_object(data)

    billing_trace(
        "stripe_webhook:object_samenvatting",
        event_type=event_type,
        object_type=data.get("object"),
        object_id=data.get("id"),
        mode=data.get("mode"),
        heeft_customer=bool(stripe_customer_id),
        heeft_subscription_id=bool(stripe_subscription_id),
    )

    email: Optional[str] = None
    if event_type == "checkout.session.completed":
        email = _checkout_session_email(data)
        if not email and stripe_customer_id and isinstance(stripe_customer_id, str) and STRIPE_SECRET_KEY:
            billing_trace(
                "stripe_webhook:checkout_email_uit_customer_halen",
                customer_tail=stripe_customer_id[-12:],
            )
            try:
                cust = stripe.Customer.retrieve(stripe_customer_id)
                email = getattr(cust, "email", None) or None
                if email:
                    billing_trace(
                        "stripe_webhook:email_via_customer_ok",
                        email=_mask_email_for_log(str(email)),
                    )
            except Exception as ex:
                billing_trace("stripe_webhook:customer_retrieve_fout", err=str(ex)[:200])

    plan_name = "pro"
    stripe_price_id = None
    items: list[Any] = []
    items_obj = data.get("items")
    if isinstance(items_obj, dict):
        items = list(items_obj.get("data") or [])
    elif isinstance(items_obj, list):
        items = list(items_obj)
    if not items:
        line_obj = data.get("line_items")
        if isinstance(line_obj, dict):
            items = list(line_obj.get("data") or [])
        elif isinstance(line_obj, list):
            items = list(line_obj)
    if items and isinstance(items[0], dict):
        price_obj = items[0].get("price")
        if isinstance(price_obj, dict):
            stripe_price_id = price_obj.get("id")
        elif isinstance(price_obj, str):
            stripe_price_id = price_obj
        if stripe_price_id and stripe_price_id == STRIPE_PRICE_ID_PRO_YEARLY:
            plan_name = "pro_yearly"
        elif stripe_price_id and stripe_price_id == STRIPE_PRICE_ID_HOBBY_MONTHLY:
            plan_name = "hobby_monthly"
        else:
            plan_name = "pro_monthly"

    md = data.get("metadata")
    if isinstance(md, dict):
        mp = md.get("plan")
        if mp in BIJBELAPI_PLANS:
            plan_name = mp
            if not stripe_price_id:
                stripe_price_id = {
                    "pro_yearly": STRIPE_PRICE_ID_PRO_YEARLY,
                    "hobby_monthly": STRIPE_PRICE_ID_HOBBY_MONTHLY,
                }.get(mp, STRIPE_PRICE_ID_PRO_MONTHLY) or None

    # Dit Stripe-account is gedeeld met BijbelStudie: elke BijbelStudie Pro-checkout
    # komt hier ook binnen. Alleen sessies uit create_checkout_session hierboven
    # dragen metadata.plan; zonder die guard kreeg elke BijbelStudie-abonnee een
    # actieve API-key.
    is_own_checkout = isinstance(md, dict) and md.get("plan") in BIJBELAPI_PLANS

    if event_type == "checkout.session.completed" and not is_own_checkout:
        billing_trace(
            "stripe_webhook:checkout_niet_van_bijbelapi",
            session_id=data.get("id"),
        )
    elif event_type == "checkout.session.completed":
        if not email:
            billing_trace(
                "stripe_webhook:checkout_completed_GEEN_EMAIL",
                session_id=data.get("id"),
                customer_id=str(stripe_customer_id) if stripe_customer_id else "",
            )
        else:
            billing_trace(
                "stripe_webhook:checkout_verwerken",
                email=_mask_email_for_log(email),
                plan_name=plan_name,
                price_id=stripe_price_id or "(onbekend)",
                subscription_id_tail=str(stripe_subscription_id)[-14:] if stripe_subscription_id else "",
            )
            api_key_obj = billing_db.mongo_find_api_key_by_email(db, email)
            is_new_key = api_key_obj is None
            if not api_key_obj:
                api_key_obj = billing_db.mongo_insert_api_key(db, email, str(uuid.uuid4()), True)
            else:
                billing_db.mongo_set_api_key_active_by_email(db, email, True)
                api_key_obj = billing_db.mongo_find_api_key_by_email(db, email)

            billing_db.mongo_upsert_subscription_after_checkout(
                db,
                api_key_obj["_id"],
                stripe_customer_id,
                stripe_subscription_id,
                stripe_price_id,
                plan_name,
            )
            sub_after = billing_db.mongo_find_latest_subscription_by_api_key_id(db, api_key_obj["_id"])
            billing_trace(
                "stripe_webhook:checkout_db_ok",
                email=_mask_email_for_log(email),
                nieuwe_api_key=is_new_key,
                api_key_id=str(api_key_obj["_id"]),
                subscription_status=(sub_after or {}).get("status", ""),
            )

    elif event_type in {"customer.subscription.updated", "invoice.paid"}:
        billing_trace(
            "stripe_webhook:subscription_actief_houden",
            event_type=event_type,
            subscription_id_tail=str(stripe_subscription_id)[-14:] if stripe_subscription_id else "",
        )
        if stripe_subscription_id:
            subscription = billing_db.mongo_find_subscription_by_stripe_sub_id(db, stripe_subscription_id)
            if subscription:
                update_fields: dict[str, Any] = {"status": "active", "updated_at": datetime.utcnow()}
                # Plan switch through the Stripe portal (Hobby <-> Pro).
                known_prices = {
                    STRIPE_PRICE_ID_PRO_MONTHLY: "pro_monthly",
                    STRIPE_PRICE_ID_PRO_YEARLY: "pro_yearly",
                    STRIPE_PRICE_ID_HOBBY_MONTHLY: "hobby_monthly",
                }
                known_prices.pop("", None)
                if event_type == "customer.subscription.updated" and stripe_price_id in known_prices:
                    update_fields["plan_name"] = known_prices[stripe_price_id]
                    update_fields["stripe_price_id"] = stripe_price_id
                db.billing_subscriptions.update_one(
                    {"_id": subscription["_id"]},
                    {"$set": update_fields},
                )
                billing_trace(
                    "stripe_webhook:subscription_geüpdatet",
                    db_subscription_id=str(subscription["_id"]),
                )
            else:
                billing_trace(
                    "stripe_webhook:subscription_niet_in_db",
                    subscription_id_tail=str(stripe_subscription_id)[-14:],
                )

    elif event_type in {"invoice.payment_failed", "customer.subscription.deleted"}:
        billing_trace(
            "stripe_webhook:negatieve_gebeurtenis",
            event_type=event_type,
            subscription_id_tail=str(stripe_subscription_id)[-14:] if stripe_subscription_id else "",
        )
        if stripe_subscription_id:
            subscription = billing_db.mongo_find_subscription_by_stripe_sub_id(db, stripe_subscription_id)
            if subscription:
                new_status = "past_due" if event_type == "invoice.payment_failed" else "canceled"
                billing_db.mongo_subscription_set_status(db, stripe_subscription_id, new_status)
                subscription = billing_db.mongo_find_subscription_by_stripe_sub_id(db, stripe_subscription_id)
                api_key_obj = None
                aid = subscription.get("api_key_id") if subscription else None
                if isinstance(aid, ObjectId):
                    api_key_obj = billing_db.mongo_find_api_key_by_id(db, aid)
                    # The key stays usable: without an active subscription it
                    # simply falls back to the free plan.
                    billing_db.mongo_set_api_key_active_by_id(db, aid, True)
                billing_trace(
                    "stripe_webhook:subscription_achterstallig_of_beeindigd",
                    nieuwe_status=new_status,
                    api_key_actief=bool(api_key_obj and event_type != "customer.subscription.deleted"),
                )
            else:
                billing_trace(
                    "stripe_webhook:negatief_event_geen_db_row",
                    subscription_id_tail=str(stripe_subscription_id)[-14:],
                )
    else:
        billing_trace("stripe_webhook:geen_handler_voor_event_type", event_type=event_type)

    tiers.forget_key_info()
    billing_trace("stripe_webhook:klaar", event_id=event_id, event_type=event_type)
    return {"status": "succes"}


@app.get("/billing/debug/config", include_in_schema=False)
@limiter.limit("30/minute")
def billing_debug_config(request: Request):
    """
    Local debug endpoint for Stripe configuration checks.
    Enabled only when DEBUG_BILLING=true and localhost access.
    """
    _ensure_local_billing_debug_access(request)
    return {
        "billing_enforced": BILLING_ENFORCED,
        "debug_billing": DEBUG_BILLING,
        "app_base_url": APP_BASE_URL,
        "stripe_secret_key_set": bool(STRIPE_SECRET_KEY),
        "stripe_secret_key_masked": _mask_secret(STRIPE_SECRET_KEY),
        "stripe_webhook_secret_set": bool(STRIPE_WEBHOOK_SECRET),
        "stripe_webhook_secret_masked": _mask_secret(STRIPE_WEBHOOK_SECRET),
        "stripe_price_id_pro_monthly_set": bool(STRIPE_PRICE_ID_PRO_MONTHLY),
        "stripe_price_id_pro_monthly": STRIPE_PRICE_ID_PRO_MONTHLY or "",
        "stripe_price_id_pro_yearly_set": bool(STRIPE_PRICE_ID_PRO_YEARLY),
        "stripe_price_id_pro_yearly": STRIPE_PRICE_ID_PRO_YEARLY or "",
        "mongodb_uri_set": bool(billing_db.get_mongo_uri()),
        "mongodb_db_name": billing_db.get_mongo_db_name(),
    }


@app.get("/billing/debug/ping", include_in_schema=False)
@limiter.limit("60/minute")
def billing_debug_ping(request: Request):
    """
    Lightweight local debug ping for frontend diagnostics.
    Enabled only when DEBUG_BILLING=true and localhost access.
    """
    _ensure_local_billing_debug_access(request)
    return {
        "ok": True,
        "debug_billing": DEBUG_BILLING,
        "billing_enforced": BILLING_ENFORCED,
        "app_base_url": APP_BASE_URL,
    }


@app.get("/billing/debug/email-status", include_in_schema=False)
@limiter.limit("30/minute")
def billing_debug_email_status(request: Request, email: str):
    """
    Local debug endpoint: inspect API key/subscription state for email.
    Enabled only when DEBUG_BILLING=true and localhost access.
    """
    _ensure_local_billing_debug_access(request)
    _require_mongo_configured()
    billing_db.ensure_billing_indexes()
    db = billing_db.get_billing_db()
    api_key = billing_db.mongo_find_api_key_by_email(db, email)
    if not api_key:
        return {"email": email, "exists": False}
    subscription = billing_db.mongo_find_latest_subscription_by_api_key_id(db, api_key["_id"])
    cpe = (subscription or {}).get("current_period_end")
    return {
        "email": email,
        "exists": True,
        "api_key_active": bool(api_key.get("active")),
        "api_key_masked": _mask_secret(api_key.get("api_key", ""), visible=6),
        "subscription": None
        if not subscription
        else {
            "plan_name": subscription.get("plan_name"),
            "status": subscription.get("status"),
            "stripe_customer_id": subscription.get("stripe_customer_id"),
            "stripe_subscription_id": subscription.get("stripe_subscription_id"),
            "stripe_price_id": subscription.get("stripe_price_id"),
            "current_period_end": cpe.isoformat() if hasattr(cpe, "isoformat") else (cpe if isinstance(cpe, str) else None),
        },
    }
