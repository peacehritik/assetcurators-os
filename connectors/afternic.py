#!/usr/bin/env python3
"""
Afternic Portfolio API client (Aftermarket Portfolio API v3).

Docs: https://api.afternic.com/docs/portfolio-api
  - Base URL: https://api.afternic.com
  - Auth     : header `Authorization: sso-key KEY:SECRET` + `User-Agent` (mandatory)
  - Customer : always `my` -> /v3/aftermarket/customers/my/...
  - Rate     : 150 req/min (automatic backoff on 429)
  - Price    : USD microunits (1 $ = 1 000 000) -> conversion in _to_usd / to_micro
  - Capabilities: Portfolio CRUD, Fast Transfer status, 30-day stats (views/leads/searches),
               Lease-to-Own (LTO 2-60 months), Sales detection & EPP Auth Code submission.
"""

import os
import time
import uuid
from datetime import datetime, timedelta, timezone

import requests

AFTERNIC_CUSTOMER = "my"
USER_AGENT = "DomainPortfolioCRM/1.0"


def _to_usd(micro):
    """Microunits USD -> dollars (float). None-safe."""
    try:
        return round(float(micro) / 1_000_000, 2)
    except (TypeError, ValueError):
        return None


def to_micro(dollars):
    """Dollars -> microunits USD (int)."""
    return int(round(float(dollars) * 1_000_000))


def _stats_start(days):
    return (datetime.now(timezone.utc) - timedelta(days=days - 1)).strftime("%Y-%m-%dT00:00:00Z")


def normalize_afternic_sale(s):
    """Normalizes an Afternic sales transaction and keeps the raw object."""
    return {
        "transaction_id": str(s.get("transactionId") or s.get("saleId") or s.get("id") or ""),
        "domain_name": (s.get("domain") or s.get("domainName") or s.get("name") or "").lower(),
        "sale_type": (s.get("saleType") or "").upper(),
        "price": _to_usd(s.get("salePrice", s.get("price", s.get("amount")))),
        "status": (s.get("status") or s.get("saleStatus") or "").upper(),
        "sold_at": str(s.get("soldAt") or s.get("soldAtDate") or s.get("date") or "")[:10],
        "needs_auth": bool(s.get("authCodeRequired") or s.get("requiresAuthCode") or s.get("needsAuthCode")),
        "raw": s,
    }


