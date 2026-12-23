"""
Plans, daily quotas and usage counters for BijbelAPI.

Plans (cheapest first):
- anon   free plan, no API key: small daily quota per client IP.
- free   same free quota for an API key without an active subscription
         (e.g. after cancelling), counted per key.
- hobby  paid (STRIPE_PRICE_ID_HOBBY_MONTHLY). More requests, no premium data.
- pro    paid (pro_monthly / pro_yearly). Highest quota plus the premium
         endpoints (commentaries and the OpenVertaling study layer).

Daily counters live in MongoDB (collection usage_daily, TTL-cleaned) so they
survive deploys and are shared between instances. Without MongoDB, or when a
write fails, an in-memory fallback is used. Per-minute burst counters stay in
memory and are pruned.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

AMS = ZoneInfo("Europe/Amsterdam")

PLAN_ANON = "anon"
PLAN_FREE = "free"
PLAN_HOBBY = "hobby"
PLAN_PRO = "pro"
PLAN_INTERNAL = "internal"

PAID_PLANS = {PLAN_HOBBY, PLAN_PRO}
PREMIUM_PLANS = {PLAN_PRO, PLAN_INTERNAL}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


# One free plan. FREE_TIER_DAILY_LIMIT was the old name; still honoured.
FREE_DAILY_LIMIT = _env_int("ANON_DAILY_LIMIT", _env_int("FREE_TIER_DAILY_LIMIT", 25))
DAILY_LIMITS: dict[str, int] = {
    PLAN_ANON: FREE_DAILY_LIMIT,
    PLAN_FREE: FREE_DAILY_LIMIT,
    PLAN_HOBBY: _env_int("HOBBY_DAILY_LIMIT", 10000),
    PLAN_PRO: _env_int("PRO_TIER_DAILY_LIMIT", 100000),
}

# Multiplier on the per-route per-minute limits.
MINUTE_MULTIPLIER: dict[str, int] = {
    PLAN_ANON: 1,
    PLAN_FREE: 1,
    PLAN_HOBBY: 10,
    PLAN_PRO: max(2, _env_int("PRO_MINUTE_LIMIT_MULTIPLIER", 30)),
}

# Search results returned without a paid plan (the full list stays a paid feature).
UNPAID_SEARCH_CAP = _env_int("UNPAID_SEARCH_CAP", 100)

PLAN_LABELS = {
    PLAN_ANON: "Gratis",
    PLAN_FREE: "Gratis",
    PLAN_HOBBY: "Hobby",
    PLAN_PRO: "Pro",
    PLAN_INTERNAL: "intern",
}


def plan_from_subscription(subscription: Optional[dict]) -> str:
    """Map the latest billing_subscriptions row to a plan."""
    if not subscription or subscription.get("status") not in {"active", "trialing", "past_due"}:
        return PLAN_FREE
    name = str(subscription.get("plan_name") or "")
    if name.startswith("hobby"):
        return PLAN_HOBBY
    return PLAN_PRO


def today_ams() -> str:
    return datetime.now(AMS).date().isoformat()


def seconds_until_reset() -> int:
    now = datetime.now(AMS)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


# ---------------------------------------------------------------- client IP

def client_ip(request: Any) -> str:
    """
    Real client IP. Render sits behind Cloudflare, which sets True-Client-IP /
    CF-Connecting-IP; those cannot be spoofed by the caller. X-Forwarded-For is
    NOT trusted (Render only appends to whatever the caller sent).
    request.client.host is the proxy there, so it is only the last resort.
    """
    for header in ("true-client-ip", "cf-connecting-ip"):
        value = (request.headers.get(header) or "").strip()
        if value:
            return value
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


# ---------------------------------------------------------------- counters

_mem_lock = threading.Lock()
_mem_daily: dict[str, int] = {}
_mem_minute: dict[tuple[str, int, str], int] = {}
_mem_last_prune = 0.0


def _prune_memory(now: float) -> None:
    global _mem_last_prune
    if now - _mem_last_prune < 60:
        return
    _mem_last_prune = now
    current_bucket = int(now // 60)
    for k in [k for k in _mem_minute if k[1] < current_bucket - 1]:
        _mem_minute.pop(k, None)
    today = today_ams()
    for k in [k for k in _mem_daily if not k.endswith("|" + today)]:
        _mem_daily.pop(k, None)


def incr_daily(db, subject: str) -> int:
    """Increment and return today's count for subject (e.g. 'ip:1.2.3.4', 'key:<id>')."""
    doc_id = f"{subject}|{today_ams()}"
    if db is not None:
        try:
            from pymongo import ReturnDocument

            doc = db.usage_daily.find_one_and_update(
                {"_id": doc_id},
                {
                    "$inc": {"count": 1},
                    "$setOnInsert": {"expires_at": datetime.utcnow() + timedelta(days=3)},
                },
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
            return int(doc.get("count", 1))
        except Exception as exc:  # fall back to memory, never fail the request on this
            logging.warning("usage_daily write failed, using memory counter: %s", exc)
    with _mem_lock:
        _prune_memory(time.time())
        _mem_daily[doc_id] = _mem_daily.get(doc_id, 0) + 1
        return _mem_daily[doc_id]


def incr_minute(subject: str, path: str) -> int:
    now = time.time()
    key = (subject, int(now // 60), path)
    with _mem_lock:
        _prune_memory(now)
        _mem_minute[key] = _mem_minute.get(key, 0) + 1
        return _mem_minute[key]


_indexes_done = False


def ensure_usage_indexes(db) -> None:
    global _indexes_done
    if _indexes_done or db is None:
        return
    try:
        db.usage_daily.create_index("expires_at", expireAfterSeconds=0)
        db.usage_notices.create_index("expires_at", expireAfterSeconds=0)
        _indexes_done = True
    except Exception as exc:
        logging.warning("usage index creation failed: %s", exc)


# ---------------------------------------------------------------- key cache

_key_cache: dict[str, tuple[float, dict]] = {}
_KEY_CACHE_TTL = _env_int("API_KEY_CACHE_SECONDS", 60)


def cached_key_info(secret: str) -> Optional[dict]:
    hit = _key_cache.get(secret)
    if hit and hit[0] > time.time():
        return hit[1]
    return None


def store_key_info(secret: str, info: dict) -> None:
    if len(_key_cache) > 5000:
        _key_cache.clear()
    _key_cache[secret] = (time.time() + _KEY_CACHE_TTL, info)


def forget_key_info(secret: Optional[str] = None) -> None:
    if secret is None:
        _key_cache.clear()
    else:
        _key_cache.pop(secret, None)


# ---------------------------------------------------------------- e-mail

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
EMAIL_FROM = os.getenv("EMAIL_FROM", "BijbelAPI <noreply@bijbelapi.com>").strip()


def email_configured() -> bool:
    return bool(RESEND_API_KEY)


def send_email(to: str, subject: str, text: str, *, background: bool = True) -> bool:
    """Send a plain-text e-mail through Resend. Returns False when not configured."""
    if not RESEND_API_KEY:
        return False

    def _send() -> bool:
        body = json.dumps({"from": EMAIL_FROM, "to": [to], "subject": subject, "text": text}).encode("utf-8")
        req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=body,
            method="POST",
            # Resend's edge rejects urllib's default User-Agent with 403 (error 1010).
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json",
                "User-Agent": "BijbelAPI/1.0 (+https://bijbelapi.com)",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return 200 <= resp.status < 300
        except Exception as exc:
            read = getattr(exc, "read", None)
            detail = read()[:300].decode("utf-8", "replace") if callable(read) else ""
            logging.warning("Resend e-mail to %s failed: %s %s", to.split("@")[-1], exc, detail)
            return False

    if background:
        threading.Thread(target=_send, daemon=True).start()
        return True
    return _send()


def maybe_send_quota_warning(db, key_info: dict, count: int, limit: int, base_url: str) -> None:
    """Once per key per day, mail a Hobby customer when 80% of the daily quota is used."""
    plan = key_info.get("plan")
    email = key_info.get("email")
    if plan != PLAN_HOBBY or not email or not email_configured() or db is None:
        return
    threshold = max(1, int(limit * 0.8))
    if count != threshold:
        return
    notice_id = f"quota80|{key_info.get('id')}|{today_ams()}"
    try:
        db.usage_notices.insert_one({"_id": notice_id, "expires_at": datetime.utcnow() + timedelta(days=3)})
    except Exception:
        return  # already sent today (duplicate key) or db error
    nxt = "Pro (100.000 requests per dag, plus commentaren en kanttekeningen)"
    send_email(
        email,
        "Je hebt 80% van je BijbelAPI-limiet van vandaag gebruikt",
        (
            f"Hoi,\n\nJe API-sleutel heeft vandaag {count} van de {limit} requests gebruikt "
            f"({PLAN_LABELS.get(plan, plan)}-plan). Bij {limit} requests krijg je tot middernacht "
            f"een 429-fout.\n\nGroeit je app? Met {nxt} heb je geen last meer van deze grens:\n"
            f"{base_url.rstrip('/')}/#pricing\n\nGroet,\nBijbelAPI"
        ),
    )
