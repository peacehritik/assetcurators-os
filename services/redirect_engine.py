#!/usr/bin/env python3
"""
Standalone Redirect Engine - Domain Portfolio CRM (VPS & Local profiles)
Path: redirect_engine.py
Routing: Host header -> portfolio.db lookup -> HTTP 302/301 to the marketplace.

Architecture rules:
  1. Single source of truth: read from portfolio.db (domains and app_settings tables).
  2. No hardcoded personal constants: SEDO_CAMPAIGN_ID / SEDO_PARTNER_ID read from .env or app_settings.
  3. Cloudflare protection: domains on Cloudflare (active websites) are strictly excluded.
  4. Anti-open-redirect & anti-XSS: strict HTTP 404 for unknown domains + HTML escaping.
"""

import os
import sys
import html
import json
import math
import re
import time
import base64
import binascii
import signal
import sqlite3
import threading
import datetime
import urllib.request
from collections import OrderedDict
from urllib.parse import urlparse, quote
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

# Portability: project root = parent of services/ (no hardcoded paths).
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if load_dotenv is not None:
    load_dotenv(os.path.join(_PROJECT_ROOT, '.env'))

# Project root on sys.path (internal imports work from any entry point).
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# Locate the portfolio.db database (project root, or CRM_DATA_DIR).
# Flat layout fallback: portfolio.db next to the module (no services/ folder).
_APP_DIR = _PROJECT_ROOT
DATA_DIR = os.environ.get("CRM_DATA_DIR", "").strip() or _APP_DIR
DB_PATH = os.path.join(DATA_DIR, "portfolio.db")
if not os.path.isfile(DB_PATH) and os.path.isfile(os.path.join(os.path.dirname(os.path.abspath(__file__)), "portfolio.db")):
    DATA_DIR = os.path.dirname(os.path.abspath(__file__))
    DB_PATH = os.path.join(DATA_DIR, "portfolio.db")

