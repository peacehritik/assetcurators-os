#!/usr/bin/env python3
"""
DNRater domain valuation client - external BIN price appraisal API.

Endpoint (read-only GET, documented "Safe to Retry: Yes"):
  GET https://www.dnrater.com/api/v1/appraise?domain=<domain>

Authentication: DNRATER_API_KEY read from the environment on EVERY call
(the config store can push a fresh decrypted value at runtime), sent as
both `Authorization: Bearer <key>` and `X-API-Key: <key>`.

Optional USDC x402 payment flow (on demand only):
  X-Payment-Tx: <transaction hash>
  X-Payment-Network: 'base' | 'solana'

Pricing: 30 coins per lookup. The client performs ZERO network calls for
invalid domains or unsupported TLDs (strict local pre-filter, so no coin
is ever spent on a bad input).

No automatic execution: appraise() is a pure on-demand method. It is
never called at boot, on a cron, or at import time.
"""

import os
import re
from typing import Any, Dict, Optional

import requests

# Default endpoint (overridable per-instance via the constructor for unit
# tests - no undocumented environment lookup).
API_BASE = "https://www.dnrater.com/api/v1"

DEFAULT_TIMEOUT = 35  # seconds
MIN_TIMEOUT = 30      # hard floor required by the API contract

# Valuation coverage: only these TLDs may reach the network.
SUPPORTED_TLDS = frozenset({"com", "ai", "net", "org", "xyz", "io"})

# All 9 official DNRater API error codes documented by the endpoint contract.
OFFICIAL_ERROR_CODES = frozenset({
    "INVALID_DOMAIN_NAME",
    "UNAUTHENTICATED",
    "X402_PAYMENT_REQUIRED",
    "X402_VERIFICATION_FAILED",
    "INSUFFICIENT_COINS",
    "SUBSCRIPTION_EXPIRED",
    "VALUATION_NOT_FOUND",
    "UNSUPPORTED_TLD",
    "SLOW_DOWN",
})

_MACHINE_CODE_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# Strict syntactic validation (RFC 1035-ish): at least 2 labels, each label
# 1-63 chars of [a-z0-9-], no leading/trailing hyphen; total length <= 253.
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL}){{1,}}$")
_MAX_DOMAIN_LEN = 253


def _normalize_domain(raw: Any) -> str:
    """Lowercase, strip whitespace, drop scheme/path/query and a leading www."""
    d = str(raw or "").strip().lower()
    if d.startswith(("http://", "https://")):
        d = d.split("://", 1)[1]
    d = d.split("/", 1)[0].split("?", 1)[0]
    if d.startswith("www."):
        d = d[4:]
    return d


def is_tld_supported(domain: Any) -> bool:
    """True when the domain passes the strict syntax check AND its TLD is
    one of SUPPORTED_TLDS (no network involved)."""
    d = _normalize_domain(domain)
    if not d or len(d) > _MAX_DOMAIN_LEN or not _DOMAIN_RE.match(d):
        return False
    return d.rsplit(".", 1)[-1] in SUPPORTED_TLDS


