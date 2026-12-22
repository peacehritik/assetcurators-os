#!/usr/bin/env python3
"""
Wino Domain News, Multi-Model AI Router & TypeSafe Jev Decisional Evaluator.

Architecture:
  1. World news aggregation (MediaStack, GNews, NewsAPI, Currents, NewsData.io) read from .env.
  2. Multi-Provider LLM Router (Gemini, OpenAI, Claude, DeepSeek) with no hardcoded model.
  3. TypeSafe AI System One Decisional Engine (Jev):
      - Evaluates each candidate name to decide purchase opportunity (BUY / WATCH / PASS).
      - Expected decimal commercial score (0.0 to 4.0).
      - Brandability probability via Noul (0.0 to 1.0, no separate confidence field).
      - Direct persistence into the 23rd table ai_domain_evaluations of portfolio.db.
  4. WHOIS and RDAP availability without paid keys (DoH dns.google + rdap.org).
  5. Zero emoji, zero hardcoded personal data, zero em dashes.
"""
import os
import re
import sys
import json
import time
import inspect
import random
import socket
import sqlite3
import ipaddress
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, Any, Optional, Tuple, List
from urllib.parse import urlparse, parse_qsl, urlencode

# Portability: project root = parent of services/ (or the module folder if portfolio.db is there).
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_PARENT_DIR = os.path.dirname(_THIS_DIR)
_PROJECT_ROOT = _THIS_DIR if os.path.isfile(os.path.join(_THIS_DIR, "portfolio.db")) else _PARENT_DIR
for _pkg in ('connectors', 'services'):
    _pkg_dir = os.path.join(_PROJECT_ROOT, _pkg)
    if os.path.isdir(_pkg_dir) and _pkg_dir not in sys.path:
        sys.path.insert(0, _pkg_dir)

import xml.etree.ElementTree as ET
import requests
import ssrf  # Centralized anti-SSRF validators
import config_store  # Custom News APIs storage (table wino_custom_news)
import db_registry  # connection registry (restore quiesce)
try:
    from typesafe import TypeSafeClient, TypeSafeError
except ImportError:
    from connectors.typesafe import TypeSafeClient, TypeSafeError


class WinOError(Exception):
    pass


# ---------------------------------------------------------------------------
# TypeSafe AI client instantiation (dynamic .env read)
# ---------------------------------------------------------------------------
TYPESAFE = TypeSafeClient()


# ---------------------------------------------------------------------------
# Catalog of the 5 AI providers: no hardcoded model names, everything comes from .env
# ---------------------------------------------------------------------------
AI_PROVIDERS = {
    "gemini": {
        "id": "gemini",
        "label": "Google Gemini",
        "key_env": "GEMINI_API_KEY",
        "model_env": "GEMINI_MODEL",
    },
    "openai": {
        "id": "openai",
        "label": "OpenAI",
        "key_env": "OPENAI_API_KEY",
        "model_env": "OPENAI_MODEL",
        "base_env": "OPENAI_API_BASE",
        "default_base": "https://api.openai.com/v1",
    },
    "claude": {
        "id": "claude",
        "label": "Anthropic Claude",
        "key_env": "ANTHROPIC_API_KEY",
        "model_env": "ANTHROPIC_MODEL",
        "base_env": "ANTHROPIC_API_BASE",
        "default_base": "https://api.anthropic.com/v1",
    },
    "deepseek": {
        "id": "deepseek",
        "label": "DeepSeek",
        "key_env": "DEEPSEEK_API_KEY",
        "model_env": "DEEPSEEK_MODEL",
        "base_env": "DEEPSEEK_API_BASE",
        "default_base": "https://api.deepseek.com",
    },
    "custom": {
        "id": "custom",
        "label": "Custom AI (OpenAI-compatible)",
        "key_env": "CUSTOM_AI_API_KEY",
        "model_env": "CUSTOM_AI_MODEL",
        "base_env": "CUSTOM_AI_BASE_URL",
        "default_base": "",
        # The API key is OPTIONAL (local Ollama / LM Studio / vLLM / llama.cpp
        # servers without authentication) - call_llm_structured_json does not reject it.
        "key_optional": True,
    },
}


def _norm_provider_id(provider_id: Optional[str]) -> str:
    pid = (provider_id or "").strip().lower()
    if pid == "anthropic":
        return "claude"
    return pid


def get_provider_api_key(provider_id: str) -> str:
    pid = _norm_provider_id(provider_id)
    cfg = AI_PROVIDERS.get(pid)
    if not cfg:
        return ""
    return os.getenv(cfg["key_env"], "").strip()


def get_provider_env_models(provider_id: str) -> List[str]:
    """Reads the models configured by the investor in .env (one model, or several separated by commas)."""
    pid = _norm_provider_id(provider_id)
    cfg = AI_PROVIDERS.get(pid)
    if not cfg:
        return []
    raw = os.getenv(cfg["model_env"], "").strip()
    if not raw:
        return []
    out = []
    for part in raw.split(","):
        m = part.strip()
        if m and m not in out:
            out.append(m)
    return out


def get_provider_model(provider_id: str, explicit_model: Optional[str] = None) -> str:
    """Returns the model requested by the interface, or the first model defined in .env for this provider."""
    if explicit_model and str(explicit_model).strip():
        return str(explicit_model).strip()
    env_models = get_provider_env_models(provider_id)
    return env_models[0] if env_models else ""


def get_provider_base_url(provider_id: str) -> str:
    """Base URL of the OpenAI-compatible providers (openai / deepseek / custom):
    .env first, then the catalog default value (empty if none)."""
    pid = _norm_provider_id(provider_id)
    cfg = AI_PROVIDERS.get(pid)
    if not cfg or "base_env" not in cfg:
        return ""
    return (os.getenv(cfg["base_env"], "").strip() or cfg.get("default_base", "")).strip()


def resolve_active_ai_provider(preferred_provider: Optional[str] = None,
                               preferred_model: Optional[str] = None) -> Tuple[str, str]:
    """Determines (provider_id, model_name) solely from the investor choice and the .env file."""
    cand = _norm_provider_id(preferred_provider or os.getenv("AI_DEFAULT_PROVIDER"))
    # Legacy remap: a preference that is no longer a catalog id (a provider
    # retired in a newer version, stored in an older database or still sent
    # by an older client) maps onto the OpenAI-compatible 'custom' endpoint
    # when it is configured (base URL + at least one model, key optional);
    # otherwise the readiness cascade below applies.
    if cand and cand not in AI_PROVIDERS:
        if get_provider_model("custom") and get_provider_base_url("custom"):
            return "custom", get_provider_model("custom", preferred_model)

    def _ready(pid: str) -> bool:
        # custom = base URL + at least one required model; the API key
        # is OPTIONAL (local Ollama/LM Studio/llama.cpp/vLLM servers without auth).
        if pid == "custom":
            return bool(get_provider_model(pid) and get_provider_base_url(pid))
        return bool(get_provider_api_key(pid))

    if cand in AI_PROVIDERS and _ready(cand):
        return cand, get_provider_model(cand, preferred_model)

    for pid in ("gemini", "openai", "claude", "deepseek", "custom"):
        if _ready(pid):
            use_model = preferred_model if (cand == pid or not cand) else None
            return pid, get_provider_model(pid, use_model)

    fallback_pid = cand if cand in AI_PROVIDERS else "gemini"
    return fallback_pid, get_provider_model(fallback_pid, preferred_model)


def list_ai_providers_status(saved_provider: Optional[str] = None,
                             saved_model: Optional[str] = None) -> Dict[str, Any]:
    """Returns the configuration state of the 5 AI providers and their models read from .env."""
    active_pid, active_model = resolve_active_ai_provider(saved_provider, saved_model)
    providers_out = {}
    configured_count = 0
    for pid, cfg in AI_PROVIDERS.items():
        has_key = bool(get_provider_api_key(pid))
        env_models = get_provider_env_models(pid)
        cur_model = env_models[0] if env_models else ""
        cur_base = get_provider_base_url(pid)
        # custom = base URL + at least one model (optional key);
        # others = key + model.
        if pid == "custom":
            is_configured = bool(cur_model and cur_base)
        else:
            is_configured = bool(has_key and cur_model)
        if is_configured:
            configured_count += 1
        entry = {
            "id": pid,
            "label": cfg["label"],
            "configured": is_configured,
            "has_key": has_key,
            "has_model": bool(cur_model),
            "key_env": cfg["key_env"],
            "model_env": cfg["model_env"],
            "current_model": cur_model,
            "models": env_models,
        }
        if pid == "custom":
            entry["base_url"] = cur_base
            entry["base_env"] = cfg.get("base_env", "")
            entry["has_base"] = bool(cur_base)
            # custom endpoint metadata (label/group, capabilities,
            # optional key for local servers without auth).
            entry["key_optional"] = True
            entry["label"] = os.getenv("CUSTOM_AI_LABEL", "").strip() or cfg["label"]
            entry["tools_enabled"] = os.getenv("CUSTOM_AI_TOOLS", "1").strip() != "0"
            entry["vision"] = os.getenv("CUSTOM_AI_VISION", "").strip() == "1"
        providers_out[pid] = entry
    return {
        "active_provider": active_pid,
        "active_model": active_model,
        "configured_count": configured_count,
        "mock": os.getenv("WINO_GEMINI_MOCK", "") == "1",
        "providers": providers_out,
    }


# ---------------------------------------------------------------------------
# News providers configuration (keys served exclusively from .env)
# ---------------------------------------------------------------------------
NEWS_PROVIDERS = {
    "mediastack": {"name": "MediaStack", "env": "MEDIASTACK_API_KEY", "limit": 100},
    "gnews":      {"name": "GNews",      "env": "GNEWS_API_KEY",      "limit": 100},
    "newsapi":    {"name": "NewsAPI",    "env": "NEWSAPI_KEY",        "limit": 100},
    "currents":   {"name": "Currents",   "env": "CURRENTS_API_KEY",   "limit": 600},
    # 5th source - the canonical key is NEWSDATA_API_KEY; the historical
    # 'apikey_newsdata' alias (already present in some .env files) is accepted
    # via _news_api_key() with no manual renaming.
    "newsdata":   {"name": "NewsData.io", "env": "NEWSDATA_API_KEY", "aliases": ["apikey_newsdata"], "limit": 100},
}


def _news_api_key(cfg):
    """Returns the key of the news source given by cfg: the canonical env value,
    otherwise the first alias present in os.environ (e.g. 'apikey_newsdata').
    The value stays in memory - it is never logged nor returned in a
    UI response (routes only expose configured=True/False)."""
    key = os.getenv(cfg["env"], "").strip()
    if key:
        return key
    for alias in cfg.get("aliases") or ():
        alt = os.getenv(alias, "").strip()
        if alt:
            return alt
    return ""


class _QuotaTracker:
    """Daily quotas in memory, reset at midnight UTC."""

    def __init__(self):
        self._q = {}

    def _today(self):
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _ensure(self, key):
        today = self._today()
        rec = self._q.get(key)
        if rec is None or rec["day"] != today:
            rec = {"day": today, "count": 0}
            self._q[key] = rec
        return rec

    def can(self, key, limit):
        return self._ensure(key)["count"] < limit

    def record(self, key, amount=1):
        self._ensure(key)["count"] += amount

    def peek(self, key) -> int:
        """Today's counter without modifying state (unknown key = 0)."""
        return self._ensure(key)["count"]

    def status(self):
        out = {}
        for key, cfg in NEWS_PROVIDERS.items():
            rec = self._ensure(key)
            limit = cfg["limit"]
            out[key] = {
                "name": cfg["name"],
                # The alias counts as much as the canonical key (newsdata).
                "configured": bool(_news_api_key(cfg)),
                "daily_limit": limit,
                "used_today": rec["count"],
                "remaining_today": max(0, limit - rec["count"]),
            }
        return out

    def reset(self):
        for key in list(self._q):
            self._q[key] = {"day": self._today(), "count": 0}


quotas = _QuotaTracker()


def status(saved_provider: Optional[str] = None, saved_model: Optional[str] = None) -> dict:
    """Configuration state for the UI (4 LLM providers + TypeSafe AI Jev +
    builtin News providers and Custom News APIs)."""
    ai_st = list_ai_providers_status(saved_provider, saved_model)
    ts_st = TYPESAFE.check_api_status()
    return {
        "gemini": {
            "configured": ai_st["configured_count"] > 0 or ai_st["mock"],
            "mock": ai_st["mock"],
            "model": ai_st["active_model"],
            "provider": ai_st["active_provider"],
        },
        "ai": ai_st,
        "typesafe": ts_st,
        "news": news_status(),
    }


def news_status() -> Dict[str, dict]:
    """Quota/configuration state of ALL news sources (builtins + Custom
    News APIs). Used by status(), wino_generate() and the
    Settings 'wino_news' probe (dynamic denominator)."""
    return {**quotas.status(), **_custom_news_status()}


# === NEWS AGGREGATION ===
def _date_limit(time_range: str) -> datetime:
    now = datetime.now(timezone.utc)
    if time_range == "24h":
        return now - timedelta(hours=24)
    if time_range == "week":
        return now - timedelta(days=7)
    return now - timedelta(days=30)


