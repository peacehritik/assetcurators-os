#!/usr/bin/env python3
"""
Multi-Registrar Management Engine & Automatic Fallback Router
Supported: Spaceship, Namecheap, Unstoppable Domains, Dynadot, Porkbun, GoDaddy + Manual Assisted Fallback
Includes Non-Destructive DNS Smart-Merge, Portfolio Listing, and Cloudflare NS Detection Guard.
"""

import logging
import os
import re
import json
import time
import urllib.parse
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Dict, List, Any, Optional, Tuple
import threading
import xml.etree.ElementTree as ET
import requests
from concurrent.futures import ThreadPoolExecutor, wait, as_completed
from dotenv import load_dotenv

# Portability: project root = parent of the connectors/ folder (no hardcoded paths).
# Flat layout fallback: portfolio.db next to the module (no connectors/ folder).
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if not os.path.isfile(os.path.join(_PROJECT_ROOT, 'portfolio.db')) \
        and os.path.isfile(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'portfolio.db')):
    _PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_PROJECT_ROOT, '.env'))


def _sanitize_url_secrets(text: Any) -> str:
    """Masks sensitive query-param secrets in URLs/exceptions while leaving benign params readable."""
    if text is None:
        return ""
    t = text if isinstance(text, str) else str(text)
    if not t:
        return t
    t = re.sub(r'(?i)\bapikey=[^&\s"\']+', 'apikey=***', t)
    t = re.sub(r'(?i)\bapi_key=[^&\s"\']+', 'api_key=***', t)
    t = re.sub(r'(?i)\bapi_token=[^&\s"\']+', 'api_token=***', t)
    if re.search(r'(?i)\bapi_token=', t):
        t = re.sub(r'(?i)(?<![A-Za-z0-9_])user_id=[^&\s"\']+', 'user_id=***', t)
    t = re.sub(r'(?i)\bsignkey=[^&\s"\']+', 'signkey=***', t)
    t = re.sub(r'(?i)\bpassword=[^&\s"\']+', 'password=***', t)
    t = re.sub(r'(?i)\bsecret=[^&\s"\']+', 'secret=***', t)
    t = re.sub(r'(?i)(?<![A-Za-z0-9_])token=[^&\s"\']+', 'token=***', t)
    t = re.sub(r'(?i)(?<![A-Za-z0-9_])key=[^&\s"\']+', 'key=***', t)
    return t


def _reraise_sanitized_request_error(exc: requests.exceptions.RequestException) -> None:
    """Re-raises a requests exception preserving its class while scrubbing secret query params."""
    sanitized = _sanitize_url_secrets(exc)
    try:
        raise type(exc)(sanitized) from None
    except TypeError:
        raise requests.exceptions.RequestException(sanitized) from None


def is_cloudflare_nameservers(ns_list: Optional[List[str]]) -> bool:
    """Return True if any nameserver in the list belongs to Cloudflare."""
    if not ns_list:
        return False
    for ns in ns_list:
        clean = str(ns or "").strip().lower().rstrip(".")
        if clean.endswith(".ns.cloudflare.com") or clean == "ns.cloudflare.com":
            return True
    return False


SPACESHIP_REDIRECT_PROXY_IPS = frozenset({"15.197.162.184"})


def is_forwarding_lock_error(err_or_msg: Any) -> bool:
    """Return True if an upstream registrar error indicates an unremovable forwarding lock."""
    msg = str(err_or_msg or "").strip().lower()
    if not msg:
        return False
    if "locked by domain forwarding" in msg or "cannot be deleted" in msg or "record is locked" in msg:
        return True
    if "domain forwarding" in msg and any(k in msg for k in ("lock", "conflict", "cannot", "forbidden", "2sv", "403")):
        return True
    if "url redirect" in msg and any(k in msg for k in ("lock", "conflict", "cannot", "forbidden", "active")):
        return True
    if ("403" in msg and "2sv" in msg) or ("godaddy v2 forwarding" in msg and "403" in msg):
        return True
    return False


UNSTOPPABLE_DEFAULT_NAMESERVERS: Tuple[str, ...] = (
    "ns1.unstoppabledomains.com",
    "ns2.unstoppabledomains.com",
)
SPACESHIP_DEFAULT_NAMESERVERS: Tuple[str, ...] = (
    "launch1.spaceship.net",
    "launch2.spaceship.net",
)
NAMECHEAP_DEFAULT_NAMESERVERS: Tuple[str, ...] = (
    "dns1.registrar-servers.com",
    "dns2.registrar-servers.com",
)
DYNADOT_DEFAULT_NAMESERVERS: Tuple[str, ...] = (
    "ns1.dyna-ns.net",
    "ns2.dyna-ns.net",
)
PORKBUN_DEFAULT_NAMESERVERS: Tuple[str, ...] = (
    "curitiba.ns.porkbun.com",
    "fortaleza.ns.porkbun.com",
    "maceio.ns.porkbun.com",
    "salvador.ns.porkbun.com",
)
UD_TRANSIENT_BACKOFF_SCHEDULE: Tuple[int, ...] = (4, 6, 10, 15)


def is_unstoppable_default_nameservers(ns_list: Optional[List[str]]) -> bool:
    """Return True if ns_list is non-empty and every entry is an Unstoppable default NS."""
    if not ns_list:
        return False
    cleaned = [str(ns or "").strip().lower().rstrip(".") for ns in ns_list if str(ns or "").strip()]
    if not cleaned:
        return False
    return all(n == "unstoppabledomains.com" or n.endswith(".unstoppabledomains.com") for n in cleaned)


def is_dynadot_default_nameservers(ns_list: Optional[List[str]]) -> bool:
    """Return True if ns_list is non-empty and every entry is a Dynadot default NS (dyna-ns.net)."""
    if not ns_list:
        return False
    cleaned = [str(ns or "").strip().lower().rstrip(".") for ns in ns_list if str(ns or "").strip()]
    if not cleaned:
        return False
    return all(n == "dyna-ns.net" or n.endswith(".dyna-ns.net") for n in cleaned)


def is_ud_set_default_hint(err_or_msg: Any) -> bool:
    """Return True if UD asks to invoke ud_dns_nameservers_set_default."""
    return "use ud_dns_nameservers_set_default" in str(err_or_msg or "").lower()


def is_ud_concurrent_error(err_or_msg: Any) -> bool:
    """Return True if UD reports a transient concurrent/in-progress operation lock."""
    msg = str(err_or_msg or "").lower()
    return any(tok in msg for tok in (
        "concurrent_operation",
        "concurrent operation",
        "operation in progress",
        "already has operation in progress",
    ))


def is_ud_post_teardown_lock_error(err_or_msg: Any) -> bool:
    """Return True if UD still reports the transient post-teardown hosting lock."""
    return "disable domain hosting" in str(err_or_msg or "").lower()


# ==============================================================================
# BASE ADAPTER INTERFACE
# ==============================================================================

class BaseRegistrarAdapter(ABC):
    """Unified interface implemented by all registrar connectors"""

    CONSOLE_URL = "https://www.google.com/search?q={domain}+registrar+console"

    def __init__(self, name: str):
        self.name = name

    def get_deep_link(self, domain_name: str) -> str:
        """Direct console URL for manual operations. Never raises."""
        try:
            if "{domain}" in self.CONSOLE_URL:
                return self.CONSOLE_URL.format(domain=urllib.parse.quote(domain_name))
            return self.CONSOLE_URL
        except Exception:
            return "https://www.google.com/search?q=" + urllib.parse.quote(domain_name + " registrar console")

    def check_api_status(self) -> Dict[str, Any]:
        """
        Detailed API connection status (used by the UI status badge + alerts).
        status: 'ok' | 'invalid_key' | 'forbidden' | 'unreachable' | 'error' | 'not_configured'
        """
        if not self.is_configured():
            return {"status": "not_configured", "message": "API keys not configured"}
        return {"status": "unknown", "message": "Status unknown"}

    def is_api_reachable(self) -> bool:
        return self.check_api_status().get("status") == "ok"

    @abstractmethod
    def is_configured(self) -> bool:
        """Returns True if required credentials exist in environment"""
        pass

    @abstractmethod
    def get_domain_info(self, domain_name: str) -> Dict[str, Any]:
        """Fetch domain expiration, nameservers, lock status, auto-renewal"""
        pass

    @abstractmethod
    def set_nameservers(self, domain_name: str, nameservers: List[str]) -> Dict[str, Any]:
        """Update domain nameservers (e.g. point to Sedo, Afternic, etc.)"""
        pass

    def reset_nameservers_to_default(self, domain_name: str) -> Dict[str, Any]:
        """Reset nameservers back to registrar default DNS (manual_required when unsupported)."""
        return {
            "success": False,
            "manual_required": True,
            "provider": self.name,
            "domain_name": domain_name,
            "nameservers": [],
            "console_url": self.get_deep_link(domain_name),
            "message": (
                f"{self.name} does not expose a default-nameserver reset API; "
                "restore base_nameservers or reset nameservers manually in the registrar console."
            ),
        }

    @abstractmethod
    def add_dns_record(self, domain_name: str, record_type: str, host: str, value: str, ttl: int = 300) -> Dict[str, Any]:
        """Add A, CNAME, MX or TXT record without destroying existing records"""
        pass

    def remove_dns_record(self, domain_name: str, record_type: str, host: str, value: str) -> Dict[str, Any]:
        """Remove a specific DNS record from the zone (best effort per registrar)"""
        raise NotImplementedError(f"{self.name} does not implement remove_dns_record")

    def list_dns_records(self, domain_name: str) -> Dict[str, Any]:
        """Return existing DNS records for the domain"""
        return {"success": True, "provider": self.name, "domain_name": domain_name, "records": []}

    def list_portfolio_domains(self) -> List[Dict[str, Any]]:
        """List all domains registered in this registrar account"""
        return []

    def get_auth_code(self, domain_name: str) -> Dict[str, Any]:
        """Retrieve domain transfer EPP auth code"""
        return {"success": False, "provider": self.name, "error": f"{self.name} does not support auth code via API"}

    def set_transfer_lock(self, domain_name: str, is_locked: bool = True) -> Dict[str, Any]:
        """Enable or disable domain transfer lock"""
        return {"success": False, "provider": self.name, "error": f"{self.name} does not support transfer lock via API"}

    def set_auto_renew(self, domain_name: str, auto_renew: bool = True) -> Dict[str, Any]:
        """Enable or disable automatic renewal"""
        return {"success": False, "provider": self.name, "error": f"{self.name} does not support auto-renewal via API"}

    def get_tld_pricing(self, tld: str) -> Dict[str, Any]:
        """Query registry registration and renewal pricing for a TLD"""
        return {"success": False, "provider": self.name, "error": f"{self.name} does not support TLD pricing query via API"}

    @abstractmethod
    def check_availability(self, domain_name: str) -> Dict[str, Any]:
        """Check availability and registration price"""
        pass


# ==============================================================================
# 1. SPACESHIP ADAPTER (REST JSON)
# ==============================================================================