def _to_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class DNRaterClient:
    """On-demand DNRater valuation client (never executed automatically)."""

    API_BASE = API_BASE
    DEFAULT_TIMEOUT = DEFAULT_TIMEOUT
    MIN_TIMEOUT = MIN_TIMEOUT

    def __init__(self, api_base: Optional[str] = None, timeout: Optional[int] = None):
        self._base_override = (api_base or "").strip()
        self._timeout_override = timeout

    # ------------------------------------------------------------------
    # Configuration (dynamic reads, resolved on every call)
    # ------------------------------------------------------------------
    @property
    def api_base(self) -> str:
        return (self._base_override or self.API_BASE).rstrip("/")

    @property
    def api_key(self) -> str:
        return (os.environ.get("DNRATER_API_KEY", "") or "").strip()

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _timeout(self) -> int:
        t = self._timeout_override if self._timeout_override is not None else self.DEFAULT_TIMEOUT
        try:
            return max(int(t), self.MIN_TIMEOUT)
        except (TypeError, ValueError):
            return self.DEFAULT_TIMEOUT

    def _headers(self, payment_tx: Any, payment_network: Any) -> Dict[str, str]:
        key = self.api_key
        headers = {
            "Authorization": f"Bearer {key}",
            "X-API-Key": key,
            "Accept": "application/json",
            "User-Agent": "DomainPortfolioCRM-DNRater/1.0",
        }
        if payment_tx:
            headers["X-Payment-Tx"] = str(payment_tx).strip()
        if payment_network:
            headers["X-Payment-Network"] = str(payment_network).strip().lower()
        return headers

    # ------------------------------------------------------------------
    # Main entry point (pure on-demand)
    # ------------------------------------------------------------------
    def appraise(self, domain: Any, payment_tx: Any = None,
                 payment_network: Any = None, timeout: Any = None) -> Dict[str, Any]:
        """GET /appraise for one domain (30 coins when the network is reached).

        Returns a flat dict:
          success=True  -> status_code 200, recommended_bin (float) plus the
                           payment / daily counters present in the payload.
          success=False -> status_code, error_code, error (and, for the 402
                           payment-required case, the parsed x402 challenge).

        Zero network calls for invalid syntax, unsupported TLDs, a bad
        payment_network, the test-mode guard, or a missing API key.
        Retries exactly once - and only for ConnectionError/Timeout (the
        read-only GET is documented "Safe to Retry: Yes"); 4xx is never
        retried.
        """
        clean = _normalize_domain(domain)
        if not clean or len(clean) > _MAX_DOMAIN_LEN or not _DOMAIN_RE.match(clean):
            return {
                "success": False, "status_code": 422, "error_code": "UNSUPPORTED_TLD",
                "error": f"Invalid domain syntax: {str(domain)[:120]!r}",
                "domain": clean or None,
            }
        tld = clean.rsplit(".", 1)[-1]
        if tld not in SUPPORTED_TLDS:
            return {
                "success": False, "status_code": 422, "error_code": "UNSUPPORTED_TLD",
                "error": f"TLD '.{tld}' not supported (supported: "
                         + ", ".join(sorted(SUPPORTED_TLDS)) + ")",
                "domain": clean,
            }
        if payment_network is not None and str(payment_network).strip().lower() not in ("base", "solana"):
            return {
                "success": False, "status_code": 422, "error_code": "INVALID_PARAMS",
                "error": "payment_network must be 'base' or 'solana'",
                "domain": clean,
            }
        # Fail-closed test guard (same pattern as the mail connectors):
        # no real network call while the test suite runs.
        if os.environ.get("CRM_TEST_MODE") == "1":
            return {
                "success": False, "status_code": 0, "error_code": "TEST_MODE_BLOCKED",
                "error": "DNRater network call blocked in test mode (CRM_TEST_MODE=1).",
                "domain": clean,
            }
        if not self.is_configured():
            return {
                "success": False, "status_code": 401, "error_code": "UNAUTHENTICATED",
                "error": "DNRATER_API_KEY missing (Settings or .env).",
                "domain": clean,
            }

        try:
            eff_timeout = max(int(timeout if timeout is not None else self._timeout()),
                              self.MIN_TIMEOUT)
        except (TypeError, ValueError):
            eff_timeout = self._timeout()

        url = f"{self.api_base}/appraise"
        params = {"domain": clean}
        headers = self._headers(payment_tx, payment_network)

        last_exc = None
        for attempt in (1, 2):
            try:
                fr = requests.get(url, params=params, headers=headers, timeout=eff_timeout)
                return self._map_response(fr, clean)
            except (requests.ConnectionError, requests.Timeout,
                    ConnectionError) as exc:
                # Read-only GET documented "Safe to Retry: Yes": one retry.
                last_exc = exc
                if attempt == 2:
                    break
            except requests.RequestException as exc:
                # Malformed URL / TLS setup / redirects: a retry cannot help.
                return {
                    "success": False, "status_code": 502, "error_code": "NETWORK_ERROR",
                    "error": f"Network error: {str(exc)[:160]}",
                    "domain": clean,
                }
        return {
            "success": False, "status_code": 502, "error_code": "NETWORK_ERROR",
            "error": f"Network error after 1 retry: {str(last_exc)[:160]}",
            "domain": clean,
        }

    # ------------------------------------------------------------------
    # Response mapping (every documented HTTP code handled explicitly)
    # ------------------------------------------------------------------
    @staticmethod
    def _json_body(fr) -> Dict[str, Any]:
        try:
            data = fr.json()
        except (ValueError, AttributeError):
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _body_error_code(data: Dict[str, Any]) -> Optional[str]:
        for k in ("error_code", "errorCode", "code"):
            v = data.get(k)
            if isinstance(v, str):
                s = v.strip()
                if s and _MACHINE_CODE_RE.match(s):
                    return s.upper().replace("-", "_")
        v = data.get("error")
        if isinstance(v, str):
            s = v.strip()
            if s and _MACHINE_CODE_RE.match(s):
                return s.upper().replace("-", "_")
        return None

    @classmethod
    def _resolve_error_code(cls, status_code: int, data: Dict[str, Any], message: str = "") -> str:
        base_code = {
            400: "INVALID_DOMAIN_NAME",
            401: "UNAUTHENTICATED",
            403: "SUBSCRIPTION_EXPIRED",
            404: "VALUATION_NOT_FOUND",
            422: "UNSUPPORTED_TLD",
            429: "SLOW_DOWN",
        }.get(status_code, f"HTTP_{status_code}")
        body_code = cls._body_error_code(data)
        if status_code == 402:
            if body_code in ("X402_VERIFICATION_FAILED", "X402_PAYMENT_REQUIRED", "INSUFFICIENT_COINS"):
                return body_code
            msg_low = (message or "").lower()
            if any(tok in msg_low for tok in ("verification", "verify", "invalid transaction", "tx failed", "x402 verification")):
                return "X402_VERIFICATION_FAILED"
            if isinstance(data.get("x402"), dict) or "x402" in msg_low:
                return "X402_PAYMENT_REQUIRED"
            return "INSUFFICIENT_COINS"
        if body_code and (body_code in OFFICIAL_ERROR_CODES or base_code.startswith("HTTP_")):
            return body_code
        return base_code

    @staticmethod
    def _extract_recommended_bin(data: Dict[str, Any]):
        """Returns (bin_float_or_None, currency_code_or_None) from a 200 body.
        Handles the documented plain-number shape (recommendedBin: 2995.0)
        AND the live API shape (recommendedBin: {"currencyCode": "USD",
        "value": 591}) with the top-level Result as numeric fallback."""
        rb = data.get("recommendedBin")
        if isinstance(rb, dict):
            value = _to_float(rb.get("value"))
            currency = rb.get("currencyCode")
            if isinstance(currency, str):
                currency = currency.strip().upper() or None
            else:
                currency = None
            if value is not None:
                return value, currency
        value = _to_float(rb)
        if value is not None:
            return value, None
        return _to_float(data.get("Result")), None

    def _map_response(self, fr, clean: str) -> Dict[str, Any]:
        data = self._json_body(fr)

        if fr.status_code == 200:
            recommended_bin, currency = self._extract_recommended_bin(data)
            if recommended_bin is None:
                return {
                    "success": False, "status_code": 200, "error_code": "BAD_RESPONSE",
                    "error": "200 response without a usable recommendedBin value.",
                    "domain": clean,
                }
            if currency and currency != "USD":
                return {
                    "success": False, "status_code": 200, "error_code": "BAD_CURRENCY",
                    "error": "200 response valued in %s - the portfolio stores USD only."
                             % currency,
                    "domain": clean,
                }
            daily_used = _to_int(data.get("dailyUsed"))
            if daily_used is None:
                daily_used = _to_int(data.get("dailyUsage"))
            daily_limit = _to_int(data.get("dailyLimit"))
            if daily_limit is None:
                daily_limit = _to_int(data.get("maxDailyUsage"))
            daily_remaining = _to_int(data.get("dailyRemaining"))
            if daily_remaining is None and daily_used is not None \
                    and daily_limit is not None:
                daily_remaining = max(daily_limit - daily_used, 0)
            return {
                "success": True,
                "status_code": 200,
                "domain": clean,
                "recommended_bin": recommended_bin,
                "paid_usd": _to_float(data.get("paidUsd")),
                "network": data.get("network"),
                "transaction": data.get("transaction"),
                "daily_used": daily_used,
                "daily_limit": daily_limit,
                "daily_remaining": daily_remaining,
                "coins_remaining": _to_int(data.get("coinsRemaining")),
            }

        message = None
        for k in ("message", "detail", "error"):
            v = data.get(k)
            if isinstance(v, str) and v.strip():
                message = v.strip()
                break
        if not message:
            message = (fr.text or "")[:200] or f"HTTP {fr.status_code}"

        code = self._resolve_error_code(fr.status_code, data, message)

        res: Dict[str, Any] = {
            "success": False,
            "status_code": fr.status_code,
            "error_code": code,
            "error": message,
            "domain": clean,
        }
        if fr.status_code == 402 and isinstance(data.get("x402"), dict):
            x402 = data["x402"]
            amt = x402.get("amountUsd") if x402.get("amountUsd") is not None else x402.get("amount_usd")
            nets = x402.get("acceptedNetworks") if x402.get("acceptedNetworks") is not None else x402.get("accepted_networks")
            wallet = x402.get("recipientWallet") if x402.get("recipientWallet") is not None else x402.get("recipient_wallet")
            res["x402"] = {
                "amount_usd": _to_float(amt),
                "accepted_networks": nets or [],
                "recipient_wallet": wallet,
            }
        return res