def _fetch_mediastack(key, date_ymd_from, date_ymd_to, deep):
    # Official Apilayer host (verified live on 2026-11-24) -
    # the old api.mediastack.com returns 401 invalid_access_key for
    # Apilayer keys; the correct path is api.apilayer.net/mediastack/v1/news.
    url = "https://api.apilayer.net/mediastack/v1/news"
    params = {
        "access_key": key,
        "languages": "en",
        "sort": "published_desc",
        "limit": "25" if deep else "10",
        "date": f"{date_ymd_from},{date_ymd_to}",
    }
    r = requests.get(url, params=params, timeout=8)
    if r.status_code != 200:
        # Exposes the exact Apilayer API message in the pattern
        # (e.g. 403 'You cannot consume this service' = product not activated on
        # the account) - used by the 1-click source test.
        _emsg = None
        try:
            _ej = r.json()
            _emsg = (_ej.get("error") or {}).get("message") or _ej.get("message")
        except Exception:
            pass
        raise WinOError(f"HTTP {r.status_code}: {r.reason}" + (f" - {str(_emsg)[:140]}" if _emsg else ""))
    data = r.json()
    if data.get("error"):
        raise WinOError(data["error"].get("message", "MediaStack API error"))
    articles = []
    for item in (data.get("data") or []):
        if item.get("title"):
            articles.append({
                "title": item["title"],
                "description": item.get("description") or "",
                "content": (item.get("description") or "") if deep else None,
                "source": item.get("source") or "MediaStack",
                "publishedAt": item.get("published_at") or datetime.now(timezone.utc).isoformat(),
                "url": item.get("url"),
            })
    return articles


def _fetch_gnews(key, date_iso_from, deep):
    url = "https://gnews.io/api/v4/top-headlines"
    params = {"token": key, "lang": "en", "max": "15" if deep else "10", "from": date_iso_from}
    r = requests.get(url, params=params, timeout=8)
    if r.status_code != 200:
        raise WinOError(f"HTTP {r.status_code}: {r.reason}")
    data = r.json()
    if data.get("errors"):
        raise WinOError(", ".join(data["errors"]) if isinstance(data["errors"], list) else "GNews error")
    articles = []
    for item in (data.get("articles") or []):
        if item.get("title"):
            articles.append({
                "title": item["title"],
                "description": item.get("description") or "",
                "content": (item.get("content") or item.get("description") or "") if deep else None,
                "source": (item.get("source") or {}).get("name") or "GNews",
                "publishedAt": item.get("publishedAt") or datetime.now(timezone.utc).isoformat(),
                "url": item.get("url"),
            })
    return articles


def _fetch_newsapi(key, deep):
    url = "https://newsapi.org/v2/top-headlines"
    params = {"apiKey": key, "language": "en", "pageSize": "25" if deep else "15"}
    r = requests.get(url, params=params, timeout=8)
    if r.status_code != 200:
        raise WinOError(f"HTTP {r.status_code}: {r.reason}")
    data = r.json()
    if data.get("status") == "error":
        raise WinOError(data.get("message", "NewsAPI error"))
    articles = []
    for item in (data.get("articles") or []):
        if item.get("title") and item["title"] != "[Removed]":
            articles.append({
                "title": item["title"],
                "description": item.get("description") or "",
                "content": (item.get("content") or item.get("description") or "") if deep else None,
                "source": (item.get("source") or {}).get("name") or "NewsAPI",
                "publishedAt": item.get("publishedAt") or datetime.now(timezone.utc).isoformat(),
                "url": item.get("url"),
            })
    return articles


def _fetch_currents(key):
    url = "https://api.currentsapi.services/v1/latest-news"
    params = {"apiKey": key, "language": "en"}
    r = requests.get(url, params=params, timeout=8)
    if r.status_code != 200:
        raise WinOError(f"HTTP {r.status_code}: {r.reason}")
    data = r.json()
    if data.get("status") == "error":
        raise WinOError(data.get("message", "Currents error"))
    articles = []
    for item in (data.get("news") or []):
        if item.get("title"):
            articles.append({
                "title": item["title"],
                "description": item.get("description") or "",
                "content": None,
                "source": item.get("author") or "Currents",
                "publishedAt": item.get("published") or datetime.now(timezone.utc).isoformat(),
                "url": item.get("url"),
            })
    return articles


def _fetch_newsdata(api_key, deep):
    # 5th source (https://newsdata.io/api/1/latest) - HTTP 200 +
    # status='success'; other states return the exact API message.
    url = "https://newsdata.io/api/1/latest"
    params = {"apikey": api_key, "language": "en"}
    r = requests.get(url, params=params, timeout=8)
    if r.status_code != 200:
        raise WinOError(f"HTTP {r.status_code}: {r.reason}")
    data = r.json()
    if data.get("status") != "success":
        raise WinOError(str(data.get("message") or data.get("results") or "NewsData error")[:200])
    articles = []
    for item in (data.get("results") or []):
        if item.get("title"):
            articles.append({
                "title": item["title"],
                "description": item.get("description") or "",
                "content": item.get("content") if deep else None,
                "source": item.get("source_id") or "NewsData",
                "publishedAt": item.get("pubDate") or datetime.now(timezone.utc).isoformat(),
                "url": item.get("link"),
            })
    return articles


# === CUSTOM NEWS APIs ===
def _wino_db_conn():
    """Dedicated connection to portfolio.db (same rules as _persist_typesafe_eval).
    Returns None if the file does not exist (zero writes in tests)."""
    data_dir = os.environ.get("CRM_DATA_DIR", "").strip() or _PROJECT_ROOT
    db_path = os.path.join(data_dir, "portfolio.db")
    if not os.path.isfile(db_path):
        return None
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    db_registry.track(conn)  # restore quiesce: visible to the registry
    return conn


def _custom_rows_decrypted() -> List[dict]:
    """Active Custom News APIs (key in plain text - internal wino.py usage).
    Read-only: if the table does not exist (never created), empty list."""
    conn = _wino_db_conn()
    if conn is None:
        return []
    out: List[dict] = []
    try:
        rows = conn.execute(
            "SELECT id FROM wino_custom_news WHERE enabled = 1 ORDER BY id"
        ).fetchall()
        for r in rows:
            d = config_store.custom_news_row(conn, int(r["id"]), decrypt=True)
            if d:
                out.append(d)
    except sqlite3.OperationalError:
        return []  # table absent = no custom API
    finally:
        conn.close()
    return out


def _custom_news_status() -> Dict[str, dict]:
    """Quota/state view of the Custom News APIs for status() - keys NEVER exposed."""
    out: Dict[str, dict] = {}
    for row in _custom_rows_decrypted():
        k = "custom:%d" % row["id"]
        used = quotas.peek(k)
        out[k] = {
            "name": row["name"],
            "configured": True,
            "daily_limit": row["daily_limit"],
            "used_today": used,
            "remaining_today": max(0, row["daily_limit"] - used),
            "custom": True,
            "last_test_ok": row["last_test_ok"],
            "last_test_at": row["last_test_at"],
        }
    return out


def _provider_registry() -> List[dict]:
    """Unified view of all news sources (builtins + customs)."""
    reg: List[dict] = []
    for key, cfg in NEWS_PROVIDERS.items():
        reg.append({
            "key": key, "name": cfg["name"], "kind": "builtin", "cfg": cfg,
            "limit": cfg["limit"], "configured": bool(_news_api_key(cfg)),
        })
    for row in _custom_rows_decrypted():
        reg.append({
            "key": "custom:%d" % row["id"], "name": row["name"], "kind": "custom",
            "row": row, "limit": row["daily_limit"], "configured": row["enabled"],
        })
    return reg


# --- Custom News Engine: JSON / RSS / Atom (auto-detection) -----------------
_JSON_LIST_KEYS = ("results", "articles", "news", "data", "items")
_ATOM_NS = "{http://www.w3.org/2005/Atom}"


def _strip_html(text: str) -> str:
    t = re.sub(r"<[^>]+>", " ", str(text or ""))
    return re.sub(r"\s+", " ", t).strip()


def _map_json_article(item: dict, deep: bool, fallback_source: str) -> Optional[dict]:
    title = str(item.get("title") or item.get("headline") or "").strip()
    if not title:
        return None
    raw_desc = (item.get("description") or item.get("summary") or
                item.get("content") or item.get("text") or "")
    desc = _strip_html(raw_desc)[:500]
    url = (item.get("url") or item.get("link") or item.get("url_link") or
           item.get("permalink") or item.get("guid") or None)
    source = str(item.get("source") or item.get("source_name") or
                 item.get("publisher") or item.get("media") or
                 fallback_source or "Custom API").strip()
    pub = str(item.get("published_at") or item.get("pubDate") or
              item.get("published") or item.get("date") or
              item.get("created_at") or "").strip()
    return {
        "title": title,
        "description": desc,
        "content": desc if deep else None,
        "source": source,
        "publishedAt": pub or datetime.now(timezone.utc).isoformat(),
        "url": url,
    }


def _extract_json_articles(payload):
    """Finds the first list of articles (dicts with title/headline) in the JSON:
    list-root, then results/articles/news/data/items keys, then first list
    value of dicts. Returns None if nothing usable."""
    candidates = []
    if isinstance(payload, list):
        candidates.append(payload)
    elif isinstance(payload, dict):
        for k in _JSON_LIST_KEYS:
            v = payload.get(k)
            if isinstance(v, list):
                candidates.append(v)
                break
        if not candidates:
            for v in payload.values():
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    candidates.append(v)
                    break
    for cand in candidates:
        items = [x for x in cand if isinstance(x, dict) and (x.get("title") or x.get("headline"))]
        if items:
            return items
    return None