BIND_HOST = os.environ.get("REDIRECT_ENGINE_BIND", "0.0.0.0").strip() or "0.0.0.0"
BIND_PORT = int(os.environ.get("REDIRECT_ENGINE_PORT", "8080") or "8080")
DEFAULT_HTTP_CODE = int(os.environ.get("REDIRECT_DEFAULT_CODE", "302") or "302")
REDIRECT_ENGINE_ENABLED = os.environ.get("REDIRECT_ENGINE_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
# Trust X-Forwarded-For / X-Forwarded-Proto only behind an explicit trusted proxy.
REDIRECT_TRUST_PROXY = os.environ.get("REDIRECT_TRUST_PROXY", "0").strip().lower() in ("1", "true", "yes", "on")

# Anti-spam rate limit on POST /offer: 15-minute sliding window, max 10 submissions per IP.
_OFFER_RATE_BUCKETS = OrderedDict()
_OFFER_RATE_LOCK = threading.Lock()
_OFFER_RATE_WINDOW_SECONDS = 15 * 60
_OFFER_RATE_MAX_PER_WINDOW = 10
_OFFER_RATE_MAX_BUCKETS = 1024

# Global in-memory routing registry (Host -> Dict)
ROUTING_CACHE = {}
CACHE_LOCK = threading.RLock()
LAST_CACHE_UPDATE = 0
CURRENT_BRANDING = {}
STOREFRONT_INVENTORY = []


def get_db_connection():
    """Opens a thread-safe read-only connection to portfolio.db."""
    if not os.path.isfile(DB_PATH):
        return None
    uri = f"file:{os.path.abspath(DB_PATH)}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn
    except Exception:
        conn = sqlite3.connect(DB_PATH, timeout=5, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn


def get_db_write():
    """Write connection (only for lander offer capture) with foreign keys enabled."""
    if not os.path.isfile(DB_PATH):
        return None
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn
    except Exception:
        return None


def _check_offer_rate_limit(ip, now=None):
    """Sliding-window rate limiter with bounded LRU eviction on _OFFER_RATE_BUCKETS."""
    if now is None:
        now = time.time()
    key = str(ip or "unknown")
    with _OFFER_RATE_LOCK:
        existing = _OFFER_RATE_BUCKETS.get(key)
        bucket = [t for t in (existing or []) if now - t < _OFFER_RATE_WINDOW_SECONDS]
        if len(bucket) >= _OFFER_RATE_MAX_PER_WINDOW:
            _OFFER_RATE_BUCKETS[key] = bucket
            _OFFER_RATE_BUCKETS.move_to_end(key)
            return False
        if key not in _OFFER_RATE_BUCKETS:
            while len(_OFFER_RATE_BUCKETS) >= _OFFER_RATE_MAX_BUCKETS:
                _OFFER_RATE_BUCKETS.popitem(last=False)
        bucket.append(now)
        _OFFER_RATE_BUCKETS[key] = bucket
        _OFFER_RATE_BUCKETS.move_to_end(key)
        return True


def _resolve_sedo_campaign_id(cursor):
    """Reads the Sedo partner id from app_settings (portfolio.db) or .env (no hardcoded value)."""
    db_cid = ""
    try:
        row = cursor.execute(
            "SELECT value FROM app_settings WHERE key IN ('sedo_campaign_id', 'sedo_partner_id') AND value IS NOT NULL AND value != '' LIMIT 1"
        ).fetchone()
        if row and row["value"]:
            db_cid = str(row["value"]).strip()
    except Exception:
        pass
    return (
        db_cid
        or os.environ.get("SEDO_CAMPAIGN_ID", "").strip()
        or os.environ.get("SEDO_PARTNER_ID", "").strip()
    )


def _build_lander_target_url(lander, domain, sedo_cid):
    """Builds the official redirect URL based on the marketplace and the investor configuration."""
    safe_dom = quote(domain, safe=".-")
    if lander == "atom":
        return f"https://www.atom.com/name/{safe_dom}"
    if lander == "afternic":
        return f"https://www.afternic.com/forsale/{safe_dom}"
    if lander == "sedo":
        base = f"https://sedo.com/checkdomainoffer.php?language=us&domain={safe_dom}"
        if sedo_cid:
            return f"{base}&campaignId={quote(sedo_cid, safe='')}"
        return base
    if lander in ("spaceship", "sellerhub"):
        return ""
    if lander == "dynadot":
        return f"https://www.dynadot.com/market/listing/{safe_dom}"
    if lander == "unstoppable":
        return f"https://unstoppabledomains.com/d/{safe_dom}"
    return ""


def _is_cloudflare_row(row):
    """Determines whether the domain uses Cloudflare (in which case it must never be redirected)."""
    prov = str(row["dns_provider"] or "").strip().lower()
    ns = str(row["current_nameservers"] or "").strip().lower()
    return prov == "cloudflare" or ".ns.cloudflare.com" in ns or ns == "ns.cloudflare.com"


# ---------------------------------------------------------------------------
# Fail-safe offer notification helpers (Telegram / Slack, disabled in tests)
# ---------------------------------------------------------------------------

_TELEGRAM_PLACEHOLDERS = ("YOUR_TELEGRAM_BOT_TOKEN", "YOUR_TELEGRAM_CHAT_ID")


def _post_json_webhook(url, payload, timeout=6):
    """Best-effort JSON POST using stdlib urllib.request."""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "DomainHubRedirect/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return getattr(resp, "status", 200)


def _resolve_offer_telegram_creds():
    """Resolves Telegram bot token & chat id from env or encrypted app_settings."""
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if (not token or not chat_id) and os.path.isfile(DB_PATH):
        conn = get_db_connection()
        if conn:
            try:
                rows = conn.execute(
                    "SELECT key, value FROM app_settings WHERE key IN ('cfg:TELEGRAM_BOT_TOKEN', 'cfg:TELEGRAM_CHAT_ID')"
                ).fetchall()
                raw_map = {r["key"]: (r["value"] or "").strip() for r in rows}
                if not token and raw_map.get("cfg:TELEGRAM_BOT_TOKEN"):
                    val = raw_map["cfg:TELEGRAM_BOT_TOKEN"]
                    if val.startswith("enc:v"):
                        try:
                            from services import config_store
                            mk = config_store._get_master_key(conn)
                            val = config_store._decrypt_secret(val, mk, aad="cfg:TELEGRAM_BOT_TOKEN") or ""
                        except Exception:
                            val = ""
                    token = val.strip()
                if not chat_id and raw_map.get("cfg:TELEGRAM_CHAT_ID"):
                    chat_id = raw_map["cfg:TELEGRAM_CHAT_ID"].strip()
            except Exception:
                pass
            finally:
                conn.close()
    if token in _TELEGRAM_PLACEHOLDERS or chat_id in _TELEGRAM_PLACEHOLDERS:
        return "", ""
    if not token or not chat_id:
        return "", ""
    return token, chat_id


def _resolve_offer_slack_url():
    """Resolves Slack webhook URL from app_settings or env, validated via SSRF guard."""
    url = ""
    conn = get_db_connection()
    if conn:
        try:
            rows = conn.execute(
                "SELECT key, value FROM app_settings WHERE key IN ('alert_slack_webhook_url', 'watchlist_slack_webhook_url')"
            ).fetchall()
            vals = {r["key"]: (r["value"] or "").strip() for r in rows}
            url = vals.get("alert_slack_webhook_url") or vals.get("watchlist_slack_webhook_url") or ""
        except Exception:
            url = ""
        finally:
            conn.close()
    if not url:
        url = (os.environ.get("SLACK_WEBHOOK_URL") or "").strip()
    if not url:
        return ""
    try:
        from services import ssrf
        ssrf.validate_public_url(url)
    except Exception:
        return ""
    return url


def _notify_new_offer(domain, email, amount, message, lead_id=None):
    """Sends a fail-safe offer alert to configured Telegram / Slack channels."""
    if os.environ.get("CRM_TEST_MODE", "").strip() == "1":
        return {"telegram": False, "slack": False, "skipped": "test_mode"}

    results = {"telegram": False, "slack": False}
    amt_str = ""
    if amount is not None:
        amt_str = ("$%.2f" % amount) if (amount % 1) else ("$%d" % int(amount))
    snippet = " ".join(str(message or "").split())[:220]
    summary = "New Domain Offer: %s | Buyer: %s" % (domain, email)
    if amt_str:
        summary += " | Amount: %s USD" % amt_str
    if lead_id is not None:
        summary += " | Lead #%s" % lead_id
    if snippet:
        summary += "\n%s" % snippet

    token, chat_id = _resolve_offer_telegram_creds()
    if token and chat_id:
        try:
            tg_lines = [
                "<b>New Domain Offer</b>",
                "<b>Domain:</b> %s" % html.escape(str(domain)),
                "<b>Buyer:</b> %s" % html.escape(str(email)),
            ]
            if amt_str:
                tg_lines.append("<b>Offer:</b> %s USD" % html.escape(amt_str))
            if lead_id is not None:
                tg_lines.append("<b>Lead ID:</b> #%s" % html.escape(str(lead_id)))
            if snippet:
                tg_lines.append("<b>Message:</b> %s" % html.escape(snippet))
            tg_url = "https://api.telegram.org/bot%s/sendMessage" % quote(token, safe=":-_")
            _post_json_webhook(tg_url, {
                "chat_id": chat_id,
                "text": "\n".join(tg_lines)[:3800],
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            })
            results["telegram"] = True
        except Exception as exc:
            print(f"[OFFER NOTIFY TELEGRAM] {str(exc)[:180]}", file=sys.stderr)

    slack_url = _resolve_offer_slack_url()
    if slack_url:
        try:
            _post_json_webhook(slack_url, {"text": summary[:3000]})
            results["slack"] = True
        except Exception as exc:
            print(f"[OFFER NOTIFY SLACK] {str(exc)[:180]}", file=sys.stderr)

    return results


def _dispatch_offer_notification(domain, email, amount, message, lead_id=None):
    """Asynchronous fail-safe dispatcher; strictly disabled under CRM_TEST_MODE=1."""
    if os.environ.get("CRM_TEST_MODE", "").strip() == "1":
        return False
    t = threading.Thread(
        target=_notify_new_offer,
        args=(domain, email, amount, message, lead_id),
        daemon=True,
    )
    t.start()
    return True


# ---------------------------------------------------------------------------
# Sovereign lander + white-label storefront (HTML, single source
# shared between the standalone engine and the Flask preview of the CRM).
# ---------------------------------------------------------------------------

WHITE_LABEL_KEYS = (
    ('white_label_brand_name', ''),
    ('white_label_tagline', ''),
    ('white_label_logo_url', ''),
    ('white_label_favicon_url', ''),
    ('white_label_accent_color', '#10b981'),
    ('white_label_show_price', '1'),
    ('white_label_storefront_domain', ''),
    ('white_label_tracker_provider', ''),
    ('white_label_tracker_id', ''),
    ('white_label_footer', ''),
    ('white_label_x_url', ''),
    ('white_label_linkedin_url', ''),
)


def _safe_http_url(raw_url):
    """Allows only clean http/https URLs without CR/LF for head/img attributes."""
    val = str(raw_url or "").replace("\r", "").replace("\n", "").strip()
    if not val:
        return ""
    parsed = urlparse(val)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return val
    return ""


ALLOWED_BRAND_IMAGE_MIMES = frozenset((
    'image/png',
    'image/jpeg',
    'image/webp',
    'image/x-icon',
    'image/vnd.microsoft.icon',
))
BRAND_LOGO_MAX_BYTES = 256 * 1024
BRAND_FAVICON_MAX_BYTES = 128 * 1024
_DATA_IMAGE_RE = re.compile(r'^data:(image/[a-z0-9.+-]+);base64,([A-Za-z0-9+/=]+)$', re.IGNORECASE)


def _match_image_magic(mime, raw_bytes):
    """Checks decoded image magic bytes against the declared MIME type."""
    if not raw_bytes:
        return False
    if mime == 'image/png':
        return raw_bytes.startswith(b'\x89PNG\r\n\x1a\n')
    if mime == 'image/jpeg':
        return raw_bytes.startswith(b'\xff\xd8\xff')
    if mime == 'image/webp':
        return len(raw_bytes) >= 12 and raw_bytes[:4] == b'RIFF' and raw_bytes[8:12] == b'WEBP'
    if mime in ('image/x-icon', 'image/vnd.microsoft.icon'):
        return len(raw_bytes) >= 6 and raw_bytes[:4] == b'\x00\x00\x01\x00'
    return False


def decode_validated_brand_data_uri(raw_val, max_bytes=BRAND_LOGO_MAX_BYTES):
    """Validates and decodes a base64 image data URI against strict MIME, size, and magic bytes.
    Returns (mime, raw_bytes, normalized_data_uri) or raises ValueError."""
    if not isinstance(raw_val, str):
        raise ValueError('Image data URI must be a string')
    if '\r' in raw_val or '\n' in raw_val:
        raise ValueError('Control characters are not allowed in image data URI')
    val = raw_val.strip()
    if not val:
        raise ValueError('Empty image data URI')
    m = _DATA_IMAGE_RE.fullmatch(val)
    if not m:
        low = val.lower()
        if low.startswith('data:image/svg+xml'):
            raise ValueError('SVG data URIs are not allowed for security reasons')
        raise ValueError('Invalid base64 image data URI format')
    mime = m.group(1).lower()
    b64_part = m.group(2)
    if mime == 'image/svg+xml':
        raise ValueError('SVG data URIs are not allowed for security reasons')
    if mime not in ALLOWED_BRAND_IMAGE_MIMES:
        raise ValueError('Unsupported image MIME type: %s' % mime)
    limit = int(max_bytes)
    max_b64_len = ((limit + 2) // 3) * 4 + 4
    if len(b64_part) > max_b64_len:
        raise ValueError('Image exceeds maximum decoded size of %d bytes' % limit)
    try:
        raw_bytes = base64.b64decode(b64_part, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError('Invalid base64 image payload')
    if not raw_bytes:
        raise ValueError('Decoded image payload is empty')
    if len(raw_bytes) > limit:
        raise ValueError('Image exceeds maximum decoded size of %d bytes' % limit)
    if not _match_image_magic(mime, raw_bytes):
        raise ValueError('Image file signature does not match declared MIME type (%s)' % mime)
    normalized = 'data:%s;base64,%s' % (mime, base64.b64encode(raw_bytes).decode('ascii'))
    return mime, raw_bytes, normalized


def _safe_brand_asset_url(raw_url, max_bytes=BRAND_LOGO_MAX_BYTES):
    """Allows clean http(s) URLs or validated raster/icon data URIs (never SVG)."""
    val = str(raw_url or "").replace("\r", "").replace("\n", "").strip()
    if not val:
        return ""
    if val.lower().startswith("data:"):
        try:
            _, _, normalized = decode_validated_brand_data_uri(val, max_bytes=max_bytes)
            return normalized
        except ValueError:
            return ""
    return _safe_http_url(val)


def _hex_to_rgb(hex_color):
    h = str(hex_color or "").lstrip("#")
    if len(h) != 6:
        return (16, 185, 129)
    try:
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    except ValueError:
        return (16, 185, 129)


def _relative_luminance(rgb):
    def _chan(c):
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4
    r, g, b = rgb
    return 0.2126 * _chan(r) + 0.7152 * _chan(g) + 0.0722 * _chan(b)


def _contrast_ratio(rgb1, rgb2):
    l1 = _relative_luminance(rgb1)
    l2 = _relative_luminance(rgb2)
    hi = max(l1, l2)
    lo = min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _accent_tokens(accent_hex):
    """Derives WCAG AA compliant foreground, ink, soft tint, and border tokens."""
    if not re.fullmatch(r'#[0-9a-fA-F]{6}', str(accent_hex or '')):
        accent_hex = '#10b981'
    rgb = _hex_to_rgb(accent_hex)
    dark_fg = (7, 19, 24)     # #071318
    light_fg = (248, 250, 252)  # #f8fafc
    fg_hex = '#071318' if _contrast_ratio(rgb, dark_fg) >= _contrast_ratio(rgb, light_fg) else '#f8fafc'

    # Ensure --accent-ink meets >= 4.6:1 against both #fbfcfe and #eef2f7 surfaces
    surface_2 = (238, 242, 247)
    ink_rgb = rgb
    for step in range(40):
        factor = 1.0 - (step * 0.024)
        cand = (
            max(0, int(round(rgb[0] * factor))),
            max(0, int(round(rgb[1] * factor))),
            max(0, int(round(rgb[2] * factor))),
        )
        if _contrast_ratio(cand, surface_2) >= 4.7:
            ink_rgb = cand
            break
    else:
        ink_rgb = (15, 23, 42)
    ink_hex = '#%02x%02x%02x' % ink_rgb
    soft_rgba = 'rgba(%d,%d,%d,0.10)' % rgb
    bd_rgba = 'rgba(%d,%d,%d,0.34)' % rgb
    return {
        'accent': accent_hex,
        'accent_fg': fg_hex,
        'accent_ink': ink_hex,
        'accent_soft': soft_rgba,
        'accent_bd': bd_rgba,
    }


# --- Favicon: vector monogram + memory-cached static/img/favicon.ico ----------
_FAVICON_MEM = None
_FAVICON_LOCK = threading.Lock()


def _monogram_initials(brand_name):
    """1-2 safe ASCII initials derived from the brand name (fallback 'D').
    Only A-Z characters ever escape, so the result can be embedded raw in
    the SVG below (no escaping needed, no injection possible)."""
    initials = []
    for word in re.split(r'\s+', str(brand_name or '').strip()):
        m = re.match(r'[A-Za-z]', word)
        if m:
            initials.append(m.group(0).upper())
        if len(initials) == 2:
            break
    return ''.join(initials) if initials else 'D'


def _favicon_svg(brand_name, accent_hex):
    """32x32 vector monogram: validated hex accent background (rx=7), centered
    contrast-aware initials via _accent_tokens['accent_fg'] (dark ink on light
    accents, light ink on dark accents - never a hardcoded white). Both inputs
    are strictly validated, so the SVG never carries user content (brand
    initials are A-Z only, accent is #RRGGBB)."""
    accent = str(accent_hex or '').strip()
    if not re.fullmatch(r'#[0-9a-fA-F]{6}', accent):
        accent = '#10b981'
    fg = _accent_tokens(accent)['accent_fg']
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="0 0 32 32">'
        '<rect width="32" height="32" rx="7" fill="%s"/>'
        '<text x="16" y="16" fill="%s" font-family="Arial,Helvetica,sans-serif" '
        'font-size="13" font-weight="700" text-anchor="middle" dominant-baseline="central">%s</text>'
        '</svg>' % (accent, fg, _monogram_initials(brand_name))
    )


def _favicon_svg_data_uri(brand_name, accent_hex):
    """Strictly percent-encoded SVG data-URI (urllib.parse.quote, safe=''):
    no raw '<', '>', '#' or space can reach the attribute value."""
    return 'data:image/svg+xml,' + quote(_favicon_svg(brand_name, accent_hex), safe='')


def _load_favicon_ico_bytes():
    """Bytes of static/img/favicon.ico relative to the project root,
    memory-cached after the first load; None if the file is absent."""
    global _FAVICON_MEM
    with _FAVICON_LOCK:
        if _FAVICON_MEM is not None:
            return _FAVICON_MEM
    try:
        with open(os.path.join(_PROJECT_ROOT, 'static', 'img', 'favicon.ico'), 'rb') as f:
            data = f.read()
    except OSError:
        return None
    with _FAVICON_LOCK:
        _FAVICON_MEM = data
    return _FAVICON_MEM


_LANDER_CSS = """
:root{--accent:__ACCENT__;--accent-fg:__ACCENT_FG__;--accent-ink:__ACCENT_INK__;--accent-soft:__ACCENT_SOFT__;--accent-bd:__ACCENT_BD__;--bg:#f4f6fb;--surface:#ffffff;--surface-2:#eef2f7;--border:#dce3ee;--control-bd:#64748b;--ink:#0f172a;--ink-muted:#475569;--hero-bg-1:#080d26;--hero-bg-2:#131c54;--hero-ink:#f8fafc;--hero-muted:#cbd5e1;--hero-kicker:#a5b4fc;--hero-label:#a8b8d0;--ok-bg:#ecfdf5;--ok-ink:#065f46;--ok-bd:#6ee7b7;--err-bg:#fef2f2;--err-ink:#991b1b;--err-bd:#fca5a5}
*,*::before,*::after{box-sizing:border-box}
html,body{max-width:100%;overflow-x:hidden}
body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;font-size:16px;line-height:1.55;-webkit-font-smoothing:antialiased}
::selection{background:var(--accent-soft);color:var(--ink)}
input,textarea,select{caret-color:var(--accent-ink);font-family:inherit;font-size:16px;line-height:1.45}
button:focus-visible,a:focus-visible,input:focus-visible,textarea:focus-visible,select:focus-visible{outline:2px solid var(--accent-ink);outline-offset:2px}
.hero-stage a:focus-visible,.hero-stage button:focus-visible{outline:2px solid #a5b4fc;outline-offset:2px}
.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.hp-field{position:absolute;left:-9999px;top:auto;width:1px;height:1px;overflow:hidden;opacity:0;pointer-events:none}
.hero-stage{position:relative;overflow:hidden;background:linear-gradient(155deg,var(--hero-bg-1) 0%,#0e1640 52%,var(--hero-bg-2) 100%);color:var(--hero-ink)}
.hero-arcs{position:absolute;inset:0;pointer-events:none;overflow:hidden;z-index:0}
.hero-arcs svg{width:100%;height:100%;display:block}
.site-header{position:relative;z-index:1;border-bottom:1px solid rgba(255,255,255,0.11);padding:14px 20px}
.header-inner{max-width:1120px;margin:0 auto;display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap}
.brand-wrap{display:inline-flex;align-items:center;gap:12px;min-width:0;min-height:44px;color:#f8fafc;font-weight:700;font-size:17px;letter-spacing:-0.01em}
.brand-wrap > span{min-width:0;overflow-wrap:anywhere}
.brand-mark{display:inline-flex;align-items:center;justify-content:center;width:40px;height:40px;flex-shrink:0;border-radius:9px;overflow:hidden}
.brand-mark svg{width:40px;height:40px;display:block}
header img.logo{display:block;height:44px;width:auto;max-width:180px;object-fit:contain;border-radius:8px;flex-shrink:0}
.header-meta{font-size:13px;color:var(--hero-muted);font-weight:500}
.header-actions{display:flex;align-items:center;justify-content:flex-end;gap:10px;flex-wrap:wrap;min-width:0}
.social-pill{display:inline-flex;align-items:center;gap:7px;min-height:44px;padding:8px 15px;border-radius:999px;border:1px solid rgba(255,255,255,0.24);background:rgba(255,255,255,0.12);color:#f8fafc;text-decoration:none;font-size:13.5px;font-weight:700;line-height:1;transition:background-color 160ms cubic-bezier(0.22,1,0.36,1),border-color 160ms cubic-bezier(0.22,1,0.36,1)}
.social-pill:hover{background:rgba(255,255,255,0.20);border-color:rgba(255,255,255,0.44)}
.social-pill svg{display:block;width:16px;height:16px;flex-shrink:0}
main.lander-main{position:relative;z-index:1;max-width:1120px;margin:0 auto;padding:36px 20px 56px}
.preview-banner{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;background:rgba(255,255,255,0.10);color:#f8fafc;border:1px solid rgba(255,255,255,0.24);padding:12px 16px;border-radius:12px;font-size:14px;margin-bottom:28px}
.preview-badge{display:inline-block;background:#f8fafc;color:#080d26;font-size:12px;font-weight:700;padding:3px 9px;border-radius:6px;margin-right:8px}
.preview-back{display:inline-flex;align-items:center;justify-content:center;min-height:44px;padding:8px 14px;border-radius:8px;border:1px solid rgba(255,255,255,0.28);background:#ffffff;color:#0f172a;text-decoration:none;font-weight:700;font-size:14px;transition:background-color 160ms cubic-bezier(0.22,1,0.36,1),opacity 160ms cubic-bezier(0.22,1,0.36,1)}
.preview-back:hover{opacity:0.92}
.lander-grid{display:grid;grid-template-columns:minmax(0,1.12fr) minmax(0,0.88fr);gap:36px;align-items:start}
.hero-panel{padding:8px 0;min-width:0}
.hero-kicker{font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:0.10em;color:var(--hero-kicker);margin:0 0 10px}
h1{font-size:clamp(30px,4.6vw,48px);line-height:1.12;font-weight:800;letter-spacing:-0.028em;margin:0 0 14px;overflow-wrap:anywhere;word-break:break-word;text-wrap:balance;color:#f8fafc}
h2{font-size:18px;line-height:1.3;font-weight:700;margin:24px 0 10px;color:var(--ink)}
.tagline{color:var(--hero-muted);font-size:16px;line-height:1.6;max-width:56ch;margin:0 0 24px;text-wrap:pretty}
.hero-checks{list-style:none;margin:0 0 28px;padding:0;display:grid;gap:10px}
.hero-checks li{display:flex;align-items:center;gap:10px;font-size:15px;font-weight:500;color:#f1f5f9;line-height:1.4}
.check-icon{flex-shrink:0;color:#6ee7b7}
.facts-list{margin:0;padding:20px 0 0;border-top:1px solid rgba(255,255,255,0.14);display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px 20px}
.fact-row{min-width:0}
.fact-label{font-size:11.5px;font-weight:600;color:var(--hero-label);text-transform:uppercase;letter-spacing:0.06em}
.fact-val{font-size:14.5px;font-weight:600;color:#f8fafc;margin-top:2px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
dl.facts-list dd{margin:0;}
.deal-panel{background:var(--surface);color:var(--ink);border-radius:18px;padding:28px;box-shadow:0 24px 60px rgba(8,13,38,0.34);min-width:0}
.card-kicker{font-size:12px;font-weight:800;letter-spacing:0.08em;text-transform:uppercase;color:var(--ink-muted);margin:0 0 16px}
.price-box{padding-bottom:16px;margin-bottom:16px;border-bottom:1px solid var(--border)}
.price-label{font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:0.06em;color:var(--ink-muted);margin-bottom:4px}
.price-amount{font-size:clamp(26px,3.6vw,34px);font-weight:800;letter-spacing:-0.02em;color:var(--ink);font-variant-numeric:tabular-nums;line-height:1.15}
.price-sub{font-size:13.5px;color:var(--ink-muted);margin-top:6px;font-variant-numeric:tabular-nums}
.acq-radios{display:grid;gap:10px}
.acq-opt{position:relative;display:flex;align-items:flex-start;gap:12px;padding:14px 16px;min-height:56px;border-radius:12px;border:1.5px solid #cbd5e1;background:var(--surface);cursor:pointer;transition:border-color 160ms cubic-bezier(0.22,1,0.36,1),background-color 160ms cubic-bezier(0.22,1,0.36,1)}
.acq-opt:hover{border-color:var(--control-bd)}
.acq-opt.is-selected{border-color:var(--accent-ink);background:var(--accent-soft)}
.acq-radio-input{position:absolute;opacity:0;width:1px;height:1px;margin:0}
.acq-radio-dot{width:20px;height:20px;border-radius:50%;border:2px solid var(--control-bd);background:#ffffff;flex-shrink:0;margin-top:2px;display:inline-flex;align-items:center;justify-content:center;transition:border-color 160ms cubic-bezier(0.22,1,0.36,1)}
.acq-radio-dot::after{content:"";width:10px;height:10px;border-radius:50%;background:var(--accent-ink);transform:scale(0);transition:transform 160ms cubic-bezier(0.22,1,0.36,1)}
.acq-opt.is-selected .acq-radio-dot{border-color:var(--accent-ink)}
.acq-opt.is-selected .acq-radio-dot::after{transform:scale(1)}
.acq-radio-input:focus-visible + .acq-radio-dot{outline:2px solid var(--accent-ink);outline-offset:2px}
.acq-opt-body{flex:1;min-width:0}
.acq-opt-row{display:flex;align-items:baseline;justify-content:space-between;gap:8px;flex-wrap:wrap}
.acq-opt-title{font-size:15px;font-weight:700;color:var(--ink)}
.acq-opt-price{font-size:18px;font-weight:800;color:var(--ink);font-variant-numeric:tabular-nums;white-space:nowrap}
.acq-curr{font-size:12px;font-weight:700;color:var(--ink-muted)}
.acq-opt-badge{font-size:12.5px;font-weight:700;color:var(--accent-ink);white-space:nowrap}
.acq-opt-sub{display:block;font-size:13px;color:var(--ink-muted);margin-top:3px;line-height:1.4}
.purchase-options{display:grid;gap:12px;margin-top:16px}
button.primary,.btn-primary{width:100%;min-height:48px;background:var(--accent);border:1px solid transparent;color:var(--accent-fg);font-weight:700;font-size:16px;padding:12px 20px;border-radius:12px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:8px;transition:transform 160ms cubic-bezier(0.22,1,0.36,1),opacity 160ms cubic-bezier(0.22,1,0.36,1)}
button.primary:hover:not(:disabled),.btn-primary:hover:not(:disabled){opacity:0.92;transform:translateY(-1px)}
button.primary:disabled,.btn-primary:disabled{opacity:0.62;cursor:not-allowed;transform:none}
.deal-panel button.primary:focus-visible{outline:2px solid var(--ink);outline-offset:2px}
.pay-strip{display:flex;flex-wrap:wrap;align-items:center;justify-content:center;gap:8px;margin-top:16px;padding-top:14px;border-top:1px solid var(--border)}
.pay-badge{display:inline-flex;align-items:center;gap:5px;padding:5px 8px;border-radius:6px;background:#f8fafc;border:1px solid var(--border);color:var(--ink-muted);font-size:11.5px;font-weight:700;line-height:1}
.pay-badge svg{display:block;flex-shrink:0}
.card-secondary-wrap{margin-top:8px;text-align:center}
.btn-quiet{min-height:44px;background:transparent;border:none;color:var(--accent-ink);font-weight:700;font-size:14px;padding:8px 12px;border-radius:8px;cursor:pointer;text-decoration:underline;text-underline-offset:3px}
.btn-quiet:hover{background:var(--surface-2)}
button.mini{min-height:44px;background:var(--surface);border:1px solid var(--control-bd);color:var(--accent-ink);font-weight:700;font-size:14px;padding:9px 14px;border-radius:8px;cursor:pointer;white-space:nowrap;transition:background-color 160ms cubic-bezier(0.22,1,0.36,1),border-color 160ms cubic-bezier(0.22,1,0.36,1)}
button.mini:hover:not(:disabled){background:var(--accent-soft);border-color:var(--accent-ink)}
button.mini:disabled{opacity:0.62;cursor:not-allowed}
form.offer{margin-top:16px;padding-top:16px;border-top:1px solid var(--border);display:grid;gap:14px;text-align:left}
form.offer[hidden]{display:none}
.field{display:grid;gap:6px}
form.offer label{font-size:13.5px;font-weight:700;color:var(--ink)}
form.offer input,form.offer textarea{width:100%;min-height:44px;background:var(--surface);border:1px solid var(--control-bd);border-radius:8px;color:var(--ink);padding:10px 12px}
form.offer textarea{min-height:96px;resize:vertical}
form.offer input:focus,form.offer textarea:focus{border-color:var(--accent-ink)}
.status{font-size:14px;line-height:1.45;border-radius:8px;padding:0;min-height:20px}
.status.ok{background:var(--ok-bg);color:var(--ok-ink);border:1px solid var(--ok-bd);padding:10px 12px;font-weight:600}
.status.err{background:var(--err-bg);color:var(--err-ink);border:1px solid var(--err-bd);padding:10px 12px;font-weight:600}
.status.loading{background:var(--surface-2);color:var(--ink);border:1px solid var(--border);padding:10px 12px;font-weight:600}
.trust-section{padding:32px 20px 8px}
.trust-inner{max-width:1120px;margin:0 auto}
.trust-bar{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;margin:0;padding:0;list-style:none}
.trust-item{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:18px 20px;display:flex;align-items:flex-start;gap:14px;min-width:0}
.trust-icon-wrap{width:38px;height:38px;border-radius:10px;background:var(--accent-soft);color:var(--accent-ink);display:inline-flex;align-items:center;justify-content:center;flex-shrink:0}
.trust-icon{flex-shrink:0;color:var(--accent-ink)}
.trust-title{font-size:14px;font-weight:700;color:var(--ink);line-height:1.3}
.trust-desc{font-size:13px;color:var(--ink-muted);line-height:1.45;margin-top:4px}
.store-hero-inner{position:relative;z-index:1;max-width:1120px;margin:0 auto;padding:32px 20px 68px}
.hero-count{display:inline-flex;align-items:center;margin-top:6px;padding:6px 14px;border-radius:999px;background:rgba(255,255,255,0.11);border:1px solid rgba(255,255,255,0.20);color:#e2e8f0;font-size:13.5px;font-weight:600;font-variant-numeric:tabular-nums}
.store-main{position:relative;z-index:2;max-width:1120px;margin:0 auto;padding:0 20px 48px}
.store-toolbar-card{margin-top:-36px;background:var(--surface);border:1px solid var(--border);border-radius:16px;padding:16px;box-shadow:0 16px 40px rgba(8,13,38,0.12)}
.store-toolbar{display:grid;grid-template-columns:minmax(0,1fr) 170px 210px;gap:12px}
.search,.store-select{width:100%;min-height:44px;background:var(--surface);border:1px solid var(--control-bd);border-radius:8px;color:var(--ink);padding:10px 12px}
.store-panel{margin-top:20px;background:var(--surface);border:1px solid var(--border);border-radius:16px;padding:8px 20px 18px}
.store-wrap{width:100%;overflow-x:hidden}
table.store{width:100%;border-collapse:collapse;table-layout:fixed}
table.store th{font-size:12px;text-transform:uppercase;letter-spacing:0.05em;color:var(--ink-muted);padding:14px 12px;border-bottom:1px solid var(--border);text-align:left}
table.store td{padding:18px 12px;border-bottom:1px solid var(--border);font-size:15px;vertical-align:middle}
table.store tbody tr[data-domain]:hover{background:#f8fafc}
table.store .dom{font-weight:700;overflow-wrap:anywhere;word-break:break-word;color:var(--ink)}
table.store .disp{font-weight:400;color:var(--ink-muted);font-size:13px;margin-left:6px}
table.store .act{text-align:right;width:150px}
tr.formrow td{background:var(--surface-2);padding:16px}
tr.formrow form.offer{margin-top:0;padding-top:0;border-top:none}
.empty-state{text-align:center;padding:28px 12px;color:var(--ink-muted)}
footer{border-top:1px solid var(--border);background:var(--surface);margin-top:40px;padding:20px;text-align:center;color:var(--ink-muted);font-size:13px}
.footer-social{display:inline-flex;align-items:center;justify-content:center;gap:8px;flex-wrap:wrap;margin-left:8px;vertical-align:middle}
.footer-social a{display:inline-flex;align-items:center;gap:6px;min-height:44px;padding:6px 12px;border-radius:999px;border:1px solid var(--border);background:var(--surface-2);color:var(--ink);text-decoration:none;font-weight:700;font-size:12.5px;line-height:1;transition:border-color 160ms cubic-bezier(0.22,1,0.36,1),background-color 160ms cubic-bezier(0.22,1,0.36,1)}
.footer-social a:hover{border-color:var(--control-bd);background:var(--accent-soft)}
.footer-social svg{display:block;width:14px;height:14px;flex-shrink:0}
@media (max-width:900px){
  .lander-grid{grid-template-columns:minmax(0,1fr);gap:24px}
  .trust-bar{grid-template-columns:minmax(0,1fr)}
}
@media (max-width:640px){
  header img.logo{height:36px;max-width:140px}
  .header-inner{gap:10px}
  .brand-wrap{gap:10px;font-size:16px}
  .social-pill{padding:8px 12px;font-size:13px}
  main.lander-main{padding:22px 14px 36px}
  .store-hero-inner{padding:22px 14px 56px}
  .store-main{padding:0 14px 36px}
  .deal-panel{padding:20px 16px}
  .store-panel{padding:6px 14px 14px}
  .facts-list{grid-template-columns:minmax(0,1fr)}
  .store-toolbar{grid-template-columns:minmax(0,1fr)}
  table.store thead{display:none}
  table.store,table.store tbody,table.store tr,table.store td{display:block;width:100%}
  table.store tr[hidden]{display:none !important;}
  #store-empty-row[hidden]{display:none !important;}
  table.store tr[data-domain]{padding:16px 0;border-bottom:1px solid var(--border)}
  table.store td{padding:4px 0;border:none;width:auto}
  table.store .act{text-align:left;margin-top:10px}
  table.store .act button{width:100%}
  tr.formrow td{padding:12px}
}
@media (prefers-reduced-motion:reduce){
  *,*::before,*::after{animation-duration:0.01ms !important;transition-duration:0.01ms !important;scroll-behavior:auto !important}
}
"""


def _load_branding(cursor):
    """Loads the white-label branding from app_settings (no hardcoded values)."""
    vals = {}
    try:
        rows = cursor.execute(
            "SELECT key, value FROM app_settings WHERE key IN (%s)" % ",".join("?" * len(WHITE_LABEL_KEYS)),
            [k for k, _ in WHITE_LABEL_KEYS],
        ).fetchall()
        vals = {r["key"]: (r["value"] or "") for r in rows}
    except Exception:
        vals = {}
    branding = {}
    for key, default in WHITE_LABEL_KEYS:
        branding[key] = str(vals.get(key, "") or "").strip() or default
    if not re.fullmatch(r'#[0-9a-fA-F]{6}', branding['white_label_accent_color']):
        branding['white_label_accent_color'] = '#10b981'
    return branding


def _fmt_price_usd(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(v) or v <= 0:
        return ""
    if v >= 100 and abs(v - round(v)) < 0.005:
        return "$" + format(int(round(v)), ',d')
    return "$" + format(v, ',.2f')


def _tracker_snippet(branding):
    """Optional analytics tag (Clarity / GA4) - id verified before inlining."""
    prov = (branding.get('white_label_tracker_provider') or '').lower()
    tid = (branding.get('white_label_tracker_id') or '').strip()
    if not tid or not re.fullmatch(r'[A-Za-z0-9._-]{1,100}', tid):
        return ""
    tid = html.escape(tid, quote=True)
    if prov == 'clarity':
        return '<script type="text/javascript" async src="https://www.clarity.ms/tag/%s"></script>' % tid
    if prov == 'ga4':
        return ('<script async src="https://www.googletagmanager.com/gtag/js?id=%s"></script>'
                '<script>window.dataLayer=window.dataLayer||[];function gtag(){dataLayer.push(arguments);}'
                'gtag("js",new Date());gtag("config","%s");</script>' % (tid, tid))
    return ""


def _page_head(title, description, canonical, accent, favicon_url, branding, og_image='', noindex=False, extra_head=''):
    esc_t = html.escape(str(title or ''), quote=True)
    esc_d = html.escape(str(description or ''), quote=True)
    safe_c = _safe_http_url(canonical)
    esc_c = html.escape(safe_c, quote=True) if safe_c else ""
    safe_fav = _safe_brand_asset_url(favicon_url, max_bytes=BRAND_FAVICON_MAX_BYTES)
    favicon = html.escape(safe_fav, quote=True) if safe_fav else ""
    if safe_fav.startswith('data:'):
        fav_mime = safe_fav[5:].split(';', 1)[0]
        icon = '<link rel="icon" type="%s" href="%s">' % (html.escape(fav_mime, quote=True), favicon)
        if not noindex:
            icon += '<link rel="icon" href="/favicon.ico" sizes="any">'
    else:
        # Vector monogram data-URI: always available, brand-derived, fully percent-encoded.
        icon = ('<link rel="icon" type="image/svg+xml" href="%s">'
                % _favicon_svg_data_uri(branding.get('white_label_brand_name'), accent))
        if not noindex:
            # Classic .ico route, served by the engine with 200 + 24h cache (public mode only).
            icon += '<link rel="icon" href="/favicon.ico" sizes="any">'
        if favicon:
            # Operator-configured external favicon (backward compatible).
            icon += ('<link rel="icon" href="%s">' % favicon)
    safe_img = _safe_http_url(og_image)
    og_img = ('<meta property="og:image" content="%s">' % html.escape(safe_img, quote=True)) if safe_img else ""
    og_url = ('<meta property="og:url" content="%s">' % esc_c) if esc_c else ""
    tw_card = 'summary_large_image' if safe_img else 'summary'
    robots = 'noindex, nofollow' if noindex else 'index, follow'
    tokens = _accent_tokens(accent)
    css = (
        _LANDER_CSS
        .replace('__ACCENT_FG__', tokens['accent_fg'])
        .replace('__ACCENT_INK__', tokens['accent_ink'])
        .replace('__ACCENT_SOFT__', tokens['accent_soft'])
        .replace('__ACCENT_BD__', tokens['accent_bd'])
        .replace('__ACCENT__', tokens['accent'])
    )
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="%s">'
        '<title>%s</title><meta name="description" content="%s">'
        '<meta property="og:title" content="%s"><meta property="og:description" content="%s">'
        '<meta property="og:type" content="website">%s%s'
        '<meta name="twitter:card" content="%s">'
        '<meta name="twitter:title" content="%s"><meta name="twitter:description" content="%s">'
        % (robots, esc_t, esc_d, esc_t, esc_d, og_url, og_img, tw_card, esc_t, esc_d)
        + (('<link rel="canonical" href="%s">' % esc_c) if esc_c else '')
        + icon + _tracker_snippet(branding) +
        '<style>' + css + '</style>' + (extra_head or '') + '</head>'
    )


def _hero_arcs_svg():
    return (
        '<div class="hero-arcs" aria-hidden="true">'
        '<svg viewBox="0 0 1440 720" fill="none" preserveAspectRatio="xMidYMid slice">'
        '<circle cx="1180" cy="-40" r="340" stroke="rgba(165,180,252,0.13)" stroke-width="1.2"/>'
        '<circle cx="1180" cy="-40" r="520" stroke="rgba(165,180,252,0.10)" stroke-width="1.2"/>'
        '<circle cx="1180" cy="-40" r="710" stroke="rgba(165,180,252,0.07)" stroke-width="1.2"/>'
        '<circle cx="180" cy="760" r="420" stroke="rgba(110,231,183,0.08)" stroke-width="1.2"/>'
        '</svg></div>'
    )


def _check_svg():
    return (
        '<svg class="check-icon" width="18" height="18" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" '
        'aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>'
    )


def _payment_icons_html():
    items = (
        ('visa', 'Visa',
         '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
         'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
         '<rect x="2" y="5" width="20" height="14" rx="2"/><line x1="2" y1="10" x2="22" y2="10"/></svg>'),
        ('mastercard', 'Mastercard',
         '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
         'stroke-width="1.8" aria-hidden="true">'
         '<circle cx="9" cy="12" r="5"/><circle cx="15" cy="12" r="5"/></svg>'),
        ('amex', 'Amex',
         '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
         'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
         '<rect x="2" y="5" width="20" height="14" rx="2"/><path d="M7 15l2.5-6 2.5 6M8 13h3"/>'
         '<path d="M14 9l3 6M17 9l-3 6"/></svg>'),
        ('wire', 'Bank Wire',
         '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
         'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
         '<path d="M3 10h18M5 10v7M9 10v7M15 10v7M19 10v7M2 20h20M12 3l9 5H3l9-5z"/></svg>'),
        ('escrow', 'Escrow',
         '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
         'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
         '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><polyline points="9 12 11 14 15 10"/></svg>'),
        ('crypto', 'Crypto',
         '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
         'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
         '<polygon points="12 2 19 12 12 22 5 12 12 2"/><polyline points="5 12 12 15 19 12"/></svg>'),
    )
    badges = ''.join(
        '<span class="pay-badge" data-payment="%s">%s<span>%s</span></span>' % (key, svg, label)
        for key, label, svg in items
    )
    return '<div class="pay-strip" aria-label="Accepted payment methods">%s</div>' % badges


def _social_profiles(branding):
    """Validated (network, url, label, aria_label) social profiles from branding."""
    branding = branding or {}
    out = []
    raw_x = _safe_http_url(branding.get('white_label_x_url') or '')
    raw_li = _safe_http_url(branding.get('white_label_linkedin_url') or '')
    if raw_x and re.fullmatch(r'https?://[^\s]+', raw_x):
        out.append(('x', raw_x, 'X', 'Follow us on X (Twitter)'))
    if raw_li and re.fullmatch(r'https?://[^\s]+', raw_li):
        out.append(('linkedin', raw_li, 'LinkedIn', 'Connect on LinkedIn'))
    return out


def _social_icon_svg(network):
    """Monochrome inline SVG icon for X or LinkedIn (decorative, aria-hidden)."""
    if network == 'x':
        return (
            '<svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor" '
            'aria-hidden="true" focusable="false"><path d="M18.244 2.25h3.308l-7.227 8.26 '
            '8.502 11.24H16.17l-5.214-6.817L4.99 21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 '
            '6.231zm-1.161 17.52h1.833L7.084 4.126H5.117z"/></svg>'
        )
    return (
        '<svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor" '
        'aria-hidden="true" focusable="false"><path d="M20.447 20.452h-3.554v-5.569'
        'c0-1.328-.027-3.037-1.852-3.037-1.853 0-2.136 1.445-2.136 2.939v5.667H9.351V9'
        'h3.414v1.561h.046c.477-.9 1.637-1.85 3.37-1.85 3.601 0 4.267 2.37 4.267 5.455v6.286z'
        'M5.337 7.433a2.062 2.062 0 1 1 0-4.125 2.062 2.062 0 0 1 0 4.125z'
        'M7.119 20.452H3.554V9h3.565v11.452z"/></svg>'
    )


def _social_links_html(branding, variant='header', kind=None):
    """Clickable X/LinkedIn pills (header) or footer links; empty when unset."""
    mode = kind or variant
    profiles = _social_profiles(branding)
    if not profiles:
        return ''
    cls = 'social-pill' if mode == 'header' else 'footer-social-link'
    links = ''.join(
        '<a class="%s" href="%s" target="_blank" rel="noopener noreferrer" aria-label="%s">'
        '%s<span>%s</span></a>'
        % (
            cls,
            html.escape(url, quote=True),
            html.escape(aria, quote=True),
            _social_icon_svg(network),
            label,
        )
        for network, url, label, aria in profiles
    )
    if mode == 'header':
        return '<div class="header-actions">%s</div>' % links
    return '<span class="footer-social" aria-label="Social profiles">%s</span>' % links


def _page_header(branding, is_storefront=False):
    brand_raw = branding.get('white_label_brand_name') or 'Domain Store'
    brand = html.escape(brand_raw)
    accent = branding.get('white_label_accent_color') or '#10b981'
    safe_logo = _safe_brand_asset_url(branding.get('white_label_logo_url') or '', max_bytes=BRAND_LOGO_MAX_BYTES)
    if safe_logo:
        mark = '<img class="logo" src="%s" alt="%s">' % (html.escape(safe_logo, quote=True), brand)
    else:
        mark = '<span class="brand-mark" aria-hidden="true">%s</span>' % _favicon_svg(brand_raw, accent)
    if is_storefront:
        # Storefront header shows X/LinkedIn pills on the right (the old
        # "Domain Portfolio" header label was removed); hidden when unset.
        right = _social_links_html(branding, variant='header')
    else:
        # Lander pages show X/LinkedIn pills on the right instead of the old
        # storefront "All domains" button; fallback meta text when unset.
        right = _social_links_html(branding, variant='header') or '<span class="header-meta">Direct acquisition</span>'
    return (
        '<header class="site-header"><div class="header-inner">'
        '<span class="brand-wrap">%s<span>%s</span></span>%s'
        '</div></header>' % (mark, brand, right)
    )


def _page_footer(branding):
    footer = html.escape(branding.get('white_label_footer') or '')
    brand = html.escape(branding.get('white_label_brand_name') or '')
    year = datetime.date.today().year
    bits = []
    if footer:
        bits.append(footer)
    if brand:
        bits.append('%d &copy; %s' % (year, brand))
    if not bits:
        bits.append('%d Direct Domain Transfer' % year)
    inner = ' &middot; '.join(bits)
    socials = _social_links_html(branding, variant='footer')
    if socials:
        inner = inner + ' ' + socials
    return '<footer>%s</footer>' % inner


def _svg_icon(kind):
    if kind == 'shield':
        return ('<svg class="trust-icon" width="18" height="18" viewBox="0 0 24 24" fill="none" '
                'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" '
                'aria-hidden="true"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>')
    if kind == 'zap':
        return ('<svg class="trust-icon" width="18" height="18" viewBox="0 0 24 24" fill="none" '
                'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" '
                'aria-hidden="true"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>')
    return ('<svg class="trust-icon" width="18" height="18" viewBox="0 0 24 24" fill="none" '
            'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" '
            'aria-hidden="true"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/>'
            '<path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>')


_OFFER_JS = """
(function(){
  var isPreview=document.body&&document.body.getAttribute('data-preview-mode')==='1';
  var offerForm=document.getElementById('offer-form');
  var mainToggle=document.querySelector('button[data-for="offer-form"]');
  var acqRadios=document.querySelectorAll('input[name="acq_mode"]');
  var buyNowBtn=document.querySelector('button[data-action="buy-now"]');
  function openLanderForm(amountVal,msgVal){
    if(!offerForm){return;}
    offerForm.hidden=false;
    if(mainToggle){mainToggle.setAttribute('aria-expanded','true');}
    if(offerForm.amount){offerForm.amount.value=amountVal||'';}
    if(offerForm.message&&msgVal!==undefined){offerForm.message.value=msgVal;}
    var status=offerForm.querySelector('.status');
    if(status){status.className='status';status.textContent='';offerForm.setAttribute('data-state','idle');}
    if(offerForm.email){offerForm.email.focus();}
  }
  function getSelectedMode(){
    for(var r=0;r<acqRadios.length;r++){if(acqRadios[r].checked){return acqRadios[r].value;}}
    return 'buy-now';
  }
  function syncAcqUi(){
    var mode=getSelectedMode();
    var cards=document.querySelectorAll('.acq-opt');
    for(var c=0;c<cards.length;c++){
      var inp=cards[c].querySelector('input[name="acq_mode"]');
      if(inp&&inp.checked){cards[c].classList.add('is-selected');}else{cards[c].classList.remove('is-selected');}
    }
    if(buyNowBtn){
      if(mode==='offer'){
        buyNowBtn.textContent='Make an Offer';
      }else{
        buyNowBtn.textContent=buyNowBtn.getAttribute('data-bin-label')||'Buy Now';
      }
    }
  }
  for(var r=0;r<acqRadios.length;r++){
    acqRadios[r].addEventListener('change',syncAcqUi);
  }
  if(buyNowBtn){
    buyNowBtn.addEventListener('click',function(){
      var mode=getSelectedMode();
      var dom=buyNowBtn.getAttribute('data-domain')||'this domain';
      var amt=buyNowBtn.getAttribute('data-amount')||'';
      if(mode==='offer'){
        openLanderForm('','');
        return;
      }
      openLanderForm(amt,'I would like to purchase '+dom+' at the Buy Now price of $'+amt+' USD.');
    });
  }
  var toggles=document.querySelectorAll('button[data-for]');
  for(var j=0;j<toggles.length;j++){
    (function(btn){
      btn.addEventListener('click',function(){
        var targetId=btn.getAttribute('data-for');
        var row=document.getElementById(targetId);
        if(row){
          row.hidden=!row.hidden;
          btn.setAttribute('aria-expanded',row.hidden?'false':'true');
          if(!row.hidden){var f=row.querySelector('input[type="email"]')||row.querySelector('input:not([name="website"]):not([tabindex="-1"]),textarea');if(f){f.focus();}}
        }
      });
    })(toggles[j]);
  }
  var forms=document.querySelectorAll('form.offer');
  for(var i=0;i<forms.length;i++){
    (function(form){
      var status=form.querySelector('.status');
      var submit=form.querySelector('[type=submit]');
      var setState=function(state,text,cls){
        form.setAttribute('data-state',state);
        if(status){status.className=cls?'status '+cls:'status';status.textContent=text||'';}
      };
      form.addEventListener('submit',function(e){
        e.preventDefault();
        if(form.getAttribute('data-state')==='loading'){return;}
        var emailVal=(form.email&&form.email.value?form.email.value:'').trim();
        var msgVal=(form.message&&form.message.value?form.message.value:'').trim();
        var rawAmt=(form.amount&&form.amount.value?form.amount.value:'').trim();
        var parsedAmt=null;
        if(!emailVal||emailVal.indexOf('@')===-1||emailVal.indexOf('.',emailVal.indexOf('@'))===-1){
          setState('error','Please enter a valid email address.','err');
          if(form.email){form.email.focus();}
          return;
        }
        if(rawAmt!==''){
          parsedAmt=Number(rawAmt);
          if(!isFinite(parsedAmt)||parsedAmt<=0||parsedAmt>100000000){
            setState('error','Offer amount must be a positive number up to 100,000,000 USD.','err');
            if(form.amount){form.amount.focus();}
            return;
          }
          parsedAmt=Math.round(parsedAmt*100)/100;
        }
        if(!msgVal){
          setState('error','Please include a brief message with your inquiry.','err');
          if(form.message){form.message.focus();}
          return;
        }
        var hpVal=(form.website&&form.website.value)?form.website.value:'';
        var data={email:emailVal,message:msgVal,offer_amount:parsedAmt,domain:form.getAttribute('data-domain')||'',website:hpVal};
        submit.disabled=true;
        submit.setAttribute('aria-busy','true');
        setState('loading','Submitting your offer...','loading');
        if(isPreview){
          window.setTimeout(function(){
            submit.removeAttribute('aria-busy');
            submit.disabled=false;
            setState('success','Admin Preview: offer submission simulated locally (no request sent to /offer).','ok');
          },120);
          return;
        }
        fetch('/offer',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)})
          .then(function(r){return r.json().catch(function(){return{success:false,error:'Request failed (HTTP '+r.status+')'};}).then(function(d){return{ok:r.ok,d:d};});})
          .then(function(res){
            submit.removeAttribute('aria-busy');
            if(res.ok&&res.d&&res.d.success){
              setState('success','Thank you. Your offer has been received and we will respond shortly.','ok');
            }else{
              submit.disabled=false;
              setState('error',(res.d&&res.d.error)||'Unable to send offer. Please check your details and try again.','err');
            }
          })
          .catch(function(){
            submit.removeAttribute('aria-busy');
            submit.disabled=false;
            setState('error','Network error while sending offer. Your input was preserved; please retry.','err');
          });
      });
    })(forms[i]);
  }
  var search=document.getElementById('store-search');
  var tldSel=document.getElementById('store-tld');
  var sortSel=document.getElementById('store-sort');
  var countEl=document.getElementById('store-count');
  var tbody=document.querySelector('table.store tbody');
  var emptyRow=document.getElementById('store-empty-row');
  var resetBtn=document.getElementById('store-reset-btn');
  if(tbody){
    var pairs=[];
    var allRows=tbody.querySelectorAll('tr[data-domain]');
    for(var k=0;k<allRows.length;k++){
      var dr=allRows[k];
      var fr=dr.nextElementSibling;
      pairs.push({
        dr:dr,
        fr:(fr&&fr.classList&&fr.classList.contains('formrow'))?fr:null,
        dom:dr.getAttribute('data-domain')||'',
        disp:(dr.getAttribute('data-display')||'').toLowerCase(),
        tld:dr.getAttribute('data-tld')||'',
        idx:parseInt(dr.getAttribute('data-idx')||'0',10)||0
      });
    }
    var applyStore=function(){
      var q=(search&&search.value?search.value:'').trim().toLowerCase();
      var tld=(tldSel&&tldSel.value?tldSel.value:'').trim().toLowerCase();
      var mode=(sortSel&&sortSel.value?sortSel.value:'name_asc');
      var sorted=pairs.slice().sort(function(a,b){
        if(mode==='name_desc'){
          return b.dom.localeCompare(a.dom);
        }
        if(mode==='tld_asc'){
          var at=a.tld.toLowerCase();
          var bt=b.tld.toLowerCase();
          if(at!==bt){return at.localeCompare(bt);}
          return a.dom.localeCompare(b.dom);
        }
        return a.dom.localeCompare(b.dom);
      });
      var visible=0;
      for(var s=0;s<sorted.length;s++){
        var it=sorted[s];
        tbody.appendChild(it.dr);
        if(it.fr){tbody.appendChild(it.fr);}
        var matchQ=!q||it.dom.indexOf(q)!==-1||it.disp.indexOf(q)!==-1;
        var matchT=!tld||it.tld===tld;
        var show=matchQ&&matchT;
        it.dr.style.display=show?'':'none';
        if(it.fr){it.fr.style.display=show?'':'none';}
        if(show){visible++;}
      }
      if(emptyRow){
        tbody.appendChild(emptyRow);
        emptyRow.hidden=(visible>0);
      }
      if(countEl){
        var total=pairs.length;
        if(q||tld){
          countEl.textContent=visible+' of '+total+' domain'+(total===1?'':'s')+' shown';
        }else{
          countEl.textContent=total+' domain'+(total===1?'':'s')+' for sale';
        }
      }
    };
    if(search){search.addEventListener('input',applyStore);}
    if(tldSel){tldSel.addEventListener('change',applyStore);}
    if(sortSel){sortSel.addEventListener('change',applyStore);}
    if(resetBtn){
      resetBtn.addEventListener('click',function(){
        if(search){search.value='';}
        if(tldSel){tldSel.value='';}
        if(sortSel){sortSel.value='name_asc';}
        applyStore();
      });
    }
    if(search){search.value='';}
    if(tldSel){tldSel.value='';}
    if(sortSel){sortSel.value='name_asc';}
    applyStore();
  }
})();
"""


def build_lander_html(
    domain_name,
    price,
    branding,
    show_price=True,
    floor_price=None,
    preview=False,
    preview_mode=None,
    display_name=None,
    canonical_url=None,
):
    """Sovereign sales page for a domain (200 HTML, SEO + JSON-LD Product/Offer)."""
    branding = branding or {}
    is_preview = bool(preview or preview_mode)
    dom = (domain_name or '').strip().lower()
    disp_raw = (display_name or '').strip()
    shown_dom = disp_raw if (disp_raw and disp_raw.lower() == dom) else dom
    brand = (branding.get('white_label_brand_name') or '').strip()
    tagline = html.escape(branding.get('white_label_tagline') or 'Direct domain acquisition with verified ownership and escrow-protected transfer.')
    accent = branding.get('white_label_accent_color', '#10b981')
    dom_esc = html.escape(dom, quote=True)
    shown_dom_esc = html.escape(shown_dom, quote=True)
    title = ('%s - For Sale' % shown_dom) + ((' | %s' % brand) if brand else '')
    desc = '%s is available for direct acquisition. Review purchase options or submit an offer.' % dom
    canonical = canonical_url or ('https://%s/' % dom if dom else '')
    page_url = canonical or ('https://%s/' % dom if dom else '')

    try:
        bin_val = round(float(price or 0), 2)
    except (TypeError, ValueError):
        bin_val = 0.0
    if not math.isfinite(bin_val) or bin_val <= 0:
        bin_val = 0.0

    p_str = _fmt_price_usd(bin_val) if show_price else ''

    if p_str:
        bin_num = ('%.2f' % bin_val) if (bin_val % 1) else ('%d' % int(round(bin_val)))
        card_options_html = (
            '<div class="acq-radios" role="radiogroup" aria-label="Acquisition options">'
            '<label class="acq-opt is-selected" for="mode-buy">'
            '<input class="acq-radio-input" id="mode-buy" type="radio" name="acq_mode" value="buy-now" checked>'
            '<span class="acq-radio-dot" aria-hidden="true"></span>'
            '<span class="acq-opt-body">'
            '<span class="acq-opt-row"><span class="acq-opt-title">Buy now</span>'
            '<span class="acq-opt-price">%s <span class="acq-curr">USD</span></span></span>'
            '<span class="acq-opt-sub">Full ownership transfer upon payment</span>'
            '</span></label>'
            '<label class="acq-opt" for="mode-offer">'
            '<input class="acq-radio-input" id="mode-offer" type="radio" name="acq_mode" value="offer">'
            '<span class="acq-radio-dot" aria-hidden="true"></span>'
            '<span class="acq-opt-body">'
            '<span class="acq-opt-row"><span class="acq-opt-title">Make an offer</span>'
            '<span class="acq-opt-badge">Negotiate</span></span>'
            '<span class="acq-opt-sub">Submit a direct offer to the domain holder</span>'
            '</span></label>'
            '</div>'
            '<div class="purchase-options">'
            '<button id="acq-cta" class="primary" type="button" data-action="buy-now" data-domain="%s" data-amount="%s" data-bin-label="Buy Now (%s)">Buy Now (%s)</button>'
            '</div>'
            '%s'
            '<div class="card-secondary-wrap">'
            '<button class="btn-quiet" type="button" data-for="offer-form" aria-expanded="false" aria-controls="offer-form">Make an Offer</button>'
            '</div>'
            % (p_str, dom_esc, bin_num, html.escape(p_str, quote=True), p_str, _payment_icons_html())
        )
    else:
        card_options_html = (
            '<div class="price-box">'
            '<div class="price-label">Acquisition Status</div>'
            '<div class="price-amount">Price on request</div>'
            '<div class="price-sub">Submit an inquiry to receive pricing</div>'
            '</div>'
            '<div class="acq-radios" role="radiogroup" aria-label="Acquisition options">'
            '<label class="acq-opt is-selected" for="mode-offer">'
            '<input class="acq-radio-input" id="mode-offer" type="radio" name="acq_mode" value="offer" checked>'
            '<span class="acq-radio-dot" aria-hidden="true"></span>'
            '<span class="acq-opt-body">'
            '<span class="acq-opt-row"><span class="acq-opt-title">Make an offer</span>'
            '<span class="acq-opt-badge">Direct</span></span>'
            '<span class="acq-opt-sub">Submit a direct acquisition inquiry</span>'
            '</span></label>'
            '</div>'
            '<div class="purchase-options">'
            '<button id="acq-cta" class="primary" type="button" data-for="offer-form" aria-expanded="false" aria-controls="offer-form">Make an Offer</button>'
            '</div>'
            '%s'
            % _payment_icons_html()
        )

    offer_payload = {
        '@type': 'Offer',
        'priceCurrency': 'USD',
        'availability': 'https://schema.org/InStock',
        'url': page_url,
    }
    if show_price and bin_val > 0:
        offer_payload['price'] = bin_val

    product_ld = {
        '@context': 'https://schema.org',
        '@type': 'Product',
        'name': dom,
        'description': desc,
        'url': page_url,
        'offers': offer_payload,
    }
    if brand:
        product_ld['brand'] = {'@type': 'Brand', 'name': brand}
    jsonld = '<script type="application/ld+json">%s</script>' % (
        json.dumps(product_ld).replace('</', '<\\/').replace('<!--', '<\\!--')
    )

    banner = (
        '<div class="preview-banner" role="region" aria-label="Admin preview notice">'
        '<div><span class="preview-badge">Admin Preview</span>'
        '<span>Live sales page served by the Redirect Engine when <strong>%s</strong> points to your server.</span></div>'
        '<a class="preview-back" href="/">Return to CRM</a>'
        '</div>' % dom_esc
    ) if is_preview else ''

    tld_part = ('.' + dom.rsplit('.', 1)[-1]) if '.' in dom else 'N/A'
    char_len = len(dom.split('.', 1)[0]) if '.' in dom else len(dom)
    amount_placeholder = p_str or '1000'

    head = _page_head(
        title, desc, canonical, accent,
        branding.get('white_label_favicon_url'), branding,
        noindex=is_preview,
        extra_head=jsonld,
    )
    body_open = '<body data-preview-mode="1">' if is_preview else '<body>'

    return head + body_open + (
        '<div class="hero-stage">%s%s'
        '<main class="lander-main">%s'
        '<div class="lander-grid">'
        '<section class="hero-panel" aria-labelledby="domain-heading">'
        '<p class="hero-kicker">Domain for sale</p>'
        '<h1 id="domain-heading">%s</h1>'
        '<p class="tagline">%s</p>'
        '<ul class="hero-checks">'
        '<li>%s<span>Verified direct ownership</span></li>'
        '<li>%s<span>Escrow-protected transfer</span></li>'
        '<li>%s<span>Fast transfer &amp; full support</span></li>'
        '</ul>'
        '<dl class="facts-list">'
        '<div class="fact-row"><dt class="fact-label">Domain Name</dt><dd class="fact-val">%s</dd></div>'
        '<div class="fact-row"><dt class="fact-label">Extension</dt><dd class="fact-val">%s</dd></div>'
        '<div class="fact-row"><dt class="fact-label">SLD Length</dt><dd class="fact-val">%d characters</dd></div>'
        '<div class="fact-row"><dt class="fact-label">Availability</dt><dd class="fact-val">Immediate transfer</dd></div>'
        '</dl>'
        '</section>'
        '<aside class="deal-panel" aria-label="Acquisition options">'
        '<div class="card-kicker">GET THIS DOMAIN</div>'
        '%s'
        '<form class="offer" id="offer-form" data-domain="%s" data-state="idle" hidden novalidate>'
        '<div class="hp-field" aria-hidden="true">'
        '<label for="offer-website">Website</label>'
        '<input id="offer-website" type="text" name="website" tabindex="-1" autocomplete="off" value="">'
        '</div>'
        '<div class="field"><label for="offer-email">Business email</label>'
        '<input id="offer-email" type="email" name="email" required maxlength="255" autocomplete="email" placeholder="you@company.com"></div>'
        '<div class="field"><label for="offer-amount">Offer amount (USD, optional)</label>'
        '<input id="offer-amount" type="number" name="amount" min="1" max="100000000" step="0.01" placeholder="%s"></div>'
        '<div class="field"><label for="offer-message">Message</label>'
        '<textarea id="offer-message" name="message" rows="4" required maxlength="4000" placeholder="Hi, I am interested in acquiring %s."></textarea></div>'
        '<button class="primary" type="submit">Send Offer</button>'
        '<div class="status" role="status" aria-live="polite"></div>'
        '</form>'
        '</aside>'
        '</div>'
        '</main></div>'
        '<section class="trust-section" aria-label="Buyer protection guarantees">'
        '<div class="trust-inner">'
        '<ul class="trust-bar">'
        '<li class="trust-item"><span class="trust-icon-wrap">%s</span><div><div class="trust-title">Buyer protection program</div>'
        '<div class="trust-desc">Verified Ownership with Escrow Protected settlement until transfer completes.</div></div></li>'
        '<li class="trust-item"><span class="trust-icon-wrap">%s</span><div><div class="trust-title">Fast and easy transfer</div>'
        '<div class="trust-desc">Fast Transfer via EPP authorization code or registrar push on clearance.</div></div></li>'
        '<li class="trust-item"><span class="trust-icon-wrap">%s</span><div><div class="trust-title">Flexible payment methods</div>'
        '<div class="trust-desc">Cards, bank wire, escrow, or crypto via protected checkout.</div></div></li>'
        '</ul>'
        '</div></section>'
        '%s<script>%s</script></body></html>'
        % (
            _hero_arcs_svg(),
            _page_header(branding, is_storefront=False),
            banner,
            shown_dom_esc,
            tagline,
            _check_svg(),
            _check_svg(),
            _check_svg(),
            dom_esc,
            html.escape(tld_part),
            char_len,
            card_options_html,
            dom_esc,
            html.escape(amount_placeholder, quote=True),
            dom_esc,
            _svg_icon('shield'),
            _svg_icon('zap'),
            _svg_icon('lock'),
            _page_footer(branding),
            _OFFER_JS,
        )
    )


def build_storefront_html(inventory, branding, show_price=True, preview_mode=False, canonical_url=None):
    """White-label storefront: synchronized catalog of all active domains for sale."""
    branding = branding or {}
    is_preview = bool(preview_mode)
    brand = (branding.get('white_label_brand_name') or '').strip()
    title = 'Domains for Sale' + ((' | %s' % brand) if brand else '')
    raw_tagline = (branding.get('white_label_tagline') or '').strip()
    desc_raw = raw_tagline or 'Browse domains available for sale and submit a direct acquisition offer.'
    accent = branding.get('white_label_accent_color', '#10b981')
    sf_host = (branding.get('white_label_storefront_domain') or '').strip().lower()
    canonical = canonical_url or ('https://%s/' % sf_host if sf_host else '')

    sorted_inv = sorted(
        [item for item in (inventory or []) if (item.get('domain_name') or '').strip()],
        key=lambda x: (x.get('domain_name') or '').strip().lower(),
    )

    rows_html = []
    tlds = set()
    ld_items = []
    for i, item in enumerate(sorted_inv):
        dom = (item.get('domain_name') or '').strip().lower()
        dom_esc = html.escape(dom, quote=True)
        display = (item.get('display_name') or '').strip()
        show_disp = bool(display and display.lower() != dom)
        disp_esc = html.escape(display, quote=True) if show_disp else ''
        tld = dom.rsplit('.', 1)[-1] if '.' in dom else ''
        if tld:
            tlds.add(tld)
        form_id = 'offer-row-%d' % i
        email_id = 'offer-email-%d' % i
        amt_id = 'offer-amount-%d' % i
        msg_id = 'offer-message-%d' % i
        hp_id = 'offer-website-%d' % i
        rows_html.append(
            '<tr data-domain="%s" data-display="%s" data-tld="%s" data-idx="%d">'
            '<td class="dom">%s%s</td>'
            '<td class="act"><button class="mini" type="button" data-for="%s" aria-expanded="false" aria-controls="%s">Make Offer</button></td>'
            '</tr>'
            '<tr class="formrow" id="%s" hidden><td colspan="2">'
            '<form class="offer" data-domain="%s" data-state="idle" novalidate>'
            '<div class="hp-field" aria-hidden="true">'
            '<label for="%s">Website</label>'
            '<input id="%s" type="text" name="website" tabindex="-1" autocomplete="off" value="">'
            '</div>'
            '<div class="field"><label for="%s">Business email</label>'
            '<input id="%s" type="email" name="email" required maxlength="255" autocomplete="email" placeholder="you@company.com"></div>'
            '<div class="field"><label for="%s">Offer amount (USD, optional)</label>'
            '<input id="%s" type="number" name="amount" min="1" max="100000000" step="0.01" placeholder="Enter amount"></div>'
            '<div class="field"><label for="%s">Message</label>'
            '<textarea id="%s" name="message" rows="3" required maxlength="4000" placeholder="I am interested in %s."></textarea></div>'
            '<button class="mini" type="submit">Send Offer</button>'
            '<div class="status" role="status" aria-live="polite"></div>'
            '</form></td></tr>'
            % (
                dom_esc, disp_esc, html.escape(tld, quote=True), i,
                dom_esc, (' <span class="disp">(%s)</span>' % disp_esc) if disp_esc else '',
                form_id, form_id,
                form_id,
                dom_esc,
                hp_id, hp_id,
                email_id, email_id,
                amt_id, amt_id,
                msg_id, msg_id, dom_esc,
            )
        )
        if i < 50:
            offer_item = {
                '@type': 'ListItem',
                'position': i + 1,
                'name': dom,
                'url': 'https://%s/' % dom,
            }
            ld_items.append(offer_item)

    n = len(rows_html)
    tld_options = ''.join(
        '<option value="%s">.%s</option>' % (html.escape(t, quote=True), html.escape(t))
        for t in sorted(tlds)
    )
    if n:
        count_html = (
            '<div class="count hero-count" id="store-count" role="status" aria-live="polite">%d domain%s for sale</div>'
            % (n, '' if n == 1 else 's')
        )
        toolbar_html = (
            '<div class="store-toolbar-card">'
            '<div class="store-toolbar">'
            '<div><label class="sr-only" for="store-search">Search domains</label>'
            '<input class="search" id="store-search" name="store_filter_q" type="search" autocomplete="off" autocapitalize="off" spellcheck="false" value="" placeholder="Search %d domain%s..." aria-label="Search domains"></div>'
            '<div><label class="sr-only" for="store-tld">Filter by extension</label>'
            '<select class="store-select" id="store-tld" aria-label="Filter by extension"><option value="">All TLDs</option>%s</select></div>'
            '<div><label class="sr-only" for="store-sort">Sort domains</label>'
            '<select class="store-select" id="store-sort" aria-label="Sort domains">'
            '<option value="name_asc">Sort: Domain (A-Z)</option>'
            '<option value="name_desc">Sort: Domain (Z-A)</option>'
            '<option value="tld_asc">Sort: Extension (TLD)</option>'
            '</select></div>'
            '</div></div>'
            % (n, '' if n == 1 else 's', tld_options)
        )
        catalog_html = (
            '<section class="store-panel" aria-label="Domain catalog">'
            '<div class="store-wrap">'
            '<table class="store"><thead><tr><th>Domain</th><th style="text-align:right;">Action</th></tr></thead>'
            '<tbody>%s'
            '<tr id="store-empty-row" hidden><td colspan="2" class="empty-state">'
            '<div>No domains match the current filters.</div>'
            '<div style="margin-top:10px;"><button type="button" class="mini" id="store-reset-btn">Reset filters</button></div>'
            '</td></tr>'
            '</tbody></table></div></section>'
            % ''.join(rows_html)
        )
    else:
        count_html = '<div class="count hero-count" id="store-count">No domains listed yet. Check back soon for new inventory.</div>'
        toolbar_html = ''
        catalog_html = (
            '<section class="store-panel" aria-label="Domain catalog">'
            '<div class="empty-state">No domains are currently listed. Check back soon for new inventory.</div>'
            '</section>'
        )

    collection_ld = {
        '@context': 'https://schema.org',
        '@type': 'CollectionPage',
        'name': title,
        'description': desc_raw,
        'mainEntity': {
            '@type': 'ItemList',
            'numberOfItems': n,
            'itemListElement': ld_items,
        },
    }
    if canonical:
        collection_ld['url'] = canonical
    jsonld = '<script type="application/ld+json">%s</script>' % (
        json.dumps(collection_ld).replace('</', '<\\/').replace('<!--', '<\\!--')
    )
    head = _page_head(
        title, desc_raw, canonical, accent,
        branding.get('white_label_favicon_url'), branding,
        noindex=is_preview,
        extra_head=jsonld,
    )

    banner = (
        '<div class="preview-banner" role="region" aria-label="Admin preview notice">'
        '<div><span class="preview-badge">Admin Preview</span>'
        '<span>Synchronized white-label storefront catalog (%d active domain%s).</span></div>'
        '<a class="preview-back" href="/">Return to CRM</a>'
        '</div>' % (n, '' if n == 1 else 's')
    ) if is_preview else ''
    body_open = '<body data-preview-mode="1">' if is_preview else '<body>'

    return head + body_open + (
        '<div class="hero-stage hero-store">%s%s'
        '<section class="store-hero-inner" aria-labelledby="store-heading">%s'
        '<h1 id="store-heading">Curated Domain Portfolio</h1>'
        '<p class="tagline">%s</p>'
        '%s'
        '</section></div>'
        '<main class="store-main">%s%s</main>'
        '%s<script>%s</script></body></html>'
        % (
            _hero_arcs_svg(),
            _page_header(branding, is_storefront=True),
            banner,
            html.escape(desc_raw),
            count_html,
            toolbar_html,
            catalog_html,
            _page_footer(branding),
            _OFFER_JS,
        )
    )


def load_storefront_inventory(cursor, limit=2000):
    """Canonical storefront inventory query shared by Flask preview and Redirect Engine."""
    rows = cursor.execute("""
        SELECT domain_name, display_name, buy_now_price, min_offer
        FROM domains
        WHERE status = ?
        ORDER BY domain_name ASC
    """, ("Actif",)).fetchall()
    inventory = []
    for r in rows:
        domain = str(r["domain_name"] or "").strip().lower()
        if not domain:
            continue
        try:
            price = float(r["buy_now_price"] or 0)
        except (TypeError, ValueError):
            price = 0.0
        try:
            floor_price = float(r["min_offer"] or 0)
        except (TypeError, ValueError):
            floor_price = 0.0
        display = str(r["display_name"] or "").strip()
        inventory.append({
            'domain_name': domain,
            'display_name': display,
            'price': price,
            'floor_price': floor_price,
        })
        if len(inventory) >= limit:
            break
    return inventory


def refresh_routing_cache():
    """Rebuilds the ROUTING_CACHE dictionary from portfolio.db.
    Per-route modes: 'redirect' (302/301 to marketplace), 'lander' (sales page
    served as 200 HTML, sales_lander='sovereign'), 'storefront' (white-label list).
    Returns the total number of routes (apex + www) indexed in memory."""
    global ROUTING_CACHE, LAST_CACHE_UPDATE, CURRENT_BRANDING, STOREFRONT_INVENTORY
    conn = get_db_connection()
    if not conn:
        return 0

    new_cache = {}
    try:
        cursor = conn.cursor()
        sedo_cid = _resolve_sedo_campaign_id(cursor)
        branding = _load_branding(cursor)
        storefront_host = (branding.get('white_label_storefront_domain') or '').strip().lower()
        # Storefront catalog includes all active domains (including Cloudflare).
        storefront_list = load_storefront_inventory(cursor)
        rows = cursor.execute("""
            SELECT id, domain_name, sales_lander, landing_page_url, status, dns_provider, current_nameservers,
                   buy_now_price, min_offer, display_name
            FROM domains
            WHERE status = ?
            ORDER BY domain_name ASC
        """, ("Actif",)).fetchall()

        for r in rows:
            domain = str(r["domain_name"] or "").strip().lower()
            if not domain:
                continue

            lander = str(r["sales_lander"] or "").strip().lower()

            # Strict protection: ALL active Cloudflare websites are strictly excluded
            # from individual host routing (never served/redirected by App 2).
            if _is_cloudflare_row(r):
                continue

            try:
                price = float(r["buy_now_price"] or 0)
            except (TypeError, ValueError):
                price = 0.0
            try:
                floor_price = float(r["min_offer"] or 0)
            except (TypeError, ValueError):
                floor_price = 0.0
            display = str(r["display_name"] or "").strip()

            # Sovereign lander mode: the sales page is served by this engine
            if lander == 'sovereign':
                entry = {
                    'mode': 'lander',
                    'destination': None,
                    'code': None,
                    'domain': domain,
                    'lander': 'sovereign',
                    'price': price,
                    'floor': floor_price,
                    'display_name': display,
                }
                new_cache[domain] = entry
                new_cache[f"www.{domain}"] = entry
                continue

            target_url = str(r["landing_page_url"] or "").strip()

            # Resolve the destination via the lander when not explicitly stored
            if not target_url and lander and lander != "none":
                target_url = _build_lander_target_url(lander, domain, sedo_cid)

            if target_url:
                # CRLF-injection cleanup
                target_url = target_url.replace("\r", "").replace("\n", "").strip()
                parsed = urlparse(target_url)
                if parsed.scheme in ("http", "https") and parsed.netloc:
                    entry = {
                        "mode": "redirect",
                        "destination": target_url,
                        "code": DEFAULT_HTTP_CODE,
                        "domain": domain,
                        "lander": lander or "custom"
                    }
                    # Routing for the apex and the www subdomain
                    new_cache[domain] = entry
                    new_cache[f"www.{domain}"] = entry

        # White-label storefront: custom host defined in app_settings
        if storefront_host and re.fullmatch(r'[a-z0-9.-]+', storefront_host) and '.' in storefront_host:
            se = {'mode': 'storefront', 'destination': None, 'code': None,
                  'domain': storefront_host, 'lander': 'storefront'}
            new_cache[storefront_host] = se
            new_cache[f"www.{storefront_host}"] = se

        with CACHE_LOCK:
            ROUTING_CACHE = new_cache
            CURRENT_BRANDING = branding
            STOREFRONT_INVENTORY = storefront_list
            LAST_CACHE_UPDATE = time.time()

        return len(new_cache)
    except Exception as e:
        print(f"[CACHE ERROR] portfolio.db refresh error: {e}", file=sys.stderr)
        return len(ROUTING_CACHE)
    finally:
        conn.close()


class CacheWorkerThread(threading.Thread):
    """Background thread keeping the cache in sync with portfolio.db every N seconds."""
    def __init__(self, interval_seconds=30):
        super().__init__(daemon=True)
        self.interval = interval_seconds
        self.running = True

    def run(self):
        while self.running:
            refresh_routing_cache()
            time.sleep(self.interval)

    def stop(self):
        self.running = False


class RedirectHttpRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler dedicated to issuing 302/301 redirects."""

    server_version = "DomainHubRedirect/1.0"
    sys_version = ""

    def log_message(self, format_str, *args):
        # Trusted client IP (X-Forwarded-For only when REDIRECT_TRUST_PROXY=1);
        # the raw header is spoofable and must never appear in the logs.
        client_ip = self._client_ip()
        host = self.headers.get("Host", "-")
        sys.stdout.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {client_ip} -> {host} : {format_str % args}\n")

    def _clean_host(self):
        raw = self.headers.get("Host", "").strip().lower()
        if not raw:
            return ""
        return raw.split(":")[0].strip().rstrip(".")

    def _client_ip(self):
        """Trusted client IP: X-Forwarded-For only when REDIRECT_TRUST_PROXY=1."""
        if REDIRECT_TRUST_PROXY:
            fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if re.fullmatch(r"[0-9A-Fa-f:.]{2,45}", fwd):
                return fwd
        return self.client_address[0]

    def _is_https_request(self):
        if REDIRECT_TRUST_PROXY:
            headers = getattr(self, "headers", None) or {}
            proto = ""
            if hasattr(headers, "items"):
                for k, v in headers.items():
                    if str(k).lower() == "x-forwarded-proto":
                        proto = str(v or "").split(",")[0].strip().lower()
                        break
            if proto == "https":
                return True
        conn = getattr(self, "connection", None)
        if conn is not None and "SSL" in type(conn).__name__.upper():
            return True
        return False

    def _send_security_headers(self):
        """Security headers common to all public responses."""
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'; object-src 'none'; base-uri 'self'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if self._is_https_request():
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

    def _json_response(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-cache")
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self._serve_redirect(is_head=True)

    def do_GET(self):
        # Built-in healthcheck for Docker / CapRover / Traefik / local monitoring
        if self.path in ("/healthz", "/api/health", "/_health"):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            with CACHE_LOCK:
                active_domains = len(ROUTING_CACHE) // 2
            self.wfile.write(f"OK - active domains in cache: {active_domains}\n".encode("utf-8"))
            return

        self._serve_redirect(is_head=False)

    def do_POST(self):
        # Offer capture from the lander / the storefront (POST /offer)
        host = self._clean_host()
        path = self.path.split('?', 1)[0].rstrip('/')
        if path != '/offer':
            self._error_response(405, "Method Not Allowed")
            return
        with CACHE_LOCK:
            route = ROUTING_CACHE.get(host)
        if not route:
            self._json_response(404, {"success": False, "error": "Unknown host"})
            return
        if route.get('mode') not in ('lander', 'storefront'):
            self._error_response(405, "Method Not Allowed")
            return
        # Per-IP rate limit: 10 submissions per 15 min (bounded LRU sliding window).
        if not _check_offer_rate_limit(self._client_ip()):
            self._json_response(429, {"success": False,
                                      "error": "Too many offer requests. Please wait before retrying."})
            return
        self._handle_offer(route)

    def do_PUT(self):
        self._error_response(405, "Method Not Allowed")

    def do_DELETE(self):
        self._error_response(405, "Method Not Allowed")

    def _handle_offer(self, route):
        """Receives an offer (JSON) and stores it in the leads table (source='lander')."""
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0 or length > 8192:
            self._json_response(400, {"success": False, "error": "Bad Request: JSON body required (max 8KB)"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode('utf-8', 'replace'))
        except Exception:
            self._json_response(400, {"success": False, "error": "Bad Request: invalid JSON"})
            return
        if not isinstance(payload, dict):
            self._json_response(400, {"success": False, "error": "Bad Request: JSON object expected"})
            return
        honeypot = str(payload.get('website') or payload.get('hp_website') or '').strip()
        if honeypot:
            self._json_response(200, {'success': True})
            return
        email = str(payload.get('email') or '').strip()[:255]
        message = str(payload.get('message') or payload.get('notes') or '').strip()[:4000]
        raw_amount = payload.get('offer_amount')
        if raw_amount in (None, ''):
            amount = None
        else:
            try:
                parsed_amt = float(raw_amount)
            except (TypeError, ValueError):
                parsed_amt = None
            if parsed_amt is None or not math.isfinite(parsed_amt) or parsed_amt <= 0 or parsed_amt > 100_000_000:
                self._json_response(400, {"success": False, "error": "Bad Request: offer_amount must be a positive number up to 100000000"})
                return
            amount = round(float(parsed_amt), 2)
        req_domain = str(payload.get('domain') or '').strip().lower()[:255]
        if not re.fullmatch(r'[a-z0-9.-]+', req_domain or ''):
            req_domain = route.get('domain', '')
        if not email or '@' not in email or '.' not in email.split('@')[-1] or len(email) < 5:
            self._json_response(400, {"success": False, "error": "Bad Request: a valid email is required"})
            return
        if not message:
            self._json_response(400, {"success": False, "error": "Bad Request: a message is required"})
            return
        conn = get_db_write()
        if not conn:
            self._json_response(500, {"success": False, "error": "Offer capture failed: database not writable"})
            return
        try:
            # BATCH-DB-RESTORE-HARDENING: this process is SEPARATE from the
            # CRM (it has its own HTTP server), so the restore quiesce
            # cannot gate it with Flask hooks. Fenced write protocol
            # (one write transaction):
            #   BEGIN IMMEDIATE -> read restore_fence: if '1', ROLLBACK and
            #   answer 503 (the restore is in its exclusive window) ->
            #   INSERT lead -> bump restore_epoch -> COMMIT.
            # The CRM's fence_acquire (fence=1 + read epoch) and
            # fence_verify (epoch unchanged) run as write transactions on
            # the same file, so the two protocols cannot interleave
            # silently: a write that commits during the restore window
            # moves the epoch and ABORTS the restore (fail loud).
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            fence_row = conn.execute(
                "SELECT value FROM app_settings WHERE key = 'restore_fence'").fetchone()
            if fence_row is not None and str(fence_row[0]).strip() == '1':
                conn.rollback()
                conn.close()
                self._json_response(503, {"success": False,
                                          "error": "Database maintenance in progress - please retry in a moment."})
                return
            epoch_row = conn.execute(
                "SELECT value FROM app_settings WHERE key = 'restore_epoch'").fetchone()
            try:
                epoch = int(str(epoch_row[0]).strip()) if epoch_row is not None else 0
            except (TypeError, ValueError, IndexError):
                epoch = 0
            cursor = conn.cursor()
            if route.get('mode') == 'storefront':
                row = cursor.execute(
                    "SELECT id FROM domains WHERE domain_name = ? AND status = ?",
                    (req_domain, "Actif")).fetchone()
                if not row:
                    conn.rollback()
                    self._json_response(404, {"success": False, "error": "This domain is not in the active inventory"})
                    return
                domain_id = row['id']
            else:
                row = cursor.execute(
                    "SELECT id FROM domains WHERE domain_name = ?",
                    (route.get('domain') or req_domain,)).fetchone()
                domain_id = row['id'] if row else None
                req_domain = route.get('domain') or req_domain
            now_iso = datetime.datetime.now().isoformat()
            if amount is not None:
                amt_str = ('%.2f' % amount) if (amount % 1) else ('%d' % int(amount))
                msg = ('Offer: %s USD\n' % amt_str) + message
            else:
                msg = message
            cursor.execute(
                "INSERT INTO leads (domain_name, domain_id, source, type, buyer_email, message, "
                "status, offer_amount, buyer_ip, created_at, updated_at) VALUES (?, ?, 'lander', 'Offer', ?, ?, 'New', ?, ?, ?, ?)",
                (req_domain, domain_id, email, msg, amount, self._client_ip(), now_iso, now_iso))
            conn.execute(
                "INSERT OR IGNORE INTO app_settings (key, value) VALUES ('restore_epoch', '0')")
            conn.execute(
                "UPDATE app_settings SET value = ? WHERE key = 'restore_epoch'",
                (str(epoch + 1),))
            conn.execute("COMMIT")
            lead_id = cursor.lastrowid
        except Exception as e:
            # Never send str(e) to the client - the detail goes to stderr only.
            try:
                conn.rollback()
            except Exception:
                pass
            print("[OFFER ERROR] %s" % str(e)[:300], file=sys.stderr)
            self._json_response(500, {"success": False, "error": "Unable to submit offer right now."})
            return
        finally:
            conn.close()
        self._json_response(200, {'success': True, 'id': lead_id})
        _dispatch_offer_notification(req_domain, email, amount, message, lead_id)

    def _serve_redirect(self, is_head=False):
        host = self._clean_host()

        if not host:
            self._error_response(400, "Bad Request: Missing Host Header", is_head=is_head)
            return

        with CACHE_LOCK:
            route = ROUTING_CACHE.get(host)

        if not route:
            # Anti-open-redirect: any host name unknown to portfolio.db gets a 404
            self._error_response(404, f"Domain Not Found: {host} is not routed by this CRM.", is_head=is_head)
            return

        mode = route.get('mode', 'redirect')
        if mode == 'lander':
            self._serve_lander(route, is_head)
            return
        if mode == 'storefront':
            self._serve_storefront(route, is_head)
            return

        target_url = route["destination"]
        http_code = route.get("code", DEFAULT_HTTP_CODE)
        escaped_url = html.escape(target_url, quote=True)

        self.send_response(http_code)
        self.send_header("Location", target_url)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-transform, max-age=60")
        self._send_security_headers()
        self.send_header("X-Redirected-By", "DomainHub-Redirect-Engine")
        self.end_headers()

        if not is_head:
            body = (
                "<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>Redirecting...</title>"
                f"<meta http-equiv=\"refresh\" content=\"0;url={escaped_url}\"></head>"
                f"<body>Redirecting to <a href=\"{escaped_url}\" rel=\"noopener noreferrer\">{escaped_url}</a>...</body></html>"
            )
            self.wfile.write(body.encode("utf-8"))

    def _serve_public_common_path(self, is_head=False):
        """Handles /robots.txt, /favicon.ico, and rejects unknown paths with 404."""
        raw_path = (self.path or '/').split('?', 1)[0]
        norm_path = raw_path.rstrip('/') or '/'
        if norm_path == '/robots.txt':
            body = b"User-agent: *\nAllow: /\nDisallow: /offer\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self._send_security_headers()
            self.end_headers()
            if not is_head:
                self.wfile.write(body)
            return True
        if norm_path == '/favicon.ico':
            with CACHE_LOCK:
                branding = dict(CURRENT_BRANDING)
            raw_fav = branding.get('white_label_favicon_url') or ''
            ctype, body = None, None
            cache_ctrl = "public, max-age=86400"
            if str(raw_fav).strip().lower().startswith('data:'):
                try:
                    ctype, body, _ = decode_validated_brand_data_uri(
                        raw_fav, max_bytes=BRAND_FAVICON_MAX_BYTES
                    )
                    cache_ctrl = "public, max-age=300"
                except ValueError:
                    ctype, body = None, None
            if body is None:
                ico = _load_favicon_ico_bytes()
                if ico is not None:
                    ctype, body = 'image/x-icon', ico
                else:
                    ctype = 'image/svg+xml; charset=utf-8'
                    body = _favicon_svg(
                        branding.get('white_label_brand_name'),
                        branding.get('white_label_accent_color'),
                    ).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_ctrl)
            self._send_security_headers()
            self.end_headers()
            if not is_head:
                self.wfile.write(body)
            return True
        if norm_path not in ('/', '/index.html'):
            self._error_response(404, "Not Found", is_head=is_head)
            return True
        return False

    def _serve_lander(self, route, is_head=False):
        """Serves the domain's sovereign sales page (200 HTML)."""
        if self._serve_public_common_path(is_head=is_head):
            return
        with CACHE_LOCK:
            branding = dict(CURRENT_BRANDING)
        show_price = branding.get('white_label_show_price', '1') == '1'
        body = build_lander_html(
            route.get('domain') or '',
            route.get('price'),
            branding,
            show_price=show_price,
            floor_price=route.get('floor'),
            display_name=route.get('display_name'),
        ).encode('utf-8')
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.send_header("X-Served-By", "DomainHub-Sovereign-Lander")
        self.end_headers()
        if not is_head:
            self.wfile.write(body)

    def _serve_storefront(self, route, is_head=False):
        """Serves the white-label storefront (list of domains for sale)."""
        if self._serve_public_common_path(is_head=is_head):
            return
        with CACHE_LOCK:
            branding = dict(CURRENT_BRANDING)
            inventory = list(STOREFRONT_INVENTORY)
        show_price = branding.get('white_label_show_price', '1') == '1'
        sf_dom = (route.get('domain') or '').strip().lower()
        canonical_url = ('https://%s/' % sf_dom) if sf_dom else None
        body = build_storefront_html(
            inventory,
            branding,
            show_price=show_price,
            canonical_url=canonical_url,
        ).encode('utf-8')
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        self.send_header("X-Served-By", "DomainHub-WhiteLabel-Storefront")
        self.end_headers()
        if not is_head:
            self.wfile.write(body)

    def _error_response(self, code, msg, is_head=False):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self._send_security_headers()
        self.end_headers()
        if not is_head and getattr(self, "command", "") != "HEAD":
            self.wfile.write(f"{code} {msg}\n".encode("utf-8"))


def run_server():
    if not REDIRECT_ENGINE_ENABLED:
        print("[INFO] Redirect Engine disabled via REDIRECT_ENGINE_ENABLED=0.")
        return

    print("=" * 65)
    print("  DOMAIN PORTFOLIO CRM - AUTONOMOUS REDIRECT ENGINE")
    print("=" * 65)
    print(f"[CONFIG] Database: {DB_PATH}")
    print(f"[CONFIG] Listening: http://{BIND_HOST}:{BIND_PORT}")
    print(f"[CONFIG] Default status code: HTTP {DEFAULT_HTTP_CODE}")

    routes_count = refresh_routing_cache()
    print(f"[CACHE] Init: {routes_count} routes loaded from portfolio.db.")

    cache_worker = CacheWorkerThread(interval_seconds=30)
    cache_worker.start()

    # Multi-threaded server: concurrent redirects never block
    # each other (daemon threads, clean shutdown).
    httpd = ThreadingHTTPServer((BIND_HOST, BIND_PORT), RedirectHttpRequestHandler)
    httpd.daemon_threads = True

    def shutdown_handler(signum, frame):
        print("\n[INFO] Redirect Engine stopping...")
        cache_worker.stop()
        threading.Thread(target=httpd.shutdown).start()

    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGTERM, shutdown_handler)

    print(f"[READY] Redirect server active on {BIND_HOST}:{BIND_PORT}")
    print("=" * 65)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        print("[STOP] Server stopped.")


if __name__ == "__main__":
    run_server()