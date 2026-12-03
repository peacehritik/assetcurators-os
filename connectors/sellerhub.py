#!/usr/bin/env python3
"""
Spaceship SellerHub API client (marketplace Atom/Spaceship).

Docs: https://docs.spaceship.dev  (tag "SellerHub", OpenAPI 1.0.0)
  - Base URL: https://spaceship.dev/api  (paths /v1/sellerhub/...)
  - Auth     : headers `X-Api-Key` + `X-Api-Secret` - SAME keys as the Spaceship registrar
               (SPACESHIP_API_KEY / SPACESHIP_API_SECRET in .env).
               The key must have the `sellerhub:read` / `sellerhub:write` scopes.
  - Rate     : 300 req / 300 s per operation (backoff on 429 via Retry-After)
  - Price    : {"amount": "10.99", "currency": "USD"} object -> float USD here
  - Status   : failed | verifying | onSale | onSaleStopped | saleProcessing |
               privateSale | leaseActive | sold
  - Sales    : GET /v1/sellerhub/domains/reports/sold (cursor pagination,
               saleDateTimeFrom/To filters) -> salePrice + payout + source

Overridable base via SELLERHUB_API_BASE (sandbox tests with a mock server).
"""

import os
import time
from datetime import datetime, timedelta, timezone

import requests

SELLERHUB_API_BASE = os.environ.get("SELLERHUB_API_BASE", "https://spaceship.dev/api")
USER_AGENT = "DomainPortfolioCRM/1.0"


def sh_price(obj):
    """{"amount": "10.99", "currency": "USD"} -> float USD (None-safe)."""
    if not obj:
        return None
    try:
        return round(float(obj.get("amount")), 2)
    except (TypeError, ValueError, AttributeError):
        return None


def _to_money(dollars):
    """float USD -> {"amount": "10.99", "currency": "USD"} (doc format)."""
    return {"amount": f"{float(dollars):.2f}", "currency": "USD"}


def normalize_sellerhub_listing(item):
    """SellerHub listing object -> normalized dict (canonical unicode name, price in USD)."""
    name = (item.get("unicodeName") or item.get("name") or "").strip().lower()
    return {
        "domain_name": name,
        "display_name": item.get("displayName"),
        "description": item.get("description"),
        "status": (item.get("status") or "").lower(),
        "bin_price": sh_price(item.get("binPrice")),
        "bin_price_enabled": bool(item.get("binPriceEnabled", False)),
        "min_price": sh_price(item.get("minPrice")),
        "min_price_enabled": bool(item.get("minPriceEnabled", False)),
        "raw": item,
    }


def normalize_sellerhub_sale(item):
    """Sales report row -> normalized dict.

    The dedup key is `sale_key` (domain + sale timestamp):
    the report returns no explicit transaction ID."""
    name = (item.get("unicodeName") or item.get("name") or "").strip().lower()
    sold_at = str(item.get("saleDateTime") or "")[:10]
    return {
        "domain_name": name,
        "sale_key": f"{name}|{sold_at}",
        "sale_price": sh_price(item.get("salePrice")),
        "payout": sh_price(item.get("payout")),
        "source": item.get("source"),
        "sold_at": sold_at,
        "raw": item,
    }


