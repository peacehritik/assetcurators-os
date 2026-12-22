#!/usr/bin/env python3
"""
Atom Marketplace Seller API client.

Docs: https://www.atom.com/api-docs/
  - Base URL: https://www.atom.com/api/marketplace (overridable via ATOM_API_BASE)
  - Auth     : QUERY params `api_token` + `user_id` required on every call
               (confirmed official auth for Marketplace Seller API; Bearer is for /api/registrar/v1)
  - Capabilities: Portfolio CRUD (standard / premium / geo), DNS verification, Sales,
               Promotional discounts (/add-discount), Categories (/categories,
               /primary-categories, /assign-primary-category) and Descriptions.
"""

import os
import re
import time
import html as html_lib
from datetime import datetime

import requests

USER_AGENT = "DomainPortfolioCRM/1.0"


def _sanitize_error_text(text):
    """Masks sensitive query-param secrets in exception/error strings."""
    if text is None:
        return ""
    t = text if isinstance(text, str) else str(text)
    if not t:
        return t
    t = re.sub(r'(?i)\bapi_token=[^&\s"\']+', 'api_token=***', t)
    t = re.sub(r'(?i)\buser_id=[^&\s"\']+', 'user_id=***', t)
    t = re.sub(r'(?i)\bapikey=[^&\s"\']+', 'apikey=***', t)
    t = re.sub(r'(?i)\bapi_key=[^&\s"\']+', 'api_key=***', t)
    t = re.sub(r'(?i)\bsignkey=[^&\s"\']+', 'signkey=***', t)
    t = re.sub(r'(?i)\bpassword=[^&\s"\']+', 'password=***', t)
    t = re.sub(r'(?i)\bsecret=[^&\s"\']+', 'secret=***', t)
    t = re.sub(r'(?i)(?<![A-Za-z0-9_])token=[^&\s"\']+', 'token=***', t)
    t = re.sub(r'(?i)(?<![A-Za-z0-9_])key=[^&\s"\']+', 'key=***', t)
    return t


_ATOM_ERR_KEYWORDS = (
    "wrong domain", "not found", "invalid", "does not exist",
    "cannot", "can't", "unable", "failed", "fail", "error",
    "rejected", "not eligible", "not supported", "not allowed",
    "already", "exist", "permission", "unauthorized", "forbidden",
    "minimum", "notice", "limit", "required", "missing",
    "must be", "too low", "too high", "blocked", "denied", "500",
    "credit", "credits", "coin", "coins", "insufficient", "balance",
)
_ATOM_OK_KEYWORDS = (
    "added", "updated", "success", "submitted", "removed",
    "deleted", "verified", "applied", "assigned", "listed",
    "created", "saved", "ok",
)


_ATOM_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ATOM_BR_TAG_RE = re.compile(r"(?i)<\s*br\s*/?\s*>")
_ATOM_WS_RE = re.compile(r"\s+")


def _clean_atom_error_text(text):
    """Strips HTML tags (e.g. '<br/>', '<p>') and normalizes whitespace for UI-safe errors."""
    if text is None:
        return ""
    t = str(text)
    t = _ATOM_BR_TAG_RE.sub(" ", t)
    t = _ATOM_HTML_TAG_RE.sub(" ", t)
    t = html_lib.unescape(t)
    return _ATOM_WS_RE.sub(" ", t).strip()


