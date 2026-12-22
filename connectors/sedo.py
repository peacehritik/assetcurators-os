#!/usr/bin/env python3
"""
Sedo Basic API client (REST/XML v1) + official Sedo Bulk Importer CSV generator.

Docs: https://api.sedo.com/apidocs/v1/
  - Supported actions:
    * DomainList (paged read of the portfolio)
    * DomainStatus (quick SedoMLS status check / domain verification)
    * DomainInsert / DomainEdit (listing & USD price updates)
    * DomainDelete (removal from the Sedo parking/catalog)
    * SetKeyword / GetKeyword (parking advertising keyword optimization)
    * DomainParkingFinalStatistics (parking traffic and revenue statistics)
"""

import csv
import io
import os
import re
import time
import xml.etree.ElementTree as ET
from typing import Dict, List, Any, Optional
import requests


def _sanitize_error_text(text: Any) -> str:
    """Masks sensitive query-param secrets in exception/error strings."""
    if text is None:
        return ""
    t = text if isinstance(text, str) else str(text)
    if not t:
        return t
    t = re.sub(r'(?i)\bsignkey=[^&\s"\']+', 'signkey=***', t)
    t = re.sub(r'(?i)\bpassword=[^&\s"\']+', 'password=***', t)
    t = re.sub(r'(?i)\bapi_token=[^&\s"\']+', 'api_token=***', t)
    if re.search(r'(?i)\bapi_token=', t):
        t = re.sub(r'(?i)(?<![A-Za-z0-9_])user_id=[^&\s"\']+', 'user_id=***', t)
    t = re.sub(r'(?i)\bapikey=[^&\s"\']+', 'apikey=***', t)
    t = re.sub(r'(?i)\bapi_key=[^&\s"\']+', 'api_key=***', t)
    t = re.sub(r'(?i)\bsecret=[^&\s"\']+', 'secret=***', t)
    t = re.sub(r'(?i)(?<![A-Za-z0-9_])token=[^&\s"\']+', 'token=***', t)
    t = re.sub(r'(?i)(?<![A-Za-z0-9_])key=[^&\s"\']+', 'key=***', t)
    return t