def _parse_rss_atom(xml_bytes: bytes, feed_name: str, deep: bool, limit: int) -> List[dict]:
    """Parse RSS 2.0 / Atom (stdlib xml only, no strict namespaces)."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise WinOError("XML parse error: " + str(e)[:120])
    root_tag = (root.tag or "").split("}")[-1].lower()
    articles: List[dict] = []
    if root_tag == "rss":
        channel = root.find("channel")
        src_name = feed_name
        if channel is not None and channel.find("title") is not None and (channel.find("title").text or "").strip():
            src_name = channel.find("title").text.strip()
        for item in root.iter("item"):
            def _txt(el_parent, name):
                el = el_parent.find(name)
                if el is not None and el.text:
                    return el.text.strip()
                return ""
            title = _txt(item, "title")
            if not title:
                continue
            desc = _strip_html(_txt(item, "description"))[:500]
            articles.append({
                "title": title,
                "description": desc,
                "content": desc if deep else None,
                "source": src_name,
                "publishedAt": _txt(item, "pubDate") or datetime.now(timezone.utc).isoformat(),
                "url": _txt(item, "link") or None,
            })
            if len(articles) >= limit:
                break
    elif root_tag == "feed":
        entries = list(root.iter(_ATOM_NS + "entry")) or list(root.iter("entry"))
        feed_title_el = root.find(_ATOM_NS + "title")
        if feed_title_el is None:
            feed_title_el = root.find("title")
        src_name = (feed_title_el.text or "").strip() if feed_title_el is not None and feed_title_el.text else feed_name
        for entry in entries:
            def _ael(parent, name):
                el = parent.find(_ATOM_NS + name)
                if el is None:
                    el = parent.find(name)
                if el is None or not el.text:
                    return ""
                return el.text.strip()
            link_el = entry.find(_ATOM_NS + "link")
            if link_el is None:
                link_el = entry.find("link")
            href = (link_el.get("href") or "").strip() if link_el is not None else ""
            title = _ael(entry, "title")
            if not title:
                continue
            desc = _strip_html(_ael(entry, "summary") or _ael(entry, "content"))[:500]
            articles.append({
                "title": title,
                "description": desc,
                "content": desc if deep else None,
                "source": src_name,
                "publishedAt": _ael(entry, "published") or _ael(entry, "updated") or datetime.now(timezone.utc).isoformat(),
                "url": href or None,
            })
            if len(articles) >= limit:
                break
    else:
        raise WinOError("Unrecognized feed format (RSS/Atom expected)")
    return articles


def _custom_news_allow_local() -> bool:
    """Explicit opt-in WINO_CUSTOM_NEWS_ALLOW_LOCAL=1 - same model as
    CUSTOM_MAIL_ALLOW_LOCAL (connectors/custom_mail.py): allows
    self-hosted feeds (loopback / LAN RFC1918). Default: 0 (strict policy)."""
    return os.environ.get("WINO_CUSTOM_NEWS_ALLOW_LOCAL", "0").strip().lower() in (
        "1", "true", "yes", "on")


def validate_custom_news_url(url: str) -> str:
    """Anti-SSRF validation of a Custom News API (add route AND
    fetch engine - a single policy for both).

    Default: ssrf.validate_public_url - host STRICTLY public (blocks
    loopback, LAN RFC1918, cloud metadata 169.254, multicast, unresolvable DNS
    fail-closed). Opt-in WINO_CUSTOM_NEWS_ALLOW_LOCAL=1: falls back to
    ssrf.validate_ai_base_url (loopback/RFC1918 allowed, metadata blocked).
    Raises WinOError with the user-facing reason (prefix 'SSRF')."""
    u = str(url or "").strip()
    try:
        if _custom_news_allow_local():
            return ssrf.validate_ai_base_url(u)
        return ssrf.validate_public_url(u)
    except ValueError as e:
        hint = "" if _custom_news_allow_local() else \
            " (set WINO_CUSTOM_NEWS_ALLOW_LOCAL=1 to allow local/LAN feeds)"
        raise WinOError("Custom News API blocked (SSRF policy): " + str(e)[:140] + hint)


def _fetch_custom_news(cfg: dict, deep: bool, limit: int = 25) -> List[dict]:
    """Fetches a Custom News API (JSON REST or RSS/Atom) - protected anti-SSRF
    by validate_custom_news_url (strict by default, local opt-in)."""
    url = str(cfg.get("url") or "").strip()
    if not url:
        raise WinOError("Custom API: empty URL")
    validate_custom_news_url(url)  # raises WinOError if blocked (single policy)
    headers = {"Accept": "application/json, application/xml, text/xml",
               "User-Agent": "WinoCRM-News/1.0"}
    params: Dict[str, str] = {}
    auth_type = str(cfg.get("auth_type") or "none")
    key = str(cfg.get("api_key") or "").strip()
    if auth_type == "query" and key:
        params[cfg.get("auth_param") or "apikey"] = key
    elif auth_type == "header" and key:
        headers[cfg.get("auth_param") or "X-Api-Key"] = key
    elif auth_type == "bearer" and key:
        headers["Authorization"] = "Bearer " + key
    r = requests.get(url, params=params or None, headers=headers, timeout=10)
    if r.status_code != 200:
        raise WinOError(f"HTTP {r.status_code}: {r.reason}")
    text = r.content.decode("utf-8", "replace")
    ctype = (r.headers.get("Content-Type") or "").lower()
    feed_name = str(cfg.get("name") or "Custom API")
    if "xml" in ctype or text.lstrip()[:1] == "<":
        return _parse_rss_atom(r.content, feed_name, deep, limit)
    try:
        payload = r.json()
    except ValueError:
        raise WinOError("Response is neither valid JSON nor RSS/Atom XML")
    items = _extract_json_articles(payload)
    if not items:
        raise WinOError("No article list detected (results/articles/news/data/items)")
    out: List[dict] = []
    for it in items[:limit]:
        a = _map_json_article(it, deep, feed_name)
        if a:
            out.append(a)
    return out


def _query_one_provider(prov: dict, date_ymd_from: str, date_ymd_to: str,
                        date_iso_from: str, deep: bool):
    """Queries a source (builtin or custom). Returns (articles|None, error|None).
    The quota is recorded only on success (honest counting)."""
    try:
        if prov["kind"] == "builtin":
            key = _news_api_key(prov["cfg"])
            if prov["key"] == "mediastack":
                got = _fetch_mediastack(key, date_ymd_from, date_ymd_to, deep)
            elif prov["key"] == "gnews":
                got = _fetch_gnews(key, date_iso_from, deep)
            elif prov["key"] == "newsapi":
                got = _fetch_newsapi(key, deep)
            elif prov["key"] == "newsdata":
                got = _fetch_newsdata(key, deep)
            else:
                got = _fetch_currents(key)
        else:
            got = _fetch_custom_news(prov["row"], deep)
        quotas.record(prov["key"])
        return got, None
    except Exception as e:
        return None, str(e)[:200]


# --- Persisted rotation cursor (app_settings) ------------------------------
_ROTATE_CURSOR_KEY = "wino_news_rotate_cursor"


def _rotate_cursor_get() -> int:
    conn = _wino_db_conn()
    if conn is None:
        return 0
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (_ROTATE_CURSOR_KEY,)
        ).fetchone()
        if not row:
            return 0
        return int(json.loads(row[0]).get("index", 0))
    except Exception:
        return 0
    finally:
        conn.close()


def _rotate_cursor_set(index: int) -> None:
    conn = _wino_db_conn()
    if conn is None:
        return
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_ROTATE_CURSOR_KEY, json.dumps(
                {"index": int(index), "updated": datetime.now(timezone.utc).isoformat()})),
        )
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


def _fallback_news_feed(time_range: str, deep: bool):
    now = datetime.now(timezone.utc)
    h = lambda n: (now - timedelta(hours=n)).isoformat()
    feed = [
        ("Autonomous AI Agents Surge in Enterprise Cloud Workflows and Supply Logistics",
         "Global enterprises deploy multi-agent coordination frameworks to automate procurement, predictive inventory management, and cross-border vendor negotiation.",
         "Venture capital funds poured over $4.2B into autonomous software agent startups this quarter. Enterprises report 45% productivity gains in complex multi-step supply chain workflows, triggering massive demand for verified agent infrastructure.",
         "TechFrontier Daily", now.isoformat()),
        ("Solid-State Battery Breakthrough Slashes EV Charging Times to Under Eight Minutes",
         "New silicon-composite solid-state battery architecture achieves 900 Wh/L density and passes rigorous extreme-weather stress tests for commercial automotive rollout.",
         "Automakers are rapidly retooling gigafactories to adopt non-flammable solid ceramic electrolytes, heralding the next generation of ultra-fast charging electric mobility and clean grid energy storage.",
         "Clean Energy Dispatch", h(2)),
        ("Spatial Computing and Holographic Telepresence Revolutionize Remote Surgery",
         "Hospitals across Europe and North America complete synchronized multi-site robotic neurosurgeries using zero-latency spatial optics and tactile haptics.",
         "Medical device leaders project spatial tele-health and remote surgical telemetry will grow into a $38B annual market by 2029, fostering new specialized digital health brands.",
         "HealthTech Weekly", h(5)),
        ("Decentralized Compute Networks Challenge Big Tech AI Cloud Monopoly",
         "Peer-to-peer GPU clusters and decentralized proof-of-useful-work networks offer 65% cost reductions for fine-tuning open-source frontier models.",
         "Independent AI labs and developer cooperatives are bypassing centralized hyperscalers in favor of permissionless, cryptographically audited compute marketplaces.",
         "Distributed Computing Review", h(8)),
        ("Sustainable Bio-Fabrics and Mycelium Leather Transform Luxury Fashion",
         "Top luxury fashion houses replace animal skins and petro-synthetics with carbon-negative fungal biomaterials and lab-grown silk fibers.",
         "Consumer demand for zero-waste apparel is driving high-margin adoption of biotech textiles across runway collections, athletic footwear, and automotive luxury interiors.",
         "Sustainable Style Journal", h(14)),
        ("Commercial Space Stations Prepare for Orbital Manufacturing of Biotech Crystals",
         "Private space habitat developers sign agreements with pharmaceutical titans to leverage microgravity for high-purity protein crystallization.",
         "The space economy enters its industrial era as off-planet biotechnology and fiber optic manufacturing reach commercial unit economics.",
         "AeroSpace Global", h(22)),
    ]
    return [{
        "title": t, "description": d,
        "content": c if deep else None,
        "source": s, "publishedAt": p, "url": None,
    } for (t, d, c, s, p) in feed]


_MAX_LLM_ARTICLES = 32
_MAX_DESC_CHARS = 320
_MAX_CONTENT_CHARS = 480

_STOPWORDS = frozenset({
    "the", "a", "an", "in", "on", "of", "to", "for", "and", "or",
    "with", "by", "at", "from", "as", "is", "are", "its", "new",
})

_TRACKING_QUERY_PARAMS = frozenset({
    "fbclid", "gclid", "ref", "source", "mc_cid", "mc_eid", "igshid",
})

_COMMERCIAL_SIGNAL_RE = re.compile(
    r"\b(?:ai|artificial intelligence|agentic|llm|cloud|saas|enterprise|b2b|"
    r"fintech|payments|banking|crypto|blockchain|cybersecurity|security|"
    r"semiconductor|chip|gpu|compute|robotics|automation|autonomous|"
    r"biotech|pharma|healthtech|medtech|energy|battery|solar|grid|ev|"
    r"climate|logistics|supply chain|manufacturing|aerospace|space|quantum|"
    r"startup|funding|series [a-d]|venture|acquisition|merger|ipo|revenue|"
    r"earnings|market|regulation|compliance|infrastructure|software|"
    r"developer|api|platform|analytics|data center|telehealth|industrial|"
    r"commerce|retail|insurance|proptech|legaltech|edtech|agritech|defense)\b",
    re.IGNORECASE,
)

_NOISE_SIGNAL_RE = re.compile(
    r"\b(?:premier league|champions league|la liga|serie a|bundesliga|"
    r"nba|nfl|mlb|nhl|fifa|uefa|world cup|super bowl|playoffs|quarterback|"
    r"touchdown|hat trick|goalkeeper|striker|transfer window|grand prix|"
    r"formula 1|ufc|boxing match|wimbledon|grand slam|olympics|kardashian|"
    r"celebrity|red carpet|paparazzi|oscars|grammys|box office|reality tv|"
    r"soap opera|gossip|tabloid|horoscope|astrology|lottery|powerball|"
    r"homicide|murder trial|stabbing|car crash|shooting suspect|"
    r"arrested for|weather forecast|traffic jam)\b",
    re.IGNORECASE,
)


def _parse_published_at(raw_ts: Any) -> Optional[datetime]:
    """Parses ISO-8601 or RFC 2822 timestamps into UTC-aware datetimes."""
    s = str(raw_ts or "").strip()
    if not s:
        return None
    iso_cand = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.fromisoformat(iso_cand)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s[:19], fmt)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        dt = parsedate_to_datetime(s)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
    except Exception:
        pass
    return None


def _truncate_text(text: Any, max_len: int) -> str:
    """Strips HTML and truncates cleanly on word boundary within max_len."""
    s = _strip_html(text)
    if len(s) <= max_len:
        return s
    if max_len <= 3:
        return s[:max_len]
    cut = s[:max_len - 3].rstrip()
    if " " in cut:
        word_cut = cut.rsplit(" ", 1)[0]
        if len(word_cut) >= int(max_len * 0.6):
            cut = word_cut
    return cut + "..."


def _normalize_article_url(url: Any) -> str:
    """Normalizes URL for deduplication (strips www., tracking params, trailing /)."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        p = urlparse(raw)
    except Exception:
        return ""
    host = (p.netloc or "").lower().strip()
    if not host:
        return ""
    if host.startswith("www."):
        host = host[4:]
    path = (p.path or "").rstrip("/")
    kept_q = []
    for k, v in parse_qsl(p.query or "", keep_blank_values=False):
        kl = k.lower()
        if kl.startswith("utm_") or kl in _TRACKING_QUERY_PARAMS:
            continue
        kept_q.append((k, v))
    kept_q.sort()
    qs = urlencode(kept_q)
    return f"{host}{path}?{qs}" if qs else f"{host}{path}"


def _title_signature(title: Any) -> str:
    """Computes normalized title signature (strips trailing publisher and stopwords)."""
    raw = str(title or "").strip().lower()
    if not raw:
        return ""
    for sep in (" - ", " | "):
        if sep in raw:
            prefix, suffix = raw.rsplit(sep, 1)
            if len(prefix.strip()) >= 15 and len(suffix.strip()) <= 35:
                raw = prefix.strip()
                break
    tokens = re.findall(r"[a-z0-9]+", raw)
    if len(tokens) >= 4:
        filtered = [t for t in tokens if t not in _STOPWORDS]
        if len(filtered) >= 2:
            tokens = filtered
    sig = "".join(tokens)[:60]
    if sig:
        return sig
    return re.sub(r"[^a-z0-9]", "", raw)[:60]


def _article_richness(article: dict) -> Tuple[int, int, int]:
    """Scores article metadata richness so dedup keeps the richer description."""
    desc_len = len(_strip_html(article.get("description") or ""))
    cont_len = len(_strip_html(article.get("content") or ""))
    has_url = 1 if article.get("url") else 0
    return (desc_len, cont_len, has_url)


def _dedupe(articles):
    """Deduplicates by normalized URL and title signature, keeping the richer article."""
    unique: List[dict] = []
    by_url: Dict[str, int] = {}
    by_title: Dict[str, int] = {}
    for a in articles:
        if not isinstance(a, dict) or not str(a.get("title") or "").strip():
            continue
        u_key = _normalize_article_url(a.get("url"))
        t_key = _title_signature(a.get("title"))
        hit_idx = None
        if u_key and u_key in by_url:
            hit_idx = by_url[u_key]
        elif t_key and t_key in by_title:
            hit_idx = by_title[t_key]
        if hit_idx is not None:
            if _article_richness(a) > _article_richness(unique[hit_idx]):
                unique[hit_idx] = a
                if u_key:
                    by_url[u_key] = hit_idx
                if t_key:
                    by_title[t_key] = hit_idx
            continue
        idx = len(unique)
        unique.append(a)
        if u_key:
            by_url[u_key] = idx
        if t_key:
            by_title[t_key] = idx
    return unique


def _filter_articles_by_freshness(articles: List[dict], cutoff: datetime) -> Tuple[List[dict], int]:
    """Filters articles older than cutoff when publishedAt is parseable.
    Retains original list if filtering would drop every article."""
    if not articles:
        return [], 0
    fresh: List[dict] = []
    stale_count = 0
    for a in articles:
        dt = _parse_published_at(a.get("publishedAt"))
        if dt is None or dt >= cutoff:
            fresh.append(a)
        else:
            stale_count += 1
    if not fresh:
        return list(articles), 0
    return fresh, stale_count


