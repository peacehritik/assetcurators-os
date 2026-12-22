"""
Config Store - read-only browser-inspection-driven configuration management.

Manages configurable secrets and plaintext settings from the admin UI.
Uses Python stdlib only: os, re, json, hmac, hashlib, base64, secrets,
sqlite3, shutil, datetime.

Encryption (for secret=True fields) - enc:v3 (HKDF-SHA256, stdlib only):
  master_key = SHA-256(secret_key.encode())  (32 bytes)
  nonce = 16 random bytes (also the HKDF salt)
  aad = the storage context ("cfg:<KEY>" or "wino_custom_news"),
        bound into the tag (length-prefixed) - an AAD swap fails authentication
  enc_key = HKDF-SHA256(master_key, salt=nonce, info="crm:cfg:v3:enc:" || aad)
  mac_key = HKDF-SHA256(master_key, salt=nonce, info="crm:cfg:v3:mac:" || aad)
  keystream block = HMAC-SHA256(enc_key, "ks:v3:" || nonce || counter)  - CTR-like
  ciphertext = plaintext XOR keystream (first len(plaintext) bytes)
  tag = HMAC-SHA256(mac_key, "tag:v3:" || u32be(len(aad)) || aad || nonce || ciphertext)
  stored = "enc:v3:" + base64(nonce || ciphertext || tag)
Dual-read: existing "enc:v2:" blobs (HMAC(master, "ks:v2:"||nonce||ctr) keystream,
tag HMAC(master, "tag:v2:"+nonce+ct)) remain decryptable - 100 % backward
compatible with portfolio.db vaults. New writes are always enc:v3.
Legacy "enc:v1:" blobs (keyless keystream SHA-256(nonce || counter) - no
confidentiality) are HARD-REJECTED on read (SEC-F3): _decrypt_secret returns
None and logs a security warning; the setting must be re-saved to upgrade.

Config keys are stored in app_settings with the "cfg:" prefix
(e.g. "cfg:AFTERNIC_API_KEY") to avoid collisions with system keys.
"""

from __future__ import annotations

import os
import re
import json
import hmac
import hashlib
import base64
import secrets
import sqlite3
import shutil
import struct
import datetime
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Tuple, Union

# === F-03 (BATCH-R5): CANONICAL CONNECTOR ENV REGISTRY + TEST SCRUB ===
# Single source of truth for every environment variable a connector reads
# (custom SMTP/IMAP transport, PurelyMail API/webmail). The isolated test
# suite must scrub ALL of them from os.environ so the production .env can
# never flip a transport or leak a credential into the suite.

ALL_CONNECTOR_ENV_KEYS: Tuple[str, ...] = (
    # Hybrid routing switch + custom SMTP/IMAP transport
    'MAIL_PROVIDER',
    'CUSTOM_SMTP_HOST', 'CUSTOM_SMTP_PORT', 'CUSTOM_SMTP_SECURITY',
    'CUSTOM_SMTP_USER', 'CUSTOM_SMTP_PASSWORD', 'CUSTOM_SMTP_FROM_EMAIL',
    'CUSTOM_IMAP_HOST', 'CUSTOM_IMAP_PORT', 'CUSTOM_IMAP_SECURITY',
    'CUSTOM_IMAP_USER', 'CUSTOM_IMAP_PASSWORD', 'CUSTOM_IMAP_SENT_FOLDER',
    'CUSTOM_MAIL_ALLOW_LOCAL',
    # PurelyMail API + webmail (IMAP/SMTP/DNS records)
    'PURELYMAIL_API_KEY', 'PURELYMAIL_API_BASE',
    'PURELYMAIL_TARGET_EMAIL', 'PURELYMAIL_INBOX_USER',
    'PURELYMAIL_APP_PASSWORD', 'PURELYMAIL_OWNERSHIP_PROOF',
    'PURELYMAIL_IMAP_HOST', 'PURELYMAIL_IMAP_PORT',
    'PURELYMAIL_SMTP_HOST', 'PURELYMAIL_SMTP_PORT',
    'PURELYMAIL_MX_SERVER', 'PURELYMAIL_SPF_VALUE', 'PURELYMAIL_PUSH_DKIM_DMARC',
    'PURELYMAIL_DKIM1_HOST', 'PURELYMAIL_DKIM1_VALUE',
    'PURELYMAIL_DKIM2_HOST', 'PURELYMAIL_DKIM2_VALUE',
    'PURELYMAIL_DKIM3_HOST', 'PURELYMAIL_DKIM3_VALUE',
    'PURELYMAIL_DMARC_HOST', 'PURELYMAIL_DMARC_VALUE',
    # CapRover v2 API (App 2 Sovereign Lander custom domains + SSL)
    'CAPROVER_URL', 'CAPROVER_PASSWORD', 'CAPROVER_LANDER_APP',
)


def scrub_connector_env_for_tests() -> Dict[str, str]:
    """Pops EVERY connector env var from os.environ (test isolation, F-03).

    Returns the {key: value} map that was removed so the caller can restore
    it verbatim in a finally block. Idempotent: a second call returns {}.
    """
    scrubbed: Dict[str, str] = {}
    for k in ALL_CONNECTOR_ENV_KEYS:
        v = os.environ.pop(k, None)
        if v is not None:
            scrubbed[k] = v
    return scrubbed


# === CONFIG SCHEMA (POPULATED FROM BROWSER INSPECTION OF THE SUDOS UI) ===