def extract_atom_payload_error(data):
    """Returns non-empty error string if an HTTP 200 Atom JSON payload signals an error.

    HTML tags ('<br/>', '<br>', '<p>', ...) are stripped and whitespace is normalized
    so the UI never renders raw HTML markup.
    """
    if not isinstance(data, dict):
        return ""
    err = data.get("error")
    if err:
        if isinstance(err, bool):
            return _clean_atom_error_text(data.get("message") or data.get("msg") or "Atom API error")
        return _clean_atom_error_text(err)
    errs = data.get("errors")
    if errs:
        return _clean_atom_error_text(errs)
    if data.get("success") is False:
        return _clean_atom_error_text(data.get("message") or data.get("msg") or "Atom request unsuccessful")
    status_raw = data.get("status")
    status_low = str(status_raw or "").strip().lower()
    if status_low in ("error", "fail", "failed", "false", "rejected", "denied"):
        return _clean_atom_error_text(data.get("message") or data.get("msg") or f"Atom status={status_raw}")
    msg = _clean_atom_error_text(data.get("message") or data.get("msg") or "")
    has_listing = bool(
        data.get("id") or data.get("domain_name") or data.get("domains")
        or data.get("sales") or data.get("categories") or data.get("data")
    )
    is_explicit_ok = (data.get("success") is True) or (
        status_low in ("ok", "success", "approved", "active", "pending", "submitted", "seller approved")
    )
    if msg and not has_listing and not is_explicit_ok:
        low = msg.lower()
        if any(kw in low for kw in _ATOM_ERR_KEYWORDS):
            return msg
        if set(data.keys()) <= {"message", "msg", "code", "status_code"}:
            if not any(kw in low for kw in _ATOM_OK_KEYWORDS):
                return msg
    return ""