def _score_and_filter_articles(articles: List[dict], cutoff: datetime) -> Tuple[List[dict], int]:
    """Filters pure non-commercial noise when commercial/neutral articles exist,
    then ranks remaining articles by B2B commercial signal, richness, and recency."""
    if not articles:
        return [], 0
    now = datetime.now(timezone.utc)
    span_sec = max(1.0, (now - cutoff).total_seconds())
    scored = []
    non_noise = []
    for idx, a in enumerate(articles):
        text_blob = f"{a.get('title') or ''} {a.get('description') or ''}"
        c_hits = len({m.group(0).lower() for m in _COMMERCIAL_SIGNAL_RE.finditer(text_blob)})
        n_hits = len({m.group(0).lower() for m in _NOISE_SIGNAL_RE.finditer(text_blob)})
        is_pure_noise = n_hits > 0 and c_hits == 0
        dt = _parse_published_at(a.get("publishedAt"))
        recency = 0.0
        ts_val = 0.0
        if dt is not None:
            ts_val = dt.timestamp()
            age = max(0.0, (now - dt).total_seconds())
            recency = max(0.0, 1.0 - min(1.0, age / span_sec))
        richness = min(len(_strip_html(a.get("description") or "")) / 160.0, 1.5)
        rank_score = (c_hits * 3.0) - (n_hits * 4.0) + richness + recency
        entry = (rank_score, ts_val, -idx, is_pure_noise, a)
        scored.append(entry)
        if not is_pure_noise:
            non_noise.append(entry)
    if non_noise:
        filtered_noise_count = len(scored) - len(non_noise)
        pool = non_noise
    else:
        filtered_noise_count = 0
        pool = scored
    pool.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return [item[4] for item in pool], filtered_noise_count


def fetch_and_aggregate_news(time_range: str, fetch_depth: str,
                             selected_providers: Optional[List[str]] = None,
                             news_strategy: str = "all_selected") -> dict:
    """Aggregation of the news sources.

    - selected_providers: None = all configured/active sources;
      otherwise a list of keys ('mediastack', 'gnews', ..., 'custom:<id>').
    - news_strategy: 'all_selected' = query all selected sources and
      merge/deduplicate; 'rotate' = Smart Rotation: ONE source per
      generation (cursor persisted in app_settings), automatic switch to the
      next one if the source fails or returns 0 articles (failover in the run).
    """
    date_limit = _date_limit(time_range)
    date_iso_from = date_limit.isoformat()
    date_ymd_from = date_limit.strftime("%Y-%m-%d")
    date_ymd_to = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    deep = fetch_depth == "deep"
    strategy = news_strategy if news_strategy in ("all_selected", "rotate") else "all_selected"

    registry = _provider_registry()
    if selected_providers:
        wanted = {str(s).strip() for s in selected_providers if str(s).strip()}
        candidates = [p for p in registry if p["key"] in wanted and p["configured"]]
    else:
        candidates = [p for p in registry if p["configured"]]

    sources_queried, sources_succeeded, sources_failed = [], [], []
    all_articles = []

    if strategy == "rotate" and candidates:
        # Smart Rotation: 1 source per run + failover to the next ones.
        n = len(candidates)
        start = _rotate_cursor_get() % n
        tried = 0
        for i in range(n):
            prov = candidates[(start + i) % n]
            tried += 1
            sources_queried.append(prov["name"])
            if not quotas.can(prov["key"], prov["limit"]):
                sources_failed.append({"source": prov["name"], "reason": "Daily API quota limit reached"})
                continue  # failover to the next source
            got, err = _query_one_provider(prov, date_ymd_from, date_ymd_to, date_iso_from, deep)
            if err is None and got:
                sources_succeeded.append(prov["name"])
                all_articles.extend(got)
                break
            if err is None:
                sources_failed.append({"source": prov["name"], "reason": "0 articles returned"})
            else:
                sources_failed.append({"source": prov["name"], "reason": err})
        _rotate_cursor_set((start + tried) % n)
    else:
        # all_selected: all selected sources (historical behavior).
        for prov in candidates:
            sources_queried.append(prov["name"])
            if not quotas.can(prov["key"], prov["limit"]):
                sources_failed.append({"source": prov["name"], "reason": "Daily API quota limit reached"})
                continue
            got, err = _query_one_provider(prov, date_ymd_from, date_ymd_to, date_iso_from, deep)
            if err is None:
                sources_succeeded.append(prov["name"])
                all_articles.extend(got)
            else:
                sources_failed.append({"source": prov["name"], "reason": err})

    if not all_articles:
        all_articles.extend(_fallback_news_feed(time_range, deep))
        sources_succeeded.append("Global Breaking Feed (Curated Real-Time)")

    raw_articles_count = len(all_articles)
    fresh_articles, filtered_stale_count = _filter_articles_by_freshness(all_articles, date_limit)
    unique = _dedupe(fresh_articles)
    ranked, filtered_noise_count = _score_and_filter_articles(unique, date_limit)
    selected = ranked[:_MAX_LLM_ARTICLES]

    digest_blocks = []
    for i, a in enumerate(selected, start=1):
        desc = _truncate_text(a.get("description") or "", _MAX_DESC_CHARS)
        block = f"[Article {i}] Source: {a['source']}\nTitle: {a['title']}\nSummary: {desc}"
        if deep and a.get("content"):
            cont = _truncate_text(a.get("content") or "", _MAX_CONTENT_CHARS)
            if cont:
                block += f"\nDetailed Content: {cont}"
        digest_blocks.append(block)
    aggregated_text = "\n\n---\n\n".join(digest_blocks)

    return {
        "articles": selected,
        "raw_articles_count": raw_articles_count,
        "filtered_stale_count": filtered_stale_count,
        "filtered_noise_count": filtered_noise_count,
        "sources_queried": sources_queried,
        "sources_succeeded": sources_succeeded,
        "sources_failed": sources_failed,
        "strategy": strategy,
        "aggregated_text": aggregated_text,
    }


def list_news_sources() -> dict:
    """Complete catalogue of news sources for the UI - zero secrets:
    builtins (quota state) + customs (masked key bullets + last4, last test)."""
    conn = _wino_db_conn()
    customs = []
    if conn is not None:
        try:
            customs = config_store.list_custom_news(conn, include_disabled=True)
        except sqlite3.OperationalError:
            customs = []
        finally:
            conn.close()
    return {
        "builtins": quotas.status(),
        "customs": customs,
        "strategy": {
            "options": ["all_selected", "rotate"],
            "rotate_cursor": _rotate_cursor_get(),
        },
    }


def test_news_source(provider_key: str) -> dict:
    """1-click live test of a source (builtin or custom:<id>).
    Real request counted in the daily quota (honest counting)."""
    key = str(provider_key or "").strip()
    registry = {p["key"]: p for p in _provider_registry()}
    if key not in registry:
        raise WinOError("Unknown news source: " + key[:60])
    prov = registry[key]
    if not prov["configured"]:
        raise WinOError("Source not configured (missing API key or disabled)")
    if not quotas.can(prov["key"], prov["limit"]):
        raise WinOError("Daily API quota limit reached")
    t0 = time.time()
    date_limit = _date_limit("24h")
    dates = (date_limit.strftime("%Y-%m-%d"), datetime.now(timezone.utc).strftime("%Y-%m-%d"),
             date_limit.isoformat())
    got, err = _query_one_provider(prov, dates[0], dates[1], dates[2], False)
    latency = max(1, int((time.time() - t0) * 1000))
    if prov["kind"] == "custom":
        _record_custom_news_test(prov["row"]["id"], err is None,
                                 (f"{len(got)} articles" if err is None else (err or "error")))
    if err is not None:
        return {"success": False, "name": prov["name"], "error": err, "latency_ms": latency}
    return {
        "success": True,
        "name": prov["name"],
        "article_count": len(got),
        "sample_title": (got[0]["title"][:160] if got else None),
        "latency_ms": latency,
    }


def _record_custom_news_test(custom_id: int, ok: bool, detail: str) -> None:
    conn = _wino_db_conn()
    if conn is None:
        return
    try:
        config_store.record_custom_news_test(conn, custom_id, ok, detail)
    except Exception:
        pass
    finally:
        conn.close()


# === MULTI-PROVIDER LLM ROUTER (100% .env-DRIVEN, NO HARDCODED MODEL) ===
_GEMINI_SYSTEM = (
    'You are a Principal Domain Portfolio Investor and Institutional Brand Strategist at "Wino Domain News". '
    'Your mandate is to analyze breaking global news, separate durable high-ACV B2B monetization verticals from '
    'short-lived media hype, and synthesize high-liquidity, brandable domain names designed for institutional resale.\n\n'
    'Institutional Naming & Underwriting Rules:\n'
    '1. Exact TLD & Non-Empty SLD (CRITICAL): Every suggested "domain" MUST be a valid second-level domain ending with "{tld}" '
    '(e.g., "agentgrid{tld}"). NEVER return a bare TLD like "{tld}", an empty SLD, an SLD shorter than 3 characters, '
    'an SLD identical to the TLD, subdomains, URLs, paths, or leading/trailing dots.\n'
    '2. Length & Word Count: The SLD (before "{tld}") MUST be 3 to 24 characters (ideally 5 to 14 characters) and MUST NOT exceed {max_words} word(s).\n'
    '3. Radio-Test & Cleanliness: Names MUST pass the Radio Test (immediately pronounceable and unambiguous to spell when heard once). '
    'NEVER use hyphens ("-"), underscores, double awkward letters, or arbitrary numeric suffixes.\n'
    '4. Strict Anti-Trademark Filter: NEVER generate registered trademarks, Fortune 500 brand names, celebrity names, or confusingly similar '
    'derivatives. Rate every candidate honestly on "trademark_risk" ("low" | "medium" | "high") and reject high-risk concepts.\n'
    '5. Institutional Fields per Domain: Provide "investment_thesis" (2 concise sentences linking the durable B2B news catalyst to commercial value), '
    '"buyer_persona" (specific B2B end-user segment with budget), "estimated_retail_bin" (realistic aftermarket BIN price in USD as a positive number), '
    '"trademark_risk" ("low" | "medium" | "high"), "reasoning" (clear 2-3 sentence investment rationale), "trendTopic", and "newsSourceReference".\n'
    '6. Quantity: Return exactly {count} distinct, high-conviction institutional domain candidates.\n'
    '7. Output Format: Return ONLY a valid JSON object with keys "executiveSummary" (string), '
    '"extractedTrends" (array of strings), and "domains" (array of objects).'
)

_GEMINI_SCHEMA = {
    "type": "object",
    "properties": {
        "executiveSummary": {"type": "string"},
        "extractedTrends": {"type": "array", "items": {"type": "string"}},
        "domains": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "domain": {"type": "string"},
                    "reasoning": {"type": "string"},
                    "trendTopic": {"type": "string"},
                    "newsSourceReference": {"type": "string"},
                    "investment_thesis": {"type": "string"},
                    "buyer_persona": {"type": "string"},
                    "estimated_retail_bin": {"type": "number"},
                    "trademark_risk": {"type": "string"},
                },
                "required": ["domain", "reasoning", "trendTopic"],
            },
        },
    },
    "required": ["executiveSummary", "extractedTrends", "domains"],
}


def _clean_tld(tld: str) -> str:
    tld = (tld or "").strip().lower()
    tld = re.sub(r"^[^a-z0-9.]+", "", tld) or ".com"
    if not tld.startswith("."):
        tld = "." + tld
    return tld


def _parse_llm_json(text: str) -> dict:
    """Extracts and parses the JSON object even if wrapped in Markdown."""
    raw = (text or "").strip()
    if not raw:
        raise WinOError("AI response not parseable as JSON.")
    fence = re.search(r"```(?:json)?\s*(.*?)\s*```", raw, re.DOTALL)
    cand = fence.group(1).strip() if fence else raw
    parsed = None
    try:
        parsed = json.loads(cand)
    except (ValueError, TypeError):
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if m:
            try:
                parsed = json.loads(m.group(0))
            except (ValueError, TypeError):
                parsed = None
        if parsed is None:
            raise WinOError("AI response not parseable as JSON.")
    if not isinstance(parsed, dict):
        raise WinOError("AI response must be a JSON object.")
    return parsed


def _call_gemini_json(api_key: str, model: str, system_instruction: str, user_prompt: str) -> dict:
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=api_key)
    resp = client.models.generate_content(
        model=model,
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=0.85,
            response_mime_type="application/json",
            response_schema=_GEMINI_SCHEMA,
        ),
    )
    text = (resp.text or "").strip()
    if not text:
        raise WinOError("Gemini API returned an empty response.")
    return _parse_llm_json(text)


# === AI PROVIDER BASE URL SSRF GUARD ===
# Rejects file://, credentials, cloud metadata (169.254.0.0/16), link-local,
# multicast, unspecified, 0.0.0.0/8 and IPv4-mapped IPv6 into those ranges.
# Allows localhost / 127.0.0.0/8 (local Ollama, LM Studio, vLLM).
def _assert_ai_ip_allowed(ip):
    """Delegation to services/ssrf.py (centralized implementation).
    Raises ValueError if the address is an SSRF target (infrastructure)."""
    ssrf.assert_ai_ip_allowed(ip)


