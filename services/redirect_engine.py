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
:root{--accent:__ACCENT__;--accent-fg:__ACCENT_FG__;--accent-ink:__ACCENT_INK__;--accent-soft:__ACCENT_SOFT__;--accent-bd:__ACCENT_BD__;--bg:#f6f8fb;--surface:#fbfcfe;--surface-2:#eef2f7;--border:#d5dfea;--control-bd:#64748b;--ink:#0f172a;--ink-muted:#475569;--ok-bg:#ecfdf5;--ok-ink:#065f46;--ok-bd:#6ee7b7;--err-bg:#fef2f2;--err-ink:#991b1b;--err-bd:#fca5a5}
*,*::before,*::after{box-sizing:border-box}
html,body{max-width:100%;overflow-x:hidden}
body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;font-size:16px;line-height:1.55;-webkit-font-smoothing:antialiased}
::selection{background:var(--accent-soft);color:var(--ink)}
input,textarea,select{caret-color:var(--accent-ink);font-family:inherit;font-size:16px;line-height:1.45}
button:focus-visible,a:focus-visible,input:focus-visible,textarea:focus-visible,select:focus-visible{outline:2px solid var(--accent-ink);outline-offset:2px}
.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
.hp-field{position:absolute;left:-9999px;top:auto;width:1px;height:1px;overflow:hidden;opacity:0;pointer-events:none}
.site-header{background:var(--surface);border-bottom:1px solid var(--border);padding:16px 20px}
.header-inner{max-width:1120px;margin:0 auto;display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap}
.brand-link{display:inline-flex;align-items:center;gap:10px;text-decoration:none;color:var(--ink);font-weight:700;font-size:15px;letter-spacing:-0.01em;min-height:44px}
header img.logo{height:30px;max-width:160px;object-fit:contain;display:block}
.header-meta{font-size:13px;color:var(--ink-muted);font-weight:500}
main{max-width:1120px;margin:0 auto;padding:28px 20px 48px}
.preview-banner{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;background:var(--surface-2);color:var(--ink);border:1px solid var(--control-bd);padding:12px 16px;border-radius:10px;font-size:14px;margin-bottom:24px}
.preview-badge{display:inline-block;background:var(--ink);color:#f8fafc;font-size:12px;font-weight:700;padding:3px 9px;border-radius:6px;margin-right:8px}
.preview-back{display:inline-flex;align-items:center;justify-content:center;min-height:44px;padding:8px 14px;border-radius:8px;border:1px solid var(--control-bd);background:var(--surface);color:var(--ink);text-decoration:none;font-weight:600;font-size:14px;transition:background-color 160ms cubic-bezier(0.22,1,0.36,1),border-color 160ms cubic-bezier(0.22,1,0.36,1)}
.preview-back:hover{background:var(--surface-2)}
.lander-grid{display:grid;grid-template-columns:minmax(0,1.15fr) minmax(0,0.85fr);gap:28px;align-items:start}
.hero-panel,.deal-panel{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:28px;min-width:0}
h1{font-size:clamp(28px,4.5vw,44px);line-height:1.14;font-weight:800;letter-spacing:-0.025em;margin:0 0 12px;overflow-wrap:anywhere;word-break:break-word;text-wrap:balance;color:var(--ink)}
h2{font-size:18px;line-height:1.3;font-weight:700;margin:24px 0 10px;color:var(--ink)}
.tagline{color:var(--ink-muted);font-size:16px;line-height:1.6;max-width:60ch;margin:0 0 24px;text-wrap:pretty}
.trust-bar{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:20px 0 0;padding:0;list-style:none}
.trust-item{background:var(--surface-2);border:1px solid var(--border);border-radius:10px;padding:12px 14px;display:flex;align-items:flex-start;gap:10px;min-width:0}
.trust-icon{flex-shrink:0;color:var(--accent-ink);margin-top:2px}
.trust-title{font-size:13.5px;font-weight:700;color:var(--ink);line-height:1.3}
.trust-desc{font-size:12.5px;color:var(--ink-muted);line-height:1.4;margin-top:2px}
.facts-list{margin:20px 0 0;padding:16px 0 0;border-top:1px solid var(--border);display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px 16px}
.fact-row{min-width:0}
.fact-label{font-size:12px;font-weight:600;color:var(--ink-muted);text-transform:uppercase;letter-spacing:0.04em}
.fact-val{font-size:14.5px;font-weight:600;color:var(--ink);margin-top:2px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
dl.facts-list dd{margin:0;}
.price-box{padding-bottom:18px;border-bottom:1px solid var(--border)}
.price-label{font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:0.06em;color:var(--ink-muted);margin-bottom:4px}
.price-amount{font-size:clamp(28px,4vw,36px);font-weight:800;letter-spacing:-0.02em;color:var(--ink);font-variant-numeric:tabular-nums;line-height:1.15}
.price-sub{font-size:13.5px;color:var(--ink-muted);margin-top:6px;font-variant-numeric:tabular-nums}
.purchase-options{display:grid;gap:12px;margin-top:18px}
button.primary,.btn-primary{width:100%;min-height:48px;background:var(--accent);border:1px solid transparent;color:var(--accent-fg);font-weight:700;font-size:16px;padding:12px 20px;border-radius:10px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:8px;transition:transform 160ms cubic-bezier(0.22,1,0.36,1),opacity 160ms cubic-bezier(0.22,1,0.36,1)}
button.primary:hover:not(:disabled),.btn-primary:hover:not(:disabled){opacity:0.92;transform:translateY(-1px)}
button.primary:disabled,.btn-primary:disabled{opacity:0.62;cursor:not-allowed;transform:none}
.btn-secondary{width:100%;min-height:46px;background:var(--surface);border:1px solid var(--control-bd);color:var(--ink);font-weight:700;font-size:15px;padding:11px 18px;border-radius:10px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;transition:background-color 160ms cubic-bezier(0.22,1,0.36,1),border-color 160ms cubic-bezier(0.22,1,0.36,1)}
.btn-secondary:hover:not(:disabled){background:var(--surface-2)}
button.mini{min-height:44px;background:var(--surface);border:1px solid var(--control-bd);color:var(--accent-ink);font-weight:700;font-size:14px;padding:9px 14px;border-radius:8px;cursor:pointer;white-space:nowrap;transition:background-color 160ms cubic-bezier(0.22,1,0.36,1),border-color 160ms cubic-bezier(0.22,1,0.36,1)}
button.mini:hover:not(:disabled){background:var(--accent-soft);border-color:var(--accent-ink)}
button.mini:disabled{opacity:0.62;cursor:not-allowed}
.lto-box{background:var(--surface-2);border:1px solid var(--border);border-radius:10px;padding:12px}
.lto-heading{font-size:13px;font-weight:700;color:var(--ink);margin-bottom:8px}
.lto-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
.lto-btn{min-height:48px;background:var(--surface);border:1px solid var(--control-bd);border-radius:8px;padding:8px 6px;cursor:pointer;text-align:center;color:var(--ink);display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;font-variant-numeric:tabular-nums;transition:background-color 160ms cubic-bezier(0.22,1,0.36,1),border-color 160ms cubic-bezier(0.22,1,0.36,1)}
.lto-btn:hover,.lto-btn[aria-pressed="true"]{background:var(--accent-soft);border-color:var(--accent-ink)}
.lto-months{font-size:12px;font-weight:700;color:var(--ink-muted)}
.lto-price{font-size:14px;font-weight:800;color:var(--accent-ink)}
form.offer{margin-top:18px;padding-top:18px;border-top:1px solid var(--border);display:grid;gap:14px;text-align:left}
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
.store-panel{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:24px}
.store-toolbar{display:grid;grid-template-columns:minmax(0,1fr) 160px 200px;gap:12px;margin-top:20px}
.search,.store-select{width:100%;min-height:44px;background:var(--surface);border:1px solid var(--control-bd);border-radius:8px;color:var(--ink);padding:10px 12px}
.count{color:var(--ink-muted);font-size:13.5px;font-weight:600;margin-top:12px;font-variant-numeric:tabular-nums}
.store-wrap{margin-top:16px;width:100%;overflow-x:hidden}
table.store{width:100%;border-collapse:collapse;table-layout:fixed}
table.store th{font-size:12px;text-transform:uppercase;letter-spacing:0.05em;color:var(--ink-muted);padding:10px 12px;border-bottom:1px solid var(--border);text-align:left}
table.store td{padding:14px 12px;border-bottom:1px solid var(--border);font-size:15px;vertical-align:middle}
table.store .dom{font-weight:700;overflow-wrap:anywhere;word-break:break-word;color:var(--ink)}
table.store .disp{font-weight:400;color:var(--ink-muted);font-size:13px;margin-left:6px}
table.store .pr{font-variant-numeric:tabular-nums;color:var(--accent-ink);font-weight:700;white-space:nowrap;width:150px}
table.store .act{text-align:right;width:150px}
tr.formrow td{background:var(--surface-2);padding:16px}
tr.formrow form.offer{margin-top:0;padding-top:0;border-top:none}
.empty-state{text-align:center;padding:24px 12px;color:var(--ink-muted)}
footer{border-top:1px solid var(--border);background:var(--surface);margin-top:40px;padding:20px;text-align:center;color:var(--ink-muted);font-size:13px}
@media (max-width:900px){
  .lander-grid{grid-template-columns:minmax(0,1fr);gap:20px}
  .trust-bar{grid-template-columns:minmax(0,1fr)}
}
@media (max-width:640px){
  main{padding:18px 12px 36px}
  .hero-panel,.deal-panel,.store-panel{padding:18px 16px}
  .facts-list{grid-template-columns:minmax(0,1fr)}
  .lto-grid{grid-template-columns:minmax(0,1fr)}
  .store-toolbar{grid-template-columns:minmax(0,1fr)}
  table.store thead{display:none}
  table.store,table.store tbody,table.store tr,table.store td{display:block;width:100%}
  table.store tr[hidden]{display:none !important;}
  table.store tr[data-domain]{padding:14px 0;border-bottom:1px solid var(--border)}
  table.store td{padding:4px 0;border:none;width:auto}
  table.store .act{text-align:left;margin-top:8px}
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
    safe_fav = _safe_http_url(favicon_url)
    favicon = html.escape(safe_fav, quote=True) if safe_fav else ""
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


def _page_header(branding, subtitle='Direct Domain Acquisition'):
    brand = html.escape(branding.get('white_label_brand_name') or 'Domain Store')
    safe_logo = _safe_http_url(branding.get('white_label_logo_url') or '')
    logo = ('<img class="logo" src="%s" alt="%s" width="140" height="30">' % (html.escape(safe_logo, quote=True), brand)) if safe_logo else ''
    sub = html.escape(subtitle or '')
    return (
        '<header class="site-header"><div class="header-inner">'
        '<span class="brand-link">%s<span>%s</span></span>'
        '<span class="header-meta">%s</span>'
        '</div></header>' % (logo, brand, sub)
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
  function openLanderForm(amountVal,msgVal){
    if(!offerForm){return;}
    offerForm.hidden=false;
    if(mainToggle){mainToggle.setAttribute('aria-expanded','true');}
    if(amountVal&&offerForm.amount){offerForm.amount.value=amountVal;}
    if(msgVal&&offerForm.message){offerForm.message.value=msgVal;}
    var status=offerForm.querySelector('.status');
    if(status){status.className='status';status.textContent='';offerForm.setAttribute('data-state','idle');}
    if(offerForm.email){offerForm.email.focus();}
  }
  var buyNowBtn=document.querySelector('button[data-action="buy-now"]');
  if(buyNowBtn){
    buyNowBtn.addEventListener('click',function(){
      var dom=buyNowBtn.getAttribute('data-domain')||'this domain';
      var amt=buyNowBtn.getAttribute('data-amount')||'';
      var ltos=document.querySelectorAll('button[data-lto-months]');
      for(var x=0;x<ltos.length;x++){ltos[x].setAttribute('aria-pressed','false');}
      openLanderForm(amt,'I would like to purchase '+dom+' at the Buy Now price of $'+amt+' USD.');
    });
  }
  var ltoBtns=document.querySelectorAll('button[data-lto-months]');
  for(var m=0;m<ltoBtns.length;m++){
    (function(btn){
      btn.addEventListener('click',function(){
        for(var x=0;x<ltoBtns.length;x++){ltoBtns[x].setAttribute('aria-pressed','false');}
        btn.setAttribute('aria-pressed','true');
        var months=btn.getAttribute('data-lto-months')||'';
        var dom=btn.getAttribute('data-domain')||'this domain';
        var totalAmt=btn.getAttribute('data-amount')||'';
        var monthly=btn.getAttribute('data-monthly')||'';
        openLanderForm(totalAmt,'I would like to request the '+months+'-month Lease-To-Own plan for '+dom+' ($'+monthly+'/mo, total $'+totalAmt+' USD).');
      });
    })(ltoBtns[m]);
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
        var floorAmt=parseFloat(form.getAttribute('data-floor')||'0')||0;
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
          if(floorAmt>0&&parsedAmt<floorAmt){
            setState('error','Offer amount must be at least $'+floorAmt.toFixed(2)+' USD.','err');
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
        price:parseFloat(dr.getAttribute('data-price')||'0')||0,
        idx:parseInt(dr.getAttribute('data-idx')||'0',10)||0
      });
    }
    var applyStore=function(){
      var q=(search&&search.value?search.value:'').trim().toLowerCase();
      var tld=(tldSel&&tldSel.value?tldSel.value:'').trim().toLowerCase();
      var mode=(sortSel&&sortSel.value?sortSel.value:'name_asc');
      var sorted=pairs.slice().sort(function(a,b){
        if(mode==='price_desc'){
          if(b.price!==a.price){return b.price-a.price;}
          return a.dom.localeCompare(b.dom);
        }
        if(mode==='price_asc'){
          var ap=a.price>0?a.price:1e12;
          var bp=b.price>0?b.price:1e12;
          if(ap!==bp){return ap-bp;}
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

    try:
        floor_val = round(float(floor_price or 0), 2)
    except (TypeError, ValueError):
        floor_val = 0.0
    if not math.isfinite(floor_val) or floor_val <= 0:
        floor_val = 0.0

    p_str = _fmt_price_usd(bin_val) if show_price else ''
    f_str = _fmt_price_usd(floor_val) if show_price else ''

    if p_str:
        price_html = (
            '<div class="price-box">'
            '<div class="price-label">Buy Now Price</div>'
            '<div class="price-amount">%s <span style="font-size:14px;font-weight:700;color:var(--ink-muted)">USD</span></div>'
            '%s'
            '</div>'
            % (p_str, ('<div class="price-sub">Minimum offer accepted: %s USD</div>' % f_str) if f_str else '')
        )
    elif f_str:
        price_html = (
            '<div class="price-box">'
            '<div class="price-label">Offers Starting From</div>'
            '<div class="price-amount">%s <span style="font-size:14px;font-weight:700;color:var(--ink-muted)">USD</span></div>'
            '<div class="price-sub">Direct owner negotiation</div>'
            '</div>'
            % f_str
        )
    else:
        price_html = (
            '<div class="price-box">'
            '<div class="price-label">Acquisition Status</div>'
            '<div class="price-amount">Price on request</div>'
            '<div class="price-sub">Submit an inquiry to receive pricing</div>'
            '</div>'
        )

    buy_now_html = ''
    lto_html = ''
    if p_str:
        bin_num = ('%.2f' % bin_val) if (bin_val % 1) else ('%d' % int(round(bin_val)))
        buy_now_html = (
            '<button class="primary" type="button" data-action="buy-now" data-domain="%s" data-amount="%s">'
            'Buy Now (%s)</button>' % (dom_esc, bin_num, p_str)
        )
        if bin_val >= 500:
            lto_items = []
            for months in (6, 12, 24):
                monthly = round(bin_val / months, 2)
                monthly_num = '%.2f' % monthly
                monthly_fmt = _fmt_price_usd(monthly)
                lto_items.append(
                    '<button class="lto-btn" type="button" aria-pressed="false" '
                    'data-lto-months="%d" data-domain="%s" data-amount="%s" data-monthly="%s">'
                    '<span class="lto-months">%d Months</span>'
                    '<span class="lto-price">%s/mo</span>'
                    '</button>' % (months, dom_esc, bin_num, monthly_num, months, monthly_fmt)
                )
            lto_html = (
                '<div class="lto-box">'
                '<div class="lto-heading">Lease-To-Own Plans (0%% interest)</div>'
                '<div class="lto-grid">%s</div>'
                '</div>' % ''.join(lto_items)
            )

    offer_payload = {
        '@type': 'Offer',
        'priceCurrency': 'USD',
        'availability': 'https://schema.org/InStock',
        'url': page_url,
    }
    if show_price and bin_val > 0:
        offer_payload['price'] = bin_val
    elif show_price and floor_val > 0:
        offer_payload['price'] = floor_val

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
    amount_placeholder = _fmt_price_usd(floor_val or bin_val) or '1000'
    floor_attr = ('%.2f' % floor_val) if floor_val > 0 else '0'

    head = _page_head(
        title, desc, canonical, accent,
        branding.get('white_label_favicon_url'), branding,
        noindex=is_preview,
        extra_head=jsonld,
    )
    body_open = '<body data-preview-mode="1">' if is_preview else '<body>'

    return head + body_open + _page_header(branding) + (
        '<main>%s'
        '<div class="lander-grid">'
        '<section class="hero-panel" aria-labelledby="domain-heading">'
        '<h1 id="domain-heading">%s</h1>'
        '<p class="tagline">%s</p>'
        '<ul class="trust-bar" aria-label="Buyer protection guarantees">'
        '<li class="trust-item">%s<div><div class="trust-title">Verified Ownership</div>'
        '<div class="trust-desc">Direct transaction with the verified domain holder.</div></div></li>'
        '<li class="trust-item">%s<div><div class="trust-title">Fast Transfer</div>'
        '<div class="trust-desc">EPP authorization code or registrar push on clearance.</div></div></li>'
        '<li class="trust-item">%s<div><div class="trust-title">Escrow Protected</div>'
        '<div class="trust-desc">Funds remain secured until transfer completes.</div></div></li>'
        '</ul>'
        '<dl class="facts-list">'
        '<div class="fact-row"><dt class="fact-label">Domain Name</dt><dd class="fact-val">%s</dd></div>'
        '<div class="fact-row"><dt class="fact-label">Extension</dt><dd class="fact-val">%s</dd></div>'
        '<div class="fact-row"><dt class="fact-label">SLD Length</dt><dd class="fact-val">%d characters</dd></div>'
        '<div class="fact-row"><dt class="fact-label">Availability</dt><dd class="fact-val">Immediate transfer</dd></div>'
        '</dl>'
        '</section>'
        '<aside class="deal-panel" aria-label="Acquisition options">'
        '%s'
        '<div class="purchase-options">'
        '%s%s'
        '<button class="btn-secondary" type="button" data-for="offer-form" aria-expanded="false" aria-controls="offer-form">Make an Offer</button>'
        '</div>'
        '<form class="offer" id="offer-form" data-domain="%s" data-floor="%s" data-state="idle" hidden novalidate>'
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
        '</main>%s<script>%s</script></body></html>'
        % (
            banner,
            shown_dom_esc,
            tagline,
            _svg_icon('shield'),
            _svg_icon('zap'),
            _svg_icon('lock'),
            dom_esc,
            html.escape(tld_part),
            char_len,
            price_html,
            buy_now_html,
            lto_html,
            dom_esc,
            floor_attr,
            html.escape(amount_placeholder, quote=True),
            dom_esc,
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
        try:
            price_val = round(float(item.get('price') or 0), 2)
        except (TypeError, ValueError):
            price_val = 0.0
        if not math.isfinite(price_val) or price_val < 0:
            price_val = 0.0
        try:
            floor_val = round(float(item.get('floor_price') or 0), 2)
        except (TypeError, ValueError):
            floor_val = 0.0
        if not math.isfinite(floor_val) or floor_val < 0:
            floor_val = 0.0

        p_str = _fmt_price_usd(price_val) if show_price else ''
        price_td = p_str if p_str else 'On request'
        form_id = 'offer-row-%d' % i
        email_id = 'offer-email-%d' % i
        amt_id = 'offer-amount-%d' % i
        msg_id = 'offer-message-%d' % i
        hp_id = 'offer-website-%d' % i
        price_attr = ('%.2f' % price_val) if (show_price and price_val > 0) else '0'
        floor_attr = ('%.2f' % floor_val) if (show_price and floor_val > 0) else '0'
        rows_html.append(
            '<tr data-domain="%s" data-display="%s" data-tld="%s" data-price="%s" data-idx="%d">'
            '<td class="dom">%s%s</td>'
            '<td class="pr">%s</td>'
            '<td class="act"><button class="mini" type="button" data-for="%s" aria-expanded="false" aria-controls="%s">Make Offer</button></td>'
            '</tr>'
            '<tr class="formrow" id="%s" hidden><td colspan="3">'
            '<form class="offer" data-domain="%s" data-floor="%s" data-state="idle" novalidate>'
            '<div class="hp-field" aria-hidden="true">'
            '<label for="%s">Website</label>'
            '<input id="%s" type="text" name="website" tabindex="-1" autocomplete="off" value="">'
            '</div>'
            '<div class="field"><label for="%s">Business email</label>'
            '<input id="%s" type="email" name="email" required maxlength="255" autocomplete="email" placeholder="you@company.com"></div>'
            '<div class="field"><label for="%s">Offer amount (USD, optional)</label>'
            '<input id="%s" type="number" name="amount" min="1" max="100000000" step="0.01" placeholder="%s"></div>'
            '<div class="field"><label for="%s">Message</label>'
            '<textarea id="%s" name="message" rows="3" required maxlength="4000" placeholder="I am interested in %s."></textarea></div>'
            '<button class="mini" type="submit">Send Offer</button>'
            '<div class="status" role="status" aria-live="polite"></div>'
            '</form></td></tr>'
            % (
                dom_esc, disp_esc, html.escape(tld, quote=True), price_attr, i,
                dom_esc, (' <span class="disp">(%s)</span>' % disp_esc) if disp_esc else '',
                price_td,
                form_id, form_id, form_id,
                dom_esc, floor_attr,
                hp_id, hp_id,
                email_id, email_id,
                amt_id, amt_id, html.escape(p_str or '1000', quote=True),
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
        table = (
            '<div class="store-toolbar">'
            '<div><label class="sr-only" for="store-search">Search domains</label>'
            '<input class="search" id="store-search" type="search" placeholder="Search %d domain%s..." aria-label="Search domains"></div>'
            '<div><label class="sr-only" for="store-tld">Filter by extension</label>'
            '<select class="store-select" id="store-tld" aria-label="Filter by extension"><option value="">All TLDs</option>%s</select></div>'
            '<div><label class="sr-only" for="store-sort">Sort domains</label>'
            '<select class="store-select" id="store-sort" aria-label="Sort domains">'
            '<option value="name_asc">Sort: Domain (A-Z)</option>'
            '<option value="price_desc">Sort: Price (High-Low)</option>'
            '<option value="price_asc">Sort: Price (Low-High)</option>'
            '</select></div>'
            '</div>'
            '<div class="count" id="store-count" role="status" aria-live="polite">%d domain%s for sale</div>'
            '<div class="store-wrap">'
            '<table class="store"><thead><tr><th>Domain</th><th>Price</th><th style="text-align:right;">Action</th></tr></thead>'
            '<tbody>%s'
            '<tr id="store-empty-row" hidden><td colspan="3" class="empty-state">'
            '<div>No domains match the current filters.</div>'
            '<div style="margin-top:10px;"><button type="button" class="mini" id="store-reset-btn">Reset filters</button></div>'
            '</td></tr>'
            '</tbody></table></div>'
            % (n, '' if n == 1 else 's', tld_options, n, '' if n == 1 else 's', ''.join(rows_html))
        )
    else:
        table = '<div class="count" id="store-count">No domains listed yet. Check back soon for new inventory.</div>'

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

    return head + body_open + _page_header(branding, subtitle='Domain Portfolio Storefront') + (
        '<main>%s'
        '<section class="store-panel" aria-labelledby="store-heading">'
        '<h1 id="store-heading">Domains for Sale</h1>'
        '<p class="tagline">%s</p>'
        '%s'
        '</section>'
        '</main>%s<script>%s</script></body></html>'
        % (banner, html.escape(desc_raw), table, _page_footer(branding), _OFFER_JS)
    )


def load_storefront_inventory(cursor, limit=2000):
    """Canonical storefront inventory query shared by Flask preview and Redirect Engine."""
    rows = cursor.execute("""
        SELECT domain_name, display_name, buy_now_price, min_offer,
               sales_lander, dns_provider, current_nameservers
        FROM domains
        WHERE status != 'Vendu'
        ORDER BY domain_name ASC
    """).fetchall()
    inventory = []
    for r in rows:
        domain = str(r["domain_name"] or "").strip().lower()
        if not domain:
            continue
        lander = str(r["sales_lander"] or "").strip().lower()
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
    storefront_list = []
    try:
        cursor = conn.cursor()
        sedo_cid = _resolve_sedo_campaign_id(cursor)
        branding = _load_branding(cursor)
        storefront_host = (branding.get('white_label_storefront_domain') or '').strip().lower()
        rows = cursor.execute("""
            SELECT id, domain_name, sales_lander, landing_page_url, status, dns_provider, current_nameservers,
                   buy_now_price, min_offer, display_name
            FROM domains
            WHERE status != 'Vendu'
            ORDER BY domain_name ASC
        """).fetchall()

        for r in rows:
            domain = str(r["domain_name"] or "").strip().lower()
            if not domain:
                continue

            lander = str(r["sales_lander"] or "").strip().lower()

            # Strict protection: ALL active Cloudflare websites are strictly excluded
            # (including sovereign). Cloudflare domains must never be served/redirected here.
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

            # Storefront inventory (all active domains including CF sovereign, sorted ASC)
            if len(storefront_list) < 2000:
                storefront_list.append({
                    'domain_name': domain,
                    'display_name': display,
                    'price': price,
                    'floor_price': floor_price,
                })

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
        with CACHE_LOCK:
            route = ROUTING_CACHE.get(host)
        if not route or route.get('mode') not in ('lander', 'storefront') or path != '/offer':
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
                    "SELECT id FROM domains WHERE domain_name = ? AND status != 'Vendu'",
                    (req_domain,)).fetchone()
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
            ico = _load_favicon_ico_bytes()
            if ico is not None:
                ctype, body = 'image/x-icon', ico
            else:
                with CACHE_LOCK:
                    branding = dict(CURRENT_BRANDING)
                ctype = 'image/svg+xml; charset=utf-8'
                body = _favicon_svg(
                    branding.get('white_label_brand_name'),
                    branding.get('white_label_accent_color'),
                ).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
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