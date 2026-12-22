#!/usr/bin/env python3
"""
Domain Portfolio CRM - Local Flask Server
Features: 6-Registrars, Afternic API, Fleet Management, Analytics & Cron Security
"""

import os
import sys
import json
import re
import sqlite3
import time
import urllib.parse
from datetime import datetime, date, timedelta, timezone
from flask import Flask, g, render_template, jsonify, request, session, redirect, Response, send_file
from dotenv import load_dotenv
import requests
import logging
import logging.handlers
import threading
import collections
import socket
import ipaddress
import csv
import io
import tempfile

from apscheduler.schedulers.background import BackgroundScheduler
import pytz

# ---- Full portability: project root detected dynamically (zero hardcoded paths) ----
# The CRM works no matter where the folder lives (any local directory, Desktop, USB, Linux, Docker /app).
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
for _pkg in ('connectors', 'services'):
    _pkg_dir = os.path.join(PROJECT_ROOT, _pkg)
    if os.path.isdir(_pkg_dir) and _pkg_dir not in sys.path:
        sys.path.insert(0, _pkg_dir)

# --- Module identity shim (for __main__ execution) ---
# In production, app.py is launched as `python app.py` (module __main__).
# The blueprints (end-of-file section) do `from app import ...`: without
# this shim, Python re-imports the file under the name 'app' = double execution
# of the boot + circular import (crash caught during an earlier milestone). The shim maps
# the name 'app' onto the module currently running: zero re-execution.
if __name__ == '__main__':
    sys.modules.setdefault('app', sys.modules['__main__'])

load_dotenv(os.path.join(PROJECT_ROOT, '.env'))

# =========================================================================
# CONFIG STORE - hybrid config load (.env <-> UI) before any usage
# =========================================================================
import services.config_store as CONFIG_STORE
from services import redirect_engine as LANDER_ENGINE
import services.db_registry as DB_REGISTRY  # connection registry (restore quiesce)
import ssrf  # Centralized anti-SSRF validators
CONFIG_STORE.capture_boot_env_snapshot()

from registrars import (
    DynadotAdapter, GoDaddyAdapter, ManualAssistedAdapter, NamecheapAdapter,
    PorkbunAdapter, RegistrarManager, SPACESHIP_REDIRECT_PROXY_IPS,
    SpaceshipAdapter, UD_TRANSIENT_BACKOFF_SCHEDULE,
    UNSTOPPABLE_DEFAULT_NAMESERVERS, UnstoppableAdapter,
    is_forwarding_lock_error, is_ud_concurrent_error,
    is_ud_post_teardown_lock_error, is_ud_set_default_hint,
    is_unstoppable_default_nameservers,
    UnstoppableOutsideAccountError,
)
from afternic import AfternicClient, normalize_afternic_sale, _to_usd
from sellerhub import SellerhubClient, normalize_sellerhub_sale
from atom import AtomClient, extract_atom_payload_error, normalize_atom_listing, normalize_atom_sale
from cloudflare import CloudflareClient
from purelymail import PurelymailClient
from sedo import SedoClient
from typesafe import TypeSafeClient, TypeSafeError
from dnrater import DNRaterClient
from caprover import CapRoverClient
from wino import (
    WinOError, wino_generate, wino_whois, status as wino_status, quotas as wino_quotas,
    list_ai_providers_status, resolve_active_ai_provider, AI_PROVIDERS,
    wino_combiner_presets, wino_combiner_words, wino_combine_and_check,
    get_provider_api_key, get_provider_model
)

AFTERNIC = AfternicClient()
SELLERHUB = SellerhubClient()
ATOM = AtomClient()
CLOUDFLARE = CloudflareClient()
PURELYMAIL = PurelymailClient()
SEDO = SedoClient()
UD_MARKET = UnstoppableAdapter()
TYPESAFE = TypeSafeClient()
DNRATER = DNRaterClient()
CAPROVER = CapRoverClient()

# Optional standard SMTP/IMAP mail client (Zoho, Gmail, OVH...)
from custom_mail import CustomMailClient
CUSTOM_MAIL = CustomMailClient()


# Hybrid mail routing: when MAIL_PROVIDER=custom and the custom transport
# is configured, the webmail routes use custom SMTP/IMAP; otherwise automatic
# fallback to PurelyMail (zero loss of service).
def _get_active_mail_transport():
    """Returns the active mail transport (dict):
      client     : CustomMailClient | PurelymailClient instance (interface parity)
      provider   : 'custom' | 'purelymail'
      label      : UI label (e.g. 'Custom SMTP/IMAP' | 'PurelyMail')
      imap_ok    : IMAP read available on this transport
      smtp_ok    : SMTP send available on this transport
      inbox_user : reading user (custom: .env hot-reload; purelymail: resolved on the fly)
      password   : password (custom: .env hot-reload; purelymail: app password)
    """
    if CUSTOM_MAIL.is_active_provider():
        return {
            'client': CUSTOM_MAIL,
            'provider': 'custom',
            'label': 'Custom SMTP/IMAP',
            'imap_ok': CUSTOM_MAIL.is_imap_configured(),
            'smtp_ok': CUSTOM_MAIL.is_smtp_configured(),
            'inbox_user': CUSTOM_MAIL.resolve_inbox_user(),
            'password': CUSTOM_MAIL.imap_password or CUSTOM_MAIL.smtp_password,
        }
    return {
        'client': PURELYMAIL,
        'provider': 'purelymail',
        'label': 'PurelyMail',
        'imap_ok': bool(PURELYMAIL.api_token),
        'smtp_ok': bool(PURELYMAIL.api_token),
        'inbox_user': '',
        'password': '',
    }


app = Flask(__name__)
app.config['TEMPLATES_AUTO_RELOAD'] = True

_APP_DIR = PROJECT_ROOT  # historical alias: project root (portable)
DATA_DIR = os.environ.get('CRM_DATA_DIR', '').strip() or _APP_DIR
DB_PATH = os.path.join(DATA_DIR, 'portfolio.db')
if os.environ.get('CRM_DATA_DIR', '').strip():
    os.makedirs(DATA_DIR, exist_ok=True)
    _seed_db = os.path.join(_APP_DIR, 'portfolio.db')
    if not os.path.exists(DB_PATH) and os.path.exists(_seed_db) and os.path.abspath(_seed_db) != os.path.abspath(DB_PATH):
        try:
            import shutil as _shutil
            _shutil.copy2(_seed_db, DB_PATH)
            print(f'[DATA] First deployment: portfolio.db copied into the volume -> {DB_PATH}')
        except Exception as _e:
            print(f'[DATA] Error copying seed portfolio.db: {_e}')

ALLOWED_DOMAIN_FIELDS = {
    # 'domain_name', 'current_nameservers' and 'dns_provider' are excluded here -
    # those 3 fields are only modified via their dedicated flows (registrar sync,
    # NS lock, CF detection), never free-form via /api/update_domain.
    'tld', 'category', 'jev_decision', 'jev_confidence',
    'renewal_cost', 'buy_now_price', 'floor_price', 'min_offer', 'target_price',
    'purchase_cost', 'renewal_date', 'expiration_date', 'days_until_expiry',
    'length', 'status', 'registrar', 'dns_configured',
    'landing_page_url', 'notes', 'api_synced',
    'auto_renew', 'transfer_locked', 'last_sync_date', 'api_provider',
    'domain_analysis', 'tld_count', 'catchall_status', 'catchall_target',
    'sales_lander', 'ns_locked', 'records_unlocked',
    'display_name', 'folder',
    'dnrater_bin_usd'  # BATCH-2: manual DNRater BIN estimate (validated >0 <= 10_000_000)
}

def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    # Every application-owned connection is
    # tracked so the restore quiesce can PROVE the registry is empty before
    # the atomic swap (a close at any of the 33 call sites untracks
    # automatically - the shadowed close is transparent).
    DB_REGISTRY.track(conn)
    return conn


# P3-2 (2026-11-27): authoritative application table count (single source of
# truth for templates/docs; excludes SQLite internal tables such as
# sqlite_sequence). Cached process-wide because the schema only changes via
# _ensure_schema at boot or a database restore - both paths refresh it with
# force=True. One small COUNT query per boot/restore instead of one per page.
_TABLE_COUNT_CACHE = {'n': None, 'lock': threading.Lock()}


def get_app_table_count(force=False):
    with _TABLE_COUNT_CACHE['lock']:
        if not force and _TABLE_COUNT_CACHE['n'] is not None:
            return _TABLE_COUNT_CACHE['n']
    conn = get_db()
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()[0]
    finally:
        conn.close()
    with _TABLE_COUNT_CACHE['lock']:
        _TABLE_COUNT_CACHE['n'] = int(n)
    return int(n)

# =====================================================================
# "LIVE TERMINAL LOGS (app.py)" ENGINE - real-time capture of everything that
# flows through stdout / stderr / HTTP (Werkzeug) / schedulers (APScheduler).
#   logs/crm_app.log  = live MASKED capture (RotatingFileHandler 5 MB x 3)
#   logs/crm_prod.log = raw redirect from start_prod_crm.ps1 (unchanged)
# The buffer is per process: under the reloader, the child (which serves the
# requests) is the source of truth; under gunicorn multi-worker, each worker
# has its own buffer (documented limitation).
# =====================================================================
# LOGS_DIR persistent on the volume: CRM_LOG_DIR > <CRM_DATA_DIR>/logs > <project root>/logs
_CRM_LOG_DIR_ENV = os.environ.get('CRM_LOG_DIR', '').strip()
if _CRM_LOG_DIR_ENV:
    LOGS_DIR = _CRM_LOG_DIR_ENV
elif os.environ.get('CRM_DATA_DIR', '').strip():
    LOGS_DIR = os.path.join(DATA_DIR, 'logs')
else:
    LOGS_DIR = os.path.join(_APP_DIR, 'logs')
os.makedirs(LOGS_DIR, exist_ok=True)
TERMINAL_LOG_FILE = os.path.join(LOGS_DIR, 'crm_app.log')

APP_RUNTIME_LOGS = collections.deque(maxlen=2000)
_TERMINAL_LOGS_LOCK = threading.RLock()
_TERMINAL_LOG_SEQ = [0]
_TERMINAL_IN_PROGRESS = threading.local()
_TERMINAL_LAST_SEEN = {}  # masked_text -> (monotonic, seq): dedupe under 1.5 s
_TERMINAL_REAL_STDERR = sys.stderr  # original console stream (before wrapping)

# BATCH-2: at-rest encryption of the PurelyMail app password (app_settings).
# AAD binds the storage context into the HMAC tag (enc:v3) - a blob copied to
# another key context fails authentication and is rejected (never used).
# Defined here (top of module) because _build_env_secret_values() runs at
# import and must keep masking the decrypted plaintext in the logs.
PURELYMAIL_PWD_KEY = 'purelymail_app_password'
PURELYMAIL_PWD_AAD = 'app_settings:purelymail_app_password'


def _build_env_secret_values():
    """Sensitive env values (name containing KEY/SECRET/TOKEN/PASSWORD/PROOF/WEBHOOK,
    length >= 8) masked by direct substitution. NEVER reads .env from
    disk: uses only os.environ (already loaded by load_dotenv).
    Each raw value is completed by its URL-encoded variant (when different);
    everything is sorted by descending length (longest first)."""
    vals = set()
    for _k, _v in os.environ.items():
        if _v and len(_v) >= 8 and re.search(r'KEY|SECRET|TOKEN|PASSWORD|PROOF|WEBHOOK', _k, re.I):
            vals.add(_v)
    # Secrets are stored only in app_settings (portfolio.db) - read-only,
    # silent failure - so that _mask_log_secrets masks them too.
    # DB-F2: read DB_PATH (honors CRM_DATA_DIR) and close in a finally block.
    _c = None
    try:
        _db_path = DB_PATH
        if os.path.isfile(_db_path):
            _c = sqlite3.connect('file:' + _db_path + '?mode=ro', uri=True, timeout=3)
            try:
                _mk_news = None
                for (_news_enc,) in _c.execute(
                    "SELECT api_key_enc FROM wino_custom_news WHERE api_key_enc IS NOT NULL AND api_key_enc != ''"
                ):
                    _nv = str(_news_enc or '').strip()
                    if len(_nv) >= 6:
                        vals.add(_nv)
                    if _nv.startswith('enc:'):
                        try:
                            if _mk_news is None:
                                _mk_news = CONFIG_STORE._get_master_key(_c)
                            _npt = CONFIG_STORE._decrypt_secret(
                                _nv, _mk_news, aad='wino_custom_news')
                            if _npt and len(_npt) >= 6:
                                vals.add(_npt)
                        except Exception:
                            pass
            except Exception:
                pass
            for (_dbk, _dbv) in _c.execute(
                "SELECT key, value FROM app_settings WHERE key IN ('purelymail_app_password', 'secret_key')"
            ):
                if _dbv and len(_dbv) >= 6:
                    vals.add(str(_dbv))
                    # BATCH-2: vault values (enc:v3:/enc:v2:) are ciphertext at rest -
                    # decrypt them so the plaintext stays masked in the logs too.
                    if _dbk == 'purelymail_app_password' and str(_dbv).startswith('enc:'):
                        try:
                            _mk = CONFIG_STORE._get_master_key(_c)
                            _pt = CONFIG_STORE._decrypt_secret(
                                str(_dbv), _mk, aad=PURELYMAIL_PWD_AAD)
                            if _pt:
                                vals.add(_pt)
                        except Exception:
                            pass
    except Exception:
        pass
    finally:
        if _c is not None:
            try:
                _c.close()
            except Exception:
                pass
    pool = set(vals)
    for v in vals:
        _enc = urllib.parse.quote(v, safe='')
        if _enc != v:
            pool.add(_enc)
    return sorted(pool, key=len, reverse=True)


_ENV_SECRET_VALUES = _build_env_secret_values()


def _refresh_env_secret_values():
    """Rebuild _ENV_SECRET_VALUES from current os.environ.
    
    Call this after any DB override that modifies env variables so that
    newly injected secrets are immediately masked in logs.
    """
    global _ENV_SECRET_VALUES
    _ENV_SECRET_VALUES = _build_env_secret_values()


def _mask_log_secrets(text):
    """Strict masking: sensitive parameters in URLs/traces + env values."""
    if text is None:
        return text
    t = text if isinstance(text, str) else str(text)
    if not t:
        return t
    t = re.sub(r'(?i)\bsignkey=[^&\s"\']+', 'signkey=***', t)
    t = re.sub(r'(?i)\bapi_token=[^&\s"\']+', 'api_token=***', t)
    t = re.sub(r'(?i)\bapikey=[^&\s"\']+', 'apikey=***', t)
    t = re.sub(r'(?i)\bapi_key=[^&\s"\']+', 'api_key=***', t)
    t = re.sub(r'(?i)\bpassword=[^&\s"\']+', 'password=***', t)
    t = re.sub(r'(?i)\bsecret=[^&\s"\']+', 'secret=***', t)
    if re.search(r'(?i)\bapi_token=', t):
        t = re.sub(r'(?i)(?<![A-Za-z0-9_])user_id=[^&\s"\']+', 'user_id=***', t)
    _atom_uid = os.environ.get('ATOM_USER_ID', '').strip()
    if _atom_uid:
        t = re.sub(r'(?i)(?<![A-Za-z0-9_])user_id=' + re.escape(_atom_uid) + r'(?=&|\s|"|\'|$)', 'user_id=***', t)
    t = re.sub(r'(?i)(?<![A-Za-z0-9_])token=[^&\s"\']+', 'token=***', t)
    t = re.sub(r'(?i)(?<![A-Za-z0-9_])key=[^&\s"\']+', 'key=***', t)
    t = re.sub(r'(?i)Authorization:\s*[^\r\n]+', 'Authorization: ***', t)
    t = re.sub(r'(?i)x-captain-auth:\s*[^\r\n]+', 'x-captain-auth: ***', t)
    t = re.sub(r'(?i)Bearer\s+[A-Za-z0-9._\-]+', 'Bearer ***', t)
    t = re.sub(r'(?i)\bsso-key\s+[A-Za-z0-9._:\-]+', 'sso-key ***', t)
    # Slack/Discord webhook tokens live in the PATH of the URL
    # (never as a query parameter) - dedicated masking, applied before any log output.
    t = re.sub(r'(?i)https?://hooks\.slack\.com/services/[^\s"\']+', 'https://hooks.slack.com/services/***', t)
    t = re.sub(r'(?i)https?://(?:discord\.com|discordapp\.com)/api/webhooks/[^\s"\']+', 'https://discord.com/api/webhooks/***', t)
    for _val in _ENV_SECRET_VALUES:
        if _val in t:
            t = t.replace(_val, '***')
    return t


_WZ_STATUS_RE = re.compile(r'"[A-Z]+ [^"]* HTTP/1\.[01]" (\d{3})')


def _classify_terminal_level(text, source):
    """Automatic classification: ERROR / WARN / CRON / HTTP / SUCCESS / INFO."""
    m = _WZ_STATUS_RE.search(text)
    if m:
        code = int(m.group(1))
        if code >= 500:
            return 'ERROR'
        if code >= 400:
            return 'WARN'
        return 'HTTP'
    if source == 'stderr' or 'Traceback (most recent call last)' in text:
        return 'ERROR'
    if re.search(r'\b\w*(Exception|Error):', text) or '[ERROR]' in text or '[FAIL]' in text:
        return 'ERROR'
    if '[WARN]' in text or re.search(r'(?<!\S)429(?!\S)', text):
        return 'WARN'
    if '[CRON' in text or 'APScheduler' in text:
        return 'CRON'
    if '[OK]' in text or '[PASS]' in text:
        return 'SUCCESS'
    return 'INFO'


_terminal_file_logger = logging.getLogger('crm_terminal')
_terminal_file_logger.setLevel(logging.INFO)
_terminal_file_logger.propagate = False
_terminal_rot_handler = logging.handlers.RotatingFileHandler(
    TERMINAL_LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf-8')
_terminal_rot_handler.setFormatter(logging.Formatter('%(message)s'))
_terminal_file_logger.addHandler(_terminal_rot_handler)


def _terminal_store_line(raw_line, source):
    """Stores a masked line in the in-memory buffer + the rotating file."""
    if getattr(_TERMINAL_IN_PROGRESS, 'active', False):
        return
    line = (raw_line or '').rstrip('\r\n')
    line = re.sub(r'\x1b\[[0-9;]*m', '', line)  # ANSI codes (console colors): useless in the web terminal
    if not line.strip():
        return
    # The terminal's own polling must not pollute the view.
    if re.match(r'^\S+ - \S+ \[[^\]]*\] "(GET|POST) /api/system/terminal-logs', line):
        return
    masked = _mask_log_secrets(line)
    level = _classify_terminal_level(line, source)
    now_mono = time.monotonic()
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    _TERMINAL_IN_PROGRESS.active = True
    try:
        with _TERMINAL_LOGS_LOCK:
            # Read / update / cleanup of _TERMINAL_LAST_SEEN UNDER the lock
            # (thread-safety: HTTP requests + schedulers write in parallel).
            last = _TERMINAL_LAST_SEEN.get(masked)
            if last is not None and (now_mono - last[0]) < 1.5:
                return  # dedupe (stderr + logger handler on the same line)
            if len(_TERMINAL_LAST_SEEN) > 64:
                _TERMINAL_LAST_SEEN.clear()
            _TERMINAL_LOG_SEQ[0] += 1
            seq = _TERMINAL_LOG_SEQ[0]
            APP_RUNTIME_LOGS.append({
                'id': seq,
                'ts': ts,
                'level': level,
                'source': source,
                'text': masked,
            })
            _TERMINAL_LAST_SEEN[masked] = (now_mono, seq)
            # Rotating file: timestamp + level preserved (assistant fallback).
            _terminal_file_logger.info('[%s] [%s] %s', ts, level, masked)
    except Exception:
        pass
    finally:
        _TERMINAL_IN_PROGRESS.active = False


class _TerminalLogTee(object):
    """Redirects stdout/stderr to the original stream AND the terminal buffer.
    Non destructive: the console / the crm_prod.log redirect stay intact."""

    def __init__(self, original, source):
        self._original = original
        self._source = source
        self._pending = ''

    def write(self, data):
        if data and not getattr(_TERMINAL_IN_PROGRESS, 'active', False):
            if isinstance(data, bytes):
                try:
                    data_str = data.decode('utf-8', 'replace')
                except Exception:
                    data_str = repr(data)
            else:
                data_str = data
            self._pending += data_str
            while '\n' in self._pending:
                line, self._pending = self._pending.split('\n', 1)
                _terminal_store_line(line, self._source)
        try:
            return self._original.write(data)
        except Exception:
            return len(data) if data else 0

    def flush(self):
        try:
            self._original.flush()
        except Exception:
            pass

    def isatty(self):
        try:
            return self._original.isatty()
        except Exception:
            return False

    def fileno(self):
        return self._original.fileno()

    def writable(self):
        return True


class _TerminalWerkzeugHandler(logging.Handler):
    """Handler dedicated to the werkzeug/apscheduler loggers: captures into the buffer
    AND re-emits on the original console stream (crm_prod_err.log unchanged)."""

    def emit(self, record):
        # Pre-bind so the console re-emit below can never see an unbound
        # name if record.getMessage() raises (behavior identical: the
        # guard skips the write, exactly like the old swallowed NameError).
        msg = None
        try:
            msg = record.getMessage()
            _terminal_store_line(msg, 'http')
        except Exception:
            pass
        try:
            if msg is not None and _TERMINAL_REAL_STDERR is not None:
                _TERMINAL_REAL_STDERR.write(msg + '\n')
                _TERMINAL_REAL_STDERR.flush()
        except Exception:
            pass


def _install_terminal_tee():
    """Non destructive wiring at startup (before any CRM print)."""
    for _name in ('stdout', 'stderr'):
        _orig = getattr(sys, _name, None)
        if _orig is not None and not isinstance(_orig, _TerminalLogTee):
            setattr(sys, _name, _TerminalLogTee(_orig, _name))
    for _lname in ('werkzeug', 'apscheduler'):
        _lg = logging.getLogger(_lname)
        for _h in list(_lg.handlers):
            _lg.removeHandler(_h)
        _lg.addHandler(_TerminalWerkzeugHandler())
        _lg.setLevel(logging.INFO)
        _lg.propagate = False


_install_terminal_tee()


def row_to_dict(row):
    return dict(row) if row else None

def _get_db_settings_map(conn=None):
    """Reads the settings persisted in the app_settings table of portfolio.db."""
    own = conn is None
    if own:
        conn = get_db()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT)")
        rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
        return {r['key']: r['value'] for r in rows if r['key']}
    except Exception:
        return {}
    finally:
        if own:
            conn.close()

def _get_sedo_campaign_id(conn=None):
    """Returns the investor's Sedo partner id from app_settings (portfolio.db) or .env (no hardcoded value)."""
    s_map = _get_db_settings_map(conn)
    return (
        (s_map.get('sedo_campaign_id') or '').strip()
        or (s_map.get('sedo_partner_id') or '').strip()
        or os.getenv('SEDO_CAMPAIGN_ID', '').strip()
        or os.getenv('SEDO_PARTNER_ID', '').strip()
    )

def _build_sedo_offer_url(domain_name, explicit_cid=None, conn=None, check_offer_endpoint=False):
    """Builds the Sedo offer URL, injecting campaignId only when configured by the investor."""
    clean_dom = urllib.parse.quote(str(domain_name or '').strip().lower(), safe='.-')
    cid = (str(explicit_cid).strip() if explicit_cid else '') or _get_sedo_campaign_id(conn)
    if check_offer_endpoint:
        base = f"https://sedo.com/checkdomainoffer.php?language=us&domain={clean_dom}"
    else:
        base = f"https://www.sedo.com/commerce/offer?domain={clean_dom}"
    if cid:
        return f"{base}&campaignId={urllib.parse.quote(cid, safe='')}"
    return base

def _get_financial_defaults(conn=None):
    """Returns the investor's financial thresholds from app_settings (portfolio.db) or .env."""
    s_map = _get_db_settings_map(conn)
    def _f(db_k, env_k, fallback):
        raw = s_map.get(db_k)
        if raw in (None, ''):
            raw = os.getenv(env_k, '').strip()
        try:
            return float(raw) if raw not in (None, '') else float(fallback)
        except (TypeError, ValueError):
            return float(fallback)
    defaults = {
        'sellerhubMinOfferUsd': _f('sellerhub_min_floor', 'SELLERHUB_MIN_OFFER_USD', 100.0),
        'defaultMinOfferUsd': _f('default_min_offer', 'DEFAULT_MIN_OFFER_USD', 100.0),
        'defaultFloorPriceUsd': _f('default_floor', 'DEFAULT_FLOOR_PRICE_USD', 500.0),
        'defaultBuyNowUsd': _f('default_bin', 'DEFAULT_BUY_NOW_USD', 1000.0),
        'defaultTargetPriceUsd': _f('default_target', 'DEFAULT_TARGET_PRICE_USD', 800.0),
        'defaultRenewalCostUsd': _f('default_renewal_cost', 'DEFAULT_RENEWAL_COST_USD', 12.0),
        'atomPremiumThresholdUsd': _f('atom_premium_threshold', 'ATOM_PREMIUM_THRESHOLD_USD', 5000.0),
    }
    # Canonical matrix guarantee (BATCH-1): Min Offer <= Floor <= Target <= Buy Now.
    # Stored/env defaults that violate it are clamped, never rejected.
    defaults['defaultTargetPriceUsd'] = min(defaults['defaultTargetPriceUsd'],
                                            defaults['defaultBuyNowUsd'])
    defaults['defaultFloorPriceUsd'] = min(defaults['defaultFloorPriceUsd'],
                                           defaults['defaultTargetPriceUsd'])
    defaults['defaultMinOfferUsd'] = min(defaults['defaultMinOfferUsd'],
                                         defaults['defaultFloorPriceUsd'])
    return defaults

# Notification cooldown: avoid spam (max 1 alert per key per 15 min)
_alert_last_sent = {}
_ALERT_THROTTLE_LOCK = threading.Lock()  # protects _alert_last_sent (multi-thread)

def _esc(s):
    """Escape text for Telegram HTML parse mode."""
    return (str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'))

def _tg_credentials():
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    return token, chat_id

def telegram_configured():
    token, chat_id = _tg_credentials()
    return bool(token and chat_id) and \
           token not in ("YOUR_TELEGRAM_BOT_TOKEN",) and \
           chat_id not in ("YOUR_TELEGRAM_CHAT_ID",)

def send_telegram(text, cooldown_key=None, cooldown_minutes=15, reply_markup=None):
    """
    Send a formatted message to the user's Telegram chat (with optional inline_keyboard). NEVER raises.
    Optional cooldown_key to deduplicate repeated alerts.
    """
    if not telegram_configured():
        print("[TELEGRAM] Not configured - alert not sent. (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)")
        return False
    token, chat_id = _tg_credentials()
    try:
        if cooldown_key:
            now = time.time()
            # Atomic read/write under lock (multi-thread)
            with _ALERT_THROTTLE_LOCK:
                if cooldown_key in _alert_last_sent and now - _alert_last_sent[cooldown_key] < cooldown_minutes * 60:
                    return False
                _alert_last_sent[cooldown_key] = now
        payload = {
            "chat_id": chat_id,
            "text": text[:4000],
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }
        if reply_markup and isinstance(reply_markup, dict):
            payload["reply_markup"] = reply_markup
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json=payload,
            timeout=15
        )
        data = resp.json()
        if not data.get("ok"):
            # Safety net: if Telegram rejects the HTML (unescaped <, > or &),
            # immediately resend as plain text (tags stripped) so no critical
            # alert is ever lost to a character issue.
            if resp.status_code == 400 and "parse" in str(data.get("description", "")).lower():
                fallback = dict(payload)
                fallback.pop("parse_mode", None)
                fallback["text"] = re.sub(r"</?[a-z]+[^>]*>", "", fallback["text"])
                resp = requests.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json=fallback,
                    timeout=15
                )
                data = resp.json()
            if not data.get("ok"):
                print(f"[TELEGRAM] API error: {data}")
                return False
        return True
    except Exception as e:
        print(f"[TELEGRAM] Send failed: {e}")
        return False

def send_error_alert(subject, details):
    """
    Send a TELEGRAM alert for an API/operational error. NEVER raises.
    Cooldown: one alert per subject per 15 minutes.
    """
    safe_subject = _mask_log_secrets(str(subject or ''))
    safe_details = _mask_log_secrets(str(details or ''))
    try:
        body = (f"API ERROR - CRM\n\n"
                f"<b>{_esc(safe_subject)}</b>\n\n"
                f"<code>{_esc(safe_details[:1200])}</code>\n\n"
                f"<i>{datetime.now().strftime('%d/%m/%Y %H:%M')}</i>")
        ok = send_telegram(body, cooldown_key=f"err:{safe_subject}")
        if not ok:
            print(f"[ALERT] Telegram unavailable - error not notified: {safe_subject}")
        # Multi-channel broadcast (Slack / Discord / Email) when enabled
        try:
            _alert_broadcast(f"API ERROR - CRM: {safe_subject[:90]}", safe_details[:1500])
        except Exception:
            pass
        return ok
    except Exception as e:
        print(f"[ALERT] Failed to send alert: {_mask_log_secrets(str(e))}")
        return False

def notify_dns_event(action_title, domain_name, steps, deep_link=None):
    """Telegram notification for a DNS state change (park / unpark / restore)."""
    try:
        icons = {"ok": "✅", "failed": "❌", "manual": "🟡", "skipped": "⚪", "warning": "🟠"}
        step_labels = {
            "restore_base_ns": "Base NS", "txt_verification": "TXT verification",
            "listing": "Listing", "parking_ns": "Parking NS",
            "listing_removed": "Listing removed", "txt_removed": "TXT removed",
            "repark_ns": "Re-parking NS"
        }
        lines = []
        for s in steps or []:
            lines.append(f"{icons.get(s.get('status'), 'ℹ️')} <b>{_esc(step_labels.get(s.get('step'), s.get('step')))}</b>\n    {_esc(str(s.get('detail', ''))[:160])}")
        body = (f"🔁 <b>{_esc(action_title)}</b>\n\n"
                f"<b>{_esc(domain_name)}</b>\n\n"
                + "\n".join(lines))
        if deep_link:
            body += f"\n\n<a href=\"{_esc(deep_link)}\">↗️ Open the registrar console</a>"
        body += f"\n\n<i>{datetime.now().strftime('%d/%m/%Y %H:%M')}</i>"
        return send_telegram(body, cooldown_key=f"dns:{domain_name}:{action_title}")
    except Exception as e:
        print(f"[ALERT] notify_dns_event failed: {e}")
        return False

def audit_dns(conn, domain_id, action_type, provider, details, status):
    """Log a DNS action to the audit trail. NEVER raises."""
    try:
        details_json = _mask_log_secrets(json.dumps(details, default=str))
        conn.execute("""
            INSERT INTO dns_audit_logs (domain_id, action_type, provider, details, status, timestamp)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (domain_id, action_type, provider, details_json, status, datetime.now().isoformat()))
        conn.commit()
    except Exception as e:
        print(f"[AUDIT] Failed to log {action_type}: {_mask_log_secrets(str(e))}")

# ============ EXPIRATION WATCHER (Telegram) ============

def _parse_expiry(s):
    """Parse an expiration_date stored in mixed formats (ISO, US MM/DD/YYYY, EU)."""
    if not s:
        return None
    s = str(s).strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d", "%m-%d-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None

def _expiry_tier(days):
    """Return the tightest tier reached for a domain: T1 < T7 < T14 < T30, or 'EXP' if expired."""
    if days < 0:
        return "EXP"
    if days <= 1:
        return "T1"
    if days <= 7:
        return "T7"
    if days <= 14:
        return "T14"
    if days <= 30:
        return "T30"
    return None

def _refresh_days_until_expiry(conn):
    """Recomputes days_until_expiry from expiration_date (the date is the source of
    truth; the days column was never recalculated = stale values). Idempotent.
    Local calendar-day diff (date to date, no J-1 UTC ambiguity); a malformed
    date (julianday NULL) is ignored so the column is never NULL-ed."""
    try:
        conn.execute(
            "UPDATE domains SET days_until_expiry = CAST(julianday(date(expiration_date)) - julianday(date('now', 'localtime')) AS INTEGER) "
            "WHERE expiration_date IS NOT NULL AND expiration_date != '' AND julianday(date(expiration_date)) IS NOT NULL"
        )
        conn.commit()
    except Exception as e:
        print(f"[EXPIRY] refresh days_until_expiry: {e}")

def check_domain_expirations():
    """
    Daily Telegram report of domains expiring soon (30/14/7/1 day tiers + expired).
    Each domain is notified once per tier per expiry date (dedup table expiry_alerts).
    """
    conn = None
    try:
        conn = get_db()
        cursor = conn.cursor()
        # 0a) Recompute the days remaining to expiration (days_until_expiry column)
        try:
            _refresh_days_until_expiry(conn)
        except Exception as e:
            print(f"[CRON ERROR] refresh days_until_expiry: {e}")
        # 0) Automatic cleanup of EXPIRED domains (Universal Delist Cascade + RDAP safety)
        try:
            cleanup_expired_domains(conn)
        except Exception as e:
            print(f"[CRON ERROR] cleanup_expired_domains: {e}")
        cursor.execute("""CREATE TABLE IF NOT EXISTS expiry_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            domain_id INTEGER NOT NULL,
            domain_name TEXT NOT NULL,
            expiry_date TEXT NOT NULL,
            tier TEXT NOT NULL,
            notified_at TEXT NOT NULL
        )""")
        cursor.execute("SELECT domain_name || '|' || expiry_date || '|' || tier AS k FROM expiry_alerts")
        already = {r[0] for r in cursor.fetchall()}

        cursor.execute('''
            SELECT id, domain_name, expiration_date, registrar
            FROM domains
            WHERE status != 'Vendu' AND expiration_date IS NOT NULL
        ''')
        rows = cursor.fetchall()

        today = date.today()
        buckets = {"EXP": [], "T1": [], "T7": [], "T14": [], "T30": []}
        for d in rows:
            exp = _parse_expiry(d['expiration_date'])
            if not exp:
                continue
            days = (exp - today).days
            tier = _expiry_tier(days)
            if not tier:
                continue
            key = f"{d['domain_name']}|{d['expiration_date']}|{tier}"
            if key in already:
                continue
            buckets[tier].append((d, exp, days))
            already.add(key)

        if not any(buckets.values()):
            return

        labels = [
            ("EXP", "EXPIRED"), ("T1", "<= 1 DAY"), ("T7", "<= 7 DAYS"),
            ("T14", "🟠 <= 14 DAYS"), ("T30", "🟡 <= 30 DAYS"),
        ]
        sections = []
        notified = []
        for tier_key, label in labels:
            if not buckets[tier_key]:
                continue
            lines = [f"<b>{_esc(label)}</b> ({len(buckets[tier_key])})"]
            for d, exp, days in sorted(buckets[tier_key], key=lambda x: x[1]):
                if days < 0:
                    when = f"expired on {exp.strftime('%Y-%m-%d')} ({-days} d)"
                elif days == 0:
                    when = "expires TODAY !"
                else:
                    when = f"expires on {exp.strftime('%Y-%m-%d')} ({days} d)"
                lines.append(f"• <b>{_esc(d['domain_name'])}</b> - {when} - {_esc(d['registrar'] or '?')}")
            sections.append("\n".join(lines))
            for d, exp, days in buckets[tier_key]:
                notified.append((d['id'], d['domain_name'], d['expiration_date'], tier_key))

        body = "⏰ <b>DOMAIN EXPIRATIONS</b>\n\n" + "\n\n".join(sections)
        body += f"\n\n<i>CRM Portfolio - {today.strftime('%d/%m/%Y')}</i>"
        ok = send_telegram(body, cooldown_key="expirations:daily", cooldown_minutes=23 * 60)

        if ok:
            for (dom_id, dom_name, exp_str, tier_key) in notified:
                cursor.execute("INSERT INTO expiry_alerts (domain_id, domain_name, expiry_date, tier, notified_at) VALUES (?, ?, ?, ?, ?)",
                               (dom_id, dom_name, exp_str, tier_key, datetime.now().isoformat()))
            conn.commit()
            print(f"[CRON] Expiration Telegram sent - {len(notified)} domain(s).")
    except Exception as e:
        print(f"[CRON ERROR] {e}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def cleanup_expired_domains(conn=None):
    """Lifecycle event 4: automatic cleanup of EXPIRED domains
    (expiration_date < today) with 2-level ANTI-FALSE-POSITIVE SAFETY:
      - UD domains: the UD API (original registrar) is the source of truth
        (during grace, the registry RDAP already shows the post-renewal date
        = false positive, cf. grace-case-a/grace-case-b 2026-11-22).
        UD API unavailable -> RDAP fallback.
      - other registrars: registry RDAP.
      - live expiration at the registrar >= today -> RENEWED: auto-heal of the
        date in portfolio.db, NO delisting.
      - dropped domain (RDAP 404 / UD API) OR live expiration < today -> confirmed expired:
        Universal Delist Cascade (5 marketplaces + UD + Purelymail) + portfolio.db purge
        + Telegram alert.
      - unreachable sources or ambiguous response -> do NOT touch (safety), domain flagged.
    Returns {'renewed': [...], 'purged': [...], 'unverified': [...]}."""
    own_conn = conn is None
    if own_conn:
        conn = get_db()
    today = date.today()
    today_iso = today.isoformat()
    renewed, purged, unverified = [], [], []
    try:
        cursor = conn.cursor()
        rows = cursor.execute(
            "SELECT id, domain_name, expiration_date, registrar FROM domains "
            "WHERE status != 'Vendu' AND expiration_date IS NOT NULL").fetchall()
        for d in rows:
            exp = _parse_expiry(d['expiration_date'])
            if not exp or exp >= today:
                continue
            name = (d['domain_name'] or '').strip().lower()
            # --- Source of truth for expiration (anti-false-positive) ---
            # (1) UD domains: the UD API (original registrar) is AUTHORITATIVE.
            #     During grace (0-45 d), the .com/.net registry RDAP already shows
            #     the post-renewal date (EPP extension) -> false "renewed"
            #     (grace-case-a.example / grace-case-b.example case of 2026-11-22: RDAP 2027-11-15
            #     vs UD API expiresAt 2026-11-15 + renewal.isEligible=True).
            # (2) Other registrars: registry RDAP (original behavior).
            ud_expired = False
            live_exp = None
            rdap = {'is_registered': None}
            if 'unstoppable' in (d['registrar'] or '').lower() and UD_MARKET.is_configured():
                try:
                    res = UD_MARKET._action("ud_domain_get", {"domains": [name]}, timeout=20)
                    items = res if isinstance(res, list) else (res.get("domains") or res.get("data") or [])
                    item = items[0] if items else None
                    ud_exp = str(((item or {}).get("lifecycle") or {}).get("expiresAt") or "")[:10] or None
                    if ud_exp:
                        if ud_exp < today_iso:
                            ud_expired = True
                        else:
                            live_exp = ud_exp  # active/renewed at UD
                    # no reliable UD answer -> RDAP fallback below
                except Exception as e:
                    print(f"[EXPIRED-AUTO] {name}: UD API unavailable ({str(e)[:80]}) -> RDAP fallback")
            if not ud_expired and not live_exp:
                try:
                    rdap = RegistrarManager.query_rdap_authority(name)
                except Exception:
                    rdap = {'is_registered': None}
                live_exp = ((rdap.get('expiration_date') or '')[:10] or None)
            if ud_expired:
                # Expiration CONFIRMED by the original registrar (UD): immediate cascade
                try:
                    _cascade_delist_everywhere(conn, d['id'], name, reason='expired_auto',
                                               delete_local_domain=True)
                    purged.append({'domain': name, 'expired_on': d['expiration_date']})
                except Exception as e:
                    print(f"[EXPIRED-AUTO] {name}: {e}")
                    unverified.append({'domain': name, 'reason': str(e)[:120]})
                continue
            if live_exp and live_exp >= today_iso:
                # Renewed: auto-heal of the date, no delisting
                cursor.execute("UPDATE domains SET expiration_date = ? WHERE id = ?",
                               (live_exp, d['id']))
                renewed.append({'domain': name, 'new_expiration': live_exp})
                continue
            reg = rdap.get('is_registered')
            if reg is False or (reg is True and live_exp and live_exp < today_iso):
                # Expiration confirmed (dropped OR expired at the registrar)
                try:
                    _cascade_delist_everywhere(conn, d['id'], name, reason='expired_auto',
                                               delete_local_domain=True)
                    purged.append({'domain': name, 'expired_on': d['expiration_date']})
                except Exception as e:
                    print(f"[EXPIRED-AUTO] {name}: {e}")
                    unverified.append({'domain': name, 'reason': str(e)[:120]})
            else:
                # RDAP unknown OR registered without a readable date: do NOT purge (safety)
                unverified.append({'domain': name, 'crm_date': d['expiration_date']})
        conn.commit()
    finally:
        if own_conn:
            conn.close()

    # --- Telegram alerts ---
    try:
        if purged:
            lines = "\n".join(f"• <b>{_esc(p['domain'])}</b> - expired on {p['expired_on'] or '?'}"
                              for p in purged)
            send_telegram(
                "💀 <b>EXPIRATION - AUTO-DELIST</b>\n" + lines +
                "\n\nThese domains were <b>automatically delisted</b> from the 5 marketplaces "
                "(Afternic, SellerHub, Atom, Sedo, Dynadot) + PurelyMail and removed from the "
                "active portfolio (portfolio.db purge).",
                cooldown_key='expired_auto_delist', cooldown_minutes=60)
        if renewed:
            lines = "\n".join(f"• <b>{_esc(p['domain'])}</b> - new date: {p['new_expiration']}"
                              for p in renewed)
            send_telegram(
                "✅ <b>EXPIRATIONS - RENEWED (auto-heal)</b>\n" + lines +
                "\n\nRDAP: domains still active at the registrar - CRM dates updated, "
                "<b>no delisting</b> performed.",
                cooldown_key='expired_renewed_heal', cooldown_minutes=60)
        if unverified:
            lines = "\n".join(f"• <b>{_esc(u['domain'])}</b> - {u.get('crm_date') or u.get('reason') or 'to verify'}"
                              for u in unverified)
            send_telegram(
                "⚠️ <b>EXPIRATIONS - MANUAL VERIFICATION REQUIRED</b>\n" + lines +
                "\n\nRDAP unreachable or ambiguous response: verify manually at the "
                "registrar before any purge. <i>No automatic action performed.</i>",
                cooldown_key='expired_unverified', cooldown_minutes=60)
    except Exception as e:
        print(f"[EXPIRED-AUTO] telegram: {e}")
    return {'renewed': renewed, 'purged': purged, 'unverified': unverified}


def _sales_poll_interval_minutes() -> int:
    """Returns configured sales polling interval in minutes (default 5, floor 2)."""
    raw = str(os.environ.get('SALES_POLL_INTERVAL_MINUTES', '5') or '').strip()
    if not raw:
        return 5
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        return 5
    return max(2, val)


def check_afternic_sales_daily():
    """High-frequency read-only check of Afternic sales -> Telegram (default every 5 min)."""
    try:
        if not AFTERNIC.is_configured():
            print("[CRON] Afternic sales check skipped: not_configured")
            return
        sales_raw = AFTERNIC.get_sales(days_back=8)
        conn = get_db()
        try:
            new = _process_afternic_sales(conn, sales_raw, via='sales poll')
        finally:
            conn.close()
        for s in new:
            px = f"${s['price']:,.0f}" if s['price'] is not None else 'price to confirm'
            line = f"- <b>{_esc(s['domain_name'])}</b> - {px} ({s['sale_type'] or 'type ?'})"
            if s['needs_auth']:
                line += "\n    EPP code required - Afternic > Sales"
            ck = f"afternic:sale:{s.get('transaction_id') or s.get('domain_name')}"
            send_telegram("<b>AFTERNIC SALE DETECTED</b>\n\n" + line,
                          cooldown_key=ck, cooldown_minutes=24 * 60)
        if new:
            print(f"[CRON] Afternic sales Telegram sent - {len(new)} sale(s).")
    except Exception as e:
        print(f"[CRON ERROR] afternic sales: {_mask_log_secrets(str(e))}")


def check_sellerhub_sales_daily():
    """High-frequency read-only check of SellerHub sales -> Telegram (default every 5 min)."""
    try:
        if not SELLERHUB.is_configured():
            print("[CRON] SellerHub sales check skipped: not_configured")
            return
        sales_raw = SELLERHUB.list_sold(days_back=8)
        conn = get_db()
        try:
            new = _process_sellerhub_sales(conn, sales_raw, via='sales poll')
        finally:
            conn.close()
        for s in new:
            px = f"${s['sale_price']:,.0f}" if s['sale_price'] is not None else 'price to confirm'
            line = f"- <b>{_esc(s['domain_name'])}</b> - {px} (source: {s['source'] or '?'})"
            if s['payout'] is not None:
                line += f" | declared net ${s['payout']:,.2f}"
            ck = f"sellerhub:sale:{s.get('sale_key') or s.get('domain_name')}"
            send_telegram("<b>SELLERHUB SALE DETECTED</b>\n\n" + line,
                          cooldown_key=ck, cooldown_minutes=24 * 60)
        if new:
            print(f"[CRON] SellerHub sales Telegram sent - {len(new)} sale(s).")
    except Exception as e:
        print(f"[CRON ERROR] sellerhub sales: {_mask_log_secrets(str(e))}")


def check_atom_sales_daily():
    """High-frequency read-only check of Atom sales -> Telegram (default every 5 min)."""
    try:
        if not ATOM.is_configured():
            print("[CRON] Atom sales check skipped: not_configured")
            return
        sales_raw = ATOM.get_sales()
        conn = get_db()
        try:
            new = _process_atom_sales(conn, sales_raw, via='sales poll')
        finally:
            conn.close()
        for s in new:
            px = f"${s['price']:,.0f}" if s['price'] else 'price to confirm'
            line = f"- <b>{_esc(s['domain_name'])}</b> - {px} ({s['sale_type'] or 'type ?'}, {s['sold_at'] or 'date ?'})"
            if s.get('net'):
                line += f" | declared net ${s['net']:,.2f}"
            ck = f"atom:sale:{s.get('sale_key') or s.get('domain_name')}"
            send_telegram("<b>ATOM SALE DETECTED</b>\n\n" + line,
                          cooldown_key=ck, cooldown_minutes=24 * 60)
        if new:
            print(f"[CRON] Atom sales Telegram sent - {len(new)} sale(s).")
    except Exception as e:
        print(f"[CRON ERROR] atom sales: {_mask_log_secrets(str(e))}")


def job_daily_truth_sync():
    """Daily truth sync: live NS vs portfolio.db (auto correction + audit trace)
    + PurelyMail DNS verification (MX/SPF/DKIM/DMARC) for every domain in the account.
    Keeps the "PM:" badges and the CRM NS lines aligned with reality, 24/7."""
    conn = None
    try:
        conn = get_db()
        cursor = conn.cursor()
        try:
            pm_cols = [r[1] for r in cursor.execute("PRAGMA table_info(purelymail_sync)").fetchall()]
            if pm_cols and "last_error" not in pm_cols:
                cursor.execute("ALTER TABLE purelymail_sync ADD COLUMN last_error TEXT DEFAULT ''")
        except Exception:
            pass
        test_mode = os.environ.get('CRM_TEST_MODE') == '1'
        def _truth_ns_matches(ns_set, suffixes):
            return any(
                h == s or h.endswith('.' + s)
                for h in (ns_set or ())
                for s in suffixes
            )

        def _truth_mp_active(dom_id, dom_name, dom_mkt_csv, mp_key):
            tokens = {m.strip().lower() for m in str(dom_mkt_csv or '').split(',') if m.strip()}
            if mp_key in tokens:
                return True
            disp_name = 'Afternic' if mp_key == 'afternic' else 'Sedo'
            try:
                ml_row = cursor.execute(
                    "SELECT 1 FROM marketplace_listings WHERE domain_id = ? AND marketplace = ? "
                    "AND listing_status IN ('Active', 'Pending') LIMIT 1",
                    (dom_id, disp_name),
                ).fetchone()
                if ml_row:
                    return True
            except Exception:
                pass
            if mp_key == 'afternic':
                try:
                    ar = cursor.execute(
                        "SELECT list_status FROM afternic_sync WHERE lower(domain_name) = ? LIMIT 1",
                        (dom_name,),
                    ).fetchone()
                    if ar and str(ar['list_status'] or '').strip().upper() in ('ACTIVE', 'PENDING_VERIFICATION', 'ON_HOLD'):
                        return True
                except Exception:
                    pass
            elif mp_key == 'sedo':
                try:
                    sr = cursor.execute(
                        "SELECT forsale FROM sedo_sync WHERE lower(domain_name) = ? LIMIT 1",
                        (dom_name,),
                    ).fetchone()
                    if sr and str(sr['forsale'] or '').strip().lower() in ('1', 'y', 'yes', 'true', 'active'):
                        return True
                except Exception:
                    pass
            return False

        rows = cursor.execute("SELECT * FROM domains WHERE status != 'Vendu'").fetchall()
        ns_fixed = 0
        ns_errors = 0
        commission_drifts = []
        for r in rows:
            d = row_to_dict(r)
            live_list = None
            try:
                adapter = RegistrarManager.get_adapter(d.get('registrar') or '')
                if adapter.is_configured():
                    info = adapter.get_domain_info(d['domain_name'])
                    if info.get('success'):
                        cand = [str(n).strip().lower() for n in (info.get('nameservers') or []) if str(n).strip()]
                        if 1 <= len(cand) <= 8 and all('.' in c and ' ' not in c for c in cand):
                            live_list = cand
            except Exception as e:
                ns_errors += 1
                print(f"[CRON TRUTH] NS error on {d.get('domain_name') or '?'} ({d.get('registrar') or '?'}): {str(e)[:200]}")
            if live_list:
                db_set = _norm_ns_set(d.get('current_nameservers'))
                live_set = _norm_ns_set(live_list)
                if db_set and db_set != live_set:
                    cursor.execute(
                        "UPDATE domains SET current_nameservers = ? WHERE id = ?",
                        (','.join(live_list), d['id']))
                    audit_dns(conn, d['id'], 'ns_drift_synced', 'registrar',
                              {'from': d.get('current_nameservers'), 'to': ','.join(live_list)}, 'success')
                    ns_fixed += 1
                    print(f"[CRON TRUTH] NS drift corrected: {d['domain_name']} -> {','.join(live_list)}")
                    dom_low = str(d.get('domain_name') or '').strip().lower()
                    if (_truth_ns_matches(db_set, ('afternic.com', 'dan.com'))
                            and not _truth_ns_matches(live_set, ('afternic.com', 'dan.com'))
                            and _truth_mp_active(d['id'], dom_low, d.get('marketplaces'), 'afternic')):
                        drift_line = (
                            f"- {dom_low}: left Afternic NS -> +10 pts commission drift "
                            "(15%->25% Basic / 20%->30% Boost)"
                        )
                        commission_drifts.append(drift_line)
                        audit_dns(
                            conn, d['id'], 'commission_drift_detected', 'registrar',
                            {'marketplace': 'afternic', 'delta_pts': 10,
                             'from': d.get('current_nameservers'), 'to': ','.join(live_list)},
                            'warning',
                        )
                    if (_truth_ns_matches(db_set, ('sedoparking.com',))
                            and not _truth_ns_matches(live_set, ('sedoparking.com',))
                            and _truth_mp_active(d['id'], dom_low, d.get('marketplaces'), 'sedo')):
                        drift_line = (
                            f"- {dom_low}: left Sedo NS -> +5 pts commission drift "
                            "(10%->15% Buy Now)"
                        )
                        commission_drifts.append(drift_line)
                        audit_dns(
                            conn, d['id'], 'commission_drift_detected', 'registrar',
                            {'marketplace': 'sedo', 'delta_pts': 5,
                             'from': d.get('current_nameservers'), 'to': ','.join(live_list)},
                            'warning',
                        )
            if not test_mode:
                time.sleep(0.4)
        conn.commit()

        pm_updated = 0
        if PURELYMAIL.is_configured():
            try:
                # PurelyMail dnsSummary is cached: force recheckDns + per-domain reread
                # (only the domains whose PM badge is relevant).
                pm_relevant = []
                for r in rows:
                    d = row_to_dict(r)
                    dom_l = (d.get('domain_name') or '').lower()
                    if not dom_l:
                        continue
                    pm_row = cursor.execute(
                        "SELECT catchall_enabled, last_error FROM purelymail_sync WHERE domain_name = ?",
                        (dom_l,),
                    ).fetchone()
                    ca_st = (d.get('catchall_status') or '').strip()
                    if ca_st not in ('', 'Disabled'):
                        pm_relevant.append(dom_l)
                    elif pm_row is not None and (
                        int(pm_row['catchall_enabled'] or 0) == 1
                        or not str(pm_row['last_error'] or '').strip()
                    ):
                        pm_relevant.append(dom_l)
                now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                # First the per-domain recheckDns pass (6s spacing), THEN a SINGLE
                # /listDomains call at the end of the pass: its dnsSummary reflects
                # the post-recheck state and replaces the old per-domain audit
                # (which re-downloaded the full PurelyMail domain list on every call).

                pm_failed = set()
                pm_unknown = set()
                for dom_l in pm_relevant:
                    try:
                        PURELYMAIL.recheck_domain_dns(dom_l)
                        if not test_mode:
                            time.sleep(6)
                    except Exception as e:
                        err_s = str(e)
                        err_low = err_s.lower()
                        if 'unknown domain' in err_low or 'domain not found' in err_low:
                            print(
                                f"[INFO] [TRUTH] PurelyMail: {dom_l} is not in PurelyMail "
                                "(synced catchall_enabled=0, last_error='Not in PurelyMail')"
                            )
                            cursor.execute("""
                                INSERT INTO purelymail_sync (
                                    domain_name, passes_mx, passes_spf, passes_dkim,
                                    passes_dmarc, catchall_enabled, last_error, last_synced_at
                                )
                                VALUES (?, 0, 0, 0, 0, 0, 'Not in PurelyMail', ?)
                                ON CONFLICT(domain_name) DO UPDATE SET
                                    passes_mx = 0,
                                    passes_spf = 0,
                                    passes_dkim = 0,
                                    passes_dmarc = 0,
                                    catchall_enabled = 0,
                                    last_error = 'Not in PurelyMail',
                                    last_synced_at = excluded.last_synced_at
                            """, (dom_l, now_str))
                            cursor.execute(
                                "UPDATE domains SET catchall_status = 'Disabled' "
                                "WHERE lower(domain_name) = ? AND COALESCE(catchall_status, '') NOT IN ('', 'Disabled')",
                                (dom_l,),
                            )
                            pm_unknown.add(dom_l)
                            pm_updated += 1
                        else:
                            print(f"[CRON TRUTH ERROR] recheck {dom_l}: {e}")
                            pm_failed.add(dom_l)
                if pm_relevant:
                    if any(dom_l not in pm_failed and dom_l not in pm_unknown for dom_l in pm_relevant):
                        pm_snapshot = {}
                        for d in PURELYMAIL.list_domains():
                            if isinstance(d, dict) and d.get('name'):
                                pm_snapshot[d['name']] = d
                        for dom_l in pm_relevant:
                            if dom_l in pm_failed or dom_l in pm_unknown:
                                continue
                            found = pm_snapshot.get(dom_l)
                            last_err_val = '' if found is not None else 'Not in PurelyMail'
                            cursor.execute("""
                                INSERT INTO purelymail_sync (
                                    domain_name, passes_mx, passes_spf, passes_dkim,
                                    passes_dmarc, catchall_enabled, last_error, last_synced_at
                                )
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                ON CONFLICT(domain_name) DO UPDATE SET
                                    passes_mx = excluded.passes_mx,
                                    passes_spf = excluded.passes_spf,
                                    passes_dkim = excluded.passes_dkim,
                                    passes_dmarc = excluded.passes_dmarc,
                                    catchall_enabled = excluded.catchall_enabled,
                                    last_error = excluded.last_error,
                                    last_synced_at = excluded.last_synced_at
                            """, (dom_l, int(bool(found and found.get('passes_mx'))),
                                  int(bool(found and found.get('passes_spf'))),
                                  int(bool(found and found.get('passes_dkim'))),
                                  int(bool(found and found.get('passes_dmarc'))),
                                  int(found is not None), last_err_val, now_str))
                            if found is None:
                                cursor.execute(
                                    "UPDATE domains SET catchall_status = 'Disabled' "
                                    "WHERE lower(domain_name) = ? AND COALESCE(catchall_status, '') NOT IN ('', 'Disabled')",
                                    (dom_l,),
                                )
                            pm_updated += 1
                    conn.commit()
            except Exception as e:
                print(f"[CRON TRUTH ERROR] purelymail: {e}")
        print(f"[CRON TRUTH] Truth sync done: {len(rows)} domains, NS corrected={ns_fixed}, "
              f"NS errors={ns_errors}, PM updated={pm_updated}")
        if ns_fixed:
            send_telegram(f"[TRUTH] {ns_fixed} domain(s): real NS differ from portfolio.db - "
                          f"auto correction applied (trace dns_audit_logs).",
                          cooldown_key='truth:ns', cooldown_minutes=23 * 60)
        if commission_drifts:
            send_telegram(
                "COMMISSION DRIFT DETECTED (+10 pts Afternic / +5 pts Sedo)\n\n"
                + "\n".join(commission_drifts),
                cooldown_key='truth:commission_drift',
                cooldown_minutes=23 * 60,
            )
    except Exception as e:
        print(f"[CRON TRUTH ERROR] {e}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# ============ WATCHLIST / LISTING MONITOR (Phase 4A: availability tracking) ============
# Engine: RDAP probes (rdap.org / verisign) of every domain in 'watching',
# Telegram alert (+ optional Slack webhook) on the transition to 'available'.
WATCHLIST_JOB_MAX_PER_RUN = 50
WATCHLIST_SYNC_MAX_PER_CALL = 50

def _watchlist_get_slack_webhook():
    """Slack webhook URL: UI override (app_settings) > env SLACK_WEBHOOK_URL."""
    try:
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = 'watchlist_slack_webhook_url'").fetchone()
        finally:
            conn.close()
        if row and (row['value'] or '').strip():
            return row['value'].strip()
    except Exception:
        pass
    return (os.getenv('SLACK_WEBHOOK_URL') or '').strip()

def _notify_slack_webhook(text):
    """Best-effort POST of a text alert to the Slack webhook. NEVER raises.
    Phase 8: the URL is resolved via _alert_channel_config (alert_slack_webhook_url
    > watchlist_slack_webhook_url > env SLACK_WEBHOOK_URL)."""
    url = _alert_channel_config()['slack_url']
    if not url or not url.lower().startswith('http'):
        return False
    key = 'slack:' + text[:60]
    now = time.time()
    # Cooldown check under lock (multi-thread)
    with _ALERT_THROTTLE_LOCK:
        if key in _alert_last_sent and now - _alert_last_sent[key] < 30 * 60:
            return False
    try:
        r = requests.post(url, json={'text': text[:3000]}, timeout=8)
        if r.status_code in (200, 204):
            with _ALERT_THROTTLE_LOCK:
                _alert_last_sent[key] = now
            return True
        print(f"[SLACK WARN] webhook HTTP {r.status_code}")
    except Exception as e:
        print("[SLACK WARN] " + _mask_log_secrets(str(e)[:200]))
    return False

# ---------------------------------------------------------------------------
# Phase 8: multi-channel alerts (Slack / Discord / SMTP Email via PurelyMail)
# ---------------------------------------------------------------------------


def _alert_channel_config():
    """Reads the alert channel config (app_settings). The Slack channel falls back
    to the watchlist webhook, then the env SLACK_WEBHOOK_URL (backward compat)."""
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT key, value FROM app_settings WHERE key IN "
            "('alert_slack_webhook_url','alert_discord_webhook_url','alert_email_enabled','alert_email_to','alert_email_from')"
        ).fetchall()
        vals = {r['key']: (r['value'] or '').strip() for r in rows}
    finally:
        conn.close()
    slack_url = vals.get('alert_slack_webhook_url') or _watchlist_get_slack_webhook()
    return {
        'slack_url': slack_url,
        'discord_url': vals.get('alert_discord_webhook_url', ''),
        'email_enabled': vals.get('alert_email_enabled', '0') == '1',
        'email_to': vals.get('alert_email_to', ''),
        'email_from': vals.get('alert_email_from', ''),
    }


def _notify_discord_webhook(text):
    """Best-effort POST of a text alert to a Discord webhook. NEVER raises."""
    cfg = _alert_channel_config()
    url = cfg['discord_url']
    if not url or not url.lower().startswith('http'):
        return False
    key = 'discord:' + text[:60]
    now = time.time()
    # Cooldown check under lock (multi-thread)
    with _ALERT_THROTTLE_LOCK:
        if key in _alert_last_sent and now - _alert_last_sent[key] < 30 * 60:
            return False
    try:
        r = requests.post(url, json={'username': 'DomainHub', 'content': text[:2000]}, timeout=8)
        if r.status_code in (200, 204):
            with _ALERT_THROTTLE_LOCK:
                _alert_last_sent[key] = now
            return True
        print(f"[DISCORD WARN] webhook HTTP {r.status_code}")
    except Exception as e:
        print("[DISCORD WARN] " + _mask_log_secrets(str(e)[:200]))
    return False


def _notify_alert_email(subject, body_text):
    """Alert email via the PurelyMail SMTP infrastructure (portfolio alias).
    NEVER raises. Returns True/False."""
    cfg = _alert_channel_config()
    if not cfg['email_enabled'] or not cfg['email_to'] or not cfg['email_from']:
        return False
    try:
        conn = get_db()
        try:
            inbox_user, app_pwd = _resolve_purelymail_inbox_credentials(conn, auto_create_app_password=False)
        finally:
            conn.close()
        if not inbox_user or not app_pwd:
            print('[ALERT-EMAIL] PurelyMail credentials missing - email not sent')
            return False
        res = PURELYMAIL.send_domain_email(
            username=inbox_user, password=app_pwd,
            from_email=cfg['email_from'], to_email=cfg['email_to'],
            subject=subject[:180], body_text=body_text[:9000],
            sender_display_name='DomainHub CRM')
        return bool(res and res.get('success'))
    except Exception as e:
        print('[ALERT-EMAIL] ' + _mask_log_secrets(str(e)[:200]))
    return False


def _alert_broadcast(title, text):
    """Broadcasts an alert on every enabled channel (Slack/Discord/Email).
    NEVER raises. Returns {'slack': bool, 'discord': bool, 'email': bool}."""
    results = {'slack': False, 'discord': False, 'email': False}
    try:
        results['slack'] = _notify_slack_webhook(f'*{title}*\n{text}'[:3000])
        results['discord'] = _notify_discord_webhook(f'{title}\n{text}'[:2000])
        results['email'] = _notify_alert_email(title, text)
    except Exception as e:
        print(f'[ALERT BROADCAST] {e}')
    return results


# ---------------------------------------------------------------------------
# Phase 8: portfolio snapshots + weekly report
# ---------------------------------------------------------------------------

SNAPSHOT_KPI_FIELDS = ('total_domains', 'active_domains', 'sold_domains', 'total_invested',
                       'buy_now_total', 'annual_renewal_runrate', 'sales_revenue_total',
                       'avg_sale_price', 'sell_through_rate_pct', 'health_score_pct')


def _collect_snapshot_kpis(cursor):
    """Compact portfolio KPIs (dedicated queries, independent of /api/analytics)."""
    total = int(cursor.execute("SELECT COUNT(*) FROM domains").fetchone()[0] or 0)
    active = int(cursor.execute("SELECT COUNT(*) FROM domains WHERE status != 'Vendu'").fetchone()[0] or 0)
    sold = int(cursor.execute("SELECT COUNT(*) FROM domains WHERE status = 'Vendu'").fetchone()[0] or 0)
    invested = float(cursor.execute("SELECT COALESCE(SUM(purchase_cost), 0) FROM domains").fetchone()[0] or 0)
    buy_now = float(cursor.execute("SELECT COALESCE(SUM(buy_now_price), 0) FROM domains WHERE buy_now_price > 0").fetchone()[0] or 0)
    renewals = float(cursor.execute("SELECT COALESCE(SUM(renewal_cost), 0) FROM domains WHERE status != 'Vendu'").fetchone()[0] or 0)
    srow = cursor.execute("SELECT COALESCE(SUM(sale_price), 0), COUNT(*) FROM domain_sales").fetchone()
    revenue = float(srow[0] or 0)
    n_sales = int(srow[1] or 0)
    avg_sale = (revenue / n_sales) if n_sales else 0.0
    sell_through = round(100.0 * n_sales / total, 2) if total else 0.0
    priced = int(cursor.execute("SELECT COUNT(*) FROM domains WHERE status != 'Vendu' AND buy_now_price > 0").fetchone()[0] or 0)
    health = round(100.0 * priced / active, 2) if active else 0.0
    tld_counts = {}
    for r in cursor.execute("SELECT tld, COUNT(*) c FROM domains WHERE status != 'Vendu' AND tld IS NOT NULL AND tld != '' GROUP BY tld ORDER BY c DESC"):
        tld_counts[str(r['tld']).lower()] = int(r['c'])
    cat_counts = {}
    for r in cursor.execute("SELECT category, COUNT(*) c FROM domains WHERE status != 'Vendu' AND category IS NOT NULL AND category != '' GROUP BY category ORDER BY c DESC"):
        cat_counts[str(r['category'])] = int(r['c'])
    mp_counts = {}
    for mp in ('afternic', 'spaceship', 'atom', 'sedo', 'dynadot'):
        n = int(cursor.execute(
            "SELECT COUNT(*) FROM domains WHERE status != 'Vendu' AND (',' || COALESCE(marketplaces, '') || ',') LIKE ?",
            ('%' + mp + '%',)).fetchone()[0] or 0)
        mp_counts[mp] = n
    return {
        'total_domains': total, 'active_domains': active, 'sold_domains': sold,
        'total_invested': round(invested, 2), 'buy_now_total': round(buy_now, 2),
        'annual_renewal_runrate': round(renewals, 2), 'sales_revenue_total': round(revenue, 2),
        'avg_sale_price': round(avg_sale, 2), 'sell_through_rate_pct': sell_through,
        'health_score_pct': health, 'tld_counts': tld_counts,
        'category_counts': cat_counts, 'marketplace_counts': mp_counts,
    }


def take_portfolio_snapshot(snapshot_type='manual'):
    """Captures the portfolio state into portfolio_snapshots. Returns the row."""
    if snapshot_type not in ('daily', 'weekly', 'manual'):
        snapshot_type = 'manual'
    conn = get_db()
    try:
        cursor = conn.cursor()
        k = _collect_snapshot_kpis(cursor)
        now_iso = datetime.now().isoformat()
        payload = {f: k[f] for f in SNAPSHOT_KPI_FIELDS}
        payload['tld_counts'] = k['tld_counts']
        payload['category_counts'] = k['category_counts']
        payload['marketplace_counts'] = k['marketplace_counts']
        cursor.execute(
            "INSERT INTO portfolio_snapshots (snapshot_type, total_domains, active_domains, sold_domains,"
            " total_invested, buy_now_total, annual_renewal_runrate, sales_revenue_total, avg_sale_price,"
            " sell_through_rate_pct, health_score_pct, tld_counts_json, category_counts_json, mp_coverage_json,"
            " payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (snapshot_type, k['total_domains'], k['active_domains'], k['sold_domains'],
             k['total_invested'], k['buy_now_total'], k['annual_renewal_runrate'],
             k['sales_revenue_total'], k['avg_sale_price'], k['sell_through_rate_pct'],
             k['health_score_pct'], json.dumps(k['tld_counts']), json.dumps(k['category_counts']),
             json.dumps(k['marketplace_counts']), json.dumps(payload), now_iso))
        conn.commit()
        sid = cursor.lastrowid
    finally:
        conn.close()
    return {'id': sid, 'snapshot_type': snapshot_type, 'created_at': now_iso, 'kpis': payload}


def _build_weekly_report():
    """Composes the weekly report (plain multi-channel text) + KPIs + deltas."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        k = _collect_snapshot_kpis(cursor)
        cutoff = (datetime.now() - timedelta(days=7)).isoformat()
        rs = cursor.execute(
            "SELECT COALESCE(SUM(sale_price), 0), COALESCE(SUM(net_profit), 0), COUNT(*) "
            "FROM domain_sales WHERE sale_date >= ?", (cutoff,)).fetchone()
        sales7 = {'count': int(rs[2] or 0), 'revenue': float(rs[0] or 0), 'profit': float(rs[1] or 0)}
        sale_rows = cursor.execute(
            "SELECT COALESCE(d.domain_name, 'domain #' || s.domain_id), s.sale_price, s.marketplace, s.sale_date "
            "FROM domain_sales s LEFT JOIN domains d ON d.id = s.domain_id "
            "WHERE s.sale_date >= ? ORDER BY s.sale_date DESC LIMIT 15", (cutoff,)).fetchall()
        lr = cursor.execute(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN type = 'Offer' THEN 1 ELSE 0 END), 0) "
            "FROM leads WHERE created_at >= ?", (cutoff,)).fetchone()
        leads7 = {'count': int(lr[0] or 0), 'offers': int(lr[1] or 0)}
        exp_rows = cursor.execute(
            "SELECT domain_name, expiration_date FROM domains "
            "WHERE status != 'Vendu' AND expiration_date IS NOT NULL AND expiration_date != '' "
            "AND expiration_date >= date('now') AND expiration_date <= date('now', '+30 day') "
            "ORDER BY expiration_date LIMIT 15").fetchall()
        wl = int(cursor.execute(
            "SELECT COUNT(*) FROM domain_watchlist WHERE status = 'available' "
            "AND COALESCE(first_available_at, updated_at) >= ?", (cutoff,)).fetchone()[0] or 0)
        last2 = [dict(r) for r in cursor.execute("SELECT * FROM portfolio_snapshots ORDER BY id DESC LIMIT 2").fetchall()]
    finally:
        conn.close()

    deltas = {}
    if len(last2) >= 2:
        cur_s, prev_s = last2[0], last2[1]
        deltas = {f: round(float(cur_s.get(f) or 0) - float(prev_s.get(f) or 0), 2) for f in SNAPSHOT_KPI_FIELDS}

    def fmt(v):
        return f"${v:,.0f}"
    lines = []
    lines.append(f"📊 DOMAINHUB WEEKLY REPORT - {datetime.now().strftime('%d/%m/%Y')}")
    lines.append('PORTFOLIO')
    lines.append(f"  Domains: {k['total_domains']} ({k['active_domains']} active / {k['sold_domains']} sold)")
    lines.append(f"  Invested: {fmt(k['total_invested'])} | Total ask: {fmt(k['buy_now_total'])}")
    lines.append(f"  Renewals annual run-rate: {fmt(k['annual_renewal_runrate'])}")
    lines.append(f"  Health score : {k['health_score_pct']}% | Sell-through : {k['sell_through_rate_pct']}%")
    if deltas:
        d_active = deltas.get('active_domains', 0)
        d_revenue = deltas.get('sales_revenue_total', 0)
        lines.append(f"  Deltas vs previous snapshot: active domains {d_active:+.0f} | cumulative revenue {d_revenue:+,.0f} $")
    lines.append('SALES (7 days)')
    lines.append(f"  {sales7['count']} sale(s) - {fmt(sales7['revenue'])} (net {fmt(sales7['profit'])})")
    for r in sale_rows:
        lines.append(f"  • {r[0]} - {fmt(r[1])} ({r[2] or 'direct'})")
    lines.append('LEADS (7 days)')
    lines.append(f"  {leads7['count']} new lead(s), {leads7['offers']} offer(s) among them")
    lines.append('EXPIRATIONS (30 days)')
    if exp_rows:
        for r in exp_rows:
            lines.append(f"  • {r[0]} - {r[1]}")
    else:
        lines.append('  no expiration within 30 days')
    lines.append('WATCHLIST')
    lines.append(f"  {wl} domain(s) became available (7 days)")
    if k['tld_counts']:
        top = ' | '.join(f"{t} x{c}" for t, c in list(k['tld_counts'].items())[:5])
        lines.append('TOP TLD : ' + top)
    return {
        'text': '\n'.join(lines),
        'kpis': {f: k[f] for f in SNAPSHOT_KPI_FIELDS},
        'sales_7d': sales7,
        'leads_7d': leads7,
        'expiring_30d': [{'domain_name': r[0], 'expiration_date': r[1]} for r in exp_rows],
        'watchlist_available_7d': wl,
        'deltas': deltas,
    }


def job_portfolio_snapshot_daily():
    """Daily cron 00:30 UTC: snapshot of the portfolio state."""
    try:
        take_portfolio_snapshot('daily')
        print('[SNAPSHOT] daily portfolio snapshot recorded')
    except Exception as e:
        print(f'[SNAPSHOT ERROR] {e}')
        send_error_alert('Daily portfolio snapshot', str(e)[:300])


def job_weekly_portfolio_report():
    """Monday cron 08:00 UTC: multi-channel weekly report + 'weekly' snapshot."""
    try:
        report = _build_weekly_report()
        _alert_broadcast('DomainHub Weekly Report', report['text'])
        take_portfolio_snapshot('weekly')
        print('[WEEKLY REPORT] weekly report broadcast + snapshot recorded')
    except Exception as e:
        print(f'[WEEKLY REPORT ERROR] {e}')
        send_error_alert('Weekly portfolio report', str(e)[:300])


def _watchlist_probe_domain(domain_name):
    """RDAP probe of a target domain: 'available' / 'active' / 'error' (best-effort)."""
    try:
        res = RegistrarManager.query_rdap_authority(domain_name)
        if isinstance(res, dict) and res.get('is_registered') is True:
            exp = res.get('expiration_date') or ''
            return {'result': 'active',
                    'detail': ('TAKEN (exp ' + str(exp) + ')' if exp else 'TAKEN')}
        if isinstance(res, dict) and res.get('is_registered') is False:
            return {'result': 'available', 'detail': 'RDAP 404 - domain not registered'}
        return {'result': 'error', 'detail': 'RDAP inconclusive'}
    except Exception as e:
        return {'result': 'error', 'detail': str(e)[:120]}

def _watchlist_alert_available(domain_name, budget, reason):
    msg = ('[WATCHLIST] AVAILABLE NOW: ' + domain_name
           + ((' (budget ' + str(budget) + ' USD)') if budget else '')
           + ((' - ' + reason) if reason else ''))
    send_telegram(msg, cooldown_key='watchlist:' + domain_name, cooldown_minutes=60 * 24 * 7)
    _notify_slack_webhook(msg)

def check_watchlist_availability():
    """APScheduler job (every 6h): RDAP probe of domains in 'watching'."""
    try:
        conn = get_db()
    except Exception:
        return
    try:
        cursor = conn.cursor()
        rows = cursor.execute(
            "SELECT id, domain_name, target_budget, reason, last_check_result "
            "FROM domain_watchlist WHERE status = 'watching' "
            "ORDER BY updated_at ASC LIMIT ?", (WATCHLIST_JOB_MAX_PER_RUN,)).fetchall()
        now_iso = datetime.now().isoformat()
        new_available = 0
        for r in rows:
            probe = _watchlist_probe_domain(r['domain_name'])
            res = probe['result']
            try:
                cursor.execute(
                    "UPDATE domain_watchlist SET last_checked_at = ?, last_check_result = ?, "
                    "updated_at = ? WHERE id = ?", (now_iso, res, now_iso, r['id']))
                if res == 'available' and r['last_check_result'] != 'available':
                    cursor.execute(
                        "UPDATE domain_watchlist SET status = 'available', "
                        "first_available_at = ? WHERE id = ?", (now_iso, r['id']))
                    new_available += 1
                    _watchlist_alert_available(r['domain_name'], r['target_budget'], r['reason'])
                conn.commit()
            except Exception as e:
                print(f"[WATCHLIST ERROR] {r['domain_name']}: {e}")
        if new_available:
            print(f"[WATCHLIST] {new_available} newly available domain(s) detected")
    except Exception as e:
        print(f"[WATCHLIST ERROR] {e}")
    finally:
        conn.close()


# Side-effect-free import (isolated tests) - CRM_NO_BOOT=1 disables the
# heavy boot at import time (scheduler, schema, auth, DB overrides). By default
# (flag absent), the behavior is strictly identical to before.
CRM_NO_BOOT = os.environ.get("CRM_NO_BOOT", "").strip().lower() in ("1", "true", "yes", "on")

# In-flight writer counters used by
# the restore quiesce protocol (deterministic drains, see run_db_restore).
# Defined HERE (not in the restore section below) because the scheduler block
# wraps its cron functions at IMPORT time, before the restore section exists.
_INFLIGHT_MUTATIONS = {'n': 0, 'lock': threading.Lock()}
_INFLIGHT_CRONS = {'n': 0, 'lock': threading.Lock()}


def _inflight_mutations():
    with _INFLIGHT_MUTATIONS['lock']:
        return _INFLIGHT_MUTATIONS['n']


def _inflight_crons():
    with _INFLIGHT_CRONS['lock']:
        return _INFLIGHT_CRONS['n']


def _cron_guard(fn):
    """Wrap a scheduler job so its in-flight executions are counted. The
    restore quiesce waits for _INFLIGHT_CRONS == 0 after scheduler.pause()
    (pause only prevents NEW triggers; an execution already running must be
    allowed to finish). Job identity (__name__/__qualname__/__module__) is
    preserved so APScheduler's id generation is unchanged."""
    def _wrapped(*args, **kwargs):
        with _INFLIGHT_CRONS['lock']:
            _INFLIGHT_CRONS['n'] += 1
        try:
            return fn(*args, **kwargs)
        finally:
            with _INFLIGHT_CRONS['lock']:
                _INFLIGHT_CRONS['n'] = max(0, _INFLIGHT_CRONS['n'] - 1)
    _wrapped.__name__ = getattr(fn, '__name__', str(fn))
    _wrapped.__qualname__ = getattr(fn, '__qualname__', _wrapped.__name__)
    _wrapped.__module__ = getattr(fn, '__module__', __name__)
    return _wrapped


def _restore_drain_s(env_name, default_s, max_s=None):
    """Bounded-drain deadline from the environment (clamped, safe default)."""
    try:
        v = float(os.environ.get(env_name, str(default_s)))
        v = max(0.0, v)
        if max_s is not None:
            v = min(v, max_s)
        return v
    except (TypeError, ValueError):
        return default_s


def _wait_counter_zero(counter, deadline_s, label):
    """Bounded drain: wait until the counter is 0, else raise RestoreError
    (the restore is ABORTED - never proceed with writers in flight)."""
    import services.db_restore as _db_restore_mod
    deadline = time.time() + deadline_s
    while True:
        with counter['lock']:
            n = counter['n']
        if n == 0:
            return
        if time.time() >= deadline:
            raise _db_restore_mod.RestoreError(
                'drain_timeout',
                '%s still in flight after %ds (%d remaining); the restore '
                'was NOT performed. Try again in a moment.'
                % (label, int(deadline_s), n), 409)
        time.sleep(0.1)


def _wait_active_jobs_zero(deadline_s):
    """Bounded drain of the background job pool (with identifiers)."""
    import services.db_restore as _db_restore_mod
    deadline = time.time() + deadline_s
    while True:
        active = _active_jobs_snapshot()
        if not active:
            return
        if time.time() >= deadline:
            ids = ', '.join(j['id'] for j in active[:5])
            raise _db_restore_mod.RestoreError(
                'job_drain_timeout',
                'Operation(s) still running after %ds: %s. The restore was '
                'NOT performed - wait for them to finish and retry.'
                % (int(deadline_s), ids), 409)
        time.sleep(0.2)


def _register_sales_poll_jobs(sched):
    """Registers high-frequency interval sales polling jobs with existing job IDs."""
    interval_min = _sales_poll_interval_minutes()
    sched.add_job(
        func=_cron_guard(check_afternic_sales_daily),
        id='check_afternic_sales_daily',
        trigger="interval", minutes=interval_min, timezone=pytz.UTC,
        max_instances=1, coalesce=True, replace_existing=True,
    )
    sched.add_job(
        func=_cron_guard(check_sellerhub_sales_daily),
        id='check_sellerhub_sales_daily',
        trigger="interval", minutes=interval_min, timezone=pytz.UTC,
        max_instances=1, coalesce=True, replace_existing=True,
    )
    sched.add_job(
        func=_cron_guard(check_atom_sales_daily),
        id='check_atom_sales_daily',
        trigger="interval", minutes=interval_min, timezone=pytz.UTC,
        max_instances=1, coalesce=True, replace_existing=True,
    )
    return interval_min


# Start Scheduler (Only run in main process)
if (not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true") and not CRM_NO_BOOT:
    # Explicitly set UTC timezone to suppress Windows tzlocal warnings
    scheduler = BackgroundScheduler(timezone=pytz.UTC)
    # HARDENING: every cron is wrapped with _cron_guard so the restore
    # quiesce can drain in-flight executions deterministically.
    scheduler.add_job(func=_cron_guard(check_domain_expirations), trigger="cron", hour=7, minute=0, timezone=pytz.UTC, max_instances=1, coalesce=True)
    _register_sales_poll_jobs(scheduler)
    scheduler.add_job(func=_cron_guard(job_daily_truth_sync), trigger="cron", hour=9, minute=30, timezone=pytz.UTC, max_instances=1, coalesce=True)
    # Phase 4A: watchlist / listing monitor (RDAP probe every 6h)
    scheduler.add_job(func=_cron_guard(check_watchlist_availability), trigger="interval", hours=6,
                      max_instances=1, coalesce=True)
    # Phase 8: daily portfolio snapshot + multi-channel weekly report
    scheduler.add_job(func=_cron_guard(job_portfolio_snapshot_daily), trigger="cron", hour=0, minute=30,
                      timezone=pytz.UTC, max_instances=1, coalesce=True)
    scheduler.add_job(func=_cron_guard(job_weekly_portfolio_report), trigger="cron", day_of_week="mon",
                      hour=8, minute=0, timezone=pytz.UTC, max_instances=1, coalesce=True)
    scheduler.start()
    # First run shortly after boot so the user gets an immediate overview
    scheduler.add_job(func=_cron_guard(check_domain_expirations), trigger="date",
                      run_date=datetime.now() + timedelta(seconds=20))
    # CON-F1/F2/F3: drain the post-sale delisting outbox shortly after boot
    # (a crash between the sale commit and the external delist self-heals).
    # NB: the worker is defined further down in this module - the lambda defers
    # the name resolution to job-execution time (module fully loaded by then).
    scheduler.add_job(func=_cron_guard(lambda: process_pending_delistings()),
                      trigger="date", id='boot_pending_delistings',
                      run_date=datetime.now() + timedelta(seconds=35))
    scheduler.add_job(func=_cron_guard(lambda: process_pending_delistings()),
                      trigger="interval", minutes=30, id='periodic_pending_delistings',
                      max_instances=1, coalesce=True)


# ============ DNS MANAGER ============

# DNS Presets - parking & marketplace NS for each registrar.
# LIVE VERIFIED 2026-11-10: only the NS below are real authoritative nameservers
# serving a parking/sales page on any delegated domain (wildcard answer + open port 53).
#   - afternic: OFFICIAL (Afternic/GoDaddy docs: "update your Nameservers to
#     NS1.AFTERNIC.COM and NS2.AFTERNIC.COM"), 15% Basic / 20% Boost commission instead of 25% Basic / 30% Boost.
#   - sedo: official sedoparking.com parking.
# Removed (verified DEAD/useless): dns1/dns2.afternic.com (do not resolve),
# ns1/ns2.atom.com (port 53 closed), ns1/ns2.dynadot.com (subdomain of the site,
# GitHub Pages IP) - Atom and Dynadot have no public parking NS, their presence
# goes through the 301 / records ('keep' flow).

DNS_PRESETS = {
    "afternic": {
        "name": "Afternic (GoDaddy) - NS Lander (15% Basic / 20% Boost, Catch-All OFF)",
        "nameservers": ["ns1.afternic.com", "ns2.afternic.com"],
        "color": "#d97706",
        "marketplace": "afternic"
    },
    "atom": {
        "name": "Atom - NS Lander (Required for Atom Premium, Catch-All OFF)",
        "nameservers": ["ns1.atom.com", "ns2.atom.com"],
        "color": "#7c3aed",
        "marketplace": "atom"
    },
    "sedo": {
        "name": "Sedo Parking - NS Lander (10% commission, Catch-All OFF)",
        "nameservers": ["ns1.sedoparking.com", "ns2.sedoparking.com"],
        "color": "#4f46e5",
        "marketplace": "sedo"
    },
    "spaceship": {
        "name": "Spaceship SellerHub - NS Lander (launch1/2.spaceship.net, Catch-All OFF on external registrars)",
        "nameservers": ["launch1.spaceship.net", "launch2.spaceship.net"],
        "color": "#059669",
        "marketplace": "spaceship"
    },
}

# Marketplace preset NS - used for parking detection (all known variants)
MARKETPLACE_PRESETS = {
    "afternic": ["dns1.afternic.com", "dns2.afternic.com", "ns1.afternic.com", "ns2.afternic.com", "ns1.dan.com", "ns2.dan.com"],
    "sedo": ["ns1.sedoparking.com", "ns2.sedoparking.com", "ns1.sedo.com", "ns2.sedo.com"],
    "atom": ["ns1.atom.com", "ns2.atom.com", "ns1.squadhelp.com", "ns2.squadhelp.com"],
    "dynadot": ["ns1.dynadot.com", "ns2.dynadot.com"],
}

# Marketplaces listable in the UI (display names) - "spaceship" is listing-only (registrar console)
MARKETPLACE_KEYS = ["afternic", "sedo", "atom", "dynadot", "spaceship", "unstoppable"]
MARKETPLACE_DISPLAY = {
    "afternic": "Afternic", "sedo": "Sedo", "atom": "Atom",
    "dynadot": "Dynadot", "spaceship": "Spaceship",
    # "unstoppable" = UD marketplace (native listing via ud_listing_create OR
    # external without transfer via verification TXT - listing_only flow).
    "unstoppable": "Unstoppable"
}

# Helper to check if NS list matches a marketplace
def _ns_matches_marketplace(ns_list, mp_name):
    """Check if any NS in the list matches the marketplace's known NS values."""
    if not ns_list:
        return False
    known_ns = MARKETPLACE_PRESETS.get(mp_name, [])
    ns_set = set(ns.lower() for ns in ns_list)
    return bool(ns_set & set(n.lower() for n in known_ns))

def _marketplace_txt(mp_key):
    """Read a marketplace's TXT verification config from .env (fresh read per call)."""
    host = (os.getenv(f"{mp_key.upper()}_VERIFY_TXT_HOST") or "@").strip() or "@"
    value = (os.getenv(f"{mp_key.upper()}_VERIFY_TXT_VALUE") or "").strip()
    return {"host": host, "value": value} if value else None

def _parking_marketplace(ns_list):
    """Return the marketplace key if the whole NS set belongs to one parking preset, else ''."""
    ns_set = {ns.strip().lower() for ns in (ns_list or []) if ns and ns.strip()}
    if not ns_set:
        return ""
    for mp, known in MARKETPLACE_PRESETS.items():
        known_set = {n.lower() for n in known}
        if ns_set.issubset(known_set):
            return mp
    return ""


_PARKING_NS_SUFFIXES = (
    'afternic.com',
    'dan.com',
    'atom.com',
    'squadhelp.com',
    'sedoparking.com',
    'sedo.com',
    'abovedomains.com',
    'bodis.com',
    'parkingcrew.net',
)


def _canonical_registrar_key(label: str) -> str:
    low = str(label or '').strip().lower()
    for key in ('spaceship', 'unstoppable', 'namecheap', 'dynadot', 'porkbun', 'godaddy'):
        if key in low:
            return key
    return ''


def _is_parking_or_foreign_ns(ns_list, registrar_name='') -> tuple:
    """Detect marketplace/parking NS or a foreign registrar's NS (mismatch).

    Returns (needs_heal: bool, kind: str, source_label: str) where kind is
    'parking' or 'foreign_registrar_ns' or ''. Cloudflare NS are never treated
    as parking/foreign here (handled strictly by the Cloudflare 403 guard).
    """
    if isinstance(ns_list, str):
        hosts = [n.strip().lower().rstrip('.') for n in ns_list.split(',') if n and n.strip()]
    else:
        hosts = [str(n).strip().lower().rstrip('.') for n in (ns_list or []) if n and str(n).strip()]
    if not hosts or RegistrarManager.is_cloudflare_ns(hosts):
        return False, '', ''
    for h in hosts:
        for suf in _PARKING_NS_SUFFIXES:
            if h == suf or h.endswith('.' + suf):
                return True, 'parking', suf
    ns_prov = RegistrarManager.dns_provider_from_nameservers(','.join(hosts))
    if ns_prov == 'Atom':
        return True, 'parking', 'atom.com'
    reg_canon = _canonical_registrar_key(registrar_name)
    ns_canon = _canonical_registrar_key(ns_prov)
    if reg_canon and ns_canon and ns_canon != reg_canon:
        return True, 'foreign_registrar_ns', ns_prov
    return False, '', ''

def _ensure_schema(conn=None):
    """Ensures the idempotent existence of the 37 stable user tables of portfolio.db (+ sqlite_sequence) and all of their columns.
    (NB: dns_audit_logs_new is a transient migration table create -> insert -> drop -> rename,
    absent from the final schema, so not counted among the 37. The UI never
    hardcodes the count: see get_app_table_count(), P3-2.)

    HARDENING: accepts an explicit connection so the golden schema whitelist
    (services/db_restore.build_golden_schema) can run the EXACT same DDL on a
    pristine temp database. When conn is given it is used as-is and NOT
    closed by this function."""
    _caller_conn = conn
    if conn is None:
        conn = get_db()
    try:
        # WAL once at startup (persistent on the file): concurrent cron/exchanges
        # no longer wait on an in-flight HTTP write.
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS domains (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_name TEXT NOT NULL UNIQUE,
                tld TEXT NOT NULL,
                category TEXT DEFAULT 'Brandable',
                jev_decision TEXT DEFAULT 'REVIEW' CHECK(jev_decision IN ('RENEW', 'DROP', 'REVIEW', 'N/A')),
                jev_confidence REAL DEFAULT 0.5,
                renewal_cost REAL DEFAULT 13.0,
                buy_now_price REAL,
                floor_price REAL,
                min_offer REAL,
                target_price REAL,
                purchase_cost REAL DEFAULT 0.0,
                renewal_date TEXT,
                expiration_date TEXT,
                days_until_expiry INTEGER,
                length INTEGER,
                status TEXT DEFAULT 'Actif' CHECK(status IN ('Actif', 'Vendu', 'Expiré')),
                registrar TEXT,
                dns_provider TEXT,
                dns_configured INTEGER DEFAULT 0,
                landing_page_url TEXT DEFAULT '',
                notes TEXT DEFAULT '',
                api_synced INTEGER DEFAULT 0,
                current_nameservers TEXT DEFAULT '',
                auto_renew INTEGER DEFAULT 0,
                transfer_locked INTEGER DEFAULT 1,
                last_sync_date TEXT,
                api_provider TEXT,
                base_nameservers TEXT DEFAULT '',
                marketplaces TEXT DEFAULT '',
                domain_analysis TEXT DEFAULT '',
                tld_count INTEGER DEFAULT 0,
                catchall_status TEXT DEFAULT '',
                catchall_target TEXT DEFAULT '',
                sales_lander TEXT DEFAULT '',
                ns_locked INTEGER DEFAULT 0,
                records_unlocked INTEGER DEFAULT 0,
                display_name TEXT DEFAULT '',
                folder TEXT DEFAULT '',
                dnrater_bin_usd REAL,
                dnrater_estimated_at TEXT,
                dnrater_note TEXT
            )
        """)
        # Idempotent ALTER TABLE: add columns only if missing
        try:
            cursor = conn.execute("PRAGMA table_info(domains)")
            existing_cols = {r[1] for r in cursor.fetchall()}
            if 'display_name' not in existing_cols:
                conn.execute("ALTER TABLE domains ADD COLUMN display_name TEXT DEFAULT ''")
            if 'folder' not in existing_cols:
                conn.execute("ALTER TABLE domains ADD COLUMN folder TEXT DEFAULT ''")
            if 'dnrater_bin_usd' not in existing_cols:
                conn.execute("ALTER TABLE domains ADD COLUMN dnrater_bin_usd REAL")
            if 'dnrater_estimated_at' not in existing_cols:
                conn.execute("ALTER TABLE domains ADD COLUMN dnrater_estimated_at TEXT")
            if 'dnrater_note' not in existing_cols:
                conn.execute("ALTER TABLE domains ADD COLUMN dnrater_note TEXT")
        except Exception:
            pass
        conn.execute("""
            CREATE TABLE IF NOT EXISTS marketplace_listings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_id INTEGER NOT NULL,
                marketplace TEXT NOT NULL,
                listing_url TEXT,
                listing_price REAL,
                listing_status TEXT DEFAULT 'Active',
                listed_date TEXT
            )
        """)
        # Idempotent migration (non destructive): historical databases carried
        # a CHECK marketplace IN (5 values) - the scope is extended to 'Unstoppable'.
        _ml_sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='marketplace_listings'"
        ).fetchone()
        _ml_sql = (_ml_sql_row[0] or '') if _ml_sql_row else ''
        if 'CHECK' in _ml_sql.upper() and "'Unstoppable'" not in _ml_sql:
            try:
                conn.execute("ALTER TABLE marketplace_listings RENAME TO marketplace_listings_legacy")
                conn.execute("""
                    CREATE TABLE marketplace_listings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        domain_id INTEGER NOT NULL,
                        marketplace TEXT NOT NULL,
                        listing_url TEXT,
                        listing_price REAL,
                        listing_status TEXT DEFAULT 'Active',
                        listed_date TEXT
                    )
                """)
                conn.execute(
                    "INSERT INTO marketplace_listings "
                    "(id, domain_id, marketplace, listing_url, listing_price, listing_status, listed_date) "
                    "SELECT id, domain_id, marketplace, listing_url, listing_price, listing_status, listed_date "
                    "FROM marketplace_listings_legacy")
                conn.execute("DROP TABLE marketplace_listings_legacy")
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
        # Idempotent migration (non destructive): historical databases carried
        # a CHECK leads.source without 'unstoppable' (Unstoppable offers sync).
        # The CREATE above (lower in this schema) already includes 'unstoppable' for
        # fresh databases; this block only applies to existing databases.
        _ld_sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='leads'"
        ).fetchone()
        _ld_sql = (_ld_sql_row[0] or '') if _ld_sql_row else ''
        if _ld_sql_row and "'unstoppable'" not in _ld_sql:
            try:
                conn.execute("ALTER TABLE leads RENAME TO leads_legacy")
                conn.execute("""
                    CREATE TABLE leads (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        domain_name TEXT NOT NULL,
                        domain_id INTEGER,
                        source TEXT NOT NULL DEFAULT 'manual'
                            CHECK(source IN ('manual','purelymail','afternic','sellerhub','atom','sedo','lander','unstoppable','other')),
                        type TEXT DEFAULT 'Inquiry'
                            CHECK(type IN ('Inquiry','Offer','Renewal','Support','Spam','Other')),
                        buyer_name TEXT, buyer_email TEXT, buyer_phone TEXT, buyer_ip TEXT,
                        message TEXT,
                        status TEXT NOT NULL DEFAULT 'New'
                            CHECK(status IN ('New','Contacted','Negotiating','Countered','Accepted','Declined','Spam','Closed')),
                        offer_amount REAL, counter_offer_amount REAL,
                        external_id TEXT, sale_id INTEGER,
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                    )
                """)
                conn.execute(
                    "INSERT INTO leads "
                    "(id, domain_name, domain_id, source, type, buyer_name, buyer_email, buyer_phone, buyer_ip, "
                    " message, status, offer_amount, counter_offer_amount, external_id, sale_id, created_at, updated_at) "
                    "SELECT id, domain_name, domain_id, source, type, buyer_name, buyer_email, buyer_phone, buyer_ip, "
                    " message, status, offer_amount, counter_offer_amount, external_id, sale_id, created_at, updated_at "
                    "FROM leads_legacy")
                conn.execute("DROP TABLE leads_legacy")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_dom ON leads(domain_name)")
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
        conn.execute("""
            CREATE TABLE IF NOT EXISTS dns_presets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                category TEXT DEFAULT 'Marketplace',
                nameserver_1 TEXT NOT NULL,
                nameserver_2 TEXT NOT NULL,
                nameserver_3 TEXT,
                nameserver_4 TEXT,
                description TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS domain_sales (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_id INTEGER NOT NULL UNIQUE,
                sale_price REAL NOT NULL,
                sale_channel TEXT CHECK(sale_channel IN ('Inbound', 'Outbound')),
                marketplace TEXT,
                outbound_method TEXT,
                closing_method TEXT,
                sale_date TEXT NOT NULL,
                purchase_cost REAL DEFAULT 0.0,
                net_profit REAL DEFAULT 0.0,
                roi_percentage REAL DEFAULT 0.0,
                buyer_info TEXT,
                notes TEXT,
                FOREIGN KEY (domain_id) REFERENCES domains (id) ON DELETE CASCADE
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS expiry_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_id INTEGER NOT NULL,
                domain_name TEXT NOT NULL,
                expiry_date TEXT NOT NULL,
                tier TEXT NOT NULL,
                notified_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ai_domain_evaluations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_name TEXT NOT NULL,
                domain_id INTEGER,
                evaluation_type TEXT NOT NULL CHECK(evaluation_type IN ('acquisition', 'portfolio')),
                provider TEXT DEFAULT 'typesafe',
                model_requested TEXT NOT NULL,
                model_actual TEXT,
                recommendation TEXT NOT NULL,
                recommendation_confidence REAL,
                recommendation_probabilities TEXT,
                commercial_score REAL,
                score_confidence REAL,
                score_probabilities TEXT,
                brandability_probability REAL,
                input_tokens INTEGER,
                output_tokens INTEGER,
                state_snapshot TEXT,
                raw_response TEXT,
                status TEXT DEFAULT 'completed',
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_eval_domain_name ON ai_domain_evaluations(domain_name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_eval_created_at ON ai_domain_evaluations(created_at)")
        cols = [r[1] for r in conn.execute("PRAGMA table_info(domains)").fetchall()]
        if "base_nameservers" not in cols:
            conn.execute("ALTER TABLE domains ADD COLUMN base_nameservers TEXT DEFAULT ''")
        if "marketplaces" not in cols:
            conn.execute("ALTER TABLE domains ADD COLUMN marketplaces TEXT DEFAULT ''")
        if "domain_analysis" not in cols:
            conn.execute("ALTER TABLE domains ADD COLUMN domain_analysis TEXT DEFAULT ''")
        if "tld_count" not in cols:
            conn.execute("ALTER TABLE domains ADD COLUMN tld_count INTEGER DEFAULT 0")
        if "catchall_status" not in cols:
            conn.execute("ALTER TABLE domains ADD COLUMN catchall_status TEXT DEFAULT ''")
        if "catchall_target" not in cols:
            conn.execute("ALTER TABLE domains ADD COLUMN catchall_target TEXT DEFAULT ''")
        if "sales_lander" not in cols:
            conn.execute("ALTER TABLE domains ADD COLUMN sales_lander TEXT DEFAULT ''")
        if "ns_locked" not in cols:
            conn.execute("ALTER TABLE domains ADD COLUMN ns_locked INTEGER DEFAULT 0")
        if "records_unlocked" not in cols:
            conn.execute("ALTER TABLE domains ADD COLUMN records_unlocked INTEGER DEFAULT 0")
        # Cloudflare truth: a domain whose NS or provider is Cloudflare
        # cannot carry a marketplace sales_lander (the page is served by CF).
        # Idempotent cleanup of stale values (e.g. lander=spaceship after parking then CF switch).
        conn.execute(
            "UPDATE domains SET sales_lander = '' "
            "WHERE COALESCE(sales_lander, '') NOT IN ('', 'none') "
            "AND (lower(COALESCE(dns_provider, '')) = 'cloudflare' "
            "OR lower(COALESCE(current_nameservers, '')) LIKE '%.ns.cloudflare.com%')"
        )
        conn.commit()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS purelymail_sync (
                domain_name TEXT PRIMARY KEY,
                passes_mx INTEGER DEFAULT 0,
                passes_spf INTEGER DEFAULT 0,
                passes_dkim INTEGER DEFAULT 0,
                passes_dmarc INTEGER DEFAULT 0,
                catchall_enabled INTEGER DEFAULT 0,
                target_addresses TEXT DEFAULT '',
                last_error TEXT DEFAULT '',
                last_synced_at TEXT NOT NULL
            )
        """)
        pm_cols = [r[1] for r in conn.execute("PRAGMA table_info(purelymail_sync)").fetchall()]
        if "last_error" not in pm_cols:
            conn.execute("ALTER TABLE purelymail_sync ADD COLUMN last_error TEXT DEFAULT ''")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS dns_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_id INTEGER NOT NULL,
                action_type TEXT NOT NULL,
                provider TEXT NOT NULL,
                details TEXT,
                status TEXT DEFAULT 'SUCCESS',
                timestamp TEXT NOT NULL
            )
        """)
        # --- Migration: dns_audit_logs legacy with FK CASCADE -> rebuilt WITHOUT FK ---
        # (the FK broke audit traceability: trace insert AFTER domain deletion ->
        #  IntegrityError (foreign_keys=ON), and DELETE of the domain -> CASCADE removed
        #  the existing audit history)
        try:
            if conn.execute("PRAGMA foreign_key_list(dns_audit_logs)").fetchall():
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS dns_audit_logs_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        domain_id INTEGER NOT NULL,
                        action_type TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        details TEXT,
                        status TEXT DEFAULT 'SUCCESS',
                        timestamp TEXT NOT NULL
                    )
                """)
                conn.execute(
                    "INSERT INTO dns_audit_logs_new (id, domain_id, action_type, provider, details, status, timestamp) "
                    "SELECT id, domain_id, action_type, provider, details, status, timestamp FROM dns_audit_logs")
                conn.execute("DROP TABLE dns_audit_logs")
                conn.execute("ALTER TABLE dns_audit_logs_new RENAME TO dns_audit_logs")
                print("[SCHEMA] dns_audit_logs migrated (legacy FK CASCADE removed)")
        except Exception as e:
            print(f"[SCHEMA] migration dns_audit_logs: {e}")
        conn.commit()
        # --- Safety net: orphaned expiry_alerts (domains deleted outside the CRM) ---
        try:
            cur = conn.execute("DELETE FROM expiry_alerts WHERE domain_id NOT IN (SELECT id FROM domains)")
            if cur.rowcount:
                print(f"[SCHEMA] {cur.rowcount} orphaned expiry_alerts cleaned up")
        except Exception:
            pass
        conn.commit()
        # --- Renewal costs (per year: 1st, 2nd, ...) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS renewal_costs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_id INTEGER NOT NULL,
                year_number INTEGER NOT NULL,
                cost REAL NOT NULL,
                currency TEXT DEFAULT 'USD',
                note TEXT,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_renewal_domain_year ON renewal_costs(domain_id, year_number)")
        # --- Incoming offers (amount + where the offer was received) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS offers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_id INTEGER NOT NULL,
                amount REAL NOT NULL,
                source TEXT NOT NULL,
                note TEXT,
                created_at TEXT NOT NULL
            )
        """)
        # --- Afternic Portfolio API: last sync mirror (read-only) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS afternic_sync (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_name TEXT NOT NULL UNIQUE,
                list_status TEXT,
                buynow_price REAL,
                minbid_price REAL,
                floor_price REAL,
                intake_style TEXT,
                landing_page TEXT,
                fast_transfer_status TEXT,
                views_30d INTEGER DEFAULT 0,
                leads_30d INTEGER DEFAULT 0,
                raw_json TEXT,
                last_synced_at TEXT NOT NULL
            )
        """)
        # --- Afternic: already-processed sales transactions (dedup) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS afternic_sales_seen (
                transaction_id TEXT PRIMARY KEY,
                domain_id INTEGER,
                detected_at TEXT NOT NULL
            )
        """)
        # --- CRM Domain Assistant (conversational AI agent - Phase A read-only) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS assistant_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                domain TEXT,
                action TEXT NOT NULL,
                payload_json TEXT,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending','approved','rejected','done','failed','expired')),
                result TEXT,
                created_by TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS assistant_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('user','assistant','system')),
                content TEXT,
                action_id INTEGER
            )
        """)
        # --- Additive migration: multi-actions per turn (action_ids_json) ---
        _am_cols = {r[1] for r in conn.execute("PRAGMA table_info(assistant_messages)").fetchall()}
        if 'action_ids_json' not in _am_cols:
            conn.execute("ALTER TABLE assistant_messages ADD COLUMN action_ids_json TEXT")
        # --- Additive migration: persisted tool telemetry (tool_events_json) ---
        # Full "Tools used" trace (read + write tools: name, kind, status,
        # duration_ms, short scrubbed preview) so history reloads keep the
        # read-only tool events that the action-reconstruction alone loses.
        # Missing on older backups = accepted (validate_schema_trust), filled
        # here; the table count (37) is unchanged.
        if 'tool_events_json' not in _am_cols:
            conn.execute("ALTER TABLE assistant_messages ADD COLUMN tool_events_json TEXT")
        # --- Persistent conversations of the AI Assistant (non destructive) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS assistant_conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        for _conv_t in ('assistant_messages', 'assistant_actions'):
            _conv_cols = {r[1] for r in conn.execute(f"PRAGMA table_info({_conv_t})").fetchall()}
            if 'conversation_id' not in _conv_cols:
                conn.execute(f"ALTER TABLE {_conv_t} ADD COLUMN conversation_id INTEGER")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_asst_msg_conv ON assistant_messages(conversation_id, id)")
        # Idempotent migration: attach the history (conversation_id NULL)
        # to a "Previous Conversations" conversation (zero loss).
        _null_cnt = conn.execute(
            "SELECT COUNT(*) FROM assistant_messages WHERE conversation_id IS NULL").fetchone()[0]
        if _null_cnt > 0:
            _ts_span = conn.execute(
                "SELECT MIN(ts), MAX(ts) FROM assistant_messages WHERE conversation_id IS NULL").fetchone()
            _conv_cur = conn.execute(
                "INSERT INTO assistant_conversations (title, created_at, updated_at) VALUES ('Previous Conversations', ?, ?)",
                (str(_ts_span[0]), str(_ts_span[1])))
            _hist_cid = _conv_cur.lastrowid
            conn.execute("UPDATE assistant_messages SET conversation_id = ? WHERE conversation_id IS NULL", (_hist_cid,))
            conn.execute("UPDATE assistant_actions SET conversation_id = ? WHERE conversation_id IS NULL", (_hist_cid,))
        # --- Dynamic Alerts Center: "last viewed" watermark (page shows 0 notifications
        #     until new alerts arrive) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notifications_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        # --- Spaceship SellerHub: last sync mirror (read-only) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sellerhub_sync (
                domain_name TEXT PRIMARY KEY,
                display_name TEXT,
                description TEXT,
                status TEXT,
                bin_price REAL,
                bin_price_enabled INTEGER DEFAULT 0,
                min_price REAL,
                min_price_enabled INTEGER DEFAULT 0,
                raw_json TEXT,
                last_synced_at TEXT NOT NULL
            )
        """)
        # --- Spaceship SellerHub: already-processed sales (dedup: domain|date) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sellerhub_sales_seen (
                sale_key TEXT PRIMARY KEY,
                domain_id INTEGER,
                detected_at TEXT NOT NULL
            )
        """)
        # --- Atom Marketplace: last sync mirror (read-only) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS atom_sync (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_name TEXT NOT NULL UNIQUE,
                listing_id INTEGER,
                status TEXT,
                full_price REAL,
                selling_price REAL,
                category TEXT,
                listing_type TEXT,
                description TEXT,
                raw_json TEXT,
                last_synced_at TEXT NOT NULL
            )
        """)
        # --- Atom: already-processed sales (dedup: domain|date) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS atom_sales_seen (
                sale_key TEXT PRIMARY KEY,
                domain_id INTEGER,
                detected_at TEXT NOT NULL
            )
        """)
        # --- Sedo: last sync mirror (read-only, hub /api/hub/sedo) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sedo_sync (
                domain_name TEXT PRIMARY KEY,
                price REAL,
                min_price REAL,
                fixed_price INTEGER DEFAULT 1,
                for_sale TEXT,
                currency TEXT DEFAULT 'USD',
                raw_json TEXT,
                last_synced_at TEXT NOT NULL
            )
        """)
        # --- Dynadot: last sync mirror (read-only, hub /api/hub/dynadot) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS dynadot_sync (
                domain_name TEXT PRIMARY KEY,
                verify_status TEXT,
                for_sale_type TEXT,
                price REAL,
                min_offer REAL,
                raw_json TEXT,
                last_synced_at TEXT NOT NULL
            )
        """)
        # --- Unstoppable Domains: marketplace mirror (User API, read-only) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ud_sync (
                domain_name TEXT PRIMARY KEY,
                listing_id INTEGER,
                listing_status TEXT,
                price REAL,
                min_offer REAL,
                raw_json TEXT,
                last_synced_at TEXT NOT NULL
            )
        """)
        # --- PUBLIC sales: deals already closed by OTHER domainers
        # (observed on NameBio or the web) - independent of the portfolio and of
        # domain_sales (which stays YOUR personal sales).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS market_sales (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_name TEXT NOT NULL,
                sale_price REAL NOT NULL,
                platform TEXT,
                source TEXT NOT NULL CHECK(source IN ('namebio', 'web')),
                domainer TEXT,
                notes TEXT,
                sale_date TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_market_sales_date ON market_sales(sale_date)")
        # --- Price history (auto traceability of the 4 domain prices) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS domain_price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_id INTEGER NOT NULL,
                domain_name TEXT NOT NULL,
                field_name TEXT NOT NULL,
                old_value REAL,
                new_value REAL,
                source TEXT DEFAULT 'manual',
                changed_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_price_hist_domain ON domain_price_history(domain_name)")
        # --- Archive of purged/deleted domains (restorable) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS deleted_domains_archive (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                original_domain_id INTEGER,
                domain_name TEXT NOT NULL,
                tld TEXT,
                registrar TEXT,
                purchase_cost REAL,
                renewal_cost REAL,
                last_buy_now_price REAL,
                registration_date TEXT,
                expiration_date TEXT,
                archive_type TEXT NOT NULL DEFAULT 'deleted' CHECK(archive_type IN ('deleted', 'dropped')),
                reason TEXT,
                snapshot_json TEXT,
                archived_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_archive_dom_type ON deleted_domains_archive(domain_name, archive_type)")
        # Post-expiration lifecycle (Expiration -> Auto-Renew Grace -> Redemption
        # -> Pending Delete -> Released) + recovery gate on Restore.
        arch_cols = {r[1] for r in conn.execute("PRAGMA table_info(deleted_domains_archive)")}
        if "lifecycle_stage" not in arch_cols:
            conn.execute("ALTER TABLE deleted_domains_archive ADD COLUMN lifecycle_stage TEXT DEFAULT ''")
        if "recoverable" not in arch_cols:
            conn.execute("ALTER TABLE deleted_domains_archive ADD COLUMN recoverable INTEGER")
        conn.execute(
            "UPDATE deleted_domains_archive SET lifecycle_stage = 'unknown' "
            "WHERE lifecycle_stage IS NULL OR lifecycle_stage = ''"
        )
        # --- Watchlist / Listing Monitor (Phase 4: target domains to monitor) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS domain_watchlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_name TEXT NOT NULL UNIQUE,
                target_budget REAL,
                reason TEXT,
                status TEXT NOT NULL DEFAULT 'watching'
                    CHECK(status IN ('watching', 'available', 'purchased', 'removed')),
                first_available_at TEXT,
                last_checked_at TEXT,
                last_check_result TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_watchlist_status ON domain_watchlist(status)")
        # --- Phase 5: sales pipeline (leads + LTO/installments) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_name TEXT NOT NULL,
                domain_id INTEGER,
                source TEXT NOT NULL DEFAULT 'manual'
                    CHECK(source IN ('manual','purelymail','afternic','sellerhub','atom','sedo','lander','unstoppable','other')),
                type TEXT DEFAULT 'Inquiry'
                    CHECK(type IN ('Inquiry','Offer','Renewal','Support','Spam','Other')),
                buyer_name TEXT, buyer_email TEXT, buyer_phone TEXT, buyer_ip TEXT,
                message TEXT,
                status TEXT NOT NULL DEFAULT 'New'
                    CHECK(status IN ('New','Contacted','Negotiating','Countered','Accepted','Declined','Spam','Closed')),
                offer_amount REAL, counter_offer_amount REAL,
                external_id TEXT, sale_id INTEGER,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_dom ON leads(domain_name)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS installment_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_name TEXT NOT NULL,
                domain_id INTEGER,
                buyer_name TEXT, buyer_email TEXT,
                total_amount REAL NOT NULL,
                currency TEXT DEFAULT 'USD',
                commission_rate REAL DEFAULT 0.0,
                commission_amount REAL DEFAULT 0.0,
                gross_revenue REAL DEFAULT 0.0,
                net_profit REAL DEFAULT 0.0,
                months_total INTEGER NOT NULL DEFAULT 12,
                months_paid INTEGER NOT NULL DEFAULT 0,
                amount_per_month REAL NOT NULL,
                started_at TEXT NOT NULL,
                next_payment_due TEXT,
                last_payment_at TEXT,
                final_transfer_date TEXT,
                status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','completed','defaulted')),
                payments_json TEXT DEFAULT '[]',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_instalments_status ON installment_plans(status)")
        # --- Phase 5: enriched offers / domain_sales columns (idempotent ALTER, non destructive) ---
        _offer_cols = (('buyer_name', 'TEXT'), ('buyer_email', 'TEXT'), ('buyer_phone', 'TEXT'),
                       ('buyer_ip', 'TEXT'), ('status', "TEXT DEFAULT 'New'"),
                       ('counter_offer_amount', 'REAL'), ('marketplace_source', 'TEXT'),
                       ('converted_sale_id', 'INTEGER'))
        _have = {r[1] for r in conn.execute("PRAGMA table_info(offers)").fetchall()}
        for _c, _d in _offer_cols:
            if _c not in _have:
                conn.execute('ALTER TABLE offers ADD COLUMN %s %s' % (_c, _d))
        _sales_cols = (('commission_amount', 'REAL DEFAULT 0.0'), ('gross_revenue', 'REAL'),
                       ('currency', "TEXT DEFAULT 'USD'"), ('transfer_status', "TEXT DEFAULT 'Pending EPP'"),
                       ('sale_platform', 'TEXT'), ('lead_id', 'INTEGER'))
        _have_s = {r[1] for r in conn.execute("PRAGMA table_info(domain_sales)").fetchall()}
        for _c, _d in _sales_cols:
            if _c not in _have_s:
                conn.execute('ALTER TABLE domain_sales ADD COLUMN %s %s' % (_c, _d))
        # --- Phase 6: financial journal (Sudos Finances-style ledger) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item TEXT NOT NULL,
                amount REAL NOT NULL CHECK(amount > 0),
                currency TEXT NOT NULL DEFAULT 'USD',
                type TEXT NOT NULL DEFAULT 'Other'
                    CHECK(type IN ('Sale','Purchase','Commission','Register','Transfer','Renew','Tooling','Advertising','Other')),
                direction TEXT NOT NULL DEFAULT 'expense'
                    CHECK(direction IN ('income','expense')),
                platform TEXT,
                domain_name TEXT,
                expense_date TEXT NOT NULL,
                notes TEXT,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_expenses_type ON expenses(type)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_expenses_date ON expenses(expense_date)")
        # --- Phase 8: periodic snapshots of the portfolio state ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS portfolio_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                snapshot_type TEXT NOT NULL DEFAULT 'daily'
                    CHECK(snapshot_type IN ('daily','weekly','manual')),
                total_domains INTEGER NOT NULL DEFAULT 0,
                active_domains INTEGER NOT NULL DEFAULT 0,
                sold_domains INTEGER NOT NULL DEFAULT 0,
                total_invested REAL NOT NULL DEFAULT 0,
                buy_now_total REAL NOT NULL DEFAULT 0,
                annual_renewal_runrate REAL NOT NULL DEFAULT 0,
                sales_revenue_total REAL NOT NULL DEFAULT 0,
                avg_sale_price REAL NOT NULL DEFAULT 0,
                sell_through_rate_pct REAL NOT NULL DEFAULT 0,
                health_score_pct REAL NOT NULL DEFAULT 0,
                tld_counts_json TEXT,
                category_counts_json TEXT,
                mp_coverage_json TEXT,
                payload_json TEXT,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_created ON portfolio_snapshots(created_at)")
        # --- Local history of sent emails (CRM webmail + AI assistant).
        # Merged with the IMAP \Sent folder in the API /api/purelymail/inbox?folder=sent.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sent_emails (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_email TEXT NOT NULL,
                to_email TEXT NOT NULL,
                subject TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                domain_name TEXT NOT NULL DEFAULT '',
                in_reply_to TEXT NOT NULL DEFAULT '',
                refs TEXT NOT NULL DEFAULT '',
                message_id TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'crm' CHECK(source IN ('crm', 'assistant')),
                sent_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sent_emails_sent_at ON sent_emails(sent_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sent_emails_domain ON sent_emails(domain_name)")
        # --- P0-2 (audit hardening): shared security state across gunicorn workers.
        # The previous in-memory dicts (per-IP rate-limit buckets, login failure
        # counters / locks) were per-process: under multi-worker the thresholds
        # were silently split across workers and bypassable. One row per key:
        #   'rl:<ip>'    -> counter / window_start (1000 req / 300 s fixed window)
        #   'login:<ip>' -> counter / window_start / locked_until (5 fails / 15 min)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rate_limit_state (
                key TEXT PRIMARY KEY,
                counter INTEGER DEFAULT 0,
                window_start REAL NOT NULL,
                locked_until REAL DEFAULT 0
            )
        """)
        # --- Restore audit history (36th table).
        # Critical restore evidence is ALSO mirrored to
        # <DATA_DIR>/db_restore_history.jsonl (it must survive future restores
        # of the database itself - see services/db_restore.py).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS db_restore_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                op_id TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                operator TEXT,
                source_filename TEXT,
                source_size INTEGER,
                source_sha256 TEXT,
                before_table_count INTEGER,
                before_domain_count INTEGER,
                after_table_count INTEGER,
                after_domain_count INTEGER,
                reencrypted INTEGER NOT NULL DEFAULT 0,
                backup_path TEXT,
                backup_size INTEGER,
                backup_sha256 TEXT,
                result TEXT NOT NULL,
                error_detail TEXT
            )
        """)
        # --- Cross-process write
        # fence for the restore quiesce protocol. The redirect engine (a
        # separate process) refuses offer writes while restore_fence=1 and
        # bumps restore_epoch on every committed offer; the restore aborts
        # if the epoch changes between fence_acquire and fence_verify.
        # Idempotent so an OLDER uploaded database gains the rows when it is
        # restored (post-swap _ensure_schema) or rolled back to.
        conn.execute(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES ('restore_fence', '0')")
        conn.execute(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES ('restore_epoch', '0')")
        # --- Performance indexes on hot columns (domain joins) ---
        conn.execute("CREATE INDEX IF NOT EXISTS idx_marketplace_listings_domain ON marketplace_listings(domain_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dns_audit_logs_domain_ts ON dns_audit_logs(domain_id, timestamp DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_expiry_alerts_domain ON expiry_alerts(domain_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_offers_domain ON offers(domain_id)")
        # --- wino_custom_news was
        # created LAZILY by config_store on first use - it therefore existed
        # in the production DB but was absent from the golden app schema, and
        # the first real restore would have been falsely rejected as
        # unexpected_table. It is app-owned schema: create it here so it is
        # part of the golden, and present in every fresh/restored database.
        CONFIG_STORE.ensure_custom_news_table(conn)
        # --- Transactional outbox for post-sale / Vendu marketplace delistings (CON-F1/F2/F3) ---
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_delistings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_id INTEGER NOT NULL UNIQUE,
                domain_name TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT 'sold_manual',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_delistings_domain ON pending_delistings(domain_id)")
        # BATCH-1: soft price-matrix migration to the canonical order
        # min_offer <= floor_price <= target_price <= buy_now_price.
        # Rows with target_price > buy_now_price (or floor_price >
        # target_price) get target_price recomputed at 60% of the way from
        # the floor to the Buy Now: target = round(flr + (bin - flr) * 0.60),
        # clamped into [flr, bin]. Idempotent: compliant rows untouched.
        # Guarded: legacy/fixture schemas may carry a minimal domains table
        # without the price columns (the restore flow re-runs _ensure_schema
        # on such databases) - the migration is then a no-op.
        _b1_cols = {r[1] for r in conn.execute("PRAGMA table_info(domains)").fetchall()}
        if {'buy_now_price', 'floor_price', 'min_offer', 'target_price'} <= _b1_cols:
            _b1_rows = conn.execute(
                "SELECT id, buy_now_price, floor_price, min_offer FROM domains "
                "WHERE buy_now_price IS NOT NULL AND buy_now_price > 0 "
                "AND (target_price > buy_now_price OR "
                "(floor_price IS NOT NULL AND target_price IS NOT NULL "
                "AND target_price < floor_price))").fetchall()
            for _b1_r in _b1_rows:
                _b1_bin = float(_b1_r[1])
                _b1_flr = min(_b1_bin, float(_b1_r[2] or _b1_r[3] or 0))
                _b1_t = round(_b1_flr + (_b1_bin - _b1_flr) * 0.60)
                _b1_t = max(_b1_flr, min(_b1_bin, _b1_t))
                conn.execute("UPDATE domains SET target_price = ? WHERE id = ?",
                             (_b1_t, _b1_r[0]))
        conn.commit()
    finally:
        if _caller_conn is None:
            conn.close()

def _live_ns(domain, adapter):
    """Best-effort current NS: registrar API when live, else DB. Returns (ns_list, api_status)."""
    db_ns = [ns.strip() for ns in (domain.get("current_nameservers") or "").split(",") if ns.strip()]
    api_status = adapter.check_api_status() if adapter.is_configured() else {"status": "not_configured"}
    if api_status.get("status") != "ok":
        return db_ns, api_status
    try:
        if hasattr(adapter, "list_nameservers"):
            live = adapter.list_nameservers(domain["domain_name"]).get("nameservers") or []
        else:
            live = adapter.get_domain_info(domain["domain_name"]).get("nameservers") or []
        cleaned = [str(ns).strip() for ns in live if isinstance(ns, str) and ns.strip()]
        return (cleaned or db_ns), api_status
    except Exception:
        return db_ns, api_status

def _push_ns(domain, adapter, ns_list, api_status, steps, step_label):
    """Push NS via API when possible, else record a manual fallback. Appends to steps.
    Returns (pushed: bool, error: str|None)."""
    domain_name = domain["domain_name"]
    if api_status.get("status") == "ok":
        try:
            adapter.set_nameservers(domain_name, ns_list)
            verified = None
            try:
                if hasattr(adapter, "list_nameservers"):
                    got = adapter.list_nameservers(domain_name).get("nameservers") or []
                else:
                    got = adapter.get_domain_info(domain_name).get("nameservers") or []
                verified = {n.lower() for n in got} == {n.lower() for n in ns_list}
            except Exception:
                verified = None
            steps.append({"step": step_label, "status": "ok",
                          "detail": f"NS pushed via API: {', '.join(ns_list)} (verified={verified})"})
            return True, None
        except Exception as e:
            err = str(e)
            steps.append({"step": step_label, "status": "failed", "detail": err[:200]})
            send_error_alert(f"DNS NS push failed - {domain_name}",
                             f"Registrar: {domain.get('registrar', '?')}\nNS: {', '.join(ns_list)}\nError: {err}")
            return False, err
    steps.append({"step": step_label, "status": "manual",
                  "detail": api_status.get("message", "API not connected - apply manually")})
    return False, None

def _non_cf_provider_for_ns(ns_list, registrar_name=''):
    """Returns the authoritative DNS provider label for a nameserver list."""
    if RegistrarManager.is_cloudflare_ns(ns_list):
        return 'Cloudflare'
    provider = ''
    try:
        provider = RegistrarManager.dns_provider_from_nameservers(','.join(ns_list or [])) or ''
    except Exception:
        provider = ''
    return provider or (registrar_name or '').strip() or ''


def _restore_to_base_ns(conn, domain, adapter, api_status, steps):
    """
    Restore a domain to its registrar base NS (undo parking).
    Base NS = saved base_nameservers, else UD default action, else API live NS when it is UD default.
    Returns (ok: bool, base_ns: list, note: str).
    """
    cursor = conn.cursor()
    domain_name = domain["domain_name"]
    registrar = (domain.get("registrar") or "").lower()

    db_ns = [ns.strip() for ns in (domain.get("current_nameservers") or "").split(",") if ns.strip()]
    live_ns, api_status = _live_ns(domain, adapter)
    cur_ns = live_ns or db_ns

    base_ns = [ns.strip() for ns in (domain.get("base_nameservers") or "").split(",") if ns.strip()]
    if base_ns and _is_parking_or_foreign_ns(base_ns, domain.get("registrar") or "")[0]:
        base_ns = []
    is_ud_reg = ('unstoppable' in registrar or isinstance(adapter, UnstoppableAdapter))
    is_ud_default_target = (not base_ns) or is_unstoppable_default_nameservers(base_ns)

    # If we have a base and we are already on it -> no-op (unless UD reports custom NS mode)
    if base_ns and cur_ns and {n.lower().rstrip(".") for n in cur_ns} == {n.lower().rstrip(".") for n in base_ns}:
        ud_custom_mode = False
        if is_ud_reg and is_ud_default_target and api_status.get("status") == "ok" and hasattr(adapter, "list_nameservers"):
            try:
                ns_meta = adapter.list_nameservers(domain_name)
                if isinstance(ns_meta, dict) and ns_meta.get("is_using_default") is False:
                    ud_custom_mode = True
            except Exception:
                pass
        if not ud_custom_mode:
            steps.append({"step": "restore_base_ns", "status": "skipped", "detail": "NS already in base position"})
            return True, base_ns, "already_base"

    # UD without saved base OR restoring to UD default NS -> official reset-to-default action
    # Validated workaround: the registrar in the DB is "Unstoppable Domains" (not "unstoppable"),
    # hence the substring test.
    if is_ud_default_target and is_ud_reg and api_status.get("status") == "ok" and hasattr(adapter, "reset_nameservers_to_default"):
        try:
            r = adapter.reset_nameservers_to_default(domain_name)
            steps.append({"step": "restore_base_ns", "status": "ok",
                          "detail": f"Unstoppable default NS restored (op {r.get('operation_id', '?')})"})
            new_ns = (r.get("nameservers") if isinstance(r, dict) else None) or base_ns or list(UNSTOPPABLE_DEFAULT_NAMESERVERS)
            parked = _parking_marketplace(cur_ns) or _detect_ns_lander_provider(cur_ns, domain.get("registrar") or "")
            mkt = [m.strip() for m in (domain.get("marketplaces") or "").split(",") if m.strip() and m.strip() != parked]
            if new_ns:
                was_cf_prov = ((domain.get("dns_provider") or "").strip().lower() == "cloudflare")
                if was_cf_prov and not RegistrarManager.is_cloudflare_ns(new_ns):
                    new_prov = _non_cf_provider_for_ns(new_ns, domain.get("registrar") or "")
                    cursor.execute("UPDATE domains SET current_nameservers = ?, marketplaces = ?, dns_provider = ? WHERE id = ?",
                                   (",".join(new_ns), ",".join(mkt), new_prov, domain["id"]))
                else:
                    cursor.execute("UPDATE domains SET current_nameservers = ?, marketplaces = ? WHERE id = ?",
                                   (",".join(new_ns), ",".join(mkt), domain["id"]))
                conn.commit()
            audit_dns(conn, domain["id"], "ns_restored_to_base", domain.get("registrar", "unstoppable"),
                      {"via": "api_ud_default", "ns": new_ns, "was_parked_on": parked}, "success")
            return True, new_ns, "ud_default"
        except Exception as e:
            err = str(e)
            steps.append({"step": "restore_base_ns", "status": "failed", "detail": err[:200]})
            send_error_alert(f"NS restore failed - {domain_name}", f"Error: {err}")
            return False, [], "ud_default_failed"

    if not base_ns:
        if api_status.get("status") == "ok" and hasattr(adapter, "reset_nameservers_to_default"):
            try:
                r = adapter.reset_nameservers_to_default(domain_name)
                if isinstance(r, dict) and r.get("manual_required"):
                    steps.append({
                        "step": "restore_base_ns",
                        "status": "manual",
                        "detail": r.get("message") or "Manual NS reset to registrar default required",
                    })
                    return False, [], "manual_required"
                if isinstance(r, dict) and r.get("success") is False:
                    err = str(r.get("error") or r.get("message") or "reset_nameservers_to_default failed")
                    steps.append({"step": "restore_base_ns", "status": "failed", "detail": err[:200]})
                    return False, [], "reset_default_failed"
                new_ns = (r.get("nameservers") if isinstance(r, dict) else None) or []
                parked = _parking_marketplace(cur_ns) or _detect_ns_lander_provider(cur_ns, domain.get("registrar") or "")
                mkt = [m.strip() for m in (domain.get("marketplaces") or "").split(",") if m.strip() and m.strip() != parked]
                if new_ns:
                    was_cf_prov = ((domain.get("dns_provider") or "").strip().lower() == "cloudflare")
                    if was_cf_prov and not RegistrarManager.is_cloudflare_ns(new_ns):
                        new_prov = _non_cf_provider_for_ns(new_ns, domain.get("registrar") or "")
                        cursor.execute(
                            "UPDATE domains SET current_nameservers = ?, marketplaces = ?, dns_provider = ? WHERE id = ?",
                            (",".join(new_ns), ",".join(mkt), new_prov, domain["id"]),
                        )
                    else:
                        cursor.execute(
                            "UPDATE domains SET current_nameservers = ?, marketplaces = ? WHERE id = ?",
                            (",".join(new_ns), ",".join(mkt), domain["id"]),
                        )
                    conn.commit()
                audit_dns(
                    conn,
                    domain["id"],
                    "ns_restored_to_base",
                    domain.get("registrar", ""),
                    {"via": "api_reset_default", "ns": new_ns, "was_parked_on": parked},
                    "success",
                )
                steps.append({
                    "step": "restore_base_ns",
                    "status": "ok",
                    "detail": f"{adapter.name} default NS restored ({', '.join(new_ns) or 'default'})",
                })
                return True, new_ns, "reset_default"
            except Exception as e:
                err = str(e)
                steps.append({"step": "restore_base_ns", "status": "failed", "detail": err[:200]})
                send_error_alert(f"NS restore failed - {domain_name}", f"Error: {err}")
                return False, [], "reset_default_failed"
        steps.append({"step": "restore_base_ns", "status": "manual",
                      "detail": f"No base NS recorded and {domain.get('registrar') or 'registrar'} API unavailable - reset nameservers manually"})
        return False, [], "no_base"

    pushed, err = _push_ns(domain, adapter, base_ns, api_status, steps, "restore_base_ns")
    new_ns = base_ns if (pushed or api_status.get("status") != "ok") else cur_ns
    was_cf_prov = ((domain.get("dns_provider") or "").strip().lower() == "cloudflare")
    if pushed and was_cf_prov and new_ns and not RegistrarManager.is_cloudflare_ns(new_ns):
        new_prov = _non_cf_provider_for_ns(new_ns, domain.get("registrar") or "")
        cursor.execute("UPDATE domains SET current_nameservers = ?, dns_provider = ? WHERE id = ?",
                       (",".join(new_ns), new_prov, domain["id"]))
    else:
        cursor.execute("UPDATE domains SET current_nameservers = ? WHERE id = ?", (",".join(new_ns), domain["id"]))
    # Drop the parking marketplace from the column
    parked = _parking_marketplace(cur_ns) or _detect_ns_lander_provider(cur_ns, domain.get("registrar") or "")
    mkt = [m.strip() for m in (domain.get("marketplaces") or "").split(",") if m.strip() and m.strip() != parked]
    cursor.execute("UPDATE domains SET marketplaces = ? WHERE id = ?", (",".join(mkt), domain["id"]))
    conn.commit()
    audit_dns(conn, domain["id"], "ns_restored_to_base", domain.get("registrar", ""),
              {"ns": new_ns, "was_parked_on": parked, "via": "api" if pushed else "manual"},
              "success" if pushed else "pending")
    return (pushed or api_status.get("status") != "ok"), new_ns, "restored" if pushed else "manual"

# Mapping: registrar -> list of known marketplace NS
REGISTRAR_MARKETPLACES = {
    "spaceship": ["afternic", "sedo", "atom", "dynadot"],
    "unstoppable": ["afternic", "sedo", "atom", "dynadot"],
    "namecheap": ["afternic", "sedo", "atom", "dynadot"],
    "dynadot": ["afternic", "sedo", "atom", "dynadot"],
    "porkbun": ["afternic", "sedo", "atom", "dynadot"],
    "godaddy": ["afternic", "sedo", "atom", "dynadot"],
}

def _cf_persist_autoheal(domain_id, cf_ns=None):
    """BATCH-1: persist the Cloudflare auto-heal in its OWN connection.

    The previous implementation wrote the correction on the CALLER's cursor
    without committing: every request that answered 403 afterwards (or closed
    without commit) silently rolled the correction back, leaving the row
    desynced forever (the desync-fixture.example pattern: the UI showed
    'Default NS / Unstoppable Domains DNS' while the backend locked the
    domain on a live Cloudflare zone). A dedicated connection + immediate
    commit makes the heal durable: a later 403 on another field can never
    cancel it. Fail-closed callers (a raising find_zone) never reach this
    helper, so an unverified domain is never touched."""
    try:
        heal = get_db()
    except Exception:
        return
    try:
        hcur = heal.cursor()
        cur_row = hcur.execute(
            "SELECT dns_provider, current_nameservers, ns_locked, dns_configured "
            "FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not cur_row:
            return
        need_ns = bool(cf_ns and not (cur_row['current_nameservers'] or '').strip())
        was_cf = ((cur_row['dns_provider'] or '').strip().lower() == 'cloudflare')
        need = []
        if not was_cf:
            need.append("dns_provider = 'Cloudflare'")
        if not cur_row['dns_configured']:
            need.append("dns_configured = 1")
        # Safe default on first Cloudflare detection only; never overwrite user ns_locked=0 -> 1.
        if not was_cf and not cur_row['ns_locked']:
            need.append("ns_locked = 1")
        if need_ns:
            need.append("current_nameservers = ?")
        if not need:
            return
        params = []
        if need_ns:
            params.append(cf_ns)
        params.append(domain_id)
        hcur.execute("UPDATE domains SET %s WHERE id = ?" % ", ".join(need), params)
        heal.commit()
    except Exception:
        pass
    finally:
        heal.close()


def _resolve_domain_dns_policy(d):
    """BATCH-1: single source of truth for the DNS policy of one domain row
    (dict with at least current_nameservers, dns_provider, registrar,
    ns_locked, records_unlocked). Pure DB computation - NO API call, so it is
    safe to run for the whole portfolio list.
    Injects (and returns the same dict with):
      is_cloudflare: bool
      effective_ns_locked: ns_locked == 1 (faithful DB state; CF defaults to 1 on first discovery)
      effective_records_unlocked: records_unlocked == 1
      effective_dns_route: 'Cloudflare API' | detected NS provider + ' DNS'
                           | (registrar or 'Registrar') + ' DNS'
      dns_policy_mode: 'cloudflare_records_unlocked' | 'cloudflare_txt_only'
                      | 'locked_ns_records_unlocked' | 'locked_ns_txt_only'
                      | 'standard'
    """
    d = d or {}
    ns = str(d.get('current_nameservers') or '')
    ns_list = [n.strip() for n in ns.split(',') if n.strip()]
    is_cf = bool(RegistrarManager.is_cloudflare_ns(ns_list)
                 or (d.get('dns_provider') or '').lower() == 'cloudflare')
    ns_locked = int(d.get('ns_locked') or 0) == 1
    recs_unlocked = int(d.get('records_unlocked') or 0) == 1
    if is_cf:
        route = 'Cloudflare API'
        mode = 'cloudflare_records_unlocked' if recs_unlocked else 'cloudflare_txt_only'
    else:
        provider = ''
        try:
            provider = RegistrarManager.dns_provider_from_nameservers(ns) or ''
        except Exception:
            provider = ''
        if provider:
            route = provider + ' DNS'
        else:
            route = (d.get('registrar') or 'Registrar') + ' DNS'
        mode = (('locked_ns_records_unlocked' if recs_unlocked else 'locked_ns_txt_only')
                if ns_locked else 'standard')
    d['is_cloudflare'] = is_cf
    d['effective_ns_locked'] = ns_locked
    d['effective_records_unlocked'] = recs_unlocked
    d['effective_dns_route'] = route
    d['dns_policy_mode'] = mode
    return d


def _cloudflare_locked(cursor, domain_id):
    """Strict Cloudflare lock (user rule): returns (domain_name, is_on_cf).
    A domain is considered on Cloudflare if:
      1) dns_provider == 'cloudflare' (case-insensitive) in the CRM database, OR
      2) its current_nameservers contain *.ns.cloudflare.com, OR
      3) it exists in an ACTIVE zone of the Cloudflare account (live check).
    FAIL-CLOSED: conditions 1 and 2 are pure database checks and never depend
    on the Cloudflare API (they lock even when the API fails, times out or
    CLOUDFLARE is not configured). For condition 3, if the live zone
    verification itself raises (network error, timeout, API refusal) the lock
    stays ON: an unverified domain is never unlocked by default - and the DB
    is NEVER touched in that case.
    BATCH-1 PERSISTENT AUTO-HEAL: conditions 2 and 3 durably correct the row
    (dns_provider='Cloudflare', dns_configured=1, ns_locked=1, and
    current_nameservers from the live zone when the column is empty) in a
    dedicated connection + immediate commit, so a later 403 on another field
    can never roll the correction back.
    On these domains: NS changes forbidden (strictly, even records_unlocked=1),
    automatic Catch-All forbidden (managed manually on CF), and the automatic
    flows only add marketplace listing TXT records via the Cloudflare API;
    the operator may manually write A/CNAME/MX/AAAA/TXT via the Cloudflare
    API when records_unlocked=1."""
    row = cursor.execute(
        'SELECT domain_name, dns_provider, current_nameservers FROM domains WHERE id = ?',
        (domain_id,)).fetchone()
    if not row:
        return None, False
    name = row['domain_name']
    if (row['dns_provider'] or '').lower() == 'cloudflare':
        return name, True
    ns_list = [n.strip() for n in (row['current_nameservers'] or '').split(',') if n.strip()]
    if RegistrarManager.is_cloudflare_ns(ns_list):
        _cf_persist_autoheal(domain_id)
        return name, True
    if CLOUDFLARE.is_configured():
        try:
            z = CLOUDFLARE.find_zone(name)
        except Exception:
            # Fail-closed: the live verification failed (network / timeout /
            # API error). We cannot prove the zone is absent, so the lock
            # stays active instead of defaulting to unlocked - and the row
            # is left untouched (no auto-heal without live proof).
            return name, True
        if z and (z.get('status') or '') == 'active':
            cf_ns = None
            if not (row['current_nameservers'] or '').strip():
                live_ns = [str(n).strip() for n in (z.get('name_servers') or []) if str(n).strip()]
                if live_ns:
                    cf_ns = ', '.join(live_ns)
            _cf_persist_autoheal(domain_id, cf_ns)
            return name, True
    return name, False


def _cf_ns_change_blocked(cursor, domain_id):
    """Evaluates whether nameserver mutations are blocked for domain_id.
    Returns (domain_name, blocked: bool, reason: 'cf_unverified'|'cf_locked'|'ns_locked'|None).
    Keeps fail-closed protection when live Cloudflare lookup fails on a non-CF DB row,
    while respecting operator's explicit ns_locked=0 on known Cloudflare domains."""
    name, is_on_cf = _cloudflare_locked(cursor, domain_id)
    if name is None:
        return None, False, None
    row = cursor.execute(
        'SELECT dns_provider, current_nameservers, ns_locked FROM domains WHERE id = ?',
        (domain_id,),
    ).fetchone()
    if not row:
        return name, bool(is_on_cf), 'cf_unverified' if is_on_cf else None
    ns_list = [n.strip() for n in (row['current_nameservers'] or '').split(',') if n.strip()]
    db_ns_locked = int(row['ns_locked'] or 0) == 1
    db_known_cf = ((row['dns_provider'] or '').strip().lower() == 'cloudflare') or RegistrarManager.is_cloudflare_ns(ns_list)
    if is_on_cf and not db_known_cf:
        return name, True, 'cf_unverified'
    if is_on_cf and db_ns_locked:
        return name, True, 'cf_locked'
    if db_ns_locked:
        return name, True, 'ns_locked'
    return name, False, None


def _resolve_txt_push_route(cursor, domain_id, registrar):
    """NS-aware DNS push route for marketplace verification TXT records.

    The authoritative DNS provider (the nameservers that actually serve the
    zone) takes precedence over the domains.registrar label: a domain
    labelled for one registrar but delegated to another (e.g. labelled
    'Unstoppable Domains' while delegated to Spaceship nameservers) must
    receive its TXT tokens on the REAL DNS server, otherwise the push
    targets an API that cannot reach the zone.
    Returns (route, provider_label, action_label):
      route in {'cloudflare', 'registrar', 'manual'}; provider_label is
      'Cloudflare' or a RegistrarManager-compatible label ('' when none)."""
    try:
        _cf_name, is_cf = _cloudflare_locked(cursor, domain_id)
    except Exception:
        is_cf = False
    if is_cf:
        return 'cloudflare', 'Cloudflare', 'cloudflare_api'
    ns = ''
    try:
        row = cursor.execute(
            'SELECT current_nameservers FROM domains WHERE id = ?',
            (domain_id,)).fetchone()
        if row:
            ns = row['current_nameservers'] or ''
    except Exception:
        ns = ''
    provider = ''
    try:
        provider = RegistrarManager.dns_provider_from_nameservers(ns)
    except Exception:
        provider = ''
    if provider:
        try:
            adapter = RegistrarManager.get_adapter(provider)
        except Exception:
            adapter = None
        if adapter is not None and adapter.is_configured() and hasattr(adapter, 'add_dns_record'):
            return 'registrar', provider, 'registrar_api ({})'.format(provider)
    reg = (registrar or '').strip()
    if reg:
        try:
            adapter = RegistrarManager.get_adapter(reg)
        except Exception:
            adapter = None
        if adapter is not None and adapter.is_configured() and hasattr(adapter, 'add_dns_record'):
            return 'registrar', reg, 'registrar_api ({})'.format(reg)
    return 'manual', '', 'manual_dns'


def _cf_lock_error(name):
    return jsonify({'error': f'Forbidden: {name} uses Cloudflare nameservers (active website). '
                             f'Nameserver changes and automatic Catch-All are blocked '
                             f'(only adding marketplace listing TXT records via Cloudflare is allowed).',
                    'locked': True, 'provider': 'Cloudflare'}), 403


def _ns_locked_error(name):
    return jsonify({'success': False,
                    'error': (f'Forbidden: {name} is locked (ns_locked=1) and records_unlocked is not active. '
                              f'Nameserver changes and non-TXT DNS records are blocked until the lock is released.'),
                    'locked': True, 'reason': 'ns_locked'}), 403


_ATOM_INACTIVE_STATUSES = (
    'removed', 'deleted', 'delisted', 'cancelled', 'canceled',
    'inactive', 'sold', 'transfer complete', 'rejected',
)


def _is_atom_premium_active(cursor, domain_name: str) -> bool:
    """Returns True when atom_sync has an active/non-deleted Premium listing for domain_name."""
    clean = str(domain_name or '').strip().lower()
    if cursor is None or not clean:
        return False
    try:
        row = cursor.execute(
            "SELECT listing_type, status FROM atom_sync WHERE lower(domain_name) = ?",
            (clean,),
        ).fetchone()
    except Exception:
        return False
    if not row:
        return False
    ltype = str(row['listing_type'] or '').strip().lower()
    if 'premium' not in ltype:
        return False
    st = str(row['status'] or '').strip().lower()
    return st not in _ATOM_INACTIVE_STATUSES


def _is_atom_nameserver_set(nameservers) -> bool:
    """Returns True when all provided nameservers belong to Atom (atom.com)."""
    if isinstance(nameservers, str):
        raw_list = [n.strip().lower().rstrip('.') for n in nameservers.split(',') if n.strip()]
    else:
        raw_list = [str(n or '').strip().lower().rstrip('.') for n in (nameservers or []) if str(n or '').strip()]
    return bool(raw_list) and all(h == 'atom.com' or h.endswith('.atom.com') for h in raw_list)


def _atom_premium_lock_error(name: str):
    msg = (
        f'ERR_EXCLUSIVE_NS_LOCK: {name} has an active Atom Premium listing and must remain on '
        f'ns1.atom.com / ns2.atom.com until a 30-day manual removal notice completes on the Atom dashboard.'
    )
    return jsonify({
        'success': False,
        'error': msg,
        'status': 409,
        'code': 'exclusive_ns_lock',
        'locked': True,
        'reason': 'exclusive_ns_lock',
    }), 409


# ============ ANALYTICS DASHBOARD (EXECUTIVE COMMAND & AUDIT ENGINE) ============


# ============ BULK ACTIONS ============



# ============ CORE ROUTES (Existing unchanged logic) ============

def _alerts_last_seen(cursor):
    """Dynamic Alerts Center: ISO timestamp of the last visit to the center
    (None = never visited, so every alert is "new")."""
    try:
        row = cursor.execute(
            "SELECT value FROM notifications_state WHERE key = 'alerts_last_seen_at'"
        ).fetchone()
        return (row[0] if row else None) or None
    except Exception:
        return None


def _set_alerts_last_seen(conn):
    """Marks the Dynamic Alerts Center as "seen" (watermark = now)."""
    now = datetime.now().isoformat()
    conn.execute(
        "INSERT INTO notifications_state (key, value) VALUES ('alerts_last_seen_at', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (now,)
    )
    conn.commit()
    return now


def _load_enriched_portfolio_from_db(conn, alerts_since=None):
    """Loads the domains from portfolio.db joining the 5 mirror tables (*_sync),
    purelymail_sync, offers, renewal_costs, plus the real counters and the alerts."""
    cursor = conn.cursor()
    af_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.execute("SELECT * FROM afternic_sync").fetchall()}
    sh_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.execute("SELECT * FROM sellerhub_sync").fetchall()}
    at_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.execute("SELECT * FROM atom_sync").fetchall()}
    se_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.execute("SELECT * FROM sedo_sync").fetchall()}
    dy_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.execute("SELECT * FROM dynadot_sync").fetchall()}
    ud_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.execute("SELECT * FROM ud_sync").fetchall()}
    # EXTERNAL UD listing fallback: domains listed on the UD marketplace without being
    # in the UD account ("list for sale without transferring" flow, verification
    # TXT) - no ud_sync row for them; source of truth = marketplace_listings
    # (marketplace='Unstoppable', active status).
    ml_ud_map = {r['domain_id']: row_to_dict(r) for r in cursor.execute(
        "SELECT * FROM marketplace_listings WHERE marketplace = 'Unstoppable'").fetchall()}
    pm_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.execute("SELECT * FROM purelymail_sync").fetchall()}

    of_map = {}
    for r in cursor.execute("SELECT domain_id, COUNT(*) as cnt, MAX(amount) as max_amt FROM offers GROUP BY domain_id").fetchall():
        of_map[r['domain_id']] = {'count': r['cnt'], 'max': float(r['max_amt'] or 0)}

    rc_map = {}
    for r in cursor.execute("SELECT domain_id, SUM(cost) as total_rc FROM renewal_costs WHERE year_number >= 2 GROUP BY domain_id").fetchall():
        rc_map[r['domain_id']] = float(r['total_rc'] or 0)

    # Per-domain detail for the inspection popup (renewal years, offers, sale)
    rc_years_map = {}
    for r in cursor.execute("SELECT id, domain_id, year_number, cost, currency, note FROM renewal_costs ORDER BY year_number ASC").fetchall():
        rc_years_map.setdefault(r['domain_id'], []).append(
            {'id': r['id'], 'year_number': r['year_number'], 'cost': r['cost'], 'currency': r['currency'], 'note': r['note']})
    offers_list_map = {}
    for r in cursor.execute("SELECT id, domain_id, amount, source, note, created_at FROM offers ORDER BY amount DESC, id DESC").fetchall():
        offers_list_map.setdefault(r['domain_id'], []).append(
            {'id': r['id'], 'amount': float(r['amount'] or 0), 'source': r['source'], 'note': r['note'], 'created_at': r['created_at']})
    sale_map = {}
    for r in cursor.execute("SELECT domain_id, sale_price, sale_channel, marketplace, outbound_method, closing_method, sale_date, buyer_info, notes, net_profit, roi_percentage FROM domain_sales").fetchall():
        sale_map[r['domain_id']] = {
            'sale_price': r['sale_price'], 'sale_channel': r['sale_channel'], 'marketplace': r['marketplace'],
            'outbound_method': r['outbound_method'], 'closing_method': r['closing_method'], 'sale_date': r['sale_date'],
            'buyer_info': r['buyer_info'], 'notes': r['notes'], 'net_profit': r['net_profit'], 'roi_percentage': r['roi_percentage']}

    cursor.execute("SELECT * FROM domains ORDER BY domain_name ASC")
    domains = []
    for r in cursor.fetchall():
        d = row_to_dict(r)
        dname = (d.get('domain_name') or '').lower()
        # BATCH-1: single source of truth for the DNS policy (DB-only, no API
        # call) - exposes is_cloudflare + effective_* + dns_policy_mode.
        _resolve_domain_dns_policy(d)
        d.update(_resolve_sales_lander_display(d))

        af = af_map.get(dname)
        sh = sh_map.get(dname)
        at = at_map.get(dname)
        se = se_map.get(dname)
        dy = dy_map.get(dname)
        ud = ud_map.get(dname)
        if ud is None:
            _m = ml_ud_map.get(d['id'])
            if _m and float(_m.get('listing_price') or 0) > 0 and \
                    str(_m.get('listing_status') or '').lower().startswith('act'):
                ud = {'price': float(_m['listing_price']), 'min_offer': None,
                      'listing_status': (str(_m.get('listing_status') or 'Active') + ' (external)')}
        pm = pm_map.get(dname)
        of_info = of_map.get(d['id']) or {'count': 0, 'max': 0.0}

        d['afternic_price'] = af.get('buynow_price') if af else None
        d['afternic_status'] = af.get('list_status') if af else None
        d['views_30d'] = int((af or {}).get('views_30d') or 0)
        d['leads_30d'] = int((af or {}).get('leads_30d') or 0)

        d['sellerhub_price'] = sh.get('bin_price') if sh else None
        d['sellerhub_status'] = sh.get('status') if sh else None

        d['atom_price'] = at.get('selling_price') if at else None
        d['atom_status'] = at.get('status') if at else None

        d['sedo_price'] = se.get('price') if (se and str(se.get('for_sale') or '').upper() in ('Y', '1', 'TRUE', 'YES')) else None
        d['sedo_for_sale'] = se.get('for_sale') if se else None

        d['dynadot_price'] = dy.get('price') if (dy and str(dy.get('for_sale_type') or '').lower() in ('buy now', 'buy now (bin)', 'make offer', 'make offer (bin)')) else None
        d['dynadot_status'] = dy.get('verify_status') if dy else None

        d['unstoppable_price'] = ud.get('price') if ud else None
        d['unstoppable_min_offer'] = ud.get('min_offer') if ud else None
        d['unstoppable_status'] = ud.get('listing_status') if ud else None
        # Explicit listing flag for the frontend (badges / charts / search):
        # a ud_sync row with an active or pending status (the live UD API
        # reports 'open' for a live listing and 'pending*'/ 'external' for a
        # no-transfer listing awaiting TXT verification), a marketplace_
        # listings row ('Unstoppable') Active/Pending, or the marketplaces
        # token with a live price.
        _ml_ud = ml_ud_map.get(d['id'])
        _ud_status = str(ud.get('listing_status') or '').lower() if ud else ''
        _mp_tokens = {str(t).strip().lower()
                      for t in str(d.get('marketplaces') or '').split(',') if str(t).strip()}
        _ml_ud_status = str((_ml_ud or {}).get('listing_status') or '').lower()
        d['unstoppable_listed'] = bool(
            _ud_status in ('active', 'listed', 'open', 'pending', 'external', '1')
            or _ud_status.startswith(('active', 'open', 'listed', 'pending', 'external', 'verification'))
            or _ml_ud_status.startswith(('act', 'pen'))
            or ('unstoppable' in _mp_tokens
                and d['unstoppable_price'] is not None
                and float(d['unstoppable_price'] or 0) > 0)
        )

        # Raw presence in each *_sync (lets the Drift Detector distinguish
        # "row present without an active price" from "absent from the mirror").
        d['mp_sync_presence'] = {
            'afternic': bool(af), 'sellerhub': bool(sh), 'atom': bool(at),
            'sedo': bool(se), 'dynadot': bool(dy), 'unstoppable': bool(ud)
        }

        d['pm_synced'] = bool(pm and pm.get('catchall_enabled'))
        if pm:
            pm_passes = [bool(pm.get('passes_mx')), bool(pm.get('passes_spf')),
                         bool(pm.get('passes_dkim')), bool(pm.get('passes_dmarc'))]
            d['pm_dns'] = {
                'in_purelymail': bool(pm.get('catchall_enabled')),
                'passes_mx': pm_passes[0],
                'passes_spf': pm_passes[1],
                'passes_dkim': pm_passes[2],
                'passes_dmarc': pm_passes[3],
                'fully_healthy': all(pm_passes),
                'last_synced_at': pm.get('last_synced_at'),
            }
        else:
            d['pm_dns'] = None
        d['offers_count'] = of_info['count']
        d['max_offer'] = of_info['max']
        d['total_renewal_cost'] = rc_map.get(d['id'], 0.0)
        d['renewal_cost_years'] = rc_years_map.get(d['id'], [])
        d['offers_list'] = offers_list_map.get(d['id'], [])
        d['sale_info'] = sale_map.get(d['id'])
        # DNRater external valuation (on-demand connector): explicit
        # projection so the API payload keeps the keys even on a database
        # predating the ALTER migration above.
        d.setdefault('dnrater_bin_usd', None)
        d.setdefault('dnrater_estimated_at', None)
        d.setdefault('dnrater_note', None)
        domains.append(d)

    # HONEST counting: a domain counts as "synced/listed" only if it has an
    # active price in the mirror (a row priced 0 = listing without price = not sellable).
    def _priced_count(m, cols):
        n = 0
        for r in m.values():
            for col in cols:
                if float(r.get(col) or 0) > 0:
                    n += 1
                    break
        return n

    sync_counts = {
        'afternic': _priced_count(af_map, ('buynow_price',)),
        'sellerhub': _priced_count(sh_map, ('bin_price',)),
        'atom': _priced_count(at_map, ('full_price', 'selling_price')),
        'sedo': _priced_count(se_map, ('price',)),
        'dynadot': _priced_count(dy_map, ('price',)),
        # Unstoppable: union of the ud_sync mirror AND the external
        # marketplace_listings ('Unstoppable') rows, via the per-domain
        # unstoppable_listed flag computed above (fixes the undercount of
        # domains listed externally without a ud_sync row).
        'unstoppable': sum(1 for x in domains if x.get('unstoppable_listed')),
        'purelymail': len(pm_map),
    }

    # Dynamic Alerts Center: only alerts NEWER than the last visit to the
    # center are returned (watermark); 0 notifications until new ones arrive.
    alerts = []
    _since = (alerts_since or '').strip() or None
    _p = (_since,) if _since else ()
    for r in cursor.execute(
        "SELECT o.id, d.domain_name, o.amount, o.source, o.created_at FROM offers o JOIN domains d ON d.id = o.domain_id"
        + (" WHERE o.created_at > ?" if _since else "")
        + " ORDER BY o.id DESC LIMIT 10", _p
    ).fetchall():
        alerts.append({
            'type': 'offer',
            'title': f"Offer received on {r['domain_name']}: ${float(r['amount'] or 0):,.0f}",
            'subtitle': f"Source: {r['source']} - {str(r['created_at'] or '')[:16].replace('T', ' ')}",
            'severity': 'emerald',
            'ref_ts': str(r['created_at'] or '')
        })
    for r in cursor.execute(
        "SELECT id, domain, action, ts, status FROM assistant_actions"
        + (" WHERE status = 'pending' AND ts > ?" if _since else " WHERE status = 'pending'")
        + " ORDER BY id DESC LIMIT 10", _p
    ).fetchall():
        alerts.append({
            'type': 'assistant_action',
            'title': f"AI action pending (#{r['id']}) - {r['action']}",
            'subtitle': f"Target: {r['domain']} - {str(r['ts'] or '')[:16].replace('T', ' ')}",
            'severity': 'purple',
            'ref_ts': str(r['ts'] or '')
        })
    for r in cursor.execute(
        "SELECT domain_name, expiry_date, tier, notified_at FROM expiry_alerts"
        + (" WHERE notified_at > ?" if _since else "")
        + " ORDER BY id DESC LIMIT 15", _p
    ).fetchall():
        alerts.append({
            'type': 'expiry',
            'title': f"Expiry alert ({r['tier']}) - {r['domain_name']}",
            'subtitle': f"Expiry date: {r['expiry_date']} - notified on {str(r['notified_at'] or '')[:10]}",
            'severity': 'rose' if r['tier'] in ('EXP', 'T1', 'T7') else 'amber',
            'ref_ts': str(r['notified_at'] or '')
        })
    alerts.sort(key=lambda a: a.get('ref_ts') or '', reverse=True)

    return domains, sync_counts, alerts


# ============ UI PREFERENCES ============



# ============ CRM DOMAIN ASSISTANT (agent IA conversationnel) ============
# Phase A: read-only (8 tools). Phase B: writes with confirmation.
# The agent init is at the bottom of the module (after the clients) via assistant.init().



PRICE_HISTORY_FIELDS = ('min_offer', 'floor_price', 'buy_now_price', 'target_price')

def _record_price_history(conn, domain_id, domain_name, old_prices, new_prices, source='manual'):
    """Traces every real change (delta >= 0.005) of the 4 prices in domain_price_history.
    old_prices / new_prices: field -> value dicts (None = field absent from the batch;
    an old None is reported as 0.0). Best-effort: NEVER raises an exception
    (never blocks the main write)."""
    try:
        changed = []
        for f in PRICE_HISTORY_FIELDS:
            if new_prices is None or new_prices.get(f) is None:
                continue
            try:
                new_v = float(new_prices[f])
            except (TypeError, ValueError):
                continue
            old_raw = old_prices.get(f) if old_prices else None
            old_v = 0.0 if old_raw is None else float(old_raw)
            if abs(new_v - old_v) >= 0.005:
                changed.append((f, old_v, new_v))
        if not changed or domain_id is None:
            return
        now_iso = datetime.now().isoformat()
        for field, old_v, new_v in changed:
            conn.execute(
                "INSERT INTO domain_price_history "
                "(domain_id, domain_name, field_name, old_value, new_value, source, changed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (domain_id, domain_name, field, old_v, new_v, source, now_iso)
            )
        conn.commit()
    except Exception as e:
        print(f"[PRICE-HIST] {domain_name}: {e}")


def _norm_ns_set(ns_value):
    """Normalizes an NS list (string 'a,b' or list) into a set of lowercase names."""
    if isinstance(ns_value, str):
        parts = ns_value.split(',')
    elif isinstance(ns_value, (list, tuple)):
        parts = ns_value
    else:
        return set()
    return {str(p).strip().lower() for p in parts if str(p).strip()}


ATOM_PREMIUM_NS = {'ns1.atom.com', 'ns2.atom.com'}


def _detect_parking_mp_from_ns(ns_set):
    """Detects the marketplace serving the parking/sales page via NS delegation."""
    if not ns_set:
        return None
    joined = ','.join(sorted(ns_set))
    if 'afternic.com' in joined:
        return 'afternic'
    if 'sedoparking.com' in joined:
        return 'sedo'
    if 'atom.com' in joined:
        return 'atom'
    return None


def _run_truth_verification(conn, domain):
    """Live verification (ground truth) of the 3 critical states of a domain:
    1) real NS via the registrar API (drift vs DB -> auto correction + audit),
    2) PurelyMail Catch-All (real DNS checks MX/SPF/DKIM/DMARC on the PurelyMail side),
    3) Sales Page (parking NS delegation + Atom Premium requirements).
    Corrects portfolio.db (current_nameservers, purelymail_sync) and returns the report."""
    cursor = conn.cursor()
    clean = (domain.get('domain_name') or '').lower()
    db_ns_str = (domain.get('current_nameservers') or '').strip()
    _, is_on_cf = _cloudflare_locked(cursor, domain['id'])
    report = {
        'domain': clean,
        'checked_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'ns': {'db_before': db_ns_str or None, 'live': None, 'source': None,
               'desync_detected': False, 'synced_now': False},
        'catchall': None,
        'landing': {'parking_mp': None, 'sales_lander': (domain.get('sales_lander') or 'none'),
                    'atom_premium': None, 'alerts': []},
        'errors': []
    }

    # --- 1. Real NS via the registrar API (CF domains are locked: DB = source) ---
    live_list = None
    if is_on_cf:
        report['ns']['source'] = 'Cloudflare (locked, DB = source)'
    else:
        adapter = RegistrarManager.get_adapter(domain.get('registrar') or '')
        if adapter.is_configured():
            try:
                info = adapter.get_domain_info(clean)
                if info.get('success'):
                    cand = [str(n).strip().lower() for n in (info.get('nameservers') or []) if str(n).strip()]
                    if 1 <= len(cand) <= 8 and all('.' in c and ' ' not in c for c in cand):
                        live_list = cand
                        report['ns']['source'] = f"{adapter.name} API (live)"
            except Exception as e:
                report['errors'].append(f"NS live: {str(e)[:160]}")
        else:
            report['ns']['source'] = f"API {domain.get('registrar') or '-'} not configured"
    if live_list:
        report['ns']['live'] = ','.join(live_list)
        db_set = _norm_ns_set(db_ns_str)
        live_set = _norm_ns_set(live_list)
        if db_set and db_set != live_set:
            report['ns']['desync_detected'] = True
            cursor.execute("UPDATE domains SET current_nameservers = ? WHERE id = ?",
                           (report['ns']['live'], domain['id']))
            conn.commit()
            audit_dns(conn, domain['id'], 'ns_drift_synced', 'registrar',
                      {'from': db_ns_str, 'to': report['ns']['live']}, 'success')
            report['ns']['synced_now'] = True

    # --- 2. Catch-All: real DNS checks (MX/SPF/DKIM/DMARC) on the PurelyMail side ---
    # IMPORTANT: the PurelyMail dnsSummary is CACHED (last recheck performed).
    # For ground truth, force a recheckDns, wait for the re-resolution,
    # then re-read. (Live proof example.com: summary said "all OK" while the Atom
    # zone contained no MX/SPF/DKIM/DMARC record at all - recheck forced: all KO.)
    if PURELYMAIL.is_configured():
        try:
            try:
                PURELYMAIL.recheck_domain_dns(clean)
                time.sleep(6)
            except Exception as e:
                report['errors'].append(f"PurelyMail recheck: {str(e)[:120]}")
            aud = PURELYMAIL.audit_domain_dns_health(clean)
            passes = {
                'mx': bool(aud.get('passes_mx')),
                'spf': bool(aud.get('passes_spf')),
                'dkim': bool(aud.get('passes_dkim')),
                'dmarc': bool(aud.get('passes_dmarc')),
            }
            in_pm = bool(aud.get('in_purelymail'))
            cursor.execute("""
                INSERT INTO purelymail_sync (domain_name, passes_mx, passes_spf, passes_dkim, passes_dmarc, catchall_enabled, last_synced_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(domain_name) DO UPDATE SET
                    passes_mx = excluded.passes_mx,
                    passes_spf = excluded.passes_spf,
                    passes_dkim = excluded.passes_dkim,
                    passes_dmarc = excluded.passes_dmarc,
                    catchall_enabled = excluded.catchall_enabled,
                    last_synced_at = excluded.last_synced_at
            """, (clean, int(passes['mx']), int(passes['spf']), int(passes['dkim']),
                  int(passes['dmarc']), int(in_pm), report['checked_at']))
            conn.commit()
            report['catchall'] = {
                'in_purelymail': in_pm,
                'passes': passes,
                'fully_healthy': bool(aud.get('fully_healthy')),
                'missing': [f"{m.get('type')} {m.get('host')}" for m in (aud.get('missing_records') or []) if isinstance(m, dict)],
                'target': domain.get('catchall_target') or '',
                'verified_at': report['checked_at'],
            }
            if in_pm and not aud.get('fully_healthy'):
                missing_checks = ', '.join(k.upper() for k, v in passes.items() if not v)
                report['landing']['alerts'].append(
                    f"Catch-All PurelyMail: the rule exists but the DNS check fails ({missing_checks} missing on the current zone) - emails are NOT delivered.")
        except Exception as e:
            report['errors'].append(f"PurelyMail: {str(e)[:160]}")

    # --- 3. Sales Page: parking NS delegation + Atom Premium requirements ---
    live_set = _norm_ns_set(report['ns']['live']) if report['ns']['live'] else set()
    mp = _detect_parking_mp_from_ns(live_set)
    report['landing']['parking_mp'] = mp
    at_row = cursor.execute("SELECT listing_type, status FROM atom_sync WHERE domain_name = ?", (clean,)).fetchone()
    if at_row and str(at_row['listing_type'] or '').lower() == 'premium':
        rep_premium = {'status': at_row['status'], 'ns_ok': None}
        if live_set:
            rep_premium['ns_ok'] = bool(live_set & ATOM_PREMIUM_NS)
            if not rep_premium['ns_ok']:
                report['landing']['alerts'].append(
                    f"Atom Premium listing but real NS = {report['ns']['live']}: the Premium page is not served (ns1/ns2.atom.com required).")
        report['landing']['atom_premium'] = rep_premium
    lander = str(domain.get('sales_lander') or 'none').lower()
    if mp and lander not in ('none', '') and lander != mp:
        report['landing']['alerts'].append(
            f"Stored sales page = {lander} but the zone is delegated to {mp} (real NS): the page actually served is the one from {mp}.")
    return report


# ============ DOMAIN NAME VALIDATION (security audit 2026-10-18) ============
def normalize_domain_name(raw):
    """Normalizes (trim + lowercase) and validates a domain name.
    Returns the normalized name, or None if invalid.
    Rules: alphanumeric ASCII labels + hyphens (not at start/end), 1-63 chars/label,
    alphabetic TLD 2-24 chars, no double dots, 253 chars max in total.
    Existing behavior preserved: a bare label "mybrand" becomes "mybrand.com"."""
    n = (raw or '').strip().lower()
    if not n or len(n) > 253:
        return None
    if any(ch.isspace() for ch in n):
        return None
    if '..' in n or n.startswith('.') or n.endswith('.'):
        return None
    parts = n.split('.')
    if len(parts) < 2:
        parts = parts + ['com']
    for p in parts:
        if not re.fullmatch(r'[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?', p):
            return None
    if len(parts[-1]) < 2 or not parts[-1].isalpha():
        return None
    return '.'.join(parts)


# ==============
# ACQUISITION CENTER 2026 (2026-11-08)
# 3-mode acquisition hub: live RDAP/registrar lookup + discovery of
# new purchases at the registrars + single/batch add with
# auto-calibration of the 4 prices and a 1-click onboarding pipeline
# (5 TXT + 5 marketplaces + PurelyMail Catch-All + Sales Page HTTPS).
# Endpoints lookup / discover / check_existing = 100% READ-ONLY.
# ==============

def _renewal_cost_for_tld(tld, conn=None):
    """Computes the TLD renewal cost directly from portfolio.db (domains / renewal_costs / app_settings)."""
    norm_tld = str(tld or '').strip().lower()
    if norm_tld and not norm_tld.startswith('.'):
        norm_tld = '.' + norm_tld
    own = conn is None
    if own:
        conn = get_db()
    try:
        row = conn.execute(
            "SELECT AVG(renewal_cost) FROM domains WHERE lower(tld) = ? AND renewal_cost > 0",
            (norm_tld,)
        ).fetchone()
        if row and row[0]:
            return round(float(row[0]), 2)
        return _get_financial_defaults(conn)['defaultRenewalCostUsd']
    except Exception:
        return _get_financial_defaults(conn)['defaultRenewalCostUsd']
    finally:
        if own:
            conn.close()


def _round_half_up(x):
    """Commercial rounding (half up, values >= 0) = JS Math.round semantics."""
    return int(float(x) + 0.5)


def _calibrate_prices(buy_now, conn=None):
    """Auto-calibration formula (BATCH-1 canonical matrix): from the Buy Now
    price, computes Target / Floor / Min Offer and GUARANTEES:
        0 < min_offer <= floor_price <= target_price <= buy_now
    Target = 80% of BIN, Floor = 55% of BIN, Min Offer = 30% of BIN, all
    clamped so the canonical order always holds ($20 floor for Floor and
    Min Offer when the rounded BIN is at least $20)."""
    try:
        b = float(buy_now)
    except (TypeError, ValueError):
        return None, None, None
    if b <= 0:
        return None, None, None
    if b < 20:
        b_cap = round(b, 2)
        if b_cap <= 0:
            b_cap = b
        return b_cap, b_cap, b_cap
    bi = _round_half_up(b)
    floor = min(bi, max(20, _round_half_up(b * 0.55)))
    target = min(bi, max(floor, _round_half_up(b * 0.80)))
    min_offer = min(floor, max(20, _round_half_up(b * 0.30)))
    return target, floor, min_offer


def _validate_price_invariant(min_o, flr, bin_p, tgt):
    """Financial invariant (BATCH-1 canonical order - signature unchanged):
    among the non-None values provided,
    min_offer <= floor_price <= target_price <= buy_now_price.
    Returns (True, None) if coherent, else (False, clear message)."""
    prev_key, prev_val = None, None
    for k, v in (('min_offer', min_o), ('floor_price', flr), ('target_price', tgt), ('buy_now_price', bin_p)):
        if v is None:
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            return False, f'{k} must be a number'
        if prev_val is not None and v < prev_val:
            return False, (f"Price invariant violated: {prev_key} ({prev_val:.2f}) must be <= "
                           f"{k} ({v:.2f}) - expected min_offer <= floor_price <= target_price <= buy_now_price")
        prev_key, prev_val = k, v
    return True, None


def _lookup_new_domain_data(domain_name):
    """Live READ-ONLY data for a domain: ICANN RDAP + tests of the
    configured registrars (the live account API wins over RDAP if the domain
    is present there) + Cloudflare detection + TLD renewal cost."""
    tld = '.' + domain_name.split('.')[-1]
    rdap = {'is_registered': None}
    try:
        rdap = RegistrarManager.query_rdap_authority(domain_name) or {'is_registered': None}
    except Exception:
        pass
    rdap_reg = RegistrarManager.normalize_registrar_name(rdap.get('registrar') or '')
    registrar_name = None
    expiration_date = None
    ns_list = []
    try:
        adapters = RegistrarManager.get_all_configured_adapters()
    except Exception:
        adapters = []
    # the adapter matching RDAP is tested first (1 call), then the others
    ordered = sorted(adapters, key=lambda a: 0 if str(a.name).lower() == str(rdap_reg).lower() else 1)
    for ad in ordered:
        try:
            info = ad.get_domain_info(domain_name)
        except Exception:
            continue
        if isinstance(info, dict) and info.get('success') and str(info.get('domain_name') or '').lower() == domain_name:
            registrar_name = ad.name
            expiration_date = info.get('expiration_date')
            ns_list = [n for n in (info.get('nameservers') or []) if n]
            break
    if registrar_name is None and rdap.get('registrar'):
        registrar_name = rdap_reg
    if not expiration_date:
        expiration_date = rdap.get('expiration_date')
    if not ns_list:
        ns_list = rdap.get('nameservers') or []
    final_registrar = registrar_name or rdap_reg or 'Unknown'
    # has_api: a configured adapter for this registrar can push records/NS/301.
    # registrar_in_account: the domain was found in a connected API account.
    has_api = False
    try:
        _ad = RegistrarManager.get_adapter(final_registrar)
        has_api = bool(_ad and _ad.is_configured())
    except Exception:
        has_api = False
    return {
        'domain_name': domain_name,
        'tld': tld,
        'is_registered': rdap.get('is_registered'),
        'registrar': final_registrar,
        'registrar_in_account': bool(registrar_name),
        'has_api': has_api,
        'expiration_date': expiration_date,
        'nameservers': ns_list,
        'is_cloudflare': bool(RegistrarManager.is_cloudflare_ns(ns_list)),
        'renewal_cost': _renewal_cost_for_tld(tld),
    }


def _onboard_new_domain(conn, domain, onb):
    """Post-insertion onboarding pipeline: marketplace listings (the checked ones
    (+ TXT + PurelyMail Catch-All), parking NS switch (if strategy) then
    Sales Page HTTPS (301/native). The internal guards
    (_cloudflare_locked / _omni / _apply_sales_lander) already filter the
    Cloudflare case. Returns {'steps': [...], 'manual': {...}|None, 'parked_via_ns': bool}.
    NEVER raises."""
    steps = []
    manual = None
    parked_via_ns = False
    cursor = conn.cursor()
    _, is_cf = _cloudflare_locked(cursor, domain['id'])
    has_price = domain.get('buy_now_price') is not None

    # (d) TXT + checked marketplaces (+ catch-all) - listings go through the
    # API accounts and stay active even if the zone is switched afterwards.
    if onb.get('list_on_marketplaces') or onb.get('push_txt_verifications'):
        if not has_price:
            steps.append({'step': 'omni_list', 'status': 'skipped',
                          'detail': 'No Buy Now price: TXT + marketplace listing not performed'})
        else:
            try:
                omni = _omni_list_single_domain(
                    conn, domain,
                    target_mps=onb.get('marketplaces'),
                    enable_catchall=bool(onb.get('enable_catchall')) and not is_cf)
                for st in (omni.get('steps') or []):
                    steps.append(st)
                steps.append({'step': 'omni_list', 'status': 'ok' if omni.get('success') else 'warning',
                              'detail': 'Marketplaces: ' + ', '.join(omni.get('marketplaces') or [])})
            except Exception as e:
                steps.append({'step': 'omni_list', 'status': 'failed', 'detail': str(e)[:160]})

    # (e) Parking Nameservers strategy (Afternic 15% / Sedo parking)
    ns_strategy = onb.get('ns_strategy') or 'keep'
    if ns_strategy in ('afternic_ns', 'sedo_ns'):
        mp_key = 'afternic' if ns_strategy == 'afternic_ns' else 'sedo'
        if is_cf:
            steps.append({'step': 'ns_strategy', 'status': 'skipped',
                          'detail': 'Domain on Cloudflare: nameservers STRICTLY locked, NS strategy not applied'})
        else:
            preset_ns = DNS_PRESETS[mp_key]['nameservers']
            adapter = RegistrarManager.get_adapter(domain.get('registrar') or '')
            api_status = (adapter.check_api_status() if (adapter and adapter.is_configured())
                          else {'status': 'not_configured', 'message': 'Registrar API not connected'})
            row = cursor.execute(
                "SELECT base_nameservers, current_nameservers FROM domains WHERE id = ?",
                (domain['id'],)).fetchone()
            base_ns = [n.strip() for n in ((row['base_nameservers'] if row else '') or '').split(',') if n.strip()]
            cur_ns = [n.strip() for n in ((row['current_nameservers'] if row else '') or '').split(',') if n.strip()]
            # Save the current NS for a 1-click rollback (unless already parked)
            if not base_ns and cur_ns and not _parking_marketplace(cur_ns):
                cursor.execute("UPDATE domains SET base_nameservers = ? WHERE id = ?",
                               (','.join(cur_ns), domain['id']))
                conn.commit()
                steps.append({'step': 'base_ns_saved', 'status': 'ok',
                              'detail': 'Current nameservers saved (1-click rollback): ' + ', '.join(cur_ns)})
            pushed, _err = _push_ns(domain, adapter, preset_ns, api_status, steps, 'parking_ns')
            if pushed:
                cursor.execute("UPDATE domains SET current_nameservers = ?, sales_lander = ? WHERE id = ?",
                               (','.join(preset_ns), mp_key, domain['id']))
                mkt = set(m.strip() for m in (domain.get('marketplaces') or '').split(',') if m.strip())
                mkt.add(mp_key)
                cursor.execute("UPDATE domains SET marketplaces = ? WHERE id = ?",
                               (','.join(sorted(mkt)), domain['id']))
                conn.commit()
                parked_via_ns = True
            elif api_status.get('status') != 'ok':
                # No API: the user makes the NS change in their console
                manual = {'ns_afternic': DNS_PRESETS['afternic']['nameservers'],
                          'ns_sedo': DNS_PRESETS['sedo']['nameservers'],
                          'target_ns': preset_ns,
                          'target_mp': mp_key,
                          'deep_link': (adapter.get_deep_link(domain['domain_name']) if adapter else None)}
                steps.append({'step': 'ns_manual', 'status': 'manual',
                              'detail': 'Change the Nameservers in the registrar console to: ' +
                                        ' / '.join(preset_ns) +
                                        ' (zone replaced: catch-mail + other marketplaces TXT suspended on this domain)'})
            # 'failed': step already detailed by _push_ns, nothing is applied
    elif ns_strategy == 'manual':
        lander = str(domain.get('sales_lander') or 'afternic')
        if lander not in SALES_LANDER_KEYS or lander == 'none':
            lander = 'afternic'
        try:
            fwd = _build_lander_redirect_url(lander, domain['domain_name'], conn)
        except Exception:
            fwd = None
        adapter = RegistrarManager.get_adapter(domain.get('registrar') or '')
        manual = {'forward_url': fwd,
                  'forward_lander': lander,
                  'ns_afternic': DNS_PRESETS['afternic']['nameservers'],
                  'ns_sedo': DNS_PRESETS['sedo']['nameservers'],
                  'deep_link': (adapter.get_deep_link(domain['domain_name']) if adapter else None)}
        steps.append({'step': 'manual_values', 'status': 'manual',
                      'detail': 'Manual Sales Page: copy the 301 value or the proposed nameservers in the registrar console, then click "Verify" here'})

    # (f) Sales Page HTTPS (301 / native page) - not applicable if the zone is
    # switched to parking NS (the page is served by the parking).
    if onb.get('apply_https_lander') and not is_cf and not parked_via_ns:
        lander = str(domain.get('sales_lander') or '').strip()
        if lander in SALES_LANDER_KEYS and lander != 'none':
            if not has_price:
                steps.append({'step': 'https_lander', 'status': 'skipped',
                              'detail': 'No Buy Now price: Sales Page not performed'})
            else:
                try:
                    _ok_l, steps_l, _err_l = _apply_sales_lander_for_domain(conn, domain, lander)
                    steps.extend(steps_l or [])
                except Exception as e:
                    steps.append({'step': 'https_lander', 'status': 'failed', 'detail': str(e)[:160]})
    try:
        conn.commit()
    except Exception:
        pass
    return {'steps': steps, 'manual': manual, 'parked_via_ns': parked_via_ns}


def _process_add_domain_spec(conn, spec, onb, dry_run):
    """Processes ONE entry of the acquisition batch. dry_run=True: zero writes
    (neither DB nor API - live read-only detection included for the preview).
    Returns the per-domain report."""
    rep = {'domain_name': None, 'status': 'error', 'error': None, 'steps': [], 'plan': None}
    dn = normalize_domain_name(spec.get('domain_name') or '')
    if not dn:
        rep['error'] = 'Invalid domain name'
        return rep
    rep['domain_name'] = dn
    tld = '.' + dn.split('.')[-1]
    cursor = conn.cursor()
    if cursor.execute("SELECT id FROM domains WHERE domain_name = ?", (dn,)).fetchone():
        rep['status'] = 'duplicate'
        rep['error'] = 'Already present in portfolio.db'
        return rep

    def _num(v):
        try:
            return None if v in (None, '') else float(v)
        except (TypeError, ValueError):
            return None

    bin_p = _num(spec.get('buy_now_price'))
    floor_p = _num(spec.get('floor_price'))
    min_p = _num(spec.get('min_offer'))
    target_p = _num(spec.get('target_price'))
    # Auto-calibration formula (BIN provided alone) + invariant guarantee (4 prices provided)
    if bin_p is not None and bin_p > 0:
        cal_t, cal_f, cal_m = _calibrate_prices(bin_p)
        if target_p is None or float(target_p) <= 0:
            target_p = cal_t
        if floor_p is None or float(floor_p) <= 0:
            floor_p = cal_f
        if min_p is None or float(min_p) <= 0:
            min_p = cal_m
        b_cap = round(float(bin_p), 2)
        if b_cap <= 0:
            b_cap = float(bin_p)
        floor_p = max(0.0, float(floor_p))
        min_p = max(0.0, float(min_p))
        target_p = max(0.0, float(target_p))
        floor_p = min(floor_p, b_cap)
        min_p = min(min_p, floor_p)
        # BATCH-1 canonical: Target stays inside [floor, BIN].
        target_p = min(target_p, b_cap)
        target_p = max(target_p, floor_p)
    else:
        if min_p is not None:
            min_p = max(0.0, float(min_p))
        if floor_p is not None:
            floor_p = max(0.0, float(floor_p))
            if min_p is not None and min_p > floor_p:
                min_p = floor_p
        if target_p is not None:
            target_p = max(0.0, float(target_p))
            if floor_p is not None and target_p < floor_p:
                target_p = floor_p
            if min_p is not None and target_p < min_p:
                min_p = target_p

    registrar = str(spec.get('registrar') or '').strip() or 'Other'
    category = str(spec.get('category') or '').strip() or 'Brandable'
    decision = str(spec.get('jev_decision') or 'REVIEW').strip().upper()
    if decision not in ('RENEW', 'DROP', 'REVIEW', 'N/A'):
        decision = 'REVIEW'
    try:
        confidence = float(spec.get('jev_confidence') or 0.5)
    except (TypeError, ValueError):
        confidence = 0.5
    purchase = _num(spec.get('purchase_cost')) or 0.0
    renewal = _num(spec.get('renewal_cost')) or _renewal_cost_for_tld(tld)
    lander = str(spec.get('sales_lander') or 'auto').strip().lower()
    ns_strategy = onb.get('ns_strategy') or 'keep'
    if ns_strategy == 'afternic_ns':
        # Zone delegated to the Afternic NS: the sales page IS the Afternic parking
        lander = 'afternic'
    elif ns_strategy == 'sedo_ns':
        lander = 'sedo'
    elif lander == 'auto':
        lander = 'spaceship' if registrar.lower() == 'spaceship' else 'afternic'
    if lander not in SALES_LANDER_KEYS:
        lander = 'none'
    rep['plan'] = {'buy_now_price': bin_p, 'floor_price': floor_p, 'min_offer': min_p,
                   'target_price': target_p, 'registrar': registrar, 'category': category,
                   'jev_decision': decision, 'jev_confidence': confidence,
                   'purchase_cost': purchase, 'renewal_cost': renewal, 'sales_lander': lander}

    if dry_run:
        rep['status'] = 'dry_run'
        try:
            live = _lookup_new_domain_data(dn)
            rep['plan']['detected_registrar'] = live['registrar']
            rep['plan']['expiration_date'] = live['expiration_date']
            rep['plan']['is_cloudflare'] = live['is_cloudflare']
            rep['plan']['nameservers'] = live['nameservers']
        except Exception:
            pass
        return rep

    # --- INSERT (status 'Actif') ---
    # expiration_date + current_nameservers provided by the spec are recorded at
    # insertion time; the live sync (step c) can still enrich them if it returns
    # values.
    expiration_date = (spec.get('expiration_date') or '').strip() or None
    current_nameservers = (spec.get('current_nameservers') or '').strip()
    cursor.execute('''
        INSERT INTO domains (domain_name, tld, category, jev_decision, jev_confidence, renewal_cost,
                             buy_now_price, floor_price, min_offer, target_price, purchase_cost,
                             status, registrar, notes, sales_lander, api_synced,
                             expiration_date, current_nameservers)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Actif', ?, ?, ?, 0, ?, ?)
    ''', (dn, tld, category, decision, confidence, renewal,
          bin_p, floor_p, min_p, target_p, purchase,
          registrar, str(spec.get('notes') or ''), lander,
          expiration_date, current_nameservers))
    conn.commit()
    domain_id = cursor.lastrowid
    rep['status'] = 'added'
    rep['id'] = domain_id
    # NS lock requested in the assistant (forbids any later automatic NS switch)
    if spec.get('ns_locked') in (1, True, '1', 'true'):
        cursor.execute("UPDATE domains SET ns_locked = 1 WHERE id = ?", (domain_id,))
        conn.commit()

    # Year 1 in renewal_costs if purchase_cost > 0
    if purchase and purchase > 0:
        try:
            cursor.execute(
                "INSERT INTO renewal_costs (domain_id, year_number, cost, currency, note, created_at) "
                "VALUES (?, 1, ?, 'USD', ?, ?)",
                (domain_id, purchase, 'Purchase (year 1)', datetime.now().isoformat()))
            conn.commit()
        except Exception:
            pass

    # --- (c) Registrar sync: expiration + Nameservers + Cloudflare lock ---
    if onb.get('sync_registrar'):
        try:
            live = _lookup_new_domain_data(dn)
            upds = []
            if live['expiration_date']:
                upds.append(('expiration_date', live['expiration_date']))
            if live['nameservers']:
                upds.append(('current_nameservers', ','.join(live['nameservers'])))
            if live['is_cloudflare']:
                upds.append(('dns_provider', 'Cloudflare'))
                if spec.get('ns_locked') is None:
                    upds.append(('ns_locked', 1))
            for col, val in upds:
                cursor.execute("UPDATE domains SET %s = ? WHERE id = ?" % col, (val, domain_id))
            conn.commit()
            rep['steps'].append({'step': 'sync_registrar', 'status': 'ok',
                                 'detail': 'Expiration %s | %d NS | Cloudflare=%s' % (
                                     live['expiration_date'] or 'n/a', len(live['nameservers']),
                                     'YES' if live['is_cloudflare'] else 'no')})
        except Exception as e:
            rep['steps'].append({'step': 'sync_registrar', 'status': 'warning', 'detail': str(e)[:140]})

    # --- (d)+(e)+(f) external onboarding (listing + TXT + catch-all + NS parking + lander) ---
    try:
        row = cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
        domain = row_to_dict(row)
        onb_res = _onboard_new_domain(conn, domain, onb)
        rep['steps'].extend(onb_res.get('steps') or [])
        if onb_res.get('manual'):
            rep['manual'] = onb_res['manual']
        if onb_res.get('parked_via_ns'):
            rep['parked_via_ns'] = True
    except Exception as e:
        rep['steps'].append({'step': 'onboarding', 'status': 'failed', 'detail': str(e)[:160]})
    return rep


# ============ PUBLIC SALES (other domainers - NameBio / web) ============
# Tracking of sales ALREADY CLOSED by other domainers, found on NameBio
# or the web (market benchmarking). NEVER touches the portfolio or
# domain_sales (your personal sales).
MARKET_SOURCES = ('namebio', 'web')
MARKET_PLATFORMS = ('Afternic', 'Sedo', 'Atom', 'Dan', 'GoDaddy', 'Dynadot',
                    'Porkbun', 'Spaceship', 'Namecheap', 'Sav', 'BrandBucket',
                    'Private (direct)')


# ============ POST-EXPIRATION LIFECYCLE (registry life cycle after expiration) ============
# Expiration (J0) -> Auto-Renew Grace (0-45 d) -> Redemption (30 d, paid) ->
# Pending Delete (5 d) -> Released (anyone can register it).
# RULE: Restore is allowed ONLY when "Recovery = Yes"
# (expiration / auto_renew_grace / redemption). Pending Delete and Released = forbidden.
GRACE_PERIOD_DAYS = 45
REDEMPTION_PERIOD_DAYS = 30
PENDING_DELETE_DAYS = 5


def _expiry_lifecycle_stage(expiration_iso, rdap=None):
    """Computes the post-expiration lifecycle stage of a domain.
    rdap: dict from RegistrarManager.query_rdap_authority (source of truth when available,
    otherwise heuristic by days since expiration). Makes NO network call.
    Returns {'stage', 'recoverable', 'label', 'recover_label', 'detail'}."""
    exp = None
    if expiration_iso:
        try:
            exp = datetime.strptime(str(expiration_iso)[:10], '%Y-%m-%d').date()
        except (ValueError, TypeError):
            exp = None
    statuses = []
    if isinstance(rdap, dict):
        st = rdap.get('statuses')
        if isinstance(st, (list, tuple)):
            statuses = [str(s).lower() for s in st]
    today = date.today()
    # 1) RDAP live available = source of truth for the registry stages.
    if isinstance(rdap, dict) and rdap.get('status') not in (None, 'UNKNOWN'):
        if 'pendingdelete' in statuses:
            return {'stage': 'pending_delete', 'recoverable': False,
                    'label': 'Pending Delete (5 d)', 'recover_label': 'No',
                    'detail': 'Pending Delete - registry deletion imminent, recovery impossible'}
        if 'redemptionperiod' in statuses:
            return {'stage': 'redemption', 'recoverable': True,
                    'label': 'Redemption (30 d)', 'recover_label': 'Yes (paid)',
                    'detail': 'Redemption - recovery possible with paid restoration'}
        if rdap.get('is_registered') is False:
            return {'stage': 'released', 'recoverable': False,
                    'label': 'Released', 'recover_label': 'No',
                    'detail': 'Released - domain freed from the registry, anyone can register it'}
        if rdap.get('is_registered') is True:
            live_exp = str(rdap.get('expiration_date') or '')[:10]
            if live_exp and live_exp >= today.isoformat():
                return {'stage': 'renewed', 'recoverable': True,
                        'label': 'Renewed', 'recover_label': 'Yes',
                        'detail': 'Renewed (live expiration %s)' % live_exp}
            return {'stage': 'auto_renew_grace', 'recoverable': True,
                    'label': 'Auto-Renew Grace (0-45 d)', 'recover_label': 'Yes',
                    'detail': 'Grace period at the registrar (RDAP) - recovery possible depending on the registrar'}
    # 2) Days-based heuristic (RDAP absent/unreachable).
    if exp is None:
        return {'stage': 'unknown', 'recoverable': True, 'label': 'Undetermined',
                'recover_label': '-', 'detail': 'Stage undetermined (no date, RDAP not verified)'}
    if exp >= today:
        return {'stage': 'active', 'recoverable': True, 'label': 'Active (not expired)',
                'recover_label': '-', 'detail': 'Not expired'}
    days = (today - exp).days
    if days <= GRACE_PERIOD_DAYS:
        return {'stage': 'auto_renew_grace', 'recoverable': True,
                'label': 'Auto-Renew Grace (0-45 d)', 'recover_label': 'Yes',
                'detail': 'Auto-Renew Grace - J+%d - recovery possible depending on the registrar' % days}
    if days <= GRACE_PERIOD_DAYS + REDEMPTION_PERIOD_DAYS:
        return {'stage': 'redemption', 'recoverable': True,
                'label': 'Redemption (30 d)', 'recover_label': 'Yes (paid)',
                'detail': 'Redemption - J+%d - paid restoration' % days}
    if days <= GRACE_PERIOD_DAYS + REDEMPTION_PERIOD_DAYS + PENDING_DELETE_DAYS:
        return {'stage': 'pending_delete', 'recoverable': False,
                'label': 'Pending Delete (5 d)', 'recover_label': 'No',
                'detail': 'Pending Delete - J+%d - recovery impossible (release in a few days)' % days}
    return {'stage': 'released', 'recoverable': False,
            'label': 'Released', 'recover_label': 'No',
            'detail': 'Released - J+%d - domain freed, anyone can register it' % days}


def _verify_live_renewal_for_restore(domain_name, arch_exp_str=None, registrar=''):
    """BATCH-3: live renewal verification BEFORE restoring an archived domain.

    Interrogates the registrar API (UD_MARKET for Unstoppable Domains,
    otherwise the configured registrar adapter) AND the RDAP authority, and
    keeps the most RECENT live expiration date among the authoritative
    sources that answered.

    Returns (ok, live_exp_str, live_exp_dt, sources). ok=True ONLY when:
      1. live_exp_dt is valid and strictly in the future
         ((live_exp_dt - today).days > 0), AND
      2. when an archived expiration date existed AND the domain had actually
         expired (archived date in the past - the renewal scenario), the live
         date is strictly newer (live_exp_dt > arch_exp_dt): the renewal has
         really changed the expiration. For a pre-expiration deletion the
         archived date is in the future and equality is accepted (the domain
         is still active at the registry).
    Best-effort: every source failure is captured (the source simply did not
    answer); this function NEVER raises."""
    live_candidates = []  # (date, source_label)
    sources = []
    reg = (registrar or '').strip()
    is_ud = reg.lower() in ('unstoppable domains', 'unstoppable', 'ud')
    # 1) registrar API (or UD_MARKET for the .crypto-style namespaces)
    try:
        if is_ud:
            info = UD_MARKET.get_domain_info(domain_name) or {}
            src_label = 'UD_MARKET'
        else:
            adapter = RegistrarManager.get_adapter(reg)
            if adapter is not None and adapter.is_configured():
                info = adapter.get_domain_info(domain_name)
                src_label = getattr(adapter, 'name', 'registrar')
            else:
                info, src_label = None, 'registrar (not configured)'
        if isinstance(info, dict) and info.get('success'):
            d_exp = _parse_expiry(info.get('expiration_date'))
            if d_exp is not None:
                live_candidates.append((d_exp, src_label))
            sources.append(src_label)
    except Exception as e:
        sources.append('registrar_error:%s' % str(e)[:80])
    # 2) RDAP authority (registry truth)
    try:
        rdap = RegistrarManager.query_rdap_authority(domain_name)
        if isinstance(rdap, dict):
            d_exp = _parse_expiry(rdap.get('expiration_date'))
            if d_exp is not None:
                live_candidates.append((d_exp, 'RDAP'))
            sources.append('RDAP')
    except Exception as e:
        sources.append('rdap_error:%s' % str(e)[:80])
    if not live_candidates:
        return False, None, None, sources
    live_exp_dt, _label = max(live_candidates, key=lambda t: t[0])
    live_exp_str = live_exp_dt.isoformat()
    today = date.today()
    ok = (live_exp_dt - today).days > 0
    if ok and arch_exp_str:
        arch_dt = _parse_expiry(arch_exp_str)
        if arch_dt is not None and arch_dt < today and not (live_exp_dt > arch_dt):
            ok = False  # renewed? no: the live date has not changed since archiving
    return ok, live_exp_str, live_exp_dt, sources


def _archive_domain_before_purge(conn, domain_id, archive_type='deleted', reason='deleted_manual'):
    """Full snapshot of the domains row (+ renewal_costs renewal totals)
    into deleted_domains_archive BEFORE any purge. Best-effort: NEVER blocks the purge.
    archive_type computed: 'dropped' if 'expired' appears in reason, else 'deleted'.
    NB: no registration date is tracked in domains -> registration_date = None."""
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not row:
            return None
        snap = row_to_dict(row)
        try:
            r = cursor.execute(
                "SELECT COALESCE(SUM(cost), 0) FROM renewal_costs WHERE domain_id = ?", (domain_id,)
            ).fetchone()
            snap['total_renewal_costs'] = float(r[0] or 0)
        except Exception:
            snap['total_renewal_costs'] = 0.0
        reason_s = str(reason or '')
        atype = 'dropped' if 'expired' in reason_s.lower() else 'deleted'
        if atype not in ('deleted', 'dropped'):
            atype = archive_type if archive_type in ('deleted', 'dropped') else 'deleted'
        # Lifecycle stage + recoverability at the moment of archiving
        # (restore gate: only the "Recovery = Yes" stages).
        stage_info = _expiry_lifecycle_stage(snap.get('expiration_date'))
        cursor.execute(
            "INSERT INTO deleted_domains_archive (original_domain_id, domain_name, tld, registrar, "
            "purchase_cost, renewal_cost, last_buy_now_price, registration_date, expiration_date, "
            "archive_type, reason, snapshot_json, archived_at, lifecycle_stage, recoverable) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (domain_id, snap.get('domain_name'), snap.get('tld'), snap.get('registrar'),
             float(snap.get('purchase_cost') or 0), float(snap.get('renewal_cost') or 0),
             float(snap.get('buy_now_price') or 0) or None,
             None, snap.get('expiration_date'),
             atype, reason_s[:200], json.dumps(snap, default=str),
             datetime.now().isoformat(),
             stage_info['stage'], 1 if stage_info['recoverable'] else 0)
        )
        conn.commit()
        return atype
    except Exception as e:
        print(f"[ARCHIVE] domain_id={domain_id}: {e}")
        return None


def _cascade_delist_everywhere(conn, domain_id, domain_name, reason="delist", exclude_mp=None,
                               delete_local_domain=False):
    """UNIVERSAL DELIST CASCADE - central engine of the exit lifecycle (sold/expired/deleted).

    Removes the domain from the 5 marketplaces (Afternic, Spaceship SellerHub, Atom, Sedo, Dynadot v2)
    + PurelyMail (Catch-All rules + domain), BEST-EFFORT: each step captures its
    exceptions (a 404 = 'already absent' = ok) and NEVER blocks the rest.
    Then cleans the 6 local mirror tables (afternic/sellerhub/atom/sedo/dynadot/purelymail_sync)
    HONESTLY: the mirrors + 'marketplaces' tokens + Active listing rows of the marketplaces
    whose remote delist FAILED (or is pending a manual Premium 30-day removal)
    are preserved (the domain is still listed there);
    and, if delete_local_domain=True, purges the domain + its linked tables from portfolio.db
    (the purge itself always completes - the failures stay visible in the report);
    otherwise marks it cleanly as sold (marketplaces='' except the kept tokens,
    sales_lander='', catchall_status='Disabled', marketplace_listings -> 'Sold'
    except the kept ones, expiry_alerts cleared).
    Best-effort traceable DNS cleanup runs before the local cleanup: the
    marketplace verification TXTs of the no-longer-listed marketplaces are
    removed and the stale web-lander records (A/CNAME/URL301/REDIRECT_301/FRAME)
    are cleaned on NON-Cloudflare domains only (CF: TXT via the CF API only,
    A/CNAME/NS never touched; ns_locked respected; MX/SPF/DKIM/DMARC always
    preserved; base-NS restore stays with the explicit unpark route).
    Traceability: dns_audit_logs (action_type = f'cascade_delist_{reason}').

    Returns {'reason', 'domain', 'external': {step: status}, 'local': {...}, 'dns': {...},
             'status', 'has_errors': bool, 'failed_marketplaces': [step, ...]}.
    """
    import json as _json
    name = (domain_name or '').strip().lower()
    if delete_local_domain:
        _archive_domain_before_purge(conn, domain_id, reason=reason)
    ext = {}
    _EXCL_MAP = {'afternic': 'afternic', 'sellerhub': 'sellerhub', 'spaceship': 'sellerhub',
                 'atom': 'atom', 'sedo': 'sedo', 'dynadot': 'dynadot', 'unstoppable': 'unstoppable'}
    excl = _EXCL_MAP.get((exclude_mp or '').lower(), (exclude_mp or '').lower())
    _dyn = HUB_DYNADOT if 'HUB_DYNADOT' in globals() else None

    def _step(key, fn):
        try:
            fn()
            ext[key] = 'ok'
        except Exception as e:
            msg = _mask_log_secrets(str(e))
            # Transport / auth / server HTTP errors are NEVER 'already absent':
            # classifying them as ok would let the local cleanup wipe the tokens
            # of a marketplace that still lists the domain (fail-closed).
            if any(k in msg.lower() for k in
                   ('http 401', 'http 403', 'http 408', 'http 429', 'http 5')):
                ext[key] = 'error: %s' % msg[:150]
            # NB: 'send the domain data in an array' (E3101) is NOT an 'already absent'
            # but a Sedo parameter format error - NEVER mask it.
            elif key == 'unstoppable' and (
                isinstance(e, UnstoppableOutsideAccountError)
                or 'outside this account' in msg.lower()
                or 'external unstoppable' in msg.lower()
            ):
                ext[key] = (
                    'manual: External Unstoppable domain (outside this account - '
                    'manual removal required on the Unstoppable dashboard): %s' % msg[:120]
                )
            elif any(k in msg.lower() for k in
                     ('404', 'not found', 'not_found', 'does not exist', 'does_not_exist',
                      'introuvable', "n'existe pas", 'ne fait pas partie',
                      'not a member', 'does not belong', 'not listed', 'unknown domain',
                      'e2104', 'e4101')):
                ext[key] = 'ok (already absent)'
            elif key == 'atom' and any(tok in msg.lower() for tok in (
                'premium', '30 days', '30-day', '30 day', '7 days', '7-day', '7 day',
                'cooldown', 'removal notice'
            )):
                # Premium domain: the 30-day manual removal notice (legacy API text may still
                # mention 7 days notice) is a MANUAL business step and the domain is STILL listed
                # on Atom until the window elapses -> classified 'manual' (not a raw error, and the
                # local mirror/token/listing are preserved - never a silent cleanup).
                ext[key] = ('manual: Premium domain - 30-day manual removal notice required before the '
                            'listing can be deleted (manual step on the Atom dashboard): %s' % msg[:120])
            else:
                ext[key] = 'error: %s' % msg[:150]

    # --- A. External delisting (5 marketplaces + PurelyMail) ---
    if excl == 'afternic':
        ext['afternic'] = 'excluded (source of the sale)'
    elif AFTERNIC.is_configured():
        _step('afternic', lambda: AFTERNIC.delete_listing(name))
    if excl == 'sellerhub':
        ext['sellerhub'] = 'excluded (source of the sale)'
    elif SELLERHUB.is_configured():
        _step('sellerhub', lambda: SELLERHUB.delete_listing(name))
    if excl == 'atom':
        ext['atom'] = 'excluded (source of the sale)'
    elif ATOM.is_configured():
        _atom_cur = conn.cursor()
        try:
            _is_atom_prem = _is_atom_premium_active(_atom_cur, name)
        finally:
            _atom_cur.close()
        if _is_atom_prem:
            ext['atom'] = (
                'manual: Premium domain - 30-day manual removal notice required before the '
                'listing can be deleted (manual step on the Atom dashboard; API remove-domain skipped)'
            )
        else:
            _step('atom', lambda: ATOM.remove_domain(name))
    if excl == 'sedo':
        ext['sedo'] = 'excluded (source of the sale)'
    elif SEDO.is_configured():
        _step('sedo', lambda: SEDO.delete_domain(name))
    if excl == 'dynadot':
        ext['dynadot'] = 'excluded (source of the sale)'
    elif _dyn is not None and _dyn.is_configured():
        _step('dynadot', lambda: _dyn.delete_other_registrar_domain(name))
    if excl == 'unstoppable':
        ext['unstoppable'] = 'excluded (source of the sale)'
    elif UD_MARKET.is_configured():
        def _ud_delist():
            listing = UD_MARKET.get_domain_listing(name)
            if listing and listing.get('id') is not None:
                UD_MARKET.cancel_marketplace_listing(listing['id'])
        _step('unstoppable', _ud_delist)
    if PURELYMAIL.is_configured():
        _step('purelymail_rules', lambda: PURELYMAIL.remove_catchall_rules(name))
        _step('purelymail', lambda: PURELYMAIL.delete_domain(name))

    # --- B. Local cleanup (6 mirror tables + purge/marking of the domain) ---
    # HONEST CLEANUP: the mirrors / marketplaces tokens / listing rows of the
    # marketplaces whose REMOTE delist FAILED are preserved - the domain is
    # still listed there, and wiping the local trace would hide a live listing.
    # Only the successfully delisted steps are cleaned. The failed steps are
    # reported (has_errors + failed_marketplaces) and kept in the audit trace.
    failed_mps = [k for k, v in ext.items() if str(v).startswith('error')]
    # 'manual' marketplaces (Atom Premium 30-day window) are STILL listed
    # remotely: their mirrors / tokens / listings are preserved exactly like
    # the failed ones - the local state must stay honest about the live listing.
    kept_mps = list(dict.fromkeys(failed_mps + [k for k, v in ext.items()
                                                if str(v).startswith('manual')]))
    _MP_TOKEN = {'afternic': 'afternic', 'sellerhub': 'spaceship', 'atom': 'atom',
                 'sedo': 'sedo', 'dynadot': 'dynadot', 'unstoppable': 'unstoppable'}
    _MP_DISPLAY = {'afternic': 'Afternic', 'sellerhub': 'Spaceship', 'atom': 'Atom',
                   'sedo': 'Sedo', 'dynadot': 'Dynadot', 'unstoppable': 'Unstoppable'}
    _MP_MIRROR = {'afternic': 'afternic_sync', 'sellerhub': 'sellerhub_sync',
                  'atom': 'atom_sync', 'sedo': 'sedo_sync', 'dynadot': 'dynadot_sync',
                  'unstoppable': 'ud_sync'}

    # --- B0. Best-effort DNS cleanup (traceable, lock-respecting) ---
    # At sale / delist time: remove the marketplace verification TXT records of
    # the marketplaces the domain is NO LONGER listed on, and the stale web-
    # lander records (A/CNAME/URL301/REDIRECT_301/FRAME) on non-Cloudflare
    # domains. Locks respected: Cloudflare domains only get TXT operations
    # (via the CF API) - A/CNAME/NS are NEVER touched; ns_locked=1 without
    # records_unlocked blocks the non-TXT web cleanup. MX/SPF/DKIM/DMARC are
    # always preserved. Base-NS restoration is NOT done here: it only happens
    # via the explicit unpark route. Every sub-step is best-effort + reported
    # in dns_rep (written to the audit trace below).
    dns_rep = {'txt': [], 'web': 'skipped', 'ns_restore': 'skipped (explicit unpark route only)'}
    try:
        _dcur = conn.cursor()
        _lock_row = _dcur.execute(
            "SELECT registrar, dns_provider, current_nameservers, ns_locked, records_unlocked, "
            "marketplaces FROM domains WHERE id = ?",
            (domain_id,)).fetchone()
        _dcur.close()
        if _lock_row is not None:
            _ns_list = [n.strip() for n in (_lock_row['current_nameservers'] or '').split(',') if n.strip()]
            # DB-only Cloudflare detection (no live find_zone call): the
            # cascade is a best-effort background pass and must never block
            # on a network check. A CF domain missed by the DB flags is
            # harmless here - the registrar calls below are wrapped and
            # simply reported 'manual' when they cannot apply.
            _dns_is_cf = ((str(_lock_row['dns_provider'] or '')).lower() == 'cloudflare'
                          or RegistrarManager.is_cloudflare_ns(_ns_list)
                          or 'cloudflare' in str(_lock_row['registrar'] or '').lower())
            _mp_tokens = {m.strip() for m in (_lock_row['marketplaces'] or '').split(',') if m.strip()}
            _ns_locked = int(_lock_row['ns_locked'] or 0) == 1
            _recs_unlocked = int(_lock_row['records_unlocked'] or 0) == 1
            _adapter = RegistrarManager.get_adapter(_lock_row['registrar'] or '')
            _api_ok = _adapter is not None and _adapter.is_configured()
            # 1) Marketplace verification TXTs of the marketplaces no longer listed
            for _mp_key in ('afternic', 'spaceship', 'atom', 'sedo', 'dynadot', 'unstoppable'):
                if _mp_key in kept_mps:
                    continue  # still listed there: the verification TXT must stay
                if _mp_key not in _mp_tokens:
                    continue  # never listed there: no verification TXT to remove
                _t_cfg = _marketplace_txt(_mp_key)
                if not _t_cfg:
                    continue  # no *_VERIFY_TXT_VALUE configured for this marketplace
                _removed_txt = False
                if _dns_is_cf:
                    if CLOUDFLARE.is_configured():
                        try:
                            CLOUDFLARE.remove_txt_record(name, _t_cfg['host'], _t_cfg['value'])
                            _removed_txt = True
                        except Exception:
                            _removed_txt = False
                elif _api_ok and hasattr(_adapter, 'remove_dns_record'):
                    try:
                        _adapter.remove_dns_record(name, 'TXT', _t_cfg['host'], _t_cfg['value'])
                        _removed_txt = True
                    except Exception:
                        _removed_txt = False
                dns_rep['txt'].append({'mp': _mp_key, 'host': _t_cfg['host'],
                                       'status': 'ok' if _removed_txt else 'manual'})
            # 2) Stale web-lander records (non-Cloudflare only, ns_locked respected)
            if _dns_is_cf:
                dns_rep['web'] = 'skipped (Cloudflare: A/CNAME/NS strictly locked)'
            elif _ns_locked and not _recs_unlocked:
                dns_rep['web'] = 'skipped (ns_locked=1 without records_unlocked)'
            elif _api_ok:
                _web_steps = []
                _clean_web_a_cname_records(_adapter, name, _web_steps)
                dns_rep['web'] = 'ok' if _web_steps else 'ok (nothing to clean)'
            else:
                dns_rep['web'] = 'manual (registrar API not connected)'
    except Exception as e:
        dns_rep['error'] = str(e)[:150]

    local = {}
    try:
        # SQL identifier interpolation: SAFE - the table names come from the
        # hardcoded tuple / the _MP_MIRROR dict (fixed literals), never from
        # user input. Never pass user input into these identifiers. (Audit D-1, Low.)
        if not kept_mps:
            for tbl in ('afternic_sync', 'sellerhub_sync', 'atom_sync', 'sedo_sync',
                        'dynadot_sync', 'ud_sync', 'purelymail_sync'):
                try:
                    conn.execute("DELETE FROM %s WHERE domain_name = ?" % tbl, (name,))
                except Exception:
                    pass
        else:
            for mp, tbl in _MP_MIRROR.items():
                if mp in kept_mps:
                    continue  # preserve the mirror of the still-listed marketplace
                try:
                    conn.execute("DELETE FROM %s WHERE domain_name = ?" % tbl, (name,))
                except Exception:
                    pass
            if 'purelymail' not in failed_mps and 'purelymail_rules' not in failed_mps:
                try:
                    conn.execute("DELETE FROM purelymail_sync WHERE domain_name = ?", (name,))
                except Exception:
                    pass
        if delete_local_domain:
            for sql, args in [
                ("DELETE FROM marketplace_listings WHERE domain_id = ?", (domain_id,)),
                ("DELETE FROM renewal_costs WHERE domain_id = ?", (domain_id,)),
                ("DELETE FROM offers WHERE domain_id = ?", (domain_id,)),
                ("DELETE FROM expiry_alerts WHERE domain_id = ? OR domain_name = ?", (domain_id, name)),
            ]:
                try:
                    conn.execute(sql, args)
                except Exception:
                    pass
            conn.execute("DELETE FROM domains WHERE id = ?", (domain_id,))
            local['purge'] = 'ok'
        else:
            # Keep the 'marketplaces' tokens of the marketplaces still listed
            # remotely (their remote delist failed, or is pending a manual
            # Premium 30-day removal) - they need manual cleanup.
            remaining_tokens = sorted({_MP_TOKEN[mp] for mp in kept_mps if mp in _MP_TOKEN})
            conn.execute(
                "UPDATE domains SET status = 'Vendu', marketplaces = ?, sales_lander = '', "
                "catchall_status = 'Disabled' WHERE id = ?",
                (','.join(remaining_tokens), domain_id))
            if remaining_tokens:
                # Mark 'Sold' only the listings whose remote delist succeeded.
                keep_display = sorted({_MP_DISPLAY[mp] for mp in kept_mps if mp in _MP_DISPLAY})
                ph = ','.join('?' * len(keep_display))
                conn.execute(
                    "UPDATE marketplace_listings SET listing_status = 'Sold' "
                    "WHERE domain_id = ? AND marketplace NOT IN (%s)" % ph,
                    (domain_id, *keep_display))
            else:
                conn.execute(
                    "UPDATE marketplace_listings SET listing_status = 'Sold' WHERE domain_id = ?",
                    (domain_id,))
            # Exit lifecycle: clear the alerts of the sold domain (the remaining
            # failed listings stay visible via failed_marketplaces + audit trace).
            conn.execute(
                "DELETE FROM expiry_alerts WHERE domain_id = ? OR domain_name = ?",
                (domain_id, name))
            local['marked_sold'] = 'ok'
        conn.commit()
    except Exception as e:
        local['error'] = str(e)[:150]
        try:
            conn.rollback()
        except Exception:
            pass

    # --- Traceability (dns_audit_logs) ---
    status = 'SUCCESS'
    if any(str(v).startswith('error') for v in ext.values()) or local.get('error'):
        status = 'PARTIAL'
    try:
        conn.execute(
            "INSERT INTO dns_audit_logs (domain_id, action_type, provider, details, status, timestamp) "
            "VALUES (?,?,?,?,?,?)",
            (domain_id or 0, 'cascade_delist_%s' % reason, 'Cascade',
             _mask_log_secrets(_json.dumps({'reason': reason, 'external': ext, 'local': local, 'dns': dns_rep}, ensure_ascii=False)),
             status, datetime.now().isoformat()))
        conn.commit()
    except Exception as e:
        # Never blocking - but VISIBLE (the legacy FK on this table already hid traces)
        print(f"[CASCADE AUDIT] {name}: audit trace write failed: {e}")
    return {'reason': reason, 'domain': name, 'external': ext, 'local': local, 'dns': dns_rep,
            'status': status,
            'has_errors': bool(failed_mps or local.get('error')),
            'failed_marketplaces': failed_mps,
            'manual_marketplaces': [k for k, v in ext.items() if str(v).startswith('manual')]}


def _enqueue_pending_delist(conn, domain_id, domain_name, reason='sold_manual'):
    """Record a durable delist intent inside the caller's active SQLite transaction
    (BEFORE conn.commit()). Ensures a crash between commit and external delist
    never leaves a sold domain silently un-delisted (CON-F1/CON-F2/CON-F3).
    BATCH-1: self-heals if pending_delistings has not been created yet on a
    pre-migration database (36 tables, e.g. raw copy under CRM_NO_BOOT=1) -
    the table + index are recreated on the fly (same DDL as _ensure_schema)
    and the INSERT is replayed: zero 500, zero overhead once it exists."""
    now_utc = datetime.now(pytz.UTC).isoformat()
    _pd_sql = """
        INSERT INTO pending_delistings (domain_id, domain_name, reason, attempts, last_error, created_at, updated_at)
        VALUES (?, ?, ?, 0, '', ?, ?)
        ON CONFLICT(domain_id) DO UPDATE SET
            domain_name = excluded.domain_name,
            reason = excluded.reason,
            attempts = 0,
            last_error = '',
            updated_at = excluded.updated_at
    """
    _pd_params = (int(domain_id), str(domain_name or ''), str(reason or 'sold_manual'), now_utc, now_utc)
    try:
        conn.execute(_pd_sql, _pd_params)
    except sqlite3.OperationalError as _pd_err:
        if 'no such table' not in str(_pd_err).lower():
            raise
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_delistings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                domain_id INTEGER NOT NULL UNIQUE,
                domain_name TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT 'sold_manual',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_delistings_domain ON pending_delistings(domain_id)")
        conn.execute(_pd_sql, _pd_params)


def _finalize_or_retry_delist(conn, domain_id, domain_name, reason='sold_manual', exclude_mp=None, delete_local_domain=False):
    """Run _cascade_delist_everywhere and reconcile the pending_delistings outbox.
    - Clean success (0 external error legs, 0 exception): removes the outbox row.
    - Partial failure or exception: increments attempts, stores last_error, keeps
      the outbox row for automatic retry, and returns an honest report with
      pending_retry=True (never loses the already-committed sale)."""
    now_utc = datetime.now(pytz.UTC).isoformat()
    try:
        report = _cascade_delist_everywhere(
            conn, domain_id, domain_name,
            reason=reason, exclude_mp=exclude_mp, delete_local_domain=delete_local_domain
        )
    except Exception as e:
        err_msg = _mask_log_secrets(str(e))[:300]
        try:
            conn.execute(
                "UPDATE pending_delistings SET attempts = attempts + 1, last_error = ?, updated_at = ? "
                "WHERE domain_id = ?",
                (err_msg, now_utc, int(domain_id))
            )
            conn.commit()
        except Exception:
            pass
        return {'external': {}, 'error': err_msg, 'pending_retry': True}

    ext = report.get('external') or {}
    failed_legs = [f"{k}: {v}" for k, v in ext.items() if str(v).startswith('error')]
    if failed_legs:
        err_msg = _mask_log_secrets('; '.join(failed_legs))[:300]
        try:
            conn.execute(
                "UPDATE pending_delistings SET attempts = attempts + 1, last_error = ?, updated_at = ? "
                "WHERE domain_id = ?",
                (err_msg, now_utc, int(domain_id))
            )
            conn.commit()
        except Exception:
            pass
        report['pending_retry'] = True
        return report

    try:
        conn.execute("DELETE FROM pending_delistings WHERE domain_id = ?", (int(domain_id),))
        conn.commit()
    except Exception:
        pass
    report['pending_retry'] = False
    return report


def process_pending_delistings(max_items=20, max_attempts=10):
    """Idempotent worker that drains pending_delistings rows left by crashed or
    partially failed post-sale delist cascades (called at boot + Master Sync)."""
    conn = get_db()
    summary = {'processed': 0, 'resolved': 0, 'still_pending': 0, 'errors': []}
    try:
        rows = conn.execute(
            "SELECT domain_id, domain_name, reason, attempts FROM pending_delistings "
            "WHERE attempts < ? ORDER BY created_at ASC LIMIT ?",
            (int(max_attempts), int(max_items))
        ).fetchall()
        for r in rows:
            summary['processed'] += 1
            excl = {'sold_afternic': 'afternic', 'sold_atom': 'atom', 'sold_spaceship': 'spaceship'}.get(r['reason'])
            rep = _finalize_or_retry_delist(
                conn, r['domain_id'], r['domain_name'],
                reason=r['reason'] or 'sold_retry', exclude_mp=excl, delete_local_domain=False
            )
            if rep.get('pending_retry'):
                summary['still_pending'] += 1
                if rep.get('error'):
                    summary['errors'].append(f"{r['domain_name']}: {rep['error']}")
            else:
                summary['resolved'] += 1
    except Exception as e:
        summary['errors'].append(str(e)[:200])
    finally:
        conn.close()
    return summary


# ============ ARCHIVE OF DELETED / DROPPED DOMAINS (Phase 3A) ============



# ============ WATCHLIST / LISTING MONITOR (Phase 4A: routes) ============



# --- Async task queue (in-memory job store + ThreadPoolExecutor) ---
# Long operations (Master Sync, Fix Price Drift, Omni Bulk List, Lander Bulk,
# Watchlist Check) run in the background: the endpoint returns immediately with a
# job_id and tracking happens via GET /api/jobs/<job_id> - zero Gunicorn timeout,
# zero saturation of the HTTP threads (2 dedicated workers).
#
# TODO (audit P0-2, intentionally NOT migrated): the _JOBS store is still
# in-memory (per-process). Under gunicorn multi-worker, a job started on worker
# A is not visible from worker B's /api/jobs/<id> (and a worker restart loses
# the in-flight state). The security-critical state (rate limit + login lockout)
# was externalized to the rate_limit_state table (P0-2); migrating the job
# store to a DB/persistent queue is a larger change (job payloads are rich)
# and is LOW risk for the single-operator deployment model, so it is deferred
# rather than half-done.
# NB: there is NO real-time progress reporting - a job is either 'running'
# or finished, and the result is returned only at completion via
# GET /api/jobs/<job_id>. (P3-4: corrected the outdated "progress is
# streamed" wording; the implementation never streamed progress.)
import secrets as _job_secrets
from concurrent.futures import ThreadPoolExecutor as _JobThreadPool

_JOBS = {}
_JOBS_LOCK = threading.Lock()
_JOB_EXECUTOR = _JobThreadPool(max_workers=2, thread_name_prefix="crm-job")
_JOBS_MAX_DONE = 100
# P3-3 (2026-11-27): internal job_id -> Future registry. Kept OUT of the job
# dict on purpose: a Future is not JSON-serializable and must never appear in
# the public /api/jobs/<id> snapshot.
_JOB_FUTURES = {}
# P2 (2026-11-27): cap on CONCURRENTLY ACTIVE user-facing (fingerprinted) jobs.
# 2 workers execute at once; 5 = 2 running + up to 3 pending - far above any
# legitimate single-operator usage (1-2 at a time) while bounding unbounded
# queue growth from repeated submissions of distinct operations.
_JOB_MAX_ACTIVE = 5


def _gc_jobs_locked():
    """Purge of finished jobs: keeps at most _JOBS_MAX_DONE (oldest
    first). Call with _JOBS_LOCK already held."""
    done = [j for j in _JOBS.values() if j['status'] in ('done', 'error')]
    excess = len(done) - _JOBS_MAX_DONE
    if excess > 0:
        for j in sorted(done, key=lambda x: x['finished_at'] or '')[:excess]:
            _JOBS.pop(j['id'], None)
            _JOB_FUTURES.pop(j['id'], None)
    # Drop Future entries whose job record no longer exists (e.g. purged
    # above) - a Future kept forever would pin its result/exception object.
    for _fid in [k for k in _JOB_FUTURES if k not in _JOBS]:
        _JOB_FUTURES.pop(_fid, None)


class _JobRejectedError(Exception):
    """P2 (2026-11-27): a job submission was rejected - either because an
    identical operation is already active (code 'duplicate_job' -> HTTP 409) or
    because the active user-facing job cap is reached (code 'queue_full' ->
    HTTP 429). Carries the existing job (duplicate case) for a 409 body."""

    def __init__(self, code, message, existing=None):
        super().__init__(message)
        self.code = code          # 'duplicate_job' | 'queue_full'
        self.message = message
        self.existing = existing  # existing job dict (duplicate) or None


def _job_rejected_response(err):
    """P2: build the structured HTTP response for a rejected job submission.
    duplicate_job -> 409 with the existing job's identity; queue_full -> 429."""
    body = {'success': False, 'error': err.code, 'message': err.message}
    if err.code == 'duplicate_job' and err.existing:
        body['existing_job_id'] = err.existing.get('id')
        body['existing_job_status'] = err.existing.get('status')
        body['existing_job_type'] = err.existing.get('job_type')
        body['existing_job_started_at'] = err.existing.get('started_at')
    return jsonify(body), (409 if err.code == 'duplicate_job' else 429)


# --- Real-time progress for long operations (BATCH-ALN-1) ---------------------
# A job record carries an optional 'progress' dict written by the worker UNDER
# _JOBS_LOCK (the same concurrency convention as every other _JOBS mutation).
# It is exposed verbatim by the public /api/jobs/<id> snapshot and by
# /api/jobs/active. Progress is ONLY ever filled from actual execution
# callbacks (on_step) - never invented. Jobs without progress stay as before
# (field present, value null): full backward compatibility.
# step status -> public provider status (plain-English mapping happens in the UI)
_ALIGN_PROVIDER_STATUS = {
    'ok': 'success', 'warning': 'attention', 'failed': 'failed',
    'manual': 'manual', 'pending': 'pending', 'skipped': 'skipped',
}
_ALIGN_DNS_STATUS = {
    'ok': 'done', 'manual': 'manual', 'failed': 'failed', 'skipped': 'skipped',
}


def _omni_alignment_progress_init(provider_order):
    """Initial progress schema: every target provider is 'waiting' before the
    first execution callback arrives."""
    order = [mp for mp in (provider_order or []) if mp]
    return {
        'stage': 'marketplace_alignment',
        'total': len(order),
        'completed': 0,
        'failed': 0,
        'current_provider': None,
        'providers': {mp: {'status': 'waiting', 'detail': ''} for mp in order},
        'dns': {},
    }


def _omni_alignment_progress(job, provider_order):
    """Returns an on_step callback (or None when job is None) that maps the
    execution steps of _omni_list_single_domain ('mp_*' / 'txt_*') into the
    public progress schema stored on the job record. All mutations happen
    under _JOBS_LOCK; a broken callback can never break the operation."""
    if job is None:
        return None

    def on_step(step):
        name = str(step.get('step') or '')
        if not (name.startswith('mp_') or name.startswith('txt_')):
            return
        try:
            with _JOBS_LOCK:
                prog = job.get('progress')
                if prog is None:
                    prog = job['progress'] = _omni_alignment_progress_init(provider_order)
                if name.startswith('mp_'):
                    mp = name[3:]
                    status = _ALIGN_PROVIDER_STATUS.get(step.get('status'), 'failed')
                    prog['providers'][mp] = {
                        'status': status,
                        'detail': str(step.get('detail') or '')[:240],
                    }
                    prog['current_provider'] = MARKETPLACE_DISPLAY.get(mp, mp)
                    if status in ('success', 'no_change', 'skipped'):
                        prog['completed'] += 1
                    elif status == 'failed':
                        prog['failed'] += 1
                else:
                    mp = name[4:]
                    prog['dns'][mp] = {
                        'status': _ALIGN_DNS_STATUS.get(step.get('status'), 'failed'),
                        'detail': str(step.get('detail') or '')[:240],
                    }
        except Exception:
            # Progress is strictly informational: never break the operation.
            pass

    return on_step


def _classify_job_outcome(job):
    """BATCH-4: AUTHORITATIVE classification of a job's final result.

    Returns (outcome, summary, counts) where outcome is one of
    'running' | 'success' | 'partial' | 'error'. This is the single source of
    truth shared by GET /api/jobs/<id>, GET /api/jobs/active (jobs +
    recent_jobs) and the Operation Center UI (persistent final pill state).

    Rules:
      * status == 'running' -> ('running', 'In progress...')
      * status == 'error'   -> ('error', job['error'])
      * status == 'done':
          - when the result carries a marketplace step list -
            result['steps'] (omni_alignment / _omni_list_single_domain, list
            of {'step','status'} dicts) or result['report']['listings']
            ['steps'] (restore_realign, list of 'step:status' strings) -
            the mp_* steps are counted:
              ok      = status in (ok, success, listed, updated, verified)
              skipped = status in (skipped, no_change, already_present)
              failed  = ANY other status (error, failed, manual, warning, ...)
            and classified:
              success False and ok+skipped == 0 -> 'error'
              failed == 0                       -> 'success'
              ok+skipped > 0 and failed > 0     -> 'partial'
              otherwise                         -> 'error'
          - else when result['success'] is False -> ('error', result['error'])
          - otherwise                             -> ('success', result['message'])
    Never raises: any malformed job yields an honest ('error', ...) tuple."""
    empty = {'ok': 0, 'skipped': 0, 'failed': 0, 'failed_mp': []}
    if not isinstance(job, dict):
        return 'error', 'Unknown job', empty
    status = job.get('status') or 'running'
    if status == 'error':
        return 'error', str(job.get('error') or 'Operation failed'), empty
    if status != 'done':
        return 'running', 'In progress...', empty
    res = job.get('result')
    steps = None
    if isinstance(res, dict):
        if isinstance(res.get('steps'), list):
            steps = res.get('steps')
        else:
            report = res.get('report')
            if isinstance(report, dict):
                listings = report.get('listings')
                if isinstance(listings, dict) and isinstance(listings.get('steps'), list):
                    steps = listings.get('steps')
    has_mp_steps = False
    if isinstance(steps, list):
        for s in steps:
            if isinstance(s, dict):
                _sname = str(s.get('step') or '')
            elif isinstance(s, str):
                _sname = s.partition(':')[0].strip()
            else:
                continue
            if _sname.startswith('mp_'):
                has_mp_steps = True
                break
    if steps is not None and has_mp_steps:
        ok = skipped = failed = 0
        failed_mp = []
        for s in steps:
            if isinstance(s, dict):
                name = str(s.get('step') or '')
                st = str(s.get('status') or '')
            elif isinstance(s, str):
                name, _, st = s.partition(':')
                name, st = name.strip(), st.strip()
            else:
                continue
            if not name.startswith('mp_'):
                continue  # only marketplace steps count toward the outcome
            if st in ('ok', 'success', 'listed', 'updated', 'verified'):
                ok += 1
            elif st in ('skipped', 'no_change', 'already_present'):
                skipped += 1
            else:
                failed += 1
                failed_mp.append(name[3:])
        counts = {'ok': ok, 'skipped': skipped, 'failed': failed,
                  'failed_mp': failed_mp}
        if res.get('success') is False and ok + skipped == 0:
            return 'error', 'Failed on %d marketplace(s) (%s)' % (
                failed, ', '.join(failed_mp) or 'n/a'), counts
        if failed == 0:
            if skipped:
                summary = 'All %d marketplace(s) synchronized (%d listed, %d skipped)' % (
                    ok + skipped, ok, skipped)
            else:
                summary = 'All %d marketplace(s) synchronized' % (ok + skipped)
            return 'success', summary, counts
        if ok + skipped > 0 and failed > 0:
            return 'partial', 'Partial: %d synchronized, %d need attention (%s)' % (
                ok + skipped, failed, ', '.join(failed_mp) or 'n/a'), counts
        return 'error', 'Failed on %d marketplace(s) (%s)' % (
            failed, ', '.join(failed_mp) or 'n/a'), counts
    if isinstance(res, dict):
        if res.get('success') is False:
            return 'error', str(res.get('error') or 'Operation failed'), empty
        return 'success', str(res.get('message') or 'Operation completed successfully'), empty
    # done with no dict result (None / scalar): the worker finished without raising
    return 'success', 'Operation completed successfully', empty


def _job_start(func, *args, **kwargs):
    """Runs func(*args) in the background and immediately returns a job_id.

    P2 (2026-11-27) atomic duplicate protection: pass job_type= and
    fingerprint= as kwargs to opt in. When a fingerprint is supplied, a second
    submission of an IDENTICAL operation that is still active (running OR still
    queued in the executor - both carry status 'running') is rejected with
    _JobRejectedError('duplicate_job') instead of starting a new job. If the
    active user-facing job cap (_JOB_MAX_ACTIVE) is reached, a distinct
    operation is rejected with _JobRejectedError('queue_full'). The check AND
    the registration happen atomically under _JOBS_LOCK (no nested locks, no
    deadlocks, no DB/Redis). Finished jobs (done/error) never block.
    job_type / fingerprint / domain / with_job are consumed here and are NOT
    passed to func. 'domain' tags the job record (public via /api/jobs/active -
    used by the reload-recovery + the operation pill). 'with_job=True' injects
    the shared job dict into func as the keyword argument job= (the worker may
    write job['progress'] under _JOBS_LOCK while the job is alive)."""
    # During a restore quiesce, refuse the
    # submission WITHOUT starting anything. Callers are unaffected: they get
    # a normal job_id whose record is immediately in the 'error' state, so
    # /api/jobs/<id> polling keeps working (HTTP routes are already 409-gated
    # by the maintenance hook - this is defense in depth).
    if _QUIESCING or _MAINTENANCE.get('active'):
        job_id = _job_secrets.token_hex(8)
        now_iso = datetime.now(timezone.utc).isoformat()
        with _JOBS_LOCK:
            _JOBS[job_id] = {
                'id': job_id,
                'status': 'error',
                'started_at': now_iso,
                'finished_at': now_iso,
                'result': None,
                'error': 'maintenance',
                'job_type': kwargs.get('job_type'),
                'fingerprint': kwargs.get('fingerprint'),
                'domain': kwargs.get('domain'),
                'progress': None,
            }
        return job_id
    job_type = kwargs.pop('job_type', None)
    fingerprint = kwargs.pop('fingerprint', None)
    domain = kwargs.pop('domain', None)
    with_job = kwargs.pop('with_job', False)
    job_id = _job_secrets.token_hex(8)
    job = {
        'id': job_id,
        'status': 'running',
        'started_at': datetime.now(timezone.utc).isoformat(),
        'finished_at': None,
        'result': None,
        'error': None,
        'job_type': job_type,
        'fingerprint': fingerprint,
        'domain': domain,
        'progress': None,
    }
    with _JOBS_LOCK:
        if fingerprint is not None:
            # 1) Duplicate: an identical operation is already active.
            for existing in _JOBS.values():
                if existing.get('fingerprint') == fingerprint and existing['status'] == 'running':
                    raise _JobRejectedError(
                        'duplicate_job',
                        'An identical operation is already running or queued. '
                        'Track the existing job instead of submitting it again.',
                        existing=dict(existing))
            # 2) Queue cap: too many distinct user-facing operations in flight.
            active_fp = sum(
                1 for j in _JOBS.values()
                if j['status'] == 'running' and j.get('fingerprint') is not None)
            if active_fp >= _JOB_MAX_ACTIVE:
                raise _JobRejectedError(
                    'queue_full',
                    'Too many operations are already in progress. Wait for one to finish '
                    'and try again.')
        _JOBS[job_id] = job
        _gc_jobs_locked()

    def _runner():
        try:
            if with_job:
                # The worker owns the job dict reference: it may write
                # job['progress'] (under _JOBS_LOCK) while the job is alive.
                job['result'] = func(*args, **kwargs, job=job)
            else:
                job['result'] = func(*args, **kwargs)
            job['status'] = 'done'
        except Exception as e:
            job['error'] = str(e)[:500]
            job['status'] = 'error'
        except BaseException as e:
            # P3-3: a BaseException (MemoryError, a custom kill signal, ...)
            # escaping the worker must STILL terminate the job record. The
            # previous `except Exception` left the job status 'running'
            # forever (an orphan) because only `finally` ran.
            job['error'] = ('%s: %s' % (type(e).__name__, e))[:500]
            job['status'] = 'error'
        finally:
            job['finished_at'] = datetime.now(timezone.utc).isoformat()
            with _JOBS_LOCK:
                _gc_jobs_locked()

    fut = _JOB_EXECUTOR.submit(_runner)
    with _JOBS_LOCK:
        _JOB_FUTURES[job_id] = fut
    fut.add_done_callback(lambda f: _job_future_watchdog(job, job_id, f))
    return job_id


def _job_future_watchdog(job, job_id, fut):
    """P3-3: last-resort safety net. If the executor reports the task as
    finished while the job record is still 'running' (a thread that died
    without letting _runner finalize, or a cancelled future), mark the job
    with a terminal error state + finished_at so it can never hang. A
    genuinely active job has an INCOMPLETE future (fut.done() False): the
    watchdog leaves it untouched, however old it is. Call under no lock; it
    acquires _JOBS_LOCK itself (single acquisition, no nesting)."""
    with _JOBS_LOCK:
        if job['status'] == 'running' and fut.done():
            job['status'] = 'error'
            job['error'] = 'worker terminated without finalizing the job record'
            job['finished_at'] = datetime.now(timezone.utc).isoformat()
            _gc_jobs_locked()


# =====================================================================
# Database restore (2026-11-27) - maintenance mode,
# deterministic write quiescence, and the controlled restore executor.
# Design rationale: PROGRESS.md "Phase 1 - Restore architecture decision"
# (quiesce protocol v2). Pure logic lives
# in services/db_restore.py; this section owns the process state
# (maintenance flag, quiescing flag, scheduler, jobs, in-flight counters,
# connection registry check, cross-process fence) around the atomic swap.
#
# WRITE-QUIESCENCE v2 (the old 3 s sleep was margin, never proof):
#   1. _QUIESCING=True + maintenance gate  -> no NEW mutations, no NEW jobs
#   2. scheduler.pause()                   -> no NEW crons
#   3. wait in-flight crons == 0           -> bounded drain (abort on timeout)
#   4. wait active _JOBS == 0              -> bounded drain (abort + job ids)
#   5. wait in-flight mutating HTTP == 0   -> bounded drain (abort on timeout)
#   6. settle margin (default 1 s)
#   7. connection registry open_count() == 0 (fail-safe: abort on mismatch)
#   8. fence_acquire  (one write txn: restore_fence=1 + read epoch e0)
#   9. fence_verify   (one write txn: epoch e1; e1 != e0 -> ABORT)
#  10. WAL checkpoint -> validated Online-Backup -> os.replace ->
#      post-swap validation (rollback on failure) -> _ensure_schema ->
#      fence_release -> history -> state refresh -> resume -> release.
# Cross-process writers (the redirect engine, separate process) are fenced
# by restore_fence/restore_epoch in app_settings (see db_restore.py).
# Lock discipline: every guard lock is acquired alone (never nested); the
# restore flow holds no guard lock across a wait -> no deadlock by design.
# =====================================================================
import services.db_restore as DB_RESTORE

_MAINTENANCE = {'active': False, 'reason': None}
_MAINTENANCE_EXEMPT_PREFIXES = (
    '/api/health',
    '/api/settings/restore-db',       # the restore flow itself (confirm runs
    '/api/settings/restore-history',  # while maintenance is active)
    '/api/settings/restore-status',   # status + reconcile stay reachable
    '/api/settings/restore-reconcile',# while maintenance is active
    '/api/jobs/',                     # read-only status polling
)
_RESTORE_LOCK = threading.Lock()      # one restore at a time (non-blocking take)
_RESTORE_STAGING = {'lock': threading.Lock(), 'items': {}}
_QUIESCING = False                    # True while the quiesce protocol runs


def _maintenance_exempt_path(path):
    return (path == '/api/health'
            or any(path.startswith(p) for p in _MAINTENANCE_EXEMPT_PREFIXES))


# NB: the in-flight counters (_INFLIGHT_MUTATIONS, _INFLIGHT_CRONS), the
# _cron_guard wrapper and the bounded drains (_wait_counter_zero,
# _wait_active_jobs_zero) are defined earlier in the module (before the
# scheduler block) because the scheduler wraps its cron jobs at import time.


def restore_feature_enabled():
    """Server-side availability gate for
    the restore EXECUTION (upload + confirm + reconcile). Safe default:
      CRM_RESTORE_ENABLED=1   -> enabled (explicit operator choice)
      CRM_RESTORE_ENABLED=0   -> disabled (explicit)
      CRM_TEST_MODE=1         -> enabled (isolated test suite)
      production deployment   -> DISABLED by default
      development             -> enabled by default
    Non-destructive endpoints (restore history, backup list/download/create)
    are never gated. Returns (enabled, reason)."""
    flag = os.environ.get('CRM_RESTORE_ENABLED', '').strip().lower()
    if flag == '1':
        return True, 'explicitly enabled (CRM_RESTORE_ENABLED=1)'
    if flag == '0':
        return False, 'explicitly disabled (CRM_RESTORE_ENABLED=0)'
    if os.environ.get('CRM_TEST_MODE', '').strip() == '1':
        return True, 'isolated test mode (CRM_TEST_MODE=1)'
    if CONFIG_STORE.is_production_deployment():
        return False, ('restore execution is OFF by default in production; '
                       'set CRM_RESTORE_ENABLED=1 to enable it explicitly')
    return True, 'development mode (enabled by default)'


def _domain_count():
    conn = get_db()
    try:
        return conn.execute("SELECT COUNT(*) FROM domains").fetchone()[0]
    except Exception:
        return None
    finally:
        conn.close()


def _active_jobs_snapshot():
    """Safe public identifiers of the jobs currently active (running or
    queued - both carry status 'running'). No internal objects are exposed."""
    with _JOBS_LOCK:
        return [
            {'id': j['id'], 'status': j['status'],
             'job_type': j.get('job_type') or 'generic',
             'started_at': j.get('started_at')}
            for j in _JOBS.values() if j['status'] == 'running'
        ]


def _maintenance_gate():
    """While a database restore is in progress, every
    MUTATING request is rejected with 409 so that no write can straddle the
    file swap. Read-only requests (GET) keep working: the UI can still poll
    job status, the health endpoint and the restore flow itself stay
    reachable.

    Registration ORDER (matters): this gate is registered explicitly AFTER
    _security_gate (host / rate limit) and _require_auth (auth + CSRF) -
    see the app.before_request(_maintenance_gate) call at the end of the
    auth section. Auth errors (401/403) therefore always win over the
    maintenance 409: an anonymous or un-CSRF'd request is never answered
    'maintenance' before it is answered 'who are you?'.
    (Not decorated here: the decorator position in this file would register
    the gate FIRST, inverting the order.)"""
    if not _MAINTENANCE.get('active'):
        return None
    if request.method not in ('POST', 'PUT', 'DELETE', 'PATCH'):
        return None
    if _maintenance_exempt_path(request.path):
        return None
    if request.path.startswith('/api/'):
        return jsonify({
            'success': False, 'error': 'maintenance',
            'message': 'Database maintenance in progress - mutating operations '
                       'are temporarily unavailable.'}), 409
    return Response('409 Conflict - database maintenance in progress', status=409)


def _staging_gc_locked():
    """Drop expired staging entries and delete their files. Call with
    _RESTORE_STAGING['lock'] held."""
    now = time.time()
    for tok in list(_RESTORE_STAGING['items'].keys()):
        it = _RESTORE_STAGING['items'][tok]
        if now - it.get('created_at', 0) > DB_RESTORE.TOKEN_TTL_SECONDS:
            _RESTORE_STAGING['items'].pop(tok, None)
            try:
                if it.get('path') and os.path.isfile(it['path']):
                    os.remove(it['path'])
            except OSError:
                pass


def _staging_register(token, meta):
    with _RESTORE_STAGING['lock']:
        _staging_gc_locked()
        _RESTORE_STAGING['items'][token] = meta


def _staging_get(token, user):
    """Non-destructive lookup of a staging entry, bound to the operator who
    uploaded it. Returns (meta, error) with error in
    (None, 'unknown', 'user_mismatch'). Repeated confirms (e.g. after a
    transient 409 'active jobs') may re-check the same token until the
    restore is actually EXECUTED or the token expires."""
    with _RESTORE_STAGING['lock']:
        _staging_gc_locked()
        it = _RESTORE_STAGING['items'].get(token)
        if not it:
            return None, 'unknown'
        if it.get('user') != user:
            return None, 'user_mismatch'
        return it, None


def _staging_consume(token, user):
    """Single-use fetch of a staging entry, bound to the operator who
    uploaded it. Returns (meta, error) with error in
    (None, 'unknown', 'user_mismatch'). The entry is removed on success:
    the token can never drive a SECOND restore."""
    with _RESTORE_STAGING['lock']:
        _staging_gc_locked()
        it = _RESTORE_STAGING['items'].get(token)
        if not it:
            return None, 'unknown'
        if it.get('user') != user:
            return None, 'user_mismatch'
        _RESTORE_STAGING['items'].pop(token, None)
        return it, None


def _restore_after_failure(journal, entry, swapped, backup_path, db_path):
    """Post-failure handling (HARDENING task 4): when the swap already
    happened, roll the VALIDATED pre-restore backup back into place, then
    write the durable journal mark. The journal never claims success; a
    crash at any point leaves a non-terminal state that the boot check
    detects and holds in maintenance mode until reconciled.

    entry['result'] is set here to 'rolled_back' (swap + successful
    rollback), 'failed' with ROLLBACK FAILED detail (swap + failed
    rollback: the pre-restore backup is preserved for manual recovery), or
    'failed' (no swap happened). A failure that happens AFTER the success
    row was already recorded (e.g. the state refresh) downgrades it to
    'failed' - a restore is only 'success' when the journal reached
    RESTORE_COMPLETED."""
    if entry['result'] == 'success':
        entry['result'] = 'failed'
    if swapped and backup_path and os.path.isfile(backup_path):
        try:
            DB_RESTORE.validate_backup_file(backup_path)
            DB_RESTORE.rollback_from_backup(db_path, backup_path)
            entry['result'] = 'rolled_back'
            journal.mark('RESTORE_ROLLED_BACK', {'entry': entry})
        except Exception as rb:
            entry['result'] = 'failed'
            detail = ('%s: %s' % (type(rb).__name__, rb))[:300]
            entry['error_detail'] = ((entry.get('error_detail') or '') +
                                     ' | ROLLBACK FAILED: ' + detail)[:500]
            journal.mark('RESTORE_FAILED', {'entry': entry,
                                            'rollback_failed': True})
    else:
        if entry['result'] != 'success':
            entry['result'] = 'failed'
        journal.mark('RESTORE_FAILED', {'entry': entry})


def run_db_restore(staged_path, operator, staged_filename, staged_sha256,
                   reencrypted=False):
    """Controlled in-process database replacement (PROGRESS.md: "Phase 1 -
    Restore architecture decision" + "HARDENING: quiesce protocol v2").

    Pre-conditions are checked by the route: staged file exists, hash
    verified, secret compatibility resolved, restore lock available,
    feature gate enabled. This function then runs the DETERMINISTIC
    quiesce protocol (the v1 3 s sleep was margin, never proof):

      journal RESTORE_PREPARED -> maintenance gate + _QUIESCING (no NEW
      mutations, no NEW jobs, no NEW crons) -> scheduler pause -> drain
      in-flight crons (bounded) -> drain background jobs (bounded) ->
      drain in-flight mutating HTTP requests (bounded) -> settle margin ->
      connection registry check (0 app-owned connections, else abort) ->
      cross-process fence acquire (restore_fence=1, epoch pinned) -> WAL
      checkpoint -> validated Online-Backup snapshot -> fence verify
      (epoch unchanged, else abort) -> atomic os.replace (Windows retry)
      -> post-swap validation (validated rollback on failure) ->
      _ensure_schema (fence rows in the NEW db) -> fence release ->
      history (table + JSONL) -> state refresh -> journal
      RESTORE_COMPLETED -> scheduler resume -> maintenance off.

    Success is NEVER claimed because os.replace() completed: the durable
    journal (outside the replaced database) reaches RESTORE_COMPLETED only
    after validation, history persistence and state refresh. Raises
    DB_RESTORE.RestoreError on failure (after a validated rollback when the
    swap already happened). The pre-restore backup is NEVER deleted here."""
    db_path = DB_PATH
    data_dir = DATA_DIR
    backup_dir = DB_RESTORE.backup_dir_for(data_dir)
    os.makedirs(backup_dir, exist_ok=True)
    op_id = _job_secrets.token_hex(8)
    journal = DB_RESTORE.RestoreJournal(data_dir)
    entry = {
        'op_id': op_id,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'operator': operator,
        'source_filename': staged_filename,
        'source_size': os.path.getsize(staged_path) if os.path.isfile(staged_path) else None,
        'source_sha256': staged_sha256,
        'before_table_count': get_app_table_count(),
        'before_domain_count': _domain_count(),
        'after_table_count': None,
        'after_domain_count': None,
        'reencrypted': 1 if reencrypted else 0,
        'backup_path': None,
        'backup_size': None,
        'backup_sha256': None,
        'result': 'failed',
        'error_detail': None,
    }
    backup_path = None
    swapped = False
    preview = None
    sched = globals().get('scheduler')
    journal.begin(op_id, {'operator': operator,
                          'source_filename': staged_filename,
                          'staged_sha256': staged_sha256,
                          'entry': entry})
    try:
        # 1) Feature gate (defense in depth: the route already checked).
        if not restore_feature_enabled()[0]:
            raise DB_RESTORE.RestoreError(
                'restore_disabled',
                'Database restore execution is disabled on this deployment '
                '(CRM_RESTORE_ENABLED). See the restore status page.', 503)
        # 2) Maintenance mode + quiescing flag: the gate rejects NEW
        #    mutations (409), _job_start refuses NEW submissions, the
        #    scheduler is paused below, and the in-flight mutation counter
        #    stops growing from this instant.
        _QUIESCING = True
        _MAINTENANCE['active'] = True
        _MAINTENANCE['reason'] = 'database_restore'
        journal.mark('MAINTENANCE_ENTERED', {'entry': entry})
        # 3) Pause the scheduler (its cron jobs also write to the DB; pause
        #    prevents NEW triggers, running ones drain in step 4).
        if sched is not None:
            try:
                sched.pause()
            except Exception:
                pass
        # 4) DETERMINISTIC drains - each bounded; a timeout ABORTS the
        #    restore, it never proceeds with writers in flight.
        _wait_counter_zero(
            _INFLIGHT_CRONS,
            _restore_drain_s('CRM_RESTORE_CRON_DRAIN_S', 60.0),
            'Scheduler cron job')
        _wait_active_jobs_zero(
            _restore_drain_s('CRM_RESTORE_JOB_DRAIN_S', 300.0))
        _wait_counter_zero(
            _INFLIGHT_MUTATIONS,
            _restore_drain_s('CRM_RESTORE_MUTATION_DRAIN_S', 60.0),
            'In-flight mutating request')
        # 5) Settle margin (v1 slept 3 s as the SOLE protection; now it is
        #    only a margin on top of the deterministic drains).
        time.sleep(_restore_drain_s('CRM_RESTORE_SETTLE_S', 1.0, max_s=30.0))
        # 6) Connection registry: every application-owned connection must
        #    be CLOSED (drained requests/jobs/crons closed theirs in their
        #    `finally` blocks). live_count() sweeps closed connections and
        #    returns the number of still-OPEN ones - a non-zero value means
        #    the bookkeeping lies -> abort. The registry never
        #    force-closes anything.
        open_conns = DB_REGISTRY.live_count()
        if open_conns:
            raise DB_RESTORE.RestoreError(
                'connections_not_closed',
                '%d application database connection(s) still open after the '
                'drain; the restore was NOT performed.' % open_conns, 409)
        # 7) Cross-process fence: one write transaction on the CURRENT db
        #    sets restore_fence=1 (the separate redirect-engine process
        #    refuses offer writes while it is set) and pins the epoch.
        epoch0 = DB_RESTORE.fence_acquire(db_path, timeout_s=15.0)
        # 8) Flush the WAL into the main file (the backup must be standalone).
        _ckpt = get_db()
        try:
            _ckpt.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            _ckpt.close()
        # 9) MANDATORY pre-restore backup (Online Backup API, WAL-safe),
        #    independently validated - the restore aborts if it fails.
        backup_path = DB_RESTORE.unique_backup_path(backup_dir, 'pre_restore_%s_' % op_id)
        DB_RESTORE.create_online_backup(db_path, backup_path)
        bk = DB_RESTORE.validate_backup_file(backup_path)
        entry['backup_path'] = backup_path
        entry['backup_size'] = os.path.getsize(backup_path)
        entry['backup_sha256'] = bk['sha256']
        journal.mark('BACKUP_VERIFIED', {'backup_path': backup_path,
                                         'backup_sha256': bk['sha256'],
                                         'entry': entry})
        # 10) Fence verify: if the epoch moved since step 7, another
        #     process committed a write inside the quiesce window -> abort
        #     (that write must not be silently lost in the swap).
        DB_RESTORE.fence_verify(db_path, epoch0, timeout_s=15.0)
        # 10b) Final registry re-sweep (belt and suspenders): between step
        #      6 and now only the restore flow's own short-lived
        #      connections existed (checkpoint - already closed). If a
        #      future edit leaves a get_db() connection open here, abort
        #      instead of swapping underneath it.
        open_conns = DB_REGISTRY.live_count()
        if open_conns:
            raise DB_RESTORE.RestoreError(
                'connections_not_closed',
                '%d application database connection(s) still open right '
                'before the swap; the restore was NOT performed.'
                % open_conns, 409)
        # 11) Atomic swap (same volume: staging dir sits next to the DB;
        #     Windows: short retry against transient sharing violations).
        journal.mark('SWAP_STARTED', {'staged_sha256': staged_sha256,
                                      'entry': entry})
        DB_RESTORE.swap_database(staged_path, db_path)
        swapped = True
        journal.mark('DATABASE_SWAPPED', {'staged_sha256': staged_sha256,
                                          'entry': entry})
        # 12) Post-swap validation - on failure, roll the previous database
        #     back into place (the validated backup).
        res = DB_RESTORE.validate_restored_db(db_path)
        preview = res['preview']
        entry['after_table_count'] = preview['table_count']
        entry['after_domain_count'] = preview['domains_total']
        # 13) Schema safety net: fill tables/columns the uploaded (possibly
        #     older) schema does not have, create the fence rows in the NEW
        #     database (idempotent) and re-assert WAL mode.
        _ensure_schema()
        journal.mark('POST_RESTORE_VALIDATED', {'entry': entry})
        # 14) Release the fence on the CURRENT database (the new one).
        DB_RESTORE.fence_release(db_path)
        # 15) History (table + JSONL) BEFORE the journal is marked
        #     RESTORE_COMPLETED: success is never claimed before the audit
        #     row is durable (INSERT OR REPLACE by op_id).
        entry['result'] = 'success'
        try:
            DB_RESTORE.record_restore_history(db_path, entry)
        except Exception as _he:
            print('[RESTORE] history record warning: %s' % _he)
        journal.mark('RESTORE_COMPLETED', {'entry': entry})
        # 16) Refresh in-memory state: decrypted env overrides from the NEW
        #     database (CONFIG_SCHEMA cfg:* keys only - SECRET_KEY / ADMIN_*
        #     are NOT in that schema and are structurally untouched) + the
        #     dynamic table-count cache.
        try:
            _ov = get_db()
            try:
                CONFIG_STORE.apply_db_overrides_to_environ(_ov)
            finally:
                _ov.close()
            _refresh_env_secret_values()
            get_app_table_count(force=True)
        except Exception as _re:
            print('[RESTORE] state refresh warning: %s' % _re)
    except DB_RESTORE.RestoreError as e:
        entry['error_detail'] = e.message
        _restore_after_failure(journal, entry, swapped, backup_path, db_path)
        raise
    except Exception as e:
        entry['result'] = 'failed'
        entry['error_detail'] = ('%s: %s' % (type(e).__name__, e))[:500]
        _restore_after_failure(journal, entry, swapped, backup_path, db_path)
        raise
    finally:
        # 17) History for non-success outcomes (INSERT OR REPLACE by op_id:
        #     a no-op when the success path already recorded the row).
        if entry['result'] != 'success':
            try:
                DB_RESTORE.record_restore_history(db_path, entry)
            except Exception as _he:
                print('[RESTORE] history record warning: %s' % _he)
        # 18) ALWAYS (success, failure, abort): release the fence
        #     (idempotent best-effort), resume the scheduler, exit
        #     maintenance + quiescing. An aborted restore must never leave
        #     the application locked.
        try:
            DB_RESTORE.fence_release(db_path)
        except Exception:
            pass
        if sched is not None:
            try:
                sched.resume()
            except Exception:
                pass
        _QUIESCING = False
        _MAINTENANCE['active'] = False
        _MAINTENANCE['reason'] = None
    return {
        'op_id': op_id,
        'entry': entry,
        'preview': preview,
        'backup': {'path': entry['backup_path'],
                   'sha256': entry['backup_sha256'],
                   'size': entry['backup_size']},
    }


def _run_watchlist_check(watchlist_id=None):
    """Body of the watchlist RDAP probe (executed in the background via _job_start)."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        if watchlist_id is not None:
            rows = cursor.execute(
                "SELECT * FROM domain_watchlist WHERE id = ?", (watchlist_id,)).fetchall()
        else:
            rows = cursor.execute(
                "SELECT * FROM domain_watchlist WHERE status = 'watching' "
                "ORDER BY updated_at ASC LIMIT ?", (WATCHLIST_SYNC_MAX_PER_CALL,)).fetchall()
        now_iso = datetime.now().isoformat()
        results = []
        for r in rows:
            probe = _watchlist_probe_domain(r['domain_name'])
            res = probe['result']
            became_available = False
            cursor.execute(
                "UPDATE domain_watchlist SET last_checked_at = ?, last_check_result = ?, "
                "updated_at = ? WHERE id = ?", (now_iso, res, now_iso, r['id']))
            if res == 'available' and r['status'] != 'available':
                cursor.execute(
                    "UPDATE domain_watchlist SET status = 'available', "
                    "first_available_at = ? WHERE id = ?", (now_iso, r['id']))
                became_available = True
                _watchlist_alert_available(r['domain_name'], r['target_budget'], r['reason'])
            conn.commit()
            results.append({'id': r['id'], 'domain': r['domain_name'], 'result': res,
                            'detail': probe['detail'], 'became_available': became_available})
        return {'success': True, 'checked': len(results), 'results': results}
    except Exception as e:
        return {'success': False, 'error': str(e)}
    finally:
        conn.close()


def _run_fix_price_drift(domain_ids=None):
    """Body of the Fix Price Drift (Align All to CRM) - runs in the background via _job_start."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        if domain_ids:
            ph = ','.join(['?'] * len(domain_ids))
            rows = cursor.execute(
                "SELECT * FROM domains WHERE status = 'Actif' AND id IN (" + ph + ")",
                domain_ids).fetchall()
        else:
            rows = cursor.execute(
                "SELECT d.* FROM domains d WHERE d.status = 'Actif' AND ("
                "  (SELECT a.buynow_price FROM afternic_sync a "
                "     WHERE a.domain_name = d.domain_name) IS NOT NULL OR "
                "  (SELECT s.bin_price FROM sellerhub_sync s "
                "     WHERE s.domain_name = d.domain_name) IS NOT NULL OR "
                "  (SELECT af.selling_price FROM atom_sync af "
                "     WHERE af.domain_name = d.domain_name) IS NOT NULL OR "
                "  (SELECT se.price FROM sedo_sync se "
                "     WHERE se.domain_name = d.domain_name) IS NOT NULL OR "
                "  (SELECT dy.price FROM dynadot_sync dy "
                "     WHERE dy.domain_name = d.domain_name) IS NOT NULL OR "
                "  (SELECT u.price FROM ud_sync u "
                "     WHERE u.domain_name = d.domain_name) IS NOT NULL ) "
                "ORDER BY d.domain_name ASC").fetchall()
        rows = rows[:50]
        results = []
        for r in rows:
            d = row_to_dict(r)
            try:
                res = _omni_list_single_domain(
                    conn, d,
                    buy_now=d.get('buy_now_price'),
                    min_offer=d.get('min_offer'),
                    floor_price=d.get('floor_price'))
                results.append({'domain': d['domain_name'],
                                'success': bool(res.get('success')),
                                'error': res.get('error')})
                conn.commit()
            except Exception as e:
                results.append({'domain': d['domain_name'], 'success': False,
                                'error': str(e)[:150]})
        return {'success': True, 'processed': len(results),
                'aligned': sum(1 for x in results if x['success']),
                'results': results}
    finally:
        conn.close()


# ============ DEAL DESK / SALES PIPELINE (Phase 5A: leads, offers, sales, LTO) ============

LEAD_STATUSES = ('New', 'Contacted', 'Negotiating', 'Countered', 'Accepted', 'Declined', 'Spam', 'Closed')
LEAD_SOURCES = ('manual', 'purelymail', 'afternic', 'sellerhub', 'atom', 'sedo', 'lander', 'unstoppable', 'other')
LEAD_TYPES = ('Inquiry', 'Offer', 'Renewal', 'Support', 'Spam', 'Other')
OFFER_STATUSES = ('New', 'Negotiating', 'Countered', 'Accepted', 'Declined', 'Spam')
TRANSFER_STATUSES = ('Pending EPP', 'In Progress', 'Completed')


def _lead_dict_with_domain(cursor, row):
    d = row_to_dict(row)
    if d.get('domain_id'):
        dr = cursor.execute("SELECT domain_name, status FROM domains WHERE id = ?",
                            (d['domain_id'],)).fetchone()
        if dr:
            d['domain_status'] = dr['status']
    return d


# ---- LTO / Installments (installment sales) ----

def _plan_from_row(cursor, r):
    d = row_to_dict(r)
    try:
        d['payments'] = json.loads(d.get('payments_json') or '[]')
    except (TypeError, ValueError):
        d['payments'] = []
    paid = round(sum(float(p.get('amount') or 0) for p in d['payments']), 2)
    d['paid_amount'] = paid
    d['remaining_amount'] = round(float(d.get('total_amount') or 0) - paid, 2)
    return d


# ============ FINANCES / LEDGER (Phase 6A: Sudos-style financial journal) ============

EXPENSE_TYPES = ('Sale', 'Purchase', 'Commission', 'Register', 'Transfer',
                 'Renew', 'Tooling', 'Advertising', 'Other')


# ============ WHITE LABEL / SOVEREIGN LANDER (Phase 7A) ============

WHITE_LABEL_SETTINGS = (
    ('brand_name', 'white_label_brand_name', 60),
    ('tagline', 'white_label_tagline', 200),
    ('logo_url', 'white_label_logo_url', 360000),
    ('favicon_url', 'white_label_favicon_url', 180000),
    ('accent_color', 'white_label_accent_color', 7),
    ('show_price', 'white_label_show_price', 1),
    ('storefront_domain', 'white_label_storefront_domain', 190),
    ('tracker_provider', 'white_label_tracker_provider', 10),
    ('tracker_id', 'white_label_tracker_id', 100),
    ('footer', 'white_label_footer', 200),
    ('vps_ip', 'white_label_vps_ip', 45),
    ('x_url', 'white_label_x_url', 300),
    ('linkedin_url', 'white_label_linkedin_url', 300),
)


def _validate_public_ipv4(raw_ip):
    """Validates that raw_ip is a globally routable public IPv4 address.
    Rejects loopback, RFC1918 private, link-local (169.254.x.x), multicast,
    unspecified, reserved, CGNAT/documentation ranges, and non-IPv4 strings.
    Returns normalized IPv4 string or None."""
    s = str(raw_ip or '').strip()
    if not s:
        return None
    try:
        addr = ipaddress.IPv4Address(s)
    except (ValueError, ipaddress.AddressValueError):
        return None
    if (
        not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or addr.is_reserved
    ):
        return None
    return str(addr)


def _resolve_sovereign_vps_ip(conn=None, db_val=None):
    """Resolves the VPS Redirect Engine public IPv4 with strict precedence:
    Settings DB (white_label_vps_ip) > env REDIRECT_ENGINE_PUBLIC_IP > unset.
    Returns (ip_str, source) where source in {'settings', 'env', 'unset'}."""
    raw_db = db_val
    if raw_db is None:
        own_conn = conn is None
        c = conn if conn is not None else get_db()
        try:
            row = c.execute(
                "SELECT value FROM app_settings WHERE key = ?",
                ('white_label_vps_ip',),
            ).fetchone()
            raw_db = (row['value'] if row else '') or ''
        finally:
            if own_conn:
                c.close()
    valid_db = _validate_public_ipv4(raw_db)
    if valid_db:
        return valid_db, 'settings'
    valid_env = _validate_public_ipv4(os.environ.get('REDIRECT_ENGINE_PUBLIC_IP', ''))
    if valid_env:
        return valid_env, 'env'
    return '', 'unset'


def _validate_brand_asset_field(field_name, raw_val):
    """Validates a White-Label logo_url or favicon_url value.
    Accepts '', http(s) URL (<= 500 chars), or validated base64 image data URI."""
    val = str(raw_val or '').strip()
    if not val:
        return ''
    if val.lower().startswith('data:'):
        from services.redirect_engine import (
            BRAND_FAVICON_MAX_BYTES,
            BRAND_LOGO_MAX_BYTES,
            decode_validated_brand_data_uri,
        )
        max_bytes = BRAND_FAVICON_MAX_BYTES if field_name == 'favicon_url' else BRAND_LOGO_MAX_BYTES
        _, _, normalized = decode_validated_brand_data_uri(val, max_bytes=max_bytes)
        return normalized
    if len(val) > 500:
        raise ValueError('%s: URL max 500 characters' % field_name)
    if not re.fullmatch(r'https?://[^\s]+', val):
        raise ValueError('%s must be a full http(s) URL or a valid PNG/JPEG/WEBP/ICO image upload' % field_name)
    return val


def _white_label_read():
    conn = get_db()
    try:
        vals = {}
        rows = conn.execute(
            "SELECT key, value FROM app_settings WHERE key IN (%s)" % ",".join("?" * len(WHITE_LABEL_SETTINGS)),
            [db_key for _, db_key, _ in WHITE_LABEL_SETTINGS]).fetchall()
        for r in rows:
            vals[r['key']] = r['value'] or ''
        return vals
    finally:
        conn.close()


def _white_label_current():
    """White-label chart keyed by 'comfortable' name (for the API / UI)."""
    vals = _white_label_read()
    defaults = {'white_label_accent_color': '#10b981', 'white_label_show_price': '1'}
    out = {}
    for name, db_key, _ in WHITE_LABEL_SETTINGS:
        out[name] = vals.get(db_key, defaults.get(db_key, ''))
    vps_ip, vps_ip_source = _resolve_sovereign_vps_ip(db_val=vals.get('white_label_vps_ip', ''))
    out['vps_ip'] = vps_ip
    out['vps_ip_source'] = vps_ip_source
    return out


def _branding_for_engine():
    """White-label chart keyed by app_settings key (for the engine HTML builders)."""
    vals = _white_label_read()
    defaults = {'white_label_accent_color': '#10b981', 'white_label_show_price': '1'}
    out = {}
    for _, db_key, _ in WHITE_LABEL_SETTINGS:
        out[db_key] = vals.get(db_key, defaults.get(db_key, ''))
    if not re.fullmatch(r'#[0-9a-fA-F]{6}', out.get('white_label_accent_color') or ''):
        out['white_label_accent_color'] = '#10b981'
    return out


# ============ MULTI-CHANNEL ALERTS & SNAPSHOTS (Phase 8A) ============

def _mask_webhook_url(u):
    """Masks a webhook URL for display (host + last 8 characters)."""
    if not u:
        return ''
    try:
        p = urllib.parse.urlparse(u)
        tail = (p.path or '')[-8:]
        return f"{p.scheme}://{p.netloc}{('/' + tail) if tail else ''}  (masked)"
    except Exception:
        return '(masked)'


def _alert_channels_shape():
    cfg = _alert_channel_config()
    return {
        'slack': {'configured': bool(cfg['slack_url']), 'url_masked': _mask_webhook_url(cfg['slack_url'])},
        'discord': {'configured': bool(cfg['discord_url']), 'url_masked': _mask_webhook_url(cfg['discord_url'])},
        'email': {'enabled': cfg['email_enabled'], 'to': cfg['email_to'], 'from': cfg['email_from']},
    }


# ============ IMPORT CENTER (Phase 3A: CSV parsing + multi-source commit) ============

IMPORT_MAX_LINES = 500
IMPORT_MAX_FILE_BYTES = 10 * 1024 * 1024
IMPORT_SOURCES = ('auto', 'afternic', 'sedo', 'atom', 'sudos', 'spaceship', 'generic')
IMPORT_HEADER_ALIASES = {
    'domain': ('domain', 'domain_name', 'name'),
    'buy_now_price': ('buy_now_price', 'buynow_price', 'buy_now', 'bin_price', 'bin',
                      'price', 'selling_price', 'sale_price', 'forsale_price'),
    'min_offer': ('min_offer', 'minbid_price', 'minbid', 'min_price', 'minimum_offer',
                  'make_offer_price'),
    'floor_price': ('floor_price', 'floor', 'reserve_price'),
    'target_price': ('target_price', 'target'),
    'purchase_cost': ('purchase_cost', 'purchase', 'cost', 'purchase_price', 'paid'),
    'category': ('category', 'cat'),
    'registrar': ('registrar',),
    'folder': ('folder', 'collection'),
    'notes': ('notes', 'note'),
}


def _import_num(v):
    """Tolerant parsing of a CSV amount (digits, $, thousands separators)."""
    if v in (None, ''):
        return None
    try:
        return float(str(v).replace('$', '').replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def _import_detect_source(header_cells, source_hint):
    if source_hint and source_hint != 'auto':
        return source_hint
    h = ' | '.join(str(c).lower() for c in header_cells)
    if 'buy now price' in h or 'buynow' in h:
        return 'afternic'
    if 'min bid' in h or 'minbid' in h:
        return 'sedo'
    if 'selling price' in h or 'atom' in h:
        return 'atom'
    if 'pur at' in h or 'purchased at' in h or 'reg date' in h or (
            'cost' in h and 'price' in h and 'domain' in h):
        return 'sudos'
    if 'bin price' in h or 'sellerhub' in h or 'spaceship' in h:
        return 'spaceship'
    return 'generic'


def _parse_import_csv(text, source_hint, conn):
    """Smart CSV/TSV parser (zero DB writes). Detects the separator (, ; tab), known
    headers (Afternic/Sedo/Atom/Sudos/Spaceship) or the raw list
    domain[,bin[,min_offer[,cost]]]. Capped at 500 domains.
    Returns (items, invalid_lines, detected_source). Raises ValueError if blocking."""
    raw_lines = str(text).replace('\r\n', '\n').replace('\r', '\n').split('\n')
    lines = [(idx, ln) for idx, ln in enumerate(raw_lines, start=1) if ln.strip()]
    if not lines:
        raise ValueError('No data lines provided')
    first = lines[0][1]
    probe = '\n'.join(ln for _, ln in lines[:25])
    counts = {c: probe.count(c) for c in (',', ';', '\t')}
    best = max(counts, key=lambda c: counts[c])
    delim = best if counts[best] > 0 else None

    def _split(ln):
        if delim is None:
            return [ln.strip()]
        return list(next(csv.reader([ln], delimiter=delim), []))

    def _norm_header(c):
        return re.sub(r'[^a-z0-9]+', '_', str(c or '').strip().lower()).strip('_')

    first_cells = _split(first)
    first_norm = [_norm_header(c) for c in first_cells]
    # FIX (2026-11-23): a header named "domain" / "name" is "normalized" to
    # <word>.com by the legacy rule (bare label -> .com) and created a fake
    # "domain.com" line on import. Known header words are therefore headers too.
    is_header = (not normalize_domain_name(first_cells[0] if first_cells else '')) \
        or (first_norm and first_norm[0] in IMPORT_HEADER_ALIASES['domain'])
    colmap = {}
    if is_header:
        for i, c in enumerate(first_norm):
            for field, aliases in IMPORT_HEADER_ALIASES.items():
                if field not in colmap and c in aliases:
                    colmap[field] = i
        if 'domain' not in colmap:
            colmap['domain'] = 0
        data_lines = lines[1:]
    else:
        colmap = {'domain': 0}
        ncols = max(len(_split(ln)) for _, ln in lines)
        if ncols > 1:
            colmap['buy_now_price'] = 1
        if ncols > 2:
            colmap['min_offer'] = 2
        if ncols > 3:
            colmap['purchase_cost'] = 3
        data_lines = lines

    detected = _import_detect_source(first_cells if is_header else [], source_hint)
    items, invalid, seen, valid_total = [], [], set(), 0
    for idx, ln in data_lines:
        cells = _split(ln)
        raw_dom = cells[colmap['domain']] if colmap['domain'] < len(cells) else ''
        dn = normalize_domain_name(raw_dom)
        if not dn:
            invalid.append({'line': idx, 'raw': ln.strip()[:120], 'reason': 'invalid domain name'})
            continue
        if dn in seen:
            invalid.append({'line': idx, 'raw': ln.strip()[:120], 'reason': 'duplicate in file'})
            continue
        seen.add(dn)
        valid_total += 1
        if len(items) >= IMPORT_MAX_LINES:
            invalid.append({'line': idx, 'raw': ln.strip()[:120],
                            'reason': 'exceeds 500-domain limit'})
            continue
        item = {'domain_name': dn, 'tld': '.' + dn.split('.')[-1]}
        for field in ('buy_now_price', 'min_offer', 'floor_price', 'target_price',
                      'purchase_cost'):
            i = colmap.get(field)
            item[field] = _import_num(cells[i]) if i is not None and i < len(cells) else None
        for field in ('category', 'registrar', 'folder', 'notes'):
            i = colmap.get(field)
            if i is None or i >= len(cells):
                item[field] = None
            else:
                item[field] = str(cells[i]).strip() or None
        if item['buy_now_price'] and item['buy_now_price'] > 0:
            missing = [f for f in ('target_price', 'floor_price', 'min_offer')
                       if item[f] is None]
            if missing:
                tgt, flr, mnof = _calibrate_prices(item['buy_now_price'], conn)
                if 'target_price' in missing and tgt is not None:
                    item['target_price'] = tgt
                if 'floor_price' in missing and flr is not None:
                    item['floor_price'] = flr
                if 'min_offer' in missing and mnof is not None:
                    item['min_offer'] = mnof
        items.append(item)
    if valid_total > IMPORT_MAX_LINES:
        raise ValueError('Maximum %d domains per import (%d valid lines)'
                         % (IMPORT_MAX_LINES, valid_total))
    return items, invalid, detected


# ============ DISCOVER UNTRACKED (local mirrors + remote APIs ?live=1) ============



# ============ RENEWAL COSTS (per year) ============

def _sync_domain_renewal_cost(conn, domain_id):
    """Keep domains.renewal_cost aligned with the LATEST RENEWAL year (year >= 2) in renewal_costs.
    Year 1 = purchase price (not a renewal): if no year >= 2 is recorded,
    the known/estimated renewal price is kept (never overwritten by the purchase price)."""
    try:
        conn.execute(
            "UPDATE domains SET renewal_cost = (SELECT cost FROM renewal_costs WHERE domain_id = ? AND year_number >= 2 ORDER BY year_number DESC LIMIT 1) "
            "WHERE id = ? AND EXISTS (SELECT 1 FROM renewal_costs WHERE domain_id = ? AND year_number >= 2)",
            (domain_id, domain_id, domain_id)
        )
        conn.commit()
    except Exception as e:
        print(f"[RENEWAL-COST] sync failed: {e}")





# ============ AFTERNIC PORTFOLIO API (read-only sync) ============

def _mirror_afternic_domain(cursor, dom_id, name, rd, now_iso):
    """Local mirror of an Afternic domain object: afternic_sync + marketplace_listings row + marketplaces column.

    `rd` = Afternic JSON object (buynowPrice in micro-units...). Returns the display status (CHECK constraint)."""
    list_status = (rd.get('listStatus') or '').upper()
    cursor.execute('''
        INSERT INTO afternic_sync (domain_name, list_status, buynow_price, minbid_price, floor_price,
                                   intake_style, landing_page, fast_transfer_status, views_30d, leads_30d,
                                   raw_json, last_synced_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
        ON CONFLICT(domain_name) DO UPDATE SET
            list_status = excluded.list_status,
            buynow_price = excluded.buynow_price,
            minbid_price = excluded.minbid_price,
            floor_price = excluded.floor_price,
            intake_style = excluded.intake_style,
            landing_page = excluded.landing_page,
            fast_transfer_status = excluded.fast_transfer_status,
            raw_json = excluded.raw_json,
            last_synced_at = excluded.last_synced_at
    ''', (name, list_status, _to_usd(rd.get('buynowPrice')), _to_usd(rd.get('minbidPrice')),
          _to_usd(rd.get('floorPrice')), rd.get('intakeStyle'), rd.get('landingPage'),
          rd.get('fastTransferStatus'), json.dumps(rd, default=str), now_iso))
    disp = {'ACTIVE': 'Active', 'SOLD': 'Sold', 'ON_HOLD': 'Pending', 'PENDING_VERIFICATION': 'Pending'}.get(
        list_status, 'Inactive')  # CHECK constraint: Active/Inactive/Sold/Pending
    existing = cursor.execute(
        "SELECT id FROM marketplace_listings WHERE domain_id = ? AND marketplace = 'Afternic'",
        (dom_id,)).fetchone()
    if existing:
        cursor.execute('UPDATE marketplace_listings SET listing_price = ?, listing_status = ? WHERE id = ?',
                       (_to_usd(rd.get('buynowPrice')) or 0, disp, existing['id']))
    else:
        cursor.execute(
            "INSERT INTO marketplace_listings (domain_id, marketplace, listing_url, listing_price, listing_status, listed_date) "
            "VALUES (?, 'Afternic', ?, ?, ?, ?)",
            (dom_id, f'https://afternic.com/{name}', _to_usd(rd.get('buynowPrice')) or 0, disp, date.today().isoformat()))
    cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (dom_id,)).fetchone()[0] or ''
    mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
    mkt.add('afternic')
    cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), dom_id))
    return disp


def _process_afternic_sales(conn, sales_raw, via='sync'):
    """Inserts new Afternic sales into domain_sales + sets the domain status to 'Vendu'.

    Returns the list of new sales (already deduplicated via afternic_sales_seen).
    """
    cursor = conn.cursor()
    new_sales = []
    for s in [normalize_afternic_sale(x) for x in (sales_raw or [])]:
        if not s['transaction_id'] or not s['domain_name']:
            continue
        if cursor.execute('SELECT 1 FROM afternic_sales_seen WHERE transaction_id = ?', (s['transaction_id'],)).fetchone():
            continue
        drow = cursor.execute('SELECT id, domain_name, purchase_cost, status FROM domains WHERE domain_name = ?', (s['domain_name'],)).fetchone()
        if not drow:
            continue  # domain outside the CRM -> ignored (reported in the sync result)
        price = s['price'] or 0
        purchase = drow['purchase_cost'] or 0
        net = round(price - purchase, 2)
        roi = round((net / purchase) * 100, 1) if purchase > 0 else 0
        sale_date = s['sold_at'] or date.today().isoformat()
        # domain_sales.domain_id is UNIQUE (1 domain = 1 sale): if a sale already exists
        # (manual or previous sync), no re-insertion - the transaction is marked as seen.
        already = cursor.execute('SELECT id FROM domain_sales WHERE domain_id = ?', (drow['id'],)).fetchone()
        inserted = False
        if not already:
            cursor.execute(
                "INSERT INTO domain_sales (domain_id, sale_price, sale_channel, marketplace, outbound_method, "
                "closing_method, sale_date, purchase_cost, net_profit, roi_percentage, buyer_info, notes) "
                "VALUES (?, ?, 'Inbound', 'Afternic', NULL, 'Afternic', ?, ?, ?, ?, '', ?)",
                (drow['id'], price, sale_date, purchase, net, roi, f"Detected via Afternic Portfolio API ({via})"))
            if (drow['status'] or '') != 'Vendu':
                cursor.execute("UPDATE domains SET status = 'Vendu' WHERE id = ?", (drow['id'],))
            inserted = True
        cursor.execute('INSERT OR IGNORE INTO afternic_sales_seen (transaction_id, domain_id, detected_at) VALUES (?, ?, ?)',
                       (s['transaction_id'], drow['id'], datetime.now().isoformat()))
        if inserted:
            _enqueue_pending_delist(conn, drow['id'], drow['domain_name'], reason='sold_afternic')
            s['detected_local'] = True
            s['domain_id'] = drow['id']
            new_sales.append(s)
    conn.commit()
    # Universal Delist Cascade: auto-detected Afternic sale -> delist from the OTHER marketplaces + Purelymail
    for s in new_sales:
        try:
            _finalize_or_retry_delist(conn, s.get('domain_id'), s['domain_name'],
                                      reason='sold_afternic', exclude_mp='afternic',
                                      delete_local_domain=False)
        except Exception as e:
            print(f"[CASCADE] {s.get('domain_name')}: {e}")
    return new_sales


def _atom_disp(status):
    """Atom status -> marketplace_listings display status (CHECK: Active/Inactive/Sold/Pending)."""
    s = (status or '').lower()
    if 'transfer complete' in s or 'sold' in s:
        return 'Sold'
    if 'approved' in s or 'active' in s or 'live' in s:
        return 'Active'
    if 'pend' in s or 'review' in s or 'submit' in s:
        return 'Pending'
    return 'Inactive'


def _mirror_atom_domain(cursor, dom_id, name, rd, now_iso):
    """Local mirror of an Atom listing: atom_sync + marketplace_listings row + marketplaces column.

    `rd` = Atom JSON object (prices in plain USD). Returns the display status (CHECK constraint)."""
    from atom import to_float as _atom_f
    cursor.execute('''
        INSERT INTO atom_sync (domain_name, listing_id, status, full_price, selling_price, category,
                               listing_type, description, raw_json, last_synced_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(domain_name) DO UPDATE SET
            listing_id = excluded.listing_id,
            status = excluded.status,
            full_price = excluded.full_price,
            selling_price = excluded.selling_price,
            category = excluded.category,
            listing_type = excluded.listing_type,
            description = excluded.description,
            raw_json = excluded.raw_json,
            last_synced_at = excluded.last_synced_at
    ''', (name, rd.get('id'), rd.get('status'), _atom_f(rd.get('full_price')),
          _atom_f(rd.get('selling_price')), rd.get('primary_category'),
          (rd.get('listing_type') or '').lower(), (rd.get('description') or '')[:2000],
          json.dumps(rd, default=str), now_iso))
    disp = _atom_disp(rd.get('status'))
    price = _atom_f(rd.get('selling_price'))
    existing = cursor.execute(
        "SELECT id FROM marketplace_listings WHERE domain_id = ? AND marketplace = 'Atom'",
        (dom_id,)).fetchone()
    if existing:
        cursor.execute('UPDATE marketplace_listings SET listing_price = ?, listing_status = ? WHERE id = ?',
                       (price or 0, disp, existing['id']))
    else:
        cursor.execute(
            "INSERT INTO marketplace_listings (domain_id, marketplace, listing_url, listing_price, listing_status, listed_date) "
            "VALUES (?, 'Atom', ?, ?, ?, ?)",
            (dom_id, f'https://www.atom.com/domain/{name}', price or 0, disp, date.today().isoformat()))
    cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (dom_id,)).fetchone()[0] or ''
    mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
    mkt.add('atom')
    cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), dom_id))
    return disp


def _validate_atom_write_resp(resp):
    if isinstance(resp, dict):
        err_at = extract_atom_payload_error(resp)
        if err_at:
            raise RuntimeError(f"Atom API error: {err_at}")
        if not resp or (set(resp.keys()) == {'raw'} and not resp.get('id')):
            raise RuntimeError("Atom API error: empty or unconfirmed response")


def _process_atom_sales(conn, sales_raw, via='sync'):
    """Inserts new Atom sales into domain_sales + sets the domain status to 'Vendu'.

    Returns the list of new sales (deduplicated via atom_sales_seen)."""
    cursor = conn.cursor()
    new_sales = []
    for s in [normalize_atom_sale(x) for x in (sales_raw or [])]:
        if not s['sale_key'] or not s['domain_name']:
            continue
        if cursor.execute('SELECT 1 FROM atom_sales_seen WHERE sale_key = ?', (s['sale_key'],)).fetchone():
            continue
        drow = cursor.execute('SELECT id, domain_name, purchase_cost, status FROM domains WHERE domain_name = ?',
                              (s['domain_name'],)).fetchone()
        if not drow:
            continue  # domain outside the CRM -> ignored (reported in the sync result)
        price = float(s['price'] or 0)
        purchase = float(drow['purchase_cost'] or 0)
        raw_comm = (s.get('raw') or {}).get('commission') if isinstance(s.get('raw'), dict) else None
        if s.get('net') is not None and price > 0:
            commission_amt = max(0.0, round(price - float(s['net']), 2))
        elif raw_comm is not None:
            try:
                commission_amt = max(0.0, round(float(raw_comm), 2))
            except (TypeError, ValueError):
                commission_amt = 0.0
        else:
            commission_amt = 0.0
        gross_rev = round(price - commission_amt, 2)
        net = round(gross_rev - purchase, 2)
        roi = round((net / purchase) * 100, 1) if purchase > 0 else 0
        sale_date = s['sold_at'] or date.today().isoformat()
        already = cursor.execute('SELECT id FROM domain_sales WHERE domain_id = ?', (drow['id'],)).fetchone()
        inserted = False
        if not already:
            cursor.execute(
                "INSERT INTO domain_sales (domain_id, sale_price, sale_channel, marketplace, outbound_method, "
                "closing_method, sale_date, purchase_cost, net_profit, roi_percentage, buyer_info, notes, "
                "commission_amount, gross_revenue) "
                "VALUES (?, ?, 'Inbound', 'Atom', NULL, 'Atom', ?, ?, ?, ?, '', ?, ?, ?)",
                (drow['id'], price, sale_date, purchase, net, roi,
                 f"Detected via Atom Seller API ({via})", commission_amt, gross_rev))
            if (drow['status'] or '') != 'Vendu':
                cursor.execute("UPDATE domains SET status = 'Vendu' WHERE id = ?", (drow['id'],))
            inserted = True
        cursor.execute('INSERT OR IGNORE INTO atom_sales_seen (sale_key, domain_id, detected_at) VALUES (?, ?, ?)',
                       (s['sale_key'], drow['id'], datetime.now().isoformat()))
        if inserted:
            _enqueue_pending_delist(conn, drow['id'], drow['domain_name'], reason='sold_atom')
            s['detected_local'] = True
            s['domain_id'] = drow['id']
            new_sales.append(s)
    conn.commit()
    # Universal Delist Cascade: auto-detected Atom sale -> delist from the OTHER marketplaces + Purelymail
    for s in new_sales:
        try:
            _finalize_or_retry_delist(conn, s.get('domain_id'), s['domain_name'],
                                      reason='sold_atom', exclude_mp='atom',
                                      delete_local_domain=False)
        except Exception as e:
            print(f"[CASCADE] {s.get('domain_name')}: {e}")
    return new_sales


# ============ AFTERNIC PHASE 2: USER-TRIGGERED WRITES ============

def _afternic_fields_from_request(data):
    """JSON payload (USD, lowercase accepted) -> Afternic API fields (validated enums). Raises ValueError."""
    fields = {}
    for src in ('buynow_price', 'minbid_price', 'floor_price'):
        v = data.get(src)
        if v is not None and v != '':
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise ValueError(f'{src} invalid (number expected)')
            if v < 0:
                raise ValueError(f'{src} must be >= 0')
            fields[src] = v
    lp = (data.get('landing_page') or '').strip().upper()
    if lp:
        if lp not in AfternicClient.LANDING_PAGES:
            raise ValueError(f'invalid landing_page: {lp} (SALES_TYPE | PARKING_TYPE)')
        fields['landing_page'] = lp
    ist = (data.get('intake_style') or '').strip().upper()
    if ist:
        if ist not in AfternicClient.INTAKE_STYLES:
            raise ValueError(f'invalid intake_style: {ist} (BUYNOW | PRICE_FORM | CUSTOM_LANDER)')
        fields['intake_style'] = ist
    if data.get('display_name'):
        fields['display_name'] = str(data['display_name']).strip()
    for src in ('show_lander_buynow_option', 'show_lander_make_offer_option', 'show_lander_lease_to_own_option'):
        if data.get(src) is not None:
            fields[src] = bool(data[src])
    if data.get('hidden') is not None:
        fields['hidden'] = bool(data['hidden'])
    return fields


def _afternic_park_dns(conn, domain, steps):
    """Afternic DNS preparation:
      - If the domain is on Cloudflare (NS *.ns.cloudflare.com or dns_provider='Cloudflare'):
        * Nameserver changes are STRICTLY FORBIDDEN (no restore and no NS parking).
        * The Afternic TXT record (.env) is pushed and verified directly via the Cloudflare API.
      - Otherwise (standard registrar):
        1. Read the current NS.
        2. Restore the default NS if needed.
        3. Add the Afternic TXT via the registrar API (non-destructive).
        4. Apply the parking NS dns1/dns2.afternic.com.
        5. Re-read the listing status."""
    cursor = conn.cursor()
    _, is_on_cf = _cloudflare_locked(cursor, domain['id'])
    adapter = RegistrarManager.get_adapter(domain['registrar'])
    api_status = adapter.check_api_status() if adapter.is_configured() else {'status': 'not_configured'}
    domain_name = domain['domain_name']
    preset_ns = DNS_PRESETS['afternic']['nameservers']
    report = {'ns': {'current': [], 'base': [], 'restored': False, 'waited': 0},
              'txt': {'host': None, 'value': None, 'added': False, 'verified': None, 'source': 'none'},
              'parking': {'ns': preset_ns, 'pushed': False, 'waited': 0, 'applied': None},
              'listing': {'status': None, 'ft_status': None, 'verified': False},
              'manual_actions': []}
    try:
        wait_s = int(os.getenv('AFTERNIC_NS_WAIT', '3'))
    except (TypeError, ValueError):
        wait_s = 3
    wait_s = max(0, min(wait_s, 10))

    # --- Special branch: domain on Cloudflare (NS locked, TXT via the Cloudflare API) ---
    if is_on_cf:
        cur_ns = [ns.strip() for ns in (domain.get('current_nameservers') or '').split(',') if ns.strip()]
        report['ns']['current'] = cur_ns
        steps.append({'step': 'restore_base_ns', 'status': 'skipped',
                      'detail': 'Domain on Cloudflare (active website): Nameservers locked'})
        txt = _marketplace_txt('afternic')
        if txt:
            report['txt']['host'] = txt['host']
            report['txt']['value'] = txt['value']
            if CLOUDFLARE.is_configured():
                try:
                    cf_res = CLOUDFLARE.ensure_txt_record(domain_name, txt['host'], txt['value'], 300)
                    verified_cf = CLOUDFLARE.has_txt_record(domain_name, txt['host'], txt['value'])
                    report['txt'].update(added=True, verified=verified_cf, source='cloudflare_api')
                    steps.append({'step': 'txt_verification', 'status': 'ok',
                                  'detail': f'TXT {txt["host"]} ' +
                                            ('already in place on Cloudflare' if cf_res.get('already_present') else 'pushed via Cloudflare API')})
                except Exception as e:
                    steps.append({'step': 'txt_verification', 'status': 'failed', 'detail': f'Cloudflare TXT: {str(e)[:180]}'})
                    report['manual_actions'].append(f'Add in Cloudflare: TXT {txt["host"]} = "{txt["value"]}"')
            else:
                steps.append({'step': 'txt_verification', 'status': 'manual',
                              'detail': f'Cloudflare API not configured: add TXT {txt["host"]} = "{txt["value"]}"'})
                report['manual_actions'].append(f'Add in Cloudflare: TXT {txt["host"]} = "{txt["value"]}"')
        else:
            steps.append({'step': 'txt_verification', 'status': 'skipped',
                          'detail': 'AFTERNIC_VERIFY_TXT_VALUE not configured in .env'})

        steps.append({'step': 'parking_ns', 'status': 'skipped',
                      'detail': 'Domain on Cloudflare: Cloudflare Nameservers kept (NS change forbidden)'})
        report['parking']['applied'] = True
        mkt = set(m.strip() for m in (domain.get('marketplaces') or '').split(',') if m.strip())
        mkt.add('afternic')
        cursor.execute("UPDATE domains SET marketplaces = ?, dns_configured = 1 WHERE id = ?",
                       (",".join(sorted(mkt)), domain['id']))
        conn.commit()
        audit_dns(conn, domain['id'], 'afternic_park_dns', 'Cloudflare',
                  {'ns': cur_ns, 'txt': bool(txt), 'api': 'cloudflare'}, 'success')
        try:
            remote = AFTERNIC.get_domain(domain_name)
            ls = (remote.get('listStatus') or '').upper()
            fts = (remote.get('fastTransferStatus') or '').upper()
            report['listing'] = {'status': ls or None, 'ft_status': fts or None, 'verified': ls == 'ACTIVE'}
            steps.append({'step': 'listing_status', 'status': 'ok' if ls == 'ACTIVE' else 'warning',
                          'detail': f"Listing status: {ls or '?'}"
                                    + (f' (FastTransfer: {fts})' if fts else '')})
        except RuntimeError as e:
            steps.append({'step': 'listing_status', 'status': 'warning',
                          'detail': f"Listing status not readable: {str(e)[:120]}"})
        return report

    def _confirm_ns(label, expected_ns):
        if wait_s:
            time.sleep(wait_s)
        try:
            re_ns, _st = _live_ns({'domain_name': domain_name, 'current_nameservers': ','.join(expected_ns)}, adapter)
        except Exception:
            re_ns = []
        ok = api_status.get('status') == 'ok' and bool(re_ns) \
            and {n.lower() for n in re_ns} == {n.lower() for n in expected_ns}
        steps.append({'step': f'{label}_applied', 'status': 'ok' if ok else 'warning',
                      'detail': (f'{label} confirmed: {", ".join(re_ns)}') if ok
                               else f'{label} pushed via API (DNS propagation in progress) - use Verify'})
        return ok

    # --- 1. Current NS ---
    cur_ns, api_status = _live_ns(domain, adapter)
    api_ok = api_status.get('status') == 'ok'
    report['ns']['current'] = cur_ns
    base_ns = [ns.strip() for ns in (domain.get('base_nameservers') or '').split(',') if ns.strip()]
    report['ns']['base'] = base_ns
    on_parking = _parking_marketplace(cur_ns) == 'afternic'

    # --- 2. Restore the default NS if custom/parked elsewhere ---
    if on_parking:
        steps.append({'step': 'restore_base_ns', 'status': 'skipped',
                      'detail': 'NS already on Afternic parking - no restoration'})
    else:
        parked = _parking_marketplace(cur_ns) or _detect_ns_lander_provider(cur_ns, domain.get("registrar") or "")
        need_restore = bool(parked) or (bool(base_ns) and bool(cur_ns)
                                        and {n.lower() for n in cur_ns} != {n.lower() for n in base_ns})
        if need_restore:
            ok, new_ns, note = _restore_to_base_ns(conn, domain, adapter, api_status, steps)
            if ok and note == 'restored':
                report['ns']['restored'] = True
                report['ns']['base'] = new_ns or base_ns
            elif not ok:
                steps.append({'step': 'restore_warning', 'status': 'warning',
                              'detail': 'Base NS not restored - the Afternic listing stays active; fix via the DNS Manager'})
                report['manual_actions'].append('Restore the domain default NS (DNS Manager / registrar console).')
        elif not cur_ns and not base_ns:
            steps.append({'step': 'restore_base_ns', 'status': 'warning',
                          'detail': 'Current NS unknown and no base NS recorded'})
        else:
            steps.append({'step': 'restore_base_ns', 'status': 'skipped', 'detail': 'NS already in base position'})

    # --- 3. Quick confirmation of the default NS ---
    if report['ns']['restored']:
        report['ns']['waited'] = wait_s
        _confirm_ns('Default NS', report['ns']['base'])

    # --- 4. Afternic TXT (account, .env): idempotent + verified ---
    txt = _marketplace_txt('afternic')
    if txt:
        report['txt']['host'] = txt['host']
        report['txt']['value'] = txt['value']
        already = False
        if api_ok and hasattr(adapter, 'list_dns_records'):
            try:
                recs = adapter.list_dns_records(domain_name).get('records') or []
                already = any(str(r.get('type', '')).upper() == 'TXT'
                              and str(r.get('value') or r.get('content') or r.get('data') or '') == str(txt['value'])
                              for r in recs if isinstance(r, dict))
            except Exception:
                already = False
        if already:
            steps.append({'step': 'txt_verification', 'status': 'ok',
                          'detail': f'TXT {txt["host"]} already in place'})
            report['txt'].update(added=True, verified=True, source='api')
        elif api_ok:
            try:
                adapter.add_dns_record(domain_name, 'TXT', txt['host'], txt['value'], 300)
                report['txt'].update(added=True, source='api')
                steps.append({'step': 'txt_verification', 'status': 'ok',
                              'detail': f'TXT {txt["host"]} pushed via API'})
                if hasattr(adapter, 'list_dns_records'):
                    try:
                        recs = adapter.list_dns_records(domain_name).get('records') or []
                        report['txt']['verified'] = any(
                            str(r.get('type', '')).upper() == 'TXT'
                            and str(r.get('value') or r.get('content') or r.get('data') or '') == str(txt['value'])
                            for r in recs if isinstance(r, dict))
                    except Exception:
                        report['txt']['verified'] = None
                else:
                    report['txt']['verified'] = None
            except Exception as e:
                steps.append({'step': 'txt_verification', 'status': 'failed', 'detail': str(e)[:200]})
                report['manual_actions'].append(f'Add manually: TXT {txt["host"]} = "{txt["value"]}" (registrar console).')
        else:
            steps.append({'step': 'txt_verification', 'status': 'manual',
                          'detail': f'To add manually: TXT {txt["host"]} = "{txt["value"]}" '
                                     f'({api_status.get("message", "Registrar API not connected")})'})
            report['manual_actions'].append(f'Add manually: TXT {txt["host"]} = "{txt["value"]}" (registrar console).')
    else:
        steps.append({'step': 'txt_verification', 'status': 'skipped',
                      'detail': 'AFTERNIC_VERIFY_TXT_VALUE not configured in .env'})

    # --- 5. NS parking ---
    if on_parking:
        steps.append({'step': 'parking_ns', 'status': 'skipped', 'detail': 'NS already on Afternic parking'})
        report['parking']['applied'] = True
    else:
        pushed, _err = _push_ns(domain, adapter, preset_ns, api_status, steps, 'parking_ns')
        if pushed:
            report['parking']['pushed'] = True
            report['parking']['waited'] = wait_s
            report['parking']['applied'] = _confirm_ns('Parking NS', preset_ns)
        else:
            report['manual_actions'].append(f'Set the Afternic parking NS: {", ".join(preset_ns)} (registrar console).')

    # --- 6. DB + audit ---
    if on_parking:
        final_ns = cur_ns
    elif report['parking']['pushed'] or not api_ok:
        final_ns = preset_ns
    else:
        final_ns = [ns.strip() for ns in (domain.get('current_nameservers') or '').split(',') if ns.strip()]
    cursor.execute("UPDATE domains SET current_nameservers = ?, dns_configured = 1 WHERE id = ?",
                   (",".join(final_ns), domain['id']))
    mkt = set(m.strip() for m in (domain.get('marketplaces') or '').split(',') if m.strip())
    mkt.add('afternic')
    cursor.execute("UPDATE domains SET marketplaces = ? WHERE id = ?", (",".join(sorted(mkt)), domain['id']))
    conn.commit()
    audit_dns(conn, domain['id'], 'afternic_park_dns', domain.get('registrar', ''),
              {'ns': final_ns, 'txt': bool(txt), 'api': api_status.get('status'),
               'waited_ns': report['ns']['waited'] + report['parking']['waited']}, 'success')

    # --- 7. Re-read the listing status ---
    try:
        remote = AFTERNIC.get_domain(domain_name)
        ls = (remote.get('listStatus') or '').upper()
        fts = (remote.get('fastTransferStatus') or '').upper()
        report['listing'] = {'status': ls or None, 'ft_status': fts or None, 'verified': ls == 'ACTIVE'}
        steps.append({'step': 'listing_status', 'status': 'ok' if ls == 'ACTIVE' else 'warning',
                      'detail': f"Listing status: {ls or '?'}"
                                + (f' (FastTransfer: {fts})' if fts else '')
                                + ('' if ls == 'ACTIVE' else ' - not ACTIVE yet')})
    except RuntimeError as e:
        steps.append({'step': 'listing_status', 'status': 'warning',
                      'detail': f"Listing status not readable: {str(e)[:120]}"})
    return report


def _afternic_unpark_dns(conn, domain, steps):
    """Afternic de-parking: removes the verification TXT (via Cloudflare if on CF, else the Registrar)
    + restores the base NS only if the domain is not on Cloudflare."""
    cursor = conn.cursor()
    _, is_on_cf = _cloudflare_locked(cursor, domain['id'])
    adapter = RegistrarManager.get_adapter(domain['registrar'])
    api_status = adapter.check_api_status() if adapter.is_configured() else {'status': 'not_configured'}
    domain_name = domain['domain_name']
    txt = _marketplace_txt('afternic')
    if txt:
        if is_on_cf and CLOUDFLARE.is_configured():
            try:
                CLOUDFLARE.remove_txt_record(domain_name, txt['host'], txt['value'])
                steps.append({'step': 'txt_removed', 'status': 'ok',
                              'detail': f'TXT {txt["host"]} removed on Cloudflare via API'})
            except Exception as e:
                steps.append({'step': 'txt_removed', 'status': 'failed', 'detail': str(e)[:200]})
        elif not is_on_cf and api_status.get('status') == 'ok':
            try:
                if hasattr(adapter, 'remove_dns_record'):
                    adapter.remove_dns_record(domain_name, 'TXT', txt['host'], txt['value'])
                    steps.append({'step': 'txt_removed', 'status': 'ok',
                                  'detail': f'TXT {txt["host"]} removed via API'})
                else:
                    steps.append({'step': 'txt_removed', 'status': 'manual',
                                  'detail': 'Registrar API without DNS deletion - remove manually'})
            except Exception as e:
                steps.append({'step': 'txt_removed', 'status': 'failed', 'detail': str(e)[:200]})
        else:
            steps.append({'step': 'txt_removed', 'status': 'manual',
                          'detail': f'Remove manually: TXT {txt["host"]} = "{txt["value"]}"'})

    if is_on_cf:
        steps.append({'step': 'restore_base_ns', 'status': 'skipped',
                      'detail': 'Domain on Cloudflare: Nameservers locked'})
        return

    cur_ns, _ = _live_ns(domain, adapter)
    if _ns_matches_marketplace(cur_ns, 'afternic'):
        ok, new_ns, note = _restore_to_base_ns(conn, domain, adapter, api_status, steps)
        if ok and note == 'restored':
            try:
                wait_s = int(os.getenv('AFTERNIC_NS_WAIT', '3'))
            except (TypeError, ValueError):
                wait_s = 3
            wait_s = max(0, min(wait_s, 10))
            if wait_s:
                time.sleep(wait_s)
            try:
                re_ns, _st = _live_ns(domain, adapter)
            except Exception:
                re_ns = []
            if api_status.get('status') == 'ok' and re_ns:
                steps.append({'step': 'ns_restored_applied', 'status': 'ok',
                              'detail': f'Default NS confirmed: {", ".join(re_ns)}'})
            else:
                steps.append({'step': 'ns_restored_applied', 'status': 'warning',
                              'detail': 'Default NS pushed (propagation in progress)'})
    else:
        steps.append({'step': 'restore_base_ns', 'status': 'skipped',
                      'detail': 'NS not on Afternic - nothing to restore'})


# ============ SPACESHIP SELLERHUB: Atom marketplace (read + writes) ============

def _mirror_sellerhub_domain(cursor, dom_id, name, item, now_iso):
    """Local mirror of a SellerHub listing: sellerhub_sync + marketplace_listings row + marketplaces column.

    `item` = normalized object (lowercase status, USD prices). Returns the display status (CHECK constraint)."""
    status = (item.get('status') or '').lower()
    cursor.execute('''
        INSERT INTO sellerhub_sync (domain_name, display_name, description, status, bin_price, bin_price_enabled,
                                    min_price, min_price_enabled, raw_json, last_synced_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(domain_name) DO UPDATE SET
            display_name = excluded.display_name,
            description = excluded.description,
            status = excluded.status,
            bin_price = excluded.bin_price,
            bin_price_enabled = excluded.bin_price_enabled,
            min_price = excluded.min_price,
            min_price_enabled = excluded.min_price_enabled,
            raw_json = excluded.raw_json,
            last_synced_at = excluded.last_synced_at
    ''', (name, item.get('display_name'), item.get('description'), status, item.get('bin_price'),
          int(bool(item.get('bin_price_enabled'))), item.get('min_price'),
          int(bool(item.get('min_price_enabled'))), json.dumps(item.get('raw') or {}, default=str), now_iso))
    disp = {'onsale': 'Active', 'leaseactive': 'Active', 'sold': 'Sold',
            'saleprocessing': 'Pending', 'privatesale': 'Pending', 'verifying': 'Pending'}.get(status, 'Inactive')
    existing = cursor.execute(
        "SELECT id FROM marketplace_listings WHERE domain_id = ? AND marketplace = 'Spaceship'",
        (dom_id,)).fetchone()
    if existing:
        cursor.execute('UPDATE marketplace_listings SET listing_price = ?, listing_status = ? WHERE id = ?',
                       (item.get('bin_price') or 0, disp, existing['id']))
    else:
        cursor.execute(
            "INSERT INTO marketplace_listings (domain_id, marketplace, listing_url, listing_price, listing_status, listed_date) "
            "VALUES (?, 'Spaceship', ?, ?, ?, ?)",
            (dom_id, f'https://www.spaceship.com/application/domains/{name}',
             item.get('bin_price') or 0, disp, date.today().isoformat()))
    cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (dom_id,)).fetchone()[0] or ''
    mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
    mkt.add('spaceship')
    cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), dom_id))
    return disp


def _process_sellerhub_sales(conn, sales_raw, via='sync'):
    """Inserts new SellerHub sales into domain_sales + sets the domain status to 'Vendu'.

    Returns the list of new sales (deduplicated via sellerhub_sales_seen,
    key = domain|date - the sales report exposes no transaction ID)."""
    cursor = conn.cursor()
    new_sales = []
    for s in [normalize_sellerhub_sale(x) for x in (sales_raw or [])]:
        if not s['sale_key'] or not s['domain_name']:
            continue
        if cursor.execute('SELECT 1 FROM sellerhub_sales_seen WHERE sale_key = ?', (s['sale_key'],)).fetchone():
            continue
        drow = cursor.execute('SELECT id, domain_name, purchase_cost, status FROM domains WHERE domain_name = ?', (s['domain_name'],)).fetchone()
        if not drow:
            continue  # domain outside the CRM -> ignored (reported in the sync result)
        price = float(s['sale_price'] or 0)
        purchase = float(drow['purchase_cost'] or 0)
        raw_comm = (s.get('raw') or {}).get('commission') if isinstance(s.get('raw'), dict) else None
        if s.get('payout') is not None and price > 0:
            commission_amt = max(0.0, round(price - float(s['payout']), 2))
        elif raw_comm is not None:
            try:
                commission_amt = max(0.0, round(float(raw_comm), 2))
            except (TypeError, ValueError):
                commission_amt = 0.0
        else:
            commission_amt = 0.0
        gross_rev = round(price - commission_amt, 2)
        net = round(gross_rev - purchase, 2)
        roi = round((net / purchase) * 100, 1) if purchase > 0 else 0
        sale_date = s['sold_at'] or date.today().isoformat()
        # domain_sales.domain_id is UNIQUE (1 domain = 1 sale): if a sale already exists
        # (manual or previous sync), no re-insertion - the sale is marked as seen.
        already = cursor.execute('SELECT id FROM domain_sales WHERE domain_id = ?', (drow['id'],)).fetchone()
        inserted = False
        if not already:
            notes = f"Detected via Spaceship SellerHub API ({via})"
            if s['payout'] is not None:
                notes += f" - declared payout ${s['payout']:,.2f}"
            if s['source']:
                notes += f" - source: {s['source']}"
            cursor.execute(
                "INSERT INTO domain_sales (domain_id, sale_price, sale_channel, marketplace, outbound_method, "
                "closing_method, sale_date, purchase_cost, net_profit, roi_percentage, buyer_info, notes, "
                "commission_amount, gross_revenue) "
                "VALUES (?, ?, 'Inbound', 'Spaceship', NULL, 'Spaceship SellerHub', ?, ?, ?, ?, '', ?, ?, ?)",
                (drow['id'], price, sale_date, purchase, net, roi, notes, commission_amt, gross_rev))
            if (drow['status'] or '') != 'Vendu':
                cursor.execute("UPDATE domains SET status = 'Vendu' WHERE id = ?", (drow['id'],))
            inserted = True
        cursor.execute('INSERT OR IGNORE INTO sellerhub_sales_seen (sale_key, domain_id, detected_at) VALUES (?, ?, ?)',
                       (s['sale_key'], drow['id'], datetime.now().isoformat()))
        if inserted:
            _enqueue_pending_delist(conn, drow['id'], drow['domain_name'], reason='sold_spaceship')
            s['detected_local'] = True
            s['domain_id'] = drow['id']
            new_sales.append(s)
    conn.commit()
    # Universal Delist Cascade: auto-detected SellerHub sale -> delist from the OTHER marketplaces + Purelymail
    for s in new_sales:
        try:
            _finalize_or_retry_delist(conn, s.get('domain_id'), s['domain_name'],
                                      reason='sold_spaceship', exclude_mp='spaceship',
                                      delete_local_domain=False)
        except Exception as e:
            print(f"[CASCADE] {s.get('domain_name')}: {e}")
    return new_sales


# ============ ATOM MARKETPLACE (Seller API): read + triggered writes ============



def _mirror_dynadot_domain(cursor, dom_id, name, state):
    """Local mirror of the Dynadot state (open marketplace / Other Registrar) -> marketplace_listings (DY)
    + marketplaces column. `state` = {for_sale_type, price, ...} or None (domain absent from Dynadot).

    'Buy Now' + price -> Active (listed, mirrored price); otherwise -> 'Non-listed' (no DY row).
    Read-only on the Dynadot side (nothing is written there). Returns 'listed' | 'non_liste'."""
    for_sale_type = (state or {}).get('for_sale_type') or ''
    price = None
    if for_sale_type == 'Buy Now':
        pstr = re.sub(r'[^\d.]', '', (state or {}).get('price') or '')
        if pstr:
            try:
                price = float(pstr)
            except ValueError:
                price = None
    listed = (for_sale_type == 'Buy Now') and (price is not None)
    # dynadot_sync mirror (hub /api/hub/dynadot)
    try:
        if state is not None:
            _fst = (state or {}).get('for_sale_type') or ''
            _vst = (state or {}).get('verify_status') or ''
            _mo = None
            for _k in ('min_offer_price', 'min_offer', 'make_offer_price', 'min_offer_usd'):
                if (state or {}).get(_k) not in (None, ''):
                    try:
                        _mo = float((state or {}).get(_k)); break
                    except (TypeError, ValueError):
                        pass
            cursor.execute(
                "INSERT OR REPLACE INTO dynadot_sync (domain_name, verify_status, for_sale_type, price, min_offer, raw_json, last_synced_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (name, _vst, _fst, price if price is not None else 0, _mo, json.dumps(state), datetime.now().isoformat()))
        else:
            cursor.execute("DELETE FROM dynadot_sync WHERE domain_name = ?", (name,))
    except Exception as e:
        # No more silent failures: a dynadot_sync mirror failure must surface
        # in the Terminal CRM (domain + mirror table + error type only, never
        # a secret). The mirror is best-effort: the function keeps running.
        logging.warning("[MIRROR] dynadot_sync mirror failed for %s: %s: %s",
                        name, type(e).__name__, str(e)[:150])
    existing = cursor.execute(
        "SELECT id FROM marketplace_listings WHERE domain_id = ? AND marketplace = 'Dynadot'",
        (dom_id,)).fetchone()
    if listed:
        listing_url = f'https://www.dynadot.com/market/listing/{name}'
        if existing:
            cursor.execute(
                "UPDATE marketplace_listings SET listing_price = ?, listing_status = 'Active', "
                "listing_url = ? WHERE id = ?", (price, listing_url, existing['id']))
        else:
            cursor.execute(
                "INSERT INTO marketplace_listings (domain_id, marketplace, listing_url, listing_price, "
                "listing_status, listed_date) VALUES (?, 'Dynadot', ?, ?, 'Active', ?)",
                (dom_id, listing_url, price, date.today().isoformat()))
        cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (dom_id,)).fetchone()[0] or ''
        mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
        if 'dynadot' not in mkt:
            mkt.add('dynadot')
            cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), dom_id))
        return 'listed'
    # Not listed: removes any stale DY row + drops the marketplaces token
    if existing:
        cursor.execute("DELETE FROM marketplace_listings WHERE id = ?", (existing['id'],))
    cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (dom_id,)).fetchone()[0] or ''
    mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
    if 'dynadot' in mkt:
        mkt.discard('dynadot')
        cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), dom_id))
    return 'non_liste'


# Unstoppable listing statuses that mean "published or on the way to
# published" (the live UD API reports 'open' for a live listing and
# pending*/external variants for a no-transfer listing awaiting the
# ownership TXT verification on the zone).
_UD_PENDING_LISTING_PREFIXES = ('pending', 'external', 'unverified', 'awaiting',
                                'verification', 'draft')


def _mirror_unstoppable_domain(cursor, dom_id, name, listing):
    """Local mirror of the Unstoppable state (marketplace User API) -> ud_sync
    + marketplace_listings (UD) + marketplaces column.
    `listing` = normalized dict (_parse_listing) or None (domain absent from the
    UD account / not listed). 'active' + price -> 'Active'; a no-transfer
    (external) listing still awaiting ownership TXT verification -> 'Pending'
    mirror that syncs must NEVER wipe; anything else -> 'Non-listed'
    (stale rows removed, marketplaces token dropped)."""
    price = (listing or {}).get('price_usd')
    min_offer = (listing or {}).get('min_offer_usd')
    status_l = str((listing or {}).get('status') or '').lower()
    listed = bool(listing) and bool(listing.get('active')) and (
        (price is not None and price > 0) or (min_offer is not None and min_offer > 0))
    pending = (not listed and bool(listing) and bool(
        listing.get('id') is not None or status_l.startswith(_UD_PENDING_LISTING_PREFIXES)))
    # ud_sync mirror (hub /api/hub/unstoppable)
    try:
        if listing is not None:
            cursor.execute(
                "INSERT OR REPLACE INTO ud_sync (domain_name, listing_id, listing_status, price, min_offer, raw_json, last_synced_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (name, listing.get('id'), status_l or 'pending',
                 price if price is not None else 0, min_offer,
                 json.dumps(listing.get('raw') or {}), datetime.now().isoformat()))
        else:
            cursor.execute("DELETE FROM ud_sync WHERE domain_name = ?", (name,))
    except Exception as e:
        # No more silent failures: a ud_sync mirror failure must surface in
        # the Terminal CRM (domain + mirror table + error type only, never a
        # secret). The mirror is best-effort: the function keeps running.
        logging.warning("[MIRROR] ud_sync mirror failed for %s: %s: %s",
                        name, type(e).__name__, str(e)[:150])
    existing = cursor.execute(
        "SELECT id FROM marketplace_listings WHERE domain_id = ? AND marketplace = 'Unstoppable'",
        (dom_id,)).fetchone()
    listing_url = f'https://unstoppabledomains.com/manage?domain={name}'
    if pending:
        # No-transfer listing awaiting ownership verification: keep the
        # mirror (Pending) instead of wiping it on the next sync.
        try:
            mp_price = price if price is not None else (min_offer or 0)
            if existing:
                cursor.execute(
                    "UPDATE marketplace_listings SET listing_price = ?, listing_status = 'Pending', "
                    "listing_url = ? WHERE id = ?", (mp_price, listing_url, existing['id']))
            else:
                cursor.execute(
                    "INSERT INTO marketplace_listings (domain_id, marketplace, listing_url, listing_price, "
                    "listing_status, listed_date) VALUES (?, 'Unstoppable', ?, ?, 'Pending', ?)",
                    (dom_id, listing_url, mp_price, date.today().isoformat()))
            cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (dom_id,)).fetchone()[0] or ''
            mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
            if 'unstoppable' not in mkt:
                mkt.add('unstoppable')
                cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), dom_id))
        except Exception as e:
            # No more silent failures: a pending UD mirror failure must
            # surface in the Terminal CRM (domain + mirror table + error
            # type only, never a secret). The 'pending' status is kept.
            logging.warning("[MIRROR] ud_pending mirror failed for %s (marketplace_listings): %s: %s",
                            name, type(e).__name__, str(e)[:150])
        return 'pending'
    if listed:
        mp_price = price if price is not None else (min_offer or 0)
        if existing:
            cursor.execute(
                "UPDATE marketplace_listings SET listing_price = ?, listing_status = 'Active', "
                "listing_url = ? WHERE id = ?", (mp_price, listing_url, existing['id']))
        else:
            cursor.execute(
                "INSERT INTO marketplace_listings (domain_id, marketplace, listing_url, listing_price, "
                "listing_status, listed_date) VALUES (?, 'Unstoppable', ?, ?, 'Active', ?)",
                (dom_id, listing_url, mp_price, date.today().isoformat()))
        cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (dom_id,)).fetchone()[0] or ''
        mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
        if 'unstoppable' not in mkt:
            mkt.add('unstoppable')
            cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), dom_id))
        return 'listed'
    # Not listed: removes any stale UD row + drops the marketplaces token
    if existing:
        cursor.execute("DELETE FROM marketplace_listings WHERE id = ?", (existing['id'],))
    cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (dom_id,)).fetchone()[0] or ''
    mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
    if 'unstoppable' in mkt:
        mkt.discard('unstoppable')
        cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), dom_id))
    return 'non_liste'


_UD_TLD_CACHE = {'tlds': None, 'ts': 0.0}
_UD_TLD_CACHE_TTL = 21600.0
_UD_TLD_CACHE_LOCK = threading.Lock()
_UD_UNSUPPORTED_TLDS_FALLBACK = frozenset({
    'si', 'fr', 'de', 'eu', 'it', 'es', 'nl', 'be', 'ch', 'at', 'pl', 'cz',
    'sk', 'hu', 'ro', 'bg', 'hr', 'rs', 'gr', 'pt', 'se', 'no', 'dk', 'fi',
    'ie', 'lu', 'lt', 'lv', 'ee', 'jp', 'kr', 'cn', 'ru', 'br', 'au', 'nz',
    'za', 'sg', 'hk', 'tw', 'in', 'mx', 'ar', 'cl', 'pe', 'il', 'tr', 'ua',
    'kz', 'vn', 'th', 'id', 'my', 'ph', 'pk', 'ng', 'ke', 'eg', 'ma', 'tn',
    'dz', 'sa', 'ae',
})
_TLD_UNSUPPORTED_RE = re.compile(
    r'(unsupported\s+tld|tld\s+(is\s+)?not\s+supported|extension\s+(is\s+)?not\s+supported|'
    r'unsupported\s+domain\s+extension|invalid\s+tld|tld\s+not\s+allowed|'
    r'does\s+not\s+support\s+this\s+tld|domain\s+extension\s+not\s+allowed|'
    r'not\s+an\s+eligible\s+tld|unsupported\s+extension)',
    re.I,
)
ATOM_PREMIUM_ELIGIBLE_TLDS = frozenset({
    'com', 'ai', 'io', 'co', 'org', 'net', 'xyz', 'app', 'gg', 'tech',
    'vc', 'so', 'ly', 'me', 'tv', 'cc', 'bet',
})


def _extract_domain_tld(domain_name):
    """Returns lowercase TLD without leading dot (e.g. 'com', 'si')."""
    dom = str(domain_name or '').strip().lower().rstrip('.')
    if '.' not in dom:
        return ''
    return dom.rsplit('.', 1)[-1].lstrip('.')


def _parse_ud_tld_list(raw):
    """Normalizes a ud_tld_list response into a frozenset of lowercase TLDs."""
    items = None
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        for key in ('tlds', 'data', 'items', 'supportedTlds', 'extensions'):
            val = raw.get(key)
            if isinstance(val, list):
                items = val
                break
    if not items:
        return frozenset()
    out = set()
    for it in items:
        if isinstance(it, str):
            val = it.strip().lower().lstrip('.')
        elif isinstance(it, dict):
            val = str(it.get('tld') or it.get('name') or it.get('extension') or '').strip().lower().lstrip('.')
        else:
            val = ''
        if val:
            out.add(val)
    return frozenset(out)


def _get_ud_supported_tlds(conn=None):
    """Returns cached supported TLDs for Unstoppable Domains (memory -> app_settings -> ud_tld_list)."""
    now = time.time()
    with _UD_TLD_CACHE_LOCK:
        cached = _UD_TLD_CACHE.get('tlds')
        if cached and (now - float(_UD_TLD_CACHE.get('ts') or 0.0)) < _UD_TLD_CACHE_TTL:
            return cached
    if conn is not None:
        try:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = 'ud_tld_list_cache'"
            ).fetchone()
            if row and row[0]:
                obj = json.loads(row[0])
                tlds = _parse_ud_tld_list(obj.get('tlds') if isinstance(obj, dict) else None)
                ts_db = float(obj.get('ts') or 0.0) if isinstance(obj, dict) else 0.0
                if tlds and (now - ts_db) < 86400.0:
                    with _UD_TLD_CACHE_LOCK:
                        _UD_TLD_CACHE['tlds'] = tlds
                        _UD_TLD_CACHE['ts'] = ts_db
                    return tlds
        except Exception:
            pass
    if UD_MARKET is not None and UD_MARKET.is_configured() and hasattr(UD_MARKET, '_action'):
        try:
            raw = UD_MARKET._action('ud_tld_list', {}, timeout=15)
            tlds = _parse_ud_tld_list(raw)
            if tlds:
                with _UD_TLD_CACHE_LOCK:
                    _UD_TLD_CACHE['tlds'] = tlds
                    _UD_TLD_CACHE['ts'] = now
                if conn is not None:
                    try:
                        conn.execute(
                            "INSERT INTO app_settings (key, value) VALUES ('ud_tld_list_cache', ?) "
                            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (json.dumps({'tlds': sorted(tlds), 'ts': now}),),
                        )
                        conn.commit()
                    except Exception:
                        pass
                return tlds
        except Exception:
            pass
    return None


def _is_ud_tld_supported(domain_name, conn=None):
    """Checks whether domain_name's TLD is supported on Unstoppable Domains."""
    tld = _extract_domain_tld(domain_name)
    if not tld:
        return False, 'Missing TLD'
    supported = _get_ud_supported_tlds(conn=conn)
    if supported:
        if tld in supported:
            return True, ''
        return False, f'TLD .{tld} is not supported by Unstoppable Domains'
    if tld in _UD_UNSUPPORTED_TLDS_FALLBACK:
        return False, f'TLD .{tld} is not supported by Unstoppable Domains'
    return True, ''


def _is_tld_rejection_error(err_or_msg):
    """Detects upstream marketplace API errors indicating an unsupported TLD."""
    msg = str(err_or_msg or '').strip()
    if not msg:
        return False
    return bool(_TLD_UNSUPPORTED_RE.search(msg))


def _resolve_atom_listing_type(domain_name, price_bin, atom_threshold, allow_auto_premium=False):
    """Chooses 'standard' by default (0 Atom AI credits) or 'premium' only on explicit opt-in."""
    if not allow_auto_premium:
        return 'standard', None
    tld = _extract_domain_tld(domain_name)
    if float(price_bin) >= float(atom_threshold):
        if tld in ATOM_PREMIUM_ELIGIBLE_TLDS:
            return 'premium', None
        return 'standard', f'Atom listing switched to standard (TLD .{tld} outside Premium/Plus scope)'
    return 'standard', None


def _unstoppable_external_flow(conn, domain_id, domain_name, price_bin, price_min=None):
    """External (no-transfer) Unstoppable listing flow for a domain that is
    OUTSIDE the UD account (list for sale without transferring in, 3% fee).
    1) Pushes the UD ownership verification TXT (UNSTOPPABLE_VERIFY_TXT_*) on
       the AUTHORITATIVE DNS provider (NS-aware: Cloudflare or the registrar
       adapter matching the live nameservers - never the label adapter when
       the zone is served elsewhere).
    2) Creates the lazy marketplace listing via ud_listing_create without any
       portfolio precheck; UD activates it once the TXT check passes on the
       zone (badge 'External' on the UD dashboard).
    Never raises. Returns:
      {'ok': bool, 'status': 'pending'|'manual'|'skipped'|'error', 'detail': str,
       'route': str, 'txt_pushed': bool, 'listing_id': int|None,
       'signature_required': bool}
    """
    out = {'ok': False, 'status': 'error', 'detail': '', 'route': '',
           'txt_pushed': False, 'listing_id': None, 'signature_required': False}
    if UD_MARKET is None or not UD_MARKET.is_configured():
        out['detail'] = ('UNSTOPPABLE_API_KEY missing (ud_ key: Account Settings > Advanced > '
                         'MCP API Key) - external listing impossible')
        return out
    _ud_ok, _ud_reason = _is_ud_tld_supported(domain_name, conn=conn)
    if not _ud_ok:
        out['status'] = 'skipped'
        out['reason'] = 'unsupported_tld'
        out['detail'] = _ud_reason
        return out
    txt = _marketplace_txt('unstoppable')
    host = (txt.get('host') or '@').strip() or '@' if txt else '@'
    value = ((txt.get('value') or '').strip() if txt else '')
    if not value:
        out['status'] = 'manual'
        out['detail'] = ('UNSTOPPABLE_VERIFY_TXT_VALUE not configured (Settings > TXT Ownership Center). '
                         'Copy the verification token from the Unstoppable "List for sale" flow and '
                         'add the TXT record manually: TXT {} = <token>'.format(host))
    else:
        try:
            route, provider, _action = _resolve_txt_push_route(conn.cursor(), domain_id, None)
        except Exception:
            route, provider = 'manual', ''
        out['route'] = provider or route
        try:
            if route == 'cloudflare':
                if CLOUDFLARE.is_configured():
                    CLOUDFLARE.ensure_txt_record(domain_name, host, value, 300)
                    out['txt_pushed'] = True
                else:
                    out['status'] = 'manual'
                    out['detail'] = ('Cloudflare API not configured - add the TXT record manually: '
                                     'TXT {} = <verification token>'.format(host))
            elif route == 'registrar':
                adapter = RegistrarManager.get_adapter(provider)
                adapter.add_dns_record(domain_name, 'TXT', host, value, 300)
                out['txt_pushed'] = True
            else:
                out['status'] = 'manual'
                out['detail'] = ('No active DNS API for this zone (Cloudflare or a supported registrar) '
                                 '- add the TXT record manually: TXT {} = <verification token>'.format(host))
        except Exception as e:
            out['status'] = 'manual'
            out['detail'] = ('TXT push via {} failed: {} - add the TXT record manually'.format(
                provider or 'DNS', str(e)[:120]))
    # Create the (lazy) external listing regardless of the TXT push outcome:
    # UD activates it once ownership is verified on the zone.
    try:
        res = UD_MARKET.create_external_marketplace_listing(
            domain_name, float(price_bin),
            min_offer_usd=float(price_min) if price_min else None)
    except Exception as e:
        if _is_tld_rejection_error(e):
            out['status'] = 'skipped'
            out['reason'] = 'unsupported_tld'
            out['detail'] = f'Unstoppable TLD not supported: {str(e)[:120]}'
            return out
        out['detail'] = ((out['detail'] + ' | ') if out['detail'] else '') + \
                        'Unstoppable API error: {}'.format(str(e)[:160])
        return out
    if not isinstance(res, dict) or not res.get('success'):
        err = (res or {}).get('error') if isinstance(res, dict) else 'unexpected response'
        if _is_tld_rejection_error(err):
            out['status'] = 'skipped'
            out['reason'] = 'unsupported_tld'
            out['detail'] = f'Unstoppable TLD not supported: {str(err)[:120]}'
            return out
        if 'not found in your portfolio' in str(err).lower():
            # Live-confirmed UD constraint (2026-11-26, verified against the
            # full OpenAPI spec + available-tools list + ud_api_specs_search):
            # the public User/MCP API cannot CREATE the initial external
            # (no-transfer) listing - ud_listing_create only accepts domains
            # already in the UD portfolio. The one-time onboarding happens on
            # the Unstoppable website (KB: "How to List Externally Owned
            # Domains": Bulk Listing page, CSV). The ownership TXT is already
            # in place (pushed above), so UD activates the listing quickly
            # after the website step; once it exists, the CRM mirrors it on
            # the next UD sync and manages it fully via the API (price sync,
            # offers, delist). The ud_authenticated_url_get action provides a
            # one-time auto-login deep link (5 min, single use) to the exact
            # page, so the manual step is a single click.
            magic = ''
            try:
                au = UD_MARKET._action("ud_authenticated_url_get", {"path": "/list"}, timeout=15)
                if isinstance(au, dict) and au.get("url"):
                    magic = str(au["url"])
            except Exception:
                magic = ''
            out['status'] = 'manual'
            detail = ('Unstoppable API cannot CREATE the initial external listing for a domain not yet '
                      'in the UD portfolio (live refusal: {0}) - one-time manual step on the Unstoppable '
                      'website: https://unstoppabledomains.com/list (Bulk Listing page, CSV: header '
                      '"Domain,For Sale,Price (USD)" + row "{1},yes,${2}"). The ownership TXT is already '
                      'in place on the DNS, so UD activates the listing quickly after verification{3}; '
                      'once it exists, the CRM mirrors it automatically and manages it via the API '
                      '(price sync, offers, delist).').format(
                          str(err)[:80], domain_name, '{:,.0f}'.format(float(price_bin)),
                          ' (if Unstoppable issues a new TXT token, paste it in Settings > TXT Ownership '
                          'Center and the CRM will push it to the DNS)' if out['txt_pushed'] else '')
            if magic:
                detail += ' One-click auto-login link (valid 5 minutes, single use): ' + magic
            out['detail'] = ((out['detail'] + ' | ') if out['detail'] else '') + detail
        else:
            out['detail'] = ((out['detail'] + ' | ') if out['detail'] else '') + \
                            'External listing refused by Unstoppable: {}'.format(str(err)[:160] or 'unknown reason')
        return out
    out['ok'] = True
    out['listing_id'] = res.get('listing_id')
    out['signature_required'] = bool(res.get('signature_required'))
    if out['signature_required']:
        out['status'] = 'manual'
        out['detail'] = ((out['detail'] + ' | ') if out['detail'] else '') + \
                        'Unstoppable requires a signature to finalize this listing - confirm it in https://unstoppabledomains.com/list'
    elif out['txt_pushed']:
        out['status'] = 'pending'
        out['detail'] = ('External listing created - ownership TXT pushed via {}; Unstoppable activates '
                         'the listing once the TXT check passes (a few minutes; badge "External" on the '
                         'UD dashboard, the TXT record must stay intact to remain active)'.format(
                             out['route'] or 'DNS'))
    return out


def _sync_ud_offers_to_leads(conn, adapter):
    """Idempotent sync of received Unstoppable offers (ud_offers_list, read-only
    on the UD side) into the leads table (source='unstoppable', type='Offer').
    - Filters portfolio domains (status != 'Vendu').
    - Deduplicates by reference (external_id=ud_offer:<id>) or, when no reference,
      by (domain_id + source + offer_amount): an existing lead
      (status/content) is NEVER overwritten.
    - Never raises: an API error is reported in the result.
    Returns {'offers_synced': int, 'offers_total': int, 'error': str|None}."""
    res = {'offers_synced': 0, 'offers_total': 0, 'error': None}
    try:
        data = adapter.list_offers()
    except Exception as e:
        res['error'] = _mask_log_secrets(str(e)[:200])
        return res
    if not isinstance(data, dict):
        res['error'] = 'ud_offers_list: unexpected response (dict expected)'
        return res
    items = data.get('offers')
    if not isinstance(items, list):
        for _k in ('items', 'results', 'data'):
            if isinstance(data.get(_k), list):
                items = data[_k]
                break
    if not isinstance(items, list):
        res['error'] = 'ud_offers_list: offers list missing from the response'
        return res
    res['offers_total'] = len(items)
    cursor = conn.cursor()
    now_iso = datetime.now().isoformat()
    for it in items:
        if not isinstance(it, dict):
            continue
        dom = str(it.get('domain') or it.get('name') or it.get('domainName') or '').strip().lower()
        if not dom:
            continue
        row = cursor.execute(
            "SELECT id FROM domains WHERE domain_name = ? AND status != 'Vendu'", (dom,)).fetchone()
        if not row:
            continue
        domain_id = row['id']
        # Amount: the *InCents keys are divided by 100 (UD convention),
        # the plain keys are considered as dollars (defensive response shape).
        amount = None
        for _k in ('offerAmountInCents', 'amountInCents', 'priceInCents'):
            if it.get(_k) not in (None, ''):
                try:
                    amount = float(it[_k]) / 100.0
                except (TypeError, ValueError):
                    amount = None
                break
        if amount is None:
            for _k in ('offerAmount', 'amount', 'price', 'value'):
                if it.get(_k) not in (None, ''):
                    try:
                        amount = float(it[_k])
                    except (TypeError, ValueError):
                        amount = None
                    break
        raw_id = it.get('id') or it.get('offerId') or it.get('offer_id')
        ext_id = 'ud_offer:%s' % str(raw_id).strip() if raw_id not in (None, '') else None
        dup = None
        if ext_id:
            dup = cursor.execute(
                "SELECT id FROM leads WHERE domain_id = ? AND source = 'unstoppable' AND external_id = ?",
                (domain_id, ext_id)).fetchone()
        elif amount is not None:
            dup = cursor.execute(
                "SELECT id FROM leads WHERE domain_id = ? AND source = 'unstoppable' AND type = 'Offer' AND offer_amount = ?",
                (domain_id, amount)).fetchone()
        if dup:
            continue
        buyer = str(it.get('buyerEmail') or it.get('email') or it.get('buyer') or '').strip()[:255]
        note = str(it.get('note') or it.get('message') or '').strip()
        msg = (('Offer: %d USD from Unstoppable Domains\n' % int(amount)) if amount is not None
               else 'Offer received from Unstoppable Domains\n')
        if note:
            msg += note[:4000]
        try:
            cursor.execute(
                "INSERT INTO leads (domain_name, domain_id, source, type, buyer_email, message, "
                "status, offer_amount, external_id, created_at, updated_at) "
                "VALUES (?, ?, 'unstoppable', 'Offer', ?, ?, 'New', ?, ?, ?, ?)",
                (dom, domain_id, buyer or None, msg, amount, ext_id, now_iso, now_iso))
            res['offers_synced'] += 1
        except Exception as e:
            res['error'] = _mask_log_secrets(str(e)[:200])
            break
    if res['offers_synced']:
        try:
            send_telegram(
                "Unstoppable Domains: %d new offer(s) synced to the Deal Desk." % res['offers_synced'],
                cooldown_key='ud_offers_sync')
        except Exception:
            pass
    return res


# ============ SELLERHUB PHASE 2: USER-TRIGGERED WRITES ============

def _sellerhub_fields_from_request(data):
    """JSON payload -> SellerHub API fields (bin_price, min_price, description, display_name). Raises ValueError."""
    fields = {}
    for src, dst in (('buynow_price', 'bin_price'), ('min_offer', 'min_price')):
        v = data.get(src)
        if v is not None and v != '':
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise ValueError(f'{src} invalid (number expected)')
            if v < 0:
                raise ValueError(f'{src} must be >= 0')
            fields[dst] = v
    if data.get('description') is not None:
        fields['description'] = str(data['description'])
    if data.get('display_name') is not None:
        fields['display_name'] = str(data['display_name'])
    return fields


def _sellerhub_dns_prep(conn, domain, steps):
    """Complete DNS preparation for the SellerHub verification:
      - If the domain is on Cloudflare (NS *.ns.cloudflare.com or dns_provider='Cloudflare'):
        * Nameservers are strictly locked (no NS modification).
        * The ownership TXT provided by SellerHub is pushed directly into Cloudflare via the Cloudflare API.
      - Otherwise (standard registrar):
        1. Read the current NS.
        2. If custom NS -> restore the default NS via the registrar API.
        3. Push the SellerHub ownership TXT via the registrar API (non-destructive).
        4. Verify the listing status."""
    name = domain['domain_name']
    cursor = conn.cursor()
    _, is_on_cf = _cloudflare_locked(cursor, domain['id'])
    adapter = RegistrarManager.get_adapter(domain.get('registrar') or '')
    report = {'ns': {'current': [], 'base': [], 'restored': False, 'waited': 0},
              'txt': {'host': None, 'value': None, 'added': False, 'verified': None, 'source': 'none'},
              'listing': {'status': None, 'verified': False},
              'manual_actions': []}

    # --- 1 + 2 + 3. Nameservers handling (locked if Cloudflare) ---
    if is_on_cf:
        cur_ns = [ns.strip() for ns in (domain.get('current_nameservers') or '').split(',') if ns.strip()]
        report['ns']['current'] = cur_ns
        steps.append({'step': 'ns_restore', 'status': 'skipped',
                      'detail': 'Domain on Cloudflare (active website): Nameservers locked'})
        api_ok = False
        api_status = {'status': 'cloudflare'}
    else:
        cur_ns, api_status = _live_ns(domain, adapter)
        api_ok = api_status.get('status') == 'ok'
        report['ns']['current'] = cur_ns
        base_ns = [ns.strip() for ns in (domain.get('base_nameservers') or '').split(',') if ns.strip()]
        report['ns']['base'] = base_ns

        if not base_ns:
            steps.append({'step': 'ns_restore', 'status': 'skipped',
                          'detail': 'Current NS kept (registrar local zone)'})
        elif not cur_ns:
            steps.append({'step': 'ns_restore', 'status': 'warning',
                          'detail': f"Current NS unreadable ({api_status.get('message', 'API unavailable')})"})
        elif {n.lower() for n in cur_ns} == {n.lower() for n in base_ns}:
            steps.append({'step': 'ns_restore', 'status': 'skipped', 'detail': 'NS already in base position (default)'})
        else:
            ok, new_ns, note = _restore_to_base_ns(conn, domain, adapter, api_status, steps)
            if ok and note == 'restored':
                report['ns']['restored'] = True
                report['ns']['base'] = new_ns or base_ns

        if report['ns']['restored']:
            try:
                wait_s = int(os.getenv('SELLERHUB_NS_WAIT', '3'))
            except (TypeError, ValueError):
                wait_s = 3
            wait_s = max(0, min(wait_s, 10))
            if wait_s:
                time.sleep(wait_s)
                report['ns']['waited'] = wait_s
                try:
                    re_ns, _st = _live_ns({'domain_name': name, 'current_nameservers': ','.join(report['ns']['base'])}, adapter)
                except Exception:
                    re_ns = []
                if api_ok and re_ns and {n.lower() for n in re_ns} == {n.lower() for n in report['ns']['base']}:
                    steps.append({'step': 'ns_applied', 'status': 'ok',
                                  'detail': f'Default NS confirmed: {", ".join(re_ns)}'})
                else:
                    steps.append({'step': 'ns_applied', 'status': 'warning',
                                  'detail': 'Default NS pushed via API (propagation in progress)'})

    # --- 4 + 5. Ownership TXT: fetched from the SellerHub API -> Cloudflare API or Registrar API ---
    txt_records = []
    try:
        txt_records, _raw = SELLERHUB.get_verification_records(name)
    except RuntimeError as e:
        steps.append({'step': 'txt_fetch', 'status': 'warning',
                      'detail': f"Verification TXT not returned by the SellerHub API: {str(e)[:120]}"})
    if not txt_records:
        env_txt = _marketplace_txt('spaceship')
        if env_txt:
            txt_records = [(env_txt['host'], env_txt['value'])]

    if txt_records:
        host, value = txt_records[0]
        report['txt']['host'] = host or '@'
        report['txt']['value'] = value
        if is_on_cf:
            if CLOUDFLARE.is_configured():
                try:
                    cf_res = CLOUDFLARE.ensure_txt_record(name, host or '@', value, ttl=300)
                    verified_cf = CLOUDFLARE.has_txt_record(name, host or '@', value)
                    report['txt'].update(added=True, verified=verified_cf, source='cloudflare_api')
                    steps.append({'step': 'txt_add', 'status': 'ok',
                                  'detail': f'TXT SellerHub {host or "@"} ' +
                                            ('already in place on Cloudflare' if cf_res.get('already_present') else f'pushed via Cloudflare API: {value[:50]}')})
                except Exception as e:
                    steps.append({'step': 'txt_add', 'status': 'failed',
                                  'detail': f"Cloudflare TXT push failed: {str(e)[:140]}"})
                    report['manual_actions'].append(f'Add in Cloudflare: TXT {host or "@"} = "{value}"')
            else:
                steps.append({'step': 'txt_add', 'status': 'manual',
                              'detail': f'Cloudflare API not configured: add TXT {host or "@"} = "{value}"'})
                report['manual_actions'].append(f'Add in Cloudflare: TXT {host or "@"} = "{value}"')
        else:
            already = False
            if api_ok and hasattr(adapter, 'list_dns_records'):
                try:
                    recs = adapter.list_dns_records(name).get('records') or []
                    already = any(str(r.get('type', '')).upper() == 'TXT'
                                  and str(r.get('value') or r.get('content') or r.get('data') or '') == str(value)
                                  for r in recs if isinstance(r, dict))
                except Exception:
                    already = False
            if already:
                steps.append({'step': 'txt_add', 'status': 'ok',
                              'detail': f'TXT already in place: {host or "@"} = {value[:60]}'})
                report['txt']['added'] = True
                report['txt']['verified'] = True
                report['txt']['source'] = 'api'
            elif api_ok:
                try:
                    adapter.add_dns_record(name, 'TXT', host or '@', value, ttl=300)
                    report['txt']['added'] = True
                    report['txt']['source'] = 'api'
                    steps.append({'step': 'txt_add', 'status': 'ok',
                                  'detail': f'TXT pushed via registrar API: {host or "@"} = {value[:60]}'})
                    if hasattr(adapter, 'list_dns_records'):
                        try:
                            recs = adapter.list_dns_records(name).get('records') or []
                            report['txt']['verified'] = any(
                                str(r.get('type', '')).upper() == 'TXT'
                                and str(r.get('value') or r.get('content') or r.get('data') or '') == str(value)
                                for r in recs if isinstance(r, dict))
                        except Exception:
                            report['txt']['verified'] = None
                    else:
                        report['txt']['verified'] = None
                except Exception as e:
                    steps.append({'step': 'txt_add', 'status': 'failed',
                                  'detail': f"TXT push failed: {str(e)[:120]}"})
                    report['manual_actions'].append(f'Add manually: TXT {host or "@"} = "{value}" (registrar console)')
            else:
                steps.append({'step': 'txt_add', 'status': 'manual',
                              'detail': f'To add manually: TXT {host or "@"} = "{value}" '
                                         f'({api_status.get("message", "Registrar API not connected")})'})
                report['manual_actions'].append(f'Add manually: TXT {host or "@"} = "{value}" (registrar console).')
    else:
        steps.append({'step': 'txt_fetch', 'status': 'warning',
                      'detail': 'No TXT returned by SellerHub - verification probably already done'})

    # --- 6. Listing status ---
    try:
        item = SELLERHUB.get_listing(name)
        status = (item.get('status') or '').lower()
        report['listing']['status'] = status
        report['listing']['verified'] = status in ('onsale', 'saleprocessing', 'sold', 'privatesale', 'leaseactive')
        steps.append({'step': 'listing_status',
                      'status': 'ok' if report['listing']['verified'] else 'warning',
                      'detail': f"Listing status: {status or '?'}" + ('' if report['listing']['verified'] else ' - not verified yet')})
    except RuntimeError as e:
        steps.append({'step': 'listing_status', 'status': 'warning',
                      'detail': f"Listing status not found: {str(e)[:120]}"})
    return report


def _sellerhub_verify_status(conn, domain, steps):
    """READ-ONLY re-verification:
    - If the domain is on Cloudflare: verifies the SellerHub TXT on Cloudflare (NS locked).
    - Otherwise: verifies NS in default position + TXT at the registrar + SellerHub listing status."""
    name = domain['domain_name']
    cursor = conn.cursor()
    _, is_on_cf = _cloudflare_locked(cursor, domain['id'])
    adapter = RegistrarManager.get_adapter(domain.get('registrar') or '')
    report = {'ns': {'current': [], 'base': [], 'on_base': None},
              'txt': {'host': None, 'value': None, 'present': None},
              'listing': {'status': None, 'verified': False},
              'manual_actions': []}

    if is_on_cf:
        cur_ns = [ns.strip() for ns in (domain.get('current_nameservers') or '').split(',') if ns.strip()]
        report['ns']['current'] = cur_ns
        report['ns']['on_base'] = True
        steps.append({'step': 'ns_check', 'status': 'ok',
                      'detail': f'Domain on Cloudflare (NS locked: {", ".join(cur_ns)})'})
        api_ok = False
    else:
        cur_ns, api_status = _live_ns(domain, adapter)
        api_ok = api_status.get('status') == 'ok'
        report['ns']['current'] = cur_ns
        base_ns = [ns.strip() for ns in (domain.get('base_nameservers') or '').split(',') if ns.strip()]
        report['ns']['base'] = base_ns
        if cur_ns and base_ns:
            report['ns']['on_base'] = {n.lower() for n in cur_ns} == {n.lower() for n in base_ns}
            if report['ns']['on_base']:
                steps.append({'step': 'ns_check', 'status': 'ok', 'detail': f'NS in base position (default): {", ".join(cur_ns)}'})
            else:
                steps.append({'step': 'ns_check', 'status': 'warning',
                              'detail': f'Current NS ({", ".join(cur_ns)}) differ from the default NS ({", ".join(base_ns)})'})
        elif not base_ns:
            steps.append({'step': 'ns_check', 'status': 'ok',
                          'detail': f'Current NS: {", ".join(cur_ns) if cur_ns else "not read"}'})
        else:
            steps.append({'step': 'ns_check', 'status': 'warning',
                          'detail': f"Current NS unreadable ({api_status.get('message', 'API unavailable')})"})

    try:
        txt_records, _raw = SELLERHUB.get_verification_records(name)
    except RuntimeError:
        txt_records = []
    if not txt_records:
        env_txt = _marketplace_txt('spaceship')
        if env_txt:
            txt_records = [(env_txt['host'], env_txt['value'])]

    if txt_records:
        host, value = txt_records[0]
        report['txt']['host'] = host or '@'
        report['txt']['value'] = value
        if is_on_cf and CLOUDFLARE.is_configured():
            try:
                report['txt']['present'] = CLOUDFLARE.has_txt_record(name, host or '@', value)
                steps.append({'step': 'txt_check', 'status': 'ok' if report['txt']['present'] else 'manual',
                              'detail': f"TXT Cloudflare {host or '@'} " + ("in place" if report['txt']['present']
                              else f'not found on Cloudflare: TXT {host or "@"} = "{value}"')})
                if not report['txt']['present']:
                    report['manual_actions'].append(f'Add on Cloudflare: TXT {host or "@"} = "{value}"')
            except Exception as e:
                steps.append({'step': 'txt_check', 'status': 'warning',
                              'detail': f"Cloudflare read impossible: {str(e)[:120]}"})
        elif not is_on_cf and api_ok and hasattr(adapter, 'list_dns_records'):
            try:
                recs = adapter.list_dns_records(name).get('records') or []
                report['txt']['present'] = any(
                    str(r.get('type', '')).upper() == 'TXT'
                    and str(r.get('value') or r.get('content') or r.get('data') or '') == str(value)
                    for r in recs if isinstance(r, dict))
                steps.append({'step': 'txt_check', 'status': 'ok' if report['txt']['present'] else 'manual',
                              'detail': f"TXT {host or '@'} " + ("in place" if report['txt']['present']
                              else f'not found - to add manually: TXT {host or "@"} = "{value}"')})
                if not report['txt']['present']:
                    report['manual_actions'].append(f'Add manually: TXT {host or "@"} = "{value}" (registrar console).')
            except Exception as e:
                steps.append({'step': 'txt_check', 'status': 'warning',
                              'detail': f"Record read impossible: {str(e)[:120]}"})
        else:
            steps.append({'step': 'txt_check', 'status': 'manual',
                          'detail': f"TXT not verifiable via API - check manually: TXT {host or '@'} = {value[:60]}"})
            report['manual_actions'].append(f'Check manually: TXT {host or "@"} = "{value}"')
    try:
        item = SELLERHUB.get_listing(name)
        status = (item.get('status') or '').lower()
        report['listing']['status'] = status
        report['listing']['verified'] = status in ('onsale', 'saleprocessing', 'sold', 'privatesale', 'leaseactive')
    except RuntimeError:
        report['listing']['status'] = None
        report['manual_actions'].append('Domain absent from SellerHub - list it via List on SellerHub.')
    return report


def _sellerhub_item_from_raw(name, remote_raw, bin_price=None, min_price=None):
    """Normalized object from a raw API response (or synthetic fallback)."""
    if isinstance(remote_raw, dict) and (remote_raw.get('name') or remote_raw.get('unicodeName')):
        from sellerhub import normalize_sellerhub_listing
        return normalize_sellerhub_listing(remote_raw)
    return {'domain_name': name, 'status': 'unknown', 'display_name': None, 'description': None,
            'bin_price': bin_price, 'bin_price_enabled': bin_price is not None,
            'min_price': min_price, 'min_price_enabled': min_price is not None, 'raw': remote_raw}


# ==================== PHASE 14: CLOUDFLARE (DNS records of green-dot domains) ====================
# User rule: on domains hosted on Cloudflare (green dot) DNS records can be
# ADDED / MODIFIED / REMOVED, but CHANGING NAMESERVERS is FORBIDDEN
# (blocked with 403 in /api/dns/nameservers/<id> and /api/dns/restore_base/<id>).

CF_RECORD_TYPES = ('A', 'AAAA', 'CNAME', 'TXT', 'MX', 'NS', 'SOA', 'SRV', 'CAA')


def _cf_zone_for_domain(cursor, domain_id):
    """Returns (domain_dict, zone) if the domain is an ACTIVE zone of the Cloudflare account,
    (domain_dict, None) otherwise; (None, None) if the domain does not exist in the CRM."""
    row = cursor.execute('SELECT * FROM domains WHERE id = ?', (domain_id,)).fetchone()
    if not row:
        return None, None
    d = row_to_dict(row)
    if not CLOUDFLARE.is_configured():
        return d, None
    try:
        zone = CLOUDFLARE.find_zone(d['domain_name'])
    except Exception:
        return d, None
    if not zone or (zone.get('status') or '') != 'active':
        return d, None
    return d, zone


# ==================== PURELYMAIL CATCH-ALL 1-CLICK ====================
# Strict user rule:
# - For domains on Cloudflare Nameservers (*.ns.cloudflare.com / dns_provider='Cloudflare'),
#   enabling the Purelymail Catch-All is FORBIDDEN (403) because the Catch-All is already managed on Cloudflare.
# - For all other domains: 1 click pushes the ownership TXT + MX + SPF at the registrar,
#   adds the domain to Purelymail and creates the Catch-All routing rule.

def _enable_purelymail_for_domain(conn, domain, target_addresses, auto_restore_base=True):
    """Enables the Purelymail Catch-All on a non-Cloudflare domain.
    Returns (ok: bool, steps: list, status_label: str, error_msg: str|None)."""
    cursor = conn.cursor()
    domain_id = domain['id']
    domain_name = domain['domain_name'].lower()

    # 1. Strict Cloudflare lock
    _, is_on_cf = _cloudflare_locked(cursor, domain_id)
    if is_on_cf:
        return False, [{
            'step': 'cloudflare_guard',
            'status': 'failed',
            'detail': f'Forbidden: {domain_name} uses Cloudflare nameservers. Catch-All managed manually on Cloudflare.'
        }], 'Cloudflare (Locked)', f'Forbidden: {domain_name} is on Cloudflare (Catch-All managed manually on Cloudflare).'

    if not PURELYMAIL.is_configured():
        return False, [], 'Error', 'PURELYMAIL_API_KEY missing in .env'

    steps = []
    adapter = RegistrarManager.get_adapter(domain.get('registrar') or '')
    cur_ns, api_status = _live_ns(domain, adapter)
    api_ok = api_status.get('status') == 'ok'

    # 2. If the domain is on external parking NS, restore the registrar base NS first
    parked = _parking_marketplace(cur_ns) or _detect_ns_lander_provider(cur_ns, domain.get("registrar") or "")
    if parked and auto_restore_base:
        ok_rest, new_ns, _note = _restore_to_base_ns(conn, domain, adapter, api_status, steps)
        if not ok_rest:
            steps.append({
                'step': 'restore_base_ns',
                'status': 'warning',
                'detail': f'Domain parked on {parked}: restore the registrar NS so the Purelymail MX records work.'
            })

    # 3. Fetch the Purelymail ownership code
    try:
        ownership_code = PURELYMAIL.get_ownership_code()
    except Exception as e:
        return False, steps, 'Error', f'Unable to read the Purelymail code: {e}'

    req_records = PurelymailClient.required_dns_records(ownership_code)

    # 4. Non-destructive push of the DNS records (ownership TXT + MX + SPF) at the registrar
    dns_all_pushed = True
    if api_ok:
        for rec in req_records:
            try:
                adapter.add_dns_record(domain_name, rec['type'], rec['host'], rec['value'], rec['ttl'])
                steps.append({
                    'step': f"dns_{rec['type'].lower()}",
                    'status': 'ok',
                    'detail': f"{rec['type']} {rec['host']} = {rec['value'][:60]} pushed via API {domain.get('registrar')}"
                })
            except Exception as e:
                dns_all_pushed = False
                steps.append({
                    'step': f"dns_{rec['type'].lower()}",
                    'status': 'failed',
                    'detail': f"Failed {rec['type']} {rec['host']}: {str(e)[:140]}"
                })
    else:
        dns_all_pushed = False
        for rec in req_records:
            steps.append({
                'step': f"dns_{rec['type'].lower()}",
                'status': 'manual',
                'detail': f"Add manually at {domain.get('registrar')}: {rec['type']} {rec['host']} = {rec['value']}"
            })

    # 5. Add the domain to Purelymail + create the Catch-All rule
    pm_conflict = False
    conflict_default_detail = (
        f"Domain {domain_name} is still attached to another PurelyMail account (previous owner). "
        f"Remove it at https://purelymail.com/manage/domains on the old account or contact "
        f"support@purelymail.com with the live purelymail_ownership_proof TXT record to release it."
    )
    pm_added = False
    rule_ok = False
    try:
        add_res = PURELYMAIL.add_domain(domain_name)
        if isinstance(add_res, dict) and (
            add_res.get("status") == "conflict_other_account" or add_res.get("conflict_other_account")
        ):
            pm_conflict = True
            raise RuntimeError(add_res.get("detail") or conflict_default_detail)
        pm_added = True
        steps.append({
            'step': 'purelymail_domain',
            'status': 'ok',
            'detail': f"Domain {domain_name} " + ("already present in PurelyMail" if add_res.get("already_added") else "added to PurelyMail")
        })
        try:
            PURELYMAIL.recheck_domain_dns(domain_name)
        except Exception:
            pass
    except Exception as e:
        steps.append({
            'step': 'purelymail_domain',
            'status': 'conflict_other_account' if (pm_conflict or 'already exists' in str(e).lower()) else ('warning' if dns_all_pushed else 'manual'),
            'detail': (conflict_default_detail if (pm_conflict or 'already exists' in str(e).lower()) else f"Purelymail addDomain waiting for DNS propagation: {str(e)[:160]}")
        })

    if pm_added:
        try:
            r_res = PURELYMAIL.ensure_catchall_rule(domain_name, target_addresses)
            rule_ok = True
            steps.append({
                'step': 'purelymail_routing',
                'status': 'ok',
                'detail': f"Catch-All *@{domain_name} -> {', '.join(target_addresses)} active"
            })
        except Exception as e:
            steps.append({
                'step': 'purelymail_routing',
                'status': 'failed',
                'detail': f"Catch-All rule error: {str(e)[:160]}"
            })

    pm_conflict = pm_conflict or any(
        st.get('step') == 'purelymail_domain' and st.get('status') == 'conflict_other_account'
        for st in steps
    )
    if pm_conflict:
        for st in steps:
            if st.get('step') == 'purelymail_domain' and st.get('status') == 'conflict_other_account':
                st['error_code'] = 'conflict_other_account'
    if pm_conflict:
        status_label = 'conflict_other_account'
    elif pm_added and rule_ok:
        status_label = 'Active'
    elif dns_all_pushed:
        status_label = 'Pending DNS'
    else:
        status_label = 'Manual DNS'
    now_iso = datetime.now().isoformat()
    targets_str = ",".join(target_addresses)
    cursor.execute(
        "UPDATE domains SET catchall_status = ?, catchall_target = ?, dns_configured = 1 WHERE id = ?",
        (status_label, targets_str, domain_id)
    )
    cursor.execute("""
        INSERT INTO purelymail_sync (domain_name, passes_mx, passes_spf, passes_dkim, passes_dmarc,
                                     catchall_enabled, target_addresses, last_synced_at)
        VALUES (?, ?, ?, 0, 0, ?, ?, ?)
        ON CONFLICT(domain_name) DO UPDATE SET
            passes_mx = excluded.passes_mx,
            passes_spf = excluded.passes_spf,
            catchall_enabled = excluded.catchall_enabled,
            target_addresses = excluded.target_addresses,
            last_synced_at = excluded.last_synced_at
    """, (domain_name, 1 if dns_all_pushed else 0, 1 if dns_all_pushed else 0,
          1 if (pm_added and rule_ok) else 0, targets_str, now_iso))
    audit_dns(conn, domain_id, 'purelymail_catchall_enable', domain.get('registrar') or 'Purelymail',
              {'status': status_label, 'targets': target_addresses, 'dns_pushed': dns_all_pushed}, 'conflict_other_account' if pm_conflict else ('success' if pm_added else 'pending'))
    conn.commit()
    return True, steps, status_label, None


# ==================== SEDO API & BULK CSV EXPORT ====================



def _mirror_sedo_domain(cursor, dom_id, name, state, errors=None):
    """Local mirror of the Sedo state (DomainList) -> marketplace_listings (Sedo) + marketplaces column.
    `state` = {price, minprice, forsale, fixedprice} or None (domain absent from Sedo).
    forsale active + price -> Active (listed, mirrored price); otherwise -> 'Non-listed' (no Sedo row).
    Read-only on the Sedo side. Returns 'listed' | 'non_liste'.
    `errors` (optional list): collects mirror write failures instead of swallowing them."""
    listed = False
    price = None
    if state is not None:
        fs = str(state.get('forsale') or '').strip().upper()
        try:
            price = float(state.get('price') or 0)
        except (TypeError, ValueError):
            price = None
        listed = fs in ('Y', '1', 'TRUE', 'YES') and (price is not None) and price > 0
    # sedo_sync mirror (hub /api/hub/sedo)
    try:
        if state is not None:
            _fs = str(state.get('forsale') or '')
            try:
                _mp = float(state.get('minprice') or 0) or 0
            except (TypeError, ValueError):
                _mp = 0
            _fx = 1 if str(state.get('fixedprice') or '1') in ('1', 'Y', 'TRUE') else 0
            _pj = price if price is not None else 0
            cursor.execute(
                "INSERT OR REPLACE INTO sedo_sync (domain_name, price, min_price, fixed_price, for_sale, currency, raw_json, last_synced_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (name, _pj, _mp, _fx, _fs, 'USD', json.dumps(state), datetime.now().isoformat()))
        else:
            cursor.execute("DELETE FROM sedo_sync WHERE domain_name = ?", (name,))
    except Exception as e:
        # No more silent failures: a DB block (lock, full) must surface in the
        # sync response instead of returning "success" with an unupdated table.
        if errors is not None and len(errors) < 5:
            errors.append("sedo_sync %s: %s" % (name, str(e)[:150]))
    existing = cursor.execute(
        "SELECT id FROM marketplace_listings WHERE domain_id = ? AND marketplace = 'Sedo'",
        (dom_id,)).fetchone()
    if listed:
        listing_url = f'https://sedo.com/search/details/?domain={name}'
        if existing:
            cursor.execute(
                "UPDATE marketplace_listings SET listing_price = ?, listing_status = 'Active', "
                "listing_url = ? WHERE id = ?", (price, listing_url, existing['id']))
        else:
            cursor.execute(
                "INSERT INTO marketplace_listings (domain_id, marketplace, listing_url, listing_price, "
                "listing_status, listed_date) VALUES (?, 'Sedo', ?, ?, 'Active', ?)",
                (dom_id, listing_url, price, date.today().isoformat()))
        cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (dom_id,)).fetchone()[0] or ''
        mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
        if 'sedo' not in mkt:
            mkt.add('sedo')
            cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), dom_id))
        return 'listed'
    # Not listed: removes any stale Sedo row + drops the marketplaces token
    if existing:
        cursor.execute("DELETE FROM marketplace_listings WHERE id = ?", (existing['id'],))
    cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (dom_id,)).fetchone()[0] or ''
    mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
    if 'sedo' in mkt:
        mkt.discard('sedo')
        cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), dom_id))
    return 'non_liste'


def _normalize_archive_price_dict(fields):
    """Normalize legacy snapshot price matrix (target > buy_now) in-place."""
    try:
        if fields.get('buy_now_price') is not None:
            binv = float(fields['buy_now_price'])
            if binv > 0:
                flr = float(fields.get('floor_price') or 0) or 0.0
                if flr > binv:
                    flr = binv
                    fields['floor_price'] = flr
                tgt = fields.get('target_price')
                if tgt is not None:
                    tgt_f = float(tgt)
                    if tgt_f > binv or (flr > 0 and tgt_f < flr):
                        lo = flr if flr > 0 else 0.0
                        tgt_n = round(lo + (binv - lo) * 0.60)
                        fields['target_price'] = max(lo, min(binv, tgt_n))
                mn = fields.get('min_offer')
                if mn is not None and flr > 0 and float(mn) > flr:
                    fields['min_offer'] = flr
    except (TypeError, ValueError):
        pass


_ARCHIVE_INHERIT_FIELDS = (
    'buy_now_price', 'floor_price', 'min_offer', 'target_price',
    'purchase_cost', 'renewal_cost', 'category', 'folder',
    'display_name', 'notes', 'jev_decision', 'jev_confidence',
    'dnrater_bin_usd', 'dnrater_estimated_at', 'dnrater_note',
)


def _archive_inherit_for_new_import(cursor, name, is_cf):
    """If a domain absent from domains still exists in
    deleted_domains_archive (auto drop then re-buy / re-import at the registrar),
    it inherits its archived prices/metadata and the archive row is purged
    (avoids a future 409 conflict on Restore). Returns a dict of extra
    fields to insert (empty if no archive). Never raises."""
    extra = {}
    try:
        arow = cursor.execute(
            "SELECT id, snapshot_json FROM deleted_domains_archive "
            "WHERE LOWER(domain_name) = ? ORDER BY archived_at DESC, id DESC LIMIT 1", (name.lower(),)).fetchone()
        if not arow:
            return extra
        try:
            snap = json.loads(arow['snapshot_json'] or '{}')
        except Exception:
            snap = {}
        if not isinstance(snap, dict):
            snap = {}
        for f in _ARCHIVE_INHERIT_FIELDS:
            if f in snap and snap[f] is not None:
                extra[f] = snap[f]
        if not is_cf and snap.get('sales_lander'):
            extra['sales_lander'] = snap['sales_lander']
        _normalize_archive_price_dict(extra)
        cursor.execute("DELETE FROM deleted_domains_archive WHERE id = ?", (arow['id'],))
    except Exception:
        pass
    return extra


def _auto_merge_archive_into_active_row(conn, cursor, row, name, is_cf):
    """Anti-loop: an active row WITHOUT prices (re-import after an auto drop)
    while the domain is still in deleted_domains_archive (renewed since) =>
    automatically merges the archived prices/metadata into the active row and
    purges the archive (automatic restore at the next sync, no manual click,
    no drop/re-import conflict).
    NEVER touches expiration_date (live registrar value) or the NS.
    Returns True if a merge was performed. Never raises."""
    try:
        if row['buy_now_price'] is not None:
            return False
        arow = cursor.execute(
            "SELECT id, snapshot_json FROM deleted_domains_archive "
            "WHERE LOWER(domain_name) = ? ORDER BY archived_at DESC, id DESC LIMIT 1", (name.lower(),)).fetchone()
        if not arow:
            return False
        try:
            snap = json.loads(arow['snapshot_json'] or '{}')
        except Exception:
            snap = {}
        if not isinstance(snap, dict):
            snap = {}
        fields = {}
        for f in _ARCHIVE_INHERIT_FIELDS:
            if f in snap and snap[f] is not None:
                fields[f] = snap[f]
        _normalize_archive_price_dict(fields)
        if not is_cf and snap.get('sales_lander'):
            fields['sales_lander'] = snap['sales_lander']
        if not fields:
            cursor.execute("DELETE FROM deleted_domains_archive WHERE id = ?", (arow['id'],))
            return False
        cursor.execute(
            "UPDATE domains SET %s WHERE id = ?" % ", ".join("%s = ?" % f for f in fields),
            [fields[f] for f in fields] + [row['id']]
        )
        cursor.execute("DELETE FROM deleted_domains_archive WHERE id = ?", (arow['id'],))
        try:
            audit_dns(conn, row['id'], 'archive_auto_merge', 'Sync',
                      {'from_archive_id': arow['id'], 'merged_fields': sorted(fields.keys())}, 'success')
        except Exception:
            pass
        return True
    except Exception:
        return False


def _run_system_sync_all():
    """1-Click Master Sync: sequentially syncs the 6 Registrars, Cloudflare, Purelymail, Afternic, SellerHub, Atom, Sedo, Dynadot and Unstoppable.
    The body runs in the background via _job_start (route /api/system/sync_all)."""
    # CON-F1/F2/F3: drain the post-sale delisting outbox first - a Master
    # Sync is the natural moment to retry crashed or partial delist cascades.
    try:
        process_pending_delistings()
    except Exception:
        pass
    summary = []
    errors = []

    with app.test_request_context('/api/registrar/import_all', method='POST'):
        try:
            r_reg = api_registrar_import_all()
            d_reg = r_reg.get_json() if hasattr(r_reg, 'get_json') else (r_reg[0].get_json() if isinstance(r_reg, tuple) else {})
            if d_reg.get('success'):
                summary.append(f"Registrars: +{d_reg.get('imported', 0)} / {d_reg.get('updated', 0)} updated")
        except Exception as e:
            errors.append(f"Registrars: {str(e)[:80]}")

    if CLOUDFLARE.is_configured():
        with app.test_request_context('/api/cloudflare/sync', method='POST'):
            try:
                r_cf = api_cloudflare_sync()
                d_cf = r_cf.get_json() if hasattr(r_cf, 'get_json') else (r_cf[0].get_json() if isinstance(r_cf, tuple) else {})
                if d_cf.get('success'):
                    summary.append(f"Cloudflare: {d_cf.get('updated', 0)} zone(s)")
            except Exception as e:
                errors.append(f"Cloudflare: {str(e)[:80]}")

    if PURELYMAIL.is_configured() and PURELYMAIL.api_token:
        with app.test_request_context('/api/purelymail/sync', method='POST'):
            try:
                r_pm = api_purelymail_sync()
                d_pm = r_pm.get_json() if hasattr(r_pm, 'get_json') else (r_pm[0].get_json() if isinstance(r_pm, tuple) else {})
                if d_pm.get('success'):
                    summary.append(f"Purelymail: {d_pm.get('synced_count', 0)} domain(s)")
            except Exception as e:
                errors.append(f"Purelymail: {str(e)[:80]}")

    if AFTERNIC.is_configured():
        with app.test_request_context('/api/afternic/sync', method='POST'):
            try:
                r_af = api_afternic_sync()
                d_af = r_af.get_json() if hasattr(r_af, 'get_json') else (r_af[0].get_json() if isinstance(r_af, tuple) else {})
                if d_af.get('success'):
                    summary.append(f"Afternic: {d_af.get('listed_count', 0)} listed")
            except Exception as e:
                errors.append(f"Afternic: {str(e)[:80]}")

    if SELLERHUB.is_configured():
        with app.test_request_context('/api/sellerhub/sync', method='POST'):
            try:
                r_sh = api_sellerhub_sync()
                d_sh = r_sh.get_json() if hasattr(r_sh, 'get_json') else (r_sh[0].get_json() if isinstance(r_sh, tuple) else {})
                if d_sh.get('success'):
                    summary.append(f"SellerHub: {d_sh.get('listed_count', 0)} listed")
            except Exception as e:
                errors.append(f"SellerHub: {str(e)[:80]}")

    if ATOM.is_configured():
        with app.test_request_context('/api/atom/sync', method='POST'):
            try:
                r_at = api_atom_sync()
                d_at = r_at.get_json() if hasattr(r_at, 'get_json') else (r_at[0].get_json() if isinstance(r_at, tuple) else {})
                if d_at.get('success'):
                    summary.append(f"Atom: {d_at.get('listed_count', 0)} listed")
            except Exception as e:
                errors.append(f"Atom: {str(e)[:80]}")

    if SEDO.is_configured():
        with app.test_request_context('/api/sedo/sync', method='POST'):
            try:
                r_se = api_sedo_sync()
                d_se = r_se.get_json() if hasattr(r_se, 'get_json') else (r_se[0].get_json() if isinstance(r_se, tuple) else {})
                if d_se.get('success'):
                    summary.append(f"Sedo: {d_se.get('listed_count', 0)} listed")
            except Exception as e:
                errors.append(f"Sedo: {str(e)[:80]}")

    if HUB_DYNADOT.is_configured():
        with app.test_request_context('/api/dynadot/sync', method='POST'):
            try:
                r_dy = api_dynadot_sync_marketplace()
                d_dy = r_dy.get_json() if hasattr(r_dy, 'get_json') else (r_dy[0].get_json() if isinstance(r_dy, tuple) else {})
                if d_dy.get('success'):
                    summary.append(f"Dynadot: {d_dy.get('listed_count', 0)} listed")
            except Exception as e:
                errors.append(f"Dynadot: {str(e)[:80]}")

    if UD_MARKET.is_configured():
        with app.test_request_context('/api/ud/sync', method='POST'):
            try:
                r_ud = api_ud_sync_marketplace()
                d_ud = r_ud.get_json() if hasattr(r_ud, 'get_json') else (r_ud[0].get_json() if isinstance(r_ud, tuple) else {})
                if d_ud.get('success'):
                    summary.append(f"Unstoppable: {d_ud.get('listed_count', 0)} listed")
            except Exception as e:
                errors.append(f"Unstoppable: {str(e)[:80]}")

    return {
        'success': True,
        'summary': summary,
        'errors': errors,
        'message': 'Master Sync finished: ' + (' | '.join(summary) if summary else 'no external API active')
    }


# ==================== MARKETPLACE HUBS (5 dedicated views - strict scope: 109 Active) ====================
# Each hub exposes 100% of the data + the actions of its official API, on Active domains.
# Cloudflare lock: no hub action modifies NS/A/CNAME/MX (price/status/listing read-only).
from dynadot_v2 import DynadotV2Client
HUB_DYNADOT = DynadotV2Client()


def _hub_active_base(cursor):
    """Returns the base of Active domains (strict scope) for the hubs."""
    rows = cursor.execute(
        "SELECT id, domain_name, buy_now_price, min_offer, floor_price, target_price, "
        "registrar, current_nameservers, dns_provider, status, jev_decision "
        "FROM domains WHERE status = 'Actif' ORDER BY domain_name ASC").fetchall()
    out = []
    for r in rows:
        d = row_to_dict(r)
        ns = (d.get('current_nameservers') or '').lower()
        d['is_cloudflare'] = ('cloudflare' in (d.get('dns_provider') or '').lower()) or ('cloudflare.com' in ns)
        out.append(d)
    return out


def _hub_row(d, listed, mp_price, fields):
    crm_price = d.get('buy_now_price') or 0
    price_diff = None
    if mp_price is not None and crm_price:
        try:
            price_diff = round(float(crm_price) - float(mp_price), 2)
        except (TypeError, ValueError):
            price_diff = None
    row = {
        'domain_id': d['id'], 'domain_name': d['domain_name'],
        'registrar': d.get('registrar') or '', 'is_cloudflare': d['is_cloudflare'],
        'jev_decision': d.get('jev_decision') or '',
        'crm_price': crm_price, 'crm_min_offer': d.get('min_offer') or 0, 'crm_floor': d.get('floor_price') or 0,
        'listed': listed, 'mp_price': mp_price, 'price_diff': price_diff,
    }
    row.update(fields)
    return row


def _hub_response(mp_key, domains, extra_kpis=None):
    total_active = len(domains)
    listed = sum(1 for x in domains if x.get('listed'))
    kpis = {
        'listed': listed, 'non_listed': total_active - listed, 'total_active': total_active,
        'buy_now_total': round(sum(float(x.get('mp_price') or 0) for x in domains if x.get('listed')), 2),
    }
    if extra_kpis:
        kpis.update(extra_kpis)
    return jsonify({
        'success': True, 'marketplace': mp_key, 'total_active': total_active,
        'listed': listed, 'non_listed': total_active - listed, 'kpis': kpis,
        'domains': domains, 'missing': [x['domain_name'] for x in domains if not x.get('listed')],
    })


# ==================== OMNI-LIST 1-CLICK ORCHESTRATOR (ALL MARKETPLACES + DNS) ====================
# How it works:
# 1) For a domain on Cloudflare (active website):
#    - The Nameservers are STRICTLY LOCKED (no NS modification).
#    - The Purelymail Catch-All is STRICTLY FORBIDDEN (managed manually on Cloudflare).
#    - The verification TXT records of all marketplaces are added directly on Cloudflare via the Cloudflare API.
#    - The domain is listed with its price on Afternic, SellerHub, Atom, Sedo and Dynadot.
# 2) For a domain on a standard registrar:
#    - Restores the base NS if the domain was on an external parking.
#    - Pushes non-destructively all the marketplace verification TXTs at the registrar.
#    - Optionally also enables the Purelymail Catch-All in the same pass.
#    - Lists the domain with its price on Afternic, SellerHub, Atom, Sedo and Dynadot.

# ============ BATCH-1: SMART MARKETPLACE PRICE ADAPTER ============
# Per-marketplace minimums observed on the live APIs:
#   - Afternic / Sedo / Dynadot / Unstoppable: BIN >= $20, Min Offer >= $20
#   - Spaceship SellerHub: BIN >= SELLERHUB_MIN_OFFER_USD (422 observed below $100)
#   - Atom: BIN >= $100 (no Min Offer concept: BIN only)
# The adapter NEVER raises: an unsupported marketplace comes back
# supported=False with a human reason (the omni flow skips it with 0 API
# calls); adjusted prices come back with adjusted=True + a note (surfaced
# in the step detail).

def _adapt_prices_for_marketplace(mp_key, buy_now, target=None, floor=None,
                                  min_offer=None, conn=None):
    """Adapts the canonical 4 prices (min_offer <= floor_price <= target_price
    <= buy_now_price) to one marketplace's live minimums.
    Returns a dict: mp, supported, reason, adjusted, note, buy_now, target,
    floor, min_offer (prices are floats, None kept when not provided)."""
    mp = str(mp_key or '').lower().strip()
    out = {'mp': mp, 'supported': False, 'reason': None, 'adjusted': False,
           'note': None, 'buy_now': 0.0, 'target': target, 'floor': floor,
           'min_offer': min_offer}
    try:
        bin_v = float(buy_now)
    except (TypeError, ValueError):
        out['reason'] = 'No valid Buy Now price'
        return out
    out['buy_now'] = bin_v
    min_bin = 20.0
    min_off = 20.0
    mp_label = mp.title()
    if mp == 'spaceship':
        min_bin = float(_get_financial_defaults(conn)['sellerhubMinOfferUsd'])
        min_off = min_bin
        mp_label = 'Spaceship SellerHub'
    elif mp == 'atom':
        min_bin = 100.0
        min_off = None
    elif mp not in ('afternic', 'sedo', 'dynadot', 'unstoppable'):
        out['reason'] = 'Unknown marketplace: %s' % mp
        return out
    if bin_v < min_bin:
        out['reason'] = 'Buy Now ($%d) is below %s minimum ($%d)' % (
            round(bin_v), mp_label, round(min_bin))
        return out
    out['supported'] = True
    # Effective Min Offer: capped at BIN, raised to the marketplace floor.
    if min_off is not None:
        raw_min = float(min_offer) if min_offer is not None else 0.0
        eff_min = min(bin_v, max(min_off, raw_min))
        out['min_offer'] = eff_min
        if raw_min < min_off:
            out['adjusted'] = True
            out['note'] = 'Min Offer auto-adjusted to $%d (%s minimum)' % (
                round(eff_min), mp_label)
    eff_min = out['min_offer']
    # Effective Floor: kept inside [effective min, BIN] when provided.
    if floor is not None:
        eff_flr = float(floor)
        if eff_min is not None and eff_flr < eff_min:
            eff_flr = eff_min
        if eff_flr > bin_v:
            eff_flr = bin_v
        if eff_flr != float(floor):
            out['adjusted'] = True
            out['note'] = ((out['note'] + ' · ' if out['note'] else '')
                           + 'Floor auto-adjusted to $%d' % round(eff_flr))
        out['floor'] = eff_flr
    # Effective Target: kept inside [floor or effective min, BIN] when provided.
    if target is not None:
        eff_tgt = float(target)
        lower = out['floor'] if out['floor'] is not None else eff_min
        if lower is not None and eff_tgt < lower:
            eff_tgt = lower
        if eff_tgt > bin_v:
            eff_tgt = bin_v
        if eff_tgt != float(target):
            out['adjusted'] = True
            out['note'] = ((out['note'] + ' · ' if out['note'] else '')
                           + 'Target auto-adjusted to $%d' % round(eff_tgt))
        out['target'] = eff_tgt
    return out


def _omni_list_single_domain(conn, domain, target_mps=None, buy_now=None, min_offer=None,
                             floor_price=None, enable_catchall=False, on_step=None):
    """Executes the DNS TXT preparation + the multi-marketplace listing for a domain.

    on_step (optional): callback(step_dict) invoked after EVERY steps.append -
    used by the server-side alignment job to publish real-time per-provider
    progress (job['progress'] under _JOBS_LOCK). A broken callback can never
    affect the listing itself."""
    cursor = conn.cursor()
    domain_id = domain['id']
    domain_name = domain['domain_name'].lower()
    if (domain.get('status') or '') == 'Vendu':
        return {'success': False, 'domain': domain_name, 'error': 'Domain already sold'}

    fin_defaults = _get_financial_defaults(conn)
    _, is_on_cf = _cloudflare_locked(cursor, domain_id)
    adapter = RegistrarManager.get_adapter(domain.get('registrar') or '')
    cur_ns, api_status = _live_ns(domain, adapter) if not is_on_cf else (
        [n.strip() for n in (domain.get('current_nameservers') or '').split(',') if n.strip()],
        {'status': 'cloudflare'}
    )
    api_ok = api_status.get('status') == 'ok'

    try:
        price_bin = float(buy_now if buy_now is not None else (domain.get('buy_now_price') or domain.get('target_price') or fin_defaults['defaultBuyNowUsd']))
        price_min = float(min_offer if min_offer is not None else (domain.get('min_offer') or 0)) or None
        price_flr = float(floor_price if floor_price is not None else (domain.get('floor_price') or 0)) or None
        price_tgt = float(domain['target_price']) if domain.get('target_price') not in (None, '') else None
    except (TypeError, ValueError):
        return {'success': False, 'domain': domain_name, 'error': 'Invalid numeric price value'}
    if price_bin <= 0 or (price_min is not None and price_min <= 0) or (price_flr is not None and price_flr <= 0):
        return {'success': False, 'domain': domain_name, 'error': 'Prices must be > 0'}
    ok_inv, err_inv = _validate_price_invariant(price_min, price_flr, price_bin, None)
    if not ok_inv:
        return {'success': False, 'domain': domain_name, 'error': err_inv}

    _omni_new_prices = {}
    if buy_now is not None:
        cursor.execute("UPDATE domains SET buy_now_price = ? WHERE id = ?", (price_bin, domain_id))
        _omni_new_prices['buy_now_price'] = price_bin
    if min_offer is not None:
        cursor.execute("UPDATE domains SET min_offer = ? WHERE id = ?", (price_min, domain_id))
        _omni_new_prices['min_offer'] = price_min
    if floor_price is not None:
        cursor.execute("UPDATE domains SET floor_price = ? WHERE id = ?", (price_flr, domain_id))
        _omni_new_prices['floor_price'] = price_flr
    if _omni_new_prices:
        if price_tgt is not None:
            lo_tgt = max(price_flr or 0.0, price_min or 0.0)
            clamped_tgt = max(lo_tgt, min(price_tgt, price_bin))
            if abs(clamped_tgt - price_tgt) >= 1e-6:
                cursor.execute("UPDATE domains SET target_price = ? WHERE id = ?", (clamped_tgt, domain_id))
                _omni_new_prices['target_price'] = clamped_tgt
        _record_price_history(
            conn, domain_id, domain_name,
            {'min_offer': domain.get('min_offer'), 'floor_price': domain.get('floor_price'),
             'buy_now_price': domain.get('buy_now_price'), 'target_price': domain.get('target_price')},
            _omni_new_prices, source='omni_list')

    mps = [m.lower().strip() for m in (target_mps or ['afternic', 'spaceship', 'atom', 'sedo', 'dynadot', 'unstoppable']) if m]
    # BATCH-1: smart per-marketplace price adaptation (live API minimums).
    # An unsupported marketplace is skipped with 0 API calls; an adjusted
    # price is used and its note surfaced in the step detail.
    _omni_adapted = {}
    for _mp_k in mps:
        if _mp_k in ('afternic', 'spaceship', 'atom', 'sedo', 'dynadot', 'unstoppable'):
            _omni_adapted[_mp_k] = _adapt_prices_for_marketplace(
                _mp_k, price_bin, None, price_flr, price_min, conn)
    if 'unstoppable' in mps:
        _ud_tld_ok, _ud_tld_reason = _is_ud_tld_supported(domain_name, conn=conn)
        if not _ud_tld_ok:
            _base_ud = dict(_omni_adapted.get('unstoppable') or {'mp': 'unstoppable'})
            _base_ud['supported'] = False
            _base_ud['reason'] = 'unsupported_tld'
            _base_ud['detail'] = _ud_tld_reason
            _omni_adapted['unstoppable'] = _base_ud
    if on_step is not None:
        class _NotifyingSteps(list):
            """Transparent steps list: every append also notifies on_step, so
            the progress publisher sees each step the moment it is produced
            (no per-callsite edits inside the 400-line flow below)."""
            def append(self, item):
                list.append(self, item)
                try:
                    on_step(item)
                except Exception:
                    pass
        steps = _NotifyingSteps()
    else:
        steps = []
    now_iso = datetime.now().isoformat()

    # --- Step 1: NS preparation (only if not on Cloudflare and parked on external NS) ---
    if is_on_cf:
        steps.append({'step': 'ns_guard', 'status': 'ok',
                      'detail': 'Domain on Cloudflare: Nameservers and Catch-All locked (TXT mode via the Cloudflare API)'})
    else:
        parked = _parking_marketplace(cur_ns) or _detect_ns_lander_provider(cur_ns, domain.get("registrar") or "")
        if parked:
            _restore_to_base_ns(conn, domain, adapter, api_status, steps)

    # --- Step 2: Collection and push of all the Marketplace verification TXTs ---
    txt_to_push = []
    for mp_key in mps:
        _ad_mp_txt = _omni_adapted.get(mp_key)
        if _ad_mp_txt is not None and not _ad_mp_txt.get('supported'):
            continue
        t_cfg = _marketplace_txt(mp_key)
        if t_cfg:
            txt_to_push.append((mp_key, t_cfg['host'], t_cfg['value']))

    _sh_ad_txt = _omni_adapted.get('spaceship')
    if 'spaceship' in mps and (_sh_ad_txt is None or _sh_ad_txt.get('supported')) and SELLERHUB.is_configured():
        try:
            sh_txts, _ = SELLERHUB.get_verification_records(domain_name)
            for h, v in sh_txts:
                if v and not any(x[2] == v for x in txt_to_push):
                    txt_to_push.append(('spaceship', h or '@', v))
        except Exception:
            pass

    for mp_key, host, val in txt_to_push:
        if is_on_cf:
            if CLOUDFLARE.is_configured():
                try:
                    cf_res = CLOUDFLARE.ensure_txt_record(domain_name, host, val, 300)
                    steps.append({
                        'step': f'txt_{mp_key}',
                        'status': 'ok',
                        'detail': f'TXT {mp_key.upper()} ({host}) ' +
                                  ('already on Cloudflare' if cf_res.get('already_present') else 'added via Cloudflare API')
                    })
                except Exception as e:
                    steps.append({'step': f'txt_{mp_key}', 'status': 'failed', 'detail': f'Cloudflare TXT {mp_key}: {str(e)[:120]}'})
            else:
                steps.append({'step': f'txt_{mp_key}', 'status': 'manual', 'detail': f'Add on Cloudflare: TXT {host} = {val}'})
        elif api_ok:
            try:
                adapter.add_dns_record(domain_name, 'TXT', host, val, 300)
                steps.append({'step': f'txt_{mp_key}', 'status': 'ok', 'detail': f'TXT {mp_key.upper()} ({host}) pushed via API {domain.get("registrar")}'})
            except Exception as e:
                steps.append({'step': f'txt_{mp_key}', 'status': 'failed', 'detail': f'TXT {mp_key}: {str(e)[:120]}'})
        else:
            steps.append({'step': f'txt_{mp_key}', 'status': 'manual', 'detail': f'Add manually: TXT {host} = {val}'})

    # --- Step 3: Optional Purelymail Catch-All (NEVER on Cloudflare domains) ---
    if enable_catchall:
        if is_on_cf:
            steps.append({
                'step': 'catchall_guard',
                'status': 'skipped',
                'detail': 'PurelyMail Catch-All ignored: domain on Cloudflare (Catch-All managed manually on Cloudflare)'
            })
        elif PURELYMAIL.is_configured():
            target_em = PURELYMAIL.resolve_target_email(domain.get('catchall_target'))
            if target_em:
                _ok_pm, pm_steps, _st_lbl, _err = _enable_purelymail_for_domain(
                    conn, domain, [t.strip() for t in target_em.split(',') if t.strip()], auto_restore_base=False
                )
                steps.extend(pm_steps)

    # --- Step 4: Publication on each requested Marketplace ---
    listed_on = set(m.strip() for m in (domain.get('marketplaces') or '').split(',') if m.strip())

    def _upsert_local_listing(mp_display_name, price_val, status_val='Active', url_val=None):
        ex = cursor.execute(
            "SELECT id FROM marketplace_listings WHERE domain_id = ? AND marketplace = ?",
            (domain_id, mp_display_name)
        ).fetchone()
        if ex:
            cursor.execute(
                "UPDATE marketplace_listings SET listing_price = ?, listing_status = ? WHERE id = ?",
                (price_val, status_val, ex['id'])
            )
        else:
            cursor.execute(
                "INSERT INTO marketplace_listings (domain_id, marketplace, listing_url, listing_price, listing_status, listed_date) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (domain_id, mp_display_name, url_val, price_val, status_val, date.today().isoformat())
            )

    # 4.1 Afternic
    if 'afternic' in mps:
        _ad_af = _omni_adapted.get('afternic')
        if _ad_af is not None and not _ad_af['supported']:
            steps.append({'step': 'mp_afternic', 'status': 'skipped',
                          'detail': _ad_af['reason'] + ' - listing skipped (0 API calls)'})
        elif AFTERNIC.is_configured():
            try:
                # Afternic invariant: minbid <= floor <= buynow (the API rejects otherwise).
                # BATCH-1: the smart adapter already guarantees minbid <= floor <= BIN
                # (min $20); if floor is not defined, it takes the minbid value.
                af_minbid = _ad_af['min_offer'] if _ad_af is not None else price_min
                af_floor = _ad_af['floor'] if _ad_af is not None else price_flr
                if af_floor is None:
                    af_floor = af_minbid
                if af_minbid is not None and af_minbid > price_bin:
                    af_minbid = price_bin
                if af_floor is not None:
                    if af_minbid is not None and af_floor < af_minbid:
                        af_floor = af_minbid
                    if af_floor > price_bin:
                        af_floor = price_bin
                af_fields = {'name': domain_name, 'buynow_price': price_bin, 'landing_page': 'SALES_TYPE', 'intake_style': 'BUYNOW'}
                if af_minbid:
                    af_fields['minbid_price'] = af_minbid
                if af_floor:
                    af_fields['floor_price'] = af_floor
                af_reset_failed = False
                try:
                    rem = AFTERNIC.create_listing(**af_fields)
                except RuntimeError as e:
                    if '409' in str(e):
                        # Already listed -> price-only PATCH. minbidPrice is NEVER sent (non-
                        # patchable) and landing/intake are excluded: LTO/CUSTOM_LANDER listings
                        # 422 when intakeStyle=BUYNOW is forced.
                        up_f = {'buynow_price': price_bin}
                        if af_floor:
                            up_f['floor_price'] = af_floor
                        try:
                            rem = AFTERNIC.update_listing(domain_name, **up_f)
                        except Exception:
                            # minbidPrice (non patchable) higher than the target floor -> PATCH blocked (422).
                            # Clean reset: delete + recreate at the target prices (low minbid).
                            AFTERNIC.delete_listing(domain_name)
                            try:
                                rem = AFTERNIC.create_listing(**af_fields)
                            except Exception as re_err:
                                # HONEST FAIL-CLOSED: the delete SUCCEEDED but the recreate
                                # FAILED -> the domain is NOT listed on Afternic anymore.
                                # Never mirror Active: drop the stale mirror, mark the
                                # listing Inactive and surface an explicit error step.
                                af_reset_failed = True
                                rem = None
                                try:
                                    cursor.execute(
                                        "DELETE FROM afternic_sync WHERE domain_name = ?", (domain_name,))
                                except Exception:
                                    pass
                                _upsert_local_listing('Afternic', price_bin, 'Inactive',
                                                       f'https://afternic.com/{domain_name}')
                                steps.append({'step': 'mp_afternic', 'status': 'failed',
                                              'detail': (f'Afternic delete+recreate failed after a successful delete - '
                                                        f'the domain is NOT listed on Afternic '
                                                        f'(API: {str(re_err)[:120]}) - re-run the listing')})
                    else:
                        raise
                if not af_reset_failed:
                    if rem is None:
                        rem = AFTERNIC.get_domain(domain_name)
                    _mirror_afternic_domain(cursor, domain_id, domain_name, rem, now_iso)
                    listed_on.add('afternic')
                    steps.append({'step': 'mp_afternic', 'status': 'ok',
                                  'detail': f'Afternic API: listed at ${price_bin:,.0f}' +
                                            (f' - {_ad_af["note"]}' if _ad_af and _ad_af.get('note') else '')})
            except Exception as e:
                if _is_tld_rejection_error(e):
                    steps.append({'step': 'mp_afternic', 'status': 'skipped', 'reason': 'unsupported_tld',
                                  'detail': f'Afternic TLD not supported (API: {str(e)[:120]}) - skipped'})
                else:
                    _upsert_local_listing('Afternic', price_bin, 'Pending', f'https://afternic.com/{domain_name}')
                    steps.append({'step': 'mp_afternic', 'status': 'warning', 'detail': f'Afternic not confirmed (API: {str(e)[:120]}) - to re-synchronize'})
        else:
            _upsert_local_listing('Afternic', price_bin, 'Pending', f'https://afternic.com/{domain_name}')
            steps.append({'step': 'mp_afternic', 'status': 'manual', 'detail': 'Afternic not configured in .env - manual listing'})

    # 4.2 Spaceship SellerHub
    if 'spaceship' in mps:
        _ad_sh = _omni_adapted.get('spaceship')
        if _ad_sh is not None and not _ad_sh['supported']:
            steps.append({'step': 'mp_spaceship', 'status': 'skipped',
                          'detail': _ad_sh['reason'] + ' - listing skipped (0 API calls)'})
        elif SELLERHUB.is_configured():
            try:
                # BATCH-1: the smart adapter enforces the SellerHub floor
                # (BIN >= SELLERHUB_MIN_OFFER_USD - 422 observed below) and
                # auto-adjusts the Min Offer to the floor when it is below.
                sh_bin = price_bin
                sh_min = _ad_sh['min_offer'] if _ad_sh is not None else price_min
                try:
                    rem_sh = SELLERHUB.create_listing(domain_name, bin_price=sh_bin, min_price=sh_min,
                                                      bin_price_enabled=True, min_price_enabled=True)
                except Exception:
                    rem_sh = SELLERHUB.update_listing(domain_name, bin_price=sh_bin, min_price=sh_min,
                                                      bin_price_enabled=True, min_price_enabled=True)
                sh_item = _sellerhub_item_from_raw(domain_name, rem_sh, sh_bin, price_min)
                _mirror_sellerhub_domain(cursor, domain_id, domain_name, sh_item, now_iso)
                listed_on.add('spaceship')
                clamp_note = ' - ' + _ad_sh['note'] if _ad_sh is not None and _ad_sh.get('note') else ''
                steps.append({'step': 'mp_spaceship', 'status': 'ok', 'detail': f'SellerHub API: listed at ${sh_bin:,.0f}{clamp_note}'})
            except Exception as e:
                if _is_tld_rejection_error(e):
                    steps.append({'step': 'mp_spaceship', 'status': 'skipped', 'reason': 'unsupported_tld',
                                  'detail': f'SellerHub TLD not supported (API: {str(e)[:120]}) - skipped'})
                else:
                    _upsert_local_listing('Spaceship', price_bin, 'Pending')
                    steps.append({'step': 'mp_spaceship', 'status': 'warning', 'detail': f'SellerHub not confirmed (API: {str(e)[:120]}) - to re-synchronize'})
        else:
            _upsert_local_listing('Spaceship', price_bin, 'Pending')
            steps.append({'step': 'mp_spaceship', 'status': 'manual', 'detail': 'Spaceship SellerHub not configured in .env - manual listing'})

    # 4.3 Atom
    if 'atom' in mps:
        _ad_at = _omni_adapted.get('atom')
        if _ad_at is not None and not _ad_at['supported']:
            steps.append({'step': 'mp_atom', 'status': 'skipped',
                          'detail': _ad_at['reason'] + ' - listing skipped (0 API calls)'})
        elif ATOM.is_configured():
            try:
                atom_threshold = float(fin_defaults['atomPremiumThresholdUsd'])
                allow_auto_prem = str(os.getenv('ATOM_AUTO_PREMIUM_ENABLED', '')).strip().lower() in ('1', 'true', 'yes', 'on')
                atom_type, atom_tld_note = _resolve_atom_listing_type(
                    domain_name, price_bin, atom_threshold, allow_auto_premium=allow_auto_prem
                )
                atom_already = False
                atom_manual_reason = None
                _atom_already_causes = (
                    "Two possible causes: (1) an existing draft, Pending, or Rejected listing in your Atom dashboard "
                    "(validate or delete it, then retry), OR (2) the domain is still attached to the previous owner's "
                    "Atom account (contact Atom Support to release it using the verification TXT already live in DNS)."
                )
                res_at = None
                try:
                    res_at = ATOM.add_domain(domain_name, price_bin, atom_type)
                    _validate_atom_write_resp(res_at)
                except RuntimeError as e:
                    _atom_emsg = str(e).lower()
                    if 'already' in _atom_emsg or 'exist' in _atom_emsg:
                        # Atom reports the domain as already uploaded (old draft or previous owner's account):
                        # update the price then verify with a read-back. Never create a phantom row.
                        atom_already = True
                        try:
                            res_at = ATOM.update_selling_price(domain_name, price_bin)
                            _validate_atom_write_resp(res_at)
                        except RuntimeError as e_upd:
                            _upd_msg = str(e_upd).lower()
                            if any(k in _upd_msg for k in ('wrong domain', 'not found', 'does not exist', 'draft', 'pending', 'reject', 'another', 'owner', 'unauthorized', 'permission')):
                                atom_manual_reason = (
                                    'Atom already reports this domain as uploaded, and the existing listing '
                                    'could not be updated. ' + _atom_already_causes
                                )
                                res_at = None
                            else:
                                raise
                    elif atom_type == 'premium' and (
                        ('premium' in _atom_emsg and (
                            'not eligible' in _atom_emsg or 'not supported' in _atom_emsg
                            or 'tld' in _atom_emsg or 'standard' in _atom_emsg
                        ))
                        or any(k in _atom_emsg for k in ('credit', 'coin', 'insufficient', 'balance'))
                    ):
                        atom_type = 'standard'
                        if any(k in _atom_emsg for k in ('credit', 'coin', 'insufficient', 'balance')):
                            atom_tld_note = 'Atom listing switched to standard (insufficient Atom AI credits for Premium)'
                        else:
                            atom_tld_note = f'Atom listing switched to standard (TLD .{_extract_domain_tld(domain_name)} rejected for Premium)'
                        res_at = ATOM.add_domain(domain_name, price_bin, 'standard')
                        _validate_atom_write_resp(res_at)
                    else:
                        raise
                if atom_manual_reason is None:
                    rd_at = {'domain_name': domain_name, 'status': 'Active', 'full_price': price_bin,
                             'selling_price': price_bin, 'listing_type': atom_type}
                    if isinstance(res_at, dict):
                        rd_check = None
                        try:
                            rd_check = ATOM.get_domain_details(domain_name)
                        except RuntimeError as rb_err:
                            if atom_already:
                                _rb_txt = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', str(rb_err))).strip()[:160]
                                atom_manual_reason = (
                                    'Atom already reports this domain as uploaded, and the existing listing '
                                    f'is not active on read-back ({_rb_txt}). ' + _atom_already_causes
                                )
                            else:
                                raise RuntimeError(f"Atom listing not confirmed on read-back: {rb_err}") from None
                        if atom_manual_reason is None and isinstance(rd_check, dict):
                            rb_err = extract_atom_payload_error(rd_check)
                            if rb_err:
                                if atom_already:
                                    _rb_txt = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', str(rb_err))).strip()[:160]
                                    atom_manual_reason = (
                                        'Atom already reports this domain as uploaded, and the existing listing '
                                        f'is not active on read-back ({_rb_txt}). ' + _atom_already_causes
                                    )
                                else:
                                    raise RuntimeError(f"Atom listing not confirmed on read-back: {rb_err}")
                            if atom_manual_reason is None and atom_already:
                                rb_status = str(rd_check.get('status') or '').strip().lower()
                                if any(k in rb_status for k in ('draft', 'pending', 'reject', 'declin', 'inactive', 'unverified')):
                                    atom_manual_reason = (
                                        'Atom already reports this domain as uploaded, and the existing listing '
                                        f'is in "{rb_status}" state. ' + _atom_already_causes
                                    )
                            if atom_manual_reason is None:
                                confirmed = bool(
                                    rd_check.get('id')
                                    or (rd_check.get('domain_name') or '').strip().lower() == domain_name
                                )
                                if not confirmed:
                                    if atom_already:
                                        atom_manual_reason = (
                                            'Atom already reports this domain as uploaded, and no active listing '
                                            'was confirmed on read-back. ' + _atom_already_causes
                                        )
                                    else:
                                        raise RuntimeError(f"Atom did not confirm listing for {domain_name} on read-back")
                                else:
                                    rd_at = {
                                        'id': rd_check.get('id'),
                                        'domain_name': (rd_check.get('domain_name') or domain_name).strip().lower(),
                                        'status': rd_check.get('status') or 'Active',
                                        'full_price': rd_check.get('full_price') if rd_check.get('full_price') is not None else price_bin,
                                        'selling_price': rd_check.get('selling_price') if rd_check.get('selling_price') is not None else price_bin,
                                        'primary_category': rd_check.get('primary_category'),
                                        'listing_type': rd_check.get('listing_type') or atom_type,
                                        'description': rd_check.get('description'),
                                    }
                if atom_manual_reason:
                    # Honest manual status: never persist a phantom atom_sync row or tag the domain.
                    try:
                        cursor.execute("DELETE FROM atom_sync WHERE lower(domain_name) = ?", (domain_name,))
                    except Exception:
                        pass
                    listed_on.discard('atom')
                    steps.append({'step': 'mp_atom', 'status': 'manual', 'detail': atom_manual_reason})
                else:
                    _mirror_atom_domain(cursor, domain_id, domain_name, rd_at, now_iso)
                    listed_on.add('atom')
                    steps.append({'step': 'mp_atom', 'status': 'ok',
                                  'detail': f'Atom API: listed at ${price_bin:,.0f} ({atom_type})'
                                            + (f' - {atom_tld_note}' if atom_tld_note else '')})
            except Exception as e:
                try:
                    cursor.execute("DELETE FROM atom_sync WHERE lower(domain_name) = ?", (domain_name,))
                except Exception:
                    pass
                listed_on.discard('atom')
                if _is_tld_rejection_error(e):
                    steps.append({'step': 'mp_atom', 'status': 'skipped', 'reason': 'unsupported_tld',
                                  'detail': f'Atom TLD not supported (API: {str(e)[:120]}) - skipped'})
                else:
                    _upsert_local_listing('Atom', price_bin, 'Pending', f'https://www.atom.com/domain/{domain_name}')
                    steps.append({'step': 'mp_atom', 'status': 'warning', 'detail': f'Atom not confirmed (API: {str(e)[:120]}) - to re-synchronize'})
        else:
            _upsert_local_listing('Atom', price_bin, 'Pending', f'https://www.atom.com/domain/{domain_name}')
            steps.append({'step': 'mp_atom', 'status': 'manual', 'detail': 'Atom not configured in .env - manual listing'})

    # 4.4 Sedo
    if 'sedo' in mps:
        _ad_sd = _omni_adapted.get('sedo')
        if _ad_sd is not None and not _ad_sd['supported']:
            steps.append({'step': 'mp_sedo', 'status': 'skipped',
                          'detail': _ad_sd['reason'] + ' - listing skipped (0 API calls)'})
        elif SEDO.is_configured():
            try:
                # domainlanguage='en' is forced by SEDO.upsert_domain (otherwise E3110)
                # BATCH-1: the smart adapter raises the Min Offer to the $20
                # marketplace floor when it is below.
                _sd_min = _ad_sd['min_offer'] if _ad_sd is not None else price_min
                SEDO.upsert_domain(domain_name, price_bin, _sd_min)
                _mirror_sedo_domain(cursor, domain_id, domain_name,
                                    {'forsale': 'Y', 'price': price_bin,
                                     'minprice': float(_sd_min or 0), 'fixedprice': 1})
                _upsert_local_listing('Sedo', price_bin, 'Active', f'https://sedo.com/search/details/?domain={domain_name}')
                listed_on.add('sedo')
                steps.append({'step': 'mp_sedo', 'status': 'ok',
                              'detail': f'Sedo API: listed at ${price_bin:,.0f}' +
                                        (f' - {_ad_sd["note"]}' if _ad_sd and _ad_sd.get('note') else '')})
            except Exception as e:
                if _is_tld_rejection_error(e):
                    steps.append({'step': 'mp_sedo', 'status': 'skipped', 'reason': 'unsupported_tld',
                                  'detail': f'Sedo TLD not supported (API: {str(e)[:100]}) - skipped'})
                else:
                    _upsert_local_listing('Sedo', price_bin, 'Pending', f'https://sedo.com/search/details/?domain={domain_name}')
                    steps.append({'step': 'mp_sedo', 'status': 'warning', 'detail': f'Sedo not confirmed (API: {str(e)[:100]}) - to re-synchronize'})
        else:
            _upsert_local_listing('Sedo', price_bin, 'Pending', f'https://sedo.com/search/details/?domain={domain_name}')
            steps.append({'step': 'mp_sedo', 'status': 'manual', 'detail': 'Sedo not configured in .env - manual listing (Bulk CSV)'})

    # 4.5 Dynadot Marketplace (UNIVERSAL - Phase 3 2026-11-07):
    #   - domain registered at Dynadot -> native lander (set_for_sale)
    #   - any other registrar (including Cloudflare) -> Other-Registrar via
    #     dynadot_v2: add + verify + set_listing_price (USD), then mirror.
    #   Only runs if the user checked Dynadot in the marketplace checkboxes.
    if 'dynadot' in mps:
        _ad_dy = _omni_adapted.get('dynadot')
        _dy_skip = _ad_dy is not None and not _ad_dy['supported']
        if _dy_skip:
            steps.append({'step': 'mp_dynadot', 'status': 'skipped',
                          'detail': _ad_dy['reason'] + ' - listing skipped (0 API calls)'})
        dy_state = None
        dy_err = None
        dy_manual_detail = None
        dy_unlocked = False
        is_native_dynadot = (domain.get('registrar') or '').strip().lower() == 'dynadot'
        _dy_min = _ad_dy['min_offer'] if _ad_dy is not None else price_min
        if (not _dy_skip) and is_native_dynadot:
            if api_ok and hasattr(adapter, 'set_for_sale'):
                try:
                    fs_res = adapter.set_for_sale(
                        domain_name,
                        price_bin,
                        min_offer_price=float(_dy_min) if _dy_min else None,
                    )
                    if isinstance(fs_res, dict) and fs_res.get('manual_required'):
                        dy_manual_detail = str(
                            fs_res.get('detail')
                            or fs_res.get('error')
                            or 'Unlock domain / Account Security PIN in Dynadot -> Manage Domains -> Unlock Domains, then retry'
                        )
                    elif isinstance(fs_res, dict) and fs_res.get('success') is False:
                        dy_err = RuntimeError(str(fs_res.get('error') or 'Dynadot set_for_sale failed'))
                    else:
                        dy_unlocked = bool(isinstance(fs_res, dict) and fs_res.get('unlocked_for_sale'))
                        dy_state = {
                            'for_sale_type': 'Buy Now',
                            'price': str(price_bin),
                            'min_offer_price': _dy_min or None,
                        }
                except Exception as e:
                    dy_err = e
            else:
                dy_err = RuntimeError(
                    'Native Dynadot domain requires Dynadot registrar API3 (command=set_for_sale); '
                    'refused fallback to external other_registrar endpoint'
                )
        elif (not _dy_skip) and HUB_DYNADOT.is_configured():
            try:
                HUB_DYNADOT.add_other_registrar_domains([domain_name])
            except Exception:
                pass  # already present: set_listing_price confirms the state
            try:
                HUB_DYNADOT.verify_other_registrar_domains([domain_name])
            except Exception:
                pass  # verification happens on the Dynadot side (TXT already pushed in step 2)
            try:
                _dy_min = _ad_dy['min_offer'] if _ad_dy is not None else price_min
                HUB_DYNADOT.set_listing_price(domain_name, float(price_bin),
                                              min_offer_price=float(_dy_min) if _dy_min else None)
                dy_state = {'for_sale_type': 'Buy Now', 'price': str(price_bin),
                            'min_offer_price': _dy_min or None}
            except Exception as e:
                dy_err = e
        if dy_state is not None:
            _mirror_dynadot_domain(cursor, domain_id, domain_name, dy_state)
            _upsert_local_listing('Dynadot', price_bin, 'Active', f'https://www.dynadot.com/market/listing/{domain_name}')
            listed_on.add('dynadot')
            steps.append({'step': 'mp_dynadot', 'status': 'ok',
                          'detail': f'Dynadot API: listed at ${price_bin:,.0f}'
                                    + (' (domain auto-unlocked)' if dy_unlocked else '')
                                    + (f' - {_ad_dy["note"]}' if _ad_dy and _ad_dy.get('note') else '')})
        elif dy_manual_detail is not None:
            _upsert_local_listing('Dynadot', price_bin, 'Pending')
            listed_on.discard('dynadot')
            steps.append({'step': 'mp_dynadot', 'status': 'manual', 'detail': dy_manual_detail})
        elif dy_err is not None:
            if _is_tld_rejection_error(dy_err):
                steps.append({'step': 'mp_dynadot', 'status': 'skipped', 'reason': 'unsupported_tld',
                              'detail': f'Dynadot TLD not supported (API: {str(dy_err)[:120]}) - skipped'})
            else:
                _upsert_local_listing('Dynadot', price_bin, 'Pending')
                steps.append({'step': 'mp_dynadot', 'status': 'warning', 'detail': f'Dynadot not confirmed (API: {str(dy_err)[:120]}) - to re-synchronize'})
        else:
            _upsert_local_listing('Dynadot', price_bin, 'Pending')
            steps.append({'step': 'mp_dynadot', 'status': 'manual', 'detail': 'Dynadot not configured in .env - manual listing'})

    # 4.6 Unstoppable Domains Marketplace (User API - NO TXT and no transfer:
    #   the domain must exist in the UD account; on failure, a 'manual' step
    #   with the import link from the UD dashboard).
    if 'unstoppable' in mps:
        _ad_ud = _omni_adapted.get('unstoppable')
        if _ad_ud is not None and not _ad_ud['supported']:
            _ud_skip_step = {
                'step': 'mp_unstoppable',
                'status': 'skipped',
                'detail': (_ad_ud.get('detail') or _ad_ud['reason']) + ' - listing skipped (0 API calls)',
            }
            if _ad_ud.get('reason') == 'unsupported_tld':
                _ud_skip_step['reason'] = 'unsupported_tld'
            steps.append(_ud_skip_step)
        elif UD_MARKET.is_configured():
            _ud_min = _ad_ud['min_offer'] if _ad_ud is not None else price_min
            ud_err = None
            ud_listing = None
            ud_not_in_account = False
            try:
                try:
                    ud_listing = UD_MARKET.get_domain_listing(domain_name)
                except RuntimeError as e:
                    _emsg = str(e).lower()
                    # The adapter raises in English ("not found in the
                    # Unstoppable portfolio (domain outside this account)");
                    # the French keywords stay for legacy messages.
                    if ('outside this account' in _emsg
                            or 'not found in the unstoppable' in _emsg
                            or 'introuvable' in _emsg):
                        ud_not_in_account = True
                    else:
                        raise
                if not ud_not_in_account:
                    if ud_listing is not None and ud_listing.get('id') is not None:
                        cur_p = ud_listing.get('price_usd')
                        if cur_p is None or abs(float(cur_p) - float(price_bin)) >= 0.01:
                            UD_MARKET.update_marketplace_listing(
                                ud_listing['id'], price_usd=price_bin, min_offer_usd=_ud_min)
                            try:
                                ud_listing = UD_MARKET.get_domain_listing(domain_name) or ud_listing
                            except Exception:
                                pass
                    else:
                        UD_MARKET.create_marketplace_listing(
                            domain_name, price_bin, min_offer_usd=_ud_min)
                        try:
                            ud_listing = UD_MARKET.get_domain_listing(domain_name)
                        except Exception:
                            ud_listing = {'id': None, 'status': 'active', 'price_usd': price_bin,
                                          'min_offer_usd': _ud_min, 'active': True, 'raw': {}}
            except Exception as e:
                ud_err = e
            if ud_not_in_account:
                # External (no-transfer) flow: push the UD ownership TXT on
                # the authoritative DNS + create the lazy listing. UD
                # activates it once the TXT check passes on the zone.
                try:
                    ext = _unstoppable_external_flow(conn, domain_id, domain_name,
                                                     price_bin, _ud_min)
                except Exception as e:
                    ext = {'ok': False, 'status': 'error',
                           'detail': 'Unstoppable API error: {}'.format(str(e)[:160]),
                           'route': '', 'txt_pushed': False, 'listing_id': None,
                           'signature_required': False}
                if ext.get('ok'):
                    _mirror_unstoppable_domain(cursor, domain_id, domain_name, {
                        'id': ext.get('listing_id'), 'status': 'pending_external',
                        'price_usd': price_bin, 'min_offer_usd': price_min,
                        'active': False, 'raw': {'source': 'external_flow'}})
                    _upsert_local_listing('Unstoppable', price_bin, 'Pending',
                                          f'https://unstoppabledomains.com/manage?domain={domain_name}')
                    listed_on.add('unstoppable')
                    steps.append({'step': 'mp_unstoppable', 'status': 'pending',
                                  'detail': ext.get('detail') or 'External listing created - verification pending'})
                elif ext.get('status') == 'skipped':
                    steps.append({'step': 'mp_unstoppable', 'status': 'skipped',
                                  'reason': ext.get('reason') or 'unsupported_tld',
                                  'detail': ext.get('detail') or 'Unstoppable TLD not supported - skipped'})
                else:
                    _upsert_local_listing('Unstoppable', price_bin, 'Pending')
                    steps.append({'step': 'mp_unstoppable', 'status': 'manual',
                                  'detail': 'Domain outside the Unstoppable account - external listing: '
                                            + (ext.get('detail') or 'failed')})
            elif ud_err is None:
                _mirror_unstoppable_domain(cursor, domain_id, domain_name, ud_listing)
                _upsert_local_listing('Unstoppable', price_bin, 'Active',
                                      f'https://unstoppabledomains.com/manage?domain={domain_name}')
                listed_on.add('unstoppable')
                steps.append({'step': 'mp_unstoppable', 'status': 'ok',
                              'detail': f'Unstoppable API: listed at ${price_bin:,.0f}' +
                                        (f' - {_ad_ud["note"]}' if _ad_ud and _ad_ud.get('note') else '')})
            elif _is_tld_rejection_error(ud_err):
                steps.append({'step': 'mp_unstoppable', 'status': 'skipped', 'reason': 'unsupported_tld',
                              'detail': f'Unstoppable TLD not supported (API: {str(ud_err)[:120]}) - skipped'})
            else:
                _upsert_local_listing('Unstoppable', price_bin, 'Pending')
                steps.append({'step': 'mp_unstoppable', 'status': 'warning',
                              'detail': f'Unstoppable not confirmed (API: {str(ud_err)[:120]}) - to re-synchronize'})
        else:
            _upsert_local_listing('Unstoppable', price_bin, 'Pending')
            steps.append({'step': 'mp_unstoppable', 'status': 'manual',
                          'detail': 'UNSTOPPABLE_API_KEY missing - create the UD key: '
                                    'Account Settings > Advanced > MCP API Key'})

    # HONEST RESULT: 'success' only if >=1 targeted marketplace confirmed an
    # 'ok' step; 'dns_configured=1' only if a verification TXT was actually
    # pushed/confirmed this run - NEVER when all the DNS pushes failed (or were
    # left manual). If no targeted marketplace requires a TXT, the existing
    # dns_configured state is left untouched (no TXT claim this run).
    txt_expected = sum(1 for s in steps if str(s['step']).startswith('txt_'))
    txt_ok = sum(1 for s in steps if str(s['step']).startswith('txt_') and s['status'] == 'ok')
    targeted_ok = [m for m in mps
                   if any(s['step'] == 'mp_' + m and s['status'] == 'ok' for s in steps)]
    if txt_expected:
        cursor.execute(
            "UPDATE domains SET marketplaces = ?, dns_configured = ? WHERE id = ?",
            (",".join(sorted(listed_on)), 1 if txt_ok else 0, domain_id)
        )
    else:
        cursor.execute(
            "UPDATE domains SET marketplaces = ? WHERE id = ?",
            (",".join(sorted(listed_on)), domain_id)
        )
    step_errors = {
        s['step']: _mask_log_secrets(str(s.get('detail') or ''))[:200]
        for s in steps
        if s.get('status') in ('failed', 'warning', 'error', 'manual')
        and str(s.get('step') or '').startswith(('mp_', 'txt_'))
    }
    audit_dns(conn, domain_id, 'omni_list_1click', 'Cloudflare' if is_on_cf else (domain.get('registrar') or ''),
              {'marketplaces': sorted(listed_on), 'price': price_bin, 'cloudflare_locked': is_on_cf,
               'txt_expected': txt_expected, 'txt_pushed': txt_ok, 'targeted_ok': targeted_ok,
               'step_errors': step_errors},
              'success' if targeted_ok else 'warning')
    conn.commit()
    if not targeted_ok:
        return {
            'success': False,
            'domain': domain_name,
            'is_cloudflare': is_on_cf,
            'marketplaces': sorted(listed_on),
            'buy_now_price': price_bin,
            'steps': steps,
            'error': 'No targeted marketplace confirmed (all listing steps failed, pending or manual - see steps)'
        }
    return {
        'success': True,
        'domain': domain_name,
        'is_cloudflare': is_on_cf,
        'marketplaces': sorted(listed_on),
        'buy_now_price': price_bin,
        'steps': steps
    }


def _omni_alignment_fingerprint(domain_name, mps, buy_now, min_offer, floor_price,
                                enable_catchall=False):
    """Stable identity of one alignment operation: domain + target marketplace
    SET (order-independent) + the exact price values being pushed + catch-all
    flag. Two identical submissions (from any entry point: save-and-align or
    /api/omni-list) share the fingerprint and are deduplicated by _job_start
    (P2): the second one gets HTTP 409 + the existing job id instead of a
    duplicate external write."""
    mps_sorted = ','.join(sorted(m.lower().strip() for m in (mps or []) if m))
    sig = '%.2f|%.2f|%.2f|%s' % (
        float(buy_now or 0), float(min_offer or 0), float(floor_price or 0),
        '1' if enable_catchall else '0')
    return 'omni_align:%s:%s:%s' % (domain_name, mps_sorted, sig)


def _run_omni_alignment(domain_name, target_mps=None, buy_now=None, min_offer=None,
                        floor_price=None, enable_catchall=False, job=None):
    """Body of the server-side marketplace alignment job (single operation,
    shared by POST /api/domains/<d>/save-and-align and POST /api/omni-list).

    Runs in the _JOB_EXECUTOR worker thread: the browser lifetime is
    deliberately decoupled from the operation (a page reload after the 202
    acknowledgement can no longer abort the external writes). Progress is
    published on the job record (job= is injected by _job_start with_job) via
    real execution callbacks only. Exceptions are captured into the result so
    the job always reaches a terminal state (done/error) with an honest dict."""
    mps = [m.lower().strip() for m in (target_mps or MARKETPLACE_KEYS) if m]
    on_step = _omni_alignment_progress(job, mps)
    if on_step is not None:
        try:
            with _JOBS_LOCK:
                if job.get('progress') is None:
                    job['progress'] = _omni_alignment_progress_init(mps)
        except Exception:
            pass
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM domains WHERE domain_name = ?",
                           (domain_name,)).fetchone()
        if not row:
            return {'success': False, 'domain': domain_name, 'error': 'Domain not found',
                    'marketplaces': [], 'steps': []}
        domain = row_to_dict(row)
        return _omni_list_single_domain(
            conn, domain, target_mps=mps, buy_now=buy_now, min_offer=min_offer,
            floor_price=floor_price, enable_catchall=enable_catchall, on_step=on_step)
    except Exception as e:
        return {'success': False, 'domain': domain_name,
                'error': '%s: %s' % (type(e).__name__, str(e)[:200]),
                'marketplaces': [], 'steps': []}
    finally:
        conn.close()


def _run_omni_bulk_list(domain_ids, target_mps, enable_catchall):
    """Omni-List Bulk body (runs in the background via _job_start)."""
    conn = get_db()
    cursor = conn.cursor()
    succeeded = []
    cf_count = 0
    errors = []
    try:
        for did in domain_ids:
            row = cursor.execute("SELECT * FROM domains WHERE id = ?", (did,)).fetchone()
            if not row:
                continue
            domain = row_to_dict(row)
            if (domain.get('status') or '') == 'Vendu':
                continue
            try:
                res = _omni_list_single_domain(
                    conn, domain, target_mps=target_mps, enable_catchall=enable_catchall
                )
                if res.get('success'):
                    succeeded.append(domain['domain_name'])
                    if res.get('is_cloudflare'):
                        cf_count += 1
                else:
                    errors.append(f"{domain['domain_name']}: {res.get('error')}")
            except Exception as dom_err:
                errors.append(f"{domain['domain_name']}: {str(dom_err)[:100]}")
        return {
            'success': True,
            'processed_count': len(succeeded),
            'cloudflare_domains_count': cf_count,
            'errors': errors,
            'message': (f"Omni-List Bulk finished: {len(succeeded)} domain(s) listed on {', '.join(target_mps)} "
                        f"({cf_count} on Cloudflare with TXT added and NS/Catch-All locked).")
        }
    finally:
        conn.close()


# ==================== BATCH-3: ARCHIVE RESTORE RE-ALIGNMENT JOB ====================

def _run_restore_realign_job(domain_id, domain_name, target_mps, had_catchall,
                             prev_lander, job=None):
    """BATCH-3: background job that re-activates a restored archived domain.

    1. re-lists on the pre-expiration marketplaces (_omni_list_single_domain,
       enable_catchall when the Catch-All was active before expiration),
    2. re-enables the PurelyMail Catch-All directly when it was active but
       there was no marketplace to list,
    3. re-applies the archived Sales Lander (non-Cloudflare),
    4. traces audit_dns 'archive_restore_realigned' with the full report.
    Progress is published on the job record with the STANDARD alignment
    schema (per-marketplace status) so the Operation Center shows it."""
    mps = [m.lower().strip() for m in (target_mps or []) if m]
    on_step = _omni_alignment_progress(job, mps) if (job is not None and mps) else None
    if on_step is not None:
        try:
            with _JOBS_LOCK:
                if job.get('progress') is None:
                    job['progress'] = _omni_alignment_progress_init(mps)
        except Exception:
            pass
    conn = get_db()
    report = {'domain': domain_name, 'marketplaces': mps,
              'catchall_expected': bool(had_catchall),
              'sales_lander': prev_lander if prev_lander and prev_lander != 'none' else None,
              'listings': None, 'catchall': None, 'lander': None}
    raw_steps = []  # BATCH-4: raw mp_*/txt_* step dicts, surfaced at the top
    # level of the job result so the Operation Center renders the live
    # 6-marketplace progress exactly like a classic omni_alignment job.
    try:
        row = conn.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not row:
            return {'success': False, 'domain': domain_name, 'steps': [],
                    'marketplaces': mps,
                    'error': 'Domain not found (was the restoration rolled back?)', 'report': report}
        domain = row_to_dict(row)
        buy_now = float(domain.get('buy_now_price') or 0)
        # 1) re-listing on the pre-expiration marketplaces (the Catch-All is
        #    handled inside the omni flow when enable_catchall=True)
        if buy_now > 0 and mps:
            omni = _omni_list_single_domain(
                conn, domain, target_mps=mps, buy_now=buy_now,
                min_offer=domain.get('min_offer'), floor_price=domain.get('floor_price'),
                enable_catchall=bool(had_catchall), on_step=on_step)
            raw_steps = list(omni.get('steps') or [])
            report['listings'] = {
                'success': bool(omni.get('success')),
                'error': omni.get('error'),
                'steps': [('%s:%s' % (s.get('step'), s.get('status')))
                          for s in (omni.get('steps') or [])][:24],
            }
        elif had_catchall:
            # 2) no marketplace to list: the Catch-All is handled directly
            pm = _enable_purelymail_for_domain(conn, domain, domain.get('catchall_target'))
            report['catchall'] = {'ok': bool(pm[0]), 'status': pm[2], 'error': pm[3]}
        # 3) re-application of the archived Sales Lander
        if prev_lander and prev_lander in SALES_LANDER_KEYS and prev_lander != 'none':
            ok_l, steps_l, err_l = _apply_sales_lander_for_domain(conn, domain, prev_lander)
            report['lander'] = {'ok': bool(ok_l), 'lander': prev_lander, 'error': err_l,
                                'steps': [s.get('step') for s in steps_l][:12]}
        # 4) audit trace with the full report
        try:
            audit_dns(conn, domain_id, 'archive_restore_realigned', 'Archive',
                      {'marketplaces': mps,
                       'listings_success': bool((report.get('listings') or {}).get('success')),
                       'catchall': report.get('catchall'),
                       'lander': (report.get('lander') or {}).get('lander')}, 'success')
            conn.commit()
        except Exception:
            pass
        report['done'] = True
        return {'success': True, 'domain': domain_name, 'steps': raw_steps,
                'marketplaces': mps, 'report': report}
    except Exception as e:
        try:
            audit_dns(conn, domain_id, 'archive_restore_realigned', 'Archive',
                      {'error': str(e)[:200]}, 'error')
            conn.commit()
        except Exception:
            pass
        return {'success': False, 'domain': domain_name, 'steps': raw_steps,
                'marketplaces': mps,
                'error': '%s: %s' % (type(e).__name__, str(e)[:200]), 'report': report}
    finally:
        conn.close()


# ==================== SALES PAGE SELECTOR VIA A / CNAME RECORDS ====================
# Lets you choose, for each domain, which marketplace displays the sales page (Sales Lander)
# via DNS records or forwarding (dns_safe default) or opt-in NS takeover (ns_takeover),
# keeping 100% of Purelymail Catch-All (MX + SPF) and marketplace verification TXTs intact.
# Strict rule: forbidden (HTTP 403) on ALL active Cloudflare websites (including sovereign).

SALES_LANDER_KEYS = (
    'none', 'spaceship', 'afternic', 'atom', 'sedo', 'dynadot', 'unstoppable', 'sovereign'
)
SALES_LANDER_LABELS = {
    'none': 'No Sales Page',
    'spaceship': 'Spaceship SellerHub',
    'afternic': 'Afternic Lander',
    'atom': 'Atom Lander',
    'sedo': 'Sedo Lander',
    'dynadot': 'Dynadot Lander',
    'unstoppable': 'Unstoppable Lander',
    'sovereign': 'Sovereign Lander (VPS, White-Label)',
}
SALES_LANDER_COMMISSION_NOTES = {
    'none': 'No active sales lander.',
    'sovereign': '0% marketplace commission (self-hosted Sovereign VPS lander).',
    'unstoppable': '3% commission (Unstoppable Domains Marketplace).',
    'spaceship': '10% standard SellerHub commission (SafePay 3%).',
    'atom': '7.5% Standard / 25-30% Premium commission (Atom; Premium requires Atom NS and a 30-day manual removal notice).',
    'dynadot': '10% commission (Dynadot Marketplace).',
    'sedo': '10% with Sedo NS / 15% Buy Now commission (Sedo).',
    'afternic': '15% Basic / 20% Boost with GoDaddy Aftermarket NS vs 25% Basic / 30% Boost without NS ($15 min; 5% Custom Checkout Links; LTO discount -5/-10/-15 pts).',
}
NS_TAKEOVER_PRESETS = {
    'afternic': ['ns1.afternic.com', 'ns2.afternic.com'],
    'sedo': ['ns1.sedoparking.com', 'ns2.sedoparking.com'],
    'atom': ['ns1.atom.com', 'ns2.atom.com'],
    'spaceship': ['launch1.spaceship.net', 'launch2.spaceship.net'],
    'dynadot': ['ns1.dyna-ns.net', 'ns2.dyna-ns.net'],
    'unstoppable': ['ns1.unstoppabledomains.com', 'ns2.unstoppabledomains.com'],
}

_NS_LANDER_DISPLAY_LABELS = {
    'afternic': 'Afternic (NS Lander - Catch-All OFF)',
    'atom': 'Atom (NS Lander - Catch-All OFF)',
    'sedo': 'Sedo (NS Lander - Catch-All OFF)',
    'spaceship': 'Spaceship SellerHub (NS Lander - Catch-All OFF)',
    'dynadot': 'Dynadot (NS Lander - Catch-All OFF)',
}

_KEEP_NS_DISPLAY_MODES = {
    'afternic': ('redirect', 'Afternic (301 Redirect - Keep NS)'),
    'sedo': ('redirect', 'Sedo (301 Redirect - Keep NS)'),
    'atom': ('redirect', 'Atom (301 Redirect - Keep NS)'),
    'spaceship': ('dns_safe', 'Spaceship SellerHub (DNS A-Records - Keep NS)'),
    'sellerhub': ('dns_safe', 'Spaceship SellerHub (DNS A-Records - Keep NS)'),
    'sovereign': ('dns_safe', 'Sovereign Lander (VPS DNS - Keep NS)'),
}


def _detect_ns_lander_provider(ns_list, registrar='') -> str:
    """Detects an active marketplace NS lander from nameservers (pure DB/string check).
    Spaceship launch1/launch2.spaceship.net counts as NS lander only when registrar is NOT Spaceship."""
    if isinstance(ns_list, str):
        hosts = [n.strip().lower().rstrip('.') for n in ns_list.split(',') if n and n.strip()]
    else:
        hosts = [str(n).strip().lower().rstrip('.') for n in (ns_list or []) if n and str(n).strip()]
    reg_low = str(registrar or '').strip().lower()
    for h in hosts:
        if h == 'afternic.com' or h.endswith('.afternic.com') or h == 'dan.com' or h.endswith('.dan.com'):
            return 'afternic'
        if h == 'atom.com' or h.endswith('.atom.com') or h == 'squadhelp.com' or h.endswith('.squadhelp.com'):
            return 'atom'
        if h == 'sedoparking.com' or h.endswith('.sedoparking.com') or h == 'sedo.com' or h.endswith('.sedo.com'):
            return 'sedo'
        if (h == 'dyna-ns.net' or h.endswith('.dyna-ns.net')) and 'dynadot' not in reg_low:
            return 'dynadot'
        if (h in ('launch1.spaceship.net', 'launch2.spaceship.net') or h.endswith('.spaceship.net')) and 'spaceship' not in reg_low:
            return 'spaceship'
    return ''


def _resolve_sales_lander_display(row) -> dict:
    """Single source of truth distinguishing Redirect / DNS-Safe (Keep NS) vs NS Lander (Catch-All OFF).
    Returns {lander_delivery_mode, lander_ns_provider, lander_active_label, catchall_impacted_by_ns}."""
    if row is None:
        d = {}
    elif isinstance(row, dict):
        d = row
    else:
        try:
            d = dict(row)
        except Exception:
            d = {}
    ns_raw = str(d.get('current_nameservers') or '')
    ns_list = [n.strip() for n in ns_raw.split(',') if n.strip()]
    reg_low = str(d.get('registrar') or '').strip().lower()
    dns_prov_low = str(d.get('dns_provider') or '').strip().lower()
    lk = str(d.get('sales_lander') or '').strip().lower()

    is_cf = bool(d.get('is_cloudflare')) or (dns_prov_low == 'cloudflare') or RegistrarManager.is_cloudflare_ns(ns_list)
    if is_cf:
        cf_unlocked = ('ns_locked' in d and d.get('ns_locked') is not None and int(d.get('ns_locked') or 0) == 0)
        return {
            'lander_delivery_mode': 'cloudflare',
            'lander_ns_provider': '',
            'lander_active_label': 'Active Website (Cloudflare - NS Unlocked)' if cf_unlocked else 'Active Website (Cloudflare - NS Locked)',
            'catchall_impacted_by_ns': False,
        }

    ns_mp = _detect_ns_lander_provider(ns_list, reg_low)
    if ns_mp:
        return {
            'lander_delivery_mode': 'ns_lander',
            'lander_ns_provider': ns_mp,
            'lander_active_label': _NS_LANDER_DISPLAY_LABELS.get(ns_mp, f'{ns_mp.title()} (NS Lander - Catch-All OFF)'),
            'catchall_impacted_by_ns': True,
        }

    if lk in _KEEP_NS_DISPLAY_MODES:
        mode, label = _KEEP_NS_DISPLAY_MODES[lk]
    elif lk == 'dynadot':
        mode, label = (
            ('dns_safe', 'Dynadot (Native Lander - Keep NS)')
            if 'dynadot' in reg_low
            else ('redirect', 'Dynadot (301 Redirect - Keep NS)')
        )
    elif lk == 'unstoppable':
        mode, label = (
            ('dns_safe', 'Unstoppable (Listing Page - Keep NS)')
            if 'unstoppable' in reg_low
            else ('redirect', 'Unstoppable (301 Redirect - Keep NS)')
        )
    else:
        mode, label = ('none', 'None / Live Site')

    return {
        'lander_delivery_mode': mode,
        'lander_ns_provider': '',
        'lander_active_label': label,
        'catchall_impacted_by_ns': False,
    }


def _has_active_external_unstoppable_listing(cursor, domain_name: str, registrar: str = '', marketplaces: str = '') -> bool:
    """Returns True when a non-Unstoppable domain has an active external Unstoppable listing."""
    if 'unstoppable' in (registrar or '').strip().lower():
        return False
    tokens = {m.strip().lower() for m in str(marketplaces or '').split(',') if m.strip()}
    if 'unstoppable' in tokens:
        return True
    if cursor is None or not domain_name:
        return False
    try:
        ud_row = cursor.execute(
            "SELECT listing_status FROM ud_sync WHERE lower(domain_name) = ?",
            (str(domain_name).strip().lower(),),
        ).fetchone()
    except Exception:
        return False
    if not ud_row:
        return False
    st_low = str(ud_row['listing_status'] or '').strip().lower()
    return st_low not in ('cancelled', 'canceled', 'deleted', 'removed', 'sold', 'expired', 'inactive', 'delisted')


def _build_catchall_disabled_warning(
    domain_name: str,
    mp_key: str,
    preset_ns: list,
    prev_catchall: str = '',
    base_ns: str = '',
    has_external_unstoppable: bool = False,
) -> str:
    """Builds a pure-ASCII warning explaining that PurelyMail Catch-All and registrar TXT records are disabled."""
    mp_label = SALES_LANDER_LABELS.get(mp_key, mp_key.title() if mp_key else 'Marketplace')
    ns_txt = ', '.join(preset_ns or [])
    prev_txt = f' (was {prev_catchall})' if prev_catchall and prev_catchall.lower() != 'disabled' else ''
    base_txt = f' ({base_ns})' if base_ns else ''
    msg = (
        f'PurelyMail Catch-All{prev_txt} and registrar TXT verification records are disabled on {domain_name} '
        f'because authoritative nameservers were switched to {mp_label} ({ns_txt}). '
        f'Email routing and zone TXT records remain suspended until base_nameservers{base_txt} are restored.'
    )
    if has_external_unstoppable and (mp_key or '').strip().lower() != 'unstoppable':
        msg += (
            ' Unstoppable Domains warning: this domain has an active external Unstoppable listing whose '
            'verification TXT record must remain permanent - switching nameservers to an external marketplace '
            'risks disabling the Unstoppable listing until base nameservers and the verification TXT are restored.'
        )
    return msg


# --- Sales Page HTTPS engine 100% Native API & .env variables (zero third-party external service) ---

def _get_spaceship_fsp_a_records():
    """Reads the Spaceship A records from A_RECORD_SPACESHIP in .env."""
    raw = os.getenv('A_RECORD_SPACESHIP', '').strip()
    if raw:
        ips = [ip.strip() for ip in raw.split(',') if ip.strip()]
        if ips:
            return ips
    return ['52.40.42.113', '44.232.173.249']


def _get_env_lander_dns(lander_key: str, domain_name: str):
    """Reads the A_RECORD_<MP> and CNAME_<mp> configured by the investor in .env."""
    lk = (lander_key or '').strip().lower()
    a_raw = os.getenv(f'A_RECORD_{lk.upper()}', '').strip()
    c_raw = (os.getenv(f'CNAME_{lk}', '') or os.getenv(f'CNAME_{lk.upper()}', '')).strip()
    a_list = [ip.strip() for ip in a_raw.split(',') if ip.strip()] if a_raw else []
    cname_val = c_raw.replace('{domain}', domain_name) if c_raw else None
    return a_list, cname_val


def _build_lander_redirect_url(lander_key: str, domain_name: str, conn=None):
    """Builds the official redirect URL to the marketplace without any hardcoded ID."""
    lk = (lander_key or '').strip().lower()
    clean_dom = urllib.parse.quote(str(domain_name or '').strip().lower(), safe='.-')
    if lk == 'atom':
        return f'https://www.atom.com/name/{clean_dom}'
    if lk == 'afternic':
        return f'https://www.afternic.com/forsale/{clean_dom}'
    if lk == 'sedo':
        return _build_sedo_offer_url(domain_name, conn=conn, check_offer_endpoint=True)
    if lk in ('spaceship', 'sellerhub'):
        return ''
    if lk == 'dynadot':
        return f'https://www.dynadot.com/market/listing/{clean_dom}'
    if lk == 'unstoppable':
        return f'https://unstoppabledomains.com/d/{clean_dom}'
    return ''


def _https_lander_badge(domain: dict):
    """Per-domain Sales Page HTTPS badge (100% registrar/marketplace APIs, zero external service)."""
    reg = (domain.get('registrar') or '').strip().lower()
    lk = (domain.get('sales_lander') or '').strip().lower()
    if not lk or lk == 'none':
        return None
    # Strict Cloudflare rule: active Cloudflare websites never carry any sales lander.
    if ((domain.get('dns_provider') or '').strip().lower() == 'cloudflare') or             RegistrarManager.is_cloudflare_ns(
                [n.strip() for n in (domain.get('current_nameservers') or '').split(',') if n.strip()]):
        return None
    if lk == 'sovereign':
        return 'Sovereign Lander (VPS)'
    if lk in ('spaceship', 'sellerhub'):
        return 'Live SSL SellerHub'
    if reg == 'spaceship':
        if lk in SALES_LANDER_KEYS:
            return 'Manual 301 (Spaceship) -> ' + lk
        return None
    if 'unstoppable' in reg and lk in SALES_LANDER_KEYS:
        if lk == 'unstoppable':
            return 'Live SSL Unstoppable'
        return '301 HTTPS -> ' + lk
    if reg == 'namecheap' and lk in SALES_LANDER_KEYS:
        return '301 HTTP -> ' + lk
    if reg == 'porkbun' and lk in SALES_LANDER_KEYS:
        return '301 HTTPS (Porkbun) -> ' + lk
    if reg == 'godaddy' and lk in SALES_LANDER_KEYS:
        return '301 HTTP (GoDaddy) -> ' + lk
    if reg == 'dynadot' and lk in SALES_LANDER_KEYS:
        if lk == 'dynadot':
            return 'Dynadot native lander'
        return '301 HTTP (Dynadot) -> ' + lk
    return None


def _get_lander_dns_targets(lander_key: str, domain_name: str, registrar_name: str = '', conn=None):
    """Returns the 100% native DNS plan to apply for the chosen Sales Page:
      - Cloudflare        : strict 403 block (handled in _apply_sales_lander_v2)
      - Spaceship (reg)   : SellerHub Live SSL (A_RECORD_SPACESHIP + CNAME www)
      - Unstoppable (reg) : native LISTING_PAGE (unstoppable) or REDIRECT_301 (ud_dns_hosting_add)
      - Porkbun (reg)     : native addUrlForward (type='permanent', includePath='no', wildcard='no')
      - GoDaddy (reg)     : native v2 forwarding (PUT /v2/customers/{cid}/domains/forwards/{fqdn})
      - Namecheap (reg)   : native URL301 via setHosts
      - Dynadot (reg)     : native set_for_sale or A_RECORD_<MP> / CNAME_<mp> from .env"""
    lk = (lander_key or '').strip().lower()
    reg_low = (registrar_name or '').strip().lower()
    result = {
        'a_record': None, 'a_records': [], 'cname_www': None,
        'redirect_301': None, 'listing_page': False, 'url301': None,
        'porkbun_forward': None, 'godaddy_forward': None, 'dynadot_forward': None,
        'native_registrar_lander': False, 'badge': None,
    }

    if lk in ('spaceship', 'sellerhub'):
        fsp_ips = _get_spaceship_fsp_a_records()
        _, env_cname = _get_env_lander_dns('spaceship', domain_name)
        result['a_records'] = fsp_ips
        result['a_record'] = fsp_ips[0] if fsp_ips else None
        result['cname_www'] = env_cname or domain_name
        result['badge'] = 'Live SSL SellerHub'
        return result

    if reg_low == 'spaceship':
        return result

    target_url = _build_lander_redirect_url(lk, domain_name, conn=conn)

    if 'unstoppable' in reg_low:
        if lk == 'unstoppable':
            result['listing_page'] = True
            result['native_registrar_lander'] = True
            result['badge'] = 'Live SSL Unstoppable'
        elif target_url:
            result['redirect_301'] = target_url
            result['badge'] = f'301 HTTPS -> {lk}'
        return result

    if reg_low == 'namecheap':
        if target_url:
            result['url301'] = target_url
            result['badge'] = f'301 HTTP (Namecheap) -> {lk}'
        return result

    if reg_low == 'porkbun':
        if target_url:
            result['porkbun_forward'] = target_url
            result['badge'] = f'301 HTTPS (Porkbun) -> {lk}'
        return result

    if reg_low == 'godaddy':
        if target_url:
            result['godaddy_forward'] = target_url
            result['badge'] = f'301 HTTP (GoDaddy) -> {lk}'
        return result

    if reg_low == 'dynadot':
        if lk == 'dynadot':
            result['native_registrar_lander'] = True
            result['badge'] = 'Dynadot native lander'
            return result
        env_a, env_cname = _get_env_lander_dns(lk, domain_name)
        if env_a or env_cname:
            result['a_records'] = env_a
            result['a_record'] = env_a[0] if env_a else None
            result['cname_www'] = env_cname
            result['badge'] = f'DNS Lander -> {lk}'
            return result
        if target_url:
            result['dynadot_forward'] = target_url
            result['badge'] = f'301 HTTP (Dynadot) -> {lk}'
        return result

    env_a, env_cname = _get_env_lander_dns(lk, domain_name)
    if env_a or env_cname:
        result['a_records'] = env_a
        result['a_record'] = env_a[0] if env_a else None
        result['cname_www'] = env_cname
        result['badge'] = f'DNS Lander -> {lk}'

    return result


# Web-lander record types (sales page / 301 redirect / parking frame). This is a
# CLOSED whitelist: any other type (MX, TXT, NS, SRV, SPF, DKIM, DMARC...) is
# NEVER touched by the lander cleanup paths.
_WEB_LANDER_TYPES = ('A', 'CNAME', 'URL', 'URL301', 'REDIRECT_301', 'FRAME')


def _make_blocking_lock(provider_name: str, domain_name: str, reason: str, error: str = '', detected_ip: str = None) -> dict:
    """Builds a structured Fail-Loud blocking_lock payload with exact manual unlock instructions."""
    clean = str(domain_name or '').strip().lower()
    prov = (provider_name or 'Registrar').strip()
    prov_low = prov.lower()
    console_urls = {
        'spaceship': f'https://www.spaceship.com/application/domains/{clean}',
        'godaddy': f'https://dce.godaddy.com/manage/{clean}/dns',
        'unstoppable': f'https://unstoppabledomains.com/manage?domain={clean}',
        'porkbun': 'https://porkbun.com/account/domainsSpeedy',
        'namecheap': f'https://ap.www.namecheap.com/domains/domaincontrolpanel/{clean}/domain',
        'dynadot': 'https://www.dynadot.com/account/domain/name/manage.html',
    }
    console_url = ''
    for key, url in console_urls.items():
        if key in prov_low:
            console_url = url
            break
    if 'spaceship' in prov_low:
        manual_action = (
            f'Open Spaceship console ({console_url}) -> Domain Manager -> URL Redirect -> '
            f'remove/disconnect the active URL Redirect product on {clean}, then retry.'
        )
    elif 'godaddy' in prov_low:
        manual_action = (
            f'Open GoDaddy DNS console ({console_url}) -> Forwarding -> '
            f'delete domain forwarding on {clean} (or complete 2SV for v2 API access), then retry.'
        )
    elif 'unstoppable' in prov_low:
        manual_action = (
            f'Open Unstoppable console ({console_url}) -> Hosting / Redirect -> '
            f'clear existing DNS hosting entries on {clean}, then retry.'
        )
    else:
        manual_action = (
            f'Open {prov} DNS console -> remove the active URL forwarding/redirect lock on {clean}, then retry.'
        )
    return {
        'provider': prov,
        'reason': reason,
        'error': (str(error or '')[:240] or reason),
        'detected_ip': detected_ip,
        'console_url': console_url,
        'manual_action': manual_action,
    }


def _is_spaceship_apex_lock(provider_name: str, host: str, err_msg: str) -> bool:
    """Detects Spaceship API rejection of @ record writes/deletes caused by URL Redirect lock."""
    if 'spaceship' not in (provider_name or '').lower():
        return False
    if str(host or '@').strip().lower() not in ('@', '', 'apex'):
        return False
    low = str(err_msg or '').lower()
    if is_forwarding_lock_error(low):
        return True
    return any(tok in low for tok in ('400', '403', '409', '422', 'protected', 'conflict', 'redirect'))


def _teardown_registrar_forwarding(adapter, domain_name: str, provider_name: str, steps: list, target_lander: str = ''):
    """Phase 1 (TEARDOWN / UNLOCK): detects and removes active forwarding / hosting / for-sale
    locks BEFORE any Phase 2 DNS writes. Returns (ok: bool, blocking_lock: dict|None)."""
    if adapter is None or isinstance(adapter, ManualAssistedAdapter):
        return True, None
    prov = (provider_name or getattr(adapter, 'name', '') or '').strip()
    prov_low = prov.lower()
    clean = str(domain_name or '').strip().lower()

    # 1. GoDaddy v2 forwarding teardown + locked A-record check
    if 'godaddy' in prov_low or isinstance(adapter, GoDaddyAdapter):
        if hasattr(adapter, 'get_forwarding'):
            try:
                fwd_res = adapter.get_forwarding(clean)
                if isinstance(fwd_res, dict) and fwd_res.get('active') is True:
                    del_res = adapter.delete_forwarding(clean) if hasattr(adapter, 'delete_forwarding') else {}
                    if isinstance(del_res, dict) and del_res.get('success') is False:
                        lock = _make_blocking_lock('GoDaddy', clean, 'godaddy_forwarding_lock', del_res.get('error') or 'Forwarding delete rejected')
                        steps.append({'step': 'teardown_forwarding', 'status': 'failed', 'detail': lock['manual_action']})
                        return False, lock
                    steps.append({'step': 'teardown_forwarding', 'status': 'ok',
                                  'detail': f'GoDaddy v2 forwarding removed on {clean} before DNS update'})
            except Exception as exc:
                msg = str(exc)
                if is_forwarding_lock_error(msg) or '403' in msg or '2sv' in msg.lower() or 'godaddy v2 forwarding' in msg.lower():
                    lock = _make_blocking_lock('GoDaddy', clean, 'godaddy_forwarding_lock', msg)
                    steps.append({'step': 'teardown_forwarding', 'status': 'failed', 'detail': lock['manual_action']})
                    return False, lock
                steps.append({'step': 'teardown_forwarding', 'status': 'warning',
                              'detail': f'GoDaddy forwarding check warning: {msg[:140]}'})
        if hasattr(adapter, 'list_dns_records'):
            try:
                rec_res = adapter.list_dns_records(clean)
                recs = rec_res.get('records') if isinstance(rec_res, dict) else []
                for r in (recs or []):
                    if not isinstance(r, dict):
                        continue
                    rtype = str(r.get('type') or '').upper()
                    rhost = str(r.get('host') or r.get('name') or '@').strip().lower() or '@'
                    rval = str(r.get('value') or r.get('data') or '').strip().lower()
                    if rtype == 'A' and rhost in ('@', '', clean) and rval in ('parked', 'forwarding'):
                        lock = _make_blocking_lock(
                            'GoDaddy', clean, 'godaddy_forwarding_lock',
                            f'Locked placeholder A @ -> {rval} still present in GoDaddy DNS'
                        )
                        steps.append({'step': 'teardown_forwarding', 'status': 'failed', 'detail': lock['manual_action']})
                        return False, lock
            except Exception:
                pass
        return True, None

    # 2. Unstoppable DNS hosting teardown (ud_dns_hosting_list + ud_dns_hosting_remove)
    if 'unstoppable' in prov_low or isinstance(adapter, UnstoppableAdapter):
        if hasattr(adapter, 'list_dns_hosting'):
            try:
                h_res = adapter.list_dns_hosting(clean)
                configs = h_res.get('configs') if isinstance(h_res, dict) else None
                if isinstance(configs, list) and len(configs) > 0 and hasattr(adapter, 'remove_dns_hosting'):
                    rm_res = adapter.remove_dns_hosting(clean, delete_all=True)
                    if isinstance(rm_res, dict) and rm_res.get('success') is False:
                        lock = _make_blocking_lock('Unstoppable Domains', clean, 'unstoppable_hosting_lock', rm_res.get('error') or 'Hosting remove refused')
                        steps.append({'step': 'teardown_forwarding', 'status': 'failed', 'detail': lock['manual_action']})
                        return False, lock
                    # The UD hosting engine releases the CONCURRENT_OPERATION lock
                    # ASYNCHRONOUSLY after the remove call: bounded polling on
                    # list_dns_hosting (max 5 attempts, 2 s spacing, early exit
                    # once the list is empty) so the immediate A @ / A www adds
                    # do not hit a residual async lock. A poll exception keeps
                    # chk_cfgs=None and NEVER flips released - only a real empty
                    # list does; otherwise the budget is exhausted with
                    # released=False. Skipped in test mode.
                    released = True
                    if os.environ.get('CRM_TEST_MODE') != '1':
                        released = False
                        for _poll_i in range(5):
                            try:
                                chk = adapter.list_dns_hosting(clean)
                                chk_cfgs = chk.get('configs') if isinstance(chk, dict) else None
                            except Exception:
                                chk_cfgs = None
                            if isinstance(chk_cfgs, list) and len(chk_cfgs) == 0:
                                released = True
                                break
                            if _poll_i < 4:
                                time.sleep(2)
                    detail = f'Unstoppable DNS hosting removed ({len(configs)} config(s)) before DNS update'
                    if not released:
                        detail += ' (lock still present after 5 release polls - the add retry budget may be needed)'
                    steps.append({'step': 'teardown_forwarding', 'status': 'ok', 'detail': detail})
            except Exception as exc:
                msg = str(exc)
                if is_forwarding_lock_error(msg):
                    lock = _make_blocking_lock('Unstoppable Domains', clean, 'unstoppable_hosting_lock', msg)
                    steps.append({'step': 'teardown_forwarding', 'status': 'failed', 'detail': lock['manual_action']})
                    return False, lock
                steps.append({'step': 'teardown_forwarding', 'status': 'warning',
                              'detail': f'Unstoppable hosting teardown warning: {msg[:140]}'})
        return True, None

    # 3. Porkbun v3 URL forwarding teardown (getUrlForwarding + deleteUrlForward)
    if 'porkbun' in prov_low or isinstance(adapter, PorkbunAdapter):
        if hasattr(adapter, 'get_url_forwarding'):
            try:
                f_res = adapter.get_url_forwarding(clean)
                forwards = f_res.get('forwards') if isinstance(f_res, dict) else None
                if isinstance(forwards, list) and len(forwards) > 0 and hasattr(adapter, 'delete_url_forward'):
                    removed = 0
                    for fwd in forwards:
                        if not isinstance(fwd, dict):
                            continue
                        fid = fwd.get('id') or fwd.get('recordId') or fwd.get('forwardId')
                        if fid is not None and str(fid).strip():
                            adapter.delete_url_forward(clean, str(fid).strip())
                            removed += 1
                    if removed:
                        steps.append({'step': 'teardown_forwarding', 'status': 'ok',
                                      'detail': f'Porkbun URL forwarding removed ({removed} rule(s)) before DNS update'})
            except Exception as exc:
                msg = str(exc)
                if is_forwarding_lock_error(msg):
                    lock = _make_blocking_lock('Porkbun', clean, 'porkbun_forwarding_lock', msg)
                    steps.append({'step': 'teardown_forwarding', 'status': 'failed', 'detail': lock['manual_action']})
                    return False, lock
                steps.append({'step': 'teardown_forwarding', 'status': 'warning',
                              'detail': f'Porkbun forwarding teardown warning: {msg[:140]}'})
        return True, None

    # 4. Namecheap BasicDNS forwarding teardown (setHosts removing URL301 / URL / FRAME)
    if 'namecheap' in prov_low or isinstance(adapter, NamecheapAdapter):
        if hasattr(adapter, 'clear_url_forwarding'):
            try:
                nc_res = adapter.clear_url_forwarding(clean)
                if isinstance(nc_res, dict) and (int(nc_res.get('removed_count') or 0) > 0 or nc_res.get('deferred')):
                    cnt = int(nc_res.get('removed_count') or nc_res.get('found_count') or 0)
                    steps.append({'step': 'teardown_forwarding', 'status': 'ok',
                                  'detail': f'Namecheap BasicDNS forwarding cleared ({cnt} rule(s), MX/TXT/NS preserved)'})
            except Exception as exc:
                msg = str(exc)
                if is_forwarding_lock_error(msg):
                    lock = _make_blocking_lock('Namecheap', clean, 'namecheap_forwarding_lock', msg)
                    steps.append({'step': 'teardown_forwarding', 'status': 'failed', 'detail': lock['manual_action']})
                    return False, lock
                steps.append({'step': 'teardown_forwarding', 'status': 'warning',
                              'detail': f'Namecheap forwarding teardown warning: {msg[:140]}'})
        return True, None

    # 5. Dynadot teardown (set_dns2 without forward/stealth; keep marketplace listing active)
    if 'dynadot' in prov_low or isinstance(adapter, DynadotAdapter):
        if hasattr(adapter, 'clear_forwarding'):
            try:
                dy_res = adapter.clear_forwarding(clean)
                if isinstance(dy_res, dict) and int(dy_res.get('removed_count') or 0) > 0:
                    steps.append({'step': 'teardown_forwarding', 'status': 'ok',
                                  'detail': f'Dynadot forward/stealth records cleared ({dy_res["removed_count"]}, MX/TXT/NS preserved)'})
            except Exception as exc:
                msg = str(exc)
                if is_forwarding_lock_error(msg):
                    lock = _make_blocking_lock('Dynadot', clean, 'dynadot_forwarding_lock', msg)
                    steps.append({'step': 'teardown_forwarding', 'status': 'failed', 'detail': lock['manual_action']})
                    return False, lock
                steps.append({'step': 'teardown_forwarding', 'status': 'warning',
                              'detail': f'Dynadot forwarding teardown warning: {msg[:140]}'})
        return True, None

    # 6. Spaceship console URL Redirect lock detection (15.197.162.184 or redirect record)
    if 'spaceship' in prov_low or isinstance(adapter, SpaceshipAdapter):
        existing_records = None
        if hasattr(adapter, 'list_dns_records'):
            try:
                rec_res = adapter.list_dns_records(clean)
                if isinstance(rec_res, dict) and isinstance(rec_res.get('records'), list):
                    existing_records = rec_res['records']
            except Exception:
                existing_records = None
        if existing_records is not None:
            target_hosts = {'@', '', clean, 'www', f'www.{clean}'}
            for r in existing_records:
                if not isinstance(r, dict):
                    continue
                rtype = str(r.get('type') or '').strip().upper()
                rhost = str(r.get('host') or r.get('name') or '@').strip().lower() or '@'
                rval = str(r.get('value') or r.get('address') or r.get('cname') or '').strip()
                if rhost not in target_hosts:
                    continue
                if (rtype == 'A' and rval in SPACESHIP_REDIRECT_PROXY_IPS) or rtype in ('URL', 'URL301', 'REDIRECT', 'REDIRECT_301', 'FRAME'):
                    lock = _make_blocking_lock(
                        'Spaceship', clean, 'spaceship_url_redirect_lock',
                        f'Active Spaceship URL Redirect detected ({rtype} {rhost} -> {rval})',
                        detected_ip=rval if rtype == 'A' else None,
                    )
                    steps.append({'step': 'teardown_forwarding', 'status': 'failed', 'detail': lock['manual_action']})
                    return False, lock
        if hasattr(adapter, 'detect_url_redirect_lock'):
            try:
                lock_res = adapter.detect_url_redirect_lock(clean, existing_records=existing_records)
                if isinstance(lock_res, dict) and lock_res.get('reason'):
                    lock = _make_blocking_lock(
                        'Spaceship', clean, str(lock_res.get('reason') or 'spaceship_url_redirect_lock'),
                        str(lock_res.get('error') or 'Spaceship URL Redirect product lock active'),
                        detected_ip=lock_res.get('detected_ip'),
                    )
                    steps.append({'step': 'teardown_forwarding', 'status': 'failed', 'detail': lock['manual_action']})
                    return False, lock
            except Exception:
                pass
        return True, None

    return True, None


def _clean_web_a_cname_records(adapter, domain_name: str, steps: list, lock_out: dict = None):
    """Removes only the old WEB-LANDER records of the DNS zone at the registrar:
    A (apex @/www), CNAME (apex @/www incl. www.domain), and the redirect-type
    records URL / URL301 / REDIRECT_301 / FRAME (apex + www). MX (Purelymail),
    TXT (marketplaces / SPF / DKIM / DMARC) and NS records are NEVER touched.
    Callers must enforce the Cloudflare lock: this function is a registrar-path
    operation and must never run on a Cloudflare domain."""
    if not hasattr(adapter, 'list_dns_records') or not hasattr(adapter, 'remove_dns_record'):
        return
    try:
        existing = adapter.list_dns_records(domain_name).get('records') or []
    except Exception as e:
        steps.append({'step': 'clean_old_web_dns', 'status': 'warning',
                      'detail': f'DNS zone read before cleanup impossible: {str(e)[:120]}'})
        return

    prov_name = getattr(adapter, 'name', '') or 'Registrar'
    apex = domain_name.lower()
    web_hosts = ('@', '', apex, 'www', f'www.{apex}')
    removed_count = 0
    for r in existing:
        if not isinstance(r, dict):
            continue
        rtype = str(r.get('type') or '').upper()
        if rtype not in _WEB_LANDER_TYPES:
            continue  # MX / TXT / NS / SRV / DKIM / DMARC are never touched
        rhost = str(r.get('host') or r.get('name') or '@').strip().lower() or '@'
        rval = str(r.get('value') or r.get('address') or r.get('content') or r.get('data') or '').strip()
        if not rval:
            continue
        if rtype in ('A', 'CNAME'):
            if rhost not in web_hosts:
                continue
        else:
            # Redirect-type records only exist on apex/www for sales landers
            if rhost not in ('@', '', 'www'):
                continue
        host_arg = 'www' if rhost in ('www', f'www.{apex}') else '@'
        try:
            res = adapter.remove_dns_record(domain_name, rtype, host_arg, rval)
            if isinstance(res, dict) and res.get('success') is False:
                err_s = str(res.get('error') or res.get('message') or '')
                if is_forwarding_lock_error(err_s) or _is_spaceship_apex_lock(prov_name, host_arg, err_s):
                    if lock_out is not None:
                        lock_out['lock'] = _make_blocking_lock(prov_name, domain_name, 'forwarding_record_locked', err_s)
                    steps.append({'step': 'clean_old_web_dns', 'status': 'failed', 'detail': err_s[:180]})
                    return
            removed_count += 1
        except Exception as e:
            err_s = str(e)
            if is_forwarding_lock_error(err_s) or _is_spaceship_apex_lock(prov_name, host_arg, err_s):
                if lock_out is not None:
                    lock_out['lock'] = _make_blocking_lock(prov_name, domain_name, 'forwarding_record_locked', err_s)
                steps.append({'step': 'clean_old_web_dns', 'status': 'failed', 'detail': err_s[:180]})
                return
    if removed_count:
        steps.append({'step': 'clean_old_web_dns', 'status': 'ok',
                      'detail': f'{removed_count} old web lander record(s) removed (MX, TXT and NS kept)'})


def _apply_web_a_cname_no_nxdomain(adapter, domain_name: str, a_ips: list, cname_www, steps: list, lock_out: dict = None):
    """Applies the web A(@) + CNAME(www) plan WITHOUT ever leaving the domain without an A record
    (zero NXDOMAIN window):
      1. first push the NEW A records (idempotent add),
      2. then remove the old A @ not part of the new plan,
      3. then the CNAME www (old one re-titled if the value differs, with async 422 retry).
    NEVER touches the MX / TXT / mail records (Purelymail, marketplaces)."""
    prov_name = getattr(adapter, 'name', '') or 'Registrar'
    # 1. new A records first
    new_ok = []
    for a_ip in a_ips or []:
        try:
            res = adapter.add_dns_record(domain_name, 'A', '@', a_ip, 300)
            if isinstance(res, dict) and res.get('success') is False:
                err_s = str(res.get('error') or res.get('message') or 'DNS write rejected')
                if is_forwarding_lock_error(err_s) or _is_spaceship_apex_lock(prov_name, '@', err_s):
                    if lock_out is not None:
                        lock_out['lock'] = _make_blocking_lock(prov_name, domain_name, 'forwarding_record_locked', err_s)
                    steps.append({'step': 'lander_a_record', 'status': 'failed', 'detail': err_s[:180]})
                    return
                raise RuntimeError(err_s)
            new_ok.append(str(a_ip))
            steps.append({'step': 'lander_a_record', 'status': 'ok',
                          'detail': f'Record A @ -> {a_ip} pushed via API (added BEFORE cleanup = zero NXDOMAIN)'})
        except Exception as e:
            err_s = str(e)
            if is_forwarding_lock_error(err_s) or _is_spaceship_apex_lock(prov_name, '@', err_s):
                if lock_out is not None:
                    lock_out['lock'] = _make_blocking_lock(prov_name, domain_name, 'forwarding_record_locked', err_s)
                steps.append({'step': 'lander_a_record', 'status': 'failed', 'detail': err_s[:180]})
                return
            steps.append({'step': 'lander_a_record', 'status': 'failed',
                          'detail': f'Failed record A @ -> {a_ip}: {err_s[:140]}'})
    if not new_ok and not cname_www:
        return
    # 2. old A @ outside the plan (after confirming the new ones)
    try:
        existing = adapter.list_dns_records(domain_name).get('records') or []
    except Exception:
        existing = []
    if new_ok:
        for r in existing:
            if not isinstance(r, dict) or str(r.get('type') or '').upper() != 'A':
                continue
            rhost = str(r.get('host') or r.get('name') or '@').strip().lower() or '@'
            rval = str(r.get('value') or r.get('address') or '').strip()
            if rhost in ('@', '', domain_name.lower()) and rval and rval not in new_ok:
                try:
                    rm_res = adapter.remove_dns_record(domain_name, 'A', '@', rval)
                    if isinstance(rm_res, dict) and rm_res.get('success') is False:
                        err_s = str(rm_res.get('error') or rm_res.get('message') or '')
                        if is_forwarding_lock_error(err_s) or _is_spaceship_apex_lock(prov_name, '@', err_s):
                            if lock_out is not None:
                                lock_out['lock'] = _make_blocking_lock(prov_name, domain_name, 'forwarding_record_locked', err_s)
                            steps.append({'step': 'clean_old_web_dns', 'status': 'failed', 'detail': err_s[:180]})
                            return
                    steps.append({'step': 'clean_old_web_dns', 'status': 'ok',
                                  'detail': f'Old A @ record -> {rval} replaced (MX and TXT kept)'})
                except Exception as e:
                    err_s = str(e)
                    if is_forwarding_lock_error(err_s) or _is_spaceship_apex_lock(prov_name, '@', err_s):
                        if lock_out is not None:
                            lock_out['lock'] = _make_blocking_lock(prov_name, domain_name, 'forwarding_record_locked', err_s)
                        steps.append({'step': 'clean_old_web_dns', 'status': 'failed', 'detail': err_s[:180]})
                        return
    # 3. CNAME www
    if cname_www:
        www_vals = [str(r.get('value') or r.get('cname') or '').strip()
                    for r in existing if isinstance(r, dict)
                    and str(r.get('type') or '').upper() == 'CNAME'
                    and str(r.get('host') or r.get('name') or '').strip().lower() == 'www']
        for v in [v for v in www_vals if v and v.rstrip('.') != cname_www]:
            try:
                adapter.remove_dns_record(domain_name, 'CNAME', 'www', v)
                time.sleep(15)  # Spaceship async delete (~10-30 s before re-add)
            except Exception:
                pass
        for attempt in (1, 2):
            try:
                adapter.add_dns_record(domain_name, 'CNAME', 'www', cname_www, 300)
                steps.append({'step': 'lander_cname_record', 'status': 'ok',
                              'detail': f'Record CNAME www -> {cname_www} pushed via API'})
                break
            except Exception as e:
                if attempt == 1 and 'already exists' in str(e).lower():
                    time.sleep(20)  # async delete: retry
                    continue
                steps.append({'step': 'lander_cname_record', 'status': 'failed',
                              'detail': f'Failed record CNAME www -> {cname_www}: {str(e)[:140]}'})


def _adapter_supports_dns_batch(adapter) -> bool:
    """Return True if adapter genuinely supports atomic multi-record DNS batch writes."""
    if adapter is None:
        return False
    if isinstance(adapter, UnstoppableAdapter):
        return True
    if getattr(adapter, 'SUPPORTS_DNS_RECORD_BATCH', False) is True:
        return True
    return callable(getattr(type(adapter), 'add_dns_records_batch', None))


def _push_sovereign_dns_registrar(adapter, domain_name: str, vps_ip: str, provider_label: str, steps: list, lock_out: dict = None) -> bool:
    """Pushes A @ and A www (ttl=600) to the VPS Redirect Engine IP via a
    configured registrar/NS API adapter, cleaning conflicting web records on
    @ and www while preserving MX, TXT, NS, and non-web subdomains."""
    prov = provider_label or (getattr(adapter, 'name', '') or 'registrar')
    if (
        adapter is None
        or isinstance(adapter, ManualAssistedAdapter)
        or not adapter.is_configured()
        or not (hasattr(adapter, 'add_dns_record') or _adapter_supports_dns_batch(adapter))
    ):
        steps.append({
            'step': 'sovereign_dns_manual',
            'status': 'manual',
            'detail': (f'Manual DNS action required ({prov} API unavailable): '
                       f'point A @ and A www records to {vps_ip} (TTL 600).'),
        })
        return False

    is_ud = isinstance(adapter, UnstoppableAdapter) or 'unstoppable' in prov.lower()
    is_ud_real = isinstance(adapter, UnstoppableAdapter) or (type(adapter).__name__ == 'UnstoppableAdapter' and callable(getattr(adapter, '_wait_default_ns_ready', None)))
    ud_post_teardown = is_ud and any(
        isinstance(s, dict)
        and s.get('step') == 'teardown_forwarding'
        and s.get('status') == 'ok'
        and 'unstoppable' in str(s.get('detail') or '').lower()
        for s in (steps or [])
    )
    ud_default_ns_healed = False

    def _ud_sleep_backoff(attempt_idx: int) -> None:
        if os.environ.get('CRM_TEST_MODE') == '1':
            return
        idx = max(0, min(int(attempt_idx), len(UD_TRANSIENT_BACKOFF_SCHEDULE) - 1))
        delay = float(UD_TRANSIENT_BACKOFF_SCHEDULE[idx])
        if delay > 0:
            time.sleep(delay)

    def _ud_autoheal_default_ns_once(err_s: str, exc_obj: Exception = None) -> bool:
        nonlocal ud_default_ns_healed
        if not is_ud or ud_default_ns_healed or getattr(exc_obj, '_ud_default_ns_healed', False):
            return False
        if not is_ud_set_default_hint(err_s):
            return False
        if not hasattr(adapter, 'reset_nameservers_to_default') or not hasattr(adapter, 'list_nameservers'):
            return False
        try:
            ns_info = adapter.list_nameservers(domain_name)
        except Exception:
            return False
        cur_ns_list = ns_info.get('nameservers') if isinstance(ns_info, dict) else None
        if not is_unstoppable_default_nameservers(cur_ns_list):
            return False
        heal_res = adapter.reset_nameservers_to_default(domain_name)
        ud_default_ns_healed = True
        if is_ud_real:
            adapter._wait_default_ns_ready(domain_name)
        else:
            _ud_sleep_backoff(0)
        op_id = heal_res.get('operation_id', '?') if isinstance(heal_res, dict) else '?'
        steps.append({
            'step': 'ud_default_ns_autoheal',
            'status': 'ok',
            'detail': f'Unstoppable default NS auto-healed via set_default (op {op_id})',
        })
        return True

    def _run_ud_op(op_fn):
        if not is_ud:
            try:
                res = op_fn()
                if isinstance(res, dict) and (
                    res.get('mode') == 'MANUAL_ASSISTED'
                    or res.get('success') is False
                    or res.get('error')
                ):
                    return False, None, str(res.get('error') or res.get('message') or 'DNS write rejected')[:220]
                return True, res, None
            except Exception as exc:
                return False, None, str(exc)[:220]

        attempt = 0
        max_retries = 4
        while True:
            try:
                res = op_fn()
                if isinstance(res, dict) and (
                    res.get('mode') == 'MANUAL_ASSISTED'
                    or res.get('success') is False
                    or res.get('error')
                ):
                    err_s = str(res.get('error') or res.get('message') or 'DNS write rejected')
                    if _ud_autoheal_default_ns_once(err_s):
                        continue
                    if attempt < max_retries and (
                        is_ud_concurrent_error(err_s)
                        or (ud_post_teardown and is_ud_post_teardown_lock_error(err_s))
                    ):
                        _ud_sleep_backoff(attempt)
                        attempt += 1
                        continue
                    return False, None, err_s[:220]
                return True, res, None
            except Exception as exc:
                err_s = str(exc)
                if _ud_autoheal_default_ns_once(err_s, exc_obj=exc):
                    continue
                if not getattr(exc, '_ud_retries_exhausted', False) and attempt < max_retries and (
                    is_ud_concurrent_error(err_s)
                    or (ud_post_teardown and is_ud_post_teardown_lock_error(err_s))
                ):
                    _ud_sleep_backoff(attempt)
                    attempt += 1
                    continue
                return False, None, err_s[:220]

    existing = []
    if hasattr(adapter, 'list_dns_records'):
        try:
            existing = adapter.list_dns_records(domain_name).get('records') or []
        except Exception as e:
            if is_ud and _ud_autoheal_default_ns_once(str(e), exc_obj=e):
                try:
                    existing = adapter.list_dns_records(domain_name).get('records') or []
                except Exception as e2:
                    steps.append({
                        'step': 'clean_old_web_dns',
                        'status': 'warning',
                        'detail': f'DNS zone read before sovereign push impossible: {str(e2)[:120]}',
                    })
                    existing = []
            else:
                steps.append({
                    'step': 'clean_old_web_dns',
                    'status': 'warning',
                    'detail': f'DNS zone read before sovereign push impossible: {str(e)[:120]}',
                })
                existing = []

    apex = domain_name.lower()
    apex_hosts = ('@', '', apex)
    www_hosts = ('www', f'www.{apex}')
    removed_count = 0

    def _rec_parts(rec):
        rtype = str(rec.get('type') or '').upper()
        rhost = str(rec.get('host') or rec.get('name') or '@').strip().lower() or '@'
        rval = str(rec.get('value') or rec.get('address') or rec.get('content') or rec.get('data') or '').strip()
        return rtype, rhost, rval

    def _remove_record(rtype, host_arg, rval):
        if is_ud_real:
            return adapter.remove_dns_record(
                domain_name, rtype, host_arg, rval, retry_hosting_lock=ud_post_teardown
            )
        return adapter.remove_dns_record(domain_name, rtype, host_arg, rval)

    # 1. Remove conflicting non-A web records on @ and www (CNAME / URL / FRAME)
    #    before adding A records, never touching MX, TXT, NS, or other subdomains.
    if hasattr(adapter, 'remove_dns_record'):
        for r in existing:
            if not isinstance(r, dict):
                continue
            rtype, rhost, rval = _rec_parts(r)
            if rtype not in ('CNAME', 'URL', 'URL301', 'REDIRECT_301', 'FRAME'):
                continue
            if rhost not in apex_hosts + www_hosts or not rval:
                continue
            host_arg = 'www' if rhost in www_hosts else '@'
            rm_ok, _rm_res, err_s = _run_ud_op(lambda rt=rtype, ha=host_arg, rv=rval: _remove_record(rt, ha, rv))
            if not rm_ok and err_s:
                if is_forwarding_lock_error(err_s) or _is_spaceship_apex_lock(prov, host_arg, err_s):
                    if lock_out is not None:
                        lock_out['lock'] = _make_blocking_lock(prov, domain_name, 'forwarding_record_locked', err_s)
                    steps.append({'step': 'clean_old_web_dns', 'status': 'failed', 'detail': err_s[:180]})
                    return False
                continue
            removed_count += 1

    def _add_a(host_arg):
        def _call():
            if is_ud_real:
                return adapter.add_dns_record(
                    domain_name, 'A', host_arg, vps_ip, 600, retry_hosting_lock=ud_post_teardown
                )
            return adapter.add_dns_record(domain_name, 'A', host_arg, vps_ip, 600)
        ok, _res, err = _run_ud_op(_call)
        return ok, err

    # 2. Push A @ and A www (ttl=600): single atomic batch when supported (eliminates UD CONCURRENT_OPERATION)
    apex_ok = False
    www_ok = False
    apex_err = None
    www_err = None
    if _adapter_supports_dns_batch(adapter):
        batch_records = [
            {'type': 'A', 'host': '@', 'value': vps_ip, 'ttl': 600},
            {'type': 'A', 'host': 'www', 'value': vps_ip, 'ttl': 600},
        ]

        def _call_batch():
            if is_ud_real:
                return adapter.add_dns_records_batch(
                    domain_name, batch_records, retry_hosting_lock=ud_post_teardown
                )
            return adapter.add_dns_records_batch(domain_name, batch_records)

        batch_ok, _batch_res, batch_err = _run_ud_op(_call_batch)
        if batch_ok:
            apex_ok = True
            www_ok = True
            steps.append({
                'step': 'sovereign_a_apex',
                'status': 'ok',
                'detail': f'Record A @ -> {vps_ip} (TTL 600) pushed via {prov} API (atomic batch)',
            })
            steps.append({
                'step': 'sovereign_a_www',
                'status': 'ok',
                'detail': f'Record A www -> {vps_ip} (TTL 600) pushed via {prov} API (atomic batch)',
            })
        else:
            apex_err = batch_err
            www_err = batch_err
            if batch_err and (is_forwarding_lock_error(batch_err) or _is_spaceship_apex_lock(prov, '@', batch_err)):
                if lock_out is not None:
                    lock_out['lock'] = _make_blocking_lock(prov, domain_name, 'forwarding_record_locked', batch_err)
                steps.append({'step': 'sovereign_a_apex', 'status': 'failed', 'detail': batch_err[:180]})
                return False
    else:
        apex_ok, apex_err = _add_a('@')
        if not apex_ok and apex_err and (is_forwarding_lock_error(apex_err) or _is_spaceship_apex_lock(prov, '@', apex_err)):
            if lock_out is not None:
                lock_out['lock'] = _make_blocking_lock(prov, domain_name, 'forwarding_record_locked', apex_err)
            steps.append({'step': 'sovereign_a_apex', 'status': 'failed', 'detail': apex_err[:180]})
            return False
        if apex_ok:
            steps.append({
                'step': 'sovereign_a_apex',
                'status': 'ok',
                'detail': f'Record A @ -> {vps_ip} (TTL 600) pushed via {prov} API',
            })
        www_ok, www_err = _add_a('www')
        if not www_ok and www_err and is_forwarding_lock_error(www_err):
            if lock_out is not None:
                lock_out['lock'] = _make_blocking_lock(prov, domain_name, 'forwarding_record_locked', www_err)
            steps.append({'step': 'sovereign_a_www', 'status': 'failed', 'detail': www_err[:180]})
            return False
        if www_ok:
            steps.append({
                'step': 'sovereign_a_www',
                'status': 'ok',
                'detail': f'Record A www -> {vps_ip} (TTL 600) pushed via {prov} API',
            })

    # 3. Post-cleanup stale A records on @ and www (zero NXDOMAIN window)
    if hasattr(adapter, 'remove_dns_record'):
        for r in existing:
            if not isinstance(r, dict):
                continue
            rtype, rhost, rval = _rec_parts(r)
            if rtype != 'A' or not rval or rval == vps_ip:
                continue
            if rhost in apex_hosts and apex_ok:
                rm_ok, _rm_res, err_s = _run_ud_op(lambda rv=rval: _remove_record('A', '@', rv))
                if not rm_ok and err_s:
                    if is_forwarding_lock_error(err_s) or _is_spaceship_apex_lock(prov, '@', err_s):
                        if lock_out is not None:
                            lock_out['lock'] = _make_blocking_lock(prov, domain_name, 'forwarding_record_locked', err_s)
                        steps.append({'step': 'clean_old_web_dns', 'status': 'failed', 'detail': err_s[:180]})
                        return False
                    continue
                removed_count += 1
            elif rhost in www_hosts and www_ok:
                rm_ok, _rm_res, _err_s = _run_ud_op(lambda rv=rval: _remove_record('A', 'www', rv))
                if rm_ok:
                    removed_count += 1

    if removed_count > 0:
        steps.append({
            'step': 'clean_old_web_dns',
            'status': 'ok',
            'detail': f'{removed_count} conflicting web record(s) removed on @/www (MX, TXT and NS preserved)',
        })

    if apex_ok and www_ok:
        return True

    errs = []
    if not apex_ok:
        errs.append(f'A @: {apex_err or "failed"}')
    if not www_ok:
        errs.append(f'A www: {www_err or "failed"}')
    steps.append({
        'step': 'sovereign_dns_manual',
        'status': 'manual',
        'detail': (f'Automatic DNS push via {prov} failed ({"; ".join(errs)}). '
                   f'Manual DNS action required: point A @ and A www to {vps_ip} (TTL 600).'),
    })
    return False


def _push_sovereign_dns_cloudflare(domain_name: str, vps_ip: str, steps: list) -> bool:
    """Legacy helper retained for compatibility; Cloudflare domains never receive sales landers."""
    steps.append({
        'step': 'cloudflare_guard',
        'status': 'failed',
        'detail': f'Forbidden: {domain_name} is on Cloudflare (active website, sales lander disabled).',
    })
    return False


def _build_lander_result(
    ok: bool,
    domain_name: str,
    lander: str,
    *,
    lander_status: str,
    strategy: str = 'dns_safe',
    https_mode: str = 'none',
    blocking_lock: dict = None,
    steps: list = None,
    error: str = None,
    http_status: int = 200,
    dns_configured: bool = False,
    catchall_disabled_warning: str = '',
    catchall_status: str = None,
    base_nameservers: str = None,
    current_nameservers: str = None,
    display: dict = None,
    warning: str = '',
    code: str = None,
    preflight_warnings: list = None,
) -> dict:
    disp = display if isinstance(display, dict) else {}
    out = {
        'ok': bool(ok),
        'error': error,
        'http_status': int(http_status),
        'domain': domain_name,
        'lander': lander,
        'lander_status': lander_status,
        'strategy': strategy,
        'https_mode': https_mode,
        'commission_note': SALES_LANDER_COMMISSION_NOTES.get(lander, ''),
        'blocking_lock': blocking_lock,
        'steps': steps if steps is not None else [],
        'dns_configured': bool(dns_configured),
        'catchall_disabled_warning': catchall_disabled_warning or '',
        'lander_delivery_mode': disp.get('lander_delivery_mode', ''),
        'lander_ns_provider': disp.get('lander_ns_provider', ''),
        'lander_active_label': disp.get('lander_active_label', ''),
        'catchall_impacted_by_ns': bool(disp.get('catchall_impacted_by_ns', False)),
    }
    if warning:
        out['warning'] = warning
    if code:
        out['code'] = code
    if preflight_warnings:
        out['preflight_warnings'] = list(preflight_warnings)
    if catchall_status is not None:
        out['catchall_status'] = catchall_status
    if base_nameservers is not None:
        out['base_nameservers'] = base_nameservers
    if current_nameservers is not None:
        out['current_nameservers'] = current_nameservers
    return out


def _maybe_detach_caprover_for_domain(prev_lander: str, target_lander: str, domain_name: str, steps: list) -> None:
    """Detach domain + www from CapRover App 2 when leaving the sovereign lander."""
    if prev_lander != 'sovereign' or target_lander == 'sovereign':
        return
    if not CAPROVER.is_configured():
        return
    try:
        det = CAPROVER.detach_domain(domain_name, include_www=True)
        if det.get('success'):
            steps.append({
                'step': 'caprover_detach',
                'status': 'ok',
                'detail': f"CapRover custom domains detached from '{det.get('app_name')}' ({domain_name}, www.{domain_name}).",
            })
        else:
            steps.append({
                'step': 'caprover_detach',
                'status': 'warning',
                'detail': f"CapRover detach warning: {str(det.get('error') or 'failed')[:140]}",
            })
    except Exception as exc:
        steps.append({
            'step': 'caprover_detach',
            'status': 'warning',
            'detail': f"CapRover detach failed: {str(exc)[:140]}",
        })


def _collect_ns_takeover_preflight_warnings(adapter, domain_name: str, registrar_name: str = '') -> list:
    """Inspects existing DNS records (best-effort) before ns_takeover and returns non-blocking warnings
    for active email (MX/SPF/DKIM/DMARC), non-parked subdomains, and Namecheap URL forwarding."""
    if adapter is None or not hasattr(adapter, 'list_dns_records'):
        return []
    try:
        recs = (adapter.list_dns_records(domain_name) or {}).get('records') or []
    except Exception:
        return []
    clean = str(domain_name or '').strip().lower()
    reg_low = str(registrar_name or '').strip().lower()
    has_mail = False
    subdomains = []
    nc_fwds = 0
    apex_hosts = {'', '@', clean, 'www', f'www.{clean}'}
    for r in recs:
        if not isinstance(r, dict):
            continue
        rtype = str(r.get('type') or '').strip().upper()
        host = str(r.get('host') or r.get('name') or '@').strip().lower() or '@'
        val = str(r.get('value') or r.get('address') or r.get('exchange') or r.get('content') or '').strip().lower()
        if rtype == 'MX':
            has_mail = True
        elif rtype == 'TXT' and (
            'v=spf1' in val or 'v=dmarc1' in val or 'v=dkim1' in val
            or '_dmarc' in host or '_domainkey' in host
        ):
            has_mail = True
        elif rtype in ('A', 'AAAA', 'CNAME') and host not in apex_hosts:
            if host not in subdomains:
                subdomains.append(host)
        elif 'namecheap' in reg_low and rtype in ('URL', 'URL301', 'FRAME'):
            nc_fwds += 1

    warnings = []
    if has_mail:
        warnings.append(
            f'Pre-flight warning: active email records (MX/SPF/DKIM/DMARC) detected on {clean}; '
            'NS takeover will suspend mail delivery until base nameservers are restored.'
        )
    if subdomains:
        warnings.append(
            f'Pre-flight warning: non-parked subdomain record(s) ({", ".join(subdomains[:5])}) '
            f'detected on {clean}; NS takeover will break subdomain resolution.'
        )
    if nc_fwds:
        warnings.append(
            f'Pre-flight warning: {nc_fwds} active Namecheap forwarding rule(s) (URL/URL301/FRAME) '
            'detected; setCustom will disable URL and email forwarding until BasicDNS is restored.'
        )
    return warnings


def _append_spaceship_sellerhub_ssl_warning(cursor, domain_name: str, steps: list) -> str:
    """Emits an explicit warning if Spaceship lander is applied while SellerHub mirror is not onsale."""
    sh_row = cursor.execute(
        "SELECT status FROM sellerhub_sync WHERE lower(domain_name) = ?",
        (domain_name,),
    ).fetchone()
    sh_status = (sh_row['status'] or '').strip().lower() if sh_row else ''
    if sh_status == 'onsale':
        return ''
    status_label = sh_status or 'not listed'
    warn_msg = (
        f"Spaceship edge requires a verified SellerHub listing (status 'onsale') before issuing the SSL "
        f"certificate and serving the lander (current SellerHub mirror status for {domain_name}: '{status_label}'). "
        f"Note: status 'onSale' alone is not enough - verify that the \"For Sale Page\" toggle is ON in the "
        f"Spaceship SellerHub UI (not exposed by Spaceship public REST v1 API; only controllable via the "
        f"SellerHub UI or Spaceship MCP marketplace_listing_update with OAuth). "
        f"Until enabled, HTTPS probes can fail with a TLS alert or ERR_EMPTY_RESPONSE; or switch to "
        f"Sovereign Lander (VPS, White-Label) (0% commission) as a 100% automatic HTTPS alternative."
    )
    steps.append({'step': 'sellerhub_ssl_warning', 'status': 'warning', 'detail': warn_msg})
    return warn_msg


def _apply_sales_lander_v2(conn, domain: dict, lander_key: str, *, strategy: str = 'dns_safe', allow_ns_change: bool = False) -> dict:
    """5-phase Sales Lander Engine:
      Phase 0: Pre-Flight (validation, strict Cloudflare 403 block, ns_takeover opt-in/lock, TLD, Atom Premium)
      Phase 1: Teardown / Unlock Forwarding across 6 registrars (Fail Loud on unremovable lock)
      Phase 2: Apply (anti-NXDOMAIN DNS writes, URL forwarding, or explicit ns_takeover)
      Phase 3: Marketplace Sync
      Phase 4: Persist, Audit & Structured Contract Return
    """
    cursor = conn.cursor()
    domain_id = domain['id']
    domain_name = str(domain['domain_name'] or '').strip().lower()
    lk = (lander_key or 'none').strip().lower()
    strat = (strategy or 'dns_safe').strip().lower()
    prev_lander = str(domain.get('sales_lander') or '').strip().lower()

    # --- Phase 0: Pre-Flight ---
    if lk not in SALES_LANDER_KEYS:
        return _build_lander_result(
            False, domain_name, lk,
            lander_status='error', strategy=strat, http_status=400,
            error=f'Unknown sales lander: {lk}',
        )
    if strat not in ('dns_safe', 'ns_takeover'):
        return _build_lander_result(
            False, domain_name, lk,
            lander_status='error', strategy=strat, http_status=400,
            error=f'Invalid lander strategy: {strat} (expected dns_safe or ns_takeover)',
        )

    # Strict Cloudflare guard: dns_safe Sales Landers are ALWAYS blocked (403)
    # on Cloudflare zones, even if ns_locked=0 or records_unlocked=1.
    # ns_takeover is allowed ONLY when DB knows the CF zone AND ns_locked=0.
    _, is_on_cf = _cloudflare_locked(cursor, domain_id)
    lock_row = cursor.execute(
        "SELECT ns_locked, records_unlocked, base_nameservers, dns_provider, current_nameservers FROM domains WHERE id = ?",
        (domain_id,),
    ).fetchone()
    ns_locked_flag = int((lock_row['ns_locked'] if lock_row else domain.get('ns_locked')) or 0) == 1
    if is_on_cf:
        lock_ns_list = [n.strip() for n in ((lock_row['current_nameservers'] if lock_row else domain.get('current_nameservers')) or '').split(',') if n.strip()]
        db_known_cf = (((lock_row['dns_provider'] if lock_row else domain.get('dns_provider')) or '').strip().lower() == 'cloudflare') or RegistrarManager.is_cloudflare_ns(lock_ns_list)
        if strat != 'ns_takeover' or not db_known_cf or ns_locked_flag:
            cf_step = {
                'step': 'cloudflare_guard',
                'status': 'failed',
                'detail': f'Forbidden: {domain_name} is an active website on Cloudflare. Sales landers in {strat} mode are blocked.',
            }
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='blocked_cloudflare', strategy=strat, https_mode='none',
                steps=[cf_step], http_status=403,
                error=f'Forbidden: {domain_name} is on Cloudflare (active website, sales lander forbidden).',
            )
    atom_prem_active = _is_atom_premium_active(cursor, domain_name)

    if strat == 'ns_takeover':
        if not allow_ns_change:
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='blocked_ns_opt_in_required', strategy=strat, http_status=400,
                steps=[{'step': 'ns_takeover_guard', 'status': 'failed',
                        'detail': 'ns_takeover requires explicit allow_ns_change=True confirmation.'}],
                error='ns_takeover requires explicit allow_ns_change=True opt-in.',
            )
        if ns_locked_flag:
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='blocked_ns_locked', strategy=strat, http_status=403,
                steps=[{'step': 'ns_takeover_guard', 'status': 'failed',
                        'detail': f'Nameservers are locked (ns_locked=1) on {domain_name}.'}],
                error=f'Forbidden: nameservers are locked (ns_locked=1) on {domain_name}.',
            )
        if atom_prem_active and lk != 'atom':
            msg_prem = (
                f'ERR_EXCLUSIVE_NS_LOCK: {domain_name} has an active Atom Premium listing and must remain on '
                f'ns1.atom.com / ns2.atom.com until a 30-day manual removal notice completes on the Atom dashboard.'
            )
            audit_dns(
                conn, domain_id, 'sales_lander_blocked', domain.get('registrar') or 'Registrar',
                {'lander': lk, 'strategy': strat, 'reason': 'exclusive_ns_lock'},
                'blocked',
            )
            conn.commit()
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='blocked_atom_premium_exclusive_lock', strategy=strat, http_status=409,
                code='exclusive_ns_lock',
                steps=[{'step': 'atom_premium_exclusive_guard', 'status': 'failed', 'detail': msg_prem}],
                error=msg_prem,
            )
        if lk not in NS_TAKEOVER_PRESETS:
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='error', strategy=strat, http_status=400,
                steps=[{'step': 'ns_takeover_guard', 'status': 'failed',
                        'detail': f'No authoritative parking NS preset for lander {lk}.'}],
                error=f'ns_takeover is not supported for lander: {lk}',
            )
        reg_low_p0 = (domain.get('registrar') or '').strip().lower()
        if lk == 'dynadot' and 'dynadot' not in reg_low_p0:
            msg_dy = f'Dynadot NS takeover is only allowed on Dynadot-registered domains (current registrar: {domain.get("registrar") or "unknown"}).'
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='blocked_registrar_mismatch', strategy=strat, http_status=400,
                steps=[{'step': 'ns_takeover_guard', 'status': 'failed', 'detail': msg_dy}],
                error=msg_dy,
            )
        if lk == 'unstoppable' and 'unstoppable' not in reg_low_p0:
            msg_ud = f'Unstoppable Domains NS takeover is only allowed on Unstoppable Domains-registered domains (current registrar: {domain.get("registrar") or "unknown"}).'
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='blocked_registrar_mismatch', strategy=strat, http_status=400,
                steps=[{'step': 'ns_takeover_guard', 'status': 'failed', 'detail': msg_ud}],
                error=msg_ud,
            )

    if lk == 'unstoppable':
        tld_ok, tld_err = _is_ud_tld_supported(domain_name, conn=conn)
        if not tld_ok:
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='blocked_unsupported_tld', strategy=strat, http_status=422,
                steps=[{'step': 'unstoppable_tld_guard', 'status': 'failed', 'detail': tld_err}],
                error=tld_err,
            )

    is_atom_premium = False
    if lk == 'atom':
        at_row = cursor.execute(
            "SELECT listing_type FROM atom_sync WHERE domain_name = ?",
            (domain_name,),
        ).fetchone()
        is_atom_premium = bool(at_row and str(at_row['listing_type'] or '').strip().lower() == 'premium')
        if is_atom_premium and strat != 'ns_takeover':
            msg = (
                f'{domain_name} has an Atom Premium listing: Atom requires authoritative '
                'nameservers ns1.atom.com / ns2.atom.com (retry with strategy="ns_takeover" '
                'and allow_ns_change=True). Note: removing an Atom Premium listing requires '
                'a 30-day manual removal notice on the Atom dashboard.'
            )
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='blocked_atom_premium_ns_required', strategy=strat, http_status=409,
                steps=[{'step': 'atom_premium_guard', 'status': 'failed', 'detail': msg}],
                error=msg,
            )

    steps = []
    registrar_name = (domain.get('registrar') or '').strip()
    reg_low = registrar_name.lower()
    reg_adapter = RegistrarManager.get_adapter(registrar_name)

    # Resolve authoritative DNS provider (active NS wins over registrar label for DNS record/forwarding ops).
    txt_route, route_provider, _ = _resolve_txt_push_route(cursor, domain_id, registrar_name)
    dns_provider_name = route_provider if (txt_route == 'registrar' and route_provider) else registrar_name
    dns_adapter = RegistrarManager.get_adapter(dns_provider_name) if (
        route_provider and route_provider.strip().lower() != reg_low
    ) else reg_adapter
    dns_prov_low = (dns_provider_name or getattr(dns_adapter, 'name', '') or '').strip().lower()

    def _adapter_api_ok(adp):
        if adp is None or isinstance(adp, ManualAssistedAdapter) or not adp.is_configured():
            return False, {'status': 'not_configured'}
        try:
            st = adp.check_api_status()
            if isinstance(st, dict):
                return st.get('status') == 'ok', st
        except Exception as exc:
            return False, {'status': 'error', 'message': str(exc)[:140]}
        return True, {'status': 'ok'}

    dns_api_ok, dns_api_status = _adapter_api_ok(dns_adapter)
    reg_api_ok, reg_api_status = _adapter_api_ok(reg_adapter)
    if reg_adapter is dns_adapter:
        cur_ns, _ = _live_ns(domain, reg_adapter)
    else:
        cur_ns = [n.strip() for n in (domain.get('current_nameservers') or '').split(',') if n.strip()]

    # Auto-heal parking / foreign-registrar NS BEFORE Phase 1 & Phase 2 (dns_safe only).
    needs_ns_heal, heal_kind, heal_src = _is_parking_or_foreign_ns(cur_ns, registrar_name)
    if needs_ns_heal and strat == 'dns_safe' and lk != 'none':
        if atom_prem_active and lk != 'atom':
            msg_prem = (
                f'ERR_EXCLUSIVE_NS_LOCK: {domain_name} has an active Atom Premium listing and must remain on '
                f'ns1.atom.com / ns2.atom.com until a 30-day manual removal notice completes on the Atom dashboard.'
            )
            audit_dns(
                conn, domain_id, 'sales_lander_blocked', registrar_name or 'Registrar',
                {'lander': lk, 'strategy': strat, 'reason': 'exclusive_ns_lock', 'active_ns_source': heal_src},
                'blocked',
            )
            conn.commit()
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='blocked_atom_premium_exclusive_lock', strategy=strat, http_status=409,
                code='exclusive_ns_lock',
                steps=[{'step': 'atom_premium_exclusive_guard', 'status': 'failed', 'detail': msg_prem}],
                error=msg_prem,
            )
        if ns_locked_flag:
            msg_lk = (
                f'Forbidden: nameservers are locked (ns_locked=1) on {domain_name} '
                f'(currently on {heal_src or "external NS"}). Unlock NS first to restore '
                f'{registrar_name or "registrar"} DNS before switching lander.'
            )
            audit_dns(
                conn, domain_id, 'sales_lander_blocked', registrar_name or 'Registrar',
                {'lander': lk, 'strategy': strat, 'reason': 'ns_locked', 'active_ns_source': heal_src},
                'blocked',
            )
            conn.commit()
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='blocked_ns_locked', strategy=strat, http_status=403,
                steps=[{'step': 'ns_autoheal_guard', 'status': 'failed', 'detail': msg_lk}],
                error=msg_lk,
            )
        restored_ok, restored_ns, restore_note = _restore_to_base_ns(
            conn, domain, reg_adapter, reg_api_status, steps
        )
        if restored_ok:
            if restored_ns:
                cur_ns = list(restored_ns)
            domain = dict(domain)
            domain['current_nameservers'] = ','.join(cur_ns)
            dns_provider_name = registrar_name
            dns_adapter = reg_adapter
            dns_api_ok = reg_api_ok
            dns_api_status = reg_api_status
            dns_prov_low = reg_low
            txt_route = 'registrar' if reg_api_ok else 'manual'
            if registrar_name:
                cursor.execute(
                    "UPDATE domains SET dns_provider = ? WHERE id = ? "
                    "AND lower(COALESCE(dns_provider, '')) != 'cloudflare'",
                    (registrar_name, domain_id),
                )
                conn.commit()
        elif restore_note in ('manual_required', 'no_base'):
            cur_ns_str = ','.join(cur_ns)
            disp_man = _resolve_sales_lander_display({
                'registrar': registrar_name,
                'dns_provider': domain.get('dns_provider'),
                'current_nameservers': cur_ns_str,
                'sales_lander': domain.get('sales_lander') or '',
            })
            return _build_lander_result(
                True, domain_name, lk,
                lander_status='manual_required', strategy=strat, https_mode='manual_required',
                steps=steps, http_status=200, dns_configured=False,
                current_nameservers=cur_ns_str,
                base_nameservers=(lock_row['base_nameservers'] if lock_row else domain.get('base_nameservers')) or '',
                display=disp_man,
            )
        else:
            err_msg = f'Failed to restore {registrar_name or "registrar"} nameservers from {heal_src or "parking NS"} ({restore_note}).'
            audit_dns(
                conn, domain_id, 'sales_lander_error', registrar_name or 'Registrar',
                {'lander': lk, 'strategy': strat, 'restore_note': restore_note, 'source': heal_src},
                'error',
            )
            conn.commit()
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='error', strategy=strat, https_mode='none',
                steps=steps, error=err_msg, http_status=400, dns_configured=False,
            )

    # --- Phase 1: Teardown / Unlock Forwarding ---
    if dns_api_ok and strat == 'dns_safe':
        unlocked, blocking_lock = _teardown_registrar_forwarding(
            dns_adapter, domain_name, dns_provider_name, steps, target_lander=lk
        )
        if not unlocked:
            err_detail = (blocking_lock or {}).get('manual_action') or (blocking_lock or {}).get('error') or 'Forwarding lock prevents DNS update'
            audit_dns(
                conn, domain_id, 'sales_lander_blocked', dns_provider_name or registrar_name,
                {'lander': lk, 'strategy': strat, 'blocking_lock': blocking_lock}, 'blocked',
            )
            conn.commit()
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='blocked_forwarding_lock', strategy=strat, https_mode='none',
                blocking_lock=blocking_lock, steps=steps, error=err_detail, http_status=409,
                dns_configured=False,
            )

    # --- Phase 2: Apply ---
    if lk == 'none':
        lock_box = {}
        if dns_api_ok:
            _clean_web_a_cname_records(dns_adapter, domain_name, steps, lock_out=lock_box)
        if lock_box.get('lock'):
            lock = lock_box['lock']
            audit_dns(
                conn, domain_id, 'sales_lander_blocked', dns_provider_name or registrar_name,
                {'lander': 'none', 'strategy': strat, 'blocking_lock': lock}, 'blocked',
            )
            conn.commit()
            return _build_lander_result(
                False, domain_name, 'none',
                lander_status='blocked_forwarding_lock', strategy=strat, https_mode='none',
                blocking_lock=lock, steps=steps, error=lock.get('manual_action') or lock.get('error'),
                http_status=409, dns_configured=False,
            )
        _maybe_detach_caprover_for_domain(prev_lander, 'none', domain_name, steps)
        cursor.execute("UPDATE domains SET sales_lander = '', landing_page_url = '' WHERE id = ?", (domain_id,))
        audit_dns(conn, domain_id, 'sales_lander_cleared', dns_provider_name or registrar_name, {'lander': 'none'}, 'success')
        conn.commit()
        row_none = cursor.execute(
            "SELECT registrar, dns_provider, current_nameservers, base_nameservers, sales_lander, catchall_status FROM domains WHERE id = ?",
            (domain_id,),
        ).fetchone()
        disp_none = _resolve_sales_lander_display(row_none or {'registrar': registrar_name, 'sales_lander': '', 'current_nameservers': ','.join(cur_ns)})
        return _build_lander_result(
            True, domain_name, 'none',
            lander_status='cleared', strategy=strat, https_mode='none',
            steps=steps, http_status=200, dns_configured=False,
            display=disp_none,
            current_nameservers=(row_none['current_nameservers'] if row_none else ','.join(cur_ns)) or '',
            base_nameservers=(row_none['base_nameservers'] if row_none else '') or '',
            catchall_status=(row_none['catchall_status'] if row_none else None),
        )

    # Explicit NS Takeover path
    if strat == 'ns_takeover':
        preset_ns = list(NS_TAKEOVER_PRESETS[lk])
        existing_base = (lock_row['base_nameservers'] if lock_row else domain.get('base_nameservers')) or ''
        cur_ns_for_base = cur_ns or [n.strip() for n in (domain.get('current_nameservers') or '').split(',') if n.strip()]
        saved_base_str = existing_base.strip()
        if not saved_base_str and cur_ns_for_base and not _parking_marketplace(cur_ns_for_base) and not _detect_ns_lander_provider(cur_ns_for_base, registrar_name):
            saved_base_str = ','.join(cur_ns_for_base)
            cursor.execute(
                "UPDATE domains SET base_nameservers = ? WHERE id = ?",
                (saved_base_str, domain_id),
            )
            steps.append({
                'step': 'base_ns_saved',
                'status': 'ok',
                'detail': f'Original nameservers saved for 1-click restore: {saved_base_str}',
            })
        prev_ca = str(domain.get('catchall_status') or '').strip()
        has_ext_ud = _has_active_external_unstoppable_listing(
            cursor, domain_name, registrar_name, domain.get('marketplaces') or ''
        )
        pf_adapter = dns_adapter if dns_api_ok else (reg_adapter if reg_api_ok else None)
        preflight_warnings = _collect_ns_takeover_preflight_warnings(pf_adapter, domain_name, registrar_name)
        if preflight_warnings:
            steps.append({
                'step': 'preflight_warnings',
                'status': 'warning',
                'detail': ' | '.join(preflight_warnings),
            })
        pushed_ns, ns_err = _push_ns(domain, reg_adapter, preset_ns, reg_api_status, steps, 'ns_takeover')
        if pushed_ns:
            _maybe_detach_caprover_for_domain(prev_lander, lk, domain_name, steps)
            lander_url = f'https://{domain_name}'
            mkt = set(m.strip() for m in (domain.get('marketplaces') or '').split(',') if m.strip())
            mkt.add(lk)
            ns_csv = ','.join(preset_ns)
            cur_dns_prov = (lock_row['dns_provider'] if lock_row else domain.get('dns_provider')) or ''
            new_dns_prov = (
                _non_cf_provider_for_ns(preset_ns, registrar_name)
                if cur_dns_prov.strip().lower() == 'cloudflare'
                else cur_dns_prov
            )
            disp_after = _resolve_sales_lander_display({
                'registrar': registrar_name,
                'dns_provider': new_dns_prov,
                'current_nameservers': ns_csv,
                'sales_lander': lk,
            })
            ca_warn = ''
            new_ca_status = prev_ca
            if disp_after['catchall_impacted_by_ns']:
                new_ca_status = 'Disabled'
                ca_warn = _build_catchall_disabled_warning(
                    domain_name, lk, preset_ns, prev_ca, saved_base_str,
                    has_external_unstoppable=has_ext_ud,
                )
                cursor.execute(
                    "UPDATE domains SET current_nameservers = ?, dns_provider = ?, sales_lander = ?, landing_page_url = ?, "
                    "marketplaces = ?, dns_configured = 1, catchall_status = ? WHERE id = ?",
                    (ns_csv, new_dns_prov, lk, lander_url, ','.join(sorted(mkt)), new_ca_status, domain_id),
                )
                steps.append({
                    'step': 'catchall_disabled_by_ns',
                    'status': 'warning',
                    'detail': ca_warn,
                })
            else:
                cursor.execute(
                    "UPDATE domains SET current_nameservers = ?, dns_provider = ?, sales_lander = ?, landing_page_url = ?, "
                    "marketplaces = ?, dns_configured = 1 WHERE id = ?",
                    (ns_csv, new_dns_prov, lk, lander_url, ','.join(sorted(mkt)), domain_id),
                )
            audit_dns(
                conn, domain_id, 'sales_lander_ns_takeover', registrar_name,
                {'lander': lk, 'nameservers': preset_ns, 'strategy': strat,
                 'catchall_disabled': bool(ca_warn), 'base_nameservers': saved_base_str}, 'success',
            )
            conn.commit()
            return _build_lander_result(
                True, domain_name, lk,
                lander_status='applied', strategy=strat, https_mode='ns_takeover_ssl',
                steps=steps, http_status=200, dns_configured=True,
                catchall_disabled_warning=ca_warn,
                catchall_status=new_ca_status,
                base_nameservers=saved_base_str,
                current_nameservers=ns_csv,
                display=disp_after,
                warning=(_append_spaceship_sellerhub_ssl_warning(cursor, domain_name, steps) if lk == 'spaceship' else ''),
                preflight_warnings=preflight_warnings,
            )
        if reg_api_ok and ns_err:
            audit_dns(
                conn, domain_id, 'sales_lander_ns_takeover', registrar_name,
                {'lander': lk, 'nameservers': preset_ns, 'error': ns_err[:180]}, 'error',
            )
            conn.commit()
            return _build_lander_result(
                False, domain_name, lk,
                lander_status='error', strategy=strat, https_mode='none',
                steps=steps, error=f'NS takeover failed: {ns_err[:180]}', http_status=400,
                dns_configured=False,
            )
        cursor.execute(
            "UPDATE domains SET sales_lander = ?, landing_page_url = ? WHERE id = ?",
            (lk, _build_lander_redirect_url(lk, domain_name, conn=conn) or '', domain_id),
        )
        audit_dns(
            conn, domain_id, 'sales_lander_ns_takeover', registrar_name,
            {'lander': lk, 'nameservers': preset_ns, 'strategy': strat}, 'manual',
        )
        conn.commit()
        cur_ns_str = ','.join(cur_ns_for_base)
        disp_manual = _resolve_sales_lander_display({
            'registrar': registrar_name,
            'dns_provider': domain.get('dns_provider'),
            'current_nameservers': cur_ns_str,
            'sales_lander': lk,
        })
        disp_target = _resolve_sales_lander_display({
            'registrar': registrar_name,
            'dns_provider': domain.get('dns_provider'),
            'current_nameservers': ','.join(preset_ns),
            'sales_lander': lk,
        })
        manual_warn = (
            _build_catchall_disabled_warning(
                domain_name, lk, preset_ns, prev_ca, saved_base_str,
                has_external_unstoppable=has_ext_ud,
            )
            if disp_target['catchall_impacted_by_ns'] else ''
        )
        return _build_lander_result(
            True, domain_name, lk,
            lander_status='manual_required', strategy=strat, https_mode='manual_required',
            steps=steps, http_status=200, dns_configured=False,
            catchall_disabled_warning=manual_warn,
            catchall_status=prev_ca,
            base_nameservers=saved_base_str,
            current_nameservers=cur_ns_str,
            display=disp_manual,
            preflight_warnings=preflight_warnings,
        )

    # Sovereign VPS lander (non-Cloudflare only)
    if lk == 'sovereign':
        vps_ip, vps_source = _resolve_sovereign_vps_ip(conn=conn)
        dns_pushed = False
        lock_box = {}
        if not vps_ip:
            steps.append({
                'step': 'sovereign_dns_manual',
                'status': 'manual',
                'detail': (
                    'Manual DNS action required: no valid public VPS Redirect Engine IPv4 is configured '
                    '(set it in Settings -> White-Label Storefront or REDIRECT_ENGINE_PUBLIC_IP). '
                    'Point apex (@) and www A records to your VPS Redirect Engine IP.'
                ),
            })
        elif txt_route == 'registrar' or dns_api_ok:
            dns_pushed = _push_sovereign_dns_registrar(
                dns_adapter, domain_name, vps_ip, dns_provider_name or registrar_name, steps, lock_out=lock_box
            )
        else:
            steps.append({
                'step': 'sovereign_dns_manual',
                'status': 'manual',
                'detail': (
                    f'Manual DNS action required ({registrar_name or "registrar API not configured"}): '
                    f'point A @ and A www records to {vps_ip} (TTL 600).'
                ),
            })

        if lock_box.get('lock'):
            lock = lock_box['lock']
            audit_dns(
                conn, domain_id, 'sales_lander_blocked', dns_provider_name or registrar_name,
                {'lander': 'sovereign', 'strategy': strat, 'blocking_lock': lock}, 'blocked',
            )
            conn.commit()
            return _build_lander_result(
                False, domain_name, 'sovereign',
                lander_status='blocked_forwarding_lock', strategy=strat, https_mode='none',
                blocking_lock=lock, steps=steps, error=lock.get('manual_action') or lock.get('error'),
                http_status=409, dns_configured=False,
            )

        caprover_status = None
        if dns_pushed and CAPROVER.is_configured():
            try:
                cap_res = CAPROVER.provision_domain(domain_name, include_www=True)
                caprover_status = cap_res.get('status')
                if cap_res.get('attached'):
                    steps.append({
                        'step': 'caprover_attach',
                        'status': 'ok',
                        'detail': (
                            f"CapRover custom domains attached on '{cap_res.get('app_name')}' "
                            f"({domain_name}, www.{domain_name})."
                        ),
                    })
                    if cap_res.get('ssl_pending'):
                        steps.append({
                            'step': 'caprover_ssl',
                            'status': 'ssl_pending',
                            'detail': (
                                f"CapRover SSL pending DNS propagation (ssl_pending) for "
                                f"{domain_name} + www.{domain_name}."
                            ),
                        })
                    elif cap_res.get('ssl_enabled'):
                        steps.append({
                            'step': 'caprover_ssl',
                            'status': 'ok',
                            'detail': f"CapRover Let's Encrypt SSL enabled for {domain_name} + www.{domain_name}.",
                        })
                    else:
                        steps.append({
                            'step': 'caprover_ssl',
                            'status': 'warning',
                            'detail': f"CapRover SSL not enabled: {str(cap_res.get('error') or 'unknown')[:140]}",
                        })
                else:
                    steps.append({
                        'step': 'caprover_attach',
                        'status': 'warning',
                        'detail': f"CapRover attach failed: {str(cap_res.get('error') or 'unknown')[:140]}",
                    })
            except Exception as exc:
                caprover_status = 'error'
                steps.append({
                    'step': 'caprover_attach',
                    'status': 'warning',
                    'detail': f"CapRover provisioning error: {str(exc)[:140]}",
                })

        cursor.execute(
            "UPDATE domains SET sales_lander = 'sovereign', landing_page_url = '', dns_configured = ? WHERE id = ?",
            (1 if dns_pushed else 0, domain_id),
        )
        audit_dns(
            conn, domain_id, 'sales_lander_sovereign', dns_provider_name or registrar_name,
            {
                'lander': 'sovereign',
                'vps_ip': vps_ip or None,
                'vps_ip_source': vps_source,
                'route': txt_route,
                'dns_pushed': dns_pushed,
                'caprover_status': caprover_status,
            },
            'success' if dns_pushed else 'manual',
        )
        conn.commit()
        steps.append({
            'step': 'sovereign_lander',
            'status': 'ok',
            'detail': (
                f'Sovereign sales page enabled and A @ + A www automatically pointed to {vps_ip}.'
                if dns_pushed else
                'Sovereign sales page enabled. Point the apex (+ www) to the VPS of the '
                'Redirect Engine (A record, port 80). The sales page and the offer form '
                'will be served directly, with no marketplace redirect.'
            ),
        })
        row_sov = cursor.execute(
            "SELECT registrar, dns_provider, current_nameservers, base_nameservers, sales_lander, catchall_status FROM domains WHERE id = ?",
            (domain_id,),
        ).fetchone()
        disp_sov = _resolve_sales_lander_display(row_sov or {'registrar': registrar_name, 'sales_lander': 'sovereign', 'current_nameservers': ','.join(cur_ns)})
        sov_warning = ''
        if caprover_status == 'error':
            sov_warning = f'CapRover provisioning failed for {domain_name} (DNS pointed to VPS; check CapRover logs).'
        elif caprover_status == 'ssl_pending':
            sov_warning = f"CapRover Let's Encrypt SSL pending DNS propagation for {domain_name}."
        return _build_lander_result(
            True, domain_name, 'sovereign',
            lander_status='applied' if dns_pushed else 'manual_required',
            strategy=strat,
            https_mode='vps_ssl' if dns_pushed else 'manual_required',
            steps=steps, http_status=200, dns_configured=dns_pushed,
            display=disp_sov,
            current_nameservers=(row_sov['current_nameservers'] if row_sov else ','.join(cur_ns)) or '',
            base_nameservers=(row_sov['base_nameservers'] if row_sov else '') or '',
            catchall_status=(row_sov['catchall_status'] if row_sov else None),
            warning=sov_warning,
        )

    # 4. Native DNS / Forwarding apply per active DNS provider / registrar
    effective_provider_for_plan = dns_provider_name or registrar_name
    targets = _get_lander_dns_targets(lk, domain_name, effective_provider_for_plan, conn=conn)
    a_ips = targets.get('a_records') or []
    cname_www = targets.get('cname_www')
    redirect_301 = targets.get('redirect_301')
    listing_page = bool(targets.get('listing_page'))
    url301 = targets.get('url301')
    porkbun_forward = targets.get('porkbun_forward')
    godaddy_forward = targets.get('godaddy_forward')
    dynadot_forward = targets.get('dynadot_forward')
    is_native = targets.get('native_registrar_lander')
    https_mode = 'manual_required'
    lock_box = {}

    if 'spaceship' in dns_prov_low and lk != 'spaceship':
        target_url = _build_lander_redirect_url(lk, domain_name, conn=conn)
        console_link = f'https://www.spaceship.com/application/domains/{domain_name}'
        steps.append({
            'step': 'spaceship_url_redirect',
            'status': 'manual',
            'detail': (
                f'Domain registered at Spaceship: only the SellerHub For Sale Page serves a valid '
                f'SSL certificate on the domain, so a {SALES_LANDER_LABELS.get(lk, lk)} sales page '
                f'cannot be displayed directly on it (TLS). Recommended: in the Spaceship console, '
                f'add the free "URL Redirect" product (SSL-protected by FreeSSL, type 301) on this '
                f'domain and set the destination to {target_url}. The '
                f'{SALES_LANDER_LABELS.get(lk, lk)} listing stays active via search and TXT. '
                f'Console link (copy): {console_link}'
            ),
        })
    elif dns_api_ok and (a_ips or cname_www or redirect_301 or listing_page or url301 or porkbun_forward or godaddy_forward or dynadot_forward):
        if listing_page and hasattr(dns_adapter, 'set_listing_page'):
            try:
                res = dns_adapter.set_listing_page(domain_name)
                if isinstance(res, dict) and res.get('success') is False:
                    raise RuntimeError(str(res.get('error') or 'Unstoppable LISTING_PAGE failed'))
                steps.append({
                    'step': 'lander_ud_listing_page',
                    'status': 'ok',
                    'detail': f'Unstoppable native LISTING_PAGE (auto SSL) activated on {domain_name}',
                })
                https_mode = 'native_ssl'
            except Exception as e:
                err_s = str(e)
                if is_forwarding_lock_error(err_s):
                    lock_box['lock'] = _make_blocking_lock('Unstoppable Domains', domain_name, 'unstoppable_hosting_lock', err_s)
                else:
                    steps.append({'step': 'lander_ud_listing_page', 'status': 'failed',
                                  'detail': f'Unstoppable LISTING_PAGE: {err_s[:140]}'})
        elif redirect_301:
            try:
                res = dns_adapter.set_redirect_301(domain_name, redirect_301)
                apex_ok = isinstance(res.get('apex'), dict) and 'error' not in res['apex']
                www_ok = isinstance(res.get('www'), dict) and 'error' not in res['www']
                if apex_ok and www_ok:
                    steps.append({'step': 'lander_redirect_301', 'status': 'ok',
                                  'detail': f'Native 301 (UD SSL) apex + www -> {redirect_301}'})
                    https_mode = 'redirect_301_ssl'
                else:
                    steps.append({'step': 'lander_redirect_301', 'status': 'warning',
                                  'detail': (f"Native 301: apex={'ok' if apex_ok else 'KO'}, "
                                             f"www={'ok' if www_ok else 'KO'} -> {redirect_301}")})
            except Exception as e:
                err_s = str(e)
                if is_forwarding_lock_error(err_s):
                    lock_box['lock'] = _make_blocking_lock('Unstoppable Domains', domain_name, 'unstoppable_hosting_lock', err_s)
                else:
                    steps.append({'step': 'lander_redirect_301', 'status': 'failed',
                                  'detail': f'Unstoppable hosting: {err_s[:140]}'})
        elif porkbun_forward:
            if hasattr(dns_adapter, 'add_url_forward'):
                _clean_web_a_cname_records(dns_adapter, domain_name, steps, lock_out=lock_box)
                if not lock_box.get('lock'):
                    all_ok = True
                    for sub in ('', 'www'):
                        try:
                            res = dns_adapter.add_url_forward(
                                domain_name,
                                porkbun_forward,
                                subdomain=sub,
                                forward_type='permanent',
                                include_path='no',
                                wildcard='no',
                            )
                            if isinstance(res, dict) and res.get('success') is False:
                                raise RuntimeError(str(res.get('error') or 'Porkbun addUrlForward rejected'))
                            steps.append({
                                'step': 'lander_redirect_301',
                                'status': 'ok',
                                'detail': (
                                    f'Porkbun URL forward ({sub or "@"}) -> {porkbun_forward} '
                                    '(type=permanent, includePath=no, wildcard=no)'
                                ),
                            })
                        except Exception as e:
                            all_ok = False
                            err_s = str(e)
                            if is_forwarding_lock_error(err_s):
                                lock_box['lock'] = _make_blocking_lock('Porkbun', domain_name, 'porkbun_forwarding_lock', err_s)
                                break
                            steps.append({
                                'step': 'lander_redirect_301',
                                'status': 'failed',
                                'detail': f'Porkbun addUrlForward ({sub or "@"}): {err_s[:140]}',
                            })
                    if all_ok and not lock_box.get('lock'):
                        https_mode = 'redirect_301_ssl'
            else:
                steps.append({
                    'step': 'lander_redirect_301',
                    'status': 'manual',
                    'detail': f'Porkbun: configure URL Forwarding 301 -> {porkbun_forward}',
                })
        elif godaddy_forward:
            if hasattr(dns_adapter, 'set_forwarding'):
                try:
                    res = dns_adapter.set_forwarding(domain_name, godaddy_forward, redirect_type='REDIRECT_PERMANENT')
                    if isinstance(res, dict) and res.get('success') is False:
                        raise RuntimeError(str(res.get('error') or 'GoDaddy v2 forwarding rejected'))
                    steps.append({
                        'step': 'lander_redirect_301',
                        'status': 'ok',
                        'detail': f'GoDaddy v2 permanent forward -> {godaddy_forward} (HTTP only on apex)',
                    })
                    https_mode = 'redirect_301_http'
                except Exception as e:
                    err_s = str(e)
                    if is_forwarding_lock_error(err_s) or '403' in err_s or '2sv' in err_s.lower() or 'godaddy v2 forwarding' in err_s.lower():
                        lock_box['lock'] = _make_blocking_lock('GoDaddy', domain_name, 'godaddy_forwarding_lock', err_s)
                    else:
                        steps.append({
                            'step': 'lander_redirect_301',
                            'status': 'failed',
                            'detail': f'GoDaddy v2 forwarding: {err_s[:140]}',
                        })
            else:
                steps.append({
                    'step': 'lander_redirect_301',
                    'status': 'manual',
                    'detail': f'GoDaddy: configure Domain Forwarding 301 -> {godaddy_forward}',
                })
        elif url301:
            if hasattr(dns_adapter, 'replace_web_records'):
                try:
                    new_web = [
                        {'host': '@', 'type': 'URL301', 'value': url301, 'ttl': 300},
                        {'host': 'www', 'type': 'URL301', 'value': url301, 'ttl': 300},
                    ]
                    dns_adapter.replace_web_records(domain_name, new_web)
                    steps.append({
                        'step': 'lander_url301',
                        'status': 'ok',
                        'detail': (
                            f'URL301 (Namecheap) @ + www -> {url301} pushed via setHosts '
                            '(MX, TXT and NS preserved; HTTP-only on apex)'
                        ),
                    })
                    https_mode = 'redirect_301_http'
                except Exception as e:
                    err_s = str(e)
                    if is_forwarding_lock_error(err_s):
                        lock_box['lock'] = _make_blocking_lock('Namecheap', domain_name, 'namecheap_forwarding_lock', err_s)
                    else:
                        steps.append({'step': 'lander_url301', 'status': 'failed',
                                      'detail': f'URL301 Namecheap setHosts: {err_s[:140]}'})
            else:
                try:
                    for r in dns_adapter.list_dns_records(domain_name).get('records') or []:
                        if str(r.get('type')).upper() in ('URL', 'URL301', 'FRAME') and                            str(r.get('host') or '@') in ('@', 'www', ''):
                            try:
                                dns_adapter.remove_dns_record(
                                    domain_name, str(r.get('type')),
                                    '@' if str(r.get('host') or '@') in ('@', '') else 'www',
                                    str(r.get('value')),
                                )
                            except Exception:
                                pass
                except Exception:
                    pass
                nc_ok = True
                for host in ('@', 'www'):
                    try:
                        dns_adapter.add_dns_record(domain_name, 'URL301', host, url301, 300)
                        steps.append({
                            'step': 'lander_url301',
                            'status': 'ok',
                            'detail': (f'URL301 (Namecheap) {host} -> {url301} - note: '
                                       f'Namecheap is HTTP-only (no SSL certificate on the apex)'),
                        })
                    except Exception as e:
                        nc_ok = False
                        steps.append({'step': 'lander_url301', 'status': 'failed',
                                      'detail': f'URL301 Namecheap {host}: {str(e)[:140]}'})
                if nc_ok:
                    https_mode = 'redirect_301_http'
        elif dynadot_forward:
            if hasattr(dns_adapter, 'set_forwarding_dns'):
                try:
                    dy_fwd = dns_adapter.set_forwarding_dns(domain_name, dynadot_forward)
                    if isinstance(dy_fwd, dict) and dy_fwd.get('success') is False:
                        raise RuntimeError(str(dy_fwd.get('error') or 'Dynadot 301 forwarding failed'))
                    steps.append({
                        'step': 'lander_redirect_301',
                        'status': 'ok',
                        'detail': f'Dynadot 301 HTTP forwarding -> {dynadot_forward} (MX/TXT/NS preserved)',
                    })
                    https_mode = 'redirect_301_http'
                except Exception as e:
                    err_s = str(e)
                    if is_forwarding_lock_error(err_s):
                        lock_box['lock'] = _make_blocking_lock('Dynadot', domain_name, 'dynadot_forwarding_lock', err_s)
                        steps.append({'step': 'lander_redirect_301', 'status': 'failed',
                                      'detail': lock_box['lock']['manual_action']})
                    else:
                        steps.append({'step': 'lander_redirect_301', 'status': 'failed',
                                      'detail': f'Dynadot 301 forwarding: {err_s[:140]}'})
            else:
                steps.append({'step': 'lander_redirect_301', 'status': 'manual',
                              'detail': f'Dynadot: set URL Forwarding 301 -> {dynadot_forward}'})
        else:
            # A(@) + CNAME(www): anti-NXDOMAIN order (new A records first, old ones after)
            _apply_web_a_cname_no_nxdomain(dns_adapter, domain_name, a_ips, cname_www, steps, lock_out=lock_box)
            if not lock_box.get('lock') and any(
                s.get('step') in ('lander_a_record', 'lander_cname_record') and s.get('status') == 'ok'
                for s in steps
            ):
                https_mode = 'native_ssl'
    elif not dns_api_ok and (a_ips or cname_www or redirect_301 or listing_page or url301 or porkbun_forward or godaddy_forward or dynadot_forward):
        for a_ip in a_ips:
            steps.append({'step': 'lander_a_record', 'status': 'manual',
                          'detail': f'Add manually at {effective_provider_for_plan}: A @ -> {a_ip}'})
        if cname_www:
            steps.append({'step': 'lander_cname_record', 'status': 'manual',
                          'detail': f'Add manually at {effective_provider_for_plan}: CNAME www -> {cname_www}'})
        if redirect_301:
            steps.append({'step': 'lander_redirect_301', 'status': 'manual',
                          'detail': f'Unstoppable: URL Forwarding 301 -> {redirect_301}'})
        if listing_page:
            steps.append({'step': 'lander_ud_listing_page', 'status': 'manual',
                          'detail': f'Unstoppable: enable LISTING_PAGE on {domain_name}'})
        if porkbun_forward:
            steps.append({'step': 'lander_redirect_301', 'status': 'manual',
                          'detail': f'Porkbun: URL Forwarding 301 -> {porkbun_forward}'})
        if godaddy_forward:
            steps.append({'step': 'lander_redirect_301', 'status': 'manual',
                          'detail': f'GoDaddy: Domain Forwarding 301 -> {godaddy_forward}'})
        if dynadot_forward:
            steps.append({'step': 'lander_redirect_301', 'status': 'manual',
                          'detail': f'Dynadot: URL Forwarding 301 -> {dynadot_forward}'})
        if url301:
            steps.append({'step': 'lander_url301', 'status': 'manual',
                          'detail': f'Namecheap: URL Forwarding 301 -> {url301}'})

    if lock_box.get('lock'):
        lock = lock_box['lock']
        audit_dns(
            conn, domain_id, 'sales_lander_blocked', dns_provider_name or registrar_name,
            {'lander': lk, 'strategy': strat, 'blocking_lock': lock}, 'blocked',
        )
        conn.commit()
        return _build_lander_result(
            False, domain_name, lk,
            lander_status='blocked_forwarding_lock', strategy=strat, https_mode='none',
            blocking_lock=lock, steps=steps, error=lock.get('manual_action') or lock.get('error'),
            http_status=409, dns_configured=False,
        )

    _maybe_detach_caprover_for_domain(prev_lander, lk, domain_name, steps)

    has_dns_target = bool(a_ips or cname_www or redirect_301 or listing_page or url301 or porkbun_forward or godaddy_forward or dynadot_forward or is_native)
    has_manual_dns_step = any(s.get('status') == 'manual' for s in steps)
    if not has_dns_target and not has_manual_dns_step:
        steps.append({
            'step': 'lander_dns_manual',
            'status': 'manual',
            'detail': (
                f'No automated DNS lander target for {effective_provider_for_plan or "this registrar"} '
                f'with {SALES_LANDER_LABELS.get(lk, lk)}: configure DNS A/CNAME or URL '
                'forwarding manually at your registrar.'
            ),
        })

    # --- Phase 3: Marketplace API Activation ---
    default_bin = _get_financial_defaults(conn)['defaultBuyNowUsd']
    price_bin = float(domain.get('buy_now_price') or domain.get('target_price') or default_bin)
    price_min = float(domain.get('min_offer') or 0) or None
    now_iso = datetime.now().isoformat()

    if lk == 'spaceship':
        if SELLERHUB.is_configured():
            try:
                try:
                    rem_sh = SELLERHUB.create_listing(
                        domain_name, bin_price=price_bin, min_price=price_min,
                        bin_price_enabled=True, min_price_enabled=bool(price_min),
                    )
                except Exception:
                    rem_sh = SELLERHUB.update_listing(
                        domain_name, bin_price=price_bin, min_price=price_min,
                        bin_price_enabled=True, min_price_enabled=bool(price_min),
                    )
                sh_item = _sellerhub_item_from_raw(domain_name, rem_sh, price_bin, price_min)
                _mirror_sellerhub_domain(cursor, domain_id, domain_name, sh_item, now_iso)
                steps.append({
                    'step': 'sellerhub_lander',
                    'status': 'ok',
                    'detail': f'Spaceship SellerHub sales page activated at ${price_bin:,.0f}'
                              + (' (native Spaceship domain)' if is_native else ''),
                })
            except Exception as e:
                steps.append({'step': 'sellerhub_lander', 'status': 'warning',
                              'detail': f'SellerHub API: {str(e)[:140]}'})
        elif is_native:
            steps.append({'step': 'sellerhub_lander', 'status': 'ok',
                          'detail': 'Domain registered on Spaceship: SellerHub Sales Page selected'})

    elif lk == 'afternic' and AFTERNIC.is_configured():
        try:
            try:
                rem = AFTERNIC.create_listing(
                    name=domain_name, buynow_price=price_bin,
                    minbid_price=price_min, landing_page='SALES_TYPE', intake_style='BUYNOW',
                )
            except RuntimeError as e:
                if '409' in str(e):
                    patch_kw = {'buynow_price': price_bin, 'landing_page': 'SALES_TYPE'}
                    if price_min and float(price_min) <= float(price_bin):
                        patch_kw['floor_price'] = price_min
                    rem = AFTERNIC.update_listing(domain_name, **patch_kw)
                else:
                    raise
            if rem is None:
                rem = AFTERNIC.get_domain(domain_name)
            _mirror_afternic_domain(cursor, domain_id, domain_name, rem, now_iso)
            steps.append({'step': 'afternic_lander', 'status': 'ok',
                          'detail': f'Afternic lander (Buy It Now ${price_bin:,.0f}) synchronized'})
        except Exception as e:
            steps.append({'step': 'afternic_lander', 'status': 'warning', 'detail': f'Afternic API: {str(e)[:120]}'})

    elif lk == 'atom' and ATOM.is_configured():
        try:
            atom_mode = 'premium' if is_atom_premium else 'standard'
            atom_note = ''
            try:
                res_at = ATOM.add_domain(domain_name, price_bin, atom_mode)
                _validate_atom_write_resp(res_at)
            except RuntimeError as e:
                _at_msg = str(e).lower()
                if 'already' in _at_msg or 'exist' in _at_msg:
                    res_at = ATOM.update_selling_price(domain_name, price_bin)
                    _validate_atom_write_resp(res_at)
                elif is_atom_premium and any(k in _at_msg for k in ('credit', 'coin', 'insufficient', 'balance')):
                    atom_mode = 'standard'
                    atom_note = ' (switched to standard: insufficient Atom AI credits)'
                    res_at = ATOM.add_domain(domain_name, price_bin, 'standard')
                    _validate_atom_write_resp(res_at)
                else:
                    raise
            steps.append({'step': 'atom_lander', 'status': 'ok',
                          'detail': f'Atom lander synchronized at ${price_bin:,.0f} ({atom_mode}){atom_note}'})
        except Exception as e:
            steps.append({'step': 'atom_lander', 'status': 'warning', 'detail': f'Atom API: {str(e)[:120]}'})

    elif lk == 'sedo' and SEDO.is_configured():
        try:
            SEDO.upsert_domain(domain_name, price_bin, price_min)
            _mirror_sedo_domain(
                cursor, domain_id, domain_name,
                {'price': price_bin, 'minprice': price_min or 0, 'forsale': 'Y', 'fixedprice': '1'},
            )
            steps.append({'step': 'sedo_lander', 'status': 'ok',
                          'detail': f'Sedo lander synchronized at ${price_bin:,.0f}'})
        except Exception as e:
            steps.append({'step': 'sedo_lander', 'status': 'warning', 'detail': f'Sedo API: {str(e)[:120]}'})

    elif lk == 'dynadot' and reg_low == 'dynadot':
        if reg_api_ok and hasattr(reg_adapter, 'set_for_sale'):
            try:
                fs_res = reg_adapter.set_for_sale(domain_name, price_bin, min_offer_price=price_min)
                if isinstance(fs_res, dict) and fs_res.get('manual_required'):
                    steps.append({
                        'step': 'dynadot_lander',
                        'status': 'manual',
                        'detail': str(
                            fs_res.get('detail')
                            or fs_res.get('error')
                            or 'Unlock domain / Account Security PIN in Dynadot -> Manage Domains -> Unlock Domains, then retry'
                        ),
                    })
                elif isinstance(fs_res, dict) and fs_res.get('success') is False:
                    steps.append({'step': 'dynadot_lander', 'status': 'warning',
                                  'detail': f"Dynadot set_for_sale: {str(fs_res.get('error') or 'failed')[:120]}"})
                else:
                    _mirror_dynadot_domain(
                        cursor, domain_id, domain_name,
                        {'for_sale_type': 'Buy Now', 'price': str(price_bin), 'min_offer_price': price_min},
                    )
                    steps.append({'step': 'dynadot_lander', 'status': 'ok',
                                  'detail': f'Dynadot sales page activated via API at ${price_bin:,.0f}'})
                    https_mode = 'native_ssl'
            except Exception as e:
                steps.append({'step': 'dynadot_lander', 'status': 'warning', 'detail': f'Dynadot set_for_sale: {str(e)[:120]}'})
        else:
            steps.append({'step': 'dynadot_lander', 'status': 'manual',
                          'detail': f'Dynadot API unavailable: enable the For Sale lander manually in Dynadot for {domain_name}.'})

    elif lk == 'unstoppable' and UD_MARKET.is_configured():
        try:
            ud_done = False
            if 'unstoppable' in reg_low:
                try:
                    ud_l = UD_MARKET.get_domain_listing(domain_name)
                    if isinstance(ud_l, dict) and ud_l.get('id') is not None:
                        UD_MARKET.update_marketplace_listing(ud_l['id'], price_usd=price_bin, min_offer_usd=price_min)
                        ud_cur = UD_MARKET.get_domain_listing(domain_name) or ud_l
                    else:
                        UD_MARKET.create_marketplace_listing(domain_name, price_bin, min_offer_usd=price_min)
                        ud_cur = UD_MARKET.get_domain_listing(domain_name) or {
                            'id': None, 'status': 'active', 'price_usd': price_bin,
                            'min_offer_usd': price_min, 'active': True, 'raw': {},
                        }
                    _mirror_unstoppable_domain(cursor, domain_id, domain_name, ud_cur)
                    steps.append({'step': 'unstoppable_lander', 'status': 'ok',
                                  'detail': f'Unstoppable native listing synchronized at ${price_bin:,.0f}'})
                    ud_done = True
                except RuntimeError as ue:
                    uemsg = str(ue).lower()
                    if not ('outside this account' in uemsg or 'not found in the unstoppable' in uemsg or 'introuvable' in uemsg):
                        raise
            if not ud_done:
                ud_res = _unstoppable_external_flow(conn, domain_id, domain_name, price_bin, price_min)
                ust = (ud_res.get('status') if isinstance(ud_res, dict) else '') or 'warning'
                u_step_status = 'ok' if ust in ('ok', 'listed') else (ust if ust in ('pending', 'manual', 'skipped') else 'warning')
                u_detail = (ud_res.get('detail') if isinstance(ud_res, dict) else '') or f'Unstoppable listing ({ust})'
                steps.append({'step': 'unstoppable_lander', 'status': u_step_status, 'detail': str(u_detail)[:200]})
        except Exception as e:
            steps.append({'step': 'unstoppable_lander', 'status': 'warning',
                          'detail': f'Unstoppable listing: {str(e)[:120]}'})

    # --- Phase 4: Persist & Structured Contract ---
    lander_url = redirect_301 or porkbun_forward or godaddy_forward or url301 or dynadot_forward or ''
    if not lander_url:
        if listing_page or a_ips:
            lander_url = f'https://{domain_name}'
        elif cname_www:
            lander_url = f'https://www.{domain_name}'
        elif lk == 'unstoppable':
            lander_url = _build_lander_redirect_url('unstoppable', domain_name, conn=conn)

    mkt = set(m.strip() for m in (domain.get('marketplaces') or '').split(',') if m.strip())
    mkt.add(lk)
    dns_pushed = any(
        s.get('step') in (
            'lander_a_record', 'lander_cname_record', 'lander_redirect_301',
            'lander_ud_listing_page', 'lander_url301', 'dynadot_lander',
        )
        and s.get('status') == 'ok'
        for s in steps
    )
    if dns_pushed:
        cursor.execute(
            "UPDATE domains SET sales_lander = ?, landing_page_url = ?, marketplaces = ?, dns_configured = 1 WHERE id = ?",
            (lk, lander_url, ",".join(sorted(mkt)), domain_id),
        )
    else:
        cursor.execute(
            "UPDATE domains SET sales_lander = ?, landing_page_url = ?, marketplaces = ? WHERE id = ?",
            (lk, lander_url, ",".join(sorted(mkt)), domain_id),
        )
    audit_dns(
        conn, domain_id, 'sales_lander_set', dns_provider_name or registrar_name,
        {
            'lander': lk, 'strategy': strat, 'https_mode': https_mode,
            'a_records': a_ips, 'cname_www': cname_www,
            'redirect_301': redirect_301, 'porkbun_forward': porkbun_forward,
            'godaddy_forward': godaddy_forward, 'dynadot_forward': dynadot_forward,
            'url301': url301, 'price': price_bin,
        },
        'success' if dns_pushed else 'manual',
    )
    conn.commit()
    final_status = 'applied' if dns_pushed else ('manual_required' if has_manual_dns_step else 'partial')
    row_fin = cursor.execute(
        "SELECT registrar, dns_provider, current_nameservers, base_nameservers, sales_lander, catchall_status FROM domains WHERE id = ?",
        (domain_id,),
    ).fetchone()
    disp_fin = _resolve_sales_lander_display(row_fin or {'registrar': registrar_name, 'sales_lander': lk, 'current_nameservers': ','.join(cur_ns)})
    return _build_lander_result(
        True, domain_name, lk,
        lander_status=final_status, strategy=strat, https_mode=https_mode,
        steps=steps, http_status=200, dns_configured=dns_pushed,
        display=disp_fin,
        current_nameservers=(row_fin['current_nameservers'] if row_fin else ','.join(cur_ns)) or '',
        base_nameservers=(row_fin['base_nameservers'] if row_fin else '') or '',
        catchall_status=(row_fin['catchall_status'] if row_fin else None),
        warning=(_append_spaceship_sellerhub_ssl_warning(cursor, domain_name, steps) if lk == 'spaceship' else ''),
    )


def _apply_sales_lander_for_domain(conn, domain: dict, lander_key: str, *, strategy: str = 'dns_safe', allow_ns_change: bool = False, return_meta: bool = False):
    """Applies the chosen Sales Page via the 5-phase Sales Lander V2 engine.
    Returns full structured dict when return_meta=True, else (ok, steps, error_msg)."""
    res = _apply_sales_lander_v2(
        conn, domain, lander_key,
        strategy=strategy, allow_ns_change=allow_ns_change,
    )
    if return_meta:
        return res
    return res['ok'], res['steps'], res['error']


def _run_lander_set_single(domain_name, lander, strategy='dns_safe', allow_ns_change=False):
    """Single-domain lander application worker (used when async_job=true)."""
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM domains WHERE domain_name = ?", (domain_name,)).fetchone()
        if not row:
            return {
                'success': False, 'domain': domain_name, 'lander': lander,
                'lander_status': 'error', 'strategy': strategy, 'https_mode': 'none',
                'commission_note': SALES_LANDER_COMMISSION_NOTES.get(lander, ''),
                'blocking_lock': None, 'error': 'Domain not found', 'steps': [],
            }
        domain = row_to_dict(row)
        res = _apply_sales_lander_for_domain(
            conn, domain, lander,
            strategy=strategy, allow_ns_change=allow_ns_change, return_meta=True,
        )
        if not res['ok']:
            return {
                'success': False,
                'domain': domain_name,
                'lander': lander,
                'lander_status': res['lander_status'],
                'strategy': res['strategy'],
                'https_mode': res['https_mode'],
                'commission_note': res['commission_note'],
                'blocking_lock': res['blocking_lock'],
                'error': res['error'] or 'Failed to apply sales lander',
                'steps': res['steps'],
            }
        steps = res['steps']
        manual_count = sum(1 for s in (steps or []) if s.get('status') == 'manual')
        label = SALES_LANDER_LABELS.get(lander, lander)
        msg = f"Sales Page '{label}' applied on {domain_name}"
        if res.get('catchall_disabled_warning'):
            msg = f"Sales Page '{label}' applied via NS Takeover on {domain_name} (PurelyMail Catch-All and registrar TXT disabled until base NS restored)"
        elif manual_count:
            msg += f" ({manual_count} manual step(s) required)"
        out = {
            'success': True,
            'domain': domain_name,
            'lander': lander,
            'sales_lander': '' if lander == 'none' else lander,
            'lander_status': res['lander_status'],
            'strategy': res['strategy'],
            'https_mode': res['https_mode'],
            'commission_note': res['commission_note'],
            'blocking_lock': res['blocking_lock'],
            'steps': steps,
            'manual_count': manual_count,
            'message': msg,
            'catchall_disabled_warning': res.get('catchall_disabled_warning') or '',
            'lander_delivery_mode': res.get('lander_delivery_mode') or '',
            'lander_ns_provider': res.get('lander_ns_provider') or '',
            'lander_active_label': res.get('lander_active_label') or '',
            'catchall_impacted_by_ns': bool(res.get('catchall_impacted_by_ns', False)),
        }
        for _k in ('catchall_status', 'base_nameservers', 'current_nameservers'):
            if _k in res:
                out[_k] = res[_k]
        return out
    finally:
        conn.close()


def _run_lander_set_bulk(domain_ids, lander, strategy='dns_safe', allow_ns_change=False):
    """Lander Bulk body (runs in the background via _job_start)."""
    conn = get_db()
    cursor = conn.cursor()
    updated = []
    skipped_cf = []
    manual_steps = []
    blocked_locks = []
    results = []
    errors = []
    lk = str(lander or '').strip().lower()
    strat = str(strategy or 'dns_safe').strip().lower()
    try:
        for did in domain_ids:
            row = cursor.execute("SELECT * FROM domains WHERE id = ?", (did,)).fetchone()
            if not row:
                continue
            domain = row_to_dict(row)
            dname = domain['domain_name']
            if (domain.get('status') or '') == 'Vendu':
                continue
            _, is_on_cf = _cloudflare_locked(cursor, did)
            if is_on_cf:
                cf_blk = True
                if strat == 'ns_takeover' and allow_ns_change:
                    _, cf_blk, _ = _cf_ns_change_blocked(cursor, did)
                if cf_blk:
                    skipped_cf.append(dname)
                    results.append(_build_lander_result(
                        False, dname, lk,
                        lander_status='blocked_cloudflare', strategy=strat,
                        https_mode='none', http_status=403,
                        error=f'Cloudflare active site: {dname} skipped',
                    ))
                    continue
            res = _apply_sales_lander_for_domain(
                conn, domain, lander,
                strategy=strat, allow_ns_change=allow_ns_change, return_meta=True,
            )
            results.append(res)
            if res['ok']:
                updated.append(dname)
                for st in (res.get('steps') or []):
                    if isinstance(st, dict) and st.get('status') == 'manual':
                        manual_steps.append({
                            'domain': dname,
                            'step': st.get('step'),
                            'detail': st.get('detail'),
                        })
            else:
                if res.get('blocking_lock'):
                    blocked_locks.append({'domain': dname, **res['blocking_lock']})
                errors.append(f"{dname}: {res.get('error')}")
        label = SALES_LANDER_LABELS.get(lander, lander)
        msg = (
            f"Sales Page ({label}) applied on {len(updated)} domain(s) "
            f"({len(skipped_cf)} Cloudflare domain(s) ignored as active websites)."
        )
        if manual_steps:
            msg += f" {len(manual_steps)} manual DNS step(s) required."
        if blocked_locks:
            msg += f" {len(blocked_locks)} domain(s) blocked by forwarding lock."
        return {
            'success': True,
            'lander': lk,
            'strategy': strat,
            'commission_note': SALES_LANDER_COMMISSION_NOTES.get(lk, ''),
            'updated_count': len(updated),
            'skipped_cloudflare_count': len(skipped_cf),
            'manual_steps': manual_steps,
            'manual_count': len(manual_steps),
            'blocked_locks': blocked_locks,
            'results': results,
            'errors': errors,
            'message': msg,
        }
    finally:
        conn.close()


# ============ WINO DOMAIN NEWS (AI News Hunter) ============
# Python port of wino-domain-news: news/Gemini keys read from .env (never in the UI).



# ============ WINO DOMAIN COMBINER 100x ============
# Premium name generator (prefixes x suffixes x TLD) with deduplication
# against portfolio.db read-only, parallel DoH + RDAP verification and local scoring.



def _sync_dns_state(conn, cursor, domain_id, domain_name, ns_list):
    """Post-registrar API sync: marks DNS active if NS were read + auto-fills the Landing Page URL
    (domain listed Active on Afternic/Spaceship, with a servable lander: marketplace parking NS or base NS).
    Never overwrites an existing URL. Returns the auto-filled URL, else None."""
    ns_list = [ns.strip() for ns in (ns_list or []) if ns and ns.strip()]
    if ns_list:
        cursor.execute("UPDATE domains SET dns_configured = 1 WHERE id = ?", (domain_id,))
    if not ns_list:
        return None
    row = cursor.execute("SELECT landing_page_url, base_nameservers FROM domains WHERE id = ?", (domain_id,)).fetchone()
    if row and (row['landing_page_url'] or '').strip():
        return None  # never overwrite an already set URL
    ns_set = {n.lower() for n in ns_list}
    base_ns = {n.strip().lower() for n in (row['base_nameservers'] or '').split(',') if n.strip()}
    parked = bool(_parking_marketplace(ns_list))
    on_home = bool(base_ns) and ns_set == base_ns
    if not (parked or on_home):
        return None  # third-party NS (website, hoster...) - no known lander
    listed = cursor.execute(
        "SELECT 1 FROM marketplace_listings WHERE domain_id = ? AND listing_status = 'Active' "
        "AND marketplace IN ('Afternic', 'Spaceship') LIMIT 1", (domain_id,)).fetchone()
    if listed:
        url = f'https://www.{domain_name}'
        cursor.execute("UPDATE domains SET landing_page_url = ? WHERE id = ?", (url, domain_id))
        return url
    return None


# ============ SIGNAGE (APP_NAME / APP_URL) ============
APP_NAME = os.getenv('APP_NAME', '').strip() or 'Domain Portfolio CRM'
APP_URL = os.getenv('APP_URL', '').strip() or 'http://127.0.0.1:5000'
# HTTPS detection (CapRover / nginx terminates the TLS in front of the container)
APP_IS_HTTPS = APP_URL.lower().startswith('https://')


def _crm_flag_on(raw: str, auto_on_https: bool) -> bool:
    """Explicit flag 1/true/yes/on -> True; 0/false/no/off -> False;
    otherwise the default value tied to the HTTPS context (CapRover/nginx TLS termination)."""
    r = (raw or '').strip().lower()
    if r in ('1', 'true', 'yes', 'on'):
        return True
    if r in ('0', 'false', 'no', 'off'):
        return False
    return auto_on_https


def _secure_cookies_on() -> bool:
    """SESSION_COOKIE_SECURE auto on APP_URL=https:// (opt-out CRM_SECURE_COOKIES=0)."""
    return _crm_flag_on(os.getenv('CRM_SECURE_COOKIES', ''), APP_IS_HTTPS)


def _trust_proxy_on() -> bool:
    """Safe X-Forwarded-For read auto on APP_URL=https:// (opt-out CRM_TRUST_PROXY=0)."""
    return _crm_flag_on(os.getenv('CRM_TRUST_PROXY', ''), APP_IS_HTTPS)


# ============ SETTINGS COMMAND CENTER & 34 TABLES OVERVIEW ============


def _validate_probe_base_url(base):
    """SSRF guardrail for the AI endpoints tested from the browser.
    Centralized implementation in services/ssrf.py:
    http/https, loopback + RFC1918 allowed (local Ollama, LM Studio, llama.cpp, vLLM),
    cloud metadata / link-local / multicast / unspecified / 0.0.0.0/8 blocked,
    inline credentials forbidden, each DNS-resolved IP verified (fail-closed).
    Returns the usable base; raises ValueError otherwise."""
    return ssrf.validate_ai_base_url(base)


# ============ UNIT SYNC ROUTES (1 CLICK PER SERVICE) ============



# =========================================================================
# HYBRID CONFIG STORE ROUTES (.env <-> UI)
# =========================================================================



# =========================================================================
# TXT & OWNERSHIP CENTER ROUTES (Sudos-inspired)
# =========================================================================

_MARKETPLACE_KEYS = ('afternic', 'sedo', 'atom', 'spaceship', 'dynadot', 'unstoppable')


def _get_custom_txts(conn) -> list:
    """Read cfg_custom_txts from app_settings."""
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'cfg_custom_txts'"
        ).fetchone()
        if row and row[0]:
            return json.loads(row[0])
    except Exception:
        pass
    return []


def _save_custom_txts(conn, txts: list) -> None:
    """Save custom TXTs list to app_settings."""
    conn.execute(
        "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
        ('cfg_custom_txts', json.dumps(txts, ensure_ascii=False)),
    )


def _get_txt_overview(conn) -> dict:
    """Get TXT configuration for all 6 marketplaces.

    Also returns 'marketplace_txts' (dict indexed by marketplace key
    with host/value/source/host_source/value_source/configured) - expected by
    renderInteractiveTxtTable() of the frontend."""
    overview = CONFIG_STORE.get_ui_config_overview(conn)
    txt_group = overview.get('marketplace_verification_txts', {})
    items = txt_group if isinstance(txt_group, list) else list(txt_group) if isinstance(txt_group, dict) else []

    custom_txts = _get_custom_txts(conn)

    marketplaces = []
    marketplace_txts = {}
    for mp in _MARKETPLACE_KEYS:
        host_key = f"{mp.upper()}_VERIFY_TXT_HOST"
        val_key = f"{mp.upper()}_VERIFY_TXT_VALUE"
        host_entry = next((e for e in items if e.get('key') == host_key), None)
        val_entry = next((e for e in items if e.get('key') == val_key), None)
        h_val = host_entry.get('value_or_masked', '') if host_entry else ''
        v_val = val_entry.get('value_or_masked', '') if val_entry else ''
        h_source = host_entry.get('source', 'none') if host_entry else 'none'
        v_source = val_entry.get('source', 'none') if val_entry else 'none'
        marketplaces.append({
            'key': mp,
            'name': mp.capitalize(),
            'host': h_val,
            'host_source': h_source,
            'value': v_val,
            'value_source': v_source,
        })
        marketplace_txts[mp] = {
            'name': mp.capitalize(),
            'host': h_val,
            'value': v_val,
            'source': v_source if v_source != 'none' else (h_source if h_source in ('ui', 'env') else 'none'),
            'host_source': h_source,
            'value_source': v_source,
            'configured': bool(v_val and v_val.strip()),
        }
    return {'success': True, 'marketplaces': marketplaces, 'marketplace_txts': marketplace_txts, 'custom_txts': custom_txts}


# =========================================================================
# END HYBRID CONFIG & TXT ROUTES
# =========================================================================


# ============ WEBMAIL CATCH-ALL PURELYMAIL INTEGRATED INTO THE CRM (IMAP / SMTP SSL + PORTFOLIO.DB) ============

def _purelymail_app_password_read(conn, raw_value):
    """BATCH-2: transparent read of the app_settings-persisted PurelyMail app
    password. Accepts legacy plaintext, enc:v3: or enc:v2: (AAD-bound).
    - enc: blob with the right AAD -> decrypted plaintext (no rewrite).
    - enc: blob with a foreign AAD / legacy enc:v1 / tamper -> '' (rejected,
      a warning is printed - never the value).
    - legacy plaintext -> re-encrypted to enc:v3: in place (auto-migration,
      idempotent) and the plaintext is returned.
    No network access; safe to call from the boot block and from tests."""
    v = str(raw_value or '').strip()
    if not v:
        return ''
    if v.startswith('enc:'):
        try:
            _mk = CONFIG_STORE._get_master_key(conn)
            _dec = CONFIG_STORE._decrypt_secret(v, _mk, aad=PURELYMAIL_PWD_AAD)
            if _dec:
                return _dec
            print('[VAULT] %s: stored enc: value rejected '
                  '(foreign AAD, legacy enc:v1 or tamper) - ignored' % PURELYMAIL_PWD_KEY)
            return ''
        except Exception as e:
            print('[VAULT] %s: decryption warning: %s' % (PURELYMAIL_PWD_KEY, e))
            return ''
    # Legacy plaintext: auto-migrate to enc:v3: at rest (best effort - the
    # plaintext is still returned so the flow never breaks on the migration).
    try:
        _mk = CONFIG_STORE._get_master_key(conn)
        _enc = CONFIG_STORE._encrypt_secret(v, _mk, aad=PURELYMAIL_PWD_AAD)
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (PURELYMAIL_PWD_KEY, _enc))
        conn.commit()
        print('[VAULT] %s: legacy plaintext value auto-migrated to enc:v3: at rest'
              % PURELYMAIL_PWD_KEY)
    except Exception as e:
        print('[VAULT] %s: auto-migration warning: %s' % (PURELYMAIL_PWD_KEY, e))
    return v


def _resolve_purelymail_inbox_credentials(conn=None, auto_create_app_password=True):
    """Resolves (inbox_user, app_password) from .env or app_settings (portfolio.db).
    If app_password is missing but PURELYMAIL_API_KEY is configured, automatically generates
    an App Password via POST /api/v0/createAppPassword and persists it in app_settings
    (BATCH-2: encrypted at rest as enc:v3:)."""
    # GUARD (2026-11-24): fail-closed - in test mode, NEVER resolve
    # (let alone create/persist) production SMTP credentials.
    if os.environ.get('CRM_TEST_MODE') == '1':
        raise RuntimeError(
            'PurelyMail credentials resolution blocked in test mode '
            '(CRM_TEST_MODE=1): no production credential read allowed.')
    own = conn is None
    if own:
        conn = get_db()
    try:
        s_map = _get_db_settings_map(conn)
        inbox_user = (
            PURELYMAIL.resolve_inbox_user()
            or (s_map.get('purelymail_inbox_user') or '').strip().lower()
        )
        app_pwd = (
            PURELYMAIL.env_app_password
            or _purelymail_app_password_read(conn, s_map.get('purelymail_app_password'))
        )
        if inbox_user and not app_pwd and auto_create_app_password and PURELYMAIL.api_token:
            created = PURELYMAIL.create_app_password(inbox_user, name="DomainHub-CRM-Inbox")
            inbox_user = created['inbox_user']
            app_pwd = created['app_password']
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES ('purelymail_inbox_user', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (inbox_user,)
            )
            # BATCH-2: new app passwords are stored encrypted at rest (enc:v3:).
            _mk = CONFIG_STORE._get_master_key(conn)
            _pwd_enc = CONFIG_STORE._encrypt_secret(app_pwd, _mk, aad=PURELYMAIL_PWD_AAD)
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES ('purelymail_app_password', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_pwd_enc,)
            )
            conn.commit()
        return inbox_user, app_pwd
    finally:
        if own:
            conn.close()


# ============ ADVANCED INVESTOR FEATURES (EPP, LOCK, ARBITRAGE, LTO, LANDER PROBE) ============



_RENEWAL_ARBITRAGE_CACHE = {'ts': 0, 'payload': None}  # 600 s in-memory cache (registrar rate cards rarely change)


def _is_public_hostname(hostname):
    """Anti-SSRF (webhook policy): delegation to services/ssrf.py.
    True only if the hostname exists (DNS ok) and resolves EXCLUSIVELY to
    strictly global (public) addresses."""
    return ssrf.is_public_hostname(hostname)


def _validate_probe_url(url):
    """Valid HTTP probe target (webhooks): delegation to
    services/ssrf.py. Raises ValueError on a non-public target (loopback,
    RFC1918, cloud metadata, link-local, multicast, reserved)."""
    return ssrf.validate_public_url(url)


# ============ TYPESAFE AI (SYSTEM ONE / JEV) DECISION ENGINE ENDPOINTS ============



# ============ SECURITY HARDENING ============
# Defense: host header poisoning, flood/DDoS, clickjacking, XSS, sniffing,
# search engine indexing, credential stuffing (in addition to the existing login lock).
import hmac

def _trusted_hosts():
    hosts = {'127.0.0.1', 'localhost'}
    try:
        h = urllib.parse.urlparse(APP_URL).hostname
        if h:
            hosts.add(h.lower())
    except Exception:
        pass
    return hosts

TRUSTED_HOSTS = _trusted_hosts()

# Global per-IP rate limit (anti flood / low-level DDoS):
# 1000 requests / 5 min. The local dev server and single-user CRM use
# stay far below the threshold; a stuffing bot or a flood exceeds it quickly.
RATE_LIMIT_MAX = 1000
RATE_LIMIT_WINDOW = 300
RATE_LIMIT_EXEMPT = ('/robots.txt', '/api/health')
# P0-2 (audit hardening): the counters live in portfolio.db (rate_limit_state)
# instead of a per-process dict, so gunicorn multi-worker deployments share
# the SAME limit (the previous in-memory bucket was per-process and the
# threshold was split across workers -> bypassable under multi-worker).
# P1 (2026-11-27 audit): _rate_limit_check runs its whole read-decide-write
# block in a single BEGIN IMMEDIATE transaction -> the counter can never be
# read stale with respect to the decision (zero measured overshoot under
# 100 concurrent threads AND multiple processes, isolated benchmark).
_SECURITY_STATE_LOCK = threading.Lock()  # P0-2: reserved for non-atomic security-state ops (multi-thread); no per-process security state remains
_rl_purge_state = {'last': 0.0, 'calls': 0}  # PURGE THROTTLE ONLY (never security-critical state)
RATE_LIMIT_PURGE_MAX_AGE = 600  # rows whose window AND lock are both this old get purged


def _security_state_db_active():
    """P0-2: the DB-backed security state (rate limit / login lockout) is
    skipped under the isolated test suite (CRM_TEST_MODE=1) so the suite never
    writes rate_limit_state rows into the production portfolio.db. Tests that
    cover the logic call the helpers directly against a temporary DB."""
    return os.environ.get('CRM_TEST_MODE') != '1'


# P3-1 (2026-11-27): throttled structured logging for security-infra DB errors
# (rate-limit / login-lock storage). Per-exception-class state: a line is
# emitted at most once per 60 s window; repeats are counted and folded into
# the next line. Prevents log flooding while keeping every failure visible.
_SECURITY_STORAGE_ERR = {'lock': threading.Lock(), 'last': {}, 'suppressed': {}}
_SECURITY_STORAGE_ERR_WINDOW_S = 60


def _log_security_storage_error(event, exc, path):
    """P3-1: structured, secret-free, throttled log line for a security
    infrastructure database error (event e.g. 'rate_limit_storage_error').

    Sanitization rules (mandatory):
      - path = URL path only (the query string is NEVER logged: it can carry
        tokens, emails or other personal data);
      - exception class name only (never the message: SQLite errors can embed
        file details; headers, cookies and credentials are never in scope);
      - at most one line per exception class per 60 s window, repeats are
        suppressed and reported as a count on the next line.
    The request decision (fail-open) is handled by the caller and is NOT
    affected by this function - observability only."""
    cls = type(exc).__name__
    now = time.time()
    with _SECURITY_STORAGE_ERR['lock']:
        last = _SECURITY_STORAGE_ERR['last'].get(cls, 0.0)
        if now - last < _SECURITY_STORAGE_ERR_WINDOW_S:
            _SECURITY_STORAGE_ERR['suppressed'][cls] = \
                _SECURITY_STORAGE_ERR['suppressed'].get(cls, 0) + 1
            return
        _SECURITY_STORAGE_ERR['last'][cls] = now
        extra = _SECURITY_STORAGE_ERR['suppressed'].pop(cls, 0)
    safe_path = (path or '').split('?', 1)[0].split('#', 1)[0]
    ts = datetime.now(timezone.utc).isoformat()
    msg = ('[SECURITY] event=%s exc=%s path=%s fail_open=true ts=%s'
           % (event, cls, safe_path, ts))
    if extra:
        msg += ' (%d more suppressed within the 60 s window)' % extra
    print(msg)


def _rate_limit_check(ip):
    """DB-backed per-IP fixed-window counter (rate_limit_state, key 'rl:<ip>').
    Returns True when the IP is over RATE_LIMIT_MAX requests / RATE_LIMIT_WINDOW
    seconds (the request is NOT counted); False otherwise (request counted).
    Shared across gunicorn workers (P0-2 audit hardening).
    Atomicity (P1, 2026-11-27 audit): the whole read-decide-write block runs in
    a single BEGIN IMMEDIATE transaction on ONE connection - the SQLite write
    lock is held from BEGIN to COMMIT, so the read can never be stale with
    respect to the decision (the previous check-then-act race allowed up to 61
    extra requests under 100 concurrent threads; now: zero measured overshoot,
    threads AND processes). A rejected request writes NOTHING (no-op commit =
    zero WAL growth, benchmark-verified). Busy/locked: the 15 s busy timeout of
    get_db() applies; on any DB error the transaction is ROLLED BACK and the
    exception PROPAGATES to the gate's existing fail-open policy - a failed
    transaction is never silently converted into an allow/deny decision."""
    now = time.time()
    key = 'rl:' + ip
    conn = get_db()
    # Autocommit mode: this function owns an explicit BEGIN IMMEDIATE ... COMMIT
    # transaction on this connection (legacy auto-BEGIN would defeat it).
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT counter, window_start FROM rate_limit_state WHERE key = ? LIMIT 1",
                (key,)).fetchone()
            if row is None or (now - float(row['window_start'])) >= RATE_LIMIT_WINDOW:
                # First request of a (new) window. Under the write lock, no
                # concurrent first request can interleave anymore (the previous
                # "reset to 1 instead of 2" trade-off is gone by construction).
                limited = False
                conn.execute(
                    "INSERT INTO rate_limit_state (key, counter, window_start, locked_until) "
                    "VALUES (?, 1, ?, 0) "
                    "ON CONFLICT(key) DO UPDATE SET counter = 1, window_start = ?",
                    (key, now, now))
            else:
                count = int(row['counter'] or 0)
                if count >= RATE_LIMIT_MAX:
                    # Window full: reject WITHOUT incrementing - no write at all.
                    limited = True
                else:
                    limited = False
                    conn.execute(
                        "UPDATE rate_limit_state SET counter = counter + 1 WHERE key = ?", (key,))
            # Throttled purge of expired rows (rate-limit and login keys alike):
            # a row is purged only when its window AND its lock are both expired.
            # Same transaction as the counter write (one write-lock acquisition).
            due = False
            with _SECURITY_STATE_LOCK:
                _rl_purge_state['calls'] += 1
                due = (_rl_purge_state['calls'] >= 500) or (
                    now - _rl_purge_state['last'] >= 300)
                if due:
                    _rl_purge_state['last'] = now
                    _rl_purge_state['calls'] = 0
            if due:
                purge_at = now - RATE_LIMIT_PURGE_MAX_AGE
                conn.execute(
                    "DELETE FROM rate_limit_state WHERE window_start < ? AND locked_until < ?",
                    (purge_at, purge_at))
            conn.commit()
            return limited
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()


def _get_client_ip():
    """Anti-spoofing client IP: X-Forwarded-For is only consulted behind a
    declared trust proxy (CRM_TRUST_PROXY=1 or CRM_SECURE_COOKIES=1 - both
    auto-enabled on APP_URL=https://); otherwise strictly remote_addr
    (a forgeable XFF never counts)."""
    if _trust_proxy_on() or _secure_cookies_on():
        xff = (request.headers.get('X-Forwarded-For') or '').strip()
        if xff:
            first = xff.split(',')[0].strip()
            if first:
                return first
    return (request.remote_addr or 'unknown').strip() or 'unknown'


@app.before_request
def _security_gate():
    # 1) Host header: reject unknown OR empty hosts (poisoning, cache, hostile links)
    host = (request.headers.get('Host') or '').split(':')[0].lower()
    if not host or host not in TRUSTED_HOSTS:
        if request.path.startswith('/api/'):
            return jsonify({'success': False, 'error': 'Host not allowed'}), 400
        return Response('400 Bad Request', status=400)
    # 2) Per-IP rate limit (flood / DDoS) - P0-2 (audit hardening): DB-backed
    #    (rate_limit_state table) so the limit is SHARED across gunicorn
    #    workers (the previous in-memory bucket was per-process and bypassable
    #    under multi-worker). Skipped under CRM_TEST_MODE=1 (test isolation).
    if request.path in RATE_LIMIT_EXEMPT or not _security_state_db_active():
        return None
    ip = _get_client_ip()
    try:
        limited = _rate_limit_check(ip)
    except Exception as _rl_e:
        # Fail-open on a transient DB error: rate limiting must never take
        # the whole app down (WAL + 15 s busy timeout make this extremely
        # rare). P3-1: the failure is now logged as a structured, throttled,
        # secret-free line (event + exception class + sanitized path) instead
        # of a bare message dump - the fail-open decision is unchanged.
        _log_security_storage_error('rate_limit_storage_error', _rl_e, request.path)
        limited = False
    if limited:
        if request.path.startswith('/api/'):
            return jsonify({'success': False, 'error': 'Too many requests - 5 min pause (rate limit).'}), 429
        return Response('429 Too Many Requests', status=429)
    return None


@app.after_request
def _security_headers(resp):
    """Security headers on all responses (API + HTML)."""
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('X-Frame-Options', 'DENY')  # anti clickjacking
    resp.headers.setdefault('Content-Security-Policy',
                            "frame-ancestors 'none'; object-src 'none'; base-uri 'self'")
    resp.headers.setdefault('Referrer-Policy', 'no-referrer')  # never leak the URL
    resp.headers.setdefault('Cross-Origin-Opener-Policy', 'same-origin')
    resp.headers.setdefault('Cross-Origin-Resource-Policy', 'same-origin')
    if app.config.get('SESSION_COOKIE_SECURE'):  # HTTPS (CapRover) only
        resp.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')
    ct = resp.headers.get('Content-Type') or ''
    if ct.startswith('text/html'):
        resp.headers.setdefault('X-Robots-Tag', 'noindex, nofollow')  # anti indexing
    return resp


# ============ CRM AUTHENTICATION (page /login) ============
# Policy:
#  - Credentials: ADMIN_USERNAME / ADMIN_PASSWORD in the env (.env / CapRover).
#    If absent: an account is auto-generated on first start (password displayed
#    ONCE in the console) then stored as a PBKDF2 hash (werkzeug) in app_settings.
#  - SECRET_KEY: env if provided. In DEVELOPMENT mode (local .env, no VPS
#    context) an absent secret is auto-generated and persisted in app_settings
#    (the CapRover DB volume preserves it between redeploys). In PRODUCTION
#    mode (CRM_ENV=production, VPS/container context or APP_URL=https://) an
#    absent secret is a FATAL boot error: a DB-persisted fallback would let a
#    DB/volume backup forge sessions and decrypt the cfg: vault (audit P0-1).
#  - Session: HttpOnly cookie + SameSite=Lax (Secure AUTO on APP_URL=https://,
#    forceable with CRM_SECURE_COOKIES=1, explicit opt-out =0).
#    Lifetime 12 h. On CapRover the browser is always on HTTPS.
#  - Brute-force: 5 failures / 15 min per IP -> 15 min lock + Telegram alert.
#    DB-backed (rate_limit_state): shared across gunicorn workers (audit P0-2).
#  - Everything is protected except: /login, /api/health, /static/, /favicon.ico.
import secrets as _auth_secrets
from werkzeug.security import check_password_hash, generate_password_hash

AUTH_USER = None
AUTH_HASH = None
# P0-2 (audit hardening): the brute-force lockout state (failure counters +
# locks) lives in portfolio.db (rate_limit_state, key 'login:<ip>') instead of
# per-process dicts, so the lockout is SHARED across gunicorn workers (the
# previous in-memory dicts were per-process: an attacker's attempts were split
# across workers and the lockout never triggered under multi-worker).
LOGIN_MAX_FAILURES = 5
LOGIN_FAIL_WINDOW = 900   # seconds - the failure-counting window (15 min)
LOGIN_LOCK_SECONDS = 900  # seconds - the lockout duration after the 5th failure


def _login_read_lock(ip):
    """DB-backed login lockout: returns the unlock timestamp (0.0 = not locked)."""
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT locked_until FROM rate_limit_state WHERE key = ? LIMIT 1",
            ('login:' + ip,)).fetchone()
        return float(row['locked_until'] or 0) if row else 0.0
    finally:
        conn.close()


def _login_record_failure(ip):
    """DB-backed brute-force accounting: LOGIN_MAX_FAILURES failures inside
    LOGIN_FAIL_WINDOW seconds -> a LOGIN_LOCK_SECONDS lock (P0-2).
    Returns (locked_out, remaining_attempts)."""
    now = time.time()
    key = 'login:' + ip
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT counter, window_start FROM rate_limit_state WHERE key = ? LIMIT 1",
            (key,)).fetchone()
        if row is None or (now - float(row['window_start'])) >= LOGIN_FAIL_WINDOW:
            # New counting window: this failure is the first one.
            conn.execute(
                "INSERT INTO rate_limit_state (key, counter, window_start, locked_until) "
                "VALUES (?, 1, ?, 0) "
                "ON CONFLICT(key) DO UPDATE SET counter = 1, window_start = excluded.window_start, locked_until = 0",
                (key, now))
            locked_out, remaining = False, LOGIN_MAX_FAILURES - 1
        else:
            count = int(row['counter'] or 0) + 1
            if count >= LOGIN_MAX_FAILURES:
                conn.execute(
                    "UPDATE rate_limit_state SET counter = ?, window_start = ?, locked_until = ? WHERE key = ?",
                    (LOGIN_MAX_FAILURES, now, now + LOGIN_LOCK_SECONDS, key))
                locked_out, remaining = True, 0
            else:
                conn.execute("UPDATE rate_limit_state SET counter = ? WHERE key = ?", (count, key))
                locked_out, remaining = False, LOGIN_MAX_FAILURES - count
        conn.commit()
        return locked_out, remaining
    finally:
        conn.close()


def _login_clear_failures(ip):
    """DB-backed: clears the failure counter after a successful login.
    Never clears an ACTIVE lock (locked_until in the future is preserved)."""
    conn = get_db()
    try:
        conn.execute(
            "DELETE FROM rate_limit_state WHERE key = ? AND locked_until < ?",
            ('login:' + ip, time.time()))
        conn.commit()
    finally:
        conn.close()


def _auth_exempt(path):
    if path in ('/login', '/api/health', '/favicon.ico', '/robots.txt'):
        return True
    if path.startswith('/static/'):
        return True
    return False


def _get_csrf_token():
    """Per-session CSRF token: generated once per session, regenerated at each
    successful authentication (anti-fixation). Exposed to templates via _inject_auth."""
    if not session.get('csrf_token'):
        session['csrf_token'] = _auth_secrets.token_hex(32)
    return session['csrf_token']


def init_auth():
    global AUTH_USER, AUTH_HASH
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()

    def get_setting(k):
        r = cursor.execute("SELECT value FROM app_settings WHERE key=?", (k,)).fetchone()
        return r["value"] if r else None

    def set_setting(k, v):
        cursor.execute("INSERT INTO app_settings (key, value) VALUES (?, ?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
        conn.commit()

    # --- SECRET_KEY (env > DB > generation) ---
    # P0-1 (audit hardening): in PRODUCTION the secret MUST come from the
    # environment. Persisting an auto-generated secret in portfolio.db in
    # production would let a DB/volume backup forge sessions and decrypt the
    # cfg: vault. Development mode keeps the historical auto-generated
    # + persisted behavior (local workflow never broken).
    env_secret = os.getenv('SECRET_KEY', '').strip()
    _crm_prod = CONFIG_STORE.is_production_deployment()
    if _crm_prod and env_secret and (
            len(env_secret) < 32
            or env_secret.lower().startswith(('change-me', 'demo-only'))):
        print('[AUTH] FATAL: SECRET_KEY in the environment is a weak or placeholder '
              'value (< 32 chars or starts with change-me / demo-only) and this is a '
              'PRODUCTION deployment (audit P1-5).')
        print('[AUTH] Fix: set SECRET_KEY to 64 random hex (openssl rand -hex 32).')
        sys.exit(1)
    if not env_secret and _crm_prod:
        print('[AUTH] FATAL: SECRET_KEY is missing from the environment and this is a '
              'PRODUCTION deployment (CRM_ENV=production, VPS/container context, or '
              'APP_URL=https://).')
        print('[AUTH] Refusing to boot with a DB-persisted fallback secret (audit P0-1).')
        print('[AUTH] Fix: set SECRET_KEY in the environment (64 random hex: openssl rand -hex 32).')
        print('[AUTH] Local development (no VPS context, http:// APP_URL, or explicit '
              'CRM_ENV=development) keeps the auto-generated + persisted behavior.')
        sys.exit(1)
    if env_secret:
        app.secret_key = env_secret
    else:
        db_secret = get_setting('secret_key')
        if not db_secret:
            db_secret = _auth_secrets.token_hex(32)
            set_setting('secret_key', db_secret)
            print('[AUTH] SECRET_KEY missing from the env -> generated and persisted in app_settings (portfolio.db).')
        app.secret_key = db_secret

    # --- Admin credentials (env > DB > generation) ---
    env_user = os.getenv('ADMIN_USERNAME', '').strip()
    env_pass = os.getenv('ADMIN_PASSWORD', '').strip()
    if _crm_prod and env_pass in ('change-me-strong-password',
                                  'demo-admin-change-me'):
        print('[AUTH] FATAL: ADMIN_PASSWORD in the environment is a known '
              'placeholder (change-me-strong-password / demo-admin-change-me) '
              'and this is a PRODUCTION deployment (audit P1-5).')
        print('[AUTH] Fix: set ADMIN_PASSWORD to a strong unique value.')
        sys.exit(1)
    if env_user and env_pass:
        AUTH_USER = env_user
        AUTH_HASH = generate_password_hash(env_pass)
        set_setting('admin_user', AUTH_USER)
        set_setting('admin_password_hash', AUTH_HASH)
        print(f'[AUTH] Authentication active - user: {env_user}')
    else:
        db_user = get_setting('admin_user')
        db_hash = get_setting('admin_password_hash')
        if db_user and db_hash:
            AUTH_USER, AUTH_HASH = db_user, db_hash
            print(f'[AUTH] Authentication active (account persisted in DB) - user: {AUTH_USER}')
        else:
            AUTH_USER = 'admin'
            new_pass = _auth_secrets.token_urlsafe(18)
            AUTH_HASH = generate_password_hash(new_pass)
            set_setting('admin_user', AUTH_USER)
            set_setting('admin_password_hash', AUTH_HASH)
            print('[AUTH] ADMIN_USERNAME/ADMIN_PASSWORD missing -> account auto-generated:')
            print(f'[AUTH]   user : {AUTH_USER}')
            print(f'[AUTH]   PASS : {new_pass}   <-- TO KEEP, single display at startup')
    conn.close()

    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    # AUTO on APP_URL=https:// (explicit opt-out CRM_SECURE_COOKIES=0)
    app.config['SESSION_COOKIE_SECURE'] = _secure_cookies_on()
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=12)


@app.before_request
def _require_auth():
    if _auth_exempt(request.path):
        return None
    if session.get('authed'):
        # CSRF: every mutating verb (except exempt paths) must present the session
        # token (X-CSRF-Token header or csrf_token form field), compared
        # in constant time.
        if request.method in ('POST', 'PUT', 'DELETE', 'PATCH'):
            token = request.headers.get('X-CSRF-Token') or request.form.get('csrf_token') or ''
            expected = session.get('csrf_token') or ''
            if (not token or not expected
                    or not hmac.compare_digest(token.encode('utf-8'), expected.encode('utf-8'))):
                if request.path.startswith('/api/'):
                    return jsonify({'success': False, 'error': 'Invalid or missing CSRF token'}), 403
                return Response('403 Forbidden - Invalid or missing CSRF token', status=403)
        return None
    if request.path.startswith('/api/'):
        return jsonify({'success': False, 'error': 'Authentication required', 'login_url': '/login'}), 401
    nxt = request.path + ('?' + request.query_string.decode() if request.query_string else '')
    return redirect('/login?next=' + urllib.parse.quote(nxt, safe=''))


# The maintenance gate is registered HERE (not at its
# definition site) so that it runs LAST among the before_request hooks:
# host/rate-limit -> auth/CSRF -> maintenance. Order: 401/403 win over 409.
app.before_request(_maintenance_gate)


# In-flight MUTATING request counter. Registered
# AFTER the maintenance gate: a request rejected by the gate (409) never
# reaches this hook and is never counted. Exempt paths (health, the restore
# flow itself, job polling) are never counted: the restore confirm request
# must not be part of the drain target it is draining (no self-deadlock).
@app.before_request
def _inflight_mutation_count():
    if request.method not in ('POST', 'PUT', 'DELETE', 'PATCH'):
        return None
    if _maintenance_exempt_path(request.path):
        return None
    with _INFLIGHT_MUTATIONS['lock']:
        _INFLIGHT_MUTATIONS['n'] += 1
    g.crm_inflight_mutation = True
    return None


@app.after_request
def _inflight_mutation_done(response):
    # after_request runs for EVERY completed request (including 4xx/5xx and
    # error-handler responses), so the decrement always happens exactly once
    # per counted request.
    try:
        if getattr(g, 'crm_inflight_mutation', False):
            with _INFLIGHT_MUTATIONS['lock']:
                _INFLIGHT_MUTATIONS['n'] = max(0, _INFLIGHT_MUTATIONS['n'] - 1)
    except RuntimeError:
        pass  # no app context (defensive; cannot happen in after_request)
    return response


@app.context_processor
def _inject_auth():
    user_val = session.get('user') if session.get('authed') else None
    disp_name = os.getenv('ADMIN_DISPLAY_NAME', '').strip() or user_val or 'Administrator'
    initials = os.getenv('ADMIN_INITIALS', '').strip()
    if not initials:
        parts = [p[0].upper() for p in disp_name.split() if p]
        initials = ''.join(parts[:2]) if parts else 'AD'
    return {
        'current_user': user_val,
        'csrf_token': _get_csrf_token(),
        'admin_display_name': disp_name,
        'admin_initials': initials,
        'app_name': os.getenv('APP_NAME', '').strip() or APP_NAME,
        'app_url': os.getenv('APP_URL', '').strip() or APP_URL,
        'app_brand_subtitle': os.getenv('APP_BRAND_SUBTITLE', '').strip() or 'Investor Portfolio Console',
        # P3-2: dynamic application table count (never hardcode it in HTML).
        'db_table_count': get_app_table_count(),
    }


# ============ LIVE TERMINAL LOGS (app.py) - API (authenticated via _require_auth) ============

_TERMINAL_LEVELS = ('ALL', 'ERROR', 'WARN', 'HTTP', 'CRON', 'SUCCESS', 'INFO')


def get_terminal_logs(level=None, search=None, limit=None):
    """Reads the in-memory log buffer (masked) for the AI assistant.
    Injected via assistant.init(get_terminal_logs=...); file fallback handled on the assistant side."""
    lvl = (level or 'ALL').strip().upper()
    if lvl not in _TERMINAL_LEVELS:
        lvl = 'ALL'
    try:
        n = int(limit) if limit is not None else 100
    except (TypeError, ValueError):
        n = 100
    n = max(1, min(int(n), 500))
    search_l = (search or '').strip().lower()
    with _TERMINAL_LOGS_LOCK:
        all_lines = list(APP_RUNTIME_LOGS)
    filtered = [ln for ln in all_lines if (lvl == 'ALL' or ln['level'] == lvl)]
    if search_l:
        filtered = [ln for ln in filtered if search_l in ln['text'].lower() or search_l in ln['ts'].lower()]
    tail = filtered[-n:]
    return {
        'source': 'APP_RUNTIME_LOGS (masked in-memory buffer) + logs/crm_app.log',
        'count': len(tail),
        'last_id': tail[-1]['id'] if tail else (all_lines[-1]['id'] if all_lines else 0),
        'lines': tail,
    }


# --- Initialization run at import: dev (app.run) AND prod (gunicorn/CapRover) ---
# gunicorn imports the app:app module without going through __main__, hence the module-level init.
# CRM_NO_BOOT=1 skips this block (import without DB/network side effects for the
# isolated tests); by default (flag absent) the behavior is strictly identical.
if not CRM_NO_BOOT:
    _ensure_schema()
    get_app_table_count(force=True)  # P3-2: prime the dynamic table count
    init_auth()
    # BATCH-2: auto-migrate a legacy plaintext purelymail_app_password to
    # enc:v3: at rest (no-op when already encrypted; never blocks the boot).
    try:
        _pm_conn = get_db()
        try:
            _pm_map = _get_db_settings_map(_pm_conn)
            if (_pm_map.get('purelymail_app_password') or '').strip():
                _purelymail_app_password_read(
                    _pm_conn, _pm_map['purelymail_app_password'])
        finally:
            _pm_conn.close()
    except Exception as e:
        print('[VAULT] purelymail_app_password boot migration warning: %s' % e)

    # If the previous process died
    # mid-restore, the durable journal (outside the database) is in a
    # non-terminal state. Normal operation is BLOCKED (mutations 409, reason
    # 'restore_incomplete') until an operator reconciles via
    # POST /api/settings/restore-reconcile. A terminal journal
    # (RESTORE_COMPLETED / RESTORE_ROLLED_BACK / RESTORE_FAILED) imposes
    # nothing.
    _boot_journal = DB_RESTORE.RestoreJournal(DATA_DIR)
    if _boot_journal.is_incomplete():
        _boot_journal_doc = _boot_journal.load() or {}
        _MAINTENANCE['active'] = True
        _MAINTENANCE['reason'] = 'restore_incomplete'
        print('[RESTORE] INCOMPLETE RESTORE JOURNAL DETECTED '
              '(state=%s, op_id=%s, updated=%s).' % (
                  _boot_journal_doc.get('state'),
                  _boot_journal_doc.get('op_id'),
                  _boot_journal_doc.get('updated_at')))
        print('[RESTORE] Mutating operations are BLOCKED (409) until the '
              'restore is reconciled: POST /api/settings/restore-reconcile '
              '(action: verify_and_finish | rollback_to_backup).')

    # --- DB overrides: apply the UI configs (.env) and refresh the log masking ---
    try:
        _db_override_conn = get_db()
        _nb_overrides = CONFIG_STORE.apply_db_overrides_to_environ(_db_override_conn)
        _db_override_conn.close()
        _refresh_env_secret_values()
        if _nb_overrides:
            print(f'[CONFIG] {_nb_overrides} DB app_settings overrides applied.')
        else:
            print('[CONFIG] No DB app_settings override (everything from .env/env).')
    except Exception as _ce:
        print(f'[CONFIG] apply_db_overrides error: {_ce}')
    try:
        _init_conn = get_db()
        _refresh_days_until_expiry(_init_conn)
        _init_conn.close()
    except Exception as e:
        print(f"[EXPIRY] startup refresh days_until_expiry: {e}")
else:
    # BATCH-1 (NullSession): under CRM_NO_BOOT=1 init_auth() never runs at
    # import, and its lazy call inside login_page() happens AFTER the session
    # interface is opened (Flask opens the session at request-context push).
    # Without a secret, the first request touching the session raises
    # RuntimeError('The session is unavailable because no secret key was set').
    # Guarantee a session-capable secret at import: env SECRET_KEY > ephemeral
    # (init_auth() at first /login keeps its env > DB > generate precedence).
    if not app.secret_key:
        app.secret_key = os.environ.get('SECRET_KEY', '').strip() or _auth_secrets.token_hex(32)
print("=" * 60)
print("  DOMAIN PORTFOLIO CRM - ULTIMATE EDITION")
print("=" * 60)

# --- CRM Domain Assistant (AI agent): injection of all CRM actions and portfolio.db tables ---
import assistant as ASSISTANT
# ---------------------------------------------------------------------------
# Full parity: internal wrappers exposed to the AI Assistant.
# Each wrapper reuses the logic of the existing routes (test_request_context
# when the route depends on request) without ever exposing .env or the
# app_settings secrets. The results then pass through _sanitize_for_llm on the assistant side.
# ---------------------------------------------------------------------------
_ASSIST_MP_SYNC_FNS = {
    'afternic': 'api_afternic_sync',
    'spaceship': 'api_sellerhub_sync',
    'sellerhub': 'api_sellerhub_sync',
    'atom': 'api_atom_sync',
    'sedo': 'api_sedo_sync',
    'dynadot': 'api_dynadot_sync_marketplace',
    'unstoppable': 'api_ud_sync_marketplace',
    'ud': 'api_ud_sync_marketplace',
}
_ASSIST_SVC_SYNC_FNS = {
    'cloudflare': 'api_cloudflare_sync',
    'purelymail': 'api_purelymail_sync',
}


def _resp_to_dict(resp):
    """Normalizes a route response (Response or (Response, code)) into a dict."""
    code = 200
    if isinstance(resp, tuple):
        resp, code = resp
    data = resp.get_json(silent=True) if hasattr(resp, 'get_json') else None
    if not isinstance(data, dict):
        data = {'raw': str(resp)[:300]}
    if code >= 400 and not data.get('success'):
        data['success'] = False
        data.setdefault('error', data.get('error') or ('HTTP %d' % code))
    return data


def _assistant_sync_crm_source(scope, target):
    out = {'scope': scope, 'results': {}}
    sc = (scope or 'all').strip().lower()
    tg = (target or '').strip().lower()

    def _run(key, fn_name, ctx=None):
        try:
            with app.test_request_context(**(ctx or {})):
                out['results'][key] = _resp_to_dict(globals()[fn_name]())
        except Exception as e:
            out['results'][key] = {'success': False, 'error': str(e)[:160]}

    if sc in ('marketplace', 'all'):
        keys = [tg] if tg and sc == 'marketplace' else list(_ASSIST_MP_SYNC_FNS.keys())
        seen = set()
        seen_fns = set()  # dedup by target function (not just alias)
        for k in keys:
            fn_name = _ASSIST_MP_SYNC_FNS.get(k)
            # neither an alias already seen nor a function already scheduled
            # (api_sellerhub_sync and api_ud_sync_marketplace run only once).
            if fn_name is None or k in seen or fn_name in seen_fns:
                continue
            seen.add(k)
            seen_fns.add(fn_name)
            _run(k, fn_name)
    if sc in ('service', 'all'):
        keys = [tg] if tg and sc == 'service' else list(_ASSIST_SVC_SYNC_FNS.keys())
        for k in keys:
            fn_name = _ASSIST_SVC_SYNC_FNS.get(k)
            if fn_name:
                _run(k, fn_name)
    if sc in ('registrar', 'all'):
        try:
            adapters = RegistrarManager.get_all_configured_adapters() or []
        except Exception:
            adapters = []
        names = [tg] if tg and sc == 'registrar' else [a.name for a in adapters]
        for n in names:
            if n:
                _run(n, 'api_registrar_sync_provider', ctx={'json': {'provider': n}})
    out['success'] = all(bool(v.get('success')) for v in out['results'].values()) if out['results'] else False
    return out


def _assistant_test_sales_lander(domain, lander=None):
    with app.test_request_context(json={'lander': (lander or '')}):
        return _resp_to_dict(api_domain_test_sales_lander(domain))


def _assistant_push_txt_batch(domains, marketplaces=None, include_custom=False, dry_run=True):
    with app.test_request_context(json={
        'domains': domains,
        'marketplaces': marketplaces or [],
        'include_custom': bool(include_custom),
        'dry_run': bool(dry_run),
    }):
        return _resp_to_dict(api_txt_push_batch())


def _assistant_manage_installments(action, payload):
    if action == 'create':
        with app.test_request_context(json=payload or {}):
            resp = api_installment_create()
    elif action == 'record_payment':
        pid = None
        try:
            pid = int((payload or {}).get('plan_id'))
        except (TypeError, ValueError):
            return {'success': False, 'error': 'invalid plan_id'}
        with app.test_request_context(json={'amount': (payload or {}).get('amount')}):
            resp = api_installment_payment(pid)
    else:
        return {'success': False, 'error': 'unknown action'}
    return _resp_to_dict(resp)


def _assistant_snapshots_and_weekly(action):
    if action == 'list_snapshots':
        items = []
        conn = get_db()
        try:
            rows = conn.execute("SELECT * FROM portfolio_snapshots ORDER BY id DESC LIMIT 20").fetchall()
            items = [row_to_dict(r) for r in rows]
        finally:
            conn.close()
        for i, it in enumerate(items):
            prev = items[i + 1] if i + 1 < len(items) else None
            it['delta'] = None
            if prev:
                it['delta'] = {f: round(float(it.get(f) or 0) - float(prev.get(f) or 0), 2)
                               for f in SNAPSHOT_KPI_FIELDS}
        return {'success': True, 'count': len(items), 'snapshots': items}
    if action == 'take_snapshot':
        return {'success': True, 'snapshot': take_portfolio_snapshot('manual')}
    if action == 'preview_weekly':
        return {'success': True, 'report': _build_weekly_report()}
    if action == 'send_weekly':
        return _resp_to_dict(api_weekly_report_send())
    return {'success': False, 'error': 'unknown action'}


def _assistant_restore_base_ns(domain_id):
    return _resp_to_dict(api_dns_restore_base(domain_id))


def _assistant_discover_registrars():
    return _resp_to_dict(api_registrar_discover_untracked())


def _assistant_discover_marketplaces():
    with app.test_request_context(query_string={'live': '0'}):
        return _resp_to_dict(api_marketplace_discover_untracked())


def _assistant_park_marketplace(domain_id, marketplace, price=None, park_ns=True):
    """Park flow for the AI assistant: reuses the exact business logic of
    /api/marketplace/park/<id> (Cloudflare lock, TXT verification, listing
    row, parking NS) by calling the route handler in a synthetic request
    context - same rules as the UI button, zero duplication."""
    with app.test_request_context(method='POST', json={
            'marketplace': marketplace, 'price': price, 'park_ns': bool(park_ns)}):
        return _resp_to_dict(api_marketplace_park(domain_id))


def _assistant_unpark_marketplace(domain_id, marketplace):
    """Unpark flow for the AI assistant: reuses the exact business logic of
    /api/marketplace/unpark/<id> (listing removal, mirror cleanup, TXT
    removal incl. the dynamic SellerHub verification TXT, base NS restore)."""
    with app.test_request_context(method='POST', json={
            'marketplace': marketplace, 'delete_txt': True}):
        return _resp_to_dict(api_marketplace_unpark(domain_id))


def _assistant_lead_convert(lead_id, price=None, commission_rate=None, notes=None):
    """Lead -> sale conversion for the AI assistant: reuses the exact
    business logic of /api/leads/<id>/convert (domain_sales row with
    commission/gross/net, 'Vendu' status, delist cascade)."""
    payload = {'notes': (notes or '').strip()}
    if price is not None:
        payload['price'] = price
    if commission_rate is not None:
        payload['commission_rate'] = commission_rate
    with app.test_request_context(method='POST', json=payload):
        return _resp_to_dict(api_lead_convert(lead_id))


def _assistant_settings_overview():
    """Masked settings overview for the AI assistant: the exact business
    logic of GET /api/settings/overview without ?probe (zero network,
    masked TXT variables, no secret value)."""
    with app.test_request_context():
        return _resp_to_dict(api_settings_overview())


def _assistant_settings_probe(connector):
    """Single connector probe for the AI assistant: the exact business
    logic of POST /api/settings/probe/<connector> (status + latency only,
    the key itself is never returned)."""
    with app.test_request_context(method='POST'):
        return _resp_to_dict(api_settings_probe_single(str(connector or '').strip().lower()))


def _assistant_security_posture():
    """VPS/CapRover security posture for the AI assistant (names and
    states only, never a key value)."""
    conn = get_db()
    try:
        return {'success': True, 'posture': CONFIG_STORE.get_security_posture(conn)}
    except Exception as e:
        return {'success': False, 'error': str(e)[:200]}
    finally:
        conn.close()


def _assistant_save_setting(key, value):
    """Saves ONE non-secret setting for the AI assistant: the exact
    business logic of POST /api/settings/config (schema type validation,
    app_settings upsert, audit). The secret filter is enforced BEFORE this
    helper is called (manage_settings_and_probes proposer): an API key
    never transits the LLM chat."""
    with app.test_request_context(method='POST', json={'updates': {str(key): str(value)}}):
        return _resp_to_dict(api_config_save())


def _assistant_white_label(action, payload=None):
    """White-Label Sovereign Lander branding for the AI assistant: the
    exact business logic of GET/POST /api/white_label (strict validation
    of lengths, http(s) URLs, hex color, clarity/ga4 tracker)."""
    if action == 'get':
        with app.test_request_context():
            return _resp_to_dict(api_white_label_get())
    with app.test_request_context(method='POST', json=dict(payload or {})):
        return _resp_to_dict(api_white_label_save())


def _assistant_alert_action(action, payload=None):
    """Alert channels / snapshots / weekly report for the AI assistant:
    the exact business logic of the /api/alert_channels, /api/telegram/test
    and /api/weekly_report routes + the take_portfolio_snapshot worker."""
    p = payload or {}
    if action == 'get_status':
        with app.test_request_context():
            return _resp_to_dict(api_alert_channels_get())
    if action == 'preview_weekly_report':
        with app.test_request_context():
            return _resp_to_dict(api_weekly_report_preview())
    if action == 'send_weekly_report':
        with app.test_request_context(method='POST'):
            return _resp_to_dict(api_weekly_report_send())
    if action == 'test_telegram':
        with app.test_request_context(method='POST'):
            return _resp_to_dict(api_telegram_test())
    if action == 'test_alert_channel':
        chans = [c for c in (p.get('channels') or []) if c in ('slack', 'discord', 'email')]
        with app.test_request_context(method='POST', json={'channels': chans}):
            return _resp_to_dict(api_alert_channels_test())
    if action == 'take_snapshot':
        return take_portfolio_snapshot('manual')
    return {'success': False, 'error': f'unknown alert action: {action}'}


def _assistant_wino_status():
    """Wino configuration status for the AI assistant (no secret exposed)."""
    with app.test_request_context():
        return _resp_to_dict(api_wino_status())


def _assistant_wino_whois(domain):
    """Domain availability check for the AI assistant: the exact business
    logic of GET /api/wino/whois (DNS DoH + RDAP)."""
    with app.test_request_context(query_string={'domain': str(domain or '')}):
        return _resp_to_dict(api_wino_whois())


def _assistant_wino_news_sources():
    """News sources catalogue for the AI assistant (keys masked to last4)."""
    with app.test_request_context():
        return _resp_to_dict(api_wino_news_sources())


def _assistant_wino_news_test(provider):
    """One-click live test of a news source for the AI assistant (real
    request = counted quota, same as the UI)."""
    with app.test_request_context(method='POST', json={'provider': str(provider or '')}):
        return _resp_to_dict(api_wino_news_sources_test())


def _assistant_wino_news_add(payload):
    """Custom News API upsert for the AI assistant: the exact business
    logic of POST /api/wino/custom-news (anti-SSRF before persistence,
    strict validation). The api_key field is intentionally absent from the
    payload: an API key never transits the LLM chat (existing key kept,
    or none for a new row)."""
    with app.test_request_context(method='POST', json=dict(payload or {})):
        return _resp_to_dict(api_wino_custom_news_upsert())


def _assistant_wino_news_delete(custom_id):
    """Deletes a Custom News API for the AI assistant (same business
    logic as DELETE /api/wino/custom-news/<id>)."""
    try:
        cid = int(custom_id)
    except (TypeError, ValueError):
        return {'success': False, 'error': 'custom_id (int) required'}
    with app.test_request_context(method='DELETE'):
        return _resp_to_dict(api_wino_custom_news_delete(cid))


ASSISTANT.init(
    get_db=get_db,
    AFTERNIC=AFTERNIC,
    SELLERHUB=SELLERHUB,
    ATOM=ATOM,
    PURELYMAIL=PURELYMAIL,
    RegistrarManager=RegistrarManager,
    SEDO=SEDO,
    HUB_DYNADOT=HUB_DYNADOT,
    CLOUDFLARE=CLOUDFLARE,
    omni_list=_omni_list_single_domain,
    apply_lander=_apply_sales_lander_for_domain,
    cascade_delist=_cascade_delist_everywhere,
    enable_purelymail=_enable_purelymail_for_domain,
    process_add_domain=_process_add_domain_spec,
    get_terminal_logs=get_terminal_logs,
    # Strict Confirmation Mode by default (auto_execute=False).
    # Explicit opt-in only via ASSISTANT_AUTO_EXECUTE=1 in .env.
    _auto_execute=(os.getenv('ASSISTANT_AUTO_EXECUTE', '0').strip().lower() in ('1', 'true', 'yes')),
    wino_generate=wino_generate,
    mask_secrets=_mask_log_secrets,
    UD_MARKET=UD_MARKET,
    expiry_stage=_expiry_lifecycle_stage,
    audit_dns=audit_dns,
    sync_crm_source=_assistant_sync_crm_source,
    run_truth_verification=_run_truth_verification,
    test_sales_lander=_assistant_test_sales_lander,
    push_txt_batch=_assistant_push_txt_batch,
    sync_renewal_cost=_sync_domain_renewal_cost,
    manage_installments=_assistant_manage_installments,
    snapshots_and_weekly=_assistant_snapshots_and_weekly,
    restore_base_ns=_assistant_restore_base_ns,
    discover_registrars=_assistant_discover_registrars,
    discover_marketplaces=_assistant_discover_marketplaces,
    unstoppable_external_flow=_unstoppable_external_flow,
    park_domain=_assistant_park_marketplace,
    unpark_domain=_assistant_unpark_marketplace,
    lead_convert=_assistant_lead_convert,
    fix_price_drift=_run_fix_price_drift,
    watchlist_check=_run_watchlist_check,
    archive_before_purge=_archive_domain_before_purge,
    mirror_unstoppable_domain=_mirror_unstoppable_domain,
    settings_overview=_assistant_settings_overview,
    settings_probe=_assistant_settings_probe,
    security_posture=_assistant_security_posture,
    save_setting=_assistant_save_setting,
    white_label=_assistant_white_label,
    alert_action=_assistant_alert_action,
    wino_status=_assistant_wino_status,
    wino_whois=_assistant_wino_whois,
    wino_news_sources=_assistant_wino_news_sources,
    wino_news_test=_assistant_wino_news_test,
    wino_news_add=_assistant_wino_news_add,
    wino_news_delete=_assistant_wino_news_delete,
)
# DNRater domain valuation client (pure on-demand method, never executed at
# boot or on a cron): registered in the assistant dependency registry right
# after init - the ASSISTANT.init signature is explicit and stable, and the
# registry is the documented consumption point (_DEPS.get('DNRATER')).
ASSISTANT._DEPS['DNRATER'] = DNRATER
ASSISTANT._DEPS['enqueue_pending_delist'] = _enqueue_pending_delist
ASSISTANT._DEPS['finalize_or_retry_delist'] = _finalize_or_retry_delist
ASSISTANT._DEPS['resolve_purelymail_creds'] = _resolve_purelymail_inbox_credentials



# --- Blueprints (routes moved out of this module) ---
from blueprints import system as _bp_system
app.register_blueprint(_bp_system.bp)
from blueprints.system import api_health, api_job_status, api_export_csv, api_system_sync_all, api_system_all_apis_status, api_system_verify_sales_landers, api_system_terminal_logs, api_system_terminal_logs_clear, api_system_terminal_logs_download, api_cleanup_expired, api_rdap_query, api_audit_logs_list, api_public_config, api_sync_single_registrar, api_sync_single_marketplace, api_sync_single_service  # re-exports (stable from app import X)


# --- Blueprints (routes moved out of this module) ---
from blueprints import dns as _bp_dns
app.register_blueprint(_bp_dns.bp)
from blueprints.dns import api_dns_manager, api_dns_set_nameservers, api_dns_restore_base, api_dns_set_base_ns, api_dns_add_record, api_dns_list_records  # re-exports (stable from app import X)


# --- Blueprints (routes moved out of this module) ---
from blueprints import alerts as _bp_alerts
app.register_blueprint(_bp_alerts.bp)
from blueprints.alerts import api_watchlist_list, api_watchlist_add, api_watchlist_check, api_watchlist_set_status, api_watchlist_remove, api_watchlist_notify_config, api_alert_channels_get, api_alert_channels_save, api_alert_channels_test, api_telegram_test, api_weekly_report_preview, api_weekly_report_send, api_notifications_list, api_notifications_mark_seen  # re-exports (stable from app import X)


# --- Blueprints (routes moved out of this module) ---
from blueprints import settings as _bp_settings
app.register_blueprint(_bp_settings.bp)
from blueprints.settings import api_settings_ui_preferences_get, api_settings_ui_preferences_post, api_settings_overview, api_settings_probe_single, api_settings_save_pricing, api_config_overview, api_config_save, api_config_clear, api_txt_get, api_txt_save, api_txt_push_batch, api_settings_backup_db, api_settings_test_telegram  # re-exports (stable from app import X)


# --- Blueprints (routes moved out of this module) ---
from blueprints import registrars as _bp_registrars
app.register_blueprint(_bp_registrars.bp)
from blueprints.registrars import api_registrar_lookup_new_domain, api_registrar_discover_untracked, api_registrar_sync_provider, api_registrar_status, api_registrar_status_detail, api_registrar_detect_registrar, api_registrar_sync_domain, api_registrar_set_nameservers, api_registrar_add_dns_record, api_registrar_import_all, api_registrar_check_availability, api_registrar_renewal_arbitrage  # re-exports (stable from app import X)


# --- Blueprints (routes moved out of this module) ---
from blueprints import infra as _bp_infra
app.register_blueprint(_bp_infra.bp)
from blueprints.infra import api_purelymail_setup_alias, api_purelymail_status, api_purelymail_sync, api_purelymail_enable, api_purelymail_disable, api_purelymail_enable_bulk, api_purelymail_recheck_all, api_purelymail_inbox_list, api_purelymail_inbox_detail, api_purelymail_inbox_send, api_purelymail_inbox_delete, api_purelymail_inbox_sync_routing, api_cloudflare_status, api_cloudflare_sync, api_cloudflare_records, api_cloudflare_add_record, api_cloudflare_update_record, api_cloudflare_delete_record  # re-exports (stable from app import X)


# --- Blueprints (routes moved out of this module) ---
from blueprints import domains as _bp_domains
app.register_blueprint(_bp_domains.bp)
from blueprints.domains import api_domains_collection, api_domain_toggle_ns_lock, api_domains_bulk_ns_lock, api_domain_restore_ns, api_domain_full_update, api_domain_price_history, api_domain_active_ns_dns, api_domain_verify_truth, api_domain_push_verify_txt, api_domain_set_lander, api_domains_check_existing, api_domain_deal_links, api_domain_fetch_auth_code, api_domain_registrar_security, api_domain_advanced_marketplace  # re-exports (stable from app import X)


# --- Blueprints (routes moved out of this module) ---
from blueprints import mp_sync as _bp_mp_sync
app.register_blueprint(_bp_mp_sync.bp)
from blueprints.mp_sync import api_afternic_status, api_afternic_sync, api_afternic_list, api_afternic_update, api_afternic_unlist, api_afternic_verify, api_sellerhub_checkout_link_alias, api_sellerhub_status, api_sellerhub_sync, api_sellerhub_list, api_sellerhub_update, api_sellerhub_unlist, api_sellerhub_verify, api_atom_status, api_atom_sync, api_atom_list, api_atom_update, api_atom_unlist, api_atom_verify, api_dynadot_sync_marketplace, api_ud_sync_marketplace, api_ud_sync_offers  # re-exports (stable from app import X)


# --- Blueprints (routes moved out of this module) ---
from blueprints import marketplaces as _bp_marketplaces
app.register_blueprint(_bp_marketplaces.bp)
from blueprints.marketplaces import api_hub_afternic, api_hub_sellerhub, api_hub_atom, api_hub_sedo, api_hub_dynadot, api_hub_unstoppable, api_hub_sellerhub_checkout, api_hub_sedo_partner_link, api_hub_sedo_delete, api_hub_sedo_push_one, api_hub_dynadot_price, api_hub_dynadot_verify, api_hub_dynadot_delete, api_hub_dynadot_import, api_hub_unstoppable_price, api_hub_unstoppable_cancel, api_marketplace_park, api_marketplace_unpark, api_marketplace_fix_price_drift, api_marketplace_discover_untracked, api_sedo_status, api_sedo_sync, api_sedo_push, api_sedo_export_bulk_csv, api_omni_list_everywhere, api_omni_sync_prices, api_omni_bulk_list, api_omni_list_generic, api_market_sales_list, api_market_sales_add, api_market_sales_delete, api_market_sales_export_csv  # re-exports (stable from app import X)


# --- Blueprints (routes moved out of this module) ---
from blueprints import deals as _bp_deals
app.register_blueprint(_bp_deals.bp)
from blueprints.deals import api_deal_desk_overview, api_leads_list, api_lead_add, api_lead_from_inbox, api_lead_set_status, api_lead_convert, api_offers_list, api_offer_set_status, api_sales_list, api_sale_transfer_status, api_record_sale, api_installments_list, api_installment_create, api_installment_payment, api_installment_set_status, api_expenses_list, api_expense_add, api_expense_delete  # re-exports (stable from app import X)


# --- Blueprints (routes moved out of this module) ---
from blueprints import portfolio as _bp_portfolio
app.register_blueprint(_bp_portfolio.bp)
from blueprints.portfolio import api_analytics, api_portfolio, api_snapshots_list, api_snapshots_create, api_archive_list, api_archive_restore, api_archive_purge, api_bulk_action, api_white_label_get, api_white_label_save, api_lander_presets, api_lander_redirect_url, api_lander_set_single, api_lander_set_bulk, api_add_domain, api_add_domains_batch, api_update_domain, api_update_marketplace, api_delete_domain, api_renewal_cost_save, api_offer_add, api_domain_test_sales_lander, api_renewal_cost_delete, api_offer_delete, api_import_parse_csv, api_import_commit  # re-exports (stable from app import X)
def _assistant_archive_restore(archive_id):
    with app.test_request_context(method='POST', json={'archive_id': int(archive_id), 'merge_if_exists': True}):
        return _resp_to_dict(api_archive_restore())
ASSISTANT._DEPS['archive_restore'] = _assistant_archive_restore


# --- Blueprints (routes moved out of this module) ---
from blueprints import ai as _bp_ai
app.register_blueprint(_bp_ai.bp)
from blueprints.ai import api_assistant_chat, api_assistant_history, api_assistant_conversations_list, api_assistant_conversations_create, api_assistant_conversation_get, api_assistant_conversation_delete, api_assistant_confirm, api_assistant_actions, api_wino_status, api_wino_generate, api_wino_whois, api_wino_quotas, api_wino_quotas_reset, api_wino_add_to_portfolio, api_wino_combiner_presets, api_wino_combiner_words, api_wino_combine_check, api_wino_news_sources, api_wino_news_sources_test, api_wino_custom_news_upsert, api_wino_custom_news_delete, api_typesafe_status, api_typesafe_evaluate, api_typesafe_history, api_typesafe_apply_decision, api_ai_providers, api_ai_preferences, api_ai_import_config  # re-exports (stable from app import X)


# --- Blueprints (routes moved out of this module) ---
from blueprints import pages as _bp_pages
app.register_blueprint(_bp_pages.bp)
from blueprints.pages import index, how_it_works_page, assistant_page, api_lander_preview, api_lander_storefront_preview, robots_txt, login_page, logout_page  # re-exports (stable from app import X)


# --- Assistant internal capability bridges (LOT-3B-1, reuse existing handlers, zero new HTTP routes) ---
def _assistant_analytics():
    with app.test_request_context():
        return _resp_to_dict(api_analytics())


def _assistant_marketplace_hub(marketplace):
    mp = str(marketplace or '').strip().lower()
    if mp == 'spaceship':
        mp = 'sellerhub'
    elif mp == 'ud':
        mp = 'unstoppable'
    handlers = {
        'afternic': api_hub_afternic,
        'sellerhub': api_hub_sellerhub,
        'atom': api_hub_atom,
        'sedo': api_hub_sedo,
        'dynadot': api_hub_dynadot,
        'unstoppable': api_hub_unstoppable,
    }
    fn = handlers.get(mp)
    if not fn:
        return {'success': False, 'error': f'Unsupported marketplace hub: {marketplace}'}
    with app.test_request_context():
        return _resp_to_dict(fn())


def _assistant_marketplace_op(marketplace, operation, payload=None):
    mp = str(marketplace or '').strip().lower()
    if mp == 'spaceship':
        mp = 'sellerhub'
    elif mp == 'ud':
        mp = 'unstoppable'
    op = str(operation or 'list').strip().lower()
    p = dict(payload or {})
    if mp == 'afternic':
        fn = {'list': api_afternic_list, 'update': api_afternic_update, 'verify': api_afternic_verify}.get(op)
    elif mp == 'sellerhub':
        fn = {'list': api_sellerhub_list, 'update': api_sellerhub_update, 'verify': api_sellerhub_verify}.get(op)
    elif mp == 'atom':
        fn = {'list': api_atom_list, 'update': api_atom_update, 'verify': api_atom_verify}.get(op)
    elif mp == 'sedo':
        if op in ('list', 'update'):
            if 'price' not in p and p.get('buy_now_price') is not None:
                p['price'] = p['buy_now_price']
            fn = api_hub_sedo_push_one
        elif op == 'verify':
            fn = api_sedo_sync
        else:
            fn = None
    elif mp == 'dynadot':
        if op in ('list', 'update'):
            if 'buy_now_price' not in p and p.get('price') is not None:
                p['buy_now_price'] = p['price']
            fn = api_hub_dynadot_price
        elif op == 'verify':
            fn = api_hub_dynadot_verify
        else:
            fn = None
    else:
        return {'success': False, 'error': f'Unsupported marketplace operation: {mp}.{op}'}
    if not fn:
        return {'success': False, 'error': f'Operation {op} not supported on {mp}'}
    with app.test_request_context(method='POST', json=p):
        return _resp_to_dict(fn())


def _assistant_omni_bulk_list(domain_ids, marketplaces=None, enable_catchall=False):
    body = {'domain_ids': list(domain_ids or []), 'enable_catchall': bool(enable_catchall)}
    if marketplaces:
        body['marketplaces'] = list(marketplaces)
    with app.test_request_context(method='POST', json=body):
        return _resp_to_dict(api_omni_bulk_list())


def _assistant_bulk_action(domain_ids, action, value=None):
    body = {'domain_ids': list(domain_ids or []), 'action': action, 'value': value}
    with app.test_request_context(method='POST', json=body):
        return _resp_to_dict(api_bulk_action())


def _assistant_domain_save_and_align(domain_name, payload=None):
    with app.test_request_context(method='POST', json=dict(payload or {})):
        return _resp_to_dict(_bp_domains.api_domain_save_and_align(domain_name))


def _assistant_dns_set_nameservers(domain_id, nameservers, preset_name=None):
    did = int(domain_id)
    ns_list = [str(n).strip().lower() for n in (nameservers or []) if str(n).strip()]
    conn = get_db()
    row_before = None
    try:
        r = conn.execute(
            "SELECT domain_name, registrar, dns_provider, current_nameservers, base_nameservers, catchall_status, sales_lander "
            "FROM domains WHERE id = ?",
            (did,),
        ).fetchone()
        if r:
            row_before = row_to_dict(r)
    finally:
        conn.close()
    if row_before:
        reg_low = str(row_before.get('registrar') or '').strip().lower()
        ns_mp_pre = _detect_ns_lander_provider(ns_list, reg_low)
        if ns_mp_pre == 'dynadot' and 'dynadot' not in reg_low:
            return {
                'success': False,
                'status': 400,
                'error': f'Dynadot nameservers are only allowed on Dynadot-registered domains (current registrar: {row_before.get("registrar") or "unknown"}).',
            }
        if any('unstoppabledomains.com' in n for n in ns_list) and 'unstoppable' not in reg_low:
            return {
                'success': False,
                'status': 400,
                'error': f'Unstoppable Domains nameservers are only allowed on Unstoppable Domains-registered domains (current registrar: {row_before.get("registrar") or "unknown"}).',
            }
    body = {'nameservers': ns_list}
    if preset_name:
        body['preset_name'] = preset_name
    with app.test_request_context(method='POST', json=body):
        res = _resp_to_dict(api_dns_set_nameservers(did))
    if isinstance(res, dict) and res.get('success') and row_before:
        reg_name = str(row_before.get('registrar') or '')
        ns_mp = _detect_ns_lander_provider(ns_list, reg_name)
        prev_ca = str(row_before.get('catchall_status') or '').strip()
        if ns_mp:
            has_ext_ud = False
            conn2 = get_db()
            try:
                conn2.execute(
                    "UPDATE domains SET sales_lander = ?, catchall_status = 'Disabled' WHERE id = ?",
                    (ns_mp, did),
                )
                conn2.commit()
                r_after = conn2.execute("SELECT * FROM domains WHERE id = ?", (did,)).fetchone()
                after_dict = row_to_dict(r_after) if r_after else {
                    **row_before,
                    'current_nameservers': ','.join(ns_list),
                    'sales_lander': ns_mp,
                    'catchall_status': 'Disabled',
                }
                has_ext_ud = _has_active_external_unstoppable_listing(
                    conn2.cursor(),
                    after_dict.get('domain_name') or '',
                    after_dict.get('registrar') or '',
                    after_dict.get('marketplaces') or '',
                )
            finally:
                conn2.close()
            disp = _resolve_sales_lander_display(after_dict)
            ca_warn = _build_catchall_disabled_warning(
                after_dict.get('domain_name') or '',
                ns_mp,
                ns_list,
                prev_ca,
                after_dict.get('base_nameservers') or '',
                has_external_unstoppable=has_ext_ud,
            )
            res['catchall_disabled_warning'] = ca_warn
            res['catchall_status'] = 'Disabled'
            res['base_nameservers'] = after_dict.get('base_nameservers') or ''
            res['current_nameservers'] = after_dict.get('current_nameservers') or ','.join(ns_list)
            res.update(disp)
    return res


def _assistant_dns_set_base_ns(domain_id, nameservers):
    with app.test_request_context(method='POST', json={'nameservers': list(nameservers or [])}):
        return _resp_to_dict(api_dns_set_base_ns(int(domain_id)))


def _assistant_cloudflare_records(action, domain_id, payload=None):
    act = str(action or 'list').strip().lower()
    did = int(domain_id)
    p = dict(payload or {})
    if act == 'list':
        with app.test_request_context():
            return _resp_to_dict(api_cloudflare_records(did))
    if act == 'add':
        with app.test_request_context(method='POST', json=p):
            return _resp_to_dict(api_cloudflare_add_record(did))
    if act == 'update':
        with app.test_request_context(method='PUT', json=p):
            return _resp_to_dict(api_cloudflare_update_record(did))
    if act == 'delete':
        with app.test_request_context(method='POST', json=p):
            return _resp_to_dict(api_cloudflare_delete_record(did))
    return {'success': False, 'error': f'Unknown cloudflare_records action: {act}'}


def _assistant_lander_set_bulk(domain_ids, lander):
    with app.test_request_context(method='POST', json={'domain_ids': list(domain_ids or []), 'lander': lander}):
        return _resp_to_dict(api_lander_set_bulk())


def _assistant_verify_sales_landers(domain_name=None, limit=25):
    body = {'limit': int(limit or 25)}
    if domain_name:
        body['domain_name'] = domain_name
    with app.test_request_context(method='POST', json=body):
        return _resp_to_dict(api_system_verify_sales_landers())


def _assistant_registrar_sync_domain(domain_id):
    with app.test_request_context(method='POST', json={'domain_id': int(domain_id)}):
        return _resp_to_dict(api_registrar_sync_domain())


def _assistant_registrar_detect(domain_id, apply_override=False):
    with app.test_request_context(method='POST', json={'domain_id': int(domain_id), 'apply': bool(apply_override)}):
        return _resp_to_dict(api_registrar_detect_registrar())


def _assistant_typesafe_history(domain_name):
    with app.test_request_context():
        return _resp_to_dict(api_typesafe_history(domain_name))


def _assistant_deal_desk():
    with app.test_request_context():
        return _resp_to_dict(api_deal_desk_overview())


def _assistant_offer_set_status(offer_id, status, counter_offer_amount=None):
    body = {'status': status}
    if counter_offer_amount is not None:
        body['counter_offer_amount'] = counter_offer_amount
    with app.test_request_context(method='POST', json=body):
        return _resp_to_dict(api_offer_set_status(int(offer_id)))


def _assistant_installment_set_status(plan_id, status):
    with app.test_request_context(method='POST', json={'status': status}):
        return _resp_to_dict(api_installment_set_status(int(plan_id)))


def _assistant_lead_from_inbox(payload):
    with app.test_request_context(method='POST', json=dict(payload or {})):
        return _resp_to_dict(api_lead_from_inbox())


def _assistant_active_jobs(domain_name=None):
    qs = {'domain_name': domain_name} if domain_name else None
    with app.test_request_context(query_string=qs):
        return _resp_to_dict(_bp_system.api_jobs_active())


def _assistant_notifications(action='list'):
    act = str(action or 'list').strip().lower()
    if act == 'mark_seen':
        with app.test_request_context(method='POST', json={}):
            return _resp_to_dict(api_notifications_mark_seen())
    with app.test_request_context():
        return _resp_to_dict(api_notifications_list())


def _assistant_txt_records(action='get', payload=None):
    act = str(action or 'get').strip().lower()
    if act == 'save':
        with app.test_request_context(method='POST', json=dict(payload or {})):
            return _resp_to_dict(api_txt_save())
    with app.test_request_context():
        return _resp_to_dict(api_txt_get())


def _assistant_db_backups_status():
    with app.test_request_context():
        bk = _resp_to_dict(_bp_settings.api_settings_db_backups_list())
    with app.test_request_context():
        rs = _resp_to_dict(_bp_settings.api_settings_restore_status())
    return {
        'success': True,
        'backups': bk.get('backups', []),
        'count': bk.get('count', len(bk.get('backups', []))),
        'restore_status': rs,
    }


ASSISTANT._DEPS.update({
    'analytics': _assistant_analytics,
    'marketplace_hub': _assistant_marketplace_hub,
    'marketplace_op': _assistant_marketplace_op,
    'omni_bulk_list': _assistant_omni_bulk_list,
    'bulk_action': _assistant_bulk_action,
    'domain_save_and_align': _assistant_domain_save_and_align,
    'dns_set_nameservers': _assistant_dns_set_nameservers,
    'dns_set_base_ns': _assistant_dns_set_base_ns,
    'cloudflare_records': _assistant_cloudflare_records,
    'lander_set_bulk': _assistant_lander_set_bulk,
    'verify_sales_landers': _assistant_verify_sales_landers,
    'registrar_sync_domain': _assistant_registrar_sync_domain,
    'registrar_detect': _assistant_registrar_detect,
    'typesafe_history': _assistant_typesafe_history,
    'deal_desk': _assistant_deal_desk,
    'offer_set_status': _assistant_offer_set_status,
    'installment_set_status': _assistant_installment_set_status,
    'lead_from_inbox': _assistant_lead_from_inbox,
    'active_jobs': _assistant_active_jobs,
    'notifications': _assistant_notifications,
    'txt_records': _assistant_txt_records,
    'db_backups_status': _assistant_db_backups_status,
    'calibrate_prices': _calibrate_prices,
})


# --- ARCH-01: shared JSON error contract on /api/* ---
def _register_error_handlers(target_app):
    """Registers the JSON error contract on a Flask instance (module `app`
    AND every create_app(boot=False) instance): /api/* answers 404/405/500
    as {'success': False, 'error': ..., 'status': <code>} instead of the
    default HTML pages. Non-API paths keep the default behavior (the
    handlers re-raise so Flask renders its standard pages).

    Error handlers do NOT add routes: the url_map stays at 245 rules."""

    def _is_api():
        return request.path.startswith('/api/')

    @target_app.errorhandler(404)
    def _api_404(e):
        if _is_api():
            return jsonify({'success': False, 'error': 'Not found', 'status': 404}), 404
        return e

    @target_app.errorhandler(405)
    def _api_405(e):
        if _is_api():
            return jsonify({'success': False, 'error': 'Method not allowed', 'status': 405}), 405
        return e

    @target_app.errorhandler(500)
    def _api_500(e):
        if _is_api():
            # Fail loud but structured: the exception detail is logged by
            # Flask's logger; the client gets a stable JSON contract.
            return jsonify({'success': False, 'error': 'Internal server error', 'status': 500}), 500
        return e


_register_error_handlers(app)


# --- create_app factory ---
def create_app(boot=False):
    """Application factory.

    boot=True  : returns the module-level `app` instance - strictly identical
                 production behavior (boot performed at import:
                 banner, [SCHEMA], [AUTH], [CONFIG], [EXPIRY], scheduler).
    boot=False : a fresh Flask instance WITHOUT any boot effect (no schema,
                 no auth, no scheduler): the 13 blueprints, the hooks
                 (before/after request, context processor) and the session
                 configs are copied from the module instance. Independent
                 testable instance - the modern path for cases that want a
                 separate instance (CRM_NO_BOOT=1 stays compatible and covers
                 the import without boot of the module instance).
    """
    if boot:
        return app
    _ta = Flask(__name__)
    # BATCH-1 (NullSession): never copy a missing secret - fall back to the
    # env SECRET_KEY or an ephemeral value so the instance can open sessions.
    _ta.secret_key = app.secret_key or os.environ.get('SECRET_KEY', '').strip() or _auth_secrets.token_hex(32)
    _ta.config['TEMPLATES_AUTO_RELOAD'] = True
    _ta.config['SESSION_COOKIE_HTTPONLY'] = True
    _ta.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    # aligned with the main instance (auto HTTPS via _secure_cookies_on)
    _ta.config['SESSION_COOKIE_SECURE'] = app.config.get('SESSION_COOKIE_SECURE', False)
    _ta.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=12)
    for _fn in app.before_request_funcs.get(None, []):
        _ta.before_request(_fn)
    for _fn in app.after_request_funcs.get(None, []):
        _ta.after_request(_fn)
    for _fn in app.template_context_processors.get(None, []):
        _ta.context_processor(_fn)
    for _bp in (_bp_system.bp, _bp_dns.bp, _bp_alerts.bp, _bp_settings.bp,
                _bp_registrars.bp, _bp_infra.bp, _bp_domains.bp,
                _bp_mp_sync.bp, _bp_marketplaces.bp, _bp_deals.bp,
                _bp_portfolio.bp, _bp_ai.bp, _bp_pages.bp):
        _ta.register_blueprint(_bp)
    _register_error_handlers(_ta)  # ARCH-01: same /api/* JSON contract as the module app
    return _ta


if __name__ == '__main__':
    # debug=False: no interactive debug console exposed on 500s (security audit 2026-10-18).
    # use_reloader controllable via CRM_RELOADER (default 1 = active, 0 = disabled): in
    # production the reloader would restart the process serving requests on every
    # .py write (documented incident 2026-11-19) - CRM_RELOADER=0 disables it.
    # threaded=True: a slow request no longer blocks the WHOLE server
    # (single-process dev server - gunicorn takes over on CapRover).
    # PORT readable in .env (default 5000) to move the CRM if the port is in use.
    try:
        _crm_port = int(os.getenv('PORT', '').strip() or 5000)
    except ValueError:
        _crm_port = 5000
    use_reloader = os.getenv('CRM_RELOADER', '1').strip() != '0'
    app.run(debug=False, use_reloader=use_reloader, port=_crm_port, threaded=True)