#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Dynadot RESTful API v2 - Aftermarket (Other Registrar Domains) & Domain Management.

Docs : https://www.dynadot.com/domain/api-document
  - Base URL : https://api.dynadot.com/restful/v2/
  - Headers  : Authorization: Bearer <API_KEY>
               X-Request-ID  : <uuid4>
               X-Signature   : Base64(HMAC-SHA256(secret_key, message))
                               message = apiKey + "\n" + path_and_query + "\n" + x_request_id + "\n" + (body_json or "")
               Content-Type  : application/json
  - Capabilities: Listing Other-Registrar (Buy Now + Min Offer + Installments/LTO),
               Verification TXT, Removal & Domain Management v2.
"""
import os
import json
import time
import hmac
import base64
import hashlib
import uuid
from typing import Dict, Any, List, Optional
from urllib.parse import urlencode

import requests

BASE_URL = "https://api.dynadot.com/restful/v2"


class DynadotV2Client:
    def __init__(self, api_key: str = "", secret_key: str = ""):
        self._key_override = (api_key or "").strip()
        self._secret_override = (secret_key or "").strip()

    @property
    def api_key(self) -> str:
        return (
            self._key_override
            or os.getenv("DYNADOT_API_KEY", "").strip()
            or os.getenv("API_Production_Key_dynadot", "").strip()
        )

    @property
    def secret_key(self) -> str:
        return (
            self._secret_override
            or os.getenv("Secret_Key_dynadot", "").strip()
            or os.getenv("API_Secret_Key_dynadot", "").strip()
        )

    def is_configured(self) -> bool:
        return bool(self.api_key and self.secret_key)

    def _headers(self, full_path_and_query: str, body: str = "") -> Dict[str, str]:
        x_request_id = str(uuid.uuid4())
        message = "\n".join([self.api_key, full_path_and_query, x_request_id, body or ""])
        sig = base64.b64encode(
            hmac.new(
                self.secret_key.encode("utf-8"),
                message.encode("utf-8"),
                hashlib.sha256
            ).digest()
        ).decode("ascii")
        return {
            "Authorization": f"Bearer {self.api_key}",
            "X-Request-ID": x_request_id,
            "X-Signature": sig,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(self, method: str, path: str, params: Optional[Dict[str, Any]] = None,
                 body: Optional[Dict[str, Any]] = None, timeout: int = 40) -> Dict[str, Any]:
        if not self.is_configured():
            raise RuntimeError("DYNADOT_API_KEY / Secret_Key_dynadot missing in .env")
        params = params or {}
        body_str = json.dumps(body, separators=(",", ":")) if body is not None else ""
        qs = urlencode(sorted(params.items())) if params else ""
        full_path_and_query = f"/restful/v2{path}" + (f"?{qs}" if qs else "")
        url = f"https://api.dynadot.com{full_path_and_query}"
        resp = None
        for attempt in range(3):
            headers = self._headers(full_path_and_query, body_str)
            resp = requests.request(
                method, url,
                data=body_str if body is not None else None,
                headers=headers, timeout=timeout
            )
            if resp.status_code == 429 and attempt < 2:
                try:
                    wait = int(resp.headers.get("Retry-After") or (5 * (attempt + 1)))
                except (TypeError, ValueError):
                    wait = 5 * (attempt + 1)
                time.sleep(min(max(wait, 1), 30))
                continue
            break
        try:
            data = resp.json()
        except ValueError:
            data = {"raw": (resp.text or "")[:500]}
        if resp.status_code >= 400:
            raise RuntimeError(f"Dynadot v2 {method} {path} HTTP {resp.status_code}: {resp.text[:400]}")
        return data if isinstance(data, dict) else {"raw": data}

    # --- Read: Aftermarket (Other Registrar) ---

    def list_other_registrar_domains(self, page: int = 1, page_size: int = 100) -> Dict[str, Any]:
        return self._request(
            "GET", "/aftermarket/other_registrar/domains",
            params={"page": page, "page_size": page_size}
        )

    def get_other_registrar_verification(self, domain: str) -> Dict[str, Any]:
        clean = str(domain).strip().lower()
        return self._request("GET", f"/aftermarket/other_registrar/{clean}/verification")

    # --- Write: Aftermarket (Other Registrar & Installments / LTO) ---

    def add_other_registrar_domains(self, domains: List[str]) -> Dict[str, Any]:
        if isinstance(domains, str):
            domains = [domains]
        return self._request(
            "POST", "/aftermarket/other_registrar/domains",
            body={"domain_name_list": [str(d).strip().lower() for d in domains if d]}
        )

    def verify_other_registrar_domains(self, domains: List[str]) -> Dict[str, Any]:
        if isinstance(domains, str):
            domains = [domains]
        return self._request(
            "POST", "/aftermarket/other_registrar/verify",
            body={"domain_name_list": [str(d).strip().lower() for d in domains if d]}
        )

    def set_listing_price(self, domain: str, price_usd: float,
                          listing_type: str = "buy_now",
                          for_sale_type: str = "marketplace",
                          currency: str = "USD",
                          min_offer_price: Optional[float] = None,
                          asking_price: Optional[float] = None,
                          reserve_price: Optional[float] = None,
                          installment: Optional[str] = None,
                          maximum_installments: Optional[int] = None,
                          category: Optional[str] = None,
                          sub_category: Optional[str] = None,
                          description: Optional[str] = None,
                          use_for_sale_landing_page: bool = False,
                          display_traffic: Optional[bool] = None,
                          display_more_listings: Optional[bool] = None,
                          display_trustpilot: Optional[bool] = None,
                          theme: Optional[str] = None) -> Dict[str, Any]:
        """Publishes or updates an EXTERNAL-registrar (Other Registrar) domain listing on the Dynadot marketplace.
        Strictly for domains NOT registered at Dynadot (registrar != 'dynadot'); native Dynadot domains
        must use DynadotAdapter.set_for_sale (API3 command=set_for_sale) instead.
        API v2 expects prices in CENTS (Long): USD -> cents conversion (x100)."""
        clean = str(domain).strip().lower()
        payload: Dict[str, Any] = {
            "for_sale_type": for_sale_type,
            "currency": currency.lower(),
            "listing_type": listing_type,
            "buy_now_price": int(round(float(price_usd) * 100)),
            "use_for_sale_landing_page": bool(use_for_sale_landing_page),
        }
        if min_offer_price is not None and float(min_offer_price) > 0:
            payload["minimum_offer_price"] = int(round(float(min_offer_price) * 100))
        if asking_price is not None and float(asking_price) > 0:
            payload["asking_price"] = int(round(float(asking_price) * 100))
        if reserve_price is not None and float(reserve_price) > 0:
            payload["reserve_price"] = int(round(float(reserve_price) * 100))
        if installment is not None:
            payload["installment"] = str(installment).lower()
        if maximum_installments is not None:
            payload["maximum_installments"] = max(2, min(int(maximum_installments), 36))
        if category is not None:
            payload["category"] = str(category)
        if sub_category is not None:
            payload["sub_category"] = str(sub_category)
        if description is not None:
            payload["description"] = str(description)[:1000]
        if display_traffic is not None:
            payload["display_traffic"] = bool(display_traffic)
        if display_more_listings is not None:
            payload["display_more_listings"] = bool(display_more_listings)
        if display_trustpilot is not None:
            payload["display_trustpilot"] = bool(display_trustpilot)
        if theme is not None:
            payload["theme"] = str(theme)
        return self._request("POST", f"/aftermarket/{clean}/listing_other_registrar_domain", body=payload)

    def configure_lease_to_own(self, domain: str, price_usd: float, enabled: bool = True,
                               max_installments: int = 24, min_offer_price: Optional[float] = None,
                               description: Optional[str] = None) -> Dict[str, Any]:
        """Enables or disables Installments / Lease-to-Own (LTO) on Dynadot v2."""
        return self.set_listing_price(
            domain=domain,
            price_usd=price_usd,
            min_offer_price=min_offer_price,
            installment="yes" if enabled else "no",
            maximum_installments=max(2, min(int(max_installments or 24), 36)) if enabled else None,
            description=description,
        )

    def delete_other_registrar_domain(self, domain: str) -> Dict[str, Any]:
        clean = str(domain).strip().lower()
        return self._request("DELETE", f"/aftermarket/other_registrar/domains/{clean}")

    # --- Domain Management RESTful v2 (domains registered at Dynadot) ---

    def get_domain_v2(self, domain: str) -> Dict[str, Any]:
        clean = str(domain).strip().lower()
        return self._request("GET", f"/domains/{clean}")

    def set_renew_option_v2(self, domain: str, auto_renew: bool = True) -> Dict[str, Any]:
        clean = str(domain).strip().lower()
        return self._request(
            "PUT", f"/domains/{clean}/renew_option",
            body={"renew_option": "auto" if auto_renew else "donot"}
        )

    def lock_domain_v2(self, domain: str) -> Dict[str, Any]:
        clean = str(domain).strip().lower()
        return self._request("PUT", f"/domains/{clean}/lock")