CONFIG_SCHEMA: Dict[str, List[Dict[str, Any]]] = {
    "registrars": [
        {"key": "SPACESHIP_API_KEY", "label": "Spaceship API Key", "secret": True, "aliases": [], "placeholder": "Spaceship API key"},
        {"key": "SPACESHIP_API_SECRET", "label": "Spaceship API Secret", "secret": True, "aliases": [], "placeholder": "Spaceship API secret"},
        {"key": "UNSTOPPABLE_API_KEY", "label": "Unstoppable Domains API Key", "secret": True, "aliases": [], "placeholder": "Unstoppable Domains API key"},
        {"key": "NAMECHEAP_API_USER", "label": "Namecheap API User", "secret": False, "aliases": [], "placeholder": "Namecheap API user"},
        {"key": "NAMECHEAP_API_KEY", "label": "Namecheap API Key", "secret": True, "aliases": [], "placeholder": "Namecheap API key"},
        {"key": "NAMECHEAP_USERNAME", "label": "Namecheap Username", "secret": False, "aliases": [], "placeholder": "Namecheap username"},
        {"key": "NAMECHEAP_CLIENT_IP", "label": "Namecheap Client IP", "secret": False, "aliases": [], "placeholder": "127.0.0.1"},
        {"key": "DYNADOT_API_KEY", "label": "Dynadot API Key", "secret": True, "aliases": [], "placeholder": "Dynadot API key"},
        {"key": "Secret_Key_dynadot", "label": "Dynadot Secret Key", "secret": True, "aliases": [], "placeholder": "Dynadot secret key"},
        {"key": "PORKBUN_API_KEY", "label": "Porkbun API Key", "secret": True, "aliases": [], "placeholder": "Porkbun API key"},
        {"key": "PORKBUN_SECRET_API_KEY", "label": "Porkbun Secret API Key", "secret": True, "aliases": [], "placeholder": "Porkbun secret key"},
        {"key": "GODADDY_API_KEY", "label": "GoDaddy API Key", "secret": True, "aliases": [], "placeholder": "GoDaddy API key"},
        {"key": "GODADDY_API_SECRET", "label": "GoDaddy API Secret", "secret": True, "aliases": [], "placeholder": "GoDaddy API secret"},
    ],
    "marketplaces": [
        {"key": "AFTERNIC_API_KEY", "label": "Afternic API Key", "secret": True, "aliases": [], "placeholder": "Afternic API key"},
        {"key": "AFTERNIC_API_SECRET", "label": "Afternic API Secret", "secret": True, "aliases": [], "placeholder": "Afternic API secret"},
        {"key": "AFTERNIC_NS_WAIT", "label": "Afternic NS Wait (seconds)", "secret": False, "aliases": [], "default": 3, "placeholder": "3"},
        {"key": "SELLERHUB_NS_WAIT", "label": "SellerHub NS Wait (seconds)", "secret": False, "aliases": [], "default": 3, "placeholder": "3"},
        {"key": "SELLERHUB_MIN_OFFER_USD", "label": "SellerHub Minimum Offer Floor ($)", "secret": False, "type": "int", "aliases": [], "default": 100, "placeholder": "100"},
        {"key": "ATOM_API_KEY", "label": "Atom API Key", "secret": True, "aliases": [], "placeholder": "Atom API key"},
        {"key": "ATOM_USER_ID", "label": "Atom User ID", "secret": False, "aliases": [], "placeholder": "Atom user ID"},
        {"key": "ATOM_PREMIUM_THRESHOLD_USD", "label": "Atom Premium Threshold (USD)", "secret": False, "aliases": [], "default": 5000, "placeholder": "5000"},
        {"key": "SEDO_USERNAME", "label": "Sedo Username", "secret": False, "aliases": [], "placeholder": "Sedo username"},
        {"key": "SEDO_PASSWORD", "label": "Sedo Password", "secret": True, "aliases": [], "placeholder": "Sedo password"},
        {"key": "SEDO_SIGN_KEY", "label": "Sedo Sign Key", "secret": True, "aliases": [], "placeholder": "Sedo sign key"},
        {"key": "SEDO_PARTNER_ID", "label": "Sedo Partner ID", "secret": False, "aliases": [], "placeholder": "Sedo partner ID"},
        {"key": "SEDO_CAMPAIGN_ID", "label": "Sedo Campaign ID", "secret": False, "aliases": [], "placeholder": "Sedo campaign ID"},
    ],
    "cloudflare_purelymail": [
        {"key": "CF_API_TOKEN", "label": "Cloudflare API Token", "secret": True, "aliases": [], "placeholder": "Cloudflare API token"},
        {"key": "CF_ACCOUNT_ID", "label": "Cloudflare Account ID", "secret": False, "aliases": [], "placeholder": "Cloudflare account ID"},
        {"key": "PURELYMAIL_API_KEY", "label": "PurelyMail API Key", "secret": True, "aliases": [], "placeholder": "PurelyMail API key"},
        {"key": "PURELYMAIL_TARGET_EMAIL", "label": "PurelyMail Target Email", "secret": False, "aliases": [], "placeholder": "recipient@example.com"},
        {"key": "PURELYMAIL_OWNERSHIP_PROOF", "label": "PurelyMail Ownership Proof", "secret": False, "aliases": [], "placeholder": "Ownership proof TXT"},
        {"key": "PURELYMAIL_MX_SERVER", "label": "PurelyMail MX Server", "secret": False, "type": "str", "default": "mailserver.purelymail.com", "placeholder": "mailserver.purelymail.com"},
        {"key": "PURELYMAIL_SPF_VALUE", "label": "PurelyMail SPF Record Value", "secret": False, "type": "str", "default": "v=spf1 include:_spf.purelymail.com ~all", "placeholder": "v=spf1 include:_spf.purelymail.com ~all"},
        {"key": "PURELYMAIL_PUSH_DKIM_DMARC", "label": "PurelyMail Push DKIM/DMARC", "secret": False, "aliases": [], "default": "1", "placeholder": "1 = enabled (default) | 0 = disabled"},
    ],
    "ia_news_telegram": [
        {"key": "AI_DEFAULT_PROVIDER", "label": "AI Default Provider", "secret": False, "aliases": [], "default": "gemini", "placeholder": "gemini | openai | claude | deepseek | custom"},
        {"key": "GEMINI_API_KEY", "label": "Gemini API Key", "secret": True, "aliases": [], "placeholder": "Gemini API key"},
        {"key": "GEMINI_MODEL", "label": "Gemini Model", "secret": False, "aliases": [], "default": "gemini-2.0-flash", "placeholder": "gemini-2.0-flash", "multi_model": True},
        {"key": "OPENAI_API_KEY", "label": "OpenAI API Key", "secret": True, "aliases": [], "placeholder": "OpenAI API key"},
        {"key": "OPENAI_MODEL", "label": "OpenAI Model", "secret": False, "aliases": [], "default": "gpt-4o-mini", "placeholder": "gpt-4o-mini", "multi_model": True},
        {"key": "ANTHROPIC_API_KEY", "label": "Anthropic API Key", "secret": True, "aliases": [], "placeholder": "Anthropic API key"},
        {"key": "ANTHROPIC_MODEL", "label": "Anthropic Model", "secret": False, "aliases": [], "default": "claude-3-5-sonnet-20241022", "placeholder": "claude-3-5-sonnet-20241022", "multi_model": True},
        {"key": "DEEPSEEK_API_KEY", "label": "DeepSeek API Key", "secret": True, "aliases": [], "placeholder": "DeepSeek API key"},
        {"key": "DEEPSEEK_MODEL", "label": "DeepSeek Model", "secret": False, "aliases": [], "default": "deepseek-chat", "placeholder": "deepseek-chat", "multi_model": True},
        # DNRater domain valuation (30 coins/lookup, on-demand only)
        {"key": "DNRATER_API_KEY", "label": "DNRater API Key (30 coins/lookup)", "secret": True, "type": "str", "aliases": [], "placeholder": "dnr_live_..."},
        {"key": "TYPESAFE_API_KEY", "label": "TypeSafe API Key", "secret": True, "aliases": [], "placeholder": "TypeSafe API key"},
        {"key": "TYPESAFE_MODEL", "label": "TypeSafe Model", "secret": False, "type": "str", "default": "jev-latest", "placeholder": "jev-latest"},
        {"key": "TYPESAFE_API_BASE", "label": "TypeSafe API Base URL (optional)", "secret": False, "type": "str", "placeholder": "https://api.typesafe.ai/v1"},
        {"key": "OPENAI_API_BASE", "label": "OpenAI API Base URL (optional)", "secret": False, "type": "str", "placeholder": "https://api.openai.com/v1"},
        {"key": "ANTHROPIC_API_BASE", "label": "Anthropic API Base URL (optional)", "secret": False, "type": "str", "placeholder": "https://api.anthropic.com"},
        {"key": "DEEPSEEK_API_BASE", "label": "DeepSeek API Base URL (optional)", "secret": False, "type": "str", "placeholder": "https://api.deepseek.com/v1"},
        {"key": "TYPESAFE_TIMEOUT_SECONDS", "label": "TypeSafe Timeout (seconds)", "secret": False, "aliases": [], "default": 10, "placeholder": "10"},
        {"key": "MEDIASTACK_API_KEY", "label": "MediaStack API Key", "secret": True, "aliases": [], "placeholder": "MediaStack API key"},
        {"key": "GNEWS_API_KEY", "label": "GNews API Key", "secret": True, "aliases": [], "placeholder": "GNews API key"},
        {"key": "NEWSAPI_KEY", "label": "NewsAPI Key", "secret": True, "aliases": [], "placeholder": "NewsAPI key"},
        {"key": "CURRENTS_API_KEY", "label": "Currents API Key", "secret": True, "aliases": [], "placeholder": "Currents API key"},
        # 5th news source: the legacy 'apikey_newsdata' key (orphan in existing
        # .env files) is read as an alias by services/wino.py.
        {"key": "NEWSDATA_API_KEY", "label": "NewsData.io API Key", "secret": True, "aliases": ["apikey_newsdata"], "placeholder": "pub_... (NewsData.io)"},
        {"key": "TELEGRAM_BOT_TOKEN", "label": "Telegram Bot Token", "secret": True, "aliases": [], "placeholder": "Bot token from @BotFather"},
        {"key": "TELEGRAM_CHAT_ID", "label": "Telegram Chat ID", "secret": False, "aliases": [], "placeholder": "Telegram chat ID"},
    ],
    "custom_ai": [
        {"key": "CUSTOM_AI_BASE_URL", "label": "Custom AI Base URL", "secret": False, "aliases": [], "placeholder": "http://127.0.0.1:11434/v1 (Ollama, LM Studio, vLLM, llama.cpp) or remote gateway"},
        {"key": "CUSTOM_AI_API_KEY", "label": "Custom AI API Key", "secret": True, "aliases": [], "placeholder": "optional for local servers (Ollama/LM Studio without a key)", "clearable_empty": True},
        {"key": "CUSTOM_AI_MODEL", "label": "Custom AI Model(s)", "secret": False, "aliases": [], "placeholder": "qwen3:4b, llama3:8b (one per line or comma-separated)", "multi_model": True},
        {"key": "CUSTOM_AI_TIMEOUT_SECONDS", "label": "Custom AI Timeout (seconds)", "secret": False, "type": "int", "default": 120, "placeholder": "120"},
        {"key": "CUSTOM_AI_LABEL", "label": "Custom AI Label / Group", "secret": False, "aliases": [], "placeholder": "e.g. Relays, Work, Local... (optional)"},
        {"key": "CUSTOM_AI_TOOLS", "label": "Custom AI Tools (function calling)", "secret": False, "aliases": [], "default": "1", "placeholder": "1 = active | 0 = disabled (local models without function calling)"},
        {"key": "CUSTOM_AI_VISION", "label": "Custom AI Vision", "secret": False, "aliases": [], "default": "0", "placeholder": "1 = vision enabled | 0 = text only"},
    ],
    "marketplace_verification_txts": [
        {"key": "AFTERNIC_VERIFY_TXT_HOST", "label": "Afternic Verify TXT Host", "secret": False, "aliases": [], "placeholder": "afternic-verification._domainkey.yourdomain.com"},
        {"key": "AFTERNIC_VERIFY_TXT_VALUE", "label": "Afternic Verify TXT Value", "secret": False, "aliases": [], "placeholder": "afternic-verification=..."},
        {"key": "SEDO_VERIFY_TXT_HOST", "label": "Sedo Verify TXT Host", "secret": False, "aliases": [], "placeholder": "_sedo-verify.yourdomain.com"},
        {"key": "SEDO_VERIFY_TXT_VALUE", "label": "Sedo Verify TXT Value", "secret": False, "aliases": [], "placeholder": "Sedo personal ID or verification string"},
        {"key": "ATOM_VERIFY_TXT_HOST", "label": "Atom Verify TXT Host", "secret": False, "aliases": [], "placeholder": "atom-verify._domainkey.yourdomain.com"},
        {"key": "ATOM_VERIFY_TXT_VALUE", "label": "Atom Verify TXT Value", "secret": False, "aliases": [], "placeholder": "atom verification TXT value"},
        {"key": "SPACESHIP_VERIFY_TXT_HOST", "label": "Spaceship Verify TXT Host", "secret": False, "aliases": [], "placeholder": "_spaceship-verify.yourdomain.com"},
        {"key": "SPACESHIP_VERIFY_TXT_VALUE", "label": "Spaceship Verify TXT Value", "secret": False, "aliases": [], "placeholder": "Spaceship TXT verification value"},
        {"key": "DYNADOT_VERIFY_TXT_HOST", "label": "Dynadot Verify TXT Host", "secret": False, "aliases": [], "placeholder": "dynadot-verify._domainkey.yourdomain.com"},
        {"key": "DYNADOT_VERIFY_TXT_VALUE", "label": "Dynadot Verify TXT Value", "secret": False, "aliases": [], "placeholder": "Dynadot Open Marketplace Key"},
        {"key": "UNSTOPPABLE_VERIFY_TXT_HOST", "label": "Unstoppable Verify TXT Host", "secret": False, "aliases": [], "placeholder": "@"},
        {"key": "UNSTOPPABLE_VERIFY_TXT_VALUE", "label": "Unstoppable Verify TXT Value", "secret": False, "aliases": [], "placeholder": "Marketplace UD external listing verification TXT value"},
    ],
    "custom_mail": [
        {"key": "MAIL_PROVIDER", "label": "Mail Provider", "secret": False, "aliases": [], "default": "purelymail", "placeholder": "purelymail | custom (hybrid routing: custom when configured, fallback PurelyMail)"},
        {"key": "CUSTOM_SMTP_HOST", "label": "Custom SMTP Host", "secret": False, "aliases": [], "placeholder": "smtp.zoho.com (Zoho, Gmail, OVH, Hetzner, Fastmail...)"},
        {"key": "CUSTOM_SMTP_PORT", "label": "Custom SMTP Port", "secret": False, "type": "int", "aliases": [], "default": 465, "placeholder": "465"},
        {"key": "CUSTOM_SMTP_SECURITY", "label": "Custom SMTP Security", "secret": False, "aliases": [], "default": "ssl", "placeholder": "ssl | starttls | none"},
        {"key": "CUSTOM_SMTP_USER", "label": "Custom SMTP User", "secret": False, "aliases": [], "placeholder": "SMTP login (optional if app password only via CUSTOM_SMTP_PASSWORD)"},
        {"key": "CUSTOM_SMTP_PASSWORD", "label": "Custom SMTP Password", "secret": True, "aliases": [], "placeholder": "SMTP app password"},
        {"key": "CUSTOM_SMTP_FROM_EMAIL", "label": "Custom SMTP From Email", "secret": False, "aliases": [], "placeholder": "sales@yourdomain.com"},
        {"key": "CUSTOM_IMAP_HOST", "label": "Custom IMAP Host", "secret": False, "aliases": [], "placeholder": "imap.zoho.com"},
        {"key": "CUSTOM_IMAP_PORT", "label": "Custom IMAP Port", "secret": False, "type": "int", "aliases": [], "default": 993, "placeholder": "993"},
        {"key": "CUSTOM_IMAP_SECURITY", "label": "Custom IMAP Security", "secret": False, "aliases": [], "default": "ssl", "placeholder": "ssl | starttls"},
        {"key": "CUSTOM_IMAP_USER", "label": "Custom IMAP User", "secret": False, "aliases": [], "placeholder": "IMAP login (falls back to CUSTOM_SMTP_USER)"},
        {"key": "CUSTOM_IMAP_PASSWORD", "label": "Custom IMAP Password", "secret": True, "aliases": [], "placeholder": "IMAP app password (falls back to CUSTOM_SMTP_PASSWORD)"},
        {"key": "CUSTOM_IMAP_SENT_FOLDER", "label": "Custom IMAP Sent Folder", "secret": False, "aliases": [], "placeholder": "empty = auto-detect (Sent / Sent Items / Sent Messages / \\Sent)"},
        {"key": "CUSTOM_MAIL_ALLOW_LOCAL", "label": "Allow LAN / Local Mail Hosts (SSRF opt-in)", "secret": False, "aliases": [], "default": "0", "placeholder": "0 = public IPs only (fail-closed) | 1 = allow loopback/RFC1918 (169.254.0.0/16 stays blocked)"},
    ],
    "caprover": [
        {"key": "CAPROVER_URL", "label": "CapRover Captain URL", "secret": False, "aliases": [], "placeholder": "https://captain.yourdomain.com"},
        {"key": "CAPROVER_PASSWORD", "label": "CapRover Password", "secret": True, "aliases": [], "placeholder": "CapRover admin password"},
        {"key": "CAPROVER_LANDER_APP", "label": "CapRover Lander App Name", "secret": False, "aliases": [], "default": "domain-lander-engine", "placeholder": "domain-lander-engine"},
    ],
}