class SellerhubClient:
    """HTTP client for the Spaceship SellerHub API (read phase 1, writes phase 2)."""

    SELLERHUB_STATUSES = ("failed", "verifying", "onSale", "onSaleStopped",
                          "saleProcessing", "privateSale", "leaseActive", "sold")

    def __init__(self, api_key=None, api_secret=None):
        self._key_override = api_key
        self._secret_override = api_secret

    @property
    def api_key(self):
        # Same keys as the Spaceship registrar adapter
        return self._key_override or os.environ.get("SPACESHIP_API_KEY", "").strip()

    @property
    def api_secret(self):
        return self._secret_override or os.environ.get("SPACESHIP_API_SECRET", "").strip()

    @property
    def api_base(self):
        # Dynamic base URL (hot override for sandbox tests). The module-level
        # constant SELLERHUB_API_BASE is kept for backward compatibility.
        return (os.environ.get("SELLERHUB_API_BASE") or "https://spaceship.dev/api").strip().rstrip("/")

    def is_configured(self):
        return bool(self.api_key and self.api_secret)

    # ---------------- HTTP wrapper ----------------

    def _headers(self, json_body=False):
        h = {
            "X-Api-Key": self.api_key,
            "X-Api-Secret": self.api_secret,
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def _request(self, method, path, params=None, body=None, timeout=30):
        url = f"{self.api_base}{path}"
        last_err = None
        for attempt in range(3):
            try:
                r = requests.request(method, url, params=params, json=body,
                                     headers=self._headers(body is not None), timeout=timeout)
            except requests.exceptions.RequestException as e:
                # Transient network failure (DNS/TCP/timeout): backoff + retry, raise after the 3rd attempt
                last_err = str(e)
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise RuntimeError(f"SellerHub: request impossible after 3 attempts ({e})") from e
            if r.status_code == 429 and attempt < 2:
                try:
                    wait = int(r.headers.get("Retry-After") or "5")
                except ValueError:
                    wait = 5
                time.sleep(min(wait, 30))
                last_err = "429 RATE_LIMIT"
                continue
            if r.status_code >= 400:
                try:
                    err = r.json()
                    msg = err.get("detail") or err.get("message") or str(err)
                    code = err.get("code") or ""
                except Exception:
                    msg, code = (r.text or "")[:300], f"HTTP_{r.status_code}"
                raise RuntimeError(f"SellerHub {r.status_code} [{code}]: {msg}")
            if r.status_code == 204:
                return None
            try:
                return r.json()
            except ValueError:
                return None

    # ---------------- Status ----------------

    def check_api_status(self):
        """GET /v1/sellerhub/domains?take=1: validates the keys/scopes and counts the listings."""
        if not self.is_configured():
            return {"status": "not_configured",
                    "message": "SPACESHIP_API_KEY / SPACESHIP_API_SECRET missing in .env"}
        try:
            data = self._request("GET", "/v1/sellerhub/domains", params={"take": 1, "skip": 0}, timeout=20)
            total = (data or {}).get("total")
            return {"status": "ok", "message": "SellerHub API connected",
                    "detail": f"{total} domain(s) in SellerHub"}
        except RuntimeError as e:
            msg = str(e)
            if "401" in msg:
                return {"status": "invalid_key", "message": "Invalid Spaceship API key (401)", "detail": msg[:160]}
            if "403" in msg:
                return {"status": "forbidden",
                        "message": "Missing scope (403) - key requires sellerhub:read",
                        "detail": msg[:160]}
            return {"status": "error", "message": msg[:160]}
        except Exception as e:
            return {"status": "unreachable", "message": str(e)[:160]}

    # ---------------- Read: listings ----------------

    def list_all_listings(self, status=None):
        """GET /v1/sellerhub/domains paged (take=100/skip) -> list of normalized listings."""
        out, skip = [], 0
        while True:
            params = {"take": 100, "skip": skip}
            if status:
                params["status"] = status
            data = self._request("GET", "/v1/sellerhub/domains", params=params)
            items = (data or {}).get("items") or []
            out.extend(normalize_sellerhub_listing(i) for i in items)
            skip += len(items)
            total = (data or {}).get("total")
            if not items or (total is not None and skip >= int(total)):
                break
        return out

    def get_listing(self, name):
        """GET /v1/sellerhub/domains/{domain} -> normalized listing (RuntimeError 404 if absent)."""
        item = self._request("GET", f"/v1/sellerhub/domains/{str(name).strip().lower()}")
        if isinstance(item, dict) and (item.get("name") or item.get("unicodeName")):
            return normalize_sellerhub_listing(item)
        return item

    # ---------------- Read: sales ----------------

    def list_sold(self, days_back=365):
        """GET /v1/sellerhub/domains/reports/sold (cursor) over the last `days_back` days.

        Returns the RAW API items (normalized afterwards by _process_sellerhub_sales,
        same pattern as Afternic get_sales -> normalize_afternic_sale)."""
        out, cursor = [], None
        start = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%dT00:00:00.000Z")
        while True:
            params = {"take": 100, "saleDateTimeFrom": start}
            if cursor:
                params["cursor"] = cursor
            data = self._request("GET", "/v1/sellerhub/domains/reports/sold", params=params)
            data = data or {}
            out.extend(data.get("items") or [])
            cursor = data.get("cursor")
            if not cursor:
                break
        return out

    # ---------------- Read: ownership verification (TXT DNS) ----------------

    def get_verification_records(self, name):
        """GET /v1/sellerhub/verification-records -> DNS records to set to prove
        ownership (domains not registered with Spaceship). Returns (txt_records, raw)
        where txt_records = best-effort list of (host, value) extracted from the payload."""
        data = self._request("GET", "/v1/sellerhub/verification-records",
                             params={"domainName": str(name).strip().lower()})
        raw = data if isinstance(data, dict) else ({"items": data} if data else {})
        txt = []
        items = raw.get("items") or raw.get("records") or []
        if not isinstance(items, list):
            items = []
        for r in items:
            if not isinstance(r, dict):
                continue
            rtype = (r.get("type") or r.get("recordType") or "").upper()
            host = r.get("host") or r.get("name") or ""
            value = r.get("value") or r.get("data") or r.get("content") or ""
            if rtype == "TXT" and (host or value):
                txt.append((host, value))
        return txt, raw

    # ---------------- Writes (phase 2 - user triggered) ----------------

    def create_listing(self, name, bin_price=None, min_price=None,
                       description=None, display_name=None,
                       bin_price_enabled=True, min_price_enabled=False):
        """POST /v1/sellerhub/domains -> 201. 409 if already listed -> RuntimeError."""
        body = {"name": str(name).strip().lower(),
                "binPriceEnabled": bool(bin_price_enabled)}
        if bin_price is not None:
            body["binPrice"] = _to_money(bin_price)
        if min_price is not None:
            body["minPriceEnabled"] = bool(min_price_enabled)
            body["minPrice"] = _to_money(min_price)
        if description:
            body["description"] = str(description)[:5000]
        if display_name:
            body["displayName"] = str(display_name)[:255]
        return self._request("POST", "/v1/sellerhub/domains", body=body)

    def update_listing(self, name, bin_price=None, min_price=None,
                       description=None, display_name=None,
                       bin_price_enabled=None, min_price_enabled=None):
        """PATCH /v1/sellerhub/domains/{domain} -> 200. None fields omitted (unchanged).

        Validated workaround: the PATCH only sends prices/description - the *_enabled
        flags are NEVER included in the PATCH payload (422 observed); they are only set
        at creation time. The *_enabled params are kept for signature compatibility
        but deliberately not sent."""
        body = {}
        if bin_price is not None:
            body["binPrice"] = _to_money(bin_price)
        if min_price is not None:
            body["minPrice"] = _to_money(min_price)
        if description is not None:
            body["description"] = str(description)[:5000]
        if display_name is not None:
            body["displayName"] = str(display_name)[:255]
        if not body:
            raise ValueError("no field to update")
        return self._request("PATCH", f"/v1/sellerhub/domains/{str(name).strip().lower()}", body=body)

    def delete_listing(self, name):
        """DELETE /v1/sellerhub/domains/{domain} -> 200. 404 if absent."""
        return self._request("DELETE", f"/v1/sellerhub/domains/{str(name).strip().lower()}")

    def create_checkout_link(self, name, base_price=None, fee_share_seller=100, fee_share_buyer=0):
        """POST /v1/sellerhub/checkout-links -> {url, validTill} (shareable Buy Now link)."""
        body = {"type": "buyNow", "domainName": str(name).strip().lower(),
                "feePercentageShare": {"seller": int(fee_share_seller), "buyer": int(fee_share_buyer)}}
        if base_price is not None:
            body["basePrice"] = _to_money(base_price)
        return self._request("POST", "/v1/sellerhub/checkout-links", body=body)
