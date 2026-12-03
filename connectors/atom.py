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
import time
from datetime import datetime

import requests

USER_AGENT = "DomainPortfolioCRM/1.0"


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

    def _request(self, path, params=None, timeout=30, method="GET"):
        url = f"{self.api_base}{path}"
        last_err = None
        m = str(method or "GET").strip().upper()
        for attempt in range(3):
            try:
                if m == "POST":
                    form_data = {k: v for k, v in (params or {}).items() if v is not None}
                    r = requests.post(
                        url, params=self._params(), data=form_data,
                        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                        timeout=timeout
                    )
                else:
                    r = requests.get(
                        url, params=self._params(params),
                        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                        timeout=timeout
                    )
            except requests.exceptions.RequestException as e:
                last_err = str(e)
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise RuntimeError(f"Atom: request impossible after 3 attempts ({e})") from e
            if r.status_code == 429 and attempt < 2:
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
                raise RuntimeError(f"Atom {r.status_code}: {msg}")
            try:
                return r.json()
            except ValueError:
                return {"raw": r.text[:500]}
        raise RuntimeError(f"Atom: {last_err} (rate limit persisting)")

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
            details = self.get_domain_details(clean)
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
        """GET /add-domain -> adds a domain on Atom."""
        if domain_type not in self.LISTING_TYPES:
            raise ValueError(f"invalid domain_type: {domain_type} (standard | premium | geo)")
        params = {
            "domain_name": str(name).strip().lower(),
            "price": _price_str(price),
            "domain_type": domain_type,
        }
        if description:
            params["description"] = str(description)[:1000]
        if category:
            params["primary_category"] = str(category).strip()
        return self._request("/add-domain", params=params)

    def update_selling_price(self, name, price):
        """GET /update-selling-price -> updates the selling price on Atom."""
        return self._request("/update-selling-price", params={
            "domain_name": str(name).strip().lower(),
            "selling_price": _price_str(price),
        })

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
        return self._request("/add-discount", params=params)

    def assign_primary_category(self, name, category_name):
        """GET /assign-primary-category -> assigns the Atom primary category."""
        clean = str(name).strip().lower()
        cat = str(category_name or "").strip()
        if not cat:
            raise ValueError("category_name is required")
        return self._request("/assign-primary-category", params={
            "domain_name": clean,
            "primary_category": cat,
        })

    def update_description(self, name, description, sub_title=None):
        """POST /update-description -> updates the marketing description of the domain on Atom."""
        clean = str(name).strip().lower()
        desc = str(description or "").strip()[:1500]
        if not desc:
            raise ValueError("description is required")
        params = {"domain_name": clean, "description": desc}
        if sub_title:
            params["sub_title"] = str(sub_title).strip()[:200]
        return self._request("/update-description", params=params, method="POST")

    def remove_domain(self, name):
        """GET /remove-domain -> removes a Standard listing from Atom."""
        return self._request("/remove-domain", params={"domain_name": str(name).strip().lower()})