# Build flat lookup: key -> schema entry
_KEY_INDEX: Dict[str, Dict[str, Any]] = {}
_GROUP_INDEX: Dict[str, List[Dict[str, Any]]] = {}
for _grp, _fields in CONFIG_SCHEMA.items():
    _GROUP_INDEX[_grp] = _fields
    for _fld in _fields:
        _KEY_INDEX[_fld["key"]] = _fld

# Sentinel values that mean "do not overwrite"
_MASKED_SENTINELS = {"", "••••", "••••••••", "***", "***•••", "••••••••••••••••"}
_MASKED_PATTERN = re.compile(r"^\u2022{3,}.{0,4}$")
MAX_ENV_BACKUPS = 10


def _sanitize_env_value(val: Any) -> str:
    """Strip CR/LF and NUL bytes so .env writes cannot inject extra lines."""
    return re.sub(r"[\r\n\x00]+", "", str(val if val is not None else ""))


def _is_masked_sentinel(value: Optional[str], secret: bool) -> bool:
    """Return True if the value is a masked sentinel that should not overwrite."""
    if not secret or not value:
        return False
    cleaned = value.strip()
    if cleaned in _MASKED_SENTINELS:
        return True
    # Also match patterns like "••••1234", "••••123", "••••" (bullets followed by optional digits)
    if _MASKED_PATTERN.match(cleaned):
        return True
    return False


def normalize_models(raw: str) -> str:
    """Normalizes a multi-model field (one per line and/or separated by
    comma/semicolon) into clean CSV: spaces stripped, duplicates removed, order kept."""
    if not raw:
        return ""
    parts = re.split(r"[\n\r;,]+", raw)
    out: List[str] = []
    for p in parts:
        p = p.strip()
        if p and p not in out:
            out.append(p)
    return ",".join(out)


# === ENCRYPTION HELPERS (STDLIB ONLY) ===

def _derive_master_key(secret_key: str) -> bytes:
    """Derive a 32-byte master key via SHA-256."""
    return hashlib.sha256(secret_key.encode("utf-8")).digest()


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """RFC 5869 HKDF-SHA256 (stdlib only, up to 255 * 32 bytes)."""
    if not salt:
        salt = b"\x00" * 32
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out = bytearray()
    t = b""
    counter = 1
    while len(out) < length:
        t = hmac.new(prk, t + info + bytes([counter]), hashlib.sha256).digest()
        out.extend(t)
        counter += 1
    return bytes(out[:length])


def _encrypt_secret(plaintext: str, master_key: bytes, aad: str = "") -> str:
    """Encrypt a secret using enc:v3 (HKDF-SHA256 key separation +
    HMAC-SHA256-CTR + AAD-bound Encrypt-then-MAC, pure stdlib).

    The AAD binds the storage context (e.g. "cfg:AFTERNIC_API_KEY" for
    app_settings, "wino_custom_news" for the news vault) into the HMAC tag:
    a blob moved to another context (AAD swap) fails authentication.

    Format returned: 'enc:v3:<base64(nonce_16 + ciphertext + hmac_32)>'
    """
    if not plaintext:
        return ""
    pt = plaintext.encode("utf-8")
    nonce = secrets.token_bytes(16)
    aad_bytes = (aad or "").encode("utf-8")
    enc_key = _hkdf_sha256(master_key, nonce, b"crm:cfg:v3:enc:" + aad_bytes, 32)
    mac_key = _hkdf_sha256(master_key, nonce, b"crm:cfg:v3:mac:" + aad_bytes, 32)

    # Keystream HMAC-SHA256(enc_key, "ks:v3:" || nonce || counter)
    keystream = b""
    counter = 0
    while len(keystream) < len(pt):
        keystream += hmac.new(
            enc_key,
            b"ks:v3:" + nonce + counter.to_bytes(4, "big"),
            hashlib.sha256,
        ).digest()
        counter += 1
    keystream = keystream[:len(pt)]

    ciphertext = bytes(a ^ b for a, b in zip(pt, keystream))
    tag = hmac.new(
        mac_key,
        b"tag:v3:" + struct.pack(">I", len(aad_bytes)) + aad_bytes + nonce + ciphertext,
        hashlib.sha256,
    ).digest()

    return "enc:v3:" + base64.b64encode(nonce + ciphertext + tag).decode("ascii")


def _decrypt_secret(encrypted_b64: str, master_key: bytes, aad: str = "") -> Optional[str]:
    """Decrypts an enc:v3:... or enc:v2:... secret.

    Returns None if authentication fails (wrong key, wrong AAD, tamper) or
    if the format is the legacy enc:v1 (hard-rejected, SEC-F3 - it provides
    no confidentiality). Non-encrypted values are returned as-is.
    """
    if not encrypted_b64:
        return ""
    if encrypted_b64.startswith("enc:v3:"):
        version = 3
        payload_b64 = encrypted_b64[len("enc:v3:"):]
    elif encrypted_b64.startswith("enc:v2:"):
        version = 2
        payload_b64 = encrypted_b64[len("enc:v2:"):]
    elif encrypted_b64.startswith("enc:v1:"):
        # SEC-F3: enc:v1 keystream = SHA-256(nonce || counter), fully
        # computable from the public nonce - NO confidentiality. Hard
        # reject: never decrypt again; the setting must be re-saved to
        # upgrade it to enc:v3. (Key name is logged, never the value.)
        print("[CONFIG_STORE] SECURITY: legacy enc:v1 secret rejected "
              "(no confidentiality); re-save setting to upgrade to enc:v3.")
        return None
    else:
        return encrypted_b64

    try:
        raw = base64.b64decode(payload_b64)
        if len(raw) < 48:
            return None
        nonce = raw[:16]
        tag = raw[-32:]
        ciphertext = raw[16:-32]
        aad_bytes = (aad or "").encode("utf-8")

        if version == 3:
            enc_key = _hkdf_sha256(master_key, nonce, b"crm:cfg:v3:enc:" + aad_bytes, 32)
            mac_key = _hkdf_sha256(master_key, nonce, b"crm:cfg:v3:mac:" + aad_bytes, 32)
            expected_tag = hmac.new(
                mac_key,
                b"tag:v3:" + struct.pack(">I", len(aad_bytes)) + aad_bytes
                + nonce + ciphertext,
                hashlib.sha256,
            ).digest()
        else:
            expected_tag = hmac.new(master_key, b"tag:v2:" + nonce + ciphertext, hashlib.sha256).digest()

        if not hmac.compare_digest(tag, expected_tag):
            return None

        ct_len = len(ciphertext)
        keystream = b""
        counter = 0
        while len(keystream) < ct_len:
            if version == 3:
                keystream += hmac.new(
                    enc_key,
                    b"ks:v3:" + nonce + counter.to_bytes(4, "big"),
                    hashlib.sha256,
                ).digest()
            else:
                keystream += hmac.new(
                    master_key,
                    b"ks:v2:" + nonce + counter.to_bytes(4, "big"),
                    hashlib.sha256,
                ).digest()
            counter += 1
        keystream = keystream[:ct_len]

        plaintext_bytes = bytes(a ^ b for a, b in zip(ciphertext, keystream))
        return plaintext_bytes.decode("utf-8")
    except Exception:
        return None


# === ENVIRONMENT SNAPSHOT ===

_env_snapshot: Dict[str, str] = {}


def capture_boot_env_snapshot() -> Dict[str, str]:
    """Capture current os.environ values (keys matching CONFIG_SCHEMA) before DB overrides.

    Returns the snapshot dict.
    """
    global _env_snapshot
    _env_snapshot = {}
    for key in _KEY_INDEX:
        val = os.environ.get(key)
        if val is not None:
            _env_snapshot[key] = val
    return dict(_env_snapshot)


def get_boot_snapshot() -> Dict[str, str]:
    """Return the current boot snapshot (empty if not yet captured)."""
    return dict(_env_snapshot)


def apply_db_overrides_to_environ(conn: sqlite3.Connection) -> int:
    """Read all cfg:* keys from app_settings, decrypt secrets, and set os.environ.

    Returns the count of overrides applied.
    """
    cursor = conn.execute("SELECT key, value FROM app_settings WHERE key LIKE 'cfg:%'")
    count = 0
    for row in cursor:
        db_key, encrypted_value = row
        config_key = db_key[4:]  # strip "cfg:"
        schema = _KEY_INDEX.get(config_key)
        if not schema:
            continue
        mk = _get_master_key(conn)

        if schema["secret"]:
            value = _decrypt_secret(encrypted_value, mk, aad=db_key)
            if value is None:
                # SEC-F8: an undecryptable override (rotated master key,
                # tampered blob, or a rejected legacy format) must NEVER
                # clobber a working environment value with a sentinel.
                # Keep the existing os.environ value; log the key name only
                # (never a value).
                print("[CONFIG_STORE] WARN: unable to decrypt override for "
                      f"{config_key}; keeping existing environment value.")
                continue
        else:
            value = encrypted_value or ""

        os.environ[config_key] = value
        count += 1
    return count


# === CORE FUNCTIONS ===

