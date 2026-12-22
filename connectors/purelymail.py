#!/usr/bin/env python3
"""
PurelyMail API client (REST v0) + Webmail IMAP/SMTP SSL client integrated into the CRM.

Docs: https://purelymail.com/docs/api
  - API base URL: https://purelymail.com/api/v0
  - IMAP server: imap.purelymail.com (port 993, SSL/TLS)
  - SMTP server: smtp.purelymail.com (port 465, SSL/TLS)
  - Capabilities:
    * DNS & domain management (listDomains, addDomain, updateDomainSettings, deleteDomain)
    * Catch-All rules to the internal PurelyMail inbox (listRoutingRules, createRoutingRule)
    * Automatic App Password generation via API v0 (createAppPassword)
    * Live IMAP reading with automatic matching to the domains of portfolio.db
    * Direct SMTP sending under the target domain name (From: sales@domaine.com)
"""

import os
import re
import ssl
import imaplib
import smtplib
import email
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import parseaddr, getaddresses, parsedate_to_datetime, formatdate, make_msgid
from typing import Dict, List, Any, Optional, Set
import requests


def _clean_header_value(val: Optional[str]) -> str:
    """Purges every CR/LF and control character from an SMTP header value."""
    s = str(val if val is not None else "")
    s = re.sub(r"[\r\n]+", "", s)
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
    return s.strip()


def _decode_mime_str(val: Optional[str]) -> str:
    """Properly decode a MIME header (RFC 2047) into UTF-8."""
    if not val:
        return ""
    try:
        return str(make_header(decode_header(val))).strip()
    except Exception:
        return str(val).strip()


def _strip_html_tags(html_text: str) -> str:
    """Extract readable text from an HTML body."""
    if not html_text:
        return ""
    txt = re.sub(r"(?is)<(script|style).*?>.*?(</\1>)", "", html_text)
    txt = re.sub(r"(?i)<br\s*/?>", "\n", txt)
    txt = re.sub(r"(?i)</p\s*>", "\n\n", txt)
    txt = re.sub(r"<[^>]+>", "", txt)
    return re.sub(r"\n{3,}", "\n\n", txt).strip()


def _sanitize_email_html(html_text: str) -> str:
    """Sanitize an e-mail HTML body for secure rendering in a sandboxed iframe.

    Removes active content (scripts, inline handlers, iframes, objects, forms,
    meta/base/link, javascript: or data: URLs), opens links in a new tab and
    wraps the rest in a minimal document with neutral typography.
    Remote images (http/https) are removed: tracking pixels and IP leaks when
    the e-mail opens; inline references (cid:, data:image) stay functional
    (max-width 100%)."""
    if not html_text:
        return ""
    h = html_text
    # 1) Active elements: removed with their content (script/style/form/iframe/object)
    h = re.sub(r"(?is)<script\b.*?(?:</script\s*>|\Z)", "", h)
    h = re.sub(r"(?is)<style\b.*?(?:</style\s*>|\Z)", "", h)
    h = re.sub(r"(?is)<form\b[^>]*>.*?(?:</form\s*>|\Z)", "", h)
    h = re.sub(r"(?is)<iframe\b[^>]*>.*?(?:</iframe\s*>|\Z)", "", h)
    h = re.sub(r"(?is)<(object|applet|frameset|frame)\b[^>]*>.*?(?:</\1\s*>|\Z)", "", h)
    # 2) Void / interactive elements without a closing tag
    h = re.sub(r"(?is)</?(embed|input|button|select|textarea|video|audio|source|track|meta|base|link)\b[^>]*>", "", h)
    # 3) Handlers inline (onclick=, onerror=, onmouseover=, ...)
    h = re.sub(r"(?i)\son[a-z]+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", "", h)
    # 4) Dangerous javascript: / vbscript: / data: URLs in href, src, action.
    #    Numeric entities and spaces are decoded before the test: browsers
    #    decode "javascript&#58;" to "javascript:" on click.
    def _scrub_url(m):
        val = m.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        flat = re.sub(r"&#x([0-9a-f]+);", lambda e: chr(int(e.group(1), 16)), val, flags=re.I)
        flat = re.sub(r"&#(\d+);", lambda e: chr(int(e.group(1))), flat)
        flat = re.sub(r"[\s\x00-\x1f]+", "", flat).lower()
        if flat.startswith(("javascript:", "vbscript:", "data:text", "data:application")):
            return m.group(1) + '="#"'
        return m.group(0)

    h = re.sub(
        r"(?i)\b(href|src|action|xlink:href)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)",
        _scrub_url, h)
    # 4b) Remote images: removed (tracking pixel / IP leak on open).
    #     Only inline references (cid:, data:image) are kept.
    def _scrub_img(m):
        tag = m.group(0)
        src_m = re.search(r"(?is)\bsrc\s*=\s*(\"([^\"]*)\"|'([^']*)'|([^\s>]+))", tag)
        if not src_m:
            return tag
        if src_m.group(2) is not None:
            val = src_m.group(2)
        elif src_m.group(3) is not None:
            val = src_m.group(3)
        else:
            val = src_m.group(4) or ""
        flat = re.sub(r"[\s\x00-\x1f]+", "", val.strip()).lower()
        if flat.startswith(("cid:", "data:image")):
            return tag
        return ""

    h = re.sub(r"(?is)<img\b[^>]*>", _scrub_img, h)
    # 5) Links opened in a new tab (sandboxed iframe = no internal navigation)
    h = re.sub(r"(?i)<a(?=[\s>])", '<a target="_blank" rel="noopener noreferrer"', h)
    # 6) Wrapper: minimal neutral document (e-mails often only have inline styles)
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        "<style>"
        "html,body{margin:0;padding:0;background:#ffffff;}"
        "body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
        "font-size:13.5px;line-height:1.55;color:#1f2937;padding:14px 16px;word-wrap:break-word;}"
        "img{max-width:100%;height:auto;}"
        "table{max-width:100%;}"
        "a{color:#2563eb;}"
        "p{margin:0 0 10px;}"
        "</style></head><body>" + h + "</body></html>"
    )