class AfternicClient:
    """Full HTTP client for the Aftermarket Portfolio API v3 (read, write, LTO and EPP sales)."""

    INTAKE_STYLES = ("BUYNOW", "PRICE_FORM", "CUSTOM_LANDER")
    LANDING_PAGES = ("SALES_TYPE", "PARKING_TYPE")

    def __init__(self, api_key=None, api_secret=None):
        self._key_override = api_key
        self._secret_override = api_secret

    @property
    def api_base(self):
        return (os.environ.get("AFTERNIC_API_BASE") or "https://api.afternic.com").strip().rstrip("/")

    @property
    def api_key(self):
        return (
            self._key_override
            or os.environ.get("AFTERNIC_API_KEY")
            or os.environ.get("API_Key_afternic")  # legacy alias (backward compatible)
            or ""
        ).strip()

    @property
    def api_secret(self):
        return (
            self._secret_override
            or os.environ.get("AFTERNIC_API_SECRET")
            or os.environ.get("Secret_afternic")  # legacy alias (backward compatible)
            or ""
        ).strip()

    def is_configured(self):
        return bool(self.api_key and self.api_secret)

    # ---------------- HTTP wrapper ----------------

    def _headers(self, json_body=False):
        h = {
            "Authorization": f"sso-key {self.api_key}:{self.api_secret}",
            "User-Agent": USER_AGENT,
            "X-Request-Id": str(uuid.uuid4()),
            "Accept": "application/json",
        }
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def _request(self, method, path, params=None, body=None, timeout=30):
        url = f"{self.api_base}/v3/aftermarket/customers/{AFTERNIC_CUSTOMER}{path}"
        last_err = None
        for attempt in range(3):
            try:
                r = requests.request(
                    method, url, params=params, json=body,
                    headers=self._headers(body is not None), timeout=timeout
                )
            except requests.exceptions.RequestException as e:
                last_err = str(e)
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise RuntimeError(f"Afternic: request impossible after 3 attempts ({e})") from e
            if r.status_code == 429 and attempt < 2:
                try:
                    wait = int(r.headers.get("Retry-After") or "5")
                except ValueError:
                    wait = 5
                time.sleep(min(wait, 30))
                last_err = "429 RATE_LIMIT_EXCEEDED"
                continue
            if r.status_code >= 400:
                try:
                    err = r.json()
                except Exception:
                    err = {"code": f"HTTP_{r.status_code}", "message": (r.text or "")[:300]}
                raise RuntimeError(f"Afternic {r.status_code} [{err.get('code', '?')}]: {err.get('message', '')}")
            if r.status_code == 204 or not r.content:
                return None
            return r.json()
        raise RuntimeError(f"Afternic: {last_err} (rate limit persisting)")

    # ---------------- Status ----------------

    def check_api_status(self):
        """GET /domains?limit=1: validates the keys and counts the listed portfolio."""
        if not self.is_configured():
            return {
                "status": "not_configured",
                "message": "AFTERNIC_API_KEY / AFTERNIC_API_SECRET missing in .env"
            }
        try:
            data = self._request("GET", "/domains", params={"limit": 1}, timeout=20)
            total = ((data or {}).get("pagination") or {}).get("total")
            if total is None:
                total = len((data or {}).get("domains") or [])
            return {
                "status": "ok",
                "message": "Afternic API connected",
                "detail": f"{total} domain(s) listed on Afternic"
            }
        except RuntimeError as e:
            msg = str(e)
            if "401" in msg:
                return {"status": "invalid_key", "message": "Invalid Afternic API key (401)", "detail": msg[:160]}
            if "403" in msg:
                return {"status": "forbidden", "message": "Access denied (403)", "detail": msg[:160]}
            return {"status": "error", "message": msg[:160]}
        except Exception as e:
            return {"status": "unreachable", "message": str(e)[:160]}

    # ---------------- Read: domains ----------------

    def list_all_domains(self, with_fast_transfer=True):
        """GET /domains paged -> full list of the account listings."""
        out, offset, limit = [], 0, 50
        includes = "fastTransferStatus" if with_fast_transfer else None
        while True:
            params = {"limit": limit, "offset": offset, "order": "NAME_ASC"}
            if includes:
                params["includes"] = includes
            try:
                data = self._request("GET", "/domains", params=params)
            except RuntimeError as e:
                if includes and "400" in str(e):
                    includes = None
                    continue
                raise
            page = (data or {}).get("domains") or []
            out.extend(page)
            offset += len(page)
            total = ((data or {}).get("pagination") or {}).get("total")
            if not page or (total is not None and offset >= int(total)) or len(page) < limit:
                break
        return out

    def get_domain(self, name, with_fast_transfer=True, with_searches=False):
        inc = []
        if with_fast_transfer:
            inc.append("fastTransferStatus")
        if with_searches:
            inc.append("searches")
        params = {"includes": ",".join(inc)} if inc else None
        try:
            return self._request("GET", f"/domains/{name.lower()}", params=params)
        except RuntimeError as e:
            if params and "400" in str(e):
                return self._request("GET", f"/domains/{name.lower()}")
            raise

    # ---------------- Read: stats ----------------

    def get_account_stats(self, days=30):
        data = self._request("GET", "/stats", params={"startDate": _stats_start(days), "days": days})
        return (data or {}).get("stats") or []

    def get_domain_stats(self, name, days=30):
        data = self._request("GET", f"/stats/{name.lower()}", params={"startDate": _stats_start(days), "days": days})
        return (data or {}).get("stats") or []

    @staticmethod
    def sum_stats(stats):
        views = sum(int(s.get("views") or 0) for s in (stats or []))
        leads = sum(int(s.get("leads") or 0) for s in (stats or []))
        return views, leads

    @staticmethod
    def summarize_stats_detailed(stats):
        items = stats or []
        views = sum(int(s.get("views") or 0) for s in items)
        leads = sum(int(s.get("leads") or 0) for s in items)
        searches = sum(int(s.get("searches") or 0) for s in items)
        return {"views": views, "leads": leads, "searches": searches, "days": len(items)}

    # ---------------- Read & Closeout: sales (EPP Auth Code) ----------------

    def get_sales(self, days_back=90):
        """GET /sales over the last `days_back` days."""
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=days_back)
        data = self._request("GET", "/sales", params={
            "soldAtStartDate": start.strftime("%Y-%m-%dT00:00:00Z"),
            "soldAtEndDate": end.strftime("%Y-%m-%dT23:59:59Z"),
        })
        if isinstance(data, list):
            return data
        return (data or {}).get("sales") or (data or {}).get("items") or (data or {}).get("results") or []

    def get_sale_details(self, transaction_id):
        """GET /sales/{transactionId}: full details of an Afternic sale."""
        tid = str(transaction_id or "").strip()
        if not tid:
            raise ValueError("transaction_id is required")
        return self._request("GET", f"/sales/{tid}")

    def submit_sale_auth_code(self, transaction_id, auth_code):
        """PATCH /sales/{transactionId}: submits the EPP / Auth Code to finalize the transfer of a sold domain."""
        tid = str(transaction_id or "").strip()
        code = str(auth_code or "").strip()
        if not tid or not code:
            raise ValueError("transaction_id and auth_code are required")
        return self._request("PATCH", f"/sales/{tid}", body={"authCode": code})

    # ---------------- Write: listings & Lease-to-Own (LTO) ----------------

    @staticmethod
    def _listing_body(name=None, buynow_price=None, minbid_price=None, floor_price=None,
                      landing_page=None, intake_style=None, display_name=None,
                      show_lander_buynow_option=None, show_lander_make_offer_option=None,
                      show_lander_lease_to_own_option=None, leasing_enabled=None,
                      max_lease_period=None, hidden=None):
        """USD float -> API body (microunits), including the Lease-to-Own (LTO) options."""
        body = {}
        if name is not None:
            body["name"] = str(name).strip().lower()
        for key, src in (("buynowPrice", buynow_price), ("minbidPrice", minbid_price), ("floorPrice", floor_price)):
            if src is not None:
                body[key] = to_micro(src)
        if landing_page is not None:
            body["landingPage"] = landing_page
        if intake_style is not None:
            body["intakeStyle"] = intake_style
        if display_name is not None:
            body["displayName"] = display_name
        for key, src in (("showLanderBuynowOption", show_lander_buynow_option),
                         ("showLanderMakeOfferOption", show_lander_make_offer_option),
                         ("showLanderLeaseToOwnOption", show_lander_lease_to_own_option)):
            if src is not None:
                body[key] = bool(src)
        if leasing_enabled is not None:
            body["leasingEnabled"] = bool(leasing_enabled)
            if show_lander_lease_to_own_option is None:
                body["showLanderLeaseToOwnOption"] = bool(leasing_enabled)
        if max_lease_period is not None:
            period = max(2, min(int(max_lease_period), 60))
            body["maxLeasePeriod"] = period
        if hidden is not None:
            body["hidden"] = bool(hidden)
        return body

    def create_listing(self, **fields):
        """POST /domains -> 201. 409 CONFLICT if already listed -> RuntimeError."""
        body = self._listing_body(**fields)
        if not body.get("name"):
            raise ValueError("name is required for create_listing")
        return self._request("POST", "/domains", body=body)

    def update_listing(self, name, **fields):
        """PATCH /domains/{name} -> 200 or 204. Guarantees floorPrice <= buynowPrice."""
        body = self._listing_body(**fields)
        if not body:
            raise ValueError("no field to update")
        if "buynowPrice" in body:
            buynow = int(body["buynowPrice"])
            if "floorPrice" in body:
                if int(body["floorPrice"]) > buynow:
                    raise ValueError("floorPrice higher than buynowPrice (inconsistent payload)")
            else:
                try:
                    cur = self.get_domain(name)
                    cur_floor = (cur or {}).get("floorPrice") if isinstance(cur, dict) else None
                    if cur_floor is not None and int(cur_floor) > buynow:
                        body["floorPrice"] = buynow
                except Exception:
                    pass
        return self._request("PATCH", f"/domains/{str(name).strip().lower()}", body=body)

    def configure_lease_to_own(self, name, enabled=True, max_lease_period=24, buynow_price=None, make_offer=True):
        """Enables or disables Lease-to-Own (LTO) and the lander options on an Afternic domain."""
        kwargs = {
            "leasing_enabled": bool(enabled),
            "show_lander_lease_to_own_option": bool(enabled),
            "show_lander_make_offer_option": bool(make_offer),
            "show_lander_buynow_option": True,
        }
        if enabled and max_lease_period is not None:
            kwargs["max_lease_period"] = max(2, min(int(max_lease_period), 60))
        if buynow_price is not None:
            kwargs["buynow_price"] = float(buynow_price)
        return self.update_listing(name, **kwargs)

    def delete_listing(self, name):
        """DELETE /domains/{name} -> 204 (None)."""
        return self._request("DELETE", f"/domains/{str(name).strip().lower()}")