def is_production_deployment() -> bool:
    """P0-1 (audit hardening): canonical production-mode detector.

    Order:
    1. CRM_ENV=production|prod -> True (explicit switch, primary).
    2. CRM_ENV=development|dev -> False (explicit, wins over heuristics).
    3. Otherwise inferred: VPS/container environment (is_vps_or_container_env)
       or APP_URL=https:// (TLS termination) -> True; else False (local dev).

    Used by: app.py init_auth (SECRET_KEY must come from the environment in
    production - FATAL boot error otherwise) and _get_master_key (no DB or
    generated fallback in production). Local development (.env present and
    writable, http:// URL, no CRM_ENV) keeps the historical behavior
    (auto-generated secret persisted in portfolio.db) so the local workflow
    is never broken; a VPS/CapRover/Docker/K8s deployment is production.
    """
    raw = os.environ.get("CRM_ENV", "").strip().lower()
    if raw in ("production", "prod"):
        return True
    if raw in ("development", "dev"):
        return False
    if is_vps_or_container_env():
        return True
    app_url = os.environ.get("APP_URL", "").strip().lower()
    return app_url.startswith("https://")


def _get_master_key(conn: sqlite3.Connection) -> bytes:
    """Derives a 32-byte master key from SECRET_KEY or app_settings.secret_key.

    P0-1 (audit hardening): in a PRODUCTION deployment (CRM_ENV=production,
    VPS/container context or https:// APP_URL) the master key MUST come from
    the environment: if SECRET_KEY is absent there, a RuntimeError is raised
    instead of falling back to the DB or generating a secret (a DB/volume
    backup would otherwise contain both the vault and its key).
    Development mode keeps the historical behavior: if both sources are
    missing, a random secrets.token_hex(32) secret is generated and persisted
    in app_settings.
    """
    secret = os.environ.get("SECRET_KEY", "").strip()
    if is_production_deployment():
        if not secret:
            raise RuntimeError(
                "SECRET_KEY is missing from the environment in a production "
                "deployment: the config-encryption master key can no longer fall "
                "back to portfolio.db (a volume backup would contain both the "
                "vault and its key). Set SECRET_KEY in the environment "
                "(openssl rand -hex 32), or run in development mode "
                "(local .env / CRM_ENV=development).")
        # P1-5: refuse a weak / placeholder SECRET_KEY in production (fail-closed).
        if len(secret) < 32 or secret.lower().startswith(
                ("change-me", "demo-only")):
            raise RuntimeError(
                "SECRET_KEY in the environment is a weak or placeholder value "
                "(< 32 chars or starts with change-me / demo-only) in a "
                "production deployment (audit P1-5). Set SECRET_KEY to 64 "
                "random hex (openssl rand -hex 32).")
    if not secret:
        try:
            row = conn.execute("SELECT value FROM app_settings WHERE key = 'secret_key'").fetchone()
            if row and row[0]:
                secret = str(row[0]).strip()
        except Exception:
            pass
    if not secret:
        secret = secrets.token_hex(32)
        try:
            conn.execute(
                "INSERT OR IGNORE INTO app_settings (key, value) VALUES ('secret_key', ?)",
                (secret,),
            )
            conn.commit()
        except Exception:
            pass
    return hashlib.sha256(secret.encode("utf-8")).digest()


# === VPS/CAPROVER SECURITY POSTURE (NO SENSITIVE VALUE EXPOSED) ===

# Project .env (repository root) - default path of the VPS heuristics.
DEFAULT_ENV_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"
)