class PurelymailClient:
    BASE_URL = "https://purelymail.com/api/v0"
    DEFAULT_IMAP_HOST = "imap.purelymail.com"
    DEFAULT_IMAP_PORT = 993
    DEFAULT_SMTP_HOST = "smtp.purelymail.com"
    DEFAULT_SMTP_PORT = 465

    def __init__(self, api_token: Optional[str] = None, target_email: Optional[str] = None):
        self._token_override = (api_token or "").strip()
        self._target_override = (target_email or "").strip()
        self._ownership_code_cache: Optional[str] = None

    @property
    def api_token(self) -> str:
        return (
            self._token_override
            or os.environ.get("PURELYMAIL_API_KEY", "").strip()
            or os.environ.get("API_key_purelymail", "").strip()
        )

    @property
    def default_target_email(self) -> str:
        return (
            self._target_override
            or os.environ.get("PURELYMAIL_TARGET_EMAIL", "").strip()
        )

    @property
    def inbox_user(self) -> str:
        return (
            os.environ.get("PURELYMAIL_INBOX_USER", "").strip()
            or self.default_target_email
        )

    @property
    def env_app_password(self) -> str:
        return os.environ.get("PURELYMAIL_APP_PASSWORD", "").strip()

    @property
    def imap_host(self) -> str:
        return os.environ.get("PURELYMAIL_IMAP_HOST", "").strip() or self.DEFAULT_IMAP_HOST

    @property
    def imap_port(self) -> int:
        try:
            return int(os.environ.get("PURELYMAIL_IMAP_PORT", "").strip() or self.DEFAULT_IMAP_PORT)
        except ValueError:
            return self.DEFAULT_IMAP_PORT

    @property
    def smtp_host(self) -> str:
        return os.environ.get("PURELYMAIL_SMTP_HOST", "").strip() or self.DEFAULT_SMTP_HOST

    @property
    def smtp_port(self) -> int:
        try:
            return int(os.environ.get("PURELYMAIL_SMTP_PORT", "").strip() or self.DEFAULT_SMTP_PORT)
        except ValueError:
            return self.DEFAULT_SMTP_PORT

    @property
    def env_ownership_proof(self) -> str:
        return os.environ.get("PURELYMAIL_OWNERSHIP_PROOF", "").strip()

    def is_configured(self) -> bool:
        return bool(self.api_token)

    def has_ownership_proof(self) -> bool:
        return bool(self.env_ownership_proof)

    def _base(self) -> str:
        return os.environ.get("PURELYMAIL_API_BASE", "").strip() or self.BASE_URL

    def _request(self, endpoint: str, payload: Optional[Dict[str, Any]] = None, timeout: int = 20) -> Dict[str, Any]:
        if not self.api_token:
            raise RuntimeError("PURELYMAIL_API_KEY missing in .env")
        url = f"{self._base()}{endpoint}"
        headers = {
            "Purelymail-Api-Token": self.api_token,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "DomainPortfolioCRM/1.0"
        }
        try:
            resp = requests.post(url, json=payload if payload is not None else {}, headers=headers, timeout=timeout)
        except requests.exceptions.RequestException as e:
            raise RuntimeError(f"Purelymail unreachable ({e})") from e

        if resp.status_code == 401 or resp.status_code == 403:
            raise RuntimeError(f"Purelymail {resp.status_code}: PURELYMAIL_API_KEY invalid or rejected")
        if resp.status_code >= 400:
            raise RuntimeError(f"Purelymail HTTP {resp.status_code}: {resp.text[:250]}")

        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            return {}

        if isinstance(data, dict) and data.get("type") == "error":
            code = data.get("code") or "ERROR"
            msg = data.get("message") or str(data)
            raise RuntimeError(f"Purelymail [{code}]: {msg}")

        if isinstance(data, dict) and "result" in data:
            return data.get("result") or {}
        return data if isinstance(data, dict) else {}

    # ---------------- Status, Credit & Diagnostics ----------------

    def check_account_credit(self) -> Optional[str]:
        """POST /checkAccountCredit -> returns the PurelyMail account credit balance."""
        if not self.api_token:
            return None
        try:
            res = self._request("/checkAccountCredit", {}, timeout=12)
            credit = res.get("credit")
            return str(credit) if credit is not None else None
        except Exception:
            return None

    def check_api_status(self) -> Dict[str, Any]:
        if not self.api_token and not self.env_ownership_proof:
            return {
                "status": "not_configured",
                "message": "PURELYMAIL_API_KEY and PURELYMAIL_OWNERSHIP_PROOF missing in .env"
            }
        if not self.api_token and self.env_ownership_proof:
            return {
                "status": "ok",
                "message": "Purelymail DNS ready (PURELYMAIL_OWNERSHIP_PROOF configured)",
                "detail": "Add PURELYMAIL_API_KEY to enable automatic domain addition in Purelymail",
                "domains_count": 0,
                "ownership_code": self.env_ownership_proof,
                "target_email": self.default_target_email,
                "account_credit": None
            }
        try:
            dom_res = self._request("/listDomains", {"includeShared": False}, timeout=15)
            domains = dom_res.get("domains") or []
            code = self.get_ownership_code()
            target = self.resolve_target_email()
            credit = self.check_account_credit()
            return {
                "status": "ok",
                "message": "Purelymail API connected",
                "detail": f"{len(domains)} active domain(s) on Purelymail" + (f" (Credit: {credit})" if credit else ""),
                "domains_count": len(domains),
                "ownership_code": code,
                "target_email": target,
                "account_credit": credit
            }
        except RuntimeError as e:
            msg = str(e)
            if "401" in msg or "403" in msg or "invalid" in msg.lower():
                return {"status": "invalid_key", "message": "Invalid Purelymail key", "detail": msg[:160]}
            return {"status": "error", "message": msg[:160]}
        except Exception as e:
            return {"status": "unreachable", "message": str(e)[:160]}

    # ---------------- Ownership Code, Users & App Passwords ----------------

    def get_ownership_code(self) -> str:
        """Returns PURELYMAIL_OWNERSHIP_PROOF from .env if defined, otherwise queries POST /getOwnershipCode."""
        if self.env_ownership_proof:
            code = self.env_ownership_proof
            if not code.startswith("purelymail_ownership_proof="):
                code = f"purelymail_ownership_proof={code}"
            return code
        if self._ownership_code_cache:
            return self._ownership_code_cache
        res = self._request("/getOwnershipCode", {})
        code = str(res.get("code") or "").strip()
        if code:
            self._ownership_code_cache = code
        return code

    def list_users(self) -> List[str]:
        """POST /listUser -> list of users of the Purelymail account."""
        if not self.api_token:
            return []
        res = self._request("/listUser", {})
        users = res.get("users") or []
        return [str(u).strip() for u in users if u]

    def resolve_target_email(self, explicit_target: Optional[str] = None) -> str:
        """Determines the Catch-All target address (parameter > .env > first Purelymail user)."""
        if explicit_target and str(explicit_target).strip():
            return str(explicit_target).strip()
        if self.default_target_email:
            return self.default_target_email
        try:
            users = self.list_users()
            if users:
                u0 = users[0]
                return u0 if "@" in u0 else f"{u0}@purelymail.com"
        except Exception:
            pass
        return ""

    def resolve_inbox_user(self, explicit_user: Optional[str] = None) -> str:
        """Determines the full IMAP/SMTP login (e.g. user@purelymail.com) of the internal inbox."""
        cand = (explicit_user or "").strip() or self.inbox_user or self.resolve_target_email()
        if cand and "@" not in cand:
            cand = f"{cand}@purelymail.com"
        return cand.lower()

    def create_app_password(self, user_handle: Optional[str] = None, name: str = "DomainHub-CRM-Inbox") -> Dict[str, Any]:
        """POST /createAppPassword -> automatically generates an IMAP/SMTP App Password for the PurelyMail user."""
        full_user = self.resolve_inbox_user(user_handle)
        if not full_user:
            raise RuntimeError("No PurelyMail user found. Set PURELYMAIL_TARGET_EMAIL in .env.")
        local_part = full_user.split("@")[0]

        candidates = [
            {"userHandle": full_user, "name": name},
            {"userHandle": local_part, "name": name},
            {"userName": full_user, "name": name},
            {"userName": local_part, "name": name},
        ]
        last_err = None
        for payload in candidates:
            try:
                res = self._request("/createAppPassword", payload, timeout=15)
                app_pwd = (res or {}).get("appPassword")
                if app_pwd:
                    return {
                        "success": True,
                        "inbox_user": full_user,
                        "app_password": str(app_pwd).strip(),
                    }
            except Exception as e:
                last_err = e
                continue
        raise RuntimeError(f"Unable to generate the PurelyMail App Password for {full_user}: {last_err}")

    def create_user(self, user_name: str, domain_name: str, password: str,
                    enable_search_indexing: bool = True,
                    send_welcome_email: bool = False) -> Dict[str, Any]:
        """POST /createUser -> creates a mailbox user on a PurelyMail domain."""
        uname = str(user_name or "").strip().lower()
        dom = str(domain_name or "").strip().lower()
        if not uname or not dom or not password:
            raise ValueError("user_name, domain_name and password are required")
        return self._request("/createUser", {
            "userName": uname,
            "domainName": dom,
            "password": str(password),
            "enableSearchIndexing": bool(enable_search_indexing),
            "sendWelcomeEmail": bool(send_welcome_email),
        })

    def modify_user(self, user_name: str, new_user_name: Optional[str] = None,
                    new_password: Optional[str] = None,
                    enable_search_indexing: Optional[bool] = None,
                    require_two_factor: Optional[bool] = None) -> Dict[str, Any]:
        """POST /modifyUser -> updates settings or credentials for a PurelyMail user."""
        uname = str(user_name or "").strip().lower()
        if not uname:
            raise ValueError("user_name is required")
        payload: Dict[str, Any] = {"userName": uname}
        if new_user_name:
            payload["newUserName"] = str(new_user_name).strip().lower()
        if new_password:
            payload["newPassword"] = str(new_password)
        if enable_search_indexing is not None:
            payload["enableSearchIndexing"] = bool(enable_search_indexing)
        if require_two_factor is not None:
            payload["requireTwoFactorAuthentication"] = bool(require_two_factor)
        return self._request("/modifyUser", payload)

    def delete_user(self, user_name: str) -> Dict[str, Any]:
        """POST /deleteUser -> deletes a PurelyMail user mailbox."""
        uname = str(user_name or "").strip().lower()
        if not uname:
            raise ValueError("user_name is required")
        return self._request("/deleteUser", {"userName": uname})

    def delete_app_password(self, user_handle: str, app_password: str) -> Dict[str, Any]:
        """POST /deleteAppPassword -> revokes a PurelyMail App Password."""
        uh = str(user_handle or "").strip().lower()
        pwd = str(app_password or "").strip()
        if not uh or not pwd:
            raise ValueError("user_handle and app_password are required")
        return self._request("/deleteAppPassword", {"userHandle": uh, "appPassword": pwd})

    # ---------------- Domains & DNS 4-Pillar Audit ----------------

    def list_domains(self) -> List[Dict[str, Any]]:
        """POST /listDomains -> list of domains configured in Purelymail with DNS status."""
        res = self._request("/listDomains", {"includeShared": False})
        domains = res.get("domains") or []
        out = []
        for d in domains:
            if not isinstance(d, dict):
                continue
            summary = d.get("dnsSummary") or {}
            out.append({
                "name": str(d.get("name") or "").strip().lower(),
                "allow_account_reset": bool(d.get("allowAccountReset", False)),
                "symbolic_subaddressing": bool(d.get("symbolicSubaddressing", True)),
                "is_shared": bool(d.get("isShared", False)),
                "passes_mx": bool(summary.get("passesMx", False)),
                "passes_spf": bool(summary.get("passesSpf", False)),
                "passes_dkim": bool(summary.get("passesDkim", False)),
                "passes_dmarc": bool(summary.get("passesDmarc", False)),
                "raw": d
            })
        return out

    def audit_domain_dns_health(self, domain_name: str) -> Dict[str, Any]:
        """Audits the 4 Purelymail DNS checks of a domain and computes the missing records."""
        clean = str(domain_name).strip().lower()
        code = self.get_ownership_code()
        all_req = self.required_dns_records(code)
        found = None
        for d in self.list_domains():
            if d["name"] == clean:
                found = d
                break
        if not found:
            return {
                "domain": clean,
                "in_purelymail": False,
                "passes_mx": False,
                "passes_spf": False,
                "passes_dkim": False,
                "passes_dmarc": False,
                "missing_records": all_req
            }
        missing = []
        for r in all_req:
            rtype = r["type"]
            rhost = r["host"]
            if rtype == "MX" and not found["passes_mx"]:
                missing.append(r)
            elif rtype == "TXT" and "v=spf1" in r["value"] and not found["passes_spf"]:
                missing.append(r)
            elif rtype == "CNAME" and "_domainkey" in rhost and not found["passes_dkim"]:
                missing.append(r)
            elif rtype == "CNAME" and rhost == "_dmarc" and not found["passes_dmarc"]:
                missing.append(r)
        return {
            "domain": clean,
            "in_purelymail": True,
            "passes_mx": found["passes_mx"],
            "passes_spf": found["passes_spf"],
            "passes_dkim": found["passes_dkim"],
            "passes_dmarc": found["passes_dmarc"],
            "fully_healthy": bool(found["passes_mx"] and found["passes_spf"] and found["passes_dkim"] and found["passes_dmarc"]),
            "missing_records": missing
        }

    def add_domain(self, domain_name: str) -> Dict[str, Any]:
        """POST /addDomain -> adds a domain."""
        clean = str(domain_name).strip().lower()
        existing = {d["name"] for d in self.list_domains()}
        if clean in existing:
            return {"already_added": True, "added": True, "status": "ok", "domain": clean}
        try:
            self._request("/addDomain", {"domainName": clean})
        except RuntimeError as e:
            if "already exists" in str(e).lower():
                return {
                    "already_added": False,
                    "added": False,
                    "domain": clean,
                    "status": "conflict_other_account",
                    "conflict_other_account": True,
                    "error_code": "conflict_other_account",
                    "detail": (
                        f"Domain {clean} is still attached to another PurelyMail account (previous owner). "
                        f"Remove it at https://purelymail.com/manage/domains on the old account or contact "
                        f"support@purelymail.com with the live purelymail_ownership_proof TXT record to release it."
                    ),
                    "raw_error": str(e)[:160],
                }
            raise
        return {"already_added": False, "added": True, "status": "ok", "domain": clean}

    def recheck_domain_dns(self, domain_name: str) -> Dict[str, Any]:
        """POST /updateDomainSettings with recheckDns=True."""
        clean = str(domain_name).strip().lower()
        self._request("/updateDomainSettings", {
            "name": clean,
            "allowAccountReset": False,
            "symbolicSubaddressing": True,
            "recheckDns": True
        })
        return {"rechecked": True, "domain": clean}

    def delete_domain(self, domain_name: str) -> Dict[str, Any]:
        """POST /deleteDomain -> removes a domain from Purelymail."""
        clean = str(domain_name).strip().lower()
        self._request("/deleteDomain", {"name": clean})
        return {"deleted": True, "domain": clean}

    # ---------------- Routing Rules (Catch-All to PurelyMail Inbox) ----------------

    def list_routing_rules(self) -> List[Dict[str, Any]]:
        """POST /listRoutingRules -> all active routing rules."""
        res = self._request("/listRoutingRules", {})
        return res.get("rules") or []

    def ensure_catchall_rule(self, domain_name: str, target_addresses: List[str]) -> Dict[str, Any]:
        """Ensures a Catch-All rule exists for `domain_name` pointing only to `target_addresses`."""
        clean_dom = str(domain_name).strip().lower()
        targets = [t.strip().lower() for t in target_addresses if t and t.strip()]
        if not targets:
            raise ValueError("No target e-mail address provided for the Purelymail Catch-All")

        rules = self.list_routing_rules()
        for r in rules:
            if not isinstance(r, dict):
                continue
            r_dom = str(r.get("domainName") or "").strip().lower()
            is_catchall = bool(r.get("catchall")) or (bool(r.get("prefix")) and str(r.get("matchUser") or "") == "")
            if r_dom == clean_dom and is_catchall:
                existing_targets = [str(x).strip().lower() for x in (r.get("targetAddresses") or [])]
                if set(targets) == set(existing_targets):
                    return {"created": False, "already_exists": True, "rule_id": r.get("id"), "targets": existing_targets}
                if r.get("id") is not None:
                    try:
                        self._request("/deleteRoutingRule", {"routingRuleId": r.get("id")})
                    except Exception:
                        pass

        self._request("/createRoutingRule", {
            "domainName": clean_dom,
            "prefix": True,
            "matchUser": "",
            "targetAddresses": targets,
            "catchall": True
        })
        return {"created": True, "already_exists": False, "targets": targets}

    def switch_all_catchall_to_inbox(self, target_inbox_email: Optional[str] = None) -> Dict[str, Any]:
        """Switches all Catch-All rules of the PurelyMail domains to the PurelyMail internal inbox."""
        inbox_addr = self.resolve_inbox_user(target_inbox_email)
        if not inbox_addr:
            raise RuntimeError("No PurelyMail target inbox configured in PURELYMAIL_TARGET_EMAIL (.env)")
        domains = self.list_domains()
        updated = 0
        unchanged = 0
        errors = []
        for d in domains:
            dname = d.get("name")
            if not dname or d.get("is_shared"):
                continue
            try:
                res = self.ensure_catchall_rule(dname, [inbox_addr])
                if res.get("created"):
                    updated += 1
                else:
                    unchanged += 1
            except Exception as e:
                errors.append(f"{dname}: {str(e)[:100]}")
        return {
            "success": True,
            "inbox_email": inbox_addr,
            "updated_rules": updated,
            "unchanged_rules": unchanged,
            "total_domains": len(domains),
            "errors": errors
        }

    def remove_catchall_rules(self, domain_name: str) -> int:
        """Removes all routing rules associated with `domain_name`."""
        clean_dom = str(domain_name).strip().lower()
        removed = 0
        for r in self.list_routing_rules():
            if not isinstance(r, dict):
                continue
            if str(r.get("domainName") or "").strip().lower() == clean_dom and r.get("id") is not None:
                self._request("/deleteRoutingRule", {"routingRuleId": r.get("id")})
                removed += 1
        return removed

    @staticmethod
    def required_dns_records(ownership_code: str) -> List[Dict[str, Any]]:
        """Returns the 7 Purelymail DNS records configurable via .env."""
        mx_srv = (os.environ.get("PURELYMAIL_MX_SERVER") or "mailserver.purelymail.com").strip().rstrip(".")
        spf_val = (os.environ.get("PURELYMAIL_SPF_VALUE") or "v=spf1 include:_spf.purelymail.com ~all").strip()
        push_dkim = os.environ.get("PURELYMAIL_PUSH_DKIM_DMARC", "1").strip() != "0"

        recs = [
            {"type": "MX", "host": "@", "value": mx_srv, "priority": 50, "ttl": 3600},
            {"type": "TXT", "host": "@", "value": spf_val, "ttl": 3600},
        ]
        if ownership_code and ownership_code.strip():
            recs.insert(0, {"type": "TXT", "host": "@", "value": ownership_code.strip(), "ttl": 3600})

        if push_dkim:
            dkim1_h = (os.environ.get("PURELYMAIL_DKIM1_HOST") or "purelymail1._domainkey").strip()
            dkim1_v = (os.environ.get("PURELYMAIL_DKIM1_VALUE") or "key1.dkimroot.purelymail.com").strip().rstrip(".")
            dkim2_h = (os.environ.get("PURELYMAIL_DKIM2_HOST") or "purelymail2._domainkey").strip()
            dkim2_v = (os.environ.get("PURELYMAIL_DKIM2_VALUE") or "key2.dkimroot.purelymail.com").strip().rstrip(".")
            dkim3_h = (os.environ.get("PURELYMAIL_DKIM3_HOST") or "purelymail3._domainkey").strip()
            dkim3_v = (os.environ.get("PURELYMAIL_DKIM3_VALUE") or "key3.dkimroot.purelymail.com").strip().rstrip(".")
            dmarc_h = (os.environ.get("PURELYMAIL_DMARC_HOST") or "_dmarc").strip()
            dmarc_v = (os.environ.get("PURELYMAIL_DMARC_VALUE") or "dmarcroot.purelymail.com").strip().rstrip(".")
            recs.extend([
                {"type": "CNAME", "host": dkim1_h, "value": dkim1_v, "ttl": 3600},
                {"type": "CNAME", "host": dkim2_h, "value": dkim2_v, "ttl": 3600},
                {"type": "CNAME", "host": dkim3_h, "value": dkim3_v, "ttl": 3600},
                {"type": "CNAME", "host": dmarc_h, "value": dmarc_v, "ttl": 3600},
            ])
        return recs

    # ---------------- Webmail IMAP SSL Client (imap.purelymail.com:993) ----------------

    def _connect_imap(self, username: str, password: str) -> imaplib.IMAP4_SSL:
        # Fail-closed IMAP in test mode: no webmail network access
        # (no INBOX/Sent fetch, no APPEND) during automated tests.
        if os.environ.get('CRM_TEST_MODE') == '1':
            raise RuntimeError(
                'IMAP blocked in test mode (CRM_TEST_MODE=1): no webmail access '
                'allowed during automated tests.')
        ctx = ssl.create_default_context()
        imap = imaplib.IMAP4_SSL(self.imap_host, self.imap_port, ssl_context=ctx, timeout=20)
        imap.login(username, password)
        return imap

    # Recognized "sent" folder names (PurelyMail and standard IMAP servers).
    SENT_FOLDER_NAMES = ("sent", "sent items", "sent messages", "\\sent")

    def _resolve_sent_folder(self, imap) -> Optional[str]:
        """Detects the sent folder of the IMAP server (Sent / Sent Items / Sent Messages,
        or any name carrying the backslash-Sent flag). Returns the canonical name or None."""
        try:
            st, data = imap.list()
        except Exception:
            return None
        if st != "OK" or not data:
            return None
        for raw in data:
            if not isinstance(raw, (bytes, bytearray)) or not raw:
                continue
            text = raw.decode("utf-8", errors="ignore").strip()
            quoted = re.findall(r'"((?:[^"\\]|\\.)*)"', text)
            name = quoted[-1].strip() if quoted else ""
            if not name:
                continue
            if re.search(r"\([^)]*\\Sent[^)]*\)", text, re.IGNORECASE):
                return name
            if name.lower() in self.SENT_FOLDER_NAMES:
                return name
        return None

    @staticmethod
    def _extract_recipient_and_domain(msg: email.message.Message, known_domains: Optional[Set[str]] = None) -> Dict[str, str]:
        """Extracts the original recipient address (e.g. contact@domaine.com) and the matching domain in portfolio.db."""
        raw_headers = []
        for hdr in ("X-Original-To", "Delivered-To", "Envelope-To", "To", "Cc"):
            vals = msg.get_all(hdr) or []
            raw_headers.extend(vals)

        addresses = []
        for _, addr in getaddresses(raw_headers):
            clean_addr = (addr or "").strip().lower()
            if "@" in clean_addr and clean_addr not in addresses:
                addresses.append(clean_addr)

        if known_domains:
            for addr in addresses:
                dom = addr.split("@", 1)[1].strip()
                if dom in known_domains:
                    return {"recipient_email": addr, "matched_domain": dom}

        for addr in addresses:
            dom = addr.split("@", 1)[1].strip()
            if dom != "purelymail.com":
                return {"recipient_email": addr, "matched_domain": dom}

        first_addr = addresses[0] if addresses else ""
        first_dom = first_addr.split("@", 1)[1] if "@" in first_addr else ""
        return {"recipient_email": first_addr, "matched_domain": first_dom}

    def fetch_inbox_messages(self, username: str, password: str, limit: int = 40,
                             known_domains: Optional[Set[str]] = None,
                             folder: str = "INBOX") -> Dict[str, Any]:
        """Reads the headers of the latest e-mails of the PurelyMail inbox via IMAP SSL and links them to the CRM domains.

        folder: "INBOX" (default) or "SENT" - for SENT, the real sent folder is
        auto-detected (Sent / Sent Items / Sent Messages, or any name with the
        backslash-Sent flag). If the folder does not exist, returns an empty list (success=True)."""
        imap = self._connect_imap(username, password)
        try:
            folder_key = (folder or "INBOX").strip().upper()
            is_sent = folder_key != "INBOX"
            if is_sent:
                folder_name = self._resolve_sent_folder(imap) or "SENT"
                st_sel, _ = imap.select(folder_name, readonly=True)
                if st_sel != "OK":
                    return {
                        "success": True,
                        "inbox_user": username,
                        "folder": "sent",
                        "sent_folder": folder_name,
                        "total_messages": 0,
                        "unread_count": 0,
                        "messages": [],
                    }
            else:
                folder_name = "INBOX"
                status, _ = imap.select("INBOX", readonly=True)
                if status != "OK":
                    raise RuntimeError("Unable to open the INBOX folder on PurelyMail")

            _, unseen_data = imap.uid("search", None, "UNSEEN")
            unseen_uids = set((unseen_data[0] or b"").decode("ascii", errors="ignore").split())

            _, all_data = imap.uid("search", None, "ALL")
            all_uids = (all_data[0] or b"").decode("ascii", errors="ignore").split()
            recent_uids = list(reversed(all_uids))[:max(1, min(int(limit or 40), 100))]

            messages = []

            def _parse_headers(raw_bytes: bytes, uid: str) -> Optional[Dict[str, Any]]:
                """Parses the IMAP headers of a message (strictly identical output format)."""
                if not raw_bytes:
                    return None
                msg = email.message_from_bytes(raw_bytes)
                subj = _decode_mime_str(msg.get("Subject")) or "(No subject)"
                from_raw = _decode_mime_str(msg.get("From"))
                from_name, from_addr = parseaddr(from_raw)
                try:
                    to_addr = parseaddr(_decode_mime_str(msg.get("To")) or "")[1]
                except Exception:
                    to_addr = ""
                date_raw = msg.get("Date") or ""
                try:
                    dt_iso = parsedate_to_datetime(date_raw).strftime("%Y-%m-%d %H:%M")
                except Exception:
                    dt_iso = str(date_raw)[:16]

                if is_sent:
                    # Sent message: the sender is our alias of the domain,
                    # the domain is the one in From; the recipient is in To.
                    from_dom = (from_addr or "").lower().split("@", 1)[1] if "@" in (from_addr or "") else ""
                    matched = from_dom if (known_domains and from_dom in known_domains) else ""
                    return {
                        "uid": uid,
                        "subject": subj,
                        "from_name": _decode_mime_str(from_name) or from_addr,
                        "from_email": (from_addr or "").lower(),
                        "to_email": (to_addr or "").lower(),
                        "recipient_email": (to_addr or "").lower(),
                        "matched_domain": matched,
                        "date": dt_iso,
                        "message_id": (msg.get("Message-ID") or "").strip(),
                        "unread": False,
                    }

                match_info = self._extract_recipient_and_domain(msg, known_domains)
                return {
                    "uid": uid,
                    "subject": subj,
                    "from_name": _decode_mime_str(from_name) or from_addr,
                    "from_email": (from_addr or "").lower(),
                    "to_email": (to_addr or "").lower(),
                    "recipient_email": match_info["recipient_email"],
                    "matched_domain": match_info["matched_domain"],
                    "date": dt_iso,
                    "message_id": (msg.get("Message-ID") or "").strip(),
                    "unread": uid in unseen_uids,
                }

            # IMAP fetch in a SINGLE grouped call: 1 network round trip for the
            # N most recent headers instead of N sequential calls.
            uid_headers: Dict[str, bytes] = {}
            hdrs_ok = False
            if recent_uids:
                try:
                    st, uid_data = imap.uid(
                        "fetch",
                        ",".join(str(u) for u in recent_uids),
                        "(UID FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID DELIVERED-TO X-ORIGINAL-TO ENVELOPE-TO)])"
                    )
                    if st == "OK":
                        for part in (uid_data or []):
                            line = part[0] if isinstance(part, tuple) else part
                            body = part[1] if (isinstance(part, tuple) and len(part) > 1) else b""
                            if not isinstance(body, (bytes, bytearray)) or not body:
                                continue
                            m_uid = re.search(rb"UID\s+(\d+)", line if isinstance(line, bytes) else str(line).encode("ascii", "ignore"))
                            if m_uid:
                                uid_headers[m_uid.group(1).decode("ascii")] = bytes(body)
                        hdrs_ok = all(str(u) in uid_headers for u in recent_uids)
                except Exception:
                    hdrs_ok = False

            if hdrs_ok:
                for uid in recent_uids:
                    item = _parse_headers(uid_headers[str(uid)], str(uid))
                    if item:
                        messages.append(item)
            else:
                # Fallback: per-UID loop (one fetch per UID) ONLY if the grouped parsing failed.
                for uid in recent_uids:
                    try:
                        st, msg_data = imap.uid("fetch", uid, "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID DELIVERED-TO X-ORIGINAL-TO ENVELOPE-TO)])")
                    except Exception:
                        continue
                    if st != "OK" or not msg_data:
                        continue
                    raw_bytes = b""
                    for part in msg_data:
                        if isinstance(part, tuple) and len(part) > 1:
                            raw_bytes += part[1]
                    item = _parse_headers(raw_bytes, str(uid))
                    if item:
                        messages.append(item)

            return {
                "success": True,
                "inbox_user": username,
                "folder": "sent" if is_sent else "inbox",
                "total_messages": len(all_uids),
                "unread_count": len(unseen_uids) if not is_sent else 0,
                "messages": messages,
            }
        finally:
            try:
                imap.logout()
            except Exception:
                pass

    def get_message_detail(self, username: str, password: str, uid: str,
                           known_domains: Optional[Set[str]] = None, mark_seen: bool = True,
                           folder: str = "INBOX") -> Dict[str, Any]:
        """Fetches the full content (text and cleaned HTML) of an e-mail by its IMAP UID.

        folder: "INBOX" (default) or "SENT" (auto-detected sent folder)."""
        imap = self._connect_imap(username, password)
        try:
            folder_key = (folder or "INBOX").strip().upper()
            is_sent = folder_key != "INBOX"
            if is_sent:
                folder_name = self._resolve_sent_folder(imap) or "SENT"
            else:
                folder_name = "INBOX"
            sel_st, _ = imap.select(folder_name, readonly=not (mark_seen and not is_sent))
            if sel_st != "OK":
                raise RuntimeError(f"Folder {folder_name} not found on the IMAP server")
            st, msg_data = imap.uid("fetch", str(uid), "(RFC822)")
            if st != "OK" or not msg_data:
                raise RuntimeError(f"Message UID {uid} not found")
            raw_bytes = b""
            for part in msg_data:
                if isinstance(part, tuple) and len(part) > 1:
                    raw_bytes += part[1]
            if not raw_bytes:
                raise RuntimeError(f"Body of message UID {uid} is empty")

            if mark_seen and not is_sent:
                try:
                    imap.uid("store", str(uid), "+FLAGS", "(\\Seen)")
                except Exception:
                    pass

            msg = email.message_from_bytes(raw_bytes)
            subj = _decode_mime_str(msg.get("Subject")) or "(No subject)"
            from_raw = _decode_mime_str(msg.get("From"))
            from_name, from_addr = parseaddr(from_raw)
            to_raw = _decode_mime_str(msg.get("To"))
            date_raw = msg.get("Date") or ""
            try:
                dt_iso = parsedate_to_datetime(date_raw).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                dt_iso = str(date_raw)[:25]

            text_parts = []
            html_parts = []
            attachments = []

            if msg.is_multipart():
                for part in msg.walk():
                    c_type = (part.get_content_type() or "").lower()
                    c_disp = str(part.get("Content-Disposition") or "").lower()
                    if "attachment" in c_disp:
                        fname = _decode_mime_str(part.get_filename())
                        if fname:
                            attachments.append(fname)
                        continue
                    if c_type == "text/plain":
                        payload = part.get_payload(decode=True) or b""
                        charset = part.get_content_charset() or "utf-8"
                        text_parts.append(payload.decode(charset, errors="replace"))
                    elif c_type == "text/html":
                        payload = part.get_payload(decode=True) or b""
                        charset = part.get_content_charset() or "utf-8"
                        html_parts.append(payload.decode(charset, errors="replace"))
            else:
                c_type = (msg.get_content_type() or "").lower()
                payload = msg.get_payload(decode=True) or b""
                charset = msg.get_content_charset() or "utf-8"
                decoded = payload.decode(charset, errors="replace")
                if c_type == "text/html":
                    html_parts.append(decoded)
                else:
                    text_parts.append(decoded)

            body_text = "\n".join(text_parts).strip()
            body_html = "\n".join(html_parts).strip()
            if not body_text and body_html:
                body_text = _strip_html_tags(body_html)

            try:
                to_addr = parseaddr(to_raw or "")[1]
            except Exception:
                to_addr = ""
            if is_sent:
                # Sent message: domain = that of the sender alias (From).
                from_dom = (from_addr or "").lower().split("@", 1)[1] if "@" in (from_addr or "") else ""
                matched = from_dom if (known_domains and from_dom in known_domains) else ""
                recip = (to_addr or "").lower()
            else:
                match_info = self._extract_recipient_and_domain(msg, known_domains)
                recip = match_info["recipient_email"]
                matched = match_info["matched_domain"]
            return {
                "success": True,
                "uid": str(uid),
                "subject": subj,
                "from_name": _decode_mime_str(from_name) or from_addr,
                "from_email": (from_addr or "").lower(),
                "to_header": to_raw,
                "to_email": (to_addr or "").lower(),
                "recipient_email": recip,
                "matched_domain": matched,
                "date": dt_iso,
                "message_id": (msg.get("Message-ID") or "").strip(),
                "references": (msg.get("References") or "").strip(),
                "body_text": body_text,
                "body_html": _sanitize_email_html(body_html),
                "attachments": attachments,
            }
        finally:
            try:
                imap.logout()
            except Exception:
                pass

    def delete_message(self, username: str, password: str, uid: str) -> Dict[str, Any]:
        """Deletes a message from the PurelyMail inbox via IMAP SSL."""
        imap = self._connect_imap(username, password)
        try:
            imap.select("INBOX", readonly=False)
            imap.uid("store", str(uid), "+FLAGS", "(\\Deleted)")
            imap.expunge()
            return {"success": True, "deleted_uid": str(uid)}
        finally:
            try:
                imap.logout()
            except Exception:
                pass

    # ---------------- Outgoing SMTP SSL Client (smtp.purelymail.com:465) ----------------

    def send_domain_email(self, username: str, password: str, from_email: str, to_email: str,
                          subject: str, body_text: str, sender_display_name: str = "Domain Sales",
                          in_reply_to: Optional[str] = None, references: Optional[str] = None) -> Dict[str, Any]:
        """Sends an e-mail or a reply via smtp.purelymail.com:465 using the domain alias
        (e.g. sales@domaine.com) as the visible sender (From / Reply-To)."""
        # Fail-closed guard - in test mode (CRM_TEST_MODE=1), no real SMTP send
        # (no IMAP APPEND copy either) is possible, regardless of the stubs in
        # the upper layers. Set by run_tests.py / tests.
        if os.environ.get('CRM_TEST_MODE') == '1':
            raise RuntimeError(
                'SMTP blocked in test mode (CRM_TEST_MODE=1): no external send '
                'allowed during automated tests.')
        raw_from = str(from_email or "")
        raw_to = str(to_email or "")
        if re.search(r"[\r\n\x00-\x1f]", raw_from):
            raise ValueError("Invalid sender address (control characters / CRLF forbidden)")
        if re.search(r"[\r\n\x00-\x1f]", raw_to):
            raise ValueError("Invalid recipient address (control characters / CRLF forbidden)")
        clean_from = _clean_header_value(raw_from).lower()
        clean_to = _clean_header_value(raw_to)
        if not clean_from or "@" not in clean_from:
            raise ValueError("Invalid sender address (from_email)")
        if not clean_to or "@" not in clean_to:
            raise ValueError("Invalid recipient address (to_email)")

        msg = EmailMessage()
        disp = _clean_header_value(sender_display_name or "Domain Sales") or "Domain Sales"
        msg["From"] = f"{disp} <{clean_from}>"
        msg["Reply-To"] = clean_from
        msg["To"] = clean_to
        msg["Subject"] = _clean_header_value(subject) or "Domain Inquiry"
        msg["Date"] = formatdate(localtime=True)
        domain_part = clean_from.split("@", 1)[1]
        msg["Message-ID"] = make_msgid(domain=domain_part)
        if in_reply_to:
            msg["In-Reply-To"] = _clean_header_value(in_reply_to)
        if references:
            msg["References"] = _clean_header_value(references)
        elif in_reply_to:
            msg["References"] = _clean_header_value(in_reply_to)

        msg.set_content(body_text or "")

        ctx = ssl.create_default_context()
        raw_email = msg.as_bytes()
        with smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, context=ctx, timeout=20) as smtp:
            smtp.login(username, password)
            smtp.send_message(msg)

        # Best-effort copy into the IMAP sent folder: PurelyMail does not always
        # keep pure SMTP sends. Any failure is ignored -
        # the local history (sent_emails table) is authoritative on the CRM side.
        try:
            imap = self._connect_imap(username, password)
            try:
                sfolder = self._resolve_sent_folder(imap)
                if sfolder:
                    imap.append(sfolder, None, None, raw_email)
            finally:
                try:
                    imap.logout()
                except Exception:
                    pass
        except Exception:
            pass

        return {
            "success": True,
            "from_email": clean_from,
            "to_email": clean_to,
            "subject": msg["Subject"],
            "message_id": msg["Message-ID"]
        }