def parse_atom_date(s):
    """'Oct 04, 2018 12:05:40' -> '2018-10-04' (None-safe)."""
    if not s:
        return ""
    for fmt in ("%b %d, %Y %H:%M:%S", "%b %d, %Y", "%B %d, %Y %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(s).strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return str(s).strip()[:10]


def to_float(v):
    """Atom price (number) -> float USD (None-safe)."""
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def _price_str(price):
    """Price -> string for query param (integer if integer, else 2 decimals)."""
    f = float(price)
    return str(int(f)) if f == int(f) else f"{f:.2f}"


def normalize_atom_listing(d):
    return {
        "id": d.get("id"),
        "domain_name": (d.get("domain_name") or "").lower(),
        "status": (d.get("status") or ""),
        "full_price": to_float(d.get("full_price")),
        "selling_price": to_float(d.get("selling_price")),
        "category": d.get("primary_category") or "",
        "listing_type": (d.get("listing_type") or "").lower(),
        "description": d.get("description") or "",
        "views": int(d.get("views") or d.get("total_views") or 0),
        "shortlists": int(d.get("shortlists") or d.get("favorites") or 0),
        "raw": d,
    }


def normalize_atom_sale(s):
    name = (s.get("Domain Name") or s.get("domain_name") or s.get("domain") or "").lower()
    sold_at = parse_atom_date(s.get("sale_date"))
    return {
        "sale_key": name + "|" + sold_at,
        "domain_name": name,
        "sale_type": (s.get("sales_type") or ""),
        "price": to_float(s.get("sale_amount")) or 0,
        "net": to_float(s.get("sale_amount_net")),
        "sold_at": sold_at,
        "terms": s.get("sale_terms") or "",
        "transfer_status": s.get("transfer_status") or "",
        "raw": s,
    }


class AtomClient:
    """Full HTTP client for the Atom Seller API."""

    LISTING_TYPES = ("standard", "premium", "geo")

    def __init__(self, api_token=None, user_id=None):
        self._token_override = api_token
        self._user_override = user_id

    @property
    def api_base(self):
        return (os.environ.get("ATOM_API_BASE") or "https://www.atom.com/api/marketplace").strip().rstrip("/")

    @property
    def api_token(self):
        return (self._token_override or os.environ.get("ATOM_API_KEY") or "").strip()

    @property
    def user_id(self):
        return (self._user_override or os.environ.get("ATOM_USER_ID") or "").strip()

    def is_configured(self):
        return bool(self.api_token and str(self.user_id).strip())

    # ---------------- HTTP wrapper ----------------

    def _params(self, extra=None):
        p = {"api_token": self.api_token, "user_id": str(self.user_id).strip()}
        if extra:
            p.update({k: v for k, v in extra.items() if v is not None})
        return p

    def _request(self, path, params=None, timeout=30, method="GET", mutating=False, query_params=None):
        url = f"{self.api_base}{path}"
        last_err = None
        m = str(method or "GET").strip().upper()
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if mutating:
            headers["Cache-Control"] = "no-store"
        max_attempts = 1 if mutating else 3
        for attempt in range(max_attempts):
            try:
                if m == "POST":
                    if query_params is not None:
                        r = requests.post(
                            url, params=self._params(query_params),
                            headers=headers,
                            timeout=timeout
                        )
                    else:
                        form_data = {k: v for k, v in (params or {}).items() if v is not None}
                        r = requests.post(
                            url, params=self._params(), data=form_data,
                            headers=headers,
                            timeout=timeout
                        )
                else:
                    r = requests.get(
                        url, params=self._params(params),
                        headers=headers,
                        timeout=timeout
                    )
            except requests.exceptions.RequestException as e:
                safe_err = _sanitize_error_text(e)
                last_err = safe_err
                if mutating:
                    raise RuntimeError(
                        f"Atom: mutating request failed (no blind retry): {safe_err}"
                    ) from None
                if attempt < max_attempts - 1:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise RuntimeError(f"Atom: request impossible after 3 attempts ({safe_err})") from None
            if r.status_code == 429 and not mutating and attempt < max_attempts - 1:
                try:
                    wait = int(r.headers.get("Retry-After") or "5")
                except ValueError:
                    wait = 5
                time.sleep(min(wait, 30))
                last_err = "429 RATE_LIMITED"
                continue
            if r.status_code >= 400:
                try:
                    err = r.json()
                    msg = err.get("message") or err.get("error") or (r.text or "")[:300]
                except Exception:
                    msg = (r.text or "")[:300]
                raise RuntimeError(f"Atom {r.status_code}: {_sanitize_error_text(msg)}")
            try:
                parsed = r.json()
            except ValueError:
                raw_txt = _sanitize_error_text((r.text or "")[:500])
                if mutating:
                    raise RuntimeError(f"Atom API non-JSON response: {raw_txt[:200]}") from None
                return {"raw": raw_txt}
            err_msg = extract_atom_payload_error(parsed)
            if err_msg:
                raise RuntimeError(f"Atom API error: {_sanitize_error_text(err_msg)}")
            if mutating and isinstance(parsed, dict) and not parsed:
                raise RuntimeError("Atom API error: empty response")
            return parsed
        raise RuntimeError(f"Atom: {_sanitize_error_text(last_err)} (rate limit persisting)")

    # ---------------- Status ----------------

    def check_api_status(self):
        """GET /domains?limit=1: validates api_token + user_id."""
        if not self.api_token:
            return {"status": "not_configured", "message": "ATOM_API_KEY missing in .env"}
        if not str(self.user_id).strip():
            return {"status": "not_configured", "message": "ATOM_USER_ID missing in .env"}
        try:
            data = self._request("/domains", params={"limit": 1}, timeout=20)
            n = len(data) if isinstance(data, list) else 0
            return {
                "status": "ok",
                "message": "Atom API connected",
                "detail": f"Atom portfolio reachable ({n} listing(s) on page 1)"
            }
        except RuntimeError as e:
            msg = str(e)
            if "401" in msg or "403" in msg or "invalid" in msg.lower():
                return {"status": "invalid_key", "message": "Atom key or user_id invalid", "detail": msg[:160]}
            return {"status": "error", "message": msg[:160]}
        except Exception as e:
            return {"status": "unreachable", "message": str(e)[:160]}

    # ---------------- Read: listings & analytics ----------------

    def list_all_domains(self):
        """GET /domains paged -> raw list of listings."""
        out, page = [], 1
        while True:
            data = self._request("/domains", params={"page": page, "limit": 50})
            items = data if isinstance(data, list) else (data.get("domains") or data.get("data") or [])
            out.extend(items)
            if len(items) < 50:
                break
            page += 1
            if page > 100:
                break
        return out

    def get_domain_details(self, name):
        data = self._request("/domain-details", params={"domain_name": str(name).strip().lower()})
        return data if isinstance(data, dict) else {}

    def get_domain_analytics(self, name):
        """Returns Atom engagement indicators via GET /domain-analytics (fallback /domain-details)."""
        clean = str(name).strip().lower()
        details = None
        try:
            data = self._request("/domain-analytics", params={"domain_name": clean})
            if isinstance(data, dict) and data and not data.get("error"):
                details = data
        except Exception:
            details = None
        if not details:
            try:
                details = self.get_domain_details(clean)
            except Exception:
                details = None
        return normalize_atom_listing(details) if details else {"domain_name": clean}

    def verify_dns(self, name):
        """GET /verify-dns: requests the DNS verification on the Atom side."""
        return self._request("/verify-dns", params={"domain_name": str(name).strip().lower()})

    def list_categories(self):
        """GET /categories: list of categories available on Atom."""
        data = self._request("/categories")
        return data if isinstance(data, list) else (data.get("categories") or data.get("data") or [])

    def list_primary_categories(self):
        """GET /primary-categories: list of Atom primary categories."""
        data = self._request("/primary-categories")
        return data if isinstance(data, list) else (data.get("categories") or data.get("data") or [])

    # ---------------- Read: sales ----------------

    def get_sales(self):
        """GET /all-sales paged -> full sales history."""
        out, page = [], 1
        while True:
            data = self._request("/all-sales", params={"page": page, "limit": 50})
            items = data if isinstance(data, list) else (data.get("sales") or data.get("data") or [])
            out.extend(items)
            if len(items) < 50:
                break
            page += 1
            if page > 100:
                break
        return out

    # ---------------- Writes: listings, discounts, categories & descriptions ----------------

    def add_domain(self, name, price, domain_type="standard", description=None, category=None):
        """GET /add-domain -> adds a domain on Atom (official OpenAPI query params only)."""
        if domain_type not in self.LISTING_TYPES:
            raise ValueError(f"invalid domain_type: {domain_type} (standard | premium | geo)")
        params = {
            "domain_name": str(name).strip().lower(),
            "price": _price_str(price),
            "domain_type": domain_type,
        }
        return self._request("/add-domain", params=params, mutating=True)

    def update_selling_price(self, name, price):
        """GET /update-selling-price -> updates the selling price on Atom."""
        return self._request("/update-selling-price", params={
            "domain_name": str(name).strip().lower(),
            "selling_price": _price_str(price),
        }, mutating=True)

    def add_discount(self, name, discount_percentage=None, discounted_price=None):
        """GET /add-discount -> applies a promotional discount on an Atom domain."""
        clean = str(name).strip().lower()
        params = {"domain_name": clean}
        if discounted_price is not None and float(discounted_price) > 0:
            params["discounted_price"] = _price_str(discounted_price)
        elif discount_percentage is not None:
            pct = max(0, min(int(round(float(discount_percentage))), 90))
            params["discount"] = str(pct)
        else:
            raise ValueError("discount_percentage or discounted_price is required")
        return self._request("/add-discount", params=params, mutating=True)

    def assign_primary_category(self, name, category_name):
        """GET /assign-primary-category -> assigns the Atom primary category."""
        clean = str(name).strip().lower()
        cat = str(category_name or "").strip()
        if not cat:
            raise ValueError("category_name is required")
        return self._request("/assign-primary-category", params={
            "domain_name": clean,
            "category_name": cat,
        }, mutating=True)

    def update_description(self, name, description, sub_title=None):
        """POST /update-description -> updates the marketing description of the domain on Atom."""
        clean = str(name).strip().lower()
        desc = str(description or "").strip()[:1500]
        if not desc:
            raise ValueError("description is required")
        q_params = {"domain_name": clean, "domain_description": desc}
        return self._request("/update-description", query_params=q_params, method="POST", mutating=True)

    def remove_domain(self, name):
        """GET /remove-domain -> removes a Standard listing from Atom."""
        return self._request("/remove-domain", params={"domain_name": str(name).strip().lower()}, mutating=True)