class SpaceshipAdapter(BaseRegistrarAdapter):
    DEFAULT_BASE_URL = "https://spaceship.dev/api/v1"
    # Compatibility: BASE_URL is kept as a fallback value; the dynamic reading
    # of SPACESHIP_API_BASE goes through the base_url property (hot-reloadable).
    BASE_URL = DEFAULT_BASE_URL
    CONSOLE_URL = "https://www.spaceship.com/application/domains/{domain}"

    @property
    def base_url(self) -> str:
        """Dynamic reading of SPACESHIP_API_BASE (os.getenv on every call)."""
        return (os.getenv("SPACESHIP_API_BASE", "").strip() or self.DEFAULT_BASE_URL).rstrip("/")

    def __init__(self):
        super().__init__("Spaceship")

    @property
    def api_key(self) -> str:
        return os.getenv("SPACESHIP_API_KEY", "").strip()

    @property
    def api_secret(self) -> str:
        return os.getenv("SPACESHIP_API_SECRET", "").strip()

    def is_configured(self) -> bool:
        return bool(self.api_key and self.api_secret)

    def _headers(self) -> Dict[str, str]:
        return {
            "X-Api-Key": self.api_key,
            "X-Api-Secret": self.api_secret,
            "Content-Type": "application/json"
        }

    def _request(self, method: str, url: str, timeout: int = 12, **kwargs) -> requests.Response:
        kwargs.setdefault("headers", self._headers())
        kwargs.setdefault("timeout", timeout)
        fn = {
            "GET": requests.get,
            "POST": requests.post,
            "PUT": requests.put,
            "PATCH": requests.patch,
            "DELETE": requests.delete,
        }.get(str(method).upper())
        resp = None
        for attempt in range(3):
            resp = fn(url, **kwargs) if fn else requests.request(method, url, **kwargs)
            if resp.status_code == 429 and attempt < 2:
                try:
                    wait = int(resp.headers.get("Retry-After") or (2 * (attempt + 1)))
                except (TypeError, ValueError):
                    wait = 2 * (attempt + 1)
                time.sleep(min(max(wait, 1), 30))
                continue
            return resp
        return resp

    def check_api_status(self) -> Dict[str, Any]:
        if not self.is_configured():
            return {"status": "not_configured", "message": "SPACESHIP_API_KEY / SPACESHIP_API_SECRET not configured"}
        try:
            resp = self._request("GET", f"{self.base_url}/domains?take=1&skip=0", timeout=10)
            if resp.status_code == 200:
                total = (resp.json() or {}).get("total", 0)
                return {"status": "ok", "message": "Spaceship API connected", "detail": f"{total} domain(s) in the account"}
            if resp.status_code == 401:
                return {"status": "invalid_key", "message": "Invalid Spaceship API key (401)",
                        "detail": "Regenerate the key in Spaceship API Manager: spaceship.com/application/api-manager"}
            if resp.status_code == 403:
                return {"status": "forbidden", "message": "Insufficient permissions (403)",
                        "detail": "The key lacks the domains:read / domains:write scopes"}
            return {"status": "error", "message": f"Unexpected error ({resp.status_code})", "detail": resp.text[:200]}
        except Exception as e:
            return {"status": "unreachable", "message": "Spaceship API unreachable", "detail": str(e)[:150]}

    def get_domain_info(self, domain_name: str) -> Dict[str, Any]:
        url = f"{self.base_url}/domains/{domain_name}"
        resp = self._request("GET", url, timeout=12)
        resp.raise_for_status()
        data = resp.json()
        ns_data = data.get("nameservers", {})
        nameservers = ns_data.get("hosts", []) if isinstance(ns_data, dict) else []
        exp_raw = data.get("expirationDate") or ""
        exp_date = str(exp_raw)[:10] if exp_raw else None
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "expiration_date": exp_date,
            "nameservers": nameservers,
            "auto_renew": bool(data.get("autoRenew", False)),
            "transfer_locked": "clientTransferProhibited" in (data.get("eppStatuses") or []),
            "privacy_protection": (data.get("privacyProtection") or {}).get("level", "none")
        }

    def list_portfolio_domains(self) -> List[Dict[str, Any]]:
        if not self.is_configured():
            return []
        out = []
        skip = 0
        take = 100
        while True:
            resp = self._request(
                "GET",
                f"{self.base_url}/domains",
                params={"take": take, "skip": skip},
                timeout=15
            )
            resp.raise_for_status()
            data = resp.json() or {}
            items = data.get("items") or []
            for item in items:
                name = (item.get("unicodeName") or item.get("name") or "").strip().lower()
                if not name:
                    continue
                ns_data = item.get("nameservers") or {}
                hosts = ns_data.get("hosts") or [] if isinstance(ns_data, dict) else []
                exp_raw = item.get("expirationDate") or ""
                out.append({
                    "domain_name": name,
                    "registrar": self.name,
                    "expiration_date": str(exp_raw)[:10] if exp_raw else None,
                    "nameservers": hosts,
                    "auto_renew": bool(item.get("autoRenew", False)),
                })
            skip += len(items)
            total = data.get("total")
            if not items or (total is not None and skip >= int(total)):
                break
        return out

    def set_nameservers(self, domain_name: str, nameservers: List[str]) -> Dict[str, Any]:
        url = f"{self.base_url}/domains/{domain_name}/nameservers"
        # Validated workaround: the default Spaceship NS ("basic", *.spaceship.net) must be
        # set via {"provider": "basic"} WITHOUT a hosts array - provider custom + basic hosts -> 422.
        if nameservers and all(str(h).strip().lower().endswith('.spaceship.net') for h in nameservers):
            payload = {"provider": "basic"}
        else:
            payload = {"provider": "custom", "hosts": nameservers}
        resp = self._request("PUT", url, json=payload, timeout=12)
        resp.raise_for_status()
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "nameservers": nameservers,
            "message": f"Successfully updated nameservers on {self.name}"
        }

    def reset_nameservers_to_default(self, domain_name: str) -> Dict[str, Any]:
        url = f"{self.base_url}/domains/{domain_name}/nameservers"
        resp = self._request("PUT", url, json={"provider": "basic"}, timeout=12)
        resp.raise_for_status()
        hosts: List[str] = []
        try:
            body = resp.json() if getattr(resp, "content", None) else {}
            if isinstance(body, dict):
                raw_hosts = body.get("hosts") or (body.get("nameservers") or {}).get("hosts") or []
                hosts = [str(h).strip().lower() for h in raw_hosts if str(h).strip()]
        except Exception:
            hosts = []
        if not hosts:
            hosts = list(SPACESHIP_DEFAULT_NAMESERVERS)
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "nameservers": hosts,
            "mode": "basic",
            "message": f"Successfully reset nameservers to {self.name} basic DNS",
        }

    def add_dns_record(self, domain_name: str, record_type: str, host: str, value: str, ttl: int = 300) -> Dict[str, Any]:
        rtype = record_type.upper()
        norm_host = host.strip() if host and host.strip() else "@"

        try:
            existing = self.list_dns_records(domain_name).get("records") or []
            for rec in existing:
                if not isinstance(rec, dict):
                    continue
                r_type = str(rec.get("type") or "").upper()
                r_name = str(rec.get("name") or "@").strip() or "@"
                r_val = str(rec.get("value") or rec.get("address") or rec.get("exchange") or rec.get("cname") or "")
                if r_type == rtype and r_name == norm_host and r_val == str(value):
                    return {"success": True, "provider": self.name, "record": rec, "already_present": True}
        except Exception:
            pass

        url = f"{self.base_url}/dns/records/{domain_name}"
        item: Dict[str, Any] = {
            "type": rtype,
            "name": norm_host,
            "ttl": max(60, min(int(ttl or 300), 86400))
        }
        if rtype in ("A", "AAAA"):
            item["address"] = value
        elif rtype == "CNAME":
            item["cname"] = value
        elif rtype == "MX":
            item["exchange"] = value
            item["preference"] = 10
        else:
            item["value"] = value

        resp = self._request("PUT", url, json={"force": True, "items": [item]}, timeout=12)
        if resp.status_code >= 400:
            try:
                body = resp.json()
                detail = body.get("detail", "")
                data = body.get("data")
                if data:
                    detail = f"{detail} {json.dumps(data, ensure_ascii=False)}"
            except Exception:
                detail = resp.text[:200]
            raise RuntimeError(f"Spaceship DNS records : HTTP {resp.status_code} - {detail[:250]}")
        return {"success": True, "provider": self.name, "record": item}

    def remove_dns_record(self, domain_name: str, record_type: str, host: str, value: str) -> Dict[str, Any]:
        url = f"{self.base_url}/dns/records/{domain_name}"
        rtype = record_type.upper()
        norm_host = host.strip() if host and host.strip() else "@"
        item: Dict[str, Any] = {"type": rtype, "name": norm_host}
        if rtype in ("A", "AAAA"):
            item["address"] = value
        elif rtype == "CNAME":
            item["cname"] = value
        elif rtype == "MX":
            item["exchange"] = value
            pref = 10
            try:
                existing = self.list_dns_records(domain_name).get("records") or []
                for rec in existing:
                    if not isinstance(rec, dict):
                        continue
                    r_type = str(rec.get("type") or "").upper()
                    r_name = str(rec.get("name") or rec.get("host") or "@").strip() or "@"
                    r_val = str(rec.get("exchange") or rec.get("value") or "")
                    if r_type == "MX" and r_name == norm_host and r_val == str(value) and rec.get("preference") is not None:
                        pref = int(rec.get("preference"))
                        break
            except Exception:
                pref = 10
            item["preference"] = pref
        else:
            item["value"] = value

        # Spaceship API: the DELETE body is the ARRAY of items itself, not
        # {"items": [...]} (HTTP 422 "Value is object but should be array").
        # Discovered in production 2026-11-07 (group 2A: example.si).
        resp = self._request("DELETE", url, json=[item], timeout=12)
        if resp.status_code == 404:
            # Honest 404: the record is not on Spaceship (already absent).
            # Report removed=False - same contract as Namecheap / Dynadot /
            # Unstoppable (no more blind success on a 404).
            return {
                "success": True,
                "provider": self.name,
                "removed": False,
                "already_absent": True,
                "status_code": 404,
                "message": "Record not found on Spaceship (already absent)"
            }
        if resp.status_code >= 400:
            raise RuntimeError(f"Spaceship DNS delete : HTTP {resp.status_code} - {resp.text[:200]}")
        return {"success": True, "provider": self.name, "removed": True, "record": item}

    def list_dns_records(self, domain_name: str) -> Dict[str, Any]:
        """GET /dns/records/{domain} FULLY paged (take=500 + skip cursor).

        The Spaceship API caps a page at 500 records: the loop advances
        skip += 500 until a short page is returned or len(collected) >= the
        'total' reported by the API. Safety cap: 20 pages (10 000 records) -
        beyond it the response carries truncated=True and a warning is
        logged (no silent cut)."""
        url = f"{self.base_url}/dns/records/{domain_name}"
        raw_items: List[Dict[str, Any]] = []
        total: Optional[int] = None
        truncated = False
        skip = 0
        while True:
            resp = self._request("GET", url, params={"take": 500, "skip": skip}, timeout=10)
            if skip == 0 and resp.status_code == 404:
                return {"success": True, "provider": self.name,
                        "domain_name": domain_name, "records": []}
            if resp.status_code >= 400:
                raise RuntimeError(f"Spaceship DNS list : HTTP {resp.status_code} - {resp.text[:200]}")
            data = resp.json() or {}
            page_items = data.get("items") or []
            raw_items.extend(page_items)
            if data.get("total") is not None:
                try:
                    total = int(data["total"])
                except (TypeError, ValueError):
                    total = None
            if total is not None and len(raw_items) >= total:
                break
            if len(page_items) < 500:
                break  # short page = last page
            skip += 500
            if skip >= 10000:
                truncated = True
                logging.warning(
                    "Spaceship list_dns_records(%s) TRUNCATED: safety cap of 20 pages "
                    "(10000 records) reached - records may be incomplete (total reported: %s).",
                    domain_name, total)
                break
        normalized = []
        for r in raw_items:
            if not isinstance(r, dict):
                continue
            val = r.get("value") or r.get("address") or r.get("cname") or r.get("exchange") or ""
            normalized.append({
                **r,
                "type": str(r.get("type") or "").upper(),
                "host": r.get("name") or "@",
                "name": r.get("name") or "@",
                "value": val
            })
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "records": normalized,
            "truncated": truncated
        }

    def detect_url_redirect_lock(self, domain_name: str, existing_records: Optional[List[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
        """Detect Spaceship console-managed URL Redirect product locks (15.197.162.184 or redirect records)."""
        clean = str(domain_name or "").strip().lower()
        records = existing_records
        if records is None:
            records = (self.list_dns_records(clean).get("records") or [])
        target_hosts = {"@", "", clean, "www", f"www.{clean}"}
        for rec in records:
            if not isinstance(rec, dict):
                continue
            rtype = str(rec.get("type") or "").strip().upper()
            rhost = str(rec.get("host") or rec.get("name") or "@").strip().lower() or "@"
            rval = str(rec.get("value") or rec.get("address") or rec.get("cname") or "").strip()
            if rhost not in target_hosts:
                continue
            if (rtype == "A" and rval in SPACESHIP_REDIRECT_PROXY_IPS) or rtype in ("URL", "URL301", "REDIRECT", "REDIRECT_301", "FRAME"):
                return {
                    "provider": "Spaceship",
                    "reason": "spaceship_url_redirect_lock",
                    "detected_ip": rval if rtype == "A" else None,
                    "console_url": f"https://www.spaceship.com/application/domains/{clean}",
                    "manual_action": (
                        f"Open Spaceship console for {clean} -> Domain Manager -> "
                        "URL Redirect -> disconnect/remove the active URL Redirect product, then retry."
                    ),
                }
        return None

    def check_availability(self, domain_name: str) -> Dict[str, Any]:
        url = f"{self.base_url}/domains/{domain_name}/available"
        resp = self._request("GET", url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        result = data.get("result", "unknown")
        premium = data.get("premiumPricing", [])
        price = premium[0].get("price") if premium else None
        return {
            "provider": self.name,
            "domain_name": domain_name,
            "available": result == "available",
            "price_usd": float(price) if price else None,
            "currency": "USD"
        }

    def get_auth_code(self, domain_name: str) -> Dict[str, Any]:
        """GET /v1/domains/{domain}/transfer/auth-code (Rate limit: 5 req/domain/300s)."""
        clean_name = str(domain_name).strip().lower()
        url = f"{self.base_url}/domains/{clean_name}/transfer/auth-code"
        resp = self._request("GET", url, timeout=12)
        if resp.status_code == 404:
            return {"success": False, "provider": self.name, "domain_name": clean_name, "error": "Domain not found in Spaceship account"}
        if resp.status_code == 429:
            return {"success": False, "provider": self.name, "domain_name": clean_name, "error": "Rate limit reached (max 5 requests per 300s)"}
        resp.raise_for_status()
        data = resp.json() or {}
        return {
            "success": True,
            "provider": self.name,
            "domain_name": clean_name,
            "auth_code": data.get("authCode"),
            "expires": data.get("expires")
        }

    def set_transfer_lock(self, domain_name: str, is_locked: bool = True) -> Dict[str, Any]:
        """PUT /v1/domains/{domain}/transfer/lock (Rate limit: 5 req/domain/300s)."""
        clean_name = str(domain_name).strip().lower()
        url = f"{self.base_url}/domains/{clean_name}/transfer/lock"
        payload = {"isLocked": bool(is_locked)}
        resp = self._request("PUT", url, json=payload, timeout=12)
        if resp.status_code == 429:
            return {"success": False, "provider": self.name, "domain_name": clean_name, "error": "Rate limit reached (max 5 requests per 300s)"}
        resp.raise_for_status()
        return {
            "success": True,
            "provider": self.name,
            "domain_name": clean_name,
            "is_locked": bool(is_locked)
        }

    def set_auto_renew(self, domain_name: str, auto_renew: bool = True) -> Dict[str, Any]:
        """PUT /v1/domains/{domain}/autorenew (Rate limit: 5 req/domain/300s)."""
        clean_name = str(domain_name).strip().lower()
        url = f"{self.base_url}/domains/{clean_name}/autorenew"
        payload = {"autoRenew": bool(auto_renew)}
        resp = self._request("PUT", url, json=payload, timeout=12)
        if resp.status_code == 429:
            return {"success": False, "provider": self.name, "domain_name": clean_name, "error": "Rate limit reached (max 5 requests per 300s)"}
        resp.raise_for_status()
        return {
            "success": True,
            "provider": self.name,
            "domain_name": clean_name,
            "auto_renew": bool(auto_renew)
        }

    def get_tld_pricing(self, tld: str) -> Dict[str, Any]:
        """GET /v1/tlds/{tld}/pricing - live registry registration and renewal pricing."""
        clean_tld = str(tld).strip().lower().lstrip(".")
        url = f"{self.base_url}/tlds/{clean_tld}/pricing"
        resp = self._request("GET", url, timeout=12)
        if resp.status_code == 404:
            return {"success": False, "provider": self.name, "tld": clean_tld, "error": f"TLD .{clean_tld} not supported by Spaceship"}
        resp.raise_for_status()
        data = resp.json() or {}
        return {
            "success": True,
            "provider": self.name,
            "tld": clean_tld,
            "pricing": data
        }

    def get_domain_pricing(self, domain_name: str) -> Dict[str, Any]:
        """GET /v1/domains/{domain}/pricing - domain-specific pricing including promotions and renewal."""
        clean_name = str(domain_name).strip().lower()
        url = f"{self.base_url}/domains/{clean_name}/pricing"
        resp = self._request("GET", url, timeout=12)
        if resp.status_code == 404:
            return {"success": False, "provider": self.name, "domain_name": clean_name, "error": "Domain not found"}
        resp.raise_for_status()
        data = resp.json() or {}
        return {
            "success": True,
            "provider": self.name,
            "domain_name": clean_name,
            "pricing": data
        }


# ==============================================================================
# 2. NAMECHEAP ADAPTER (XML-RPC WITH NON-DESTRUCTIVE DNS MERGE)
# ==============================================================================

class NamecheapAdapter(BaseRegistrarAdapter):
    API_URL = "https://api.namecheap.com/xml.response/"
    CONSOLE_URL = "https://ap.www.namecheap.com/domains/domaincontrolpanel/{domain}/domain"

    def __init__(self):
        super().__init__("Namecheap")
        self._ip_cache: Optional[Tuple[float, str]] = None

    @property
    def api_user(self) -> str:
        return os.getenv("NAMECHEAP_API_USER", "").strip()

    @property
    def api_key(self) -> str:
        return os.getenv("NAMECHEAP_API_KEY", "").strip()

    @property
    def username(self) -> str:
        return os.getenv("NAMECHEAP_USERNAME", "").strip() or self.api_user

    @property
    def client_ip(self) -> str:
        return os.getenv("NAMECHEAP_CLIENT_IP", "").strip()

    def is_configured(self) -> bool:
        return bool(self.api_user and self.api_key)

    def _public_ip(self) -> str:
        if self._ip_cache and time.time() - self._ip_cache[0] < 900:
            return self._ip_cache[1]
        for svc in ("https://api.ipify.org", "https://ifconfig.me/ip", "https://icanhazip.com"):
            try:
                r = requests.get(svc, timeout=6)
                ip = r.text.strip()
                if r.ok and re.match(r"^\d{1,3}(\.\d{1,3}){3}$", ip):
                    self._ip_cache = (time.time(), ip)
                    return ip
            except Exception:
                continue
        return self.client_ip or "127.0.0.1"

    def _request_with_ip_retry(self, method: str, params: Dict[str, str], timeout: int = 20) -> requests.Response:
        def _send(payload: Dict[str, str]) -> requests.Response:
            try:
                if method.upper() == "POST":
                    return requests.post(self.API_URL, data=payload, timeout=timeout)
                return requests.get(self.API_URL, params=payload, timeout=timeout)
            except requests.exceptions.RequestException as e:
                _reraise_sanitized_request_error(e)

        resp = _send(params)
        if "Invalid request IP" in resp.text:
            self._ip_cache = None
            fresh = dict(params)
            fresh["ClientIp"] = self._public_ip()
            resp = _send(fresh)
        return resp

    @staticmethod
    def _raise_for_status(resp: requests.Response) -> None:
        try:
            resp.raise_for_status()
        except requests.exceptions.RequestException as e:
            _reraise_sanitized_request_error(e)

    def _base_params(self, command: str) -> Dict[str, str]:
        return {
            "ApiUser": self.api_user,
            "ApiKey": self.api_key,
            "UserName": self.username,
            "ClientIp": self._public_ip(),
            "Command": command
        }

    def _split_sld_tld(self, domain_name: str) -> Tuple[str, str]:
        parts = domain_name.lower().strip().split(".", 1)
        return (parts[0], parts[1] if len(parts) > 1 else "com")

    def _check_xml_errors(self, xml_text: str) -> ET.Element:
        root = ET.fromstring(xml_text)
        ns = "{http://api.namecheap.com/xml.response}"
        status = (root.get("Status") or "").upper()
        if status not in ("OK", "SUCCESS"):
            errors = [e.text.strip() for e in root.iter(f"{ns}Error") if e.text and e.text.strip()]
            detail = "; ".join(errors) if errors else f"Namecheap XML status={status}"
            raise RuntimeError(f"Namecheap API error: {detail}")
        return root

    def get_domain_info(self, domain_name: str) -> Dict[str, Any]:
        params = self._base_params("namecheap.domains.getInfo")
        params["DomainName"] = domain_name
        resp = self._request_with_ip_retry("GET", params, timeout=20)
        self._raise_for_status(resp)
        root = self._check_xml_errors(resp.text)
        ns = "{http://api.namecheap.com/xml.response}"

        dns_details = root.find(f".//{ns}DnsDetails")
        nameservers = []
        if dns_details is not None:
            for ns_elem in dns_details.findall(f"{ns}Nameserver"):
                if ns_elem.text:
                    nameservers.append(ns_elem.text.strip())

        domain_details = root.find(f".//{ns}DomainDetails")
        exp_date = None
        if domain_details is not None:
            exp_node = domain_details.find(f"{ns}ExpiredDate")
            if exp_node is not None and exp_node.text:
                raw_exp = exp_node.text.strip()
                for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
                    try:
                        exp_date = datetime.strptime(raw_exp, fmt).strftime("%Y-%m-%d")
                        break
                    except ValueError:
                        exp_date = raw_exp

        transfer_locked = True
        try:
            lock_state = self.get_registrar_lock(domain_name)
            if lock_state is not None:
                transfer_locked = bool(lock_state)
        except Exception:
            transfer_locked = True

        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "expiration_date": exp_date,
            "nameservers": nameservers,
            "auto_renew": False,
            "transfer_locked": transfer_locked
        }

    def list_portfolio_domains(self) -> List[Dict[str, Any]]:
        if not self.is_configured():
            return []
        out = []
        page = 1
        ns = "{http://api.namecheap.com/xml.response}"
        while True:
            params = self._base_params("namecheap.domains.getList")
            params["PageSize"] = "100"
            params["Page"] = str(page)
            resp = self._request_with_ip_retry("GET", params, timeout=20)
            self._raise_for_status(resp)
            root = self._check_xml_errors(resp.text)
            dom_elems = root.findall(f".//{ns}Domain")
            if not dom_elems:
                break
            for el in dom_elems:
                name = (el.get("Name") or "").strip().lower()
                if not name:
                    continue
                exp_raw = (el.get("Expires") or "").strip()
                exp_iso = exp_raw
                for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
                    try:
                        exp_iso = datetime.strptime(exp_raw, fmt).strftime("%Y-%m-%d")
                        break
                    except ValueError:
                        pass
                out.append({
                    "domain_name": name,
                    "registrar": self.name,
                    "expiration_date": exp_iso or None,
                    "nameservers": [],
                    "auto_renew": (el.get("AutoRenew") or "").lower() == "true",
                })
            if len(dom_elems) < 100:
                break
            page += 1
        return out

    def set_nameservers(self, domain_name: str, nameservers: List[str]) -> Dict[str, Any]:
        fwd_recs = []
        try:
            existing = self.list_dns_records(domain_name).get("records") or []
            fwd_recs = [
                r for r in existing
                if isinstance(r, dict) and str(r.get("type") or "").strip().upper() in ("URL", "URL301", "FRAME")
            ]
        except Exception:
            fwd_recs = []
        sld, tld = self._split_sld_tld(domain_name)
        params = self._base_params("namecheap.domains.dns.setCustom")
        params["SLD"] = sld
        params["TLD"] = tld
        params["Nameservers"] = ",".join(nameservers)
        resp = self._request_with_ip_retry("POST", params, timeout=15)
        self._raise_for_status(resp)
        self._check_xml_errors(resp.text)
        res: Dict[str, Any] = {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "nameservers": nameservers,
        }
        if fwd_recs:
            res["forwarding_disabled_warning"] = (
                f"Namecheap setCustom disables {len(fwd_recs)} active URL/URL301/FRAME forwarding "
                f"record(s) and Namecheap email forwarding on {domain_name} until BasicDNS (setDefault) is restored."
            )
        return res

    def reset_nameservers_to_default(self, domain_name: str) -> Dict[str, Any]:
        sld, tld = self._split_sld_tld(domain_name)
        params = self._base_params("namecheap.domains.dns.setDefault")
        params["SLD"] = sld
        params["TLD"] = tld
        resp = self._request_with_ip_retry("POST", params, timeout=15)
        self._raise_for_status(resp)
        self._check_xml_errors(resp.text)
        ns = list(NAMECHEAP_DEFAULT_NAMESERVERS)
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "nameservers": ns,
            "message": "Successfully reset nameservers to Namecheap BasicDNS",
        }

    def list_dns_records(self, domain_name: str) -> Dict[str, Any]:
        params = self._base_params("namecheap.domains.dns.getHosts")
        params["SLD"], params["TLD"] = self._split_sld_tld(domain_name)
        resp = self._request_with_ip_retry("GET", params, timeout=15)
        self._raise_for_status(resp)
        root = self._check_xml_errors(resp.text)
        ns = "{http://api.namecheap.com/xml.response}"
        records = []
        for host_elem in root.findall(f".//{ns}host") + root.findall(f".//{ns}Host"):
            rec_name = host_elem.get("Name") or "@"
            rec_type = (host_elem.get("Type") or "TXT").upper()
            rec_val = host_elem.get("Address") or ""
            rec_ttl = host_elem.get("TTL") or "300"
            rec_mx = host_elem.get("MXPref") or "10"
            records.append({
                "host": rec_name,
                "name": rec_name,
                "type": rec_type,
                "value": rec_val,
                "address": rec_val,
                "ttl": int(rec_ttl) if str(rec_ttl).isdigit() else 300,
                "mxpref": rec_mx
            })
        return {"success": True, "provider": self.name, "domain_name": domain_name, "records": records}

    def _push_all_hosts(self, domain_name: str, records: List[Dict[str, Any]]) -> None:
        sld, tld = self._split_sld_tld(domain_name)
        params = self._base_params("namecheap.domains.dns.setHosts")
        params["SLD"] = sld
        params["TLD"] = tld
        if any(str(r.get("type") or "").upper() == "MX" for r in records):
            params["EmailType"] = "MX"
        for idx, r in enumerate(records, start=1):
            params[f"HostName{idx}"] = str(r.get("host") or r.get("name") or "@")
            params[f"RecordType{idx}"] = str(r.get("type") or "TXT").upper()
            params[f"Address{idx}"] = str(r.get("value") or r.get("address") or "")
            params[f"TTL{idx}"] = str(r.get("ttl") or 300)
            if str(r.get("type") or "").upper() == "MX":
                params[f"MXPref{idx}"] = str(r.get("mxpref") or 10)
        resp = self._request_with_ip_retry("POST", params, timeout=18)
        self._raise_for_status(resp)
        self._check_xml_errors(resp.text)

    def add_dns_record(self, domain_name: str, record_type: str, host: str, value: str, ttl: int = 300) -> Dict[str, Any]:
        """Non-destructive DNS record addition: fetches existing hosts, merges, and saves all."""
        existing = self.list_dns_records(domain_name).get("records") or []
        norm_host = (host or "@").strip() or "@"
        norm_type = record_type.upper().strip()
        norm_val = str(value).strip()

        for r in existing:
            if (str(r.get("host") or "@") == norm_host
                    and str(r.get("type") or "").upper() == norm_type
                    and str(r.get("value") or "") == norm_val):
                return {"success": True, "provider": self.name, "host": norm_host, "value": norm_val, "already_present": True}

        existing.append({
            "host": norm_host,
            "name": norm_host,
            "type": norm_type,
            "value": norm_val,
            "address": norm_val,
            "ttl": max(60, min(int(ttl or 300), 60000)),
            "mxpref": "10"
        })
        self._push_all_hosts(domain_name, existing)
        return {"success": True, "provider": self.name, "host": norm_host, "value": norm_val, "merged_total": len(existing)}

    def remove_dns_record(self, domain_name: str, record_type: str, host: str, value: str) -> Dict[str, Any]:
        """Non-destructive DNS record removal: keeps all other hosts intact."""
        existing = self.list_dns_records(domain_name).get("records") or []
        norm_host = (host or "@").strip() or "@"
        norm_type = record_type.upper().strip()
        norm_val = str(value).strip()

        remaining = [
            r for r in existing
            if not (str(r.get("host") or "@") == norm_host
                    and str(r.get("type") or "").upper() == norm_type
                    and str(r.get("value") or "") == norm_val)
        ]
        if len(remaining) == len(existing):
            return {"success": True, "provider": self.name, "removed": False, "message": "Record already absent"}
        if not remaining:
            # Fail loud: namecheap.domains.dns.setHosts requires at least one record in the
            # zone - emptying the zone is rejected by the API. Do not return removed:True wrongly.
            return {
                "success": False,
                "provider": self.name,
                "removed": False,
                "error": "Namecheap setHosts requires at least one DNS record"
            }
        self._push_all_hosts(domain_name, remaining)
        return {"success": True, "provider": self.name, "removed": True, "remaining_total": len(remaining)}

    def clear_url_forwarding(self, domain_name: str) -> Dict[str, Any]:
        """Remove active URL/URL301/FRAME records via Namecheap setHosts while preserving MX/TXT/NS."""
        clean = str(domain_name or "").strip().lower()
        existing = self.list_dns_records(clean).get("records") or []
        fwd_types = {"URL", "URL301", "FRAME"}
        fwd_hosts = {"@", "", clean, "www", f"www.{clean}"}
        remaining = [
            r for r in existing
            if not (
                isinstance(r, dict)
                and str(r.get("type") or "").strip().upper() in fwd_types
                and (str(r.get("host") or r.get("name") or "@").strip().lower() or "@") in fwd_hosts
            )
        ]
        found_count = len(existing) - len(remaining)
        if found_count == 0:
            return {"success": True, "provider": self.name, "domain_name": clean, "removed_count": 0, "deferred": False}
        if not remaining:
            return {
                "success": True,
                "provider": self.name,
                "domain_name": clean,
                "removed_count": 0,
                "found_count": found_count,
                "deferred": True,
            }
        self._push_all_hosts(clean, remaining)
        return {
            "success": True,
            "provider": self.name,
            "domain_name": clean,
            "removed_count": found_count,
            "deferred": False,
            "remaining_total": len(remaining),
        }

    def replace_web_records(self, domain_name: str, new_web_records: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Atomically replace apex/www web records via setHosts while preserving MX/TXT/NS/subdomains."""
        clean = str(domain_name or "").strip().lower()
        existing = self.list_dns_records(clean).get("records") or []
        web_types = {"A", "CNAME", "URL", "URL301", "FRAME"}
        web_hosts = {"@", "", clean, "www", f"www.{clean}"}
        preserved = [
            r for r in existing
            if not (
                isinstance(r, dict)
                and str(r.get("type") or "").strip().upper() in web_types
                and (str(r.get("host") or r.get("name") or "@").strip().lower() or "@") in web_hosts
            )
        ]
        removed_count = len(existing) - len(preserved)
        merged = list(preserved) + [dict(rec) for rec in (new_web_records or [])]
        if not merged:
            raise RuntimeError("Namecheap setHosts requires at least one DNS record")
        self._push_all_hosts(clean, merged)
        return {
            "success": True,
            "provider": self.name,
            "domain_name": clean,
            "total_records": len(merged),
            "removed_count": removed_count,
        }

    def check_api_status(self) -> Dict[str, Any]:
        if not self.is_configured():
            return {"status": "not_configured", "message": "Namecheap credentials missing (user / key)"}
        try:
            params = self._base_params("namecheap.domains.check")
            params["DomainList"] = "example.com"
            resp = self._request_with_ip_retry("GET", params, timeout=20)
            root = ET.fromstring(resp.text)
            ns = "{http://api.namecheap.com/xml.response}"
            code = root.get("Status", "?")
            if code in ("SUCCESS", "OK"):
                return {"status": "ok", "message": "Namecheap API connected", "detail": f"API key + IP ({self._public_ip()}) valid"}
            errors = [err_elem.text.strip() for err_elem in root.iter(f"{ns}Error") if err_elem.text and err_elem.text.strip()]
            detail = errors[0] if errors else f"Status {code}"
            low = detail.lower()
            if "request ip" in low or "invalid request" in low:
                return {
                    "status": "invalid_key",
                    # BATCH-2: embed the detected public IP in the message so the
                    # operator knows exactly which IP to whitelist on the account.
                    "message": f"Public IP ({self._public_ip()}) not whitelisted in Namecheap API settings",
                    "detail": f"{detail[:80]} - add IP {self._public_ip()} in: Namecheap > Profile > Tools > API Access > Whitelisted IPs"
                }
            if "key" in low or "invalid" in low or "clientip" in low.replace(" ", "") or "whitelist" in low or "ip" in low:
                return {"status": "invalid_key", "message": "Namecheap configuration rejected", "detail": detail[:150]}
            return {"status": "error", "message": detail[:120]}
        except Exception as e:
            return {"status": "unreachable", "message": "Namecheap API unreachable", "detail": str(e)[:150]}

    def get_registrar_lock(self, domain_name: str) -> Optional[bool]:
        """namecheap.domains.getRegistrarLock: reads the actual transfer lock status."""
        params = self._base_params("namecheap.domains.getRegistrarLock")
        params["DomainName"] = str(domain_name).strip().lower()
        resp = self._request_with_ip_retry("GET", params, timeout=15)
        self._raise_for_status(resp)
        root = self._check_xml_errors(resp.text)
        ns = "{http://api.namecheap.com/xml.response}"
        el = root.find(f".//{ns}DomainGetRegistrarLockResult")
        if el is None:
            return None
        raw = str(el.get("RegistrarLockStatus") or "").strip().lower()
        if raw in ("true", "1", "yes"):
            return True
        if raw in ("false", "0", "no"):
            return False
        return None

    def set_transfer_lock(self, domain_name: str, is_locked: bool = True) -> Dict[str, Any]:
        """namecheap.domains.setRegistrarLock: locks or unlocks the outgoing transfer."""
        params = self._base_params("namecheap.domains.setRegistrarLock")
        params["DomainName"] = str(domain_name).strip().lower()
        params["LockAction"] = "LOCK" if is_locked else "UNLOCK"
        resp = self._request_with_ip_retry("POST", params, timeout=15)
        self._raise_for_status(resp)
        self._check_xml_errors(resp.text)
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "is_locked": bool(is_locked)
        }

    def get_tld_pricing(self, tld: str) -> Dict[str, Any]:
        """namecheap.users.getPricing: reads the official REGISTER / RENEW / TRANSFER fees of a TLD."""
        clean_tld = str(tld).strip().upper().lstrip(".")
        params = self._base_params("namecheap.users.getPricing")
        params["ProductType"] = "DOMAIN"
        params["ProductName"] = clean_tld
        resp = self._request_with_ip_retry("GET", params, timeout=20)
        self._raise_for_status(resp)
        root = self._check_xml_errors(resp.text)
        ns = "{http://api.namecheap.com/xml.response}"
        prices = {}
        for cat_el in root.findall(f".//{ns}ProductCategory"):
            cat_name = (cat_el.get("Name") or "").lower()
            for prod_el in cat_el.findall(f".//{ns}Product"):
                if (prod_el.get("Name") or "").upper() == clean_tld:
                    for p_el in prod_el.findall(f"{ns}Price"):
                        if str(p_el.get("Duration") or "") == "1":
                            try:
                                base_p = float(p_el.get("Price") or 0)
                                add_cost = float(p_el.get("AdditionalCost") or 0)
                                prices[cat_name] = round(base_p + add_cost, 2)
                            except ValueError:
                                pass
                            break
        return {
            "success": True,
            "provider": self.name,
            "tld": clean_tld.lower(),
            "registration_usd": prices.get("register"),
            "renewal_usd": prices.get("renew"),
            "transfer_usd": prices.get("transfer"),
            "pricing": prices
        }

    def check_availability(self, domain_name: str) -> Dict[str, Any]:
        params = self._base_params("namecheap.domains.check")
        params["DomainList"] = domain_name
        resp = self._request_with_ip_retry("GET", params, timeout=12)
        self._raise_for_status(resp)
        root = ET.fromstring(resp.text)
        ns = "{http://api.namecheap.com/xml.response}"
        result = root.find(f".//{ns}DomainCheckResult")
        available = False
        price_val = None
        if result is not None:
            available = (result.attrib.get("Available", "false").lower() == "true")
            raw_prem = result.attrib.get("PremiumRegistrationPrice")
            if raw_prem and float(raw_prem) > 0:
                price_val = float(raw_prem)
        return {
            "provider": self.name,
            "domain_name": domain_name,
            "available": available,
            "price_usd": price_val,
            "currency": "USD"
        }


# ==============================================================================
# 3. UNSTOPPABLE DOMAINS ADAPTER (User API)
# ==============================================================================

class UnstoppableOutsideAccountError(RuntimeError):
    """The domain is OUTSIDE the Unstoppable account (external no-transfer /
    lazy listing, or owned by another account). It must NEVER be masked as
    'already absent': there is no API listing id to cancel and the local
    mirror must not be wiped automatically - removal is manual on the
    Unstoppable dashboard (or force_local after the user confirms it).
    Subclass of RuntimeError: existing handlers keep working unchanged."""


class UnstoppableAdapter(BaseRegistrarAdapter):
    BASE_URL = "https://api.unstoppabledomains.com/mcp/v1/actions"
    CONSOLE_URL = "https://unstoppabledomains.com/manage"
    SUPPORTS_DNS_RECORD_BATCH: bool = True
    TRANSIENT_BACKOFF_SCHEDULE: Tuple[int, ...] = UD_TRANSIENT_BACKOFF_SCHEDULE
    _POST_TEARDOWN_LOCK_TTL_SECONDS: float = 180.0
    is_default_nameservers = staticmethod(is_unstoppable_default_nameservers)

    def __init__(self):
        super().__init__("Unstoppable Domains")
        self._recent_hosting_teardown: Dict[str, float] = {}

    @property
    def api_key(self) -> str:
        return os.getenv("UNSTOPPABLE_API_KEY", "").strip()

    def is_configured(self) -> bool:
        return bool(self.api_key) and self.api_key.startswith("ud_")

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

    def _action(self, action: str, payload: Dict[str, Any], timeout: int = 20) -> Dict[str, Any]:
        resp = requests.post(f"{self.BASE_URL}/{action}", headers=self._headers(), json=payload, timeout=timeout)
        if resp.status_code == 418:
            # WAF edge rejects the python-requests TLS fingerprint on
            # api.unstoppabledomains.com (418 empty body): transparent retry
            # via curl (system TLS + HTTP/2). Empirically confirmed 2026-11-20.
            return self._action_curl(action, payload, timeout)
        if resp.status_code == 401:
            raise RuntimeError("Unstoppable API key invalid (401). Regenerate it: Account Settings > Advanced > MCP API Key.")
        if resp.status_code == 403:
            raise RuntimeError("Access refused by the Unstoppable API (403).")
        if resp.status_code >= 400:
            raise RuntimeError(f"Unstoppable API error {resp.status_code}: {resp.text[:150]}")
        try:
            return resp.json() if resp.text else {}
        except Exception:
            return {}

    _curl_bin: Optional[str] = None

    @classmethod
    def _find_curl(cls) -> Optional[str]:
        """Locates the curl binary (Windows: built-in curl.exe; Linux: apt)."""
        if cls._curl_bin is not None:
            return cls._curl_bin or None
        import shutil as _sh
        for cand in ("curl.exe", "curl"):
            found = _sh.which(cand)
            if found:
                cls._curl_bin = found
                return found
        cls._curl_bin = ""
        return None

    def _action_curl(self, action: str, payload: Dict[str, Any], timeout: int = 20) -> Dict[str, Any]:
        """Same contract as _action but via curl (bypasses the WAF 418 block)."""
        import subprocess as _sp
        curl = self._find_curl()
        if not curl:
            raise RuntimeError(
                "Unstoppable API 418 (WAF) and curl not found: install curl (Windows includes it natively).")
        # The Bearer token must NEVER appear in the process command line
        # (visible via /proc/<pid>/cmdline, the process list or the audit
        # logs) - it is passed to curl via stdin with -K -.
        safe_key = str(self.api_key or "").replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "")
        curl_stdin_cfg = 'header = "Authorization: Bearer ' + safe_key + '"\n'
        cmd = [curl, "-s", "-w", "\n__HTTP_CODE__:%{http_code}",
               "-X", "POST", f"{self.BASE_URL}/{action}",
               "-K", "-",
               "-H", "Content-Type: application/json",
               "--data", json.dumps(payload),
               "--max-time", str(max(10, int(timeout)))]
        try:
            p = _sp.run(cmd, input=curl_stdin_cfg, capture_output=True, text=True,
                        timeout=int(timeout) + 15)
        except Exception as e:
            raise RuntimeError(f"Unstoppable curl fallback: {str(e)[:120]}")
        out = p.stdout or ""
        body, sep, code_s = out.rpartition("__HTTP_CODE__:")
        if not sep:
            body, code_s = out, ""
        try:
            code = int(code_s.strip() or 0)
        except ValueError:
            code = 0
        body = body.strip()
        if p.returncode != 0 and not body:
            raise RuntimeError(f"Unstoppable curl HTTP fail rc={p.returncode}: {(p.stderr or '')[:120]}")
        if code == 401:
            raise RuntimeError("Unstoppable API key invalid (401). Regenerate it: Account Settings > Advanced > MCP API Key.")
        if code == 403:
            raise RuntimeError("Access refused by the Unstoppable API (403).")
        if code >= 400 or (code == 0 and p.returncode != 0):
            raise RuntimeError(f"Unstoppable API error {code or p.returncode}: {body[:150] or (p.stderr or '')[:150]}")
        try:
            return json.loads(body) if body else {}
        except Exception:
            raise RuntimeError(f"Unstoppable API (curl) non-JSON response: {body[:150]}")

    def _action_retry(self, action: str, payload: Dict[str, Any], tries: int = 4, pause: int = 10, timeout: int = 20) -> Dict[str, Any]:
        """_action + bounded retry on transient concurrent/operation-in-progress errors."""
        last: Optional[RuntimeError] = None
        for i in range(max(1, int(tries))):
            try:
                return self._action(action, payload, timeout=timeout)
            except RuntimeError as e:
                last = e
                if i < int(tries) - 1 and is_ud_concurrent_error(e):
                    self._sleep_backoff(i)
                    continue
                raise
        raise last

    def _mark_hosting_teardown(self, domain_name: str) -> None:
        clean = str(domain_name or "").strip().lower()
        if clean:
            self._recent_hosting_teardown[clean] = time.monotonic()

    def _has_recent_hosting_teardown(self, domain_name: str) -> bool:
        clean = str(domain_name or "").strip().lower()
        ts = self._recent_hosting_teardown.get(clean)
        if ts is None:
            return False
        if (time.monotonic() - ts) <= self._POST_TEARDOWN_LOCK_TTL_SECONDS:
            return True
        self._recent_hosting_teardown.pop(clean, None)
        return False

    @staticmethod
    def _sleep_backoff(attempt_idx: int, schedule: Tuple[int, ...] = UD_TRANSIENT_BACKOFF_SCHEDULE) -> None:
        if os.environ.get("CRM_TEST_MODE") == "1":
            return
        if not schedule:
            return
        idx = max(0, min(int(attempt_idx), len(schedule) - 1))
        delay = float(schedule[idx])
        if delay > 0:
            time.sleep(delay)

    @staticmethod
    def _extract_results_error(
        data: Any,
        *,
        benign_tokens: Tuple[str, ...] = ("NO_CHANGE",),
        require_results: bool = True,
    ) -> Optional[str]:
        if not isinstance(data, dict):
            return "Operation refused" if require_results else None
        results = data.get("results")
        if isinstance(results, list) and results:
            for r in results:
                item = r if isinstance(r, dict) else {}
                if not item.get("success"):
                    err = str(item.get("error") or "Operation refused")
                    if any(tok in err for tok in benign_tokens):
                        continue
                    return err
            return None
        if not require_results:
            return None
        return str(data.get("error") or "Operation refused")

    def _wait_default_ns_ready(self, domain_name: str) -> None:
        if os.environ.get("CRM_TEST_MODE") == "1":
            return
        for i in range(4):
            try:
                ns_info = self.list_nameservers(domain_name)
                if isinstance(ns_info, dict) and ns_info.get("is_using_default"):
                    return
            except Exception:
                pass
            self._sleep_backoff(i)

    def _maybe_autoheal_default_ns(self, domain_name: str, err_msg: Any, already_healed: bool) -> bool:
        if already_healed or not is_ud_set_default_hint(err_msg):
            return False
        try:
            ns_info = self.list_nameservers(domain_name)
        except Exception:
            return False
        cur_ns = ns_info.get("nameservers") if isinstance(ns_info, dict) else None
        if not is_unstoppable_default_nameservers(cur_ns):
            return False
        self.reset_nameservers_to_default(domain_name)
        self._wait_default_ns_ready(domain_name)
        return True

    def _execute_ud_mutation(
        self,
        action: str,
        payload: Dict[str, Any],
        *,
        domain_name: str,
        retry_hosting_lock: bool = False,
        allow_default_ns_heal: bool = True,
        benign_tokens: Tuple[str, ...] = ("NO_CHANGE",),
        require_results: bool = True,
        max_retries: int = 4,
        timeout: int = 20,
    ) -> Dict[str, Any]:
        healed_ns = False
        post_teardown = bool(retry_hosting_lock or self._has_recent_hosting_teardown(domain_name))
        attempt = 0
        while True:
            try:
                data = self._action(action, payload, timeout=timeout)
            except RuntimeError as e:
                if allow_default_ns_heal and self._maybe_autoheal_default_ns(domain_name, str(e), healed_ns):
                    healed_ns = True
                    continue
                if attempt < max_retries and (
                    is_ud_concurrent_error(e) or (post_teardown and is_ud_post_teardown_lock_error(e))
                ):
                    self._sleep_backoff(attempt)
                    attempt += 1
                    continue
                setattr(e, "_ud_retries_exhausted", True)
                if healed_ns:
                    setattr(e, "_ud_default_ns_healed", True)
                raise

            err = self._extract_results_error(
                data, benign_tokens=benign_tokens, require_results=require_results
            )
            if err is None:
                return data if isinstance(data, dict) else {}
            if allow_default_ns_heal and self._maybe_autoheal_default_ns(domain_name, err, healed_ns):
                healed_ns = True
                continue
            if attempt < max_retries and (
                is_ud_concurrent_error(err) or (post_teardown and is_ud_post_teardown_lock_error(err))
            ):
                self._sleep_backoff(attempt)
                attempt += 1
                continue
            exc = RuntimeError(f"Unstoppable: {err}")
            setattr(exc, "_ud_retries_exhausted", True)
            if healed_ns:
                setattr(exc, "_ud_default_ns_healed", True)
            raise exc

    @staticmethod
    def _normalize_value(record_type: str, value: str) -> str:
        """Validated workaround: the Unstoppable API requires the priority in the MX value
        (e.g. '10 mailserver.purelymail.com') - an MX without a numeric prefix is rejected."""
        val = str(value).strip()
        if str(record_type or '').upper() == 'MX':
            head, _, _rest = val.partition(' ')
            if not (head.strip().isdigit() and _rest):
                val = '10 ' + val
        return val

    def get_domain_info(self, domain_name: str) -> Dict[str, Any]:
        data = self._action("ud_domain_get", {"domains": [domain_name]})
        for d in data.get("domains", []):
            if d.get("domain", "").lower() == domain_name.lower():
                if not d.get("found"):
                    raise UnstoppableOutsideAccountError(
                        f"{domain_name} is outside this account - external Unstoppable domain "
                        f"(no API listing to cancel; removal is manual on the Unstoppable dashboard).")
                lifecycle = d.get("lifecycle") or {}
                dns = d.get("dns") or {}
                ns_info = dns.get("nameservers") or {}
                flags = d.get("flags") or {}
                exp_raw = lifecycle.get("expiresAt") or ""
                return {
                    "success": True,
                    "provider": self.name,
                    "domain_name": domain_name,
                    "expiration_date": str(exp_raw)[:10] if exp_raw else None,
                    "nameservers": ns_info.get("nameservers") or [],
                    "ns_mode": ns_info.get("status"),
                    "auto_renew": bool(((lifecycle.get("autoRenewal") or {}).get("status")) == "active"),
                    "transfer_locked": (flags.get("DNS_TRANSFER_OUT") or {}).get("status") == "DISABLED",
                    "listing": (d.get("marketplace") or {}).get("listing")
                }
        raise RuntimeError(f"Domain {domain_name} absent from the Unstoppable response.")

    def list_portfolio_domains(self) -> List[Dict[str, Any]]:
        """DNS domains actually REGISTERED in the UD account (paginated
        ud_portfolio_list). Entries flagged isExternallyOwned are excluded:
        they are external no-transfer marketplace listings (list for sale
        without transferring in) whose zone is delegated elsewhere - they
        must never be stamped as Unstoppable-registered domains by the
        registrar import (which sets domains.registrar = adapter name)."""
        if not self.is_configured():
            return []
        out = []
        seen = set()
        offset = 0
        max_pages = 100  # anti-infinite-loop guard (50 domains per page)
        while offset <= 5000:
            payload: Dict[str, Any] = {"registryType": "dns", "offset": offset}
            data = self._action("ud_portfolio_list", payload, timeout=20)
            items = (data.get("domains") or []) if isinstance(data, dict) else []
            for d in items:
                name = (d.get("name") or d.get("domain") or "").strip().lower()
                if not name or name in seen:
                    continue
                if d.get("isExternallyOwned"):
                    # External (no-transfer) listing: the domain is NOT
                    # registered at Unstoppable - keep its real registrar.
                    continue
                seen.add(name)
                exp_raw = (d.get("expiresAt") or (d.get("lifecycle") or {}).get("expiresAt") or "")
                out.append({
                    "domain_name": name,
                    "registrar": self.name,
                    "expiration_date": str(exp_raw)[:10] if exp_raw else None,
                    "nameservers": [],
                    "auto_renew": False,
                })
            pagination = (data.get("pagination") or {}) if isinstance(data, dict) else {}
            if not items or not pagination.get("hasMore"):
                break
            nxt = pagination.get("nextOffset")
            if nxt is None:
                nxt = offset + 50
            try:
                nxt = int(nxt)
            except (TypeError, ValueError):
                break
            if nxt <= offset:
                break  # the server no longer progresses: safety stop
            offset = nxt
        return out

    # =========================================================================
    # MARKETPLACE (User API) - list / relist / cancel + mirror reads
    # =========================================================================
    # The User API shares the ud_ key of the registrar (same base
    # https://api.unstoppabledomains.com/mcp/v1/actions). The listing is WITHOUT
    # TXT or transfer: the domain must exist in the Unstoppable account.
    # Prices are in cents (USD) on the API side.

    @staticmethod
    def _parse_listing(raw: Any) -> Optional[Dict[str, Any]]:
        """Normalizes a raw marketplace.listing object ->
        {id, status, price_usd, min_offer_usd, active, raw}. None if no listing."""
        if not isinstance(raw, dict):
            return None
        lid = raw.get("id") or raw.get("listingId")
        try:
            lid = int(lid) if lid is not None else None
        except (TypeError, ValueError):
            lid = None
        status = str(raw.get("status") or raw.get("state") or "").lower()
        pc = raw.get("priceInCents")
        if pc is None:
            for k in ("buyNowPriceInCents", "buyNowPrice", "price"):
                if raw.get(k) is not None:
                    pc = raw.get(k)
                    break
        price_usd: Optional[float] = None
        if pc is not None:
            try:
                price_usd = round(float(pc) / 100.0, 2)
            except (TypeError, ValueError):
                price_usd = None
        settings = raw.get("listingSettings") if isinstance(raw.get("listingSettings"), dict) else {}
        min_cents = settings.get("minOfferAmountInCents")
        if min_cents is None:
            min_cents = raw.get("minOfferAmountInCents")
        min_offer_usd: Optional[float] = None
        if min_cents is not None:
            try:
                min_offer_usd = round(float(min_cents) / 100.0, 2)
            except (TypeError, ValueError):
                min_offer_usd = None
        active = status in ("", "open", "active", "listed", "live", "published", "approved")
        return {
            "id": lid, "status": status, "price_usd": price_usd,
            "min_offer_usd": min_offer_usd, "active": active, "raw": raw,
        }

    @staticmethod
    def _check_batch_result(data: Any) -> Dict[str, Any]:
        """Defensive reading of UD write responses (results[] per object or
        success/error at the top level). Raises RuntimeError if the API refuses."""
        if not isinstance(data, dict):
            return {}
        results = data.get("results")
        if isinstance(results, list) and results:
            r = results[0]
            if isinstance(r, dict) and (r.get("success") is False or r.get("error")):
                raise RuntimeError(
                    f"Unstoppable marketplace: {r.get('error') or r.get('message') or 'operation refused'}")
        if data.get("success") is False or data.get("error"):
            raise RuntimeError(
                f"Unstoppable marketplace: {data.get('error') or data.get('message') or 'operation refused'}")
        return data

    def get_domain_listing(self, domain_name: str) -> Optional[Dict[str, Any]]:
        """Marketplace listing of the domain (None if present in the account but
        not listed). Raises RuntimeError if the domain is outside the UD account."""
        data = self._action("ud_domain_get", {"domains": [domain_name]}, timeout=20)
        for d in (data.get("domains") or []) if isinstance(data, dict) else []:
            if (d.get("domain") or "").lower() == domain_name.lower():
                if not d.get("found"):
                    raise UnstoppableOutsideAccountError(
                        f"{domain_name} is outside this account - external Unstoppable domain "
                        f"(no API listing to cancel; removal is manual on the Unstoppable dashboard).")
                mp = d.get("marketplace") if isinstance(d.get("marketplace"), dict) else {}
                return self._parse_listing(mp.get("listing"))
        raise RuntimeError(f"Domain {domain_name} absent from the Unstoppable response.")

    def batch_get_domain_listings(self, domain_names: List[str]) -> Dict[str, Optional[Dict[str, Any]]]:
        """Listings of the UD account domains in bulk (chunks of 50, ud_domain_get).
        Domains absent from the UD account are simply absent from the result."""
        out: Dict[str, Optional[Dict[str, Any]]] = {}
        names = [str(n).strip().lower() for n in domain_names if str(n or "").strip()]
        for i in range(0, len(names), 50):
            chunk = names[i:i + 50]
            data = self._action("ud_domain_get", {"domains": chunk}, timeout=25)
            for d in (data.get("domains") or []) if isinstance(data, dict) else []:
                nm = (d.get("domain") or "").strip().lower()
                if not nm or not d.get("found"):
                    continue
                mp = d.get("marketplace") if isinstance(d.get("marketplace"), dict) else {}
                out[nm] = self._parse_listing(mp.get("listing"))
        return out

    def list_portfolio_listings(self) -> List[Dict[str, Any]]:
        """The whole DNS portfolio of the UD account + marketplace listing of each
        domain. Pagination by OFFSET (real API shape: hasMore/nextOffset,
        50 per page). The listing is in item['listing'] (or item['marketplace']['listing'])."""
        if not self.is_configured():
            return []
        out: List[Dict[str, Any]] = []
        seen = set()
        offset = 0
        while offset <= 5000:  # garde-fou anti-boucle infinie
            payload: Dict[str, Any] = {"registryType": "dns", "offset": offset}
            data = self._action("ud_portfolio_list", payload, timeout=20)
            items = (data.get("domains") or []) if isinstance(data, dict) else []
            for d in items:
                name = (d.get("name") or d.get("domain") or "").strip().lower()
                if not name or name in seen:
                    continue
                seen.add(name)
                listing = d.get("listing")
                if listing is None and isinstance(d.get("marketplace"), dict):
                    listing = d["marketplace"].get("listing")
                out.append({
                    "domain_name": name,
                    "listing": self._parse_listing(listing),
                })
            pagination = (data.get("pagination") or {}) if isinstance(data, dict) else {}
            if not items or not pagination.get("hasMore"):
                break
            nxt = pagination.get("nextOffset")
            if nxt is None:
                nxt = offset + 50
            try:
                nxt = int(nxt)
            except (TypeError, ValueError):
                break
            if nxt <= offset:
                break  # the server no longer progresses: safety stop
            offset = nxt
        return out

    def create_marketplace_listing(self, domain_name: str, price_usd: float,
                                   min_offer_usd: Optional[float] = None) -> Dict[str, Any]:
        """Lists a domain for sale (ud_listing_create). price_usd=0 -> offers only."""
        entry: Dict[str, Any] = {
            "domainName": domain_name,
            "priceInCents": int(round(float(price_usd or 0) * 100)),
            # NB: isEmailAliasUsed absent from the live schema (rejected by
            # strict "unrecognized_keys" validation - docs lagging).
            "listingSettings": {"isOfferFeatureEnabled": True},
        }
        if min_offer_usd:
            entry["listingSettings"]["minOfferAmountInCents"] = int(round(float(min_offer_usd) * 100))
        data = self._action("ud_listing_create", {"domains": [entry]}, timeout=25)
        return self._check_batch_result(data)

    def create_external_marketplace_listing(self, domain_name: str, price_usd: float,
                                            min_offer_usd: Optional[float] = None) -> Dict[str, Any]:
        """Lists a domain that is OUTSIDE the UD account for sale on the UD
        marketplace (list-for-sale-without-transferring flow, 3% commission).
        Calls ud_listing_create directly WITHOUT the ud_domain_get portfolio
        precheck: UD creates a lazy listing that is activated once the
        ownership verification TXT record is detected on the authoritative
        DNS of the domain. Never raises for a per-domain API refusal - the
        outcome is returned as data:
        {success, listing_id, status, is_lazy, signature_required, error}."""
        entry: Dict[str, Any] = {
            "domainName": domain_name,
            "priceInCents": int(round(float(price_usd or 0) * 100)),
            "listingSettings": {"isOfferFeatureEnabled": True},
        }
        if min_offer_usd:
            entry["listingSettings"]["minOfferAmountInCents"] = int(round(float(min_offer_usd) * 100))
        data = self._action("ud_listing_create", {"domains": [entry]}, timeout=25)
        out: Dict[str, Any] = {
            "success": False, "listing_id": None, "status": None, "is_lazy": False,
            "signature_required": False, "error": None,
        }
        if not isinstance(data, dict):
            out["error"] = "Unstoppable API: unexpected response shape"
            return out
        out["signature_required"] = bool(data.get("signatureRequired"))
        results = data.get("results")
        if isinstance(results, list) and results:
            r = results[0] if isinstance(results[0], dict) else {}
            if r.get("success") is False or r.get("error"):
                out["error"] = r.get("error") or r.get("message") or "operation refused"
                return out
            out["success"] = True
            lid = r.get("listingId")
            try:
                out["listing_id"] = int(lid) if lid is not None else None
            except (TypeError, ValueError):
                out["listing_id"] = None
            out["status"] = str(r.get("status") or "").lower() or None
            out["is_lazy"] = bool(r.get("isLazy"))
            return out
        if data.get("success") is False or data.get("error"):
            out["error"] = data.get("error") or data.get("message") or "operation refused"
            return out
        out["success"] = True
        return out

    def update_marketplace_listing(self, listing_id: int, price_usd: Optional[float] = None,
                                   min_offer_usd: Optional[float] = None) -> Dict[str, Any]:
        """Updates an existing listing (ud_listing_update)."""
        entry: Dict[str, Any] = {"id": int(listing_id)}
        if price_usd is not None:
            entry["priceInCents"] = int(round(float(price_usd) * 100))
        settings: Dict[str, Any] = {"isOfferFeatureEnabled": True}
        if min_offer_usd is not None:
            settings["minOfferAmountInCents"] = int(round(float(min_offer_usd) * 100))
        entry["listingSettings"] = settings
        data = self._action("ud_listing_update", {"listings": [entry]}, timeout=25)
        return self._check_batch_result(data)

    def cancel_marketplace_listing(self, listing_id: int) -> Dict[str, Any]:
        """Cancels a listing (ud_listing_cancel)."""
        data = self._action("ud_listing_cancel", {"listingIds": [int(listing_id)]}, timeout=25)
        return self._check_batch_result(data)

    def list_offers(self, domain_name: Optional[str] = None) -> Dict[str, Any]:
        """Offers received (ud_offers_list) - read only."""
        payload: Dict[str, Any] = {}
        if domain_name:
            payload["domainName"] = domain_name
        data = self._action("ud_offers_list", payload, timeout=20)
        return data if isinstance(data, dict) else {}

    def check_marketplace_api_status(self) -> Dict[str, Any]:
        """Read-only probe of the UD account (portfolio page 1)."""
        if not self.is_configured():
            return {"status": "not_configured",
                    "message": "UNSTOPPABLE_API_KEY missing or malformed (must start with ud_)"}
        try:
            data = self._action("ud_portfolio_list", {"registryType": "dns"}, timeout=15)
            n = len(data.get("domains") or []) if isinstance(data, dict) else 0
            return {"status": "ok",
                    "message": "Unstoppable User API connected (marketplace)",
                    "detail": f"{n} domain(s) on portfolio page 1"}
        except Exception as e:
            return {"status": "error", "message": str(e)[:140]}

    def list_nameservers(self, domain_name: str) -> Dict[str, Any]:
        data = self._action("ud_dns_nameservers_list", {"domain": domain_name})
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "nameservers": data.get("nameservers", []),
            "is_using_default": bool(data.get("isUsingDefaultNameservers"))
        }

    def set_nameservers(self, domain_name: str, nameservers: List[str]) -> Dict[str, Any]:
        if is_unstoppable_default_nameservers(nameservers):
            return self.reset_nameservers_to_default(domain_name)
        data = self._execute_ud_mutation(
            "ud_dns_nameservers_set_custom",
            {"domains": [{"name": domain_name, "nameservers": nameservers}]},
            domain_name=domain_name,
            allow_default_ns_heal=False,
        )
        results = data.get("results") or []
        r0 = results[0] if results and isinstance(results[0], dict) else {}
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "nameservers": r0.get("nameservers", nameservers),
            "operation_id": r0.get("operationId"),
        }

    def reset_nameservers_to_default(self, domain_name: str) -> Dict[str, Any]:
        data = self._execute_ud_mutation(
            "ud_dns_nameservers_set_default",
            {"domains": [{"name": domain_name}]},
            domain_name=domain_name,
            allow_default_ns_heal=False,
        )
        results = data.get("results") or []
        r0 = results[0] if results and isinstance(results[0], dict) else {}
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "nameservers": r0.get("nameservers") or list(UNSTOPPABLE_DEFAULT_NAMESERVERS),
            "operation_id": r0.get("operationId"),
        }

    # --- Native URL Forwarding (ud_dns_hosting_add) - discovered in production 2026-11-07 ---
    # REDIRECT_301: 301 with a valid SNI certificate served by the Unstoppable LB
    # (34.68.218.70). The hosting engine AUTOMATICALLY configures the A @ (replaces the
    # previous one, including a dead IP) and the www (replaces the CNAME with A www).
    # Operations are SERIALIZED per domain (CONCURRENT_OPERATION lock):
    # apex first, then www, with a long retry budget on "operation in progress".
    # Valid payload: {"domains": [{"name", "type": "REDIRECT_301", "targetUrl",
    # ("subName": "www"))]} - the apex omits subName (the value "@" is rejected).

    def set_redirect_301(self, domain_name: str, target_url: str) -> Dict[str, Any]:
        out = {'apex': None, 'www': None}
        post_teardown = self._has_recent_hosting_teardown(domain_name)
        healed_ns = False
        for is_www in (False, True):
            item = {'name': domain_name, 'type': 'REDIRECT_301', 'targetUrl': target_url}
            if is_www:
                item['subName'] = 'www'
            key = 'www' if is_www else 'apex'
            attempt = 0
            while True:
                try:
                    data = self._action('ud_dns_hosting_add', {'domains': [item]})
                except RuntimeError as e:
                    if self._maybe_autoheal_default_ns(domain_name, str(e), healed_ns):
                        healed_ns = True
                        continue
                    if attempt < 4 and (
                        is_ud_concurrent_error(e) or (post_teardown and is_ud_post_teardown_lock_error(e))
                    ):
                        self._sleep_backoff(attempt)
                        attempt += 1
                        continue
                    out[key] = {'error': str(e)[:200]}
                    break
                results = data.get("results", [])
                if results and results[0].get("success"):
                    out[key] = results[0].get("config") or {'ok': True}
                    break
                err = str((results[0].get("error") if results else None) or "Operation refused")
                if 'NO_CHANGE' in err:
                    out[key] = {'ok': True, 'no_change': True}
                    break
                if self._maybe_autoheal_default_ns(domain_name, err, healed_ns):
                    healed_ns = True
                    continue
                if attempt < 4 and (
                    is_ud_concurrent_error(err) or (post_teardown and is_ud_post_teardown_lock_error(err))
                ):
                    self._sleep_backoff(attempt)
                    attempt += 1
                    continue
                out[key] = {'error': err[:200]}
                break
            if out[key] is None:
                out[key] = {'error': 'Concurrent operation in progress: domain still busy '
                                     '(retry budget exhausted after 5 attempts)'}
        return {'success': True, 'provider': self.name, 'domain_name': domain_name,
                'target_url': target_url, **out}

    def get_redirect_301(self, domain_name: str) -> Dict[str, Any]:
        try:
            data = self._action('ud_dns_hosting_list', {'domain': domain_name})
        except Exception:
            return {'success': True, 'provider': self.name, 'configs': []}
        return {'success': True, 'provider': self.name, 'configs': data.get("configs") or []}

    def list_dns_hosting(self, domain_name: str) -> Dict[str, Any]:
        """List active Unstoppable DNS hosting configurations (REDIRECT_301 / LISTING_PAGE)."""
        data = self._action('ud_dns_hosting_list', {'domain': domain_name})
        return {'success': True, 'provider': self.name, 'domain_name': domain_name, 'configs': data.get("configs") or []}

    def remove_dns_hosting(self, domain_name: str, sub_name: Optional[str] = None, delete_all: bool = True) -> Dict[str, Any]:
        """Remove active Unstoppable DNS hosting entries before switching lander/records.

        Sends the OFFICIAL bulk JSON schema of /mcp/v1/actions/ud_dns_hosting_remove:
          - delete_all=True : {"domains": [{"name": dom, "deleteAll": True}],
                              "confirmDeleteAll": True}
          - delete_all=False: {"domains": [{"name": dom, "subName": sub_name}]}
            (subName is included ONLY when sub_name is provided and delete_all is False)
        Inspects the bulk response, per-domain `results` FIRST: the benign
        NO_CHANGE / NOT_FOUND errors never block (success stays True even with
        failureCount=1), any other per-domain error is surfaced verbatim, and
        the aggregate `bulk failureCount=<n>` is only a fallback when results
        carried no detailed error. Returns success: False on any real failure -
        Fail Loud is handled by the caller (blocking_lock), never swallowed."""
        item: Dict[str, Any] = {'name': domain_name}
        if bool(delete_all):
            item['deleteAll'] = True
        elif sub_name is not None and str(sub_name).strip():
            item['subName'] = str(sub_name).strip()
        payload: Dict[str, Any] = {'domains': [item]}
        if bool(delete_all):
            payload['confirmDeleteAll'] = True

        healed_ns = False
        attempt = 0
        data: Dict[str, Any] = {}
        bad_err: Optional[str] = None
        while True:
            try:
                raw_data = self._action('ud_dns_hosting_remove', payload)
            except Exception as exc:
                if self._maybe_autoheal_default_ns(domain_name, str(exc), healed_ns):
                    healed_ns = True
                    continue
                if attempt < 4 and is_ud_concurrent_error(exc):
                    self._sleep_backoff(attempt)
                    attempt += 1
                    continue
                return {'success': False, 'provider': self.name, 'domain_name': domain_name,
                        'removed': False, 'error': str(exc)[:240], 'raw': {}}
            data = raw_data if isinstance(raw_data, dict) else {}
            try:
                fail_count = int(data.get('failureCount') or 0)
            except (TypeError, ValueError):
                fail_count = 0
            bad_err = None
            saw_detailed = False
            results = data.get('results')
            if isinstance(results, list) and results:
                for r in results:
                    r = r or {}
                    if not r.get('success') or r.get('error'):
                        err = str(r.get('error') or 'Operation refused')
                        saw_detailed = True
                        if 'NO_CHANGE' not in err and 'NOT_FOUND' not in err:
                            bad_err = err
                            break
            # Fallback ONLY when results carried no per-domain detail at all;
            # benign-only results (NO_CHANGE / NOT_FOUND) keep success True even
            # with failureCount>0.
            if bad_err is None and not saw_detailed and fail_count > 0:
                bad_err = f'bulk failureCount={fail_count}'
            if bad_err is not None:
                if self._maybe_autoheal_default_ns(domain_name, bad_err, healed_ns):
                    healed_ns = True
                    continue
                if attempt < 4 and is_ud_concurrent_error(bad_err):
                    self._sleep_backoff(attempt)
                    attempt += 1
                    continue
            break
        if bad_err is not None:
            return {'success': False, 'provider': self.name, 'domain_name': domain_name,
                    'removed': False, 'error': f'Unstoppable hosting remove: {str(bad_err)[:200]}', 'raw': data}
        self._mark_hosting_teardown(domain_name)
        return {'success': True, 'provider': self.name, 'domain_name': domain_name, 'removed': True, 'raw': data}

    def set_listing_page(self, domain_name: str) -> Dict[str, Any]:
        """Enable Unstoppable native LISTING_PAGE hosting with auto SSL."""
        try:
            data = self._execute_ud_mutation(
                'ud_dns_hosting_add',
                {'domains': [{'name': domain_name, 'type': 'LISTING_PAGE'}]},
                domain_name=domain_name,
                retry_hosting_lock=True,
                allow_default_ns_heal=True,
                require_results=False,
            )
        except RuntimeError as e:
            msg = str(e)
            if msg.startswith("Unstoppable: "):
                raise RuntimeError(f"Unstoppable LISTING_PAGE: {msg[len('Unstoppable: '):]}") from e
            raise
        return {'success': True, 'provider': self.name, 'domain_name': domain_name, 'type': 'LISTING_PAGE', 'raw': data}

    def add_dns_record(
        self,
        domain_name: str,
        record_type: str,
        host: str,
        value: str,
        ttl: int = 300,
        *,
        retry_hosting_lock: bool = False,
    ) -> Dict[str, Any]:
        ttl = max(60, min(int(ttl or 300), 86400))
        sub = "@" if (not host or host == "@") else host
        value = self._normalize_value(record_type, value)
        try:
            existing = self.list_dns_records(domain_name).get("records") or []
            for rec in existing:
                if (rec.get("type") or "").upper() == record_type.upper() and (rec.get("subName") or "@") == sub:
                    vals = rec.get("values") if isinstance(rec.get("values"), list) else [rec.get("value")]
                    if str(value) in [str(v) for v in vals if v is not None]:
                        return {"success": True, "provider": self.name, "already_present": True}
        except Exception:
            pass

        data = self._execute_ud_mutation(
            "ud_dns_record_add",
            {
                "records": [{
                    "domain": domain_name,
                    "type": record_type.upper(),
                    "subName": sub,
                    "values": [value],
                    "ttl": ttl
                }],
                "upsertMode": "append"
            },
            domain_name=domain_name,
            retry_hosting_lock=retry_hosting_lock,
            allow_default_ns_heal=True,
        )
        results = data.get("results") or []
        r0 = results[0] if results and isinstance(results[0], dict) else {}
        return {"success": True, "provider": self.name, "operation_id": r0.get("operationId")}

    def add_dns_records_batch(
        self,
        domain_name: str,
        records: List[Dict[str, Any]],
        *,
        retry_hosting_lock: bool = False,
    ) -> Dict[str, Any]:
        """Validated workaround: push of N records in ONE SINGLE call ud_dns_record_add (upsertMode=append).
        `records`: list of {'type', 'host', 'value', 'ttl'?}.
        After an NS reset, the UD operation stays locked for several minutes - a single grouped call
        with retry 'operation in progress' divides the wait time by the number of records
        (measured in production: 12 records in 1 call, first attempt)."""
        payload_records = []
        for r in records or []:
            rtype = str((r or {}).get("type") or "").upper()
            if not rtype:
                continue
            payload_records.append({
                "domain": domain_name,
                "type": rtype,
                "subName": "@" if (not (r.get("host")) or r.get("host") == "@") else str(r.get("host")),
                "values": [self._normalize_value(rtype, r.get("value"))],
                "ttl": max(60, min(int(r.get("ttl") or 300), 86400)),
            })
        if not payload_records:
            return {"success": True, "provider": self.name, "skipped": True}
        data = self._execute_ud_mutation(
            "ud_dns_record_add",
            {
                "records": payload_records,
                "upsertMode": "append"
            },
            domain_name=domain_name,
            retry_hosting_lock=retry_hosting_lock,
            allow_default_ns_heal=True,
        )
        results = data.get("results") or []
        r0 = results[0] if results and isinstance(results[0], dict) else {}
        return {
            "success": True,
            "provider": self.name,
            "count": len(payload_records),
            "operation_id": r0.get("operationId"),
        }

    def list_dns_records(self, domain_name: str) -> Dict[str, Any]:
        data = self._action("ud_dns_records_list", {"domain": domain_name})
        raw_records = data.get("records", [])
        normalized = []
        for r in raw_records:
            if not isinstance(r, dict):
                continue
            vals = r.get("values")
            if not isinstance(vals, list) or not vals:
                vals = [r.get("value") or ""]
            rec_id = str(r.get("id") or r.get("recordId") or "")
            # A UD record can be MULTI-VALUE (e.g. TXT @ with 6-11 values[]):
            # we emit one normalized entry per value so the UI and the validators
            # see 100% of the values (historical bug: only values[0] was exposed).
            for v in vals:
                normalized.append({
                    **r,
                    "type": str(r.get("type") or "").upper(),
                    "host": r.get("subName") or r.get("name") or "@",
                    "value": v,
                    "_record_id": rec_id,
                    "_multi": len(vals) > 1
                })
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "records": normalized,
            "dns_status": data.get("dnsStatus")
        }

    def remove_dns_record(
        self,
        domain_name: str,
        record_type: str,
        host: str,
        value: str,
        *,
        retry_hosting_lock: bool = False,
    ) -> Dict[str, Any]:
        listed = self.list_dns_records(domain_name)
        rec_type = record_type.upper()
        sub = "@" if (not host or host == "@") else str(host)
        match = None
        for rec in listed.get("records", []):
            if (rec.get("type") or "").upper() != rec_type:
                continue
            rec_sub = rec.get("subName") or rec.get("host") or rec.get("name") or "@"
            if rec_sub != sub:
                continue
            vals = rec.get("values")
            if isinstance(vals, str):
                vals = [vals]
            elif not isinstance(vals, list):
                vals = [rec.get("value")]
            if any(str(v) == str(value) for v in vals if v is not None):
                match = rec
                break
        if not match:
            return {"success": True, "provider": self.name, "removed": False}
        rec_id = str(match.get("_record_id") or match.get("id") or match.get("recordId"))
        vals = match.get("values")
        if isinstance(vals, str):
            vals = [vals]
        elif not isinstance(vals, list):
            vals = [match.get("value")]
        all_vals = [str(v) for v in vals if v is not None]
        remaining = [v for v in all_vals if v != str(value)]
        if remaining:
            # MULTI-VALUE record: NEVER delete the whole record (that would
            # erase ALL values of the record). We replace the SET of values in
            # ONE single atomic operation (upsertMode='replace') - proven in production
            # 2026-11-07: without delete+re-add, no loss window if an operation
            # is running concurrently.
            # NB: the values are re-injected WITHOUT outer quotes; the UD API
            # re-quotes itself (canonical format preserved).
            def _unquote(v):
                s = str(v).strip()
                if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
                    return s[1:-1]
                return s
            ttl = match.get("ttl") or 300
            data = self._execute_ud_mutation(
                "ud_dns_record_add",
                {
                    "records": [{"domain": domain_name, "type": rec_type, "subName": sub,
                                 "values": [_unquote(v) for v in remaining],
                                 "ttl": max(60, min(int(ttl or 300), 86400))}],
                    "upsertMode": "replace"
                },
                domain_name=domain_name,
                retry_hosting_lock=retry_hosting_lock,
                allow_default_ns_heal=True,
                benign_tokens=("NO_CHANGE", "NOT_FOUND"),
            )
            results = data.get("results") or []
            r0 = results[0] if results and isinstance(results[0], dict) else {}
            return {
                "success": True,
                "provider": self.name,
                "removed": True,
                "mode": "multi_value_replaced",
                "remaining_values": remaining,
                "operation_id": r0.get("operationId"),
            }
        data = self._execute_ud_mutation(
            "ud_dns_record_remove",
            {"records": [{"domain": domain_name, "recordId": rec_id}]},
            domain_name=domain_name,
            retry_hosting_lock=retry_hosting_lock,
            allow_default_ns_heal=True,
            benign_tokens=("NO_CHANGE", "NOT_FOUND"),
        )
        results = data.get("results") or []
        r0 = results[0] if results and isinstance(results[0], dict) else {}
        return {"success": True, "provider": self.name, "operation_id": r0.get("operationId")}

    def check_availability(self, domain_name: str) -> Dict[str, Any]:
        try:
            data = self._action("ud_domains_search", {"query": domain_name, "limit": 1})
        except RuntimeError:
            raise
        except Exception:
            return {"provider": self.name, "domain_name": domain_name, "available": None, "price_usd": None}
        results = data.get("results", [])
        if not results:
            return {"provider": self.name, "domain_name": domain_name, "available": None, "price_usd": None}
        r0 = results[0]
        pricing = r0.get("pricing") or {}
        amount = pricing.get("amount")
        return {
            "provider": self.name,
            "domain_name": domain_name,
            "available": bool(r0.get("available")),
            "price_usd": round(amount / 100.0, 2) if amount else None
        }

    def check_api_status(self) -> Dict[str, Any]:
        if not self.is_configured():
            return {"status": "not_configured", "message": "UNSTOPPABLE_API_KEY missing or malformed (must start with ud_)"}
        try:
            data = self._action("ud_portfolio_list", {"registryType": "dns"}, timeout=10)
            # ud_portfolio_list exposes {"total", "hasMore", "nextOffset"} at the
            # root (offset pagination) - fallback on pagination.total then page size.
            total = data.get("total") if data.get("total") is not None else (data.get("pagination") or {}).get("total", len(data.get("domains", [])))
            return {"status": "ok", "message": "Unstoppable API connected", "detail": f"{total} ICANN domain(s) in the account"}
        except RuntimeError as e:
            msg = str(e)
            if "401" in msg:
                return {"status": "invalid_key", "message": "Invalid Unstoppable API key (401)",
                        "detail": "Regenerate the key: Account Settings > Advanced > MCP API Key"}
            if "403" in msg:
                return {"status": "forbidden", "message": "Access denied (403)"}
            return {"status": "error", "message": msg[:150]}
        except Exception as e:
            return {"status": "unreachable", "message": "Unstoppable API unreachable", "detail": str(e)[:150]}


# ==============================================================================
# 4. DYNADOT ADAPTER (API3 JSON WITH NON-DESTRUCTIVE DNS & MARKETPLACE LISTING)
# ==============================================================================

class DynadotAdapter(BaseRegistrarAdapter):
    API_URL = "https://api.dynadot.com/api3.json"
    CONSOLE_URL = "https://www.dynadot.com/account/domain/name/manage.html"

    # Official Dynadot marketplace categories that do not require a sub_category.
    FOR_SALE_CATEGORIES = (
        "other",
        "uncategorized",
        "finance",
        "fashion",
        "science",
        "real_estate",
        "careers_education",
    )

    def __init__(self):
        super().__init__("Dynadot")

    @property
    def api_key(self) -> str:
        return (
            os.getenv("DYNADOT_API_KEY", "").strip()
            or os.getenv("API_Production_Key_dynadot", "").strip()
        )

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def _call_api3(self, command: str, extra_params: Optional[Dict[str, Any]] = None, timeout: int = 15) -> Dict[str, Any]:
        params: Dict[str, Any] = {"key": self.api_key, "command": command}
        if extra_params:
            params.update(extra_params)
        resp = None
        for attempt in range(3):
            try:
                resp = requests.get(self.API_URL, params=params, timeout=timeout)
            except requests.exceptions.RequestException as e:
                _reraise_sanitized_request_error(e)
            if resp.status_code == 429 and attempt < 2:
                try:
                    wait = int(resp.headers.get("Retry-After") or (5 * (attempt + 1)))
                except (TypeError, ValueError):
                    wait = 5 * (attempt + 1)
                time.sleep(min(max(wait, 1), 30))
                continue
            break
        if not resp.ok:
            raise RuntimeError(f"Dynadot HTTP {resp.status_code}: {_sanitize_url_secrets(resp.text[:200])}")
        data = resp.json() or {}
        if "error" in data:
            raise RuntimeError(f"Dynadot API error: {data['error']}")
        for k, val in data.items():
            if isinstance(val, dict):
                rc = val.get("ResponseCode")
                status = str(val.get("Status") or "").lower()
                if rc not in (None, 0, "0") or status == "error":
                    err_msg = val.get("Error") or val.get("SubResult") or val.get("Status") or str(val)
                    raise RuntimeError(f"Dynadot {command} error: {err_msg}")
        return data

    def check_api_status(self) -> Dict[str, Any]:
        if not self.is_configured():
            return {"status": "not_configured", "message": "DYNADOT_API_KEY (or API_Production_Key_dynadot) missing in .env"}
        try:
            data = self._call_api3("list_domain", timeout=12)
            resp_obj = data.get("ListDomainInfoResponse") or data.get("list_domain_info_response") or {}
            doms = resp_obj.get("MainDomains") or resp_obj.get("domain_info_list") or []
            return {
                "status": "ok",
                "message": "Dynadot API connected",
                "detail": f"{len(doms)} domain(s) in the Dynadot account"
            }
        except Exception as e:
            msg = str(e)
            low = msg.lower()
            if "key" in low or "invalid" in low or "ip" in low or "lock" in low:
                return {"status": "invalid_key", "message": f"Dynadot access denied: {msg[:140]}", "detail": "Check the key and IP authorization (0.0.0.0/0) in Dynadot > Tools > API"}
            return {"status": "error", "message": msg[:150]}

    @staticmethod
    def _parse_dynadot_date(val: Any) -> Optional[str]:
        if not val:
            return None
        s = str(val).strip()
        if s.isdigit() and len(s) >= 10:
            ts = int(s)
            if ts > 10_000_000_000:
                ts = ts // 1000
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        return s[:10]

    def get_domain_info(self, domain_name: str) -> Dict[str, Any]:
        data = self._call_api3("domain_info", {"domain": domain_name}, timeout=15)
        resp_obj = data.get("DomainInfoResponse") or data.get("domain_info_response") or {}
        domain_info = resp_obj.get("DomainInfo") or resp_obj.get("domain_info") or {}
        ns_container = domain_info.get("NameServerSettings") or domain_info.get("name_servers") or {}
        ns_list = (
            ns_container.get("NameServers")
            or ns_container.get("name_server")
            or domain_info.get("NameServers")
            or []
        )
        if isinstance(ns_list, str):
            ns_list = [ns_list]
        elif isinstance(ns_list, list):
            cleaned_ns = []
            for item in ns_list:
                if isinstance(item, dict):
                    srv = item.get("ServerName") or item.get("server_name") or ""
                    if srv:
                        cleaned_ns.append(srv.strip())
                elif isinstance(item, str) and item.strip():
                    cleaned_ns.append(item.strip())
            ns_list = cleaned_ns

        exp_raw = domain_info.get("Expiration") or domain_info.get("expiration_date")
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "expiration_date": self._parse_dynadot_date(exp_raw),
            "nameservers": ns_list,
            "auto_renew": str(domain_info.get("RenewOption") or domain_info.get("auto_renew") or "").lower() in ("auto", "yes", "true"),
            "transfer_locked": str(domain_info.get("Locked") or domain_info.get("locked") or "yes").lower() == "yes"
        }

    def list_portfolio_domains(self) -> List[Dict[str, Any]]:
        if not self.is_configured():
            return []
        data = self._call_api3("list_domain", timeout=20)
        resp_obj = data.get("ListDomainInfoResponse") or data.get("list_domain_info_response") or {}
        doms = resp_obj.get("MainDomains") or resp_obj.get("domain_info_list") or []
        out = []
        for d in doms:
            info = d.get("DomainInfo") or d if isinstance(d, dict) else {}
            name = (info.get("Name") or info.get("name") or "").strip().lower()
            if not name:
                continue
            exp_raw = info.get("Expiration") or info.get("expiration_date")
            ns_container = info.get("NameServerSettings") or info.get("name_servers") or {}
            raw_ns = ns_container.get("NameServers") or ns_container.get("name_server") or []
            ns_list = []
            if isinstance(raw_ns, list):
                for item in raw_ns:
                    if isinstance(item, dict):
                        srv = item.get("ServerName") or item.get("server_name") or ""
                        if srv:
                            ns_list.append(srv.strip())
                    elif isinstance(item, str) and item.strip():
                        ns_list.append(item.strip())
            out.append({
                "domain_name": name,
                "registrar": self.name,
                "expiration_date": self._parse_dynadot_date(exp_raw),
                "nameservers": ns_list,
                "auto_renew": str(info.get("RenewOption") or "").lower() in ("auto", "yes"),
            })
        return out

    def get_other_registrar_listings(self) -> Dict[str, Any]:
        """Lists ALL account domains on the open marketplace (Other Registrar) via the v2 API.

        NB: the old api3 implementation (get_listings show_other_registrar=yes) returned the
        names of the GLOBAL Dynadot marketplace (~500 random domains), NOT the account ones -> unreliable.
        Source of truth: the signed v2 client, paged (r.data.domain_info_list + total).
        Returns {success, raw: <raw response of the last page>, domains: [{domain_name, verify_status,
        for_sale_type, price, registrar}], count}."""
        if not self.is_configured():
            return {'success': False, 'raw': None, 'domains': [], 'count': 0,
                    'error': 'Not configured (DYNADOT_API_KEY / Secret_Key_dynadot)'}
        try:
            from dynadot_v2 import DynadotV2Client
        except ImportError:
            from connectors.dynadot_v2 import DynadotV2Client
        client = DynadotV2Client()
        if not client.is_configured():
            return {'success': False, 'raw': None, 'domains': [], 'count': 0,
                    'error': 'Dynadot v2 not configured (DYNADOT_API_KEY / Secret_Key_dynadot)'}
        by_name: Dict[str, Dict[str, Any]] = {}
        last_raw: Dict[str, Any] = {}
        page = 1
        while True:
            r = client.list_other_registrar_domains(page=page, page_size=100)
            last_raw = r
            d = r.get("data") or {}
            items = (d.get("domain_info_list") or d.get("domain_list") or d.get("list")
                     or d.get("items") or [])
            if isinstance(items, dict):
                items = [items]
            meta = d.get("pagination_result") or d.get("pagination") or {}
            total = d.get("total") or meta.get("total") or meta.get("total_count") or 0
            for it in items:
                name = (it.get("domain_name") or it.get("name") or "").strip().lower()
                if not name:
                    continue
                by_name[name] = {
                    'domain_name': name,
                    'verify_status': it.get("verify_status") or '',
                    'for_sale_type': it.get("for_sale_type") or '',
                    'price': it.get("price") or '',
                    'registrar': it.get("registrar") or '',
                }
            if not items:
                break
            if total and page * 100 >= int(total):
                break
            if len(items) < 100:
                break
            page += 1
            if page > 50:  # safety guard
                break
            time.sleep(1.2)  # rate-limit compliance 1 req/s
        return {'success': True, 'raw': last_raw, 'count': len(by_name),
                'domains': [by_name[k] for k in sorted(by_name)]}

    def set_nameservers(self, domain_name: str, nameservers: List[str]) -> Dict[str, Any]:
        if is_dynadot_default_nameservers(nameservers):
            return self.reset_nameservers_to_default(domain_name)
        params: Dict[str, Any] = {"domain": domain_name}
        for i, ns in enumerate(nameservers[:13]):
            params[f"ns{i}"] = ns.strip()
        self._call_api3("set_ns", params, timeout=15)
        return {"success": True, "provider": self.name, "domain_name": domain_name, "nameservers": nameservers}

    def reset_nameservers_to_default(self, domain_name: str) -> Dict[str, Any]:
        clean = str(domain_name or "").strip().lower()
        cur_ns: List[str] = []
        try:
            info = self.get_domain_info(clean)
            if isinstance(info, dict):
                cur_ns = info.get("nameservers") or []
        except Exception:
            cur_ns = []

        cleared_ns = False
        if not is_dynadot_default_nameservers(cur_ns):
            self._call_api3("set_clear_domain_setting", {"domain": clean, "service": "nameservers"}, timeout=15)
            cleared_ns = True

        existing_records: List[Dict[str, Any]] = []
        try:
            dns_res = self.list_dns_records(clean)
            if isinstance(dns_res, dict):
                existing_records = dns_res.get("records") or []
        except Exception:
            existing_records = []

        records_rewritten = 0
        if existing_records:
            self._push_all_dynadot_dns(clean, existing_records, append_only=False)
            records_rewritten = len(existing_records)

        ns = list(DYNADOT_DEFAULT_NAMESERVERS)
        return {
            "success": True,
            "provider": self.name,
            "domain_name": clean,
            "nameservers": ns,
            "cleared_nameservers": cleared_ns,
            "records_rewritten": records_rewritten,
            "message": "Successfully reset nameservers to Dynadot default DNS",
        }

    def list_dns_records(self, domain_name: str) -> Dict[str, Any]:
        data = self._call_api3("get_dns", {"domain": domain_name}, timeout=15)
        resp_obj = data.get("GetDnsResponse") or data.get("get_dns_response") or {}
        dns_content = (
            resp_obj.get("GetDns")
            or resp_obj.get("GetDnsContent")
            or resp_obj.get("NameServerSettings")
            or resp_obj
        )
        if isinstance(dns_content, dict) and isinstance(dns_content.get("NameServerSettings"), dict):
            dns_content = dns_content["NameServerSettings"]
        if not isinstance(dns_content, dict):
            dns_content = {}
        records: List[Dict[str, Any]] = []

        main_recs = (
            dns_content.get("MainDomains")
            or dns_content.get("MainRecords")
            or dns_content.get("main_domains")
            or dns_content.get("main_records")
            or []
        )
        if isinstance(main_recs, dict):
            main_recs = [main_recs]
        for r in main_recs:
            if not isinstance(r, dict):
                continue
            rtype = str(r.get("RecordType") or r.get("record_type") or "").upper()
            val = str(r.get("Value") or r.get("value") or "")
            dist = r.get("Value2") or r.get("Distance") or r.get("distance") or r.get("value2")
            if rtype and val:
                records.append({"type": rtype, "host": "@", "name": "@", "value": val, "distance": dist})

        sub_recs = (
            dns_content.get("SubDomains")
            or dns_content.get("Subdomains")
            or dns_content.get("sub_domains")
            or dns_content.get("sub_records")
            or []
        )
        if isinstance(sub_recs, dict):
            sub_recs = [sub_recs]
        for r in sub_recs:
            if not isinstance(r, dict):
                continue
            sub = str(
                r.get("Subhost")
                or r.get("SubHost")
                or r.get("Subdomain")
                or r.get("subdomain")
                or r.get("subhost")
                or r.get("Host")
                or r.get("host")
                or ""
            ).strip() or "@"
            rtype = str(r.get("RecordType") or r.get("record_type") or "").upper()
            val = str(r.get("Value") or r.get("value") or "")
            dist = r.get("Value2") or r.get("Distance") or r.get("distance") or r.get("value2")
            if rtype and val:
                records.append({"type": rtype, "host": sub, "name": sub, "value": val, "distance": dist})

        return {"success": True, "provider": self.name, "domain_name": domain_name, "records": records}

    def _push_all_dynadot_dns(self, domain_name: str, records: List[Dict[str, Any]], append_only: bool = False) -> None:
        params: Dict[str, Any] = {"domain": domain_name}
        if append_only:
            params["add_dns_to_current_setting"] = "1"
        main_idx = 0
        sub_idx = 0
        for r in records:
            host = str(r.get("host") or r.get("name") or "@").strip() or "@"
            rtype = str(r.get("type") or "TXT").lower()
            val = str(r.get("value") or "")
            dist = r.get("distance")
            if host == "@":
                params[f"main_record_type{main_idx}"] = rtype
                params[f"main_record{main_idx}"] = val
                if rtype == "mx":
                    params[f"main_recordx{main_idx}"] = str(dist if dist is not None else 10)
                elif rtype == "forward":
                    params[f"main_recordx{main_idx}"] = str(dist if dist is not None else 1)
                main_idx += 1
            else:
                params[f"subdomain{sub_idx}"] = host
                params[f"sub_record_type{sub_idx}"] = rtype
                params[f"sub_record{sub_idx}"] = val
                if rtype == "mx":
                    params[f"sub_recordx{sub_idx}"] = str(dist if dist is not None else 10)
                elif rtype == "forward":
                    params[f"sub_recordx{sub_idx}"] = str(dist if dist is not None else 1)
                sub_idx += 1
        self._call_api3("set_dns2", params, timeout=18)

    @staticmethod
    def _normalize_dynadot_dns_value(record_type: str, value: Any) -> str:
        """Normalizes a DNS value for duplicate detection.

        CNAME/MX lose their trailing dot, TXT loses its outer double quotes.
        """
        rtype = str(record_type or "").strip().upper()
        val = str(value or "").strip()
        if rtype in ("CNAME", "MX"):
            val = val.rstrip(".")
        elif rtype == "TXT":
            if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
                val = val[1:-1]
        return val

    @classmethod
    def _dynadot_dns_key(cls, record: Dict[str, Any]) -> Tuple[str, str, str, str]:
        """Stable (type, host, value, distance) key used to detect exact DNS duplicates."""
        rtype = str(record.get("type") or "").strip().upper()
        host = (str(record.get("host") or record.get("name") or "@").strip() or "@").lower()
        val = cls._normalize_dynadot_dns_value(rtype, record.get("value"))
        dist = record.get("distance") if rtype in ("MX", "SRV", "FORWARD") else None
        return (rtype, host, val, "" if dist is None else str(dist).strip())

    def add_dns_record(self, domain_name: str, record_type: str, host: str, value: str, ttl: int = 300) -> Dict[str, Any]:
        """Non-destructive DNS record addition on Dynadot using add_dns_to_current_setting=1.

        Deduplicates against the live zone before writing and self-heals the Dynadot
        "Dns Settings reached the upper limit" error by rewriting a deduplicated zone.
        """
        clean = str(domain_name or "").strip().lower()
        norm_host = (host or "@").strip() or "@"
        norm_type = str(record_type or "TXT").upper().strip()
        norm_val = str(value or "").strip()

        existing: List[Dict[str, Any]] = []
        read_ok = True
        try:
            existing = self.list_dns_records(clean).get("records") or []
        except Exception:
            existing = []
            read_ok = False

        new_rec = {"host": norm_host, "type": norm_type, "value": norm_val, "distance": 10}
        new_key = self._dynadot_dns_key(new_rec)
        for r in existing:
            if isinstance(r, dict) and self._dynadot_dns_key(r) == new_key:
                return {
                    "success": True,
                    "already_present": True,
                    "provider": self.name,
                    "domain_name": clean,
                }

        try:
            self._push_all_dynadot_dns(clean, [new_rec], append_only=True)
        except RuntimeError as e:
            if "upper limit" not in str(e).lower() or not read_ok or not existing:
                raise
            deduped: List[Dict[str, Any]] = []
            seen = set()
            for r in existing:
                if not isinstance(r, dict):
                    continue
                key = self._dynadot_dns_key(r)
                if key in seen:
                    continue
                seen.add(key)
                deduped.append(r)
            if new_key not in seen:
                deduped.append(new_rec)
            self._push_all_dynadot_dns(clean, deduped, append_only=False)
            return {
                "success": True,
                "provider": self.name,
                "domain_name": clean,
                "record": new_rec,
                "deduplicated": True,
                "total_records": len(deduped),
            }
        return {"success": True, "provider": self.name, "domain_name": clean, "record": new_rec}

    def remove_dns_record(self, domain_name: str, record_type: str, host: str, value: str) -> Dict[str, Any]:
        """Remove a specific DNS record while preserving all other Dynadot DNS records."""
        existing = self.list_dns_records(domain_name).get("records") or []
        norm_host = (host or "@").strip() or "@"
        norm_type = record_type.upper().strip()
        norm_val = str(value).strip()

        remaining = [
            r for r in existing
            if not (str(r.get("host") or "@") == norm_host
                    and str(r.get("type") or "").upper() == norm_type
                    and str(r.get("value") or "") == norm_val)
        ]
        if len(remaining) == len(existing):
            return {"success": True, "provider": self.name, "removed": False}
        if not remaining:
            return {
                "success": False,
                "provider": self.name,
                "removed": False,
                "error": "Dynadot set_dns2 cannot remove the last DNS record without leaving an empty zone",
            }
        self._push_all_dynadot_dns(domain_name, remaining, append_only=False)
        return {"success": True, "provider": self.name, "removed": True, "remaining_total": len(remaining)}

    def set_for_sale(
        self,
        domain_name: str,
        price_usd: float,
        currency: str = "USD",
        min_offer_price: Optional[float] = None,
        listing_type: Optional[str] = None,
        installment: Optional[str] = None,
        maximum_installments: Optional[int] = None,
        description: Optional[str] = None,
        category: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List a NATIVE Dynadot domain on the Dynadot Marketplace via official API3 command=set_for_sale.

        Never calls /aftermarket/{domain}/listing_other_registrar_domain (which is strictly
        for external-registrar domains). Preserves registrar nameservers and existing DNS/Sovereign records.
        """
        dom = str(domain_name or "").strip().lower()
        cur = (currency or "USD").strip().upper()
        cat = str(category or "").strip().lower()
        if cat not in self.FOR_SALE_CATEGORIES:
            cat = "other"

        def _fmt_amt(v: float) -> str:
            f = float(v)
            return str(int(f)) if f == int(f) else f"{f:.2f}"

        has_bin = price_usd is not None and float(price_usd) > 0
        has_min = min_offer_price is not None and float(min_offer_price) > 0
        if listing_type:
            lt = str(listing_type).strip().lower()
        elif has_bin and has_min:
            lt = "buy_now_and_make_offer"
        elif has_bin:
            lt = "buy_now"
        else:
            lt = "make_offer"

        params: Dict[str, Any] = {
            "domains": dom,
            "for_sale_type": "marketplace",
            "listing_type": lt,
            "category": cat,
        }
        if has_bin:
            params["price"] = _fmt_amt(price_usd)
        if has_min:
            params["minimum_offer"] = _fmt_amt(min_offer_price)
        if installment is not None and str(installment).strip().lower() in ("yes", "true", "1"):
            params["installment"] = "Yes"
            if maximum_installments is not None:
                params["maximum_installments"] = str(max(2, min(int(maximum_installments), 12)))
        if description:
            params["description"] = str(description).strip()[:1000]

        unlocked_for_sale = False
        try:
            data = self._call_api3("set_for_sale", params, timeout=15)
        except RuntimeError as first_err:
            err_low = str(first_err).lower()
            needs_unlock = (
                "please unlock your domain" in err_low
                or ("unlock" in err_low and "domain" in err_low)
            )
            if not needs_unlock:
                raise
            manual_instruction = (
                "Unlock domain / Account Security PIN in Dynadot -> Manage Domains -> "
                "Unlock Domains, then retry"
            )
            try:
                self.set_transfer_lock(dom, False)
            except Exception as unlock_err:
                return {
                    "success": False,
                    "manual_required": True,
                    "provider": self.name,
                    "domain_name": dom,
                    "mode": "api3_native_marketplace",
                    "unlocked_for_sale": False,
                    "detail": manual_instruction,
                    "error": f"{manual_instruction} (API unlock failed: {str(unlock_err)[:160]})",
                    "raw_error": str(first_err)[:200],
                    "unlock_error": str(unlock_err)[:200],
                }
            try:
                data = self._call_api3("set_for_sale", params, timeout=15)
                unlocked_for_sale = True
            except RuntimeError as retry_err:
                retry_low = str(retry_err).lower()
                if any(tok in retry_low for tok in ("unlock", "lock", "security", "pin", "auction")):
                    return {
                        "success": False,
                        "manual_required": True,
                        "provider": self.name,
                        "domain_name": dom,
                        "mode": "api3_native_marketplace",
                        "unlocked_for_sale": False,
                        "detail": manual_instruction,
                        "error": f"{manual_instruction} (retry failed: {str(retry_err)[:160]})",
                        "raw_error": str(first_err)[:200],
                        "unlock_error": str(retry_err)[:200],
                    }
                raise

        return {
            "success": True,
            "provider": self.name,
            "domain_name": dom,
            "mode": "api3_native_marketplace",
            "listing_type": lt,
            "price": float(price_usd) if price_usd is not None else None,
            "min_offer_price": float(min_offer_price) if has_min else None,
            "currency": cur,
            "nameservers_modified": False,
            "unlocked_for_sale": unlocked_for_sale,
            "note": (
                "Listed on Dynadot Marketplace via native API3 command=set_for_sale "
                "(for_sale_type=marketplace); registrar nameservers and existing DNS/Sovereign "
                "records are not modified by this CRM call."
            ),
            "raw": data,
        }

    def get_native_for_sale_listings(self) -> Dict[str, Dict[str, Any]]:
        """Read-only native Dynadot marketplace listings via API3 list_domain (isForSale == 'yes'),
        enriched best-effort with get_listing_item for price and listing type."""
        if not self.is_configured():
            return {}
        data = self._call_api3("list_domain", timeout=20)
        resp_obj = data.get("ListDomainInfoResponse") or data.get("list_domain_info_response") or {}
        doms = resp_obj.get("MainDomains") or resp_obj.get("domain_info_list") or []
        out: Dict[str, Dict[str, Any]] = {}
        for d in doms:
            info = d.get("DomainInfo") or d if isinstance(d, dict) else {}
            name = (info.get("Name") or info.get("name") or "").strip().lower()
            if not name:
                continue
            is_fs = str(info.get("isForSale") or info.get("is_for_sale") or "").strip().lower()
            if is_fs not in ("yes", "true", "1"):
                continue
            fst = "Buy Now"
            price_val: Any = ""
            try:
                item_data = self._call_api3("get_listing_item", {"domain": name, "currency": "usd"}, timeout=12)
                item_resp = item_data.get("GetListingItemResponse") or item_data.get("get_listing_item_response") or {}
                item_obj = item_resp.get("Listing") or item_resp.get("listing") or item_resp
                if isinstance(item_obj, list) and item_obj:
                    item_obj = item_obj[0]
                if isinstance(item_obj, dict):
                    raw_p = item_obj.get("Price") or item_obj.get("price")
                    if raw_p not in (None, ""):
                        price_val = str(raw_p).strip()
                    raw_t = str(item_obj.get("Type") or item_obj.get("type") or "").strip().upper()
                    if raw_t == "MAKE_OFFER":
                        fst = "Make Offer"
                    elif raw_t in ("BIN", "BUY_NOW", "BUY_NOW_AND_MAKE_OFFER"):
                        fst = "Buy Now"
            except Exception:
                pass
            out[name] = {
                "domain_name": name,
                "verify_status": "verified",
                "for_sale_type": fst,
                "price": price_val,
                "registrar": "Dynadot",
                "native": True,
            }
        return out

    def set_forwarding_dns(self, domain_name: str, target_url: str) -> Dict[str, Any]:
        """Configure 301 URL forwarding via set_dns2 (forward, main_recordx=1) while preserving MX/TXT/NS."""
        clean = str(domain_name or "").strip().lower()
        url = str(target_url or "").strip()
        if not url:
            raise ValueError("target_url is required for Dynadot forwarding")
        existing = self.list_dns_records(clean).get("records") or []
        web_types = {"a", "cname", "forward", "stealth", "forwarding", "url", "url301", "frame"}
        web_hosts = {"@", "", clean, "www", f"www.{clean}"}
        preserved = [
            r for r in existing
            if not (
                isinstance(r, dict)
                and str(r.get("type") or "").strip().lower() in web_types
                and (str(r.get("host") or r.get("name") or "@").strip().lower() or "@") in web_hosts
            )
        ]
        merged = list(preserved) + [
            {"host": "@", "type": "forward", "value": url, "distance": 1},
            {"host": "www", "type": "forward", "value": url, "distance": 1},
        ]
        self._push_all_dynadot_dns(clean, merged, append_only=False)
        return {
            "success": True,
            "provider": self.name,
            "domain_name": clean,
            "target_url": url,
            "total_records": len(merged),
        }

    def disable_for_sale(self, domain_name: str) -> Dict[str, Any]:
        """Disable Dynadot For-Sale marketplace/lander listing before switching DNS/lander."""
        clean = str(domain_name or "").strip().lower()
        self._call_api3("set_for_sale", {"domains": clean, "for_sale_type": "not_for_sale"}, timeout=15)
        return {"success": True, "provider": self.name, "domain_name": clean, "disabled": True}

    def clear_forwarding(self, domain_name: str) -> Dict[str, Any]:
        """Strip active forward/stealth records via set_dns2 while preserving MX/TXT/A/CNAME."""
        clean = str(domain_name or "").strip().lower()
        existing = self.list_dns_records(clean).get("records") or []
        fwd_types = {"forward", "stealth", "forwarding", "url", "url301", "frame"}
        remaining = [
            r for r in existing
            if not (isinstance(r, dict) and str(r.get("type") or "").strip().lower() in fwd_types)
        ]
        removed_count = len(existing) - len(remaining)
        if removed_count == 0:
            return {"success": True, "provider": self.name, "domain_name": clean, "removed_count": 0}
        if remaining:
            self._push_all_dynadot_dns(clean, remaining, append_only=False)
        else:
            self._call_api3("set_clear_domain_setting", {"domain": clean, "service": "forward"}, timeout=15)
        return {
            "success": True,
            "provider": self.name,
            "domain_name": clean,
            "removed_count": removed_count,
            "remaining_total": len(remaining),
        }

    def get_auth_code(self, domain_name: str) -> Dict[str, Any]:
        """Dynadot API3: get_transfer_auth_code (optionally unlocks and returns the EPP code)."""
        clean = str(domain_name).strip().lower()
        data = self._call_api3("get_transfer_auth_code", {"domain": clean, "unlock_domain_for_transfer": "1"}, timeout=15)
        resp_obj = data.get("GetTransferAuthCodeResponse") or data.get("get_transfer_auth_code_response") or data
        code = resp_obj.get("AuthCode") or resp_obj.get("auth_code") or resp_obj.get("TransferAuthCode")
        return {
            "success": bool(code),
            "provider": self.name,
            "domain_name": clean,
            "auth_code": code,
            "raw": resp_obj
        }

    def set_transfer_lock(self, domain_name: str, is_locked: bool = True) -> Dict[str, Any]:
        """Dynadot API3: lock_domain / unlock_domain."""
        clean = str(domain_name).strip().lower()
        cmd = "lock_domain" if is_locked else "unlock_domain"
        self._call_api3(cmd, {"domain": clean}, timeout=15)
        return {
            "success": True,
            "provider": self.name,
            "domain_name": clean,
            "is_locked": bool(is_locked)
        }

    def set_auto_renew(self, domain_name: str, auto_renew: bool = True) -> Dict[str, Any]:
        """Dynadot API3: set_renew_option (auto | donot)."""
        clean = str(domain_name).strip().lower()
        self._call_api3("set_renew_option", {"domain": clean, "renew_option": "auto" if auto_renew else "donot"}, timeout=15)
        return {
            "success": True,
            "provider": self.name,
            "domain_name": clean,
            "auto_renew": bool(auto_renew)
        }

    def get_tld_pricing(self, tld: str) -> Dict[str, Any]:
        """Dynadot API3: tld_price (registration, renewal, transfer fees in USD)."""
        clean_tld = "." + str(tld).strip().lower().lstrip(".")
        try:
            data = self._call_api3("tld_price", {"currency": "USD"}, timeout=20)
            resp_obj = data.get("TldPriceResponse") or data.get("tld_price_response") or {}
            tld_list = resp_obj.get("TldPriceList") or resp_obj.get("tld_price") or []
            for item in tld_list:
                if not isinstance(item, dict):
                    continue
                if str(item.get("Tld") or item.get("tld") or "").lower() == clean_tld:
                    p_obj = item.get("Price") or item.get("price") or item
                    def _num_p(v):
                        m = re.search(r"[\d.]+", str(v or ""))
                        return float(m.group(0)) if m else None
                    return {
                        "success": True,
                        "provider": self.name,
                        "tld": clean_tld.lstrip("."),
                        "registration_usd": _num_p(p_obj.get("Register") or p_obj.get("register")),
                        "renewal_usd": _num_p(p_obj.get("Renew") or p_obj.get("renew")),
                        "transfer_usd": _num_p(p_obj.get("Transfer") or p_obj.get("transfer")),
                    }
        except Exception as e:
            return {"success": False, "provider": self.name, "tld": clean_tld.lstrip("."), "error": str(e)[:120]}
        return {"success": False, "provider": self.name, "tld": clean_tld.lstrip("."), "error": "TLD not found"}

    def check_availability(self, domain_name: str) -> Dict[str, Any]:
        data = self._call_api3("search", {"domain0": domain_name, "show_price": "1", "currency": "USD"}, timeout=12)
        resp_obj = data.get("SearchResponse") or data.get("search_response") or {}
        results = resp_obj.get("SearchResults") or resp_obj.get("search_results") or []
        available = False
        price = None
        if results:
            res = results[0] if isinstance(results, list) else results
            available = str(res.get("Available") or res.get("available") or "").lower() == "yes"
            raw_price = res.get("Price") or res.get("price")
            if available and raw_price:
                m = re.search(r"[\d.]+", str(raw_price))
                price = float(m.group(0)) if m else None
        return {"provider": self.name, "domain_name": domain_name, "available": available, "price_usd": price}


# ==============================================================================
# 5. PORKBUN ADAPTER (REST JSON)
# ==============================================================================

class PorkbunAdapter(BaseRegistrarAdapter):
    BASE_URL = "https://api.porkbun.com/api/json/v3"
    CONSOLE_URL = "https://porkbun.com/account/domainsSpeedy"

    def __init__(self):
        super().__init__("Porkbun")

    @property
    def api_key(self) -> str:
        return os.getenv("PORKBUN_API_KEY", "").strip()

    @property
    def secret_key(self) -> str:
        return os.getenv("PORKBUN_SECRET_API_KEY", "").strip()

    def is_configured(self) -> bool:
        return bool(self.api_key and self.secret_key)

    def _auth_payload(self, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"apikey": self.api_key, "secretapikey": self.secret_key}
        if extra:
            payload.update(extra)
        return payload

    def _post_with_retry(self, url: str, payload: Dict[str, Any], timeout: int = 12) -> requests.Response:
        resp = None
        for attempt in range(3):
            resp = requests.post(url, json=payload, timeout=timeout)
            if resp.status_code == 429 and attempt < 2:
                try:
                    wait = int(resp.headers.get("Retry-After") or (5 * (attempt + 1)))
                except (TypeError, ValueError):
                    wait = 5 * (attempt + 1)
                time.sleep(min(max(wait, 1), 30))
                continue
            return resp
        return resp

    def check_api_status(self) -> Dict[str, Any]:
        if not self.is_configured():
            return {"status": "not_configured", "message": "PORKBUN_API_KEY / PORKBUN_SECRET_API_KEY not configured"}
        try:
            resp = requests.post(f"{self.BASE_URL}/ping", json=self._auth_payload(), timeout=10)
            if resp.status_code == 200:
                data = resp.json() or {}
                if str(data.get("status") or "").upper() == "SUCCESS":
                    return {"status": "ok", "message": "Porkbun API connected", "detail": f"IP: {data.get('yourIp', 'ok')}"}
            data = resp.json() if resp.content else {}
            return {"status": "invalid_key", "message": "Porkbun authentication rejected",
                    "detail": str(data.get("message") or resp.text)[:150]}
        except Exception as e:
            return {"status": "unreachable", "message": "Porkbun API unreachable", "detail": str(e)[:150]}

    def get_domain_info(self, domain_name: str) -> Dict[str, Any]:
        url = f"{self.BASE_URL}/domain/getNs/{domain_name}"
        resp = requests.post(url, json=self._auth_payload(), timeout=12)
        resp.raise_for_status()
        data = resp.json() or {}
        nameservers = data.get("ns", [])
        exp_date = None
        auto_renew = True
        try:
            for d in self.list_portfolio_domains():
                if d["domain_name"] == domain_name.lower():
                    exp_date = d.get("expiration_date")
                    auto_renew = d.get("auto_renew", True)
                    break
        except Exception:
            pass
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "nameservers": nameservers,
            "expiration_date": exp_date,
            "auto_renew": auto_renew,
            "transfer_locked": True
        }

    def list_portfolio_domains(self) -> List[Dict[str, Any]]:
        if not self.is_configured():
            return []
        out = []
        seen = set()
        start = 0
        for _page in range(50):
            payload = self._auth_payload() if start == 0 else self._auth_payload({"start": str(start)})
            resp = self._post_with_retry(f"{self.BASE_URL}/domain/listAll", payload, timeout=15)
            resp.raise_for_status()
            data = resp.json() or {}
            batch = data.get("domains") or []
            if not batch:
                break
            added_here = 0
            for d in batch:
                name = (d.get("domain") or "").strip().lower()
                if not name or name in seen:
                    continue
                seen.add(name)
                added_here += 1
                exp_raw = str(d.get("expireDate") or "")
                out.append({
                    "domain_name": name,
                    "registrar": self.name,
                    "expiration_date": exp_raw[:10] if exp_raw else None,
                    "nameservers": [],
                    "auto_renew": str(d.get("autoRenew") or "1") == "1",
                })
            if len(batch) < 1000 or added_here == 0:
                break
            start += len(batch)
        return out

    def set_nameservers(self, domain_name: str, nameservers: List[str]) -> Dict[str, Any]:
        url = f"{self.BASE_URL}/domain/updateNs/{domain_name}"
        payload = self._auth_payload({"ns": nameservers})
        resp = requests.post(url, json=payload, timeout=12)
        resp.raise_for_status()
        return {"success": True, "provider": self.name, "domain_name": domain_name, "nameservers": nameservers}

    def reset_nameservers_to_default(self, domain_name: str) -> Dict[str, Any]:
        ns = list(PORKBUN_DEFAULT_NAMESERVERS)
        self.set_nameservers(domain_name, ns)
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "nameservers": ns,
            "message": "Successfully reset nameservers to Porkbun default DNS",
        }

    def list_dns_records(self, domain_name: str) -> Dict[str, Any]:
        url = f"{self.BASE_URL}/dns/retrieve/{domain_name}"
        resp = requests.post(url, json=self._auth_payload(), timeout=12)
        resp.raise_for_status()
        data = resp.json() or {}
        raw_records = data.get("records") or []
        normalized = []
        suffix = "." + domain_name.lower()
        for r in raw_records:
            if not isinstance(r, dict):
                continue
            full_name = str(r.get("name") or "").lower()
            if full_name == domain_name.lower() or not full_name:
                host = "@"
            elif full_name.endswith(suffix):
                host = full_name[:-len(suffix)]
            else:
                host = full_name
            normalized.append({
                **r,
                "id": r.get("id"),
                "type": str(r.get("type") or "").upper(),
                "host": host,
                "value": r.get("content") or ""
            })
        return {"success": True, "provider": self.name, "domain_name": domain_name, "records": normalized}

    def add_dns_record(self, domain_name: str, record_type: str, host: str, value: str, ttl: int = 600) -> Dict[str, Any]:
        norm_host = "" if (not host or host == "@") else host.strip()
        rtype = record_type.upper().strip()
        try:
            existing = self.list_dns_records(domain_name).get("records") or []
            for r in existing:
                if r.get("type") == rtype and (r.get("host") or "@") == (norm_host or "@") and str(r.get("value")) == str(value):
                    return {"success": True, "provider": self.name, "already_present": True}
        except Exception:
            pass

        url = f"{self.BASE_URL}/dns/create/{domain_name}"
        payload = self._auth_payload({
            "name": norm_host,
            "type": rtype,
            "content": value,
            "ttl": str(max(600, int(ttl or 600)))
        })
        if rtype == "MX":
            payload["prio"] = "10"
        resp = requests.post(url, json=payload, timeout=12)
        resp.raise_for_status()
        return {"success": True, "provider": self.name, "created": {"type": rtype, "host": norm_host or "@", "value": value}}

    def remove_dns_record(self, domain_name: str, record_type: str, host: str, value: str) -> Dict[str, Any]:
        norm_host = (host or "@").strip() or "@"
        rtype = record_type.upper().strip()
        existing = self.list_dns_records(domain_name).get("records") or []
        removed_ids = []
        for r in existing:
            if r.get("type") == rtype and (r.get("host") or "@") == norm_host and str(r.get("value")) == str(value):
                rid = r.get("id")
                if rid:
                    del_url = f"{self.BASE_URL}/dns/delete/{domain_name}/{rid}"
                    resp = requests.post(del_url, json=self._auth_payload(), timeout=12)
                    resp.raise_for_status()
                    removed_ids.append(rid)
        return {"success": True, "provider": self.name, "removed_ids": removed_ids}

    def get_url_forwarding(self, domain_name: str) -> Dict[str, Any]:
        """Porkbun v3: POST /domain/getUrlForwarding/{domain}."""
        clean = str(domain_name or "").strip().lower()
        resp = requests.post(f"{self.BASE_URL}/domain/getUrlForwarding/{clean}", json=self._auth_payload(), timeout=12)
        data = resp.json() if resp.content else {}
        if not isinstance(data, dict):
            data = {}
        if resp.status_code >= 400 or str(data.get("status") or "").upper() == "ERROR":
            msg = str(data.get("message") or resp.text or f"HTTP {resp.status_code}")[:200]
            raise RuntimeError(f"Porkbun getUrlForwarding: {msg}")
        return {"success": True, "provider": self.name, "domain_name": clean, "forwards": data.get("forwards") or []}

    def delete_url_forward(self, domain_name: str, record_id: str) -> Dict[str, Any]:
        """Porkbun v3: POST /domain/deleteUrlForward/{domain}/{id}."""
        clean = str(domain_name or "").strip().lower()
        rid = str(record_id or "").strip()
        resp = requests.post(
            f"{self.BASE_URL}/domain/deleteUrlForward/{clean}/{urllib.parse.quote(rid, safe='')}",
            json=self._auth_payload(),
            timeout=12,
        )
        data = resp.json() if resp.content else {}
        if not isinstance(data, dict):
            data = {}
        if resp.status_code >= 400 or str(data.get("status") or "").upper() == "ERROR":
            msg = str(data.get("message") or resp.text or f"HTTP {resp.status_code}")[:200]
            raise RuntimeError(f"Porkbun deleteUrlForward: {msg}")
        return {"success": True, "provider": self.name, "domain_name": clean, "removed_id": rid}

    def add_url_forward(
        self,
        domain_name: str,
        location: str,
        subdomain: str = "",
        forward_type: str = "permanent",
        include_path: str = "no",
        wildcard: str = "no",
    ) -> Dict[str, Any]:
        """Porkbun v3: POST /domain/addUrlForward/{domain} (wildcard='no' by default to keep subdomains/MX safe)."""
        clean = str(domain_name or "").strip().lower()
        payload = self._auth_payload({
            "subdomain": subdomain or "",
            "location": location,
            "type": forward_type or "permanent",
            "includePath": include_path or "no",
            "wildcard": wildcard or "no",
        })
        resp = requests.post(f"{self.BASE_URL}/domain/addUrlForward/{clean}", json=payload, timeout=12)
        data = resp.json() if resp.content else {}
        if not isinstance(data, dict):
            data = {}
        if resp.status_code >= 400 or str(data.get("status") or "").upper() == "ERROR":
            msg = str(data.get("message") or resp.text or f"HTTP {resp.status_code}")[:200]
            raise RuntimeError(f"Porkbun addUrlForward: {msg}")
        return {
            "success": True,
            "provider": self.name,
            "domain_name": clean,
            "subdomain": subdomain or "@",
            "location": location,
            "type": payload["type"],
            "includePath": payload["includePath"],
            "wildcard": payload["wildcard"],
        }

    def set_auto_renew(self, domain_name: str, auto_renew: bool = True) -> Dict[str, Any]:
        """Porkbun v3: /domain/updateAutoRenew/{domain}."""
        clean = str(domain_name).strip().lower()
        url = f"{self.BASE_URL}/domain/updateAutoRenew/{clean}"
        payload = self._auth_payload({"status": "on" if auto_renew else "off"})
        resp = requests.post(url, json=payload, timeout=12)
        resp.raise_for_status()
        return {"success": True, "provider": self.name, "domain_name": clean, "auto_renew": bool(auto_renew)}

    def get_tld_pricing(self, tld: str) -> Dict[str, Any]:
        """Porkbun v3: /pricing/get (public/authenticated endpoint returning registration, renewal, transfer)."""
        clean_tld = str(tld).strip().lower().lstrip(".")
        resp = requests.post(f"{self.BASE_URL}/pricing/get", json=self._auth_payload() if self.is_configured() else {}, timeout=12)
        resp.raise_for_status()
        pricing = (resp.json() or {}).get("pricing") or {}
        t_data = pricing.get(clean_tld) or {}
        if not t_data:
            return {"success": False, "provider": self.name, "tld": clean_tld, "error": "TLD not supported"}
        return {
            "success": True,
            "provider": self.name,
            "tld": clean_tld,
            "registration_usd": float(t_data["registration"]) if t_data.get("registration") else None,
            "renewal_usd": float(t_data["renewal"]) if t_data.get("renewal") else None,
            "transfer_usd": float(t_data["transfer"]) if t_data.get("transfer") else None,
        }

    def check_availability(self, domain_name: str) -> Dict[str, Any]:
        """POST /domain/checkDomain/{domain}: REAL availability (never True by default).
        Not configured or network/API error -> available=None (unknown, not to be guessed)."""
        clean = str(domain_name).strip().lower()
        if not self.is_configured():
            return {
                "provider": self.name,
                "domain_name": clean,
                "available": None,
                "price_usd": None,
                "message": "Porkbun API not configured (availability unknown)"
            }
        try:
            url = f"{self.BASE_URL}/domain/checkDomain/{clean}"
            resp = self._post_with_retry(url, self._auth_payload(), timeout=12)
            data = resp.json() if resp.content else {}
            if not isinstance(data, dict):
                data = {}
            if resp.status_code >= 400:
                raise RuntimeError(f"Porkbun HTTP {resp.status_code}: {resp.text[:150]}")
            avail = str(data.get("avail") or "").strip().lower()
            if avail not in ("yes", "no"):
                return {
                    "provider": self.name,
                    "domain_name": clean,
                    "available": None,
                    "price_usd": None,
                    "error": f"Unexpected Porkbun availability response (avail={data.get('avail')!r})"
                }
            price_usd = None
            for pk in ("premiumPrice", "price"):
                try:
                    p_val = float(data.get(pk))
                    if p_val > 0:
                        price_usd = round(p_val, 2)
                        break
                except (TypeError, ValueError):
                    continue
            return {
                "provider": self.name,
                "domain_name": clean,
                "available": avail == "yes",
                "price_usd": price_usd
            }
        except Exception as e:
            return {
                "provider": self.name,
                "domain_name": clean,
                "available": None,
                "price_usd": None,
                "error": str(e)[:150]
            }


# ==============================================================================
# 6. GODADDY ADAPTER (REST SSO-KEY)
# ==============================================================================

class GoDaddyAdapter(BaseRegistrarAdapter):
    BASE_URL = "https://api.godaddy.com/v1"
    BASE_URL_V2 = "https://api.godaddy.com/v2"
    CONSOLE_URL = "https://dce.godaddy.com/manage/{domain}/dns"

    def __init__(self):
        super().__init__("GoDaddy")
        self._customer_id_cache: Dict[str, str] = {}

    @property
    def api_key(self) -> str:
        return os.getenv("GODADDY_API_KEY", "").strip()

    @property
    def api_secret(self) -> str:
        return os.getenv("GODADDY_API_SECRET", "").strip()

    def is_configured(self) -> bool:
        return bool(self.api_key and self.api_secret)

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"sso-key {self.api_key}:{self.api_secret}",
            "Content-Type": "application/json"
        }

    def _request(self, method: str, url: str, timeout: int = 12, **kwargs) -> requests.Response:
        kwargs.setdefault("headers", self._headers())
        kwargs.setdefault("timeout", timeout)
        fn = {
            "GET": requests.get,
            "POST": requests.post,
            "PUT": requests.put,
            "PATCH": requests.patch,
            "DELETE": requests.delete,
        }.get(str(method).upper())
        resp = None
        for attempt in range(3):
            resp = fn(url, **kwargs) if fn else requests.request(method, url, **kwargs)
            if resp.status_code == 429 and attempt < 2:
                try:
                    wait = int(resp.headers.get("Retry-After") or (2 * (attempt + 1)))
                except (TypeError, ValueError):
                    wait = 2 * (attempt + 1)
                time.sleep(min(max(wait, 1), 30))
                continue
            return resp
        return resp

    def check_api_status(self) -> Dict[str, Any]:
        if not self.is_configured():
            return {"status": "not_configured", "message": "GODADDY_API_KEY / GODADDY_API_SECRET not configured"}
        try:
            resp = self._request("GET", f"{self.BASE_URL}/domains?limit=1", timeout=10)
            if resp.status_code == 200:
                return {"status": "ok", "message": "GoDaddy API connected"}
            if resp.status_code == 401:
                return {"status": "invalid_key", "message": "Invalid GoDaddy key (401)",
                        "detail": "Check GODADDY_API_KEY + GODADDY_API_SECRET at developer.godaddy.com"}
            if resp.status_code == 403:
                return {"status": "forbidden", "message": "Access denied (403)",
                        "detail": "GoDaddy requires 1+ domain (or Discount Domain Club) for DNS/Management API, and 50+ domains for Availability API"}
            return {"status": "error", "message": f"Unexpected error ({resp.status_code})", "detail": resp.text[:150]}
        except Exception as e:
            return {"status": "unreachable", "message": "GoDaddy API unreachable", "detail": str(e)[:150]}

    def get_domain_info(self, domain_name: str) -> Dict[str, Any]:
        url = f"{self.BASE_URL}/domains/{domain_name}"
        resp = self._request("GET", url, timeout=12)
        resp.raise_for_status()
        data = resp.json() or {}
        exp_raw = str(data.get("expires") or "")
        return {
            "success": True,
            "provider": self.name,
            "domain_name": domain_name,
            "expiration_date": exp_raw[:10] if exp_raw else None,
            "nameservers": data.get("nameServers") or [],
            "auto_renew": bool(data.get("renewAuto", False)),
            "transfer_locked": bool(data.get("locked", True))
        }

    def list_portfolio_domains(self) -> List[Dict[str, Any]]:
        """GET /v1/domains fully paged with the 'marker' cursor.

        The GoDaddy API caps a page at 500 domains: the loop sends
        marker=<last domain of the previous page> until a short page is
        returned. Safety cap: 50 pages (25 000 domains) - far above any real
        account, and a hard stop against a stuck cursor."""
        if not self.is_configured():
            return []
        out, seen = [], set()
        marker = None
        for _page in range(50):
            params = {"limit": 500, "statuses": "ACTIVE"}
            if marker:
                params["marker"] = marker
            resp = self._request("GET", f"{self.BASE_URL}/domains", params=params, timeout=15)
            resp.raise_for_status()
            items = resp.json() or []
            if not isinstance(items, list) or not items:
                break
            for d in items:
                if not isinstance(d, dict):
                    continue
                name = (d.get("domain") or "").strip().lower()
                if not name or name in seen:
                    continue
                seen.add(name)
                exp_raw = str(d.get("expires") or "")
                out.append({
                    "domain_name": name,
                    "registrar": self.name,
                    "expiration_date": exp_raw[:10] if exp_raw else None,
                    "nameservers": d.get("nameServers") or [],
                    "auto_renew": bool(d.get("renewAuto", False)),
                })
            # Short page = last page (the API returned fewer than 'limit').
            if len(items) < 500:
                break
            next_marker = (items[-1] or {}).get("domain") if isinstance(items[-1], dict) else None
            if not next_marker or next_marker == marker:
                # No cursor advance: stop instead of looping on the same page.
                break
            marker = str(next_marker).strip().lower()
        return out

    def set_nameservers(self, domain_name: str, nameservers: List[str]) -> Dict[str, Any]:
        url = f"{self.BASE_URL}/domains/{domain_name}"
        payload = {"nameServers": nameservers}
        resp = self._request("PATCH", url, json=payload, timeout=12)
        resp.raise_for_status()
        return {"success": True, "provider": self.name, "domain_name": domain_name, "nameservers": nameservers}

    def reset_nameservers_to_default(self, domain_name: str) -> Dict[str, Any]:
        return {
            "success": False,
            "manual_required": True,
            "provider": self.name,
            "domain_name": domain_name,
            "nameservers": [],
            "console_url": self.get_deep_link(domain_name),
            "message": (
                f"GoDaddy assigns per-domain default nameservers (domaincontrol.com) and has no "
                f"reset-to-default API. Provide saved base_nameservers or reset to GoDaddy Default "
                f"manually in the console ({self.get_deep_link(domain_name)})."
            ),
        }

    def list_dns_records(self, domain_name: str) -> Dict[str, Any]:
        url = f"{self.BASE_URL}/domains/{domain_name}/records"
        resp = self._request("GET", url, timeout=12)
        resp.raise_for_status()
        data = resp.json() or []
        normalized = []
        for r in data:
            if not isinstance(r, dict):
                continue
            normalized.append({
                **r,
                "type": str(r.get("type") or "").upper(),
                "host": r.get("name") or "@",
                "value": r.get("data") or ""
            })
        return {"success": True, "provider": self.name, "domain_name": domain_name, "records": normalized}

    def add_dns_record(self, domain_name: str, record_type: str, host: str, value: str, ttl: int = 600) -> Dict[str, Any]:
        """Additive DNS record push via PATCH /v1/domains/{domain}/records (never overwrites existing records)."""
        norm_host = (host or "@").strip() or "@"
        rtype = record_type.upper().strip()
        try:
            existing = self.list_dns_records(domain_name).get("records") or []
            for r in existing:
                if r.get("type") == rtype and (r.get("host") or "@") == norm_host and str(r.get("value")) == str(value):
                    return {"success": True, "provider": self.name, "already_present": True}
        except Exception:
            pass

        url = f"{self.BASE_URL}/domains/{domain_name}/records"
        rec_item: Dict[str, Any] = {
            "type": rtype,
            "name": norm_host,
            "data": value,
            "ttl": max(600, int(ttl or 600))
        }
        if rtype == "MX":
            rec_item["priority"] = 10
        resp = self._request("PATCH", url, json=[rec_item], timeout=12)
        if resp.status_code >= 400:
            raise RuntimeError(f"GoDaddy DNS HTTP {resp.status_code}: {resp.text[:250]}")
        return {"success": True, "provider": self.name, "record": rec_item}

    def remove_dns_record(self, domain_name: str, record_type: str, host: str, value: str) -> Dict[str, Any]:
        norm_host = (host or "@").strip() or "@"
        rtype = record_type.upper().strip()
        existing = self.list_dns_records(domain_name).get("records") or []
        same_bucket = [
            r for r in existing
            if r.get("type") == rtype and (r.get("host") or "@") == norm_host
        ]
        remaining_bucket = [r for r in same_bucket if str(r.get("value")) != str(value)]
        if len(remaining_bucket) == len(same_bucket):
            return {"success": True, "provider": self.name, "removed": False}
        if not remaining_bucket:
            del_url = f"{self.BASE_URL}/domains/{domain_name}/records/{rtype}/{norm_host}"
            resp = self._request("DELETE", del_url, timeout=12)
            if resp.status_code >= 400:
                raise RuntimeError(f"GoDaddy DNS HTTP {resp.status_code}: {resp.text[:250]}")
        else:
            put_url = f"{self.BASE_URL}/domains/{domain_name}/records/{rtype}/{norm_host}"
            payload = [{"data": r.get("value"), "ttl": max(600, int(r.get("ttl") or 600))} for r in remaining_bucket]
            resp = self._request("PUT", put_url, json=payload, timeout=12)
            if resp.status_code >= 400:
                raise RuntimeError(f"GoDaddy DNS HTTP {resp.status_code}: {resp.text[:250]}")
        return {"success": True, "provider": self.name, "removed": True}

    def get_customer_id(self, domain_name: Optional[str] = None) -> str:
        """Resolve and cache GoDaddy UUID customerId for v2 forwarding endpoints."""
        env_cid = os.getenv("GODADDY_CUSTOMER_ID", "").strip()
        if env_cid:
            return env_cid
        cache_key = self.api_key or "__default__"
        cached = self._customer_id_cache.get(cache_key)
        if cached:
            return cached

        shopper_id = os.getenv("GODADDY_SHOPPER_ID", "").strip()
        if shopper_id:
            resp = self._request(
                "GET",
                f"{self.BASE_URL}/shoppers/{urllib.parse.quote(shopper_id, safe='')}",
                params={"includes": "customerId"},
                timeout=12,
            )
            if resp.status_code == 403:
                raise RuntimeError(f"GoDaddy v2 forwarding customerId lookup blocked (403 / 2SV required): {resp.text[:180]}")
            if resp.status_code < 400:
                data = resp.json() if resp.content else {}
                cid = str((data or {}).get("customerId") or "").strip()
                if cid:
                    self._customer_id_cache[cache_key] = cid
                    return cid

        resp = self._request("GET", f"{self.BASE_URL}/shoppers/me", params={"includes": "customerId"}, timeout=12)
        if resp.status_code == 403:
            raise RuntimeError(f"GoDaddy v2 forwarding customerId lookup blocked (403 / 2SV required): {resp.text[:180]}")
        if resp.status_code < 400:
            data = resp.json() if resp.content else {}
            cid = str((data or {}).get("customerId") or "").strip()
            if cid:
                self._customer_id_cache[cache_key] = cid
                return cid

        if domain_name:
            clean = str(domain_name).strip().lower()
            d_resp = self._request("GET", f"{self.BASE_URL}/domains/{clean}", timeout=12)
            if d_resp.status_code == 403:
                raise RuntimeError(f"GoDaddy v2 forwarding customerId lookup blocked (403 / 2SV required): {d_resp.text[:180]}")
            if d_resp.status_code < 400:
                d_data = d_resp.json() if d_resp.content else {}
                cid = str((d_data or {}).get("customerId") or "").strip()
                if cid:
                    self._customer_id_cache[cache_key] = cid
                    return cid
                sid = str((d_data or {}).get("shopperId") or "").strip()
                if sid:
                    s_resp = self._request(
                        "GET",
                        f"{self.BASE_URL}/shoppers/{urllib.parse.quote(sid, safe='')}",
                        params={"includes": "customerId"},
                        timeout=12,
                    )
                    if s_resp.status_code == 403:
                        raise RuntimeError(f"GoDaddy v2 forwarding customerId lookup blocked (403 / 2SV required): {s_resp.text[:180]}")
                    if s_resp.status_code < 400:
                        s_data = s_resp.json() if s_resp.content else {}
                        cid = str((s_data or {}).get("customerId") or "").strip()
                        if cid:
                            self._customer_id_cache[cache_key] = cid
                            return cid

        raise RuntimeError("GoDaddy customerId unavailable (configure GODADDY_CUSTOMER_ID or check API permissions)")

    def get_forwarding(self, domain_name: str) -> Dict[str, Any]:
        """GoDaddy v2: GET /v2/customers/{customerId}/domains/forwards/{fqdn}."""
        fqdn = str(domain_name or "").strip().lower()
        cid = self.get_customer_id(fqdn)
        url = f"{self.BASE_URL_V2}/customers/{urllib.parse.quote(cid, safe='')}/domains/forwards/{fqdn}"
        resp = self._request("GET", url, timeout=12)
        if resp.status_code == 404:
            return {"success": True, "provider": self.name, "domain_name": fqdn, "active": False, "forward": None}
        if resp.status_code == 403:
            raise RuntimeError(f"GoDaddy v2 forwarding blocked (403 / 2SV required): {resp.text[:180]}")
        if resp.status_code >= 400:
            raise RuntimeError(f"GoDaddy v2 forwarding GET HTTP {resp.status_code}: {resp.text[:180]}")
        data = resp.json() if resp.content else {}
        return {"success": True, "provider": self.name, "domain_name": fqdn, "active": bool(data), "forward": data}

    def delete_forwarding(self, domain_name: str) -> Dict[str, Any]:
        """GoDaddy v2: DELETE /v2/customers/{customerId}/domains/forwards/{fqdn}."""
        fqdn = str(domain_name or "").strip().lower()
        cid = self.get_customer_id(fqdn)
        url = f"{self.BASE_URL_V2}/customers/{urllib.parse.quote(cid, safe='')}/domains/forwards/{fqdn}"
        resp = self._request("DELETE", url, timeout=12)
        if resp.status_code == 404:
            return {"success": True, "provider": self.name, "domain_name": fqdn, "removed": False, "already_absent": True}
        if resp.status_code == 403:
            raise RuntimeError(f"GoDaddy v2 forwarding DELETE blocked (403 / 2SV required): {resp.text[:180]}")
        if resp.status_code >= 400:
            raise RuntimeError(f"GoDaddy v2 forwarding DELETE HTTP {resp.status_code}: {resp.text[:180]}")
        return {"success": True, "provider": self.name, "domain_name": fqdn, "removed": True}

    def set_forwarding(self, domain_name: str, target_url: str, redirect_type: str = "REDIRECT_PERMANENT") -> Dict[str, Any]:
        """GoDaddy v2: PUT /v2/customers/{customerId}/domains/forwards/{fqdn}."""
        fqdn = str(domain_name or "").strip().lower()
        cid = self.get_customer_id(fqdn)
        url = f"{self.BASE_URL_V2}/customers/{urllib.parse.quote(cid, safe='')}/domains/forwards/{fqdn}"
        resp = self._request("PUT", url, json={"type": redirect_type, "url": target_url}, timeout=12)
        if resp.status_code == 403:
            raise RuntimeError(f"GoDaddy v2 forwarding PUT blocked (403 / 2SV required): {resp.text[:180]}")
        if resp.status_code >= 400:
            raise RuntimeError(f"GoDaddy v2 forwarding PUT HTTP {resp.status_code}: {resp.text[:180]}")
        return {"success": True, "provider": self.name, "domain_name": fqdn, "url": target_url, "type": redirect_type}

    def get_auth_code(self, domain_name: str) -> Dict[str, Any]:
        """GoDaddy v1: GET /v1/domains/{domain} exposes authCode."""
        clean = str(domain_name).strip().lower()
        resp = self._request("GET", f"{self.BASE_URL}/domains/{clean}", timeout=12)
        resp.raise_for_status()
        data = resp.json() or {}
        return {
            "success": bool(data.get("authCode")),
            "provider": self.name,
            "domain_name": clean,
            "auth_code": data.get("authCode")
        }

    def set_transfer_lock(self, domain_name: str, is_locked: bool = True) -> Dict[str, Any]:
        """GoDaddy v1: PATCH /v1/domains/{domain} {"locked": bool}."""
        clean = str(domain_name).strip().lower()
        resp = self._request("PATCH", f"{self.BASE_URL}/domains/{clean}", json={"locked": bool(is_locked)}, timeout=12)
        resp.raise_for_status()
        return {"success": True, "provider": self.name, "domain_name": clean, "is_locked": bool(is_locked)}

    def set_auto_renew(self, domain_name: str, auto_renew: bool = True) -> Dict[str, Any]:
        """GoDaddy v1: PATCH /v1/domains/{domain} {"renewAuto": bool}."""
        clean = str(domain_name).strip().lower()
        resp = self._request("PATCH", f"{self.BASE_URL}/domains/{clean}", json={"renewAuto": bool(auto_renew)}, timeout=12)
        resp.raise_for_status()
        return {"success": True, "provider": self.name, "domain_name": clean, "auto_renew": bool(auto_renew)}

    def check_availability(self, domain_name: str) -> Dict[str, Any]:
        url = f"{self.BASE_URL}/domains/available?domain={domain_name}"
        resp = self._request("GET", url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        price_val = data.get("price")
        price_usd = (price_val / 1000000.0) if price_val else None
        return {
            "provider": self.name,
            "domain_name": domain_name,
            "available": bool(data.get("available", False)),
            "price_usd": round(price_usd, 2) if price_usd else None
        }


# ==============================================================================
# 7. MANUAL ASSISTED ADAPTER (The Zero-Frustration Fallback)
# ==============================================================================

class ManualAssistedAdapter(BaseRegistrarAdapter):
    DEEP_LINKS = {
        "spaceship": "https://www.spaceship.com/application/domains/{domain}",
        "namecheap": "https://ap.www.namecheap.com/domains/domaincontrolpanel/{domain}/domain",
        "dynadot": "https://www.dynadot.com/account/domain/name/manage.html",
        "porkbun": "https://porkbun.com/account/domainsSpeedy",
        "godaddy": "https://dce.godaddy.com/manage/{domain}/dns",
        "unstoppable domains": "https://unstoppabledomains.com/manage"
    }

    def __init__(self, registrar_name: str = "Manual / Unconfigured"):
        super().__init__(registrar_name)

    def is_configured(self) -> bool:
        return False

    def is_api_reachable(self) -> bool:
        return False

    def get_deep_link(self, domain_name: str) -> str:
        key = self.name.lower().strip()
        template = self.DEEP_LINKS.get(key, "https://www.google.com/search?q={domain}+dns+management")
        return template.format(domain=domain_name)

    def get_domain_info(self, domain_name: str) -> Dict[str, Any]:
        return {
            "success": True,
            "provider": self.name,
            "mode": "MANUAL_ASSISTED",
            "domain_name": domain_name,
            "deep_link": self.get_deep_link(domain_name),
            "instructions": [
                f"1. Open your {self.name} DNS control panel using the direct button.",
                "2. Apply or verify your Nameservers / Records.",
                "3. Click 'Mark Verified' in your CRM to sync."
            ]
        }

    def set_nameservers(self, domain_name: str, nameservers: List[str]) -> Dict[str, Any]:
        return {
            "success": True,
            "provider": self.name,
            "mode": "MANUAL_ASSISTED",
            "domain_name": domain_name,
            "deep_link": self.get_deep_link(domain_name),
            "clipboard_copy": nameservers,
            "message": f"API keys for {self.name} not set. Click 'Open Console' to paste nameservers."
        }

    def add_dns_record(self, domain_name: str, record_type: str, host: str, value: str, ttl: int = 300) -> Dict[str, Any]:
        return {
            "success": True,
            "provider": self.name,
            "mode": "MANUAL_ASSISTED",
            "domain_name": domain_name,
            "deep_link": self.get_deep_link(domain_name),
            "record": {"type": record_type, "host": host, "value": value, "ttl": ttl}
        }

    def check_availability(self, domain_name: str) -> Dict[str, Any]:
        return {
            "provider": self.name,
            "domain_name": domain_name,
            "mode": "MANUAL_ASSISTED",
            "available": None,
            "price_usd": None,
            "message": f"{self.name} API credentials not configured."
        }


# ==============================================================================
# 8. REGISTRAR MANAGER (Factory & Intelligent Router)
# ==============================================================================

# PERF (2026-11-23): get_supported_statuses() made 6 SEQUENTIAL HTTP calls
# to the registrar APIs (~9 s per dashboard load, /api/portfolio).
# Now: checks in parallel (ThreadPoolExecutor) + TTL cache.
# The TTL is configurable via the REG_STATUS_TTL env (seconds, default 120).
# If the evaluation fails, the last known value is reused.
_REG_STATUS_TTL = float(os.environ.get('REG_STATUS_TTL', '120'))
_REG_STATUS_CACHE = {'ts': 0.0, 'value': None}
_REG_STATUS_LOCK = threading.Lock()


def _registrar_reachability(adapter) -> bool:
    """is_configured + is_api_reachable, isolated per adapter (a crash must
    not fail the other 5)."""
    try:
        return bool(adapter.is_configured() and adapter.is_api_reachable())
    except Exception:
        return False


def _compute_registrar_statuses() -> Dict[str, bool]:
    """The 6 reachability checks in parallel (worst case = the slowest one)."""
    adapters = [
        SpaceshipAdapter(),
        NamecheapAdapter(),
        UnstoppableAdapter(),
        DynadotAdapter(),
        PorkbunAdapter(),
        GoDaddyAdapter(),
    ]
    with ThreadPoolExecutor(max_workers=6) as pool:
        return {a.name: ok for a, ok in zip(adapters, pool.map(_registrar_reachability, adapters))}


class RegistrarManager:
    """Central router resolving domains to API adapters or manual fallback"""

    _REGISTRY = {
        "spaceship": SpaceshipAdapter,
        "namecheap": NamecheapAdapter,
        "unstoppable": UnstoppableAdapter,
        "unstoppable domains": UnstoppableAdapter,
        "dynadot": DynadotAdapter,
        "porkbun": PorkbunAdapter,
        "godaddy": GoDaddyAdapter
    }

    @staticmethod
    def is_cloudflare_ns(ns_list: Optional[List[str]]) -> bool:
        """Detect if nameservers belong to Cloudflare (*.ns.cloudflare.com)."""
        return is_cloudflare_nameservers(ns_list)

    @staticmethod
    def dns_provider_from_nameservers(ns_string: str) -> str:
        """Best-effort mapping of a nameserver set to the DNS provider that
        actually serves the zone (the authoritative DNS). Returns a label
        compatible with get_adapter() (or '' when unknown): the TXT
        verification push must reach the REAL provider, not the label stored
        in domains.registrar (e.g. a domain labelled 'Unstoppable Domains'
        but delegated to Spaceship nameservers)."""
        ns = (ns_string or '').lower()
        if not ns.strip():
            return ''
        if 'ns.cloudflare.com' in ns:
            return 'Cloudflare'
        if 'spaceship.net' in ns:
            return 'Spaceship'
        if 'unstoppabledomains.com' in ns:
            return 'Unstoppable Domains'
        if 'atom.com' in ns:
            return 'Atom'
        if 'namecheap.com' in ns or 'registrar-servers.com' in ns:
            return 'Namecheap'
        if 'dynadot.com' in ns or 'dyna-ns.net' in ns:
            return 'Dynadot'
        if 'porkbun.com' in ns:
            return 'Porkbun'
        if 'domaincontrol.com' in ns:
            return 'GoDaddy'
        return ''

    @classmethod
    def get_adapter(cls, registrar_name: Optional[str]) -> BaseRegistrarAdapter:
        if not registrar_name:
            return ManualAssistedAdapter("Unknown Registrar")

        norm = registrar_name.lower().strip()
        adapter_cls = cls._REGISTRY.get(norm)

        if not adapter_cls:
            return ManualAssistedAdapter(registrar_name)

        adapter_instance = adapter_cls()
        if not adapter_instance.is_configured():
            return ManualAssistedAdapter(adapter_instance.name)

        return adapter_instance

    @classmethod
    def get_all_configured_adapters(cls) -> List[BaseRegistrarAdapter]:
        """Return instances of all configured registrar adapters."""
        adapters = [
            SpaceshipAdapter(),
            DynadotAdapter(),
            NamecheapAdapter(),
            UnstoppableAdapter(),
            PorkbunAdapter(),
            GoDaddyAdapter(),
        ]
        return [a for a in adapters if a.is_configured()]

    @classmethod
    def get_supported_statuses(cls) -> Dict[str, bool]:
        """Returns API configuration + reachability for all 6 registrars.

        PERF (2026-11-23): checks in parallel + TTL cache (REG_STATUS_TTL,
        default 120 s). The first call after expiration makes the 6
        HTTP checks in parallel (~4 s worst case); the following calls are instant.
        """
        now = time.time()
        with _REG_STATUS_LOCK:
            cached = _REG_STATUS_CACHE
            if cached['value'] is not None and now - cached['ts'] < _REG_STATUS_TTL:
                return dict(cached['value'])
        try:
            value = _compute_registrar_statuses()
        except Exception:
            # Fallback: last known value even if the TTL is expired
            with _REG_STATUS_LOCK:
                if _REG_STATUS_CACHE['value'] is not None:
                    return dict(_REG_STATUS_CACHE['value'])
            raise
        with _REG_STATUS_LOCK:
            _REG_STATUS_CACHE['ts'] = time.time()
            _REG_STATUS_CACHE['value'] = value
        return dict(value)

    @classmethod
    def query_rdap_authority(cls, domain_name: str) -> Dict[str, Any]:
        """Queries the RDAP authority of the TLD registry to get the real expiration
        date and the real status.

        The .net has its own Verisign RDAP endpoint (/net/v1/) - the
        (/com/v1/) branch shared by ('com','net') returned data from the
        wrong registry for .net domains."""
        tld = domain_name.split('.')[-1].lower() if '.' in domain_name else 'com'
        rdap_url = f"https://rdap.org/domain/{domain_name}"
        if tld == 'com':
            rdap_url = f"https://rdap.verisign.com/com/v1/domain/{domain_name}"
        elif tld == 'net':
            rdap_url = f"https://rdap.verisign.com/net/v1/domain/{domain_name}"
        elif tld == 'org':
            rdap_url = f"https://rdap.publicinterestregistry.org/rdap/domain/{domain_name}"

        try:
            resp = requests.get(rdap_url, headers={"Accept": "application/rdap+json, application/json"}, timeout=6)
            if resp.status_code == 200:
                data = resp.json()
                detected_registrar = "Unknown"
                entities = data.get("entities", [])
                for ent in entities:
                    roles = ent.get("roles", [])
                    if "registrar" in roles:
                        vcard = ent.get("vcardArray", [])
                        if len(vcard) > 1:
                            for prop in vcard[1]:
                                if prop[0] == "fn":
                                    detected_registrar = prop[3]
                                    break
                        if detected_registrar == "Unknown" and ent.get("handle"):
                            detected_registrar = ent.get("handle")
                        break

                exp_date = None
                for ev in data.get("events", []):
                    if ev.get("eventAction") == "expiration":
                        exp_date = ev.get("eventDate", "").split("T")[0]
                        break

                ns_list = []
                for ns_item in data.get("nameservers", []):
                    ns_name = ns_item.get("ldhName")
                    if ns_name:
                        ns_list.append(ns_name.lower())

                return {
                    "is_registered": True,
                    "status": "TAKEN",
                    "registrar": detected_registrar,
                    "expiration_date": exp_date,
                    "nameservers": ns_list,
                    # ICANN registry statuses (active, expired, autoRenewDisable,
                    # redemptionPeriod, pendingDelete, ...) -> post-expiration lifecycle stage.
                    "statuses": data.get("status") or []
                }
            elif resp.status_code == 404:
                return {
                    "is_registered": False,
                    "status": "AVAILABLE",
                    "registrar": None,
                    "expiration_date": None,
                    "nameservers": [],
                    "statuses": []
                }
        except Exception as e:
            print(f"[RDAP WARN] Error querying {rdap_url}: {e}")

        return {"is_registered": None, "status": "UNKNOWN", "registrar": None, "statuses": None}

    @classmethod
    def normalize_registrar_name(cls, raw_name: str) -> str:
        if not raw_name:
            return "Other"
        low = raw_name.lower()
        if "dynadot" in low:
            return "Dynadot"
        if "spaceship" in low:
            return "Spaceship"
        if "namecheap" in low:
            return "Namecheap"
        if "porkbun" in low:
            return "Porkbun"
        if "godaddy" in low:
            return "GoDaddy"
        if "unstoppable" in low:
            return "Unstoppable Domains"
        return raw_name

    @classmethod
    def check_multi_availability(cls, domain_name: str) -> Dict[str, Any]:
        import concurrent.futures

        rdap_info = cls.query_rdap_authority(domain_name)
        is_taken = (rdap_info.get("is_registered") is True)

        adapters = [
            SpaceshipAdapter(),
            PorkbunAdapter(),
            NamecheapAdapter(),
            DynadotAdapter(),
            GoDaddyAdapter(),
            UnstoppableAdapter()
        ]

        def query_single(adapter: BaseRegistrarAdapter) -> Dict[str, Any]:
            if is_taken:
                return {
                    "provider": adapter.name,
                    "domain_name": domain_name,
                    "available": False,
                    "price_usd": None,
                    "current_registrar": rdap_info.get("registrar"),
                    "message": f"Registered at {rdap_info.get('registrar') or 'Registry'}"
                }

            try:
                if not adapter.is_configured():
                    manual = ManualAssistedAdapter(adapter.name)
                    res = manual.check_availability(domain_name)
                    tld = domain_name.split('.')[-1].lower() if '.' in domain_name else 'com'
                    est_price = None
                    try:
                        import sqlite3 as _sq
                        _data_dir = os.getenv("CRM_DATA_DIR", "").strip() or _PROJECT_ROOT
                        _db_p = os.path.join(_data_dir, "portfolio.db")
                        if os.path.isfile(_db_p):
                            _c = _sq.connect(_db_p, timeout=5)
                            _r = _c.execute(
                                "SELECT AVG(renewal_cost) FROM domains WHERE lower(tld) = ? AND renewal_cost > 0",
                                ("." + tld.lstrip("."),)
                            ).fetchone()
                            if _r and _r[0]:
                                est_price = round(float(_r[0]), 2)
                            _c.close()
                    except Exception:
                        pass
                    if est_price is None:
                        _env_rc = os.getenv("DEFAULT_RENEWAL_COST_USD", "").strip()
                        est_price = float(_env_rc) if _env_rc else None
                    res['available'] = True if rdap_info.get("is_registered") is False else None
                    res['estimated_price_usd'] = est_price
                    res['deep_link'] = f"https://www.google.com/search?q={adapter.name}+domain+register+{domain_name}"
                    return res

                res = adapter.check_availability(domain_name)
                if is_taken:
                    res['available'] = False
                    res['price_usd'] = None
                return res
            except Exception as e:
                return {
                    "provider": adapter.name,
                    "domain_name": domain_name,
                    "available": False if is_taken else None,
                    "price_usd": None,
                    "error": str(e)
                }

        results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            future_to_adapter = {executor.submit(query_single, a): a for a in adapters}
            for future in concurrent.futures.as_completed(future_to_adapter, timeout=10):
                try:
                    results.append(future.result())
                except Exception as exc:
                    adapter_obj = future_to_adapter[future]
                    results.append({
                        "provider": adapter_obj.name,
                        "domain_name": domain_name,
                        "available": None,
                        "error": str(exc)
                    })

        available_offers = [r for r in results if r.get("available") and r.get("price_usd") is not None]
        best_deal = None
        if available_offers:
            best_deal = min(available_offers, key=lambda x: x["price_usd"])

        return {
            "domain_name": domain_name,
            "results": results,
            "best_deal": best_deal,
            "summary": {
                "total_checked": len(results),
                "available_count": len(available_offers)
            }
        }

    @classmethod
    def compare_tld_renewal_prices(cls, tlds: Optional[List[str]] = None,
                                   deadline_seconds: float = 8.0) -> Dict[str, Any]:
        """Compares renewal and transfer rates per TLD across the configured registrars.

        `deadline_seconds` (default 8) is the strict duration of the parallel
        fetch, and the result includes `registrar_diagnostics`
        ({registrar: {status, count, error, configured}}) so the UI can show
        WHY a TLD has no offer instead of a fake "Optimal rates".
        """
        clean_tlds = [str(t).strip().lower().lstrip(".") for t in (tlds or ["com", "ai", "io", "si", "net", "org"]) if t]
        sp = SpaceshipAdapter()
        nc = NamecheapAdapter()
        pb = PorkbunAdapter()
        dd = DynadotAdapter()

        # ------------------------------------------------------------------
        # Parallel rate-card fetch with a strict deadline (default
        # 8 s) AND per-registrar diagnostics. concurrent.futures.wait is used
        # (instead of a sequential fut.result(timeout) loop) so one slow
        # registrar can no longer consume the whole budget and starve the other
        # three (head-of-line blocking). Every failure is captured verbatim in
        # `diagnostics` so the UI can show WHY a TLD has no offers instead of a
        # bogus "Optimal rates" badge with zero evidence.
        # ------------------------------------------------------------------
        configured = {
            "Porkbun": pb.is_configured(),
            "Spaceship": sp.is_configured(),
            "Namecheap": nc.is_configured(),
            "Dynadot": dd.is_configured(),
        }
        diagnostics: Dict[str, Any] = {
            name: {
                "status": "not_configured" if not ok else "pending",
                "count": 0,
                "error": None,
                "configured": bool(ok),
            }
            for name, ok in configured.items()
        }
        # Accumulator per registrar: {"ok": [res], "errors": [msg], "tlds": n}
        acc: Dict[str, Dict[str, Any]] = {
            n: {"ok": [], "errors": [], "tlds": 0} for n in configured
        }

        def _err_msg(exc: Exception) -> str:
            return f"{type(exc).__name__}: {str(exc)[:150]}"

        def _pb_fetch():
            """Porkbun: full rate-card catalogue (single authenticated call)."""
            try:
                resp = requests.post(f"{pb.BASE_URL}/pricing/get",
                                     json=pb._auth_payload(), timeout=7)
                if not resp.ok:
                    return {"kind": "error", "tld": None, "data": {},
                            "error": f"HTTP {resp.status_code} {resp.text[:120]}"}
                payload = resp.json() or {}
                if isinstance(payload, dict):
                    st = payload.get("status")
                    if st not in (None, 200, "success", "ok"):
                        return {"kind": "error", "tld": None, "data": {},
                                "error": f"API {st}: {str(payload.get('message'))[:120]}"}
                    pricing = payload.get("pricing")
                    return {"kind": "ok", "tld": None,
                            "data": pricing if isinstance(pricing, dict) else {}, "error": None}
                return {"kind": "error", "tld": None, "data": {},
                        "error": "unexpected payload shape"}
            except Exception as e:
                return {"kind": "error", "tld": None, "data": {}, "error": _err_msg(e)}

        def _one_tld(t, adapter):
            """Spaceship / Namecheap / Dynadot: per-TLD get_tld_pricing()."""
            try:
                r = adapter.get_tld_pricing(t) or {}
                if r.get("success"):
                    return {"kind": "ok", "tld": t, "data": r, "error": None}
                return {"kind": "error", "tld": t, "data": {},
                        "error": str(r.get("error") or "no pricing returned")[:150]}
            except Exception as e:
                return {"kind": "error", "tld": t, "data": {}, "error": _err_msg(e)}

        # Result maps consumed by the matrix below (initialised before the fetch
        # phase so they always exist, even if the fetch phase fails early).
        porkbun_all: Dict[str, Any] = {}
        sp_results: Dict[str, Any] = {}
        nc_results: Dict[str, Any] = {}
        dd_results: Dict[str, Any] = {}

        ex = ThreadPoolExecutor(max_workers=8)
        try:
            fmap: Dict[Any, Tuple[str, Optional[str]]] = {}
            if configured["Porkbun"]:
                fmap[ex.submit(_pb_fetch)] = ("Porkbun", None)
            for t in clean_tlds:
                if configured["Spaceship"]:
                    fmap[ex.submit(_one_tld, t, sp)] = ("Spaceship", t)
                if configured["Namecheap"]:
                    fmap[ex.submit(_one_tld, t, nc)] = ("Namecheap", t)
                if configured["Dynadot"]:
                    fmap[ex.submit(_one_tld, t, dd)] = ("Dynadot", t)

            if fmap:
                done, not_done = wait(list(fmap.keys()), timeout=deadline_seconds)
            else:
                done, not_done = [], []

            for fut in done:
                name, t = fmap[fut]
                acc[name]["tlds"] += 1
                try:
                    res = fut.result()
                except Exception as e:
                    res = {"kind": "error", "tld": t, "data": {}, "error": _err_msg(e)}
                if res.get("kind") == "ok":
                    acc[name]["ok"].append(res)
                else:
                    label = f"[{res.get('tld')}]" if res.get("tld") else ""
                    acc[name]["errors"].append(f"{label} {res.get('error') or 'unknown'}")
            for fut in not_done:
                name, t = fmap[fut]
                acc[name]["tlds"] += 1
                acc[name]["errors"].append(f"[{t or 'catalog'}] timeout after {deadline_seconds:g}s")

            # Populate the per-registrar result maps consumed by the matrix below.
            for name, bucket in acc.items():
                for res in bucket["ok"]:
                    if name == "Porkbun":
                        porkbun_all = res["data"]
                    elif res.get("tld") is not None:
                        target = {"Spaceship": sp_results,
                                  "Namecheap": nc_results,
                                  "Dynadot": dd_results}.get(name)
                        if target is not None:
                            target[res["tld"]] = res["data"]
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

        # Finalise diagnostics (status / count / error per registrar).
        for name, bucket in acc.items():
            diag = diagnostics[name]
            if not configured[name]:
                diag.update(status="not_configured", count=0, error=None)
                continue
            timeouts = [e for e in bucket["errors"] if "timeout" in e]
            real_errors = [e for e in bucket["errors"] if "timeout" not in e]
            ok_count = len(bucket["ok"])
            if name == "Porkbun":
                count = sum(1 for t in clean_tlds if t in porkbun_all)
            else:
                count = ok_count
            diag["count"] = count
            if ok_count > 0 and (name != "Porkbun" or count > 0):
                diag["status"] = "ok"
                diag["error"] = real_errors[0] if real_errors else None
            elif timeouts and not real_errors:
                diag["status"] = "timeout"
                diag["error"] = timeouts[0]
            elif real_errors:
                diag["status"] = "error"
                diag["error"] = real_errors[0]
            else:
                diag["status"] = "empty"
                diag["error"] = None

        matrix: Dict[str, Any] = {}
        for t in clean_tlds:
            offers = []
            # 1. Porkbun (public/authenticated catalogue)
            if t in porkbun_all and isinstance(porkbun_all[t], dict):
                td = porkbun_all[t]
                try:
                    ren = float(td.get("renewal") or 0)
                    trf = float(td.get("transfer") or 0)
                    reg = float(td.get("registration") or 0)
                    if ren > 0:
                        offers.append({
                            "registrar": "Porkbun",
                            "renewal_usd": round(ren, 2),
                            "transfer_usd": round(trf, 2) if trf > 0 else None,
                            "registration_usd": round(reg, 2) if reg > 0 else None
                        })
                except ValueError:
                    pass

            # 2. Spaceship
            sp_res = sp_results.get(t) or {}
            if sp_res:
                try:
                    p_raw = sp_res.get("pricing") or {}
                    ren = p_raw.get("renewal") or p_raw.get("renewPrice") or p_raw.get("renewalPrice")
                    trf = p_raw.get("transfer") or p_raw.get("transferPrice")
                    reg = p_raw.get("registration") or p_raw.get("registerPrice")
                    if isinstance(ren, dict):
                        ren = ren.get("price") or ren.get("amount")
                    if isinstance(trf, dict):
                        trf = trf.get("price") or trf.get("amount")
                    if isinstance(reg, dict):
                        reg = reg.get("price") or reg.get("amount")
                    if ren and float(ren) > 0:
                        offers.append({
                            "registrar": "Spaceship",
                            "renewal_usd": round(float(ren), 2),
                            "transfer_usd": round(float(trf), 2) if trf else None,
                            "registration_usd": round(float(reg), 2) if reg else None
                        })
                except Exception:
                    pass

            # 3. Namecheap
            nc_res = nc_results.get(t) or {}
            if nc_res.get("renewal_usd"):
                offers.append({
                    "registrar": "Namecheap",
                    "renewal_usd": nc_res["renewal_usd"],
                    "transfer_usd": nc_res.get("transfer_usd"),
                    "registration_usd": nc_res.get("registration_usd")
                })

            # 4. Dynadot
            dd_res = dd_results.get(t) or {}
            if dd_res.get("renewal_usd"):
                offers.append({
                    "registrar": "Dynadot",
                    "renewal_usd": dd_res["renewal_usd"],
                    "transfer_usd": dd_res.get("transfer_usd"),
                    "registration_usd": dd_res.get("registration_usd")
                })

            best = min(offers, key=lambda x: x["renewal_usd"]) if offers else None
            matrix["." + t] = {
                "tld": "." + t,
                "offers": sorted(offers, key=lambda x: x["renewal_usd"]),
                "best_registrar": best["registrar"] if best else None,
                "best_renewal_usd": best["renewal_usd"] if best else None,
                "best_transfer_usd": best.get("transfer_usd") if best else None
            }
        return {"success": True, "tlds": matrix, "registrar_diagnostics": diagnostics}