class SedoClient:
    BASE_URL = "https://api.sedo.com/api/v1/"

    def __init__(self):
        pass

    @property
    def partner_id(self) -> str:
        return os.environ.get("SEDO_PARTNER_ID", "").strip()

    @property
    def campaign_id(self) -> str:
        return (
            os.environ.get("SEDO_CAMPAIGN_ID", "").strip()
            or os.environ.get("SEDO_PARTNER_ID", "").strip()
        )

    @property
    def sign_key(self) -> str:
        return os.environ.get("SEDO_SIGN_KEY", "").strip()

    @property
    def username(self) -> str:
        return os.environ.get("SEDO_USERNAME", "").strip()

    @property
    def password(self) -> str:
        return os.environ.get("SEDO_PASSWORD", "").strip()

    @property
    def verify_txt_value(self) -> str:
        return os.environ.get("SEDO_VERIFY_TXT_VALUE", "").strip()

    def is_configured(self) -> bool:
        return bool(self.partner_id and self.sign_key and self.username and self.password)

    def check_api_status(self) -> Dict[str, Any]:
        if not self.is_configured():
            return {
                "status": "not_configured",
                "txt_configured": bool(self.verify_txt_value),
                "message": "SEDO_PARTNER_ID / SEDO_SIGN_KEY not configured (TXT mode + Bulk CSV export active)"
            }
        try:
            res = self._call("DomainList", {"startfrom": 0, "results": 1}, timeout=15)
            return {
                "status": "ok",
                "txt_configured": bool(self.verify_txt_value),
                "message": "Sedo API connected",
                "detail": res.get("detail") or "Sedo account valid"
            }
        except Exception as e:
            return {
                "status": "error",
                "txt_configured": bool(self.verify_txt_value),
                "message": str(e)[:160]
            }

    def list_all_domains(self, page_size: int = 100, max_pages: int = 10) -> Dict[str, Dict[str, Any]]:
        """Full account read (DomainList, pagination).
        Returns {domain: {'price': float, 'minprice': float, 'forsale': str, 'fixedprice': str}}.

        FAIL-CLOSED: a page failure raises RuntimeError instead of silently
        stopping the pagination - a truncated portfolio must never be consumed
        as a complete one (syncs would flip live listings to Inactive).
        'no data' on the FIRST page only is a legitimately empty portfolio."""
        out: Dict[str, Dict[str, Any]] = {}
        start = 0
        size = max(1, min(int(page_size), 100))
        for _ in range(max(1, max_pages)):
            res = None
            for attempt in range(4):
                try:
                    res = self._call("DomainList", {"startfrom": start, "results": size}, timeout=45)
                    break
                except RuntimeError as e:
                    # 'no data' with nothing collected yet = empty portfolio
                    # (no retry, no exception). Anywhere else it is a page
                    # failure: retry, then raise - never a silent truncation.
                    if "no data" in str(e).lower() and not out:
                        return {}
                    if attempt == 3:
                        raise
                    time.sleep(3 * (attempt + 1))
            if res is None:
                # Defensive: the retry loop raises on exhaustion, but fail
                # closed anyway instead of silently returning a partial list.
                raise RuntimeError("Sedo DomainList: no data returned (startfrom=%d)" % start)
            root = ET.fromstring(res["raw"])
            items = root.findall("item")
            if not items:
                break

            def _g(el, tag):
                sub = el.find(tag)
                return sub.text if sub is not None and sub.text else None

            for it in items:
                dom = (_g(it, "domain") or "").strip().lower()
                if dom:
                    out[dom] = {
                        "price": float(_g(it, "price") or 0),
                        "minprice": float(_g(it, "minprice") or 0),
                        "forsale": _g(it, "forsale"),
                        "fixedprice": _g(it, "fixedprice"),
                    }
            if len(items) < size:
                break
            start += len(items)
        return out

    def get_domain_status(self, domain_name: str) -> Dict[str, Any]:
        """DomainStatus: quick single-domain status check on Sedo."""
        clean = str(domain_name).strip().lower()
        res = self._check_sedo_status(self._call("DomainStatus", {"domainlist[0]": clean}, timeout=15))
        root = ET.fromstring(res["raw"])
        item = root.find(".//item")
        if item is None:
            return {"domain": clean, "found": False}

        def _g(tag):
            sub = item.find(tag)
            return sub.text.strip() if sub is not None and sub.text else None

        return {
            "domain": clean,
            "found": True,
            "for_sale": _g("forsale"),
            "price": float(_g("price") or 0),
            "min_price": float(_g("minprice") or 0),
            "fixed_price": _g("fixedprice"),
            "domain_status": _g("domainstatus") or _g("status"),
        }

    def _call(self, action: str, extra_params: Dict[str, Any], timeout: int = 45) -> Dict[str, Any]:
        if not self.is_configured():
            raise RuntimeError("Sedo API credentials not configured in .env")
        url = os.environ.get("SEDO_API_BASE", "").strip() or self.BASE_URL
        params: Dict[str, Any] = {
            "partnerid": self.partner_id,
            "signkey": self.sign_key,
            "username": self.username,
            "password": self.password,
            "output_method": "xml"
        }
        params.update(extra_params)
        resp = None
        for attempt in range(2):
            try:
                resp = requests.get(f"{url.rstrip('/')}/{action}", params=params, timeout=timeout)
                break
            except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError) as e:
                if attempt == 0:
                    if os.environ.get("CRM_TEST_MODE") != "1":
                        time.sleep(2.0)
                    continue
                sanitized = _sanitize_error_text(e)
                try:
                    raise type(e)(sanitized) from None
                except TypeError:
                    raise requests.exceptions.RequestException(sanitized) from None
            except requests.exceptions.RequestException as e:
                sanitized = _sanitize_error_text(e)
                try:
                    raise type(e)(sanitized) from None
                except TypeError:
                    raise requests.exceptions.RequestException(sanitized) from None
        if resp.status_code >= 400:
            raise RuntimeError(f"Sedo HTTP {resp.status_code}: {_sanitize_error_text(resp.text[:200])}")
        text = (resp.text or "").strip()
        if "<SEDOFAULT" in text.upper() or "<FAULTSTRING>" in text.upper():
            try:
                root = ET.fromstring(text)
                fault = root.find(".//faultstring")
                msg = fault.text if fault is not None and fault.text else text[:200]
            except Exception:
                msg = text[:200]
            raise RuntimeError(f"Sedo API fault: {_sanitize_error_text(msg)}")
        return {"raw": text, "detail": "OK"}

    @staticmethod
    def _check_sedo_status(res: Dict[str, Any]) -> Dict[str, Any]:
        """The Sedo API embeds a <status>E... in <item> without raising an exception:
        it is converted into a RuntimeError so writes are never silent."""
        raw = (res or {}).get("raw", "") if isinstance(res, dict) else ""
        m = re.search(r"<status[^>]*>\s*(E[0-9A-Za-z_-]*)\s*</status>", raw or "")
        if m:
            mm = re.search(r"<message[^>]*>\s*([^<]+)\s*</message>", raw or "")
            raise RuntimeError("Sedo %s: %s" % (m.group(1), (mm.group(1).strip() if mm else "API error")))
        return res

    def upsert_domain(self, domain_name: str, price_usd: float, min_price_usd: Optional[float] = None,
                      fixed_price: bool = True) -> Dict[str, Any]:
        """Adds or updates a domain on Sedo (currency 1 = USD, domainlanguage='en')."""
        clean = str(domain_name).strip().lower()
        params: Dict[str, Any] = {
            "domainentry[0][domain]": clean,
            "domainentry[0][forsale]": 1,
            "domainentry[0][price]": int(round(float(price_usd))),
            "domainentry[0][currency]": 1,
            "domainentry[0][fixedprice]": 1 if fixed_price else 0,
            "domainentry[0][domainlanguage]": "en",
        }
        if min_price_usd is not None and float(min_price_usd) > 0:
            params["domainentry[0][minprice]"] = int(round(float(min_price_usd)))
        try:
            res = self._check_sedo_status(self._call("DomainInsert", params))
        except RuntimeError as e:
            # Authentication errors / missing credentials / HTTP 5xx /
            # parameter/TLD/network errors must NOT trigger DomainEdit fallback: re-raise.
            err_l = str(e).lower()
            if any(s in err_l for s in (
                "http 401", "http 403", "http 5", "not configured", "authentication", "login",
                "e3101", "e3110", "tld", "extension", "invalid", "format", "not supported", "not allowed",
            )):
                raise
            try:
                res = self._check_sedo_status(self._call("DomainEdit", params))
            except RuntimeError as e2:
                raise RuntimeError(f"Sedo DomainInsert failed ({str(e)[:120]}); DomainEdit failed ({str(e2)[:120]})") from None
        return res

    _MARKET_LANG_MAP = {
        "en": "eng",
        "de": "ger",
        "fr": "fre",
        "es": "spa",
        "it": "ita",
        "pt": "por",
        "nl": "dut",
        "pl": "pol",
        "sv": "swe",
        "ru": "rus",
        "ja": "jpn",
        "zh": "chi",
    }

    def set_keywords(self, domain_name: str, keyword: str, language: str = "en") -> Dict[str, Any]:
        """SetKeyword: sets the Sedo parking master advertising keyword for a domain."""
        clean = str(domain_name).strip().lower()
        kw = str(keyword or "").strip()
        if not kw:
            raise ValueError("keyword is required for SetKeyword")
        lang_raw = (language or "en").strip().lower()
        if len(lang_raw) == 3 and lang_raw.isalpha():
            market = lang_raw
        else:
            market = self._MARKET_LANG_MAP.get(lang_raw[:2], "eng")
        params = {
            "keywordentry[0][domain]": clean,
            "keywordentry[0][keyword]": kw[:80],
            "keywordentry[0][market]": market,
        }
        return self._check_sedo_status(self._call("SetKeyword", params))

    def get_keywords(self, domain_name: str) -> Dict[str, Any]:
        """GetKeyword: reads the current master keyword of a domain on Sedo."""
        clean = str(domain_name).strip().lower()
        res = self._check_sedo_status(self._call("GetKeyword", {"domain": clean}, timeout=15))
        root = ET.fromstring(res["raw"])
        kw_el = root.find(".//keyword")
        return {
            "domain": clean,
            "keyword": kw_el.text.strip() if kw_el is not None and kw_el.text else "",
            "raw": res["raw"]
        }

    def get_parking_stats(self, domain_name: str, period: int = 4, date_str: Optional[str] = None) -> Dict[str, Any]:
        """DomainParkingFinalStatistics: Sedo parking visitors, clicks and revenue statistics."""
        clean = str(domain_name).strip().lower()
        p_int = int(period)
        params: Dict[str, Any] = {"domain": clean, "period": p_int}
        if p_int in (0, 2):
            params["date"] = date_str or time.strftime("%Y-%m-%d", time.gmtime())
        res = self._check_sedo_status(self._call("DomainParkingFinalStatistics", params, timeout=20))
        root = ET.fromstring(res["raw"])
        visitors = clicks = 0
        earnings = 0.0
        for item in root.findall(".//item"):
            v_el = item.find("visitors")
            c_el = item.find("clicks")
            e_el = item.find("earnings")
            if v_el is not None and v_el.text:
                try:
                    visitors += int(v_el.text)
                except ValueError:
                    pass
            if c_el is not None and c_el.text:
                try:
                    clicks += int(c_el.text)
                except ValueError:
                    pass
            if e_el is not None and e_el.text:
                try:
                    earnings += float(e_el.text)
                except ValueError:
                    pass
        return {
            "domain": clean,
            "visitors": visitors,
            "clicks": clicks,
            "earnings": round(earnings, 2),
        }

    def delete_domain(self, domain_name: str) -> Dict[str, Any]:
        """DomainDelete: removes the domain from Sedo system parking."""
        clean = str(domain_name).strip().lower()
        return self._check_sedo_status(self._call("DomainDelete", {"domains[0]": clean}))

    @staticmethod
    def build_bulk_csv(domains: List[Dict[str, Any]]) -> str:
        """Generates a CSV compliant with the official Sedo bulk import template,
        using the prices from portfolio.db and the DEFAULT_BUY_NOW_USD default from .env."""
        default_bin_raw = os.environ.get("DEFAULT_BUY_NOW_USD", "").strip()
        try:
            default_bin = float(default_bin_raw) if default_bin_raw else None
        except ValueError:
            default_bin = None

        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf, delimiter=",")
        writer.writerow([
            "Domain Name",
            "For Sale",
            "Sales Price",
            "Minimum Price",
            "Currency",
            "Fixed Price",
            "Category 1"
        ])
        for d in domains:
            if (d.get("status") or "") == "Vendu":
                continue
            name = (d.get("domain_name") or "").strip().lower()
            if not name:
                continue
            buy_now = d.get("buy_now_price") or d.get("target_price") or default_bin
            min_offer = d.get("min_offer") or d.get("floor_price") or ""
            cat = (d.get("category") or "business").strip().lower()
            writer.writerow([
                name,
                "Y",
                int(round(float(buy_now))) if buy_now else "",
                int(round(float(min_offer))) if min_offer else "",
                "USD",
                "Y",
                cat or "business"
            ])
        return buf.getvalue()