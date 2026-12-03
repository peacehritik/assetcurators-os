# -*- coding: utf-8 -*-
"""
Cloudflare API client (REST v4) - DNS RECORDS management and SSL audit for domains on Cloudflare.

Docs: https://developers.cloudflare.com/api/overview/
  - Auth: Bearer API token (CF_API_TOKEN + CF_ACCOUNT_ID in .env).
  - Optimization: find_zone(domain) queries GET /zones?name={domain} directly in 1 call.
  - SSL diagnostic: get_zone_ssl_settings(zone_id) reads the SSL/TLS mode read-only.
  - STRICT RULE: no Nameserver write method exists in this module.
"""
import logging
import os
import time
import requests


class CloudflareClient:
    BASE = "https://api.cloudflare.com/client/v4"

    def __init__(self, account_id=None, api_token=None):
        self._account_id_override = (account_id or "").strip()
        self._api_token_override = (api_token or "").strip()
        # Truncation indicators: set to True by list_zones / list_records when
        # the safety page cap is hit BEFORE the real end of the results
        # (back-compatible: both methods still return plain lists).
        self.last_zones_truncated = False
        self.last_records_truncated = False

    @property
    def account_id(self):
        return self._account_id_override or (
            os.environ.get("CF_ACCOUNT_ID")
            or os.environ.get("Account_ID_claudeflare")
            or ""
        ).strip()

    @property
    def api_token(self):
        return self._api_token_override or (
            os.environ.get("CF_API_TOKEN")
            or os.environ.get("API_Token_claudefalre")
            or ""
        ).strip()

    def is_configured(self):
        return bool(self.api_token)

    def _base(self):
        return (os.environ.get("CF_API_BASE") or self.BASE).strip().rstrip("/")

    def _request(self, method, path, params=None, body=None, timeout=30):
        headers = {
            "Authorization": "Bearer " + self.api_token,
            "Content-Type": "application/json",
            "User-Agent": "DomainPortfolioCRM/1.0"
        }
        url = self._base() + path
        r = None
        for attempt in range(3):
            r = requests.request(
                method, url,
                params=params, json=body, headers=headers, timeout=timeout
            )
            if r.status_code == 429 and attempt < 2:
                try:
                    wait = int(r.headers.get("Retry-After") or (2 * (attempt + 1)))
                except (TypeError, ValueError):
                    wait = 2 * (attempt + 1)
                time.sleep(min(max(wait, 1), 30))
                continue
            break
        if r.status_code >= 400:
            try:
                j = r.json()
                detail = j.get("errors") or j.get("message") or r.text[:200]
            except Exception:
                detail = r.text[:200]
            raise RuntimeError(f"Cloudflare API {r.status_code}: {detail}")
        if r.status_code == 204 or not r.content:
            return {}
        data = r.json()
        if isinstance(data, dict) and data.get("success") is False:
            raise RuntimeError(f"Cloudflare API error: {data.get('errors')}")
        return data

    # ---------------- Status ----------------

    def check_api_status(self):
        """GET /user/tokens/verify + account zones: validates the token and counts the zones."""
        if not self.is_configured():
            return {
                "status": "not_configured",
                "message": "CF_API_TOKEN missing in .env"
            }
        try:
            v = self._request("GET", "/user/tokens/verify", timeout=20)
            res = v.get("result") or {}
            token_status = str(res.get("status") or "active").strip().lower()
            ok = v.get("success") is True and res.get("success") is not False and token_status == "active"
            if not ok:
                return {"status": "invalid_key", "message": "Cloudflare token rejected or inactive (/user/tokens/verify)"}
            zones = self.list_zones()
            active = [z for z in zones if (z.get("status") or "") == "active"]
            return {
                "status": "ok",
                "message": "Cloudflare API connected",
                "detail": f"{len(zones)} zone(s) in account ({len(active)} active)",
                "zones": len(zones)
            }
        except RuntimeError as e:
            msg = str(e)
            if "401" in msg or "403" in msg:
                return {
                    "status": "invalid_key",
                    "message": "Invalid Cloudflare token or insufficient permissions (401/403)",
                    "detail": msg[:160]
                }
            return {"status": "error", "message": msg[:160]}
        except Exception as e:
            return {"status": "unreachable", "message": str(e)[:160]}

    # ---------------- Zones (direct lookup 1 call + full list) ----------------

    def list_zones(self):
        """GET /zones paged -> raw list of all account zones.

        Safety cap: 50 pages (5 000 zones). If the cap is reached before the
        real end of the results (page_count > 50), the truncation is logged
        loudly and exposed via self.last_zones_truncated - never silent."""
        out, page = [], 1
        self.last_zones_truncated = False
        while True:
            data = self._request("GET", "/zones", params={"per_page": 50, "page": page})
            res = data.get("result") or []
            out.extend(res)
            info = data.get("result_info") or {}
            page_count = int(info.get("page_count") or 1)
            if page >= page_count:
                break
            page += 1
            if page > 50:
                self.last_zones_truncated = True
                logging.warning(
                    "Cloudflare list_zones TRUNCATED: safety cap of 50 pages (5000 zones) "
                    "reached at page %d while the account reports %d pages - %d zone(s) "
                    "returned, some zones may be missing.", page, page_count, len(out))
                break
        return out

    def find_zone(self, domain):
        """Direct lookup in 1 call via GET /zones?name={domain} (fallback to list_zones)."""
        name = str(domain or "").strip().lower()
        if not name:
            return None
        try:
            data = self._request("GET", "/zones", params={"name": name, "per_page": 5})
            for z in (data.get("result") or []):
                if (z.get("name") or "").lower() == name:
                    return z
            return None
        except Exception:
            for z in self.list_zones():
                if (z.get("name") or "").lower() == name:
                    return z
            return None

    # ---------------- Records DNS ----------------

    def list_records(self, zone_id, record_type=None):
        """GET /zones/{id}/dns_records paged -> list of the zone records.

        Safety cap: 100 pages (10 000 records). If the cap is reached before
        the real end of the results (page_count > 100), the truncation is
        logged loudly and exposed via self.last_records_truncated - never
        silent."""
        out, page = [], 1
        self.last_records_truncated = False
        while True:
            params = {"per_page": 100, "page": page}
            if record_type:
                params["type"] = str(record_type).upper()
            data = self._request("GET", f"/zones/{zone_id}/dns_records", params=params)
            res = data.get("result") or []
            out.extend(res)
            info = data.get("result_info") or {}
            page_count = int(info.get("page_count") or 1)
            if page >= page_count:
                break
            page += 1
            if page > 100:
                self.last_records_truncated = True
                logging.warning(
                    "Cloudflare list_records TRUNCATED for zone %s: safety cap of 100 pages "
                    "(10000 records) reached at page %d while the zone reports %d pages - %d "
                    "record(s) returned, some records may be missing.",
                    zone_id, page, page_count, len(out))
                break
        return out

    @staticmethod
    def normalize_record(r):
        return {
            "id": r.get("id"),
            "type": r.get("type"),
            "name": r.get("name"),
            "content": r.get("content"),
            "proxied": bool(r.get("proxied")),
            "ttl": r.get("ttl"),
            "priority": r.get("priority"),
        }

    @staticmethod
    def _qualify_record_name(domain, host):
        """Converts the "@" apex or a subdomain into the full name expected by Cloudflare."""
        dom = str(domain).strip().lower()
        h = str(host or "@").strip().lower()
        if not h or h == "@" or h == dom:
            return dom
        if h.endswith("." + dom):
            return h
        return f"{h}.{dom}"

    def has_txt_record(self, domain, host, value):
        """Checks whether a specific TXT record is present in the Cloudflare zone."""
        zone = self.find_zone(domain)
        if not zone:
            return False
        full_name = self._qualify_record_name(domain, host)
        target_val = str(value or "").strip().strip('"')
        for r in self.list_records(zone["id"], record_type="TXT"):
            r_name = str(r.get("name") or "").lower()
            r_val = str(r.get("content") or "").strip().strip('"')
            if r_name == full_name and r_val == target_val:
                return True
        return False

    def ensure_txt_record(self, domain, host, value, ttl=300):
        """Idempotently adds a verification TXT record to a Cloudflare zone."""
        zone = self.find_zone(domain)
        if not zone:
            raise RuntimeError(f"Cloudflare zone not found for {domain}")
        full_name = self._qualify_record_name(domain, host)
        target_val = str(value or "").strip()
        clean_target = target_val.strip('"')
        for r in self.list_records(zone["id"], record_type="TXT"):
            r_name = str(r.get("name") or "").lower()
            r_val = str(r.get("content") or "").strip().strip('"')
            if r_name == full_name and r_val == clean_target:
                return {"record": self.normalize_record(r), "already_present": True, "zone_id": zone["id"]}
        rec = self.add_record(zone["id"], "TXT", full_name, target_val, proxied=False, ttl=ttl or 300)
        return {"record": rec, "already_present": False, "zone_id": zone["id"]}

    def remove_txt_record(self, domain, host, value):
        """Removes a specific verification TXT record from a Cloudflare zone."""
        zone = self.find_zone(domain)
        if not zone:
            return {"removed": 0}
        full_name = self._qualify_record_name(domain, host)
        clean_target = str(value or "").strip().strip('"')
        removed = 0
        for r in self.list_records(zone["id"], record_type="TXT"):
            r_name = str(r.get("name") or "").lower()
            r_val = str(r.get("content") or "").strip().strip('"')
            if r_name == full_name and r_val == clean_target and r.get("id"):
                self.delete_record(zone["id"], r["id"])
                removed += 1
        return {"removed": removed, "zone_id": zone["id"]}

    def add_record(self, zone_id, rtype, name, content, proxied=False, ttl=3600, priority=None):
        body = {"type": rtype, "name": name, "content": content, "proxied": bool(proxied)}
        try:
            body["ttl"] = int(ttl) if ttl else None
        except (TypeError, ValueError):
            body["ttl"] = None
        if body.get("ttl") is None:
            body.pop("ttl", None)
        if priority is not None:
            try:
                body["priority"] = int(priority)
            except (TypeError, ValueError):
                pass
        data = self._request("POST", f"/zones/{zone_id}/dns_records", body=body)
        return self.normalize_record(data.get("result") or {})

    def update_record(self, zone_id, record_id, rtype=None, name=None, content=None,
                      proxied=None, ttl=None):
        body = {}
        if rtype is not None:
            body["type"] = rtype
        if name is not None:
            body["name"] = name
        if content is not None:
            body["content"] = content
        if proxied is not None:
            body["proxied"] = bool(proxied)
        if ttl is not None:
            body["ttl"] = int(ttl)
        data = self._request("PATCH", f"/zones/{zone_id}/dns_records/{record_id}", body=body)
        return self.normalize_record(data.get("result") or {})

    def delete_record(self, zone_id, record_id):
        data = self._request("DELETE", f"/zones/{zone_id}/dns_records/{record_id}")
        return data.get("result") or {}

    # ---------------- Nameservers & SSL Settings (READ ONLY) ----------------

    def zone_dns_settings(self, zone_id):
        """GET /zones/{id} + /zones/{id}/dnssec -> assigned nameservers and DNSSEC status (read only)."""
        data = self._request("GET", f"/zones/{zone_id}")
        res = data.get("result") or {}
        raw_ns = res.get("name_servers")
        if raw_ns is None:
            raw_ns = res.get("nameservers")
        ns = []
        if isinstance(raw_ns, list):
            for item in raw_ns:
                if isinstance(item, str) and item.strip():
                    ns.append(item.strip())
                elif isinstance(item, dict) and item.get("value"):
                    ns.append(str(item.get("value")).strip())
        dnssec_active = False
        try:
            ds_data = self._request("GET", f"/zones/{zone_id}/dnssec")
            ds_res = ds_data.get("result") or {}
            dnssec_active = str(ds_res.get("status") or "").strip().lower() == "active"
        except Exception:
            dnssec_active = bool(res.get("dnssec"))
        return {"nameservers": [n for n in ns if n], "dnssec": dnssec_active}

    def get_zone_ssl_settings(self, zone_id):
        """GET /zones/{id}/settings/ssl -> current SSL/TLS mode (off | flexible | full | strict)."""
        try:
            data = self._request("GET", f"/zones/{zone_id}/settings/ssl")
            res = data.get("result") or {}
            return {
                "mode": res.get("value"),
                "editable": bool(res.get("editable")),
                "modified_on": res.get("modified_on"),
                "certificate_status": res.get("certificate_status")
            }
        except Exception as e:
            return {"mode": "unknown", "error": str(e)[:120]}