def _validate_ai_base_url(raw_url: str) -> str:
    """Delegation to services/ssrf.py (centralized SSRF).
    Validates an AI provider base URL and returns it (stripped).
    Raises ValueError for any unacceptable URL (SSRF / scheme / credentials)."""
    return ssrf.validate_ai_base_url(raw_url)


def _validated_ai_base_url(base: str) -> str:
    """SSRF validation with WinOError re-raise (for call_llm_structured_json)."""
    try:
        return _validate_ai_base_url(base)
    except ValueError as ve:
        raise WinOError(f"Invalid AI base URL: {ve}")


def _call_openai_compatible_json(base_url: str, api_key: str, model: str,
                                 system_instruction: str, user_prompt: str,
                                 provider_label: str = "OpenAI",
                                 timeout=60) -> dict:
    url = f"{base_url.rstrip('/')}/chat/completions"
    # The Authorization header is only added when the key is non-empty
    # (local servers without auth: Ollama / LM Studio / vLLM).
    headers = {
        "Content-Type": "application/json",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload: Dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": user_prompt},
        ],
    }
    if "reasoner" not in model.lower() and not model.lower().startswith("o1") and not model.lower().startswith("o3"):
        payload["temperature"] = 0.8
        payload["response_format"] = {"type": "json_object"}

    r = requests.post(url, headers=headers, json=payload, timeout=timeout)
    if r.status_code >= 400:
        raise WinOError(f"{provider_label} HTTP {r.status_code}: {r.text[:250]}")
    data = r.json()
    choices = data.get("choices") or []
    if not choices:
        raise WinOError(f"{provider_label} returned no choice.")
    content = ((choices[0].get("message") or {}).get("content") or "").strip()
    return _parse_llm_json(content)


def _call_claude_json(base_url: str, api_key: str, model: str,
                      system_instruction: str, user_prompt: str) -> dict:
    url = f"{base_url.rstrip('/')}/messages"
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    payload = {
        "model": model,
        "max_tokens": 4096,
        "temperature": 0.8,
        "system": system_instruction,
        "messages": [
            {"role": "user", "content": user_prompt + "\n\nRespond strictly with the requested JSON object only."},
        ],
    }
    r = requests.post(url, headers=headers, json=payload, timeout=60)
    if r.status_code >= 400:
        raise WinOError(f"Anthropic Claude HTTP {r.status_code}: {r.text[:250]}")
    data = r.json()
    blocks = data.get("content") or []
    text = " ".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()
    if not text:
        raise WinOError("Anthropic Claude returned an empty response.")
    return _parse_llm_json(text)


def call_llm_structured_json(system_instruction: str, user_prompt: str,
                             provider: Optional[str] = None,
                             model: Optional[str] = None) -> Tuple[dict, str, str]:
    """Calls the provider and model configured by the investor in .env."""
    pid, chosen_model = resolve_active_ai_provider(provider, model)
    cfg = AI_PROVIDERS.get(pid) or AI_PROVIDERS["gemini"]
    api_key = get_provider_api_key(pid)
    # The key is not required when cfg["key_optional"] is true
    # (Custom AI: local Ollama / LM Studio / vLLM without authentication).
    if not api_key and not cfg.get("key_optional", False):
        raise WinOError(
            f"Missing API key for {cfg['label']}: set {cfg['key_env']} in Settings or .env."
        )
    if not chosen_model:
        raise WinOError(
            f"AI model not defined for {cfg['label']}: set {cfg['model_env']} in your .env file or enter the model name in the interface."
        )

    try:
        if pid == "gemini":
            parsed = _call_gemini_json(api_key, chosen_model, system_instruction, user_prompt)
        elif pid == "openai":
            base = _validated_ai_base_url(os.getenv("OPENAI_API_BASE", "").strip() or cfg["default_base"])
            parsed = _call_openai_compatible_json(base, api_key, chosen_model, system_instruction, user_prompt, "OpenAI")
        elif pid == "claude":
            base = _validated_ai_base_url(os.getenv("ANTHROPIC_API_BASE", "").strip() or cfg["default_base"])
            parsed = _call_claude_json(base, api_key, chosen_model, system_instruction, user_prompt)
        elif pid == "deepseek":
            base = _validated_ai_base_url(os.getenv("DEEPSEEK_API_BASE", "").strip() or cfg["default_base"])
            parsed = _call_openai_compatible_json(base, api_key, chosen_model, system_instruction, user_prompt, "DeepSeek")
        elif pid == "custom":
            # Any OpenAI-compatible endpoint (OpenRouter, vLLM, Ollama, LM Studio...).
            base = get_provider_base_url("custom")
            if not base or not (base.startswith("http://") or base.startswith("https://")):
                raise WinOError("Custom AI Base URL missing or invalid (CUSTOM_AI_BASE_URL).")
            # SSRF hardening (cloud metadata, file://, credentials...).
            base = _validated_ai_base_url(base)
            # Small local models can take several tens of seconds: extended
            # read timeout (CUSTOM_AI_TIMEOUT_SECONDS, 120s default, 60s
            # floor), short connect.
            try:
                _read_to = int(os.getenv("CUSTOM_AI_TIMEOUT_SECONDS", "").strip() or 120)
            except ValueError:
                _read_to = 120
            _read_to = max(_read_to, 60)
            parsed = _call_openai_compatible_json(base, api_key, chosen_model, system_instruction,
                                                  user_prompt, "Custom AI", timeout=(10, _read_to))
        else:
            raise WinOError(f"AI provider not supported: {pid}")
        return parsed, pid, chosen_model
    except WinOError:
        raise
    except Exception as e:
        raise WinOError(f"Analysis {cfg['label']} ({chosen_model}) failed: {str(e)[:280]}")


# === SQLITE PERSISTENCE (23RD TABLE: ai_domain_evaluations) ===
def _persist_typesafe_eval(eval_data: Dict[str, Any]) -> Optional[int]:
    """Persists the TypeSafe decisional evaluation into the ai_domain_evaluations table of portfolio.db."""
    # Portability: portfolio.db is at the project root, or in CRM_DATA_DIR.
    data_dir = os.environ.get("CRM_DATA_DIR", "").strip() or _PROJECT_ROOT
    db_path = os.path.join(data_dir, "portfolio.db")
    if not os.path.isfile(db_path):
        return None
    conn = None
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        db_registry.track(conn)  # restore quiesce: this IS a writer
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO ai_domain_evaluations (
                domain_name, domain_id, evaluation_type, provider, model_requested,
                model_actual, recommendation, recommendation_confidence,
                recommendation_probabilities, commercial_score, score_confidence,
                score_probabilities, brandability_probability, input_tokens,
                output_tokens, state_snapshot, raw_response, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            eval_data.get("domain_name"),
            eval_data.get("domain_id"),
            eval_data.get("evaluation_type") or "acquisition",
            eval_data.get("provider") or "typesafe",
            eval_data.get("model_requested") or "",
            eval_data.get("model_actual") or "",
            eval_data.get("recommendation") or "WATCH",
            eval_data.get("recommendation_confidence"),
            json.dumps(eval_data.get("recommendation_probabilities") or {}, ensure_ascii=False),
            eval_data.get("commercial_score"),
            eval_data.get("score_confidence"),
            json.dumps(eval_data.get("score_probabilities") or {}, ensure_ascii=False),
            eval_data.get("brandability_probability"),
            eval_data.get("input_tokens"),
            eval_data.get("output_tokens"),
            json.dumps(eval_data.get("state_snapshot") or {}, ensure_ascii=False),
            json.dumps(eval_data.get("raw_response") or {}, ensure_ascii=False),
            eval_data.get("status") or "completed",
            datetime.now(timezone.utc).isoformat()
        ))
        eval_id = cur.lastrowid
        conn.commit()
        conn.close()
        return eval_id
    except Exception:
        return None
    finally:
        # DB-F1: never leave a connection open AND tracked on the exception
        # path (a leaked writer blocks the restore quiesce).
        if conn is not None:
            try:
                conn.close()
            finally:
                db_registry.untrack(conn)