def is_vps_or_container_env(env_path: Optional[str] = None) -> bool:
    """Detects a VPS/container deployment (CapRover, Docker, K8s).

    Order: CRM_VPS_MODE=1 -> True (forced); CRM_VPS_MODE=0 -> False (forced);
    otherwise heuristics: /.dockerenv, CAPROVER_APP_NAME, KUBERNETES_SERVICE_HOST,
    or a missing/non-writable .env (ephemeral container without a .env volume).
    """
    raw = os.environ.get("CRM_VPS_MODE", "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    if os.path.exists("/.dockerenv"):
        return True
    if os.environ.get("CAPROVER_APP_NAME") or os.environ.get("KUBERNETES_SERVICE_HOST"):
        return True
    ep = env_path or DEFAULT_ENV_PATH
    # A missing / non-writable .env signals an ephemeral container ONLY when
    # detecting a real deployment (the default env path). Under CRM_TEST_MODE=1
    # the suite runs by design without a .env, so the default-path heuristic
    # must not misclassify the test suite as a production container. Explicit
    # env_path probes (unit-testing the heuristic itself) always honor it.
    if env_path is None and os.environ.get(
            "CRM_TEST_MODE", "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    if not os.path.exists(ep):
        return True
    if not os.access(ep, os.W_OK):
        return True
    return False


def get_shadowed_env_keys(conn: sqlite3.Connection) -> List[str]:
    """Return sorted config key names where a DB cfg:* override differs from the
    boot OS/CapRover environment snapshot (never returns any values)."""
    shadowed: List[str] = []
    if not _env_snapshot:
        return shadowed
    try:
        rows = conn.execute("SELECT key, value FROM app_settings WHERE key LIKE 'cfg:%'").fetchall()
    except Exception:
        return shadowed
    mk: Optional[bytes] = None
    for row in rows:
        db_key, raw_val = row[0], row[1]
        config_key = db_key[4:]
        schema = _KEY_INDEX.get(config_key)
        if not schema:
            continue
        boot_val = _env_snapshot.get(config_key)
        if boot_val is None or boot_val == "":
            continue
        if schema["secret"]:
            try:
                if mk is None:
                    mk = _get_master_key(conn)
                db_val = _decrypt_secret(raw_val, mk, aad=db_key)
            except Exception:
                db_val = None
            if db_val is None:
                continue
        else:
            db_val = raw_val or ""
        if db_val != str(boot_val):
            shadowed.append(config_key)
    return sorted(shadowed)


def get_security_posture(conn: sqlite3.Connection, env_path: Optional[str] = None) -> Dict[str, Any]:
    """VPS/CapRover security posture (names/states only).

    Returns a NON-SENSITIVE dict (never any key value):
    {master_key_source: "env"|"db"|"generated", secret_key_in_env, is_vps_mode,
     env_file_exists, env_writable, default_sync_to_env, cookie_secure,
     trust_proxy, encryption_scheme: "enc:v3", shadowed_env_keys: [...], warnings: [...]}.
    """
    ep = env_path or DEFAULT_ENV_PATH
    secret_in_env = bool(os.environ.get("SECRET_KEY", "").strip())
    secret_in_db = False
    try:
        row = conn.execute("SELECT value FROM app_settings WHERE key = 'secret_key'").fetchone()
        secret_in_db = bool(row and str(row[0]).strip())
    except Exception:
        secret_in_db = False
    master_key_source = "env" if secret_in_env else ("db" if secret_in_db else "generated")
    vps_mode = is_vps_or_container_env(ep)
    app_url = os.environ.get("APP_URL", "").strip()
    app_is_https = app_url.lower().startswith("https://")
    raw_sc = os.environ.get("CRM_SECURE_COOKIES", "").strip().lower()
    raw_tp = os.environ.get("CRM_TRUST_PROXY", "").strip().lower()
    cookie_secure = (raw_sc in ("1", "true", "yes", "on")) or \
        (app_is_https and raw_sc not in ("0", "false", "no", "off"))
    trust_proxy = (raw_tp in ("1", "true", "yes", "on")) or \
        (app_is_https and raw_tp not in ("0", "false", "no", "off"))

    shadowed_env_keys = get_shadowed_env_keys(conn)

    warnings: List[str] = []
    if vps_mode and not secret_in_env:
        warnings.append(
            "SECRET_KEY is stored inside portfolio.db rather than in your VPS/CapRover "
            "Environment Variables - set SECRET_KEY (64 random hex chars) in the host "
            "Env Vars for cryptographic separation from the DB volume."
        )
    if app_is_https and not cookie_secure:
        warnings.append(
            "APP_URL is https:// but secure session cookies are disabled (CRM_SECURE_COOKIES=0)."
        )
    if vps_mode and not trust_proxy:
        warnings.append(
            "VPS mode: X-Forwarded-For is not trusted (CRM_TRUST_PROXY) - per-IP rate "
            "limits may see the proxy IP instead of the client IPs."
        )
    if shadowed_env_keys:
        shown = ", ".join(shadowed_env_keys[:8])
        extra = f" (+{len(shadowed_env_keys) - 8} more)" if len(shadowed_env_keys) > 8 else ""
        warnings.append(
            f"DB config overrides (cfg:*) shadow differing OS/CapRover env vars: {shown}{extra}."
        )
    return {
        "master_key_source": master_key_source,
        "secret_key_in_env": secret_in_env,
        "is_vps_mode": vps_mode,
        "env_file_exists": os.path.isfile(ep),
        "env_writable": os.path.isfile(ep) and os.access(ep, os.W_OK),
        "default_sync_to_env": (not vps_mode),
        "cookie_secure": cookie_secure,
        "trust_proxy": trust_proxy,
        "encryption_scheme": "enc:v3",
        "shadowed_env_keys": shadowed_env_keys,
        "warnings": warnings,
    }


def save_ui_config(
    conn: sqlite3.Connection,
    updates: Union[Dict[str, Any], List[Dict[str, Any]]],
    sync_to_env: Optional[bool] = None,
    env_path: Optional[str] = None,
    master_key: Optional[str] = None,
) -> Dict[str, str]:
    """Save UI configuration to app_settings.

    Parameters
    ----------
    conn : sqlite3.Connection
        Database connection with app_settings table.
    updates : dict or list
        Mapping of config key -> value, OR a list [{"key": k, "value": v}, ...]
        sent by the Settings UI modal. Keys must exist in CONFIG_SCHEMA.
    sync_to_env : bool or None
        True/False = explicit. None = default: enabled locally,
        DISABLED on VPS/container (is_vps_or_container_env) - storage there is
        100 % encrypted enc:v3: in portfolio.db, never cleartext in .env.
    env_path : str or None
        Path to .env file.
    master_key : str or None
        Override master key (uses DB secret_key if None).

    Returns
    -------
    dict
        Results per key: {"AFTERNIC_API_KEY": "ok"|"skipped-masked"|"unknown-key"}.
    """
    # Safe default - sync .env only outside VPS/container.
    if sync_to_env is None:
        sync_to_env = not is_vps_or_container_env(env_path)

    results: Dict[str, str] = {}
    # Normalize updates (dict or list of [{"key","value"}] items)
    if isinstance(updates, list):
        normalized_updates: Dict[str, Any] = {}
        for item in updates:
            if isinstance(item, dict) and item.get("key"):
                normalized_updates[str(item["key"]).strip()] = item.get("value", "")
        updates = normalized_updates
    if not isinstance(updates, dict) or not updates:
        return results

    if master_key:
        master_key_str: Optional[str] = master_key
        mk = _derive_master_key(master_key)
    else:
        master_key_str = None
        mk = _get_master_key(conn)

    for config_key, value in updates.items():
        schema = _KEY_INDEX.get(config_key)
        if not schema:
            results[config_key] = "unknown-key"
            continue

        # Skip masked sentinels on secret fields
        str_value = str(value) if value is not None else ""
        if _is_masked_sentinel(str_value, schema["secret"]):
            results[config_key] = "skipped-masked"
            continue

        # Multi-model normalization (one per line or separated by
        # comma/semicolon -> clean CSV) before any storage.
        if schema.get("multi_model"):
            str_value = normalize_models(str_value)

        str_value = _sanitize_env_value(str_value)

        # "Clearable" secret (optional custom key for local servers such as
        # Ollama/LM Studio) - an EXPLICIT empty value removes the
        # UI override and restores the boot value (or pops it from os.environ).
        if schema["secret"] and not str_value and schema.get("clearable_empty"):
            db_key_clear = f"cfg:{config_key}"
            existed = conn.execute(
                "SELECT 1 FROM app_settings WHERE key = ?", (db_key_clear,)
            ).fetchone()
            if existed:
                conn.execute("DELETE FROM app_settings WHERE key = ?", (db_key_clear,))
            snapshot_val = _env_snapshot.get(config_key)
            if snapshot_val is not None:
                os.environ[config_key] = snapshot_val
            else:
                os.environ.pop(config_key, None)
            results[config_key] = "cleared"
            continue

        # If secret, encrypt; otherwise store plain
        if schema["secret"]:
            if not str_value:
                # Empty string on secret field - do nothing (keep existing)
                results[config_key] = "skipped-empty"
                continue
            encrypted = _encrypt_secret(str_value, mk, aad=f"cfg:{config_key}")
            db_value = encrypted
        else:
            db_value = str_value

        db_key = f"cfg:{config_key}"
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
            (db_key, db_value),
        )

        # Update os.environ immediately so the change applies without a restart.
        # An empty value on a non-secret key REMOVES the key from
        # os.environ (before: the key kept its previous value).
        if str_value:
            os.environ[config_key] = str_value
        else:
            os.environ.pop(config_key, None)

        results[config_key] = "ok"

    # Sync to .env if requested - pass os.environ so sync reads plaintext directly
    if sync_to_env and env_path:
        _sync_to_env_file(env_path, updates, _KEY_INDEX, master_key_str or "", mk, os.environ)

    return results


def _sync_to_env_file(
    env_path: str,
    updates: Dict[str, Any],
    key_index: Dict[str, Dict[str, Any]],
    master_key_str: str,
    mk: bytes,
    env_overrides: Optional[Dict[str, str]] = None,
) -> None:
    """Sync updated config keys to a .env file (append/update without touching others).

    Parameters
    ----------
    env_overrides : dict or None
        Current os.environ values (plaintext). Used for non-secret keys to avoid
        decrypting the ciphertext stored in `updates`.
    """
    if not env_path or not os.path.isfile(env_path):
        return

    # Read existing lines (preserve comments and structure)
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            existing_lines = f.readlines()
    except (OSError, IOError):
        return

    existing_keys: Dict[str, int] = {}
    for i, line in enumerate(existing_lines):
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        if m:
            existing_keys[m.group(1)] = i

    # Backup if file already has content
    if os.path.getsize(env_path) > 0:
        backup_dir = os.path.join(os.path.dirname(env_path), "backups")
        try:
            os.makedirs(backup_dir, exist_ok=True)
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            backup_path = os.path.join(backup_dir, f".env.bak_{ts}")
            shutil.copy2(env_path, backup_path)
            if os.name != "nt":
                try:
                    os.chmod(backup_path, 0o600)
                except (OSError, IOError):
                    pass
            try:
                baks = [
                    os.path.join(backup_dir, fn)
                    for fn in os.listdir(backup_dir)
                    if fn.startswith(".env.bak_") and os.path.isfile(os.path.join(backup_dir, fn))
                ]
                baks.sort(key=lambda p: (os.path.getmtime(p), os.path.basename(p)), reverse=True)
                for old_bak in baks[MAX_ENV_BACKUPS:]:
                    try:
                        os.unlink(old_bak)
                    except (OSError, IOError):
                        pass
            except (OSError, IOError):
                pass
        except (OSError, IOError):
            pass  # If we can't backup, continue anyway

    # Detect line ending style from first line
    line_ending = "\r\n" if existing_lines and "\r\n" in existing_lines[0] else "\n"

    # Update or append keys
    new_lines = list(existing_lines)
    appended: set = set()

    for config_key, value in updates.items():
        schema = key_index.get(config_key)
        if not schema:
            continue

        str_value = str(value) if value is not None else ""
        if _is_masked_sentinel(str_value, schema["secret"]):
            continue
        # Multi-model values normalized to CSV (a raw newline would
        # break the .env format).
        if schema.get("multi_model"):
            str_value = normalize_models(str_value)
        str_value = _sanitize_env_value(str_value)

        # Protect regular secret fields against empty overwrites;
        # clearable secrets and non-secret fields may be explicitly emptied (KEY=).
        clearable = bool(schema.get("clearable_empty"))
        if schema["secret"] and not str_value and not clearable:
            continue

        # Always prefer env_overrides (plaintext from os.environ) when non-empty.
        # Empty values stay empty so cleared non-secret/clearable keys write KEY=.
        if str_value and env_overrides and config_key in env_overrides:
            str_value = _sanitize_env_value(env_overrides[config_key])

        line = f"{config_key}={str_value}{line_ending}"

        if config_key in existing_keys:
            idx = existing_keys[config_key]
            new_lines[idx] = line
        elif str_value:
            # Never add an empty key that is absent from the file
            if new_lines and not new_lines[-1].endswith(("\n", "\r")):
                new_lines[-1] = new_lines[-1] + line_ending
            new_lines.append(line)
            existing_keys[config_key] = len(new_lines) - 1
        appended.add(config_key)

    try:
        with open(env_path, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
        # Restrict permissions on POSIX (the local .env contains
        # cleartext secrets after sync) - no effect on Windows (NTFS ACLs).
        if os.name != "nt":
            try:
                os.chmod(env_path, 0o600)
            except (OSError, IOError):
                pass
    except (OSError, IOError):
        pass  # File not writable - silently ignore


def clear_ui_override(conn: sqlite3.Connection, key: str) -> str:
    """Remove a cfg:* override from app_settings and restore os.environ from boot snapshot.

    Returns "ok", "not-found", or "unknown-key".
    """
    if key not in _KEY_INDEX:
        return "unknown-key"

    db_key = f"cfg:{key}"
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (db_key,)
    ).fetchone()
    if not row:
        return "not-found"

    conn.execute("DELETE FROM app_settings WHERE key = ?", (db_key,))

    # Restore from snapshot
    snapshot_val = _env_snapshot.get(key)
    if snapshot_val is not None:
        os.environ[key] = snapshot_val
    elif key in os.environ:
        del os.environ[key]

    return "ok"


def get_ui_config_overview(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Return an overview of all configured keys grouped by section.

    Returns dict mapping group_name -> list of entry dicts:
    {key, label, group, secret, configured, source, value_or_masked}

    Also includes the "security_posture" key (a dict, not a list) -
    consumers iterating the groups must ignore non-list values.
    """
    # Load all cfg:* keys from DB
    cursor = conn.execute("SELECT key, value FROM app_settings WHERE key LIKE 'cfg:%'")
    db_values: Dict[str, str] = {}
    for row in cursor:
        db_values[row[0]] = row[1]

    # Derive master key for decryption (_get_master_key already returns
    # the derived bytes - no static secret fallback).
    mk = _get_master_key(conn)

    result: Dict[str, List[Dict[str, Any]]] = {}
    for group_name, fields in CONFIG_SCHEMA.items():
        group_entries: List[Dict[str, Any]] = []
        for field in fields:
            config_key = field["key"]
            db_key = f"cfg:{config_key}"

            # Resolved value (DB ui override > .env) + its source.
            resolved = None
            if db_key in db_values:
                raw_val = db_values[db_key]
                if field["secret"]:
                    try:
                        resolved = _decrypt_secret(raw_val, mk, aad=db_key)
                    except ValueError:
                        resolved = None  # decryption failed: nothing is exposed
                else:
                    resolved = raw_val or ""
                source = "ui"
            elif config_key in os.environ:
                resolved = os.environ[config_key]
                source = "env"
            else:
                # Legacy alias (e.g. 'apikey_newsdata' for
                # NEWSDATA_API_KEY) - a key present in .env under an alias
                # counts as source 'env' (the wino.py backend does the same).
                _alias_val = ""
                for _al in field.get("aliases") or ():
                    if os.environ.get(_al, "").strip():
                        _alias_val = os.environ[_al]
                        break
                if _alias_val:
                    resolved = _alias_val
                    source = "env"
                elif field.get("default") is not None:
                    source = "default"
                else:
                    source = "none"

            # A resolved secret is NEVER exposed in cleartext - whether the value
            # comes from the DB (source == 'ui') or from .env (source == 'env'):
            # mask: 4 bullets + last 4 chars (4 bullets if length <= 4).
            if field["secret"]:
                if resolved:
                    display = "••••" + resolved[-4:] if len(resolved) > 4 else "••••"
                else:
                    display = ""
            else:
                display = resolved if resolved else ""

            entry = {
                "key": config_key,
                "label": field["label"],
                "group": group_name,
                "secret": field["secret"],
                # 'configured' also covers resolution by alias
                # (source == 'env' via an alias) - aligns the modal with wino.py.
                "configured": db_key in db_values or source in ("ui", "env"),
                "source": source,
                "value_or_masked": display,
            }
            group_entries.append(entry)
        result[group_name] = group_entries

    # VPS/CapRover security posture (non-sensitive data only)
    result["security_posture"] = get_security_posture(conn)

    return result


# === UTILITY ===

def list_groups() -> List[str]:
    """Return the list of configuration group names."""
    return list(CONFIG_SCHEMA.keys())


def list_keys(group: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return schema entries, optionally filtered by group."""
    if group:
        return list(CONFIG_SCHEMA.get(group, []))
    all_keys: List[Dict[str, Any]] = []
    for fields in CONFIG_SCHEMA.values():
        all_keys.extend(fields)
    return all_keys


def validate_key(key: str) -> bool:
    """Check whether a key is known in the schema."""
    return key in _KEY_INDEX


def get_schema_field(key: str) -> Optional[Dict[str, Any]]:
    """Return the schema field definition for a given key, or None."""
    return _KEY_INDEX.get(key)


# === AI FILE IMPORT (.ENV / .JSON) - STRICT WHITELIST ===

# Only these keys can enter via the import. NO registrar key,
# ADMIN_PASSWORD, SECRET_KEY or similar can be introduced or written.
AI_IMPORT_WHITELIST: List[str] = [
    # AI providers
    "GEMINI_API_KEY", "GEMINI_MODEL",
    "OPENAI_API_KEY", "OPENAI_MODEL", "OPENAI_API_BASE",
    "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "ANTHROPIC_API_BASE",
    "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL", "DEEPSEEK_API_BASE",
    # DNRater domain valuation (30 coins/lookup)
    "DNRATER_API_KEY",
    # Custom endpoint (Ollama, LM Studio, vLLM, llama.cpp, gateways)
    "CUSTOM_AI_BASE_URL", "CUSTOM_AI_API_KEY", "CUSTOM_AI_MODEL",
    "CUSTOM_AI_TIMEOUT_SECONDS",
    "CUSTOM_AI_LABEL", "CUSTOM_AI_TOOLS", "CUSTOM_AI_VISION",
    # TypeSafe Jev
    "TYPESAFE_API_KEY", "TYPESAFE_MODEL", "TYPESAFE_API_BASE", "TYPESAFE_TIMEOUT_SECONDS",
    # Default provider + WinO news sources
    "AI_DEFAULT_PROVIDER",
    "MEDIASTACK_API_KEY", "GNEWS_API_KEY", "NEWSAPI_KEY", "CURRENTS_API_KEY",
    # 5th news source (+ legacy alias 'apikey_newsdata' for existing
    # .env files - both spellings accepted on import).
    "NEWSDATA_API_KEY", "apikey_newsdata",
]


def parse_ai_import(text: str, fmt: Optional[str] = None) -> Tuple[Dict[str, str], List[str]]:
    """Parse a .env or .json file provided by the browser.

    Returns (accepted, rejected):
      accepted: {WHITELISTED_KEY: raw_value} (values stay server-side,
      the UI only sees masked versions)
      rejected: names of keys present but outside the whitelist (never written)

    Accepted JSON formats:
      - flat: {"GEMINI_API_KEY": "...", "CUSTOM_AI_BASE_URL": "..."}
      - provider shape (OpenCode/OpenRouter): {"ollama": {"apiKey",
        "baseURL", "models"/"model"}} -> mapped to CUSTOM_AI_*
    """
    text = (text or "").strip()
    if not text:
        return {}, []
    fmt = (fmt or "").strip().lower()
    if fmt not in ("env", "json"):
        fmt = "json" if text.lstrip().startswith("{") else "env"

    raw: Dict[str, str] = {}
    rejected: List[str] = []

    if fmt == "json":
        try:
            data = json.loads(text)
        except Exception:
            return {}, ["<Unreadable JSON>"]
        if not isinstance(data, dict):
            return {}, ["<JSON object expected>"]
        for k, v in data.items():
            key_name = str(k).strip()
            if isinstance(v, dict):
                # Provider shape: {"apiKey"/"api_key", "baseURL"/"base_url", "models"/"model"}
                inner = v
                # some files nest the settings under the "settings" key
                if isinstance(inner.get("settings"), dict):
                    inner = {**v, **inner["settings"]}
                api_key = str(inner.get("apiKey") or inner.get("api_key") or "").strip()
                base_url = str(inner.get("baseURL") or inner.get("base_url") or "").strip()
                models = inner.get("models")
                model_name = ""
                if isinstance(models, dict) and models:
                    model_name = str(next(iter(models.keys())))
                elif isinstance(models, str):
                    model_name = models.strip()
                elif isinstance(inner.get("model"), str):
                    model_name = inner.get("model", "").strip()
                prefix = "CUSTOM_AI"
                if api_key:
                    raw[f"{prefix}_API_KEY"] = api_key
                if base_url:
                    raw[f"{prefix}_BASE_URL"] = base_url
                if model_name:
                    raw[f"{prefix}_MODEL"] = model_name
                continue
            if isinstance(v, (str, int, float, bool)):
                key = key_name.upper()
                raw[key] = "" if v is None else str(v)
                continue
            rejected.append(key_name)
    else:
        lines = text.splitlines()
        i = 0
        while i < len(lines):
            line = lines[i].strip()
            if not line or line.startswith("#") or "=" not in line:
                i += 1
                continue
            if line.startswith("export "):
                line = line[7:]
            k, v = line.split("=", 1)
            key = k.strip().upper()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            elif v and v[0] in "\"'":
                # Quoted multi-line value (e.g. one model per line)
                quote = v[0]
                buf = [v[1:]]
                closed = False
                i += 1
                while i < len(lines):
                    if quote in lines[i]:
                        head, _, _tail = lines[i].partition(quote)
                        buf.append(head)
                        closed = True
                        break
                    buf.append(lines[i].rstrip())
                    i += 1
                if not closed:
                    # unterminated quote: keep what we have
                    pass
                v = "\n".join(buf)
            raw[key] = v
            i += 1

    wl = set(AI_IMPORT_WHITELIST)
    accepted: Dict[str, str] = {}
    for k, v in raw.items():
        if k in wl:
            accepted[k] = v
        elif k:
            rejected.append(k)
    return accepted, rejected


# === WINO CUSTOM NEWS APIS STORAGE (TABLE wino_custom_news) ===
# Custom news feeds (REST JSON or RSS/Atom) are stored in the database -
# not in .env: they are dynamic (added/removed from the UI) and their
# API key is encrypted enc:v3: like all secrets (never exposed in cleartext,
# masked as bullets+last4 in UI/API responses).

CUSTOM_NEWS_AUTH_TYPES = ("none", "query", "header", "bearer")

CUSTOM_NEWS_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS wino_custom_news (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        url TEXT NOT NULL,
        auth_type TEXT NOT NULL DEFAULT 'none',
        auth_param TEXT NOT NULL DEFAULT '',
        api_key_enc TEXT,
        enabled INTEGER NOT NULL DEFAULT 1,
        daily_limit INTEGER NOT NULL DEFAULT 100,
        created_at TEXT NOT NULL,
        last_test_at TEXT,
        last_test_ok INTEGER,
        last_test_detail TEXT
    )
"""


def ensure_custom_news_table(conn: sqlite3.Connection) -> None:
    """CREATE TABLE IF NOT EXISTS wino_custom_news (idempotent, boot-safe)."""
    conn.execute(CUSTOM_NEWS_TABLE_SQL)
    conn.commit()


@contextmanager
def _rows(conn: sqlite3.Connection):
    """Context manager: forces row_factory=sqlite3.Row for the block, then restores it.
    The functions below index rows by COLUMN NAME - do not assume the caller's
    row_factory."""
    prev = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.row_factory = prev


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mask_secret(plain: Optional[str]) -> str:
    """Standard UI/API masking: bullets + last 4 chars (empty if no key)."""
    s = str(plain or "").strip()
    return ("••••" + s[-4:]) if s else ""


def upsert_custom_news(conn: sqlite3.Connection, *, custom_id: Optional[int] = None,
                       name: str, url: str, auth_type: str = "none",
                       auth_param: str = "", api_key: Optional[str] = None,
                       enabled: bool = True, daily_limit: int = 100) -> Dict[str, Any]:
    """Create or update a Custom News API. Returns the row (key masked).

    `api_key=None` = leave the existing key untouched (partial update).
    `api_key=""` (empty) = remove the key (auth_type none)."""
    ensure_custom_news_table(conn)
    name = str(name or "").strip()
    url = str(url or "").strip()
    auth_type = str(auth_type or "none").strip().lower()
    auth_param = str(auth_param or "").strip()
    if not name or len(name) > 60:
        raise ValueError("Name required (1-60 chars)")
    if not url:
        raise ValueError("URL required")
    if auth_type not in CUSTOM_NEWS_AUTH_TYPES:
        raise ValueError("auth_type must be one of %s" % (CUSTOM_NEWS_AUTH_TYPES,))
    if auth_type in ("query", "header") and not re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", auth_param):
        raise ValueError("auth_param required for query/header auth (1-64 alnum/_/-)")
    daily_limit = max(1, min(100000, int(daily_limit or 100)))

    mk = _get_master_key(conn)
    row = None
    if custom_id is not None:
        with _rows(conn) as c:
            row = c.execute(
                "SELECT * FROM wino_custom_news WHERE id = ?", (int(custom_id),)
            ).fetchone()
        if row is None:
            raise ValueError("Custom news API not found")

    if api_key is None:
        key_enc = row["api_key_enc"] if row is not None else None
    else:
        key_enc = _encrypt_secret(str(api_key), mk, aad="wino_custom_news") if str(api_key).strip() else None

    if row is None:
        cur = conn.execute(
            "INSERT INTO wino_custom_news (name, url, auth_type, auth_param, api_key_enc, "
            "enabled, daily_limit, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (name, url, auth_type, auth_param, key_enc, 1 if enabled else 0,
             daily_limit, _now_iso()),
        )
        new_id = int(cur.lastrowid)
    else:
        new_id = int(row["id"])
        conn.execute(
            "UPDATE wino_custom_news SET name=?, url=?, auth_type=?, auth_param=?, "
            "api_key_enc=?, enabled=?, daily_limit=? WHERE id=?",
            (name, url, auth_type, auth_param, key_enc, 1 if enabled else 0,
             daily_limit, new_id),
        )
    conn.commit()
    return custom_news_row(conn, new_id)


def custom_news_row(conn: sqlite3.Connection, custom_id: int,
                    decrypt: bool = False) -> Optional[Dict[str, Any]]:
    """One wino_custom_news row as a dict. decrypt=True returns the key in cleartext
    (internal to wino.py only - never in a UI/API response).
    Read-only: returns None if the table does not exist yet."""
    try:
        with _rows(conn) as c:
            row = c.execute(
                "SELECT * FROM wino_custom_news WHERE id = ?", (int(custom_id),)
            ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    mk = _get_master_key(conn)
    plain_key = None
    if decrypt and row["api_key_enc"]:
        plain_key = _decrypt_secret(row["api_key_enc"], mk, aad="wino_custom_news")
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "url": row["url"],
        "auth_type": row["auth_type"],
        "auth_param": row["auth_param"] or "",
        "api_key": plain_key if decrypt else None,
        "api_key_masked": _mask_secret(plain_key) if decrypt else (
            _mask_secret(_decrypt_secret(row["api_key_enc"], mk, aad="wino_custom_news"))
            if row["api_key_enc"] else ""),
        "enabled": bool(row["enabled"]),
        "daily_limit": int(row["daily_limit"]),
        "created_at": row["created_at"],
        "last_test_at": row["last_test_at"],
        "last_test_ok": (None if row["last_test_ok"] is None else bool(row["last_test_ok"])),
        "last_test_detail": row["last_test_detail"],
    }


def list_custom_news(conn: sqlite3.Connection, include_disabled: bool = True) -> List[Dict[str, Any]]:
    """All Custom News APIs (keys masked) - ordered by name."""
    ensure_custom_news_table(conn)
    sql = "SELECT * FROM wino_custom_news"
    if not include_disabled:
        sql += " WHERE enabled = 1"
    sql += " ORDER BY name COLLATE NOCASE ASC"
    with _rows(conn) as c:
        ids = [int(r["id"]) for r in c.execute(sql).fetchall()]
    return [custom_news_row(conn, i) for i in ids]


def delete_custom_news(conn: sqlite3.Connection, custom_id: int) -> bool:
    conn.execute(CUSTOM_NEWS_TABLE_SQL)
    cur = conn.execute("DELETE FROM wino_custom_news WHERE id = ?", (int(custom_id),))
    conn.commit()
    return cur.rowcount == 1


def record_custom_news_test(conn: sqlite3.Connection, custom_id: int,
                            ok: bool, detail: str) -> None:
    conn.execute(CUSTOM_NEWS_TABLE_SQL)
    conn.execute(
        "UPDATE wino_custom_news SET last_test_at=?, last_test_ok=?, last_test_detail=? WHERE id=?",
        (_now_iso(), 1 if ok else 0, str(detail or "")[:200], int(custom_id)),
    )
    conn.commit()


# === ONE-SHOT TEST HARNESS (EXECUTED FROM EXTERNAL SCRIPT) ===

def run_tests() -> None:
    """Run self-tests and print PASS/FAIL for each.

    Uses 'self' prefix to reference local module functions,
    avoiding any import-path issues.
    """
    import tempfile
    import importlib

    # Reload fresh to avoid stale module state from prior imports
    try:
        import services.config_store as _ms
        importlib.reload(_ms)
    except ImportError:
        # Running as __main__ (python services/config_store.py)
        import sys, types
        _ms = types.ModuleType("config_store")
        _ms.__file__ = __file__
        _sys = sys.modules[__name__]
        for _name in ["sqlite3", "os", "re", "json", "hmac", "hashlib", "base64",
                       "secrets", "shutil", "datetime", "CONFIG_SCHEMA", "_KEY_INDEX",
                       "_derive_master_key", "_encrypt_secret", "_decrypt_secret",
                       "_is_masked_sentinel", "capture_boot_env_snapshot",
                       "get_boot_snapshot", "apply_db_overrides_to_environ",
                       "save_ui_config", "_sync_to_env_file", "clear_ui_override",
                       "get_ui_config_overview", "list_groups", "list_keys",
                       "validate_key", "get_schema_field"]:
            setattr(_ms, _name, getattr(_sys, _name))
        # Patch globals references inside _ms
        # Actually just use local variables directly
        _ms = _sys  # Use the current module as the namespace

    # Create in-memory DB
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('secret_key', 'test-master-key')")

    # Use the correct namespace
    ns = _ms

    results: List[str] = []

    # --- Test 1: enc:v3 roundtrip + AAD swap/tamper/wrong-key rejection + v1 reject + v2 dual-read ---
    try:
        mk = ns._derive_master_key("test-master-key")
        plaintext = "my-secret-api-key-12345"
        encrypted = ns._encrypt_secret(plaintext, mk, aad="cfg:AFTERNIC_API_KEY")
        assert encrypted.startswith("enc:v3:"), f"Bad prefix: {encrypted[:10]}"
        decrypted = ns._decrypt_secret(encrypted, mk, aad="cfg:AFTERNIC_API_KEY")
        assert decrypted == plaintext, f"Roundtrip failed: {decrypted} != {plaintext}"

        # AAD swap: the same blob under another context must NOT decrypt
        assert ns._decrypt_secret(encrypted, mk, aad="cfg:OTHER_KEY") is None, \
            "AAD swap must be rejected"
        assert ns._decrypt_secret(encrypted, mk, aad="") is None, \
            "Empty-AAD fallback must be rejected"

        # Tamper with one byte - the blob must be rejected (None, no exception)
        raw = base64.b64decode(encrypted[len("enc:v3:"):])
        tampered = bytearray(raw)
        tampered[20] ^= 0xFF
        tampered_b64 = "enc:v3:" + base64.b64encode(bytes(tampered)).decode("ascii")
        assert ns._decrypt_secret(tampered_b64, mk, aad="cfg:AFTERNIC_API_KEY") is None, \
            "HMAC tamper not detected"

        # Wrong master_key -> None (keys not rebuildable)
        assert ns._decrypt_secret(encrypted, b"wrong_key" * 4, aad="cfg:AFTERNIC_API_KEY") is None, \
            "Wrong master key must not decrypt"

        # SEC-F3: a legacy enc:v1: blob (no confidentiality) is HARD-REJECTED
        nonce_v1 = secrets.token_bytes(16)
        ct_v1 = plaintext.encode("utf-8")
        ks_v1 = hashlib.sha256(nonce_v1 + (0).to_bytes(4, "big")).digest()[:len(ct_v1)]
        ct_bytes = bytes(a ^ b for a, b in zip(ct_v1, ks_v1))
        tag_v1 = hmac.new(mk, nonce_v1 + ct_bytes, hashlib.sha256).digest()
        blob_v1 = "enc:v1:" + base64.b64encode(nonce_v1 + ct_bytes + tag_v1).decode("ascii")
        assert ns._decrypt_secret(blob_v1, mk) is None, \
            "Legacy enc:v1: blob must be hard-rejected (no confidentiality)"

        # Dual-read backward compatibility - a legacy enc:v2: blob still decrypts
        nonce_v2 = secrets.token_bytes(16)
        ks_v2 = b""
        _ctr = 0
        while len(ks_v2) < len(ct_v1):
            ks_v2 += hmac.new(mk, b"ks:v2:" + nonce_v2 + _ctr.to_bytes(4, "big"), hashlib.sha256).digest()
            _ctr += 1
        ct_v2 = bytes(a ^ b for a, b in zip(ct_v1, ks_v2[:len(ct_v1)]))
        tag_v2 = hmac.new(mk, b"tag:v2:" + nonce_v2 + ct_v2, hashlib.sha256).digest()
        blob_v2 = "enc:v2:" + base64.b64encode(nonce_v2 + ct_v2 + tag_v2).decode("ascii")
        assert ns._decrypt_secret(blob_v2, mk) == plaintext, \
            "Legacy enc:v2: blob must still decrypt (dual read)"

        results.append("PASS Test 1: enc:v3 roundtrip + AAD swap/tamper/wrong-key rejection + v1 reject + v2 dual-read")
    except Exception as e:
        results.append(f"FAIL Test 1: {e}")

    # --- Test 2: save_ui_config on :memory DB ---
    try:
        os.environ.pop("AFTERNIC_API_KEY", None)
        os.environ.pop("SEDO_VERIFY_TXT_VALUE", None)

        res = ns.save_ui_config(conn, {"AFTERNIC_API_KEY": "afternic-secret-key"}, sync_to_env=False)
        assert res["AFTERNIC_API_KEY"] == "ok", f"Save failed: {res}"

        row = conn.execute("SELECT value FROM app_settings WHERE key = 'cfg:AFTERNIC_API_KEY'").fetchone()
        assert row is not None, "DB row not found"
        assert row[0].startswith("enc:v3:"), f"Not encrypted: {row[0][:20]}"

        # The stored blob decrypts with its own AAD and NOT with another one
        assert ns._decrypt_secret(row[0], mk, aad="cfg:AFTERNIC_API_KEY") == "afternic-secret-key", \
            "Stored blob must decrypt with its cfg:<KEY> AAD"
        assert ns._decrypt_secret(row[0], mk, aad="cfg:SPACESHIP_API_KEY") is None, \
            "Stored blob must be rejected under a swapped AAD"

        # XOR with the legacy SHA-256(nonce || 0) keystream does NOT reveal the v3 plaintext
        _raw = base64.b64decode(row[0][len("enc:v3:"):])
        _nonce, _ct2 = _raw[:16], _raw[16:-32]
        _ks_legacy = hashlib.sha256(_nonce + (0).to_bytes(4, "big")).digest()[:len(_ct2)]
        _legacy_pt = bytes(a ^ b for a, b in zip(_ct2, _ks_legacy))
        assert b"afternic-secret-key" not in _legacy_pt, \
            "Legacy v1 keystream must not reveal v3 plaintext"
        # Wrong master_key on the stored blob -> None
        assert ns._decrypt_secret(row[0], b"wrong_key" * 4, aad="cfg:AFTERNIC_API_KEY") is None, \
            "Wrong master key must return None on stored blob"

        assert os.environ.get("AFTERNIC_API_KEY") == "afternic-secret-key", "os.environ not updated"

        overview = ns.get_ui_config_overview(conn)
        af_entry = next((e for e in overview.get("marketplaces", []) if e["key"] == "AFTERNIC_API_KEY"), None)
        assert af_entry is not None, "AFTERNIC_API_KEY not in overview"
        assert af_entry["source"] == "ui"
        assert "afternic-secret-key" not in af_entry["value_or_masked"]
        assert af_entry["value_or_masked"].startswith("\u2022" * 4)

        # Insert TXT and recompute overview
        ns.save_ui_config(conn, {"SEDO_VERIFY_TXT_VALUE": "sedo-verification-xyz123"}, sync_to_env=False)
        overview2 = ns.get_ui_config_overview(conn)
        txt_entry = next((e for e in overview2.get("marketplace_verification_txts", []) if e["key"] == "SEDO_VERIFY_TXT_VALUE"), None)
        assert txt_entry is not None, "SEDO_VERIFY_TXT_VALUE not in overview"
        assert txt_entry["value_or_masked"] == "sedo-verification-xyz123", \
            f"TXT not readable: got='{txt_entry['value_or_masked']}'"

        results.append("PASS Test 2: save_ui_config encryption + env + overview masking")
    except Exception as e:
        results.append(f"FAIL Test 2: {e}")

    # --- Test 3: Masked sentinel does not overwrite ---
    try:
        os.environ.pop("SPACESHIP_API_KEY", None)

        ns.save_ui_config(conn, {"SPACESHIP_API_KEY": "real-spaceship-key"}, sync_to_env=False)
        assert os.environ.get("SPACESHIP_API_KEY") == "real-spaceship-key"

        res = ns.save_ui_config(conn, {"SPACESHIP_API_KEY": "\u2022\u2022\u2022\u20221234"}, sync_to_env=False)
        assert res["SPACESHIP_API_KEY"] == "skipped-masked", f"Sentinel not skipped: {res}"

        assert os.environ.get("SPACESHIP_API_KEY") == "real-spaceship-key", "Value was overwritten by sentinel"

        results.append("PASS Test 3: Masked sentinel preserves existing value")
    except Exception as e:
        results.append(f"FAIL Test 3: {e}")

    # --- Test 4: clear_ui_override ---
    try:
        ns.capture_boot_env_snapshot()
        os.environ["AFTERNIC_API_KEY"] = "afternic-secret-key"

        ns.save_ui_config(conn, {"AFTERNIC_API_KEY": "new-override-key"}, sync_to_env=False)
        assert os.environ.get("AFTERNIC_API_KEY") == "new-override-key"

        ns.clear_ui_override(conn, "AFTERNIC_API_KEY")

        row = conn.execute("SELECT value FROM app_settings WHERE key = 'cfg:AFTERNIC_API_KEY'").fetchone()
        assert row is None, f"DB entry not deleted: {row}"

        assert os.environ.get("AFTERNIC_API_KEY") == "afternic-secret-key", \
            f"Snapshot not restored: {os.environ.get('AFTERNIC_API_KEY')}"

        results.append("PASS Test 4: clear_ui_override removes DB and restores snapshot")
    except Exception as e:
        results.append(f"FAIL Test 4: {e}")

    # --- Test 5: sync_to_env on synthetic .env temp file ---
    try:
        fd, env_temp_path = tempfile.mkstemp(suffix=".env", prefix="config_store_test_")
        os.close(fd)
        with open(env_temp_path, "wb") as f:
            f.write(b"# This is a comment\r\n")
            f.write(b"\r\n")
            f.write(b"# API Keys section\r\n")
            f.write(b"AFTERNIC_API_KEY=old-value-in-env\r\n")
            f.write(b"SEDO_VERIFY_TXT_VALUE=old-txt-value\r\n")
            f.write(b"RANDOM_KEY=random_value\r\n")

        os.environ["AFTERNIC_API_KEY"] = "updated-afternic-key"
        os.environ["GEMINI_API_KEY"] = "new-gemini-key"

        res = ns.save_ui_config(
            conn,
            {"AFTERNIC_API_KEY": "updated-afternic-key", "GEMINI_API_KEY": "new-gemini-key"},
            sync_to_env=True,
            env_path=env_temp_path,
        )
        assert res["AFTERNIC_API_KEY"] == "ok"
        assert res["GEMINI_API_KEY"] == "ok"

        with open(env_temp_path, "rb") as f:
            content = f.read().decode("utf-8")

        assert "# This is a comment" in content, "Comment not preserved"
        assert "# API Keys section" in content, "Section comment not preserved"
        assert "AFTERNIC_API_KEY=updated-afternic-key" in content, \
            f"Key not updated. Content: {repr(content)}"
        assert "GEMINI_API_KEY=new-gemini-key" in content, \
            f"New key not added. Content: {repr(content)}"
        assert "RANDOM_KEY=random_value" in content, "Unrelated key changed"
        assert "old-txt-value" in content, "Unrelated key overwritten"

        os.unlink(env_temp_path)
        results.append("PASS Test 5: sync_to_env updates existing, adds new, preserves comments")
    except Exception as e:
        results.append(f"FAIL Test 5: {e}")

    # --- Test 6: AI_IMPORT_WHITELIST fully present in _KEY_INDEX ---
    # Schema aliases (e.g. 'apikey_newsdata' -> NEWSDATA_API_KEY) are
    # legitimate members of the import whitelist.
    try:
        _alias_set = {al for fields in ns.CONFIG_SCHEMA.values()
                      for f in fields for al in (f.get("aliases") or ())}
        missing = [k for k in ns.AI_IMPORT_WHITELIST
                   if k not in ns._KEY_INDEX and k not in _alias_set]
        assert not missing, f"Whitelist keys missing from _KEY_INDEX/aliases: {missing}"
        results.append("PASS Test 6: AI_IMPORT_WHITELIST subset of _KEY_INDEX (aliases included)")
    except Exception as e:
        results.append(f"FAIL Test 6: {e}")

    # --- Test 7: empty non-secret value removes key from os.environ ---
    try:
        os.environ["CUSTOM_AI_MODEL"] = "legacy-model-value"
        res = ns.save_ui_config(conn, {"CUSTOM_AI_MODEL": ""}, sync_to_env=False)
        assert res["CUSTOM_AI_MODEL"] == "ok", f"Save failed: {res}"
        assert "CUSTOM_AI_MODEL" not in os.environ, \
            "Empty non-secret value must remove key from os.environ"
        results.append("PASS Test 7: empty non-secret clears os.environ")
    except Exception as e:
        results.append(f"FAIL Test 7: {e}")

    # --- Test 8: save_ui_config accepts a list of {key, value} items ---
    try:
        res = ns.save_ui_config(
            conn, [{"key": "CUSTOM_AI_MODEL", "value": "llama3"}], sync_to_env=False
        )
        assert res["CUSTOM_AI_MODEL"] == "ok", f"List-form save failed: {res}"
        assert os.environ.get("CUSTOM_AI_MODEL") == "llama3", "os.environ not updated from list"
        results.append("PASS Test 8: list-form updates accepted")
    except Exception as e:
        results.append(f"FAIL Test 8: {e}")

    # --- Test 9: is_vps_or_container_env + get_security_posture ---
    try:
        _saved_vps = os.environ.get("CRM_VPS_MODE")
        _saved_sk = os.environ.get("SECRET_KEY")
        try:
            os.environ.pop("CRM_VPS_MODE", None)
            os.environ.pop("SECRET_KEY", None)

            # Forced mode values (1/0)
            os.environ["CRM_VPS_MODE"] = "1"
            assert ns.is_vps_or_container_env() is True, "CRM_VPS_MODE=1 must force VPS"
            os.environ["CRM_VPS_MODE"] = "0"
            assert ns.is_vps_or_container_env() is False, "CRM_VPS_MODE=0 must force local"
            os.environ.pop("CRM_VPS_MODE", None)

            # Heuristic: .env absent -> VPS; .env present -> local
            assert ns.is_vps_or_container_env(env_path="/nonexistent/.env_ne_jamais") is True, \
                "Absent .env must be detected as VPS/container"

            # Posture: secret in DB (inserted above) -> master_key_source="db"
            sp = ns.get_security_posture(conn)
            assert sp["master_key_source"] == "db", f"Expected 'db', got {sp['master_key_source']}"
            assert sp["encryption_scheme"] == "enc:v3"
            assert isinstance(sp["warnings"], list)
            assert sp["default_sync_to_env"] is (not sp["is_vps_mode"])

            # Secret in env -> master_key_source="env" + VPS warning raised
            os.environ["SECRET_KEY"] = "env-secret-for-test"
            os.environ["CRM_VPS_MODE"] = "1"
            sp2 = ns.get_security_posture(conn)
            assert sp2["master_key_source"] == "env", f"Expected 'env', got {sp2['master_key_source']}"
            assert sp2["secret_key_in_env"] is True
            os.environ.pop("SECRET_KEY", None)
            os.environ.pop("CRM_VPS_MODE", None)
            sp3 = ns.get_security_posture(conn)
            assert sp3["master_key_source"] == "db", "Back to db after env pop"
        finally:
            if _saved_vps is not None:
                os.environ["CRM_VPS_MODE"] = _saved_vps
            else:
                os.environ.pop("CRM_VPS_MODE", None)
            if _saved_sk is not None:
                os.environ["SECRET_KEY"] = _saved_sk
            else:
                os.environ.pop("SECRET_KEY", None)
        results.append("PASS Test 9: is_vps_or_container_env + get_security_posture")
    except Exception as e:
        results.append(f"FAIL Test 9: {e}")

    # --- Test 10: save_ui_config sync_to_env=None -> VPS-safe default ---
    try:
        fd2, env_local = tempfile.mkstemp(suffix=".env", prefix="config_store_local_")
        os.close(fd2)
        with open(env_local, "wb") as f:
            f.write(b"SEDO_PARTNER_ID=existing-partner\r\n")
        # VPS path: temporary directory WITHOUT a .env file
        vps_dir = tempfile.mkdtemp(prefix="config_store_vps_")
        vps_env = os.path.join(vps_dir, ".env")

        os.environ["SEDO_PARTNER_ID"] = "partner-xyz-999"

        # A) VPS (no env_path): sync_to_env=None -> DISABLED, no file created
        ns.save_ui_config(conn, {"SEDO_PARTNER_ID": "partner-xyz-999"},
                          sync_to_env=None, env_path=vps_env)
        assert not os.path.exists(vps_env), "VPS: .env must NOT be created on sync"

        # B) Local (env_path present + writable): sync_to_env=None -> ACTIVE
        ns.save_ui_config(conn, {"SEDO_PARTNER_ID": "partner-xyz-999"},
                          sync_to_env=None, env_path=env_local)
        with open(env_local, "rb") as f:
            local_content = f.read().decode("utf-8")
        assert "SEDO_PARTNER_ID=partner-xyz-999" in local_content, \
            f"Local: sync must write key. Content: {local_content!r}"

        # C) CRM_VPS_MODE=1 forced: sync DISABLED even with a writable .env.
        # P0-1 contract: a forced VPS/production context requires the
        # master key from the environment, so this segment provides a
        # test SECRET_KEY and restores both env vars afterwards (the old
        # cleanup only ran on success and leaked CRM_VPS_MODE=1).
        _saved_vps = os.environ.get("CRM_VPS_MODE")
        _saved_sk = os.environ.get("SECRET_KEY")
        try:
            os.environ["CRM_VPS_MODE"] = "1"
            os.environ["SECRET_KEY"] = "0123456789abcdef" * 4
            before = local_content
            os.environ["SEDO_PARTNER_ID"] = "partner-abc-777"
            ns.save_ui_config(conn, {"SEDO_PARTNER_ID": "partner-abc-777"},
                              sync_to_env=None, env_path=env_local)
            with open(env_local, "rb") as f:
                after = f.read().decode("utf-8")
            assert before == after, "CRM_VPS_MODE=1 must disable .env sync"
        finally:
            if _saved_vps is not None:
                os.environ["CRM_VPS_MODE"] = _saved_vps
            else:
                os.environ.pop("CRM_VPS_MODE", None)
            if _saved_sk is not None:
                os.environ["SECRET_KEY"] = _saved_sk
            else:
                os.environ.pop("SECRET_KEY", None)

        os.unlink(env_local)
        import shutil as _shutil
        _shutil.rmtree(vps_dir, ignore_errors=True)
        results.append("PASS Test 10: sync_to_env=None VPS-safe default")
    except Exception as e:
        results.append(f"FAIL Test 10: {e}")

    # --- Summary ---
    print("\n=== CONFIG STORE SELF-TEST RESULTS ===")
    for r in results:
        print(r)
    passed = sum(1 for r in results if r.startswith("PASS"))
    total = len(results)
    print(f"\n{passed}/{total} tests passed")
    print("=== END RESULTS ===\n")

    conn.close()


if __name__ == "__main__":
    run_tests()