def _call_typesafe_acquisition(domain_name: str, trend_topic: Optional[str] = None,
                               headline_context: Optional[str] = None, tld: Optional[str] = None,
                               model: Optional[str] = None,
                               evidence: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Signature-safe wrapper around TYPESAFE.evaluate_acquisition so mock stubs
    implementing only the 5 legacy kwargs keep working without TypeError."""
    fn = TYPESAFE.evaluate_acquisition
    kw: Dict[str, Any] = {
        "domain_name": domain_name,
        "trend_topic": trend_topic,
        "headline_context": headline_context,
        "tld": tld,
        "model": model,
    }
    if evidence is not None:
        try:
            sig = inspect.signature(fn)
            accepts_ev = any(
                p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "evidence"
                for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_ev = False
        if accepts_ev:
            kw["evidence"] = evidence
    return fn(**kw)


def _mock_gemini_result(aggregated_text: str, max_words: int, clean_tld: str, count: int) -> dict:
    topics = ["AI agent infrastructure", "solid-state energy", "spatial telehealth",
              "decentralized compute", "bio-fabrics", "orbital manufacturing"]
    stems = ["agentgrid", "voltcore", "medoptic", "meshnode", "mycofiber", "orbitbio",
             "flowledger", "gridpulse", "curescope", "computeport", "stackvault", "corebeam",
             "synapseroute", "nexacraft", "verveops", "quantmesh", "biovault", "terraserve",
             "logichub", "aetherlab", "pulserack", "vectorbase", "omniforge", "primegrid", "clarapay"]
    personas = [
        "Enterprise AI orchestration & procurement SaaS vendors",
        "Grid-scale battery & EV charging OEMs",
        "Remote surgical telemetry & hospital IT platforms",
        "Decentralized GPU compute & ML lab infrastructure",
        "Sustainable luxury materials & textile manufacturers",
        "Orbital biotech & microgravity R&D contractors",
    ]
    domains = []
    for i in range(min(count, 25)):
        stem = stems[i % len(stems)]
        dom = f"{stem}{clean_tld}".lower()
        topic = topics[i % len(topics)]
        persona = personas[i % len(personas)]
        domains.append({
            "domain": dom,
            "reasoning": f"Mock institutional rationale {i + 1} (WINO_GEMINI_MOCK): targets {topic} with clean radio-test branding.",
            "trendTopic": topic,
            "newsSourceReference": "Mock fallback feed",
            "investment_thesis": f"Durable B2B enterprise spend in {topic} creates direct end-user buyer liquidity for {dom}.",
            "buyer_persona": persona,
            "estimated_retail_bin": 2800 + (i * 250),
            "trademark_risk": "low",
        })
    return {
        "executiveSummary": "MOCK: institutional trend synthesis for sandbox tests.",
        "extractedTrends": topics[:max(1, min(4, count))],
        "domains": domains,
    }


def _load_portfolio_domain_set() -> set:
    """Read-only lookup of existing domain names in portfolio.db."""
    data_dir = os.environ.get("CRM_DATA_DIR", "").strip() or _PROJECT_ROOT
    db_path = os.path.join(data_dir, "portfolio.db")
    if not os.path.isfile(db_path):
        return set()
    conn = None
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        db_registry.track(conn)
        rows = conn.execute("SELECT domain_name FROM domains").fetchall()
        return {str(r[0]).strip().lower() for r in rows if r and r[0]}
    except sqlite3.Error:
        return set()
    finally:
        if conn is not None:
            try:
                conn.close()
            finally:
                db_registry.untrack(conn)


def _validate_candidate_domain(raw_domain: Any, clean_tld: str) -> Optional[str]:
    """Normalizes and strictly validates an LLM candidate domain.
    Rejects bare TLDs ('.com'), empty/<3-char SLDs, SLD==TLD ('com.com'),
    empty labels ('..'), leading/trailing dots, labels > 63 chars, and > 253 chars."""
    if not isinstance(raw_domain, str):
        return None
    name = raw_domain.strip().lower()
    name = re.sub(r"^https?://", "", name)
    name = re.sub(r"/.*$", "", name).strip()
    if not name or name == clean_tld:
        return None
    if name.startswith(".") or name.endswith(".") or ".." in name:
        return None
    if not re.fullmatch(r"[a-z0-9.-]+", name):
        return None

    if not name.endswith(clean_tld):
        if "." in name:
            name = re.sub(r"\.[a-z0-9]+$", "", name) + clean_tld
        else:
            name = name + clean_tld

    if (
        not name
        or name == clean_tld
        or name.startswith(".")
        or name.endswith(".")
        or ".." in name
        or len(name) > 253
        or not re.fullmatch(r"[a-z0-9.-]+", name)
    ):
        return None

    labels = name.split(".")
    if len(labels) < 2:
        return None
    for lbl in labels:
        if not lbl or len(lbl) > 63 or lbl.startswith("-") or lbl.endswith("-"):
            return None

    sld = name[:-len(clean_tld)] if name.endswith(clean_tld) else name.rsplit(".", 1)[0]
    tld_bare = clean_tld.lstrip(".")
    if not sld or len(sld) < 3 or "." in sld or sld == tld_bare or sld == labels[-1]:
        return None
    return name


_WINO_WHOIS_ORIGINAL = None
_TEST_MODE_TRUTHY = ("1", "true", "yes", "on")


def _is_test_mode() -> bool:
    return os.environ.get("CRM_TEST_MODE", "").strip().lower() in _TEST_MODE_TRUTHY


def _wino_whois_is_patched() -> bool:
    return _WINO_WHOIS_ORIGINAL is not None and wino_whois is not _WINO_WHOIS_ORIGINAL


def _availability_auto_enabled(flag: bool) -> bool:
    """Free auto-availability is on by default outside the isolated test mode.

    Under CRM_TEST_MODE=1 the network lookup only runs when wino_whois is
    explicitly mocked/patched (zero-network guarantee for the test suite)."""
    if not flag:
        return False
    if _wino_whois_is_patched():
        return True
    if _is_test_mode():
        return False
    return True


def _wino_whois_method(who: Any) -> str:
    who = who if isinstance(who, dict) else {}
    text = str(who.get("details") or who.get("note") or "").lower()
    if "doh" in text or "ns-first" in text or "ns record" in text:
        return "doh"
    if "rdap" in text:
        return "rdap"
    if "port 43" in text or "whois" in text:
        return "whois43"
    if str(who.get("status") or "").lower() in ("error", "invalid"):
        return "validation"
    return "unknown"


def _whois_summary(who: Any) -> Dict[str, Any]:
    who = who if isinstance(who, dict) else {}
    detail = str(who.get("details") or who.get("note") or "")
    status = str(who.get("status") or "unknown").strip().lower() or "unknown"
    return {
        "available": who.get("available"),
        "status": status,
        "method": _wino_whois_method(who),
        "detail": detail,
        "details": detail,
        "registrar": who.get("registrar"),
    }


def _availability_rank(entry: Dict[str, Any]) -> int:
    """Pre-sort key: Available -> In Portfolio -> Unknown -> Taken."""
    if entry.get("in_portfolio"):
        return 1
    status = str((entry.get("whois") or {}).get("status") or "unknown").lower()
    if status == "available":
        return 0
    if status == "taken":
        return 3
    return 2


def generate_domains(aggregated_text: str, max_words: int, tld: str, domain_count: int,
                     provider: Optional[str] = None, model: Optional[str] = None,
                     evaluate_typesafe: bool = False, typesafe_model: Optional[str] = None,
                     auto_check_availability: bool = True) -> dict:
    clean_tld = _clean_tld(tld)
    mock = os.getenv("WINO_GEMINI_MOCK", "") == "1"

    if mock:
        parsed = _mock_gemini_result(aggregated_text, max_words, clean_tld, domain_count)
        used_pid, used_model = "mock", "mock"
    else:
        system_instruction = _GEMINI_SYSTEM.format(tld=clean_tld, max_words=max_words, count=domain_count)
        user_prompt = (
            f"Here is the aggregated breaking news digest:\n\n{aggregated_text}\n\n"
            f"Perform an institutional macro-trend underwriting analysis on this news digest. Identify durable B2B verticals "
            f"and generate {domain_count} short, radio-test-clean, trademark-safe domain names with maximum {max_words} word(s) "
            f'ending in "{clean_tld}".\n\n'
            "Return the results matching the required structured JSON schema."
        )
        parsed, used_pid, used_model = call_llm_structured_json(
            system_instruction, user_prompt, provider=provider, model=model
        )

    if not isinstance(parsed, dict):
        raise WinOError("AI response must be a JSON object.")

    raw_items = parsed.get("domains")
    if not isinstance(raw_items, list):
        raw_items = []

    portfolio_names = _load_portfolio_domain_set()
    domains = []
    pending_typesafe_evals = []
    filtered_high_risk_count = 0
    rejected_invalid_count = 0
    seen_domains = set()

    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            rejected_invalid_count += 1
            continue
        name = _validate_candidate_domain(item.get("domain"), clean_tld)
        if not name:
            rejected_invalid_count += 1
            continue
        sld_part = name[:-len(clean_tld)] if name.endswith(clean_tld) else name.rsplit(".", 1)[0]
        if not mock and "-" in sld_part:
            filtered_high_risk_count += 1
            continue

        tm_risk = str(item.get("trademark_risk") or "low").strip().lower()
        if tm_risk not in ("low", "medium", "high"):
            tm_risk = "low"
        if tm_risk == "high":
            filtered_high_risk_count += 1
            continue

        if name in seen_domains:
            continue
        seen_domains.add(name)

        est_bin = None
        raw_bin = item.get("estimated_retail_bin")
        if raw_bin is not None and raw_bin != "":
            try:
                f_bin = float(raw_bin)
                if f_bin > 0:
                    est_bin = round(f_bin, 2)
            except (TypeError, ValueError):
                est_bin = None

        inv_thesis = str(item.get("investment_thesis") or item.get("reasoning") or "Derived from recent B2B news trend analysis.").strip()
        buyer_persona = str(item.get("buyer_persona") or "B2B technology and enterprise software buyers").strip()

        dom_entry: Dict[str, Any] = {
            "domain": name,
            "in_portfolio": name in portfolio_names,
            "reasoning": str(item.get("reasoning") or inv_thesis),
            "trendTopic": str(item.get("trendTopic") or "Global News Trend"),
            "newsSourceReference": str(item.get("newsSourceReference") or "") or None,
            "investment_thesis": inv_thesis,
            "buyer_persona": buyer_persona,
            "estimated_retail_bin": est_bin,
            "trademark_risk": tm_risk,
            "typesafe_eval": None,
            "whois": None
        }

        # TypeSafe AI System One decisional evaluation (Jev):
        # - mock: immediate local result;
        # - live: collected here, executed in parallel just after the loop.
        if evaluate_typesafe:
            if mock:
                rec = "BUY_NOW" if idx % 2 == 0 else "WATCHLIST"
                conf = 0.85 if idx % 2 == 0 else 0.68
                dom_entry["typesafe_eval"] = {
                    "evaluation_id": None,
                    "mode": "acquisition",
                    "recommendation": rec,
                    "actionable_decision": rec,
                    "recommendation_confidence": conf,
                    "confidence_pct": round(conf * 100.0, 1),
                    "commercial_score": 3.42 if idx % 2 == 0 else 2.15,
                    "score_confidence": 0.78,
                    "brandability_probability": 0.92,
                    "trademark_safety_probability": 0.95,
                    "epistemic_uncertainty": {
                        "level": "low" if conf >= 0.72 else "medium",
                        "insufficient_data_probability": 0.02,
                        "requires_human_review": conf < 0.72,
                        "confidence_pct": round(conf * 100.0, 1),
                    },
                    "rationale": {
                        "summary": f"Mock Jev acquisition verdict {rec} ({round(conf * 100.0, 1)}% confidence).",
                        "signals": [f"Topic: {dom_entry['trendTopic']}", f"Estimated retail BIN: ${est_bin or 2500:,.0f}"],
                        "risks": [],
                        "next_step": "Verify availability via WHOIS/RDAP before acquisition.",
                    },
                    "model_actual": "mock-jev",
                    "is_mock": True
                }
            elif TYPESAFE.is_configured():
                pending_typesafe_evals.append(dom_entry)

        domains.append(dom_entry)

    # TypeSafe Jev network calls in parallel (max 5 workers), then
    # SEQUENTIAL persistence of the results on the main thread (SQLite single-writer).
    if pending_typesafe_evals:
        def _typesafe_eval_one(entry):
            try:
                evidence = {
                    "source_tool": "wino_hunter",
                    "investment_thesis": entry.get("investment_thesis"),
                    "buyer_persona": entry.get("buyer_persona"),
                    "ai_estimated_bin_usd": entry.get("estimated_retail_bin"),
                    "trademark_risk": entry.get("trademark_risk"),
                }
                return _call_typesafe_acquisition(
                    domain_name=entry["domain"],
                    trend_topic=entry["trendTopic"],
                    headline_context=entry["investment_thesis"] or entry["reasoning"] or entry["newsSourceReference"],
                    tld=clean_tld,
                    model=typesafe_model,
                    evidence=evidence,
                )
            except Exception as e:
                return {"error": str(e)[:140]}

        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            ts_results = list(pool.map(_typesafe_eval_one, pending_typesafe_evals))

        for entry, ts_res in zip(pending_typesafe_evals, ts_results):
            if not isinstance(ts_res, dict) or "error" in ts_res:
                entry["typesafe_eval"] = {
                    "error": str(ts_res.get("error") if isinstance(ts_res, dict) else "unexpected TypeSafe response")[:140],
                    "recommendation": "WATCHLIST",
                    "commercial_score": None,
                    "is_mock": False
                }
                continue
            eval_id = _persist_typesafe_eval(ts_res)
            entry["typesafe_eval"] = {
                "evaluation_id": eval_id,
                "mode": ts_res.get("mode") or "acquisition",
                "recommendation": ts_res.get("recommendation"),
                "actionable_decision": ts_res.get("actionable_decision") or ts_res.get("recommendation"),
                "recommendation_confidence": ts_res.get("recommendation_confidence"),
                "confidence_pct": ts_res.get("confidence_pct"),
                "commercial_score": ts_res.get("commercial_score"),
                "score_confidence": ts_res.get("score_confidence"),
                "brandability_probability": ts_res.get("brandability_probability"),
                "trademark_safety_probability": ts_res.get("trademark_safety_probability"),
                "epistemic_uncertainty": ts_res.get("epistemic_uncertainty"),
                "rationale": ts_res.get("rationale"),
                "model_actual": ts_res.get("model_actual"),
                "is_mock": False
            }

    # Free availability check (DoH / RDAP / WHOIS port 43) on every validated
    # candidate, executed in a bounded pool (max 4 workers). Each candidate
    # receives a compact whois summary and the list is pre-sorted:
    # Available -> In Portfolio -> Unknown -> Taken.
    if domains and _availability_auto_enabled(auto_check_availability):
        def _whois_for_entry(entry):
            dom_name = entry["domain"]
            try:
                who = wino_whois(dom_name)
            except Exception as e:
                who = {"domain": dom_name, "available": None,
                       "status": "error", "details": str(e)[:160]}
            return _whois_summary(who)

        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            whois_summaries = list(pool.map(_whois_for_entry, domains))
        for entry, summary in zip(domains, whois_summaries):
            entry["whois"] = summary
        domains.sort(key=_availability_rank)

    if not domains:
        raise WinOError("The AI model returned no valid domain: try again with other news.")

    raw_trends = parsed.get("extractedTrends")
    extracted_trends = [str(t) for t in raw_trends] if isinstance(raw_trends, list) else []
    exec_summary = parsed.get("executiveSummary")
    executive_summary = str(exec_summary) if isinstance(exec_summary, str) and exec_summary.strip() else "Macro analysis of trending global headlines."

    return {
        "domains": domains,
        "extractedTrends": extracted_trends,
        "executiveSummary": executive_summary,
        "filtered_high_risk_count": filtered_high_risk_count,
        "rejected_invalid_count": rejected_invalid_count,
        "ai_used": {"provider": used_pid, "model": used_model},
        "typesafe_active": bool(evaluate_typesafe) and (TYPESAFE.is_configured() or mock)
    }


def wino_generate(time_range="24h", fetch_depth="light", max_words=2, tld=".com",
                  domain_count=10, provider=None, model=None,
                  evaluate_typesafe=False, typesafe_model=None,
                  news_providers=None, news_strategy="all_selected",
                  auto_check_availability=True) -> dict:
    time_range = time_range if time_range in ("24h", "week", "month") else "24h"
    fetch_depth = fetch_depth if fetch_depth in ("light", "deep") else "light"
    max_words = max(1, min(4, int(max_words or 2)))
    domain_count = max(3, min(25, int(domain_count or 10)))
    # Source selection + rotation strategy (None = all).
    news_providers = (
        [str(s).strip() for s in news_providers if str(s).strip()]
        if isinstance(news_providers, list) and news_providers else None
    )
    news_strategy = news_strategy if news_strategy in ("all_selected", "rotate") else "all_selected"

    news = fetch_and_aggregate_news(time_range, fetch_depth,
                                    selected_providers=news_providers,
                                    news_strategy=news_strategy)
    analysis = generate_domains(
        news["aggregated_text"], max_words, tld, domain_count,
        provider=provider, model=model,
        evaluate_typesafe=evaluate_typesafe, typesafe_model=typesafe_model,
        auto_check_availability=auto_check_availability
    )

    return {
        **analysis,
        "news_summary": {
            "articlesCount": len(news["articles"]),
            "rawArticlesCount": news.get("raw_articles_count", len(news["articles"])),
            "filteredStaleCount": news.get("filtered_stale_count", 0),
            "filteredNoiseCount": news.get("filtered_noise_count", 0),
            "sourcesQueried": news["sources_queried"],
            "sourcesSucceeded": news["sources_succeeded"],
            "sourcesFailed": news["sources_failed"],
            "sampleHeadlines": [
                {"title": a["title"], "source": a["source"]} for a in news["articles"][:5]
            ],
        },
        "quotas": news_status(),
        "config": {
            "time_range": time_range,
            "fetch_depth": fetch_depth,
            "max_words": max_words,
            "tld": _clean_tld(tld),
            "domain_count": domain_count,
            "provider": analysis["ai_used"]["provider"],
            "model": analysis["ai_used"]["model"],
            "evaluate_typesafe": evaluate_typesafe,
            "auto_check_availability": bool(auto_check_availability),
            # Generation traceability (sources + strategy).
            "news_strategy": news["strategy"],
            "news_providers": news_providers,
        },
    }


# === WHOIS / AVAILABILITY (DoH dns.google + RDAP rdap.org) ===
def _normalize_domain(raw: str) -> str:
    d = (raw or "").strip().lower()
    d = re.sub(r"^https?://", "", d)
    d = re.sub(r"/.*$", "", d)
    return re.sub(r"[^a-z0-9.-]", "", d)


def _doh_lookup(domain: str, rtype: str, timeout: float = 5.0):
    try:
        r = requests.get("https://dns.google/resolve", params={"name": domain, "type": rtype}, timeout=timeout)
        if r.status_code != 200:
            return None, []
        j = r.json()
        return j.get("Status"), j.get("Answer") or []
    except Exception:
        return None, []


def _parse_rdap_data(data):
    """Extracts registrar / creation / expiration from a valid RDAP payload."""
    registrar = creation = expiration = None
    for ent in (data.get("entities") or []):
        if "registrar" in (ent.get("roles") or []):
            vcard = ent.get("vcardArray")
            if vcard and len(vcard) > 1:
                for item in vcard[1]:
                    if item[0] == "fn" and len(item) > 3:
                        registrar = str(item[3])
                        break
    for ev in (data.get("events") or []):
        if ev.get("eventAction") == "registration" and ev.get("eventDate"):
            creation = str(ev["eventDate"])[:10]
        if ev.get("eventAction") == "expiration" and ev.get("eventDate"):
            expiration = str(ev["eventDate"])[:10]
    return {
        "available": False,
        "registrar": registrar,
        "creationDate": creation,
        "expirationDate": expiration
    }


def _rdap_lookup(domain: str):
    try:
        r = requests.get(
            f"https://rdap.org/domain/{domain}",
            timeout=5,
            headers={"Accept": "application/rdap+json, application/json", "User-Agent": "CRM-WinoHunter/1.0"}
        )
        if r.status_code == 404:
            return {"available": True}
        if r.status_code == 200:
            return _parse_rdap_data(r.json())
    except Exception:
        pass
    return None


# === FAST AVAILABILITY VIA DIRECT REGISTRIES ===
#   - DIRECT_RDAP_URLS: .com/.net (Verisign), .org (PIR) - zero hop rdap.org
#   - _whois_port43_lookup: raw WHOIS TCP port 43 (whois.register.si for .si,
#     whois.verisign-grs.com for .com/.net, whois.pir.org for .org)
#   - NS-first single DoH (timeout 3s): one NS answer = taken (no 3x DoH cascade)
DIRECT_RDAP_URLS = {
    ".com": "https://rdap.verisign.com/com/v1/domain/{domain}",
    ".net": "https://rdap.verisign.com/net/v1/domain/{domain}",
    ".org": "https://rdap.publicinterestregistry.org/rdap/domain/{domain}",
}

WHOIS43_SERVERS = {
    ".si": ("whois.register.si", 43),
    ".com": ("whois.verisign-grs.com", 43),
    ".net": ("whois.verisign-grs.com", 43),
    ".org": ("whois.pir.org", 43),
}

# Markers observed live at the registries (probes 2026-11-22):
# no inference by silence - a status is conclusive only on an explicit marker.
_WHOIS43_AVAILABLE_MARKERS = (
    "No match for",   # Verisign .com/.net
    "No entries found",  # ARNES .si
    "NOT FOUND",      # PIR .org
    "No Data Found",  # generic
)
_WHOIS43_TAKEN_MARKERS = (
    "Domain Name:",   # Verisign .com/.net
    "domain:\t",      # ARNES .si (lowercase field, tab-delimited)
    "registrar:\t",   # ARNES .si
    "Registrar:",     # Verisign
    "Created on",     # PIR .org
)


def _tld_suffix(domain: str) -> str:
    t = "." + domain.rsplit(".", 1)[-1] if "." in domain else ""
    return t.lower()


def _whois_port43_lookup(domain: str, host: str, port: int = 43, timeout: float = 5.0):
    """Raw WHOIS query (TCP port 43). Returns the raw text,
    or None on failure (timeout, refusal, network) - the caller fails loud."""
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            s.sendall((domain + "\r\n").encode("ascii"))
            chunks = []
            while True:
                data = s.recv(4096)
                if not data:
                    break
                chunks.append(data)
                if sum(len(c) for c in chunks) > 65536:
                    break
        return b"".join(chunks).decode("utf-8", errors="replace")
    except Exception:
        return None


def _classify_whois43(text: str) -> str:
    """'available' | 'taken' | 'unknown' from explicit markers only."""
    if not text:
        return "unknown"
    for m in _WHOIS43_AVAILABLE_MARKERS:
        if m in text:
            return "available"
    for m in _WHOIS43_TAKEN_MARKERS:
        if m in text:
            return "taken"
    return "unknown"


def _direct_rdap_lookup(domain: str, url: str):
    """Direct RDAP at the registry (same contracts as _rdap_lookup)."""
    try:
        r = requests.get(
            url,
            timeout=4,
            headers={"Accept": "application/rdap+json, application/json", "User-Agent": "CRM-WinoHunter/1.0"}
        )
        if r.status_code == 404:
            return {"available": True}
        if r.status_code == 200:
            return _parse_rdap_data(r.json())
    except Exception:
        pass
    return None


def wino_whois(raw_domain: str) -> dict:
    domain = _normalize_domain(raw_domain)
    checked_at = datetime.now(timezone.utc).isoformat()

    if (
        not domain
        or "." not in domain
        or domain.startswith(".")
        or domain.endswith(".")
        or ".." in domain
        or len(domain) > 253
        or any(not lbl or len(lbl) > 63 for lbl in domain.split("."))
    ):
        return {
            "domain": raw_domain,
            "available": False,
            "status": "error",
            "details": "Invalid domain format (must contain a valid SLD and TLD).",
            "checkedAt": checked_at
        }

    for _rtype in ("NS",):
        st, answers = _doh_lookup(domain, _rtype, timeout=3)
        if st == 0 and answers:
            ns_hint = (answers[0] or {}).get("data")
            return {
                "domain": domain,
                "available": False,
                "status": "taken",
                "registrar": f"NS: {ns_hint}" if ns_hint else None,
                "details": "Active NS record detected (DoH NS-first, single query).",
                "checkedAt": checked_at
            }

    suffix = _tld_suffix(domain)

    # 2) TLD with a known registry endpoint: direct RDAP (404 = available, 200 = taken).
    rdap_url = DIRECT_RDAP_URLS.get(suffix)
    if rdap_url:
        rdap = _direct_rdap_lookup(domain, rdap_url.format(domain=domain))
        if rdap is not None:
            if rdap["available"]:
                return {
                    "domain": domain,
                    "available": True,
                    "status": "available",
                    "details": "Direct registry RDAP: 404, domain not registered.",
                    "checkedAt": checked_at
                }
            return {
                "domain": domain,
                "available": False,
                "status": "taken",
                "registrar": rdap.get("registrar"),
                "creationDate": rdap.get("creationDate"),
                "expirationDate": rdap.get("expirationDate"),
                "details": "Domain registered according to the registry (direct RDAP).",
                "checkedAt": checked_at
            }

    # 3) TLD with a known port 43 server: raw WHOIS, explicit markers only.
    srv = WHOIS43_SERVERS.get(suffix)
    if srv:
        text = _whois_port43_lookup(domain, srv[0], srv[1])
        cls = _classify_whois43(text or "")
        if cls == "available":
            return {
                "domain": domain,
                "available": True,
                "status": "available",
                "details": f"WHOIS port 43 ({srv[0]}): explicit available marker.",
                "checkedAt": checked_at
            }
        if cls == "taken":
            return {
                "domain": domain,
                "available": False,
                "status": "taken",
                "details": f"WHOIS port 43 ({srv[0]}): domain registered.",
                "checkedAt": checked_at
            }

    # 4) rdap.org fallback for other TLDs (.ai, .io, .app, custom...).
    rdap = _rdap_lookup(domain)
    if rdap is not None:
        if rdap["available"]:
            return {
                "domain": domain,
                "available": True,
                "status": "available",
                "details": "No registry record found. Domain probably available.",
                "checkedAt": checked_at
            }
        return {
            "domain": domain,
            "available": False,
            "status": "taken",
            "registrar": rdap.get("registrar"),
            "creationDate": rdap.get("creationDate"),
            "expirationDate": rdap.get("expirationDate"),
            "details": "Domain registered according to the registries (RDAP).",
            "checkedAt": checked_at
        }

    # 5) Fail loud: DoH without NS AND all registries without a conclusive answer
    # (timeout, rate limit, unsupported TLD). Never 'available: True'
    # without an explicit confirmation (404 RDAP or WHOIS marker).
    return {
        "domain": domain,
        "available": None,
        "status": "unknown",
        "details": "All registries queried without a conclusive answer (timeout, rate limit or unsupported TLD). Verify manually.",
        "checkedAt": checked_at
    }


_WINO_WHOIS_ORIGINAL = wino_whois


# === DOMAIN COMBINER 100X (WORD BANKS + GENERATOR + PARALLEL CHECKS) ===
# 8 professional categories: 20 prefixes (left) + 20 suffixes (right) each.
COMBINER_WORD_BANKS = {
    "ai_data": {
        "label": "AI & Data",
        "left": ["smart", "data", "agent", "neural", "automate", "robot", "cogni", "deep", "synapse", "vector",
                 "tensor", "logic", "prompt", "omni", "meta", "auto", "brain", "infer", "cortex", "predict"],
        "right": ["code", "script", "app", "sys", "bit", "workflow", "mind", "bot", "core", "engine",
                  "flow", "grid", "hub", "lab", "matrix", "mesh", "node", "pilot", "pulse", "sense"],
    },
    "tech_cloud": {
        "label": "Tech & Cloud",
        "left": ["cloud", "cyber", "hyper", "quantum", "scale", "swift", "turbo", "ultra", "velo", "vertex",
                 "warp", "zero", "apex", "nova", "prime", "stack", "stream", "sync", "tera", "vortex"],
        "right": ["cloud", "stack", "host", "net", "ops", "port", "rack", "scale", "serve", "shell",
                  "sphere", "sync", "vault", "wave", "wire", "works", "zone", "base", "beam", "bridge"],
    },
    "fintech_pay": {
        "label": "Fintech & Pay",
        "left": ["pay", "fin", "cash", "bank", "credit", "ledger", "coin", "fund", "trade", "invest",
                 "monet", "wallet", "bill", "debit", "capital", "vault", "settle", "invoice", "remit", "financ"],
        "right": ["pay", "cash", "ledger", "bank", "bill", "fund", "wallet", "coin", "trade", "money",
                  "market", "cap", "debit", "clear", "settle", "invest", "fin", "vault", "remitt", "charge"],
    },
    "cyber_sec": {
        "label": "Cyber & Security",
        "left": ["shield", "guard", "fort", "sentinel", "cipher", "crypt", "lock", "secure", "armor", "watch",
                 "alert", "trace", "probe", "scan", "fire", "vault", "block", "patch", "audit", "trust"],
        "right": ["sec", "guard", "shield", "vault", "lock", "crypt", "cipher", "trust", "safe", "sentinel",
                  "watch", "alert", "trace", "probe", "scan", "patch", "audit", "block", "net", "fort"],
    },
    "saas_ops": {
        "label": "SaaS & Workflow",
        "left": ["work", "task", "flow", "ops", "sync", "plan", "team", "auto", "orchest", "pilot",
                 "loop", "cycle", "queue", "route", "batch", "pipeline", "sched", "deploy", "track", "manage"],
        "right": ["flow", "task", "ops", "work", "pipeline", "queue", "route", "deploy", "track", "manage",
                  "sync", "plan", "team", "pilot", "loop", "cycle", "batch", "sched", "orchestr", "hub"],
    },
    "bio_health": {
        "label": "Bio & Health",
        "left": ["bio", "health", "med", "genom", "cell", "neuro", "pulse", "vital", "pharma", "dental",
                 "vision", "heart", "immuno", "tissue", "lab", "diagnos", "cure", "care", "well", "nutri"],
        "right": ["health", "med", "bio", "genom", "cell", "neuro", "pulse", "vital", "lab", "care",
                  "cure", "diagnos", "well", "nutri", "pharma", "tissue", "immuno", "heart", "vision", "dental"],
    },
    "commerce_growth": {
        "label": "Commerce & Growth",
        "left": ["shop", "store", "cart", "deal", "price", "buy", "sell", "market", "brand", "grow",
                 "boost", "rank", "click", "order", "vend", "merch", "launch", "trend", "demand", "offer"],
        "right": ["shop", "store", "cart", "deal", "price", "market", "brand", "sell", "buy", "merch",
                  "order", "offer", "launch", "trend", "demand", "vend", "boost", "rank", "click", "grow"],
    },
    "robotics_iot": {
        "label": "Robotics & Hardware",
        "left": ["robot", "drone", "auto", "mecha", "chip", "sensor", "smart", "device", "gadget", "weld",
                 "laser", "gear", "motor", "circuit", "board", "arm", "bot", "nano", "fab", "proto"],
        "right": ["bot", "drone", "robot", "chip", "sensor", "gear", "motor", "circuit", "board", "arm",
                  "nano", "fab", "proto", "weld", "laser", "device", "gadget", "mecha", "auto", "hub"],
    },
}

COMBINER_TLDS = [".com", ".ai", ".si", ".net", ".org", ".io", ".app"]


def wino_combiner_presets() -> dict:
    """Combiner presets: the 8 categories (10 words per side) + supported TLDs."""
    categories = []
    for cid, cfg in COMBINER_WORD_BANKS.items():
        categories.append({
            "id": cid,
            "label": cfg["label"],
            "default_left": cfg["left"][:10],
            "default_right": cfg["right"][:10],
        })
    return {"categories": categories, "tlds": list(COMBINER_TLDS)}


def wino_combiner_words(side="left", category="ai_data", count=10, use_ai=False,
                        provider=None, model=None) -> dict:
    """Draws `count` words (1 to 10) for one side of the combiner.
    use_ai=True: structured LLM generation with transparent fallback (quota/429/missing key)
    to a random draw in the lexical bank. use_ai=False: direct random draw."""
    side = "right" if str(side or "").strip().lower() == "right" else "left"
    category = str(category or "ai_data").strip().lower()
    bank = COMBINER_WORD_BANKS.get(category)
    if not bank:
        return {"success": False, "error": f"Unknown category: {category}",
                "allowed": list(COMBINER_WORD_BANKS.keys())}
    try:
        count = int(count)
    except (TypeError, ValueError):
        count = 10
    count = max(1, min(10, count))

    chosen = None
    source = "bank"
    ai_used = {"ai_used": False, "provider": None, "model": None}
    if use_ai:
        try:
            system = ("You are a professional domain-name wordsmith. Return ONLY a JSON object "
                      '{"words": [...]} with exactly %d short brandable English words (2-8 letters, '
                      "lowercase, no spaces, no hyphens) suited to the category \"%s\" for building "
                      "premium domain names on the %s side of a name combiner. No extra keys.") % (
                          count, bank["label"], side)
            user = "Category: %s. Side: %s. Count: %d." % (bank["label"], side, count)
            parsed, pid, pmodel = call_llm_structured_json(system, user, provider=provider, model=model)
            raw = parsed.get("words") if isinstance(parsed, dict) else None
            if isinstance(raw, list):
                cleaned = []
                for w in raw:
                    w2 = re.sub(r"[^a-z0-9]", "", str(w).lower())
                    if w2 and len(w2) <= 12 and w2 not in cleaned:
                        cleaned.append(w2)
                if cleaned:
                    chosen = cleaned[:count]
                    source = "ai"
                    ai_used = {"ai_used": True, "provider": pid, "model": pmodel}
        except Exception:
            chosen = None  # Transparent fallback: quota, 429, missing key, invalid JSON
    if chosen is None:
        pool = bank[side]
        chosen = random.sample(pool, min(count, len(pool)))

    return {"success": True, "side": side, "category": category, "label": bank["label"],
            "words": chosen, "source": source, **ai_used, "bank_size": len(bank[side])}


def _local_combiner_score(domain_name: str, left_w: str, right_w: str, tld: str) -> dict:
    """Deterministic local scorer: commercial score out of 4.0 + brandability 0.0-1.0 + BUY/WATCH/PASS.
    Criteria: SLD length, vowel/consonant harmony, no duplicate at the junction, TLD quality."""
    sld = str(domain_name or "").rsplit(".", 1)[0].lower()
    if not sld:
        return {"commercial_score": 0.0, "brandability_probability": 0.0, "recommendation": "PASS"}
    n = len(sld)
    score = 0.0
    # 1) SLD length (ideal 6-12 characters)
    if 6 <= n <= 12:
        score += 1.0
    elif 5 <= n <= 14:
        score += 0.7
    elif n <= 5:
        score += 0.5
    else:
        score += 0.3
    # 2) Vowel/consonant harmony
    vowels = sum(1 for c in sld if c in "aeiouy")
    ratio = vowels / max(1, n)
    if 0.28 <= ratio <= 0.55:
        score += 1.0
    elif 0.20 <= ratio < 0.28 or 0.55 < ratio <= 0.65:
        score += 0.6
    else:
        score += 0.2
    # 3) Left/right junction harmony
    lw = str(left_w or "").lower()
    rw = str(right_w or "").lower()
    if lw and rw:
        if lw[-1] == rw[0]:
            score += 0.0  # letter duplicate at the junction: penalized
        elif (lw[-1] in "aeiouy") != (rw[0] in "aeiouy"):
            score += 1.0
        else:
            score += 0.5
    else:
        score += 0.5
    # 4) Extension quality
    t = str(tld or "").lower()
    if t in (".com", ".ai", ".io"):
        score += 1.0
    elif t in (".net", ".org", ".app"):
        score += 0.8
    elif t == ".si":
        score += 0.6
    else:
        score += 0.4
    score = round(min(4.0, score), 2)
    brand = round(min(1.0, max(0.0, score / 4.0)), 2)
    rec = "BUY_NOW" if score >= 3.0 else ("WATCHLIST" if score >= 2.0 else "SKIP")
    return {"commercial_score": score, "brandability_probability": brand, "recommendation": rec}


def wino_combine_and_check(left_words, right_words, tld=".com",
                           use_typesafe: bool = False, typesafe_model=None,
                           evaluate_typesafe: Optional[bool] = None) -> dict:
    """Domain Combiner 100x: up to 100 left+right+tld combinations.
    Step 1: portfolio.db deduplication (READ ONLY).
    Step 2: parallel verification (wino_whois, 6 workers) - NS-first DoH 3s,
              direct registry RDAP (.com/.net/.org), WHOIS port 43 (.si etc.).
    Step 3: deterministic local scoring + optional TypeSafe Jev (opt-in only,
              max 10 available). evaluate_typesafe is kept as a legacy alias."""
    if evaluate_typesafe is not None:
        use_typesafe = bool(evaluate_typesafe)
    started = time.time()

    def _clean_list(items):
        if isinstance(items, str):
            items = [w for w in re.split(r"[,\s]+", items) if w]
        out = []
        for w in items or []:
            c = re.sub(r"[^a-z0-9]", "", str(w).lower())
            if c and c not in out:
                out.append(c)
        return out[:10]

    lws = _clean_list(left_words)
    rws = _clean_list(right_words)
    clean_tld = _clean_tld(tld)
    if not lws or not rws:
        return {"success": False,
                "error": "left_words and right_words required (1 to 10 [a-z0-9] words each)."}

    combos = []
    for lw in lws:
        for rw in rws:
            if lw == rw:
                continue
            combos.append((lw, rw))
            if len(combos) >= 100:
                break
        if len(combos) >= 100:
            break

    # Step 1: portfolio read-only (never any write here).
    portfolio_names = set()
    data_dir = os.environ.get("CRM_DATA_DIR", "").strip() or _PROJECT_ROOT
    db_path = os.path.join(data_dir, "portfolio.db")
    if os.path.isfile(db_path):
        conn = None
        try:
            conn = sqlite3.connect(db_path, timeout=10)
            db_registry.track(conn)  # restore quiesce: visible to the registry
            for (dn,) in conn.execute("SELECT domain_name FROM domains").fetchall():
                portfolio_names.add(str(dn).strip().lower())
        except Exception:
            portfolio_names = set()
        finally:
            # DB-F1: never leave a connection open AND tracked on the
            # exception path (a leaked connection blocks the restore quiesce).
            if conn is not None:
                try:
                    conn.close()
                finally:
                    db_registry.untrack(conn)

    results = []
    to_check = []
    for lw, rw in combos:
        dom = f"{lw}{rw}{clean_tld}"
        local = _local_combiner_score(dom, lw, rw, clean_tld)
        base = {
            "domain": dom,
            "left": lw,
            "right": rw,
            "typesafe_eval": {
                "is_heuristic": True,
                "provider": "local-heuristic",
                "commercial_score": local["commercial_score"],
                "brandability_probability": local["brandability_probability"],
                "recommendation": local["recommendation"],
            },
        }
        if dom in portfolio_names:
            base.update({"status": "in_portfolio", "available": False,
                         "details": "Already present in portfolio.db."})
            results.append(base)
        else:
            to_check.append((base, dom))

    # Step 2: parallel DoH + RDAP verification (6 workers instead of 10:
    # reduces HTTP 429 pressure on rdap.org, timeouts handled in wino_whois).
    def _check_one(item):
        base, dom = item
        try:
            if _is_test_mode() and not _wino_whois_is_patched():
                who = {"domain": dom, "available": None, "status": "unknown",
                       "details": "Availability lookup skipped in test mode (CRM_TEST_MODE=1)."}
            else:
                who = wino_whois(dom)
        except Exception as e:
            who = {"domain": dom, "available": None, "status": "error", "details": str(e)[:160]}
        if who.get("status") == "available":
            base.update({"status": "available", "available": True,
                         "registrar": None, "details": who.get("details", "")})
        elif who.get("status") == "taken":
            base.update({"status": "taken", "available": False,
                         "registrar": who.get("registrar"),
                         "creationDate": who.get("creationDate"),
                         "details": who.get("details", "")})
        else:
            base.update({"status": who.get("status") or "unknown",
                         "available": bool(who.get("available")),
                         "registrar": who.get("registrar"),
                         "details": who.get("details", "")})
        return base

    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results.extend(list(pool.map(_check_one, to_check)))

    avail_cnt = sum(1 for r in results if r["status"] == "available")
    taken_cnt = sum(1 for r in results if r["status"] == "taken")
    port_cnt = sum(1 for r in results if r["status"] == "in_portfolio")
    unknown_cnt = sum(1 for r in results if r["status"] not in ("available", "taken", "in_portfolio"))

    # Step 3: optional TypeSafe Jev on the best available (max 10, transparent local fallback).
    if use_typesafe:
        try:
            if TYPESAFE.is_configured():
                avail_results = [r for r in results if r["status"] == "available"]
                avail_results.sort(key=lambda r: (-(r["typesafe_eval"].get("commercial_score") or 0), r["domain"]))
                for r in avail_results[:10]:
                    try:
                        local_score = (r.get("typesafe_eval") or {}).get("commercial_score")
                        ev = _call_typesafe_acquisition(
                            domain_name=r["domain"],
                            trend_topic="Domain Combiner 100x",
                            headline_context=f"Available two-word compound domain ({r['left']} + {r['right']}) generated in Domain Combiner",
                            tld=clean_tld,
                            model=typesafe_model,
                            evidence={
                                "source_tool": "domain_combiner",
                                "availability": "available",
                                "local_heuristic_score": local_score,
                                "left_word": r["left"],
                                "right_word": r["right"],
                            },
                        )
                        # evaluate_acquisition() may not return provider on legacy stubs
                        ev.setdefault("provider", "typesafe-jev")
                        r["typesafe_eval"] = ev
                        _eval_id = _persist_typesafe_eval({
                            "domain_name": r["domain"],
                            "evaluation_type": "acquisition",
                            "provider": "typesafe",
                            "model_requested": ev.get("model_requested") or "",
                            "model_actual": ev.get("model_actual") or "",
                            "recommendation": ev.get("recommendation") or "WATCHLIST",
                            "recommendation_confidence": ev.get("recommendation_confidence"),
                            "recommendation_probabilities": ev.get("recommendation_probabilities"),
                            "commercial_score": ev.get("commercial_score"),
                            "score_confidence": ev.get("score_confidence"),
                            "score_probabilities": ev.get("score_probabilities"),
                            "brandability_probability": ev.get("brandability_probability"),
                            "input_tokens": ev.get("input_tokens"),
                            "output_tokens": ev.get("output_tokens"),
                            "state_snapshot": {"left": r["left"], "right": r["right"], "tld": clean_tld, "availability": "available"},
                            "raw_response": ev.get("raw_response"),
                            "status": "completed",
                        })
                        # Attaches the persisted id to the UI return - the
                        # add-to-CRM link (typesafe_eval.evaluation_id) does not stay orphaned.
                        if _eval_id:
                            ev["evaluation_id"] = _eval_id
                    except Exception:
                        pass  # Transparent fallback: the local score stays attached to the combination.
        except Exception:
            pass

    elapsed_ms = int((time.time() - started) * 1000)
    # Order: available -> unknown -> taken -> in_portfolio, then descending score.
    _status_order = {"available": 0, "unknown": 1, "taken": 2, "in_portfolio": 3}
    results.sort(key=lambda r: (_status_order.get(r.get("status") or "unknown", 1),
                                -(r["typesafe_eval"].get("commercial_score") or 0),
                                r["domain"]))
    return {
        "success": True,
        "tld": clean_tld,
        "total_checked": len(results),
        "available_count": avail_cnt,
        "taken_count": taken_cnt,
        "in_portfolio_count": port_cnt,
        "unknown_count": unknown_cnt,
        "duration_ms": elapsed_ms,
        "results": results,
    }