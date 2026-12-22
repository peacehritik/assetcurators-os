#!/usr/bin/env python3
"""CapRover v2 API client for Sovereign Lander custom domain routing and SSL.

Supports:
  - Anti-SSRF URL validation via services.ssrf.validate_public_url
  - Login via POST /api/v2/login (x-namespace: captain) with bounded token cache
  - Probing Captain connectivity, target app existence, and attached custom domains
  - Idempotent custom domain attach + Let's Encrypt SSL provisioning (domain + www)
  - Idempotent custom domain detachment (domain + www)
  - Fail-closed guard when CRM_TEST_MODE=1 (zero outbound network calls)
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests

try:
    from services.ssrf import validate_public_url
except ImportError:  # pragma: no cover - fallback when connectors/ is on sys.path
    from ssrf import validate_public_url


class CapRoverClient:
    """Native CapRover v2 REST client for custom domain + SSL automation."""

    DEFAULT_LANDER_APP = "domain-lander-engine"
    DEFAULT_TIMEOUT = 15
    SSL_TIMEOUT = 45
    TOKEN_TTL_SECONDS = 600

    def __init__(self) -> None:
        self._token: Optional[str] = None
        self._token_ts: float = 0.0
        self._token_fingerprint: str = ""

    @property
    def base_url(self) -> str:
        return (os.environ.get("CAPROVER_URL") or "").strip().rstrip("/")

    @property
    def password(self) -> str:
        return (os.environ.get("CAPROVER_PASSWORD") or "").strip()

    @property
    def lander_app(self) -> str:
        return (os.environ.get("CAPROVER_LANDER_APP") or "").strip() or self.DEFAULT_LANDER_APP

    def is_configured(self) -> bool:
        """Return True when CAPROVER_URL and CAPROVER_PASSWORD are set."""
        return bool(self.base_url and self.password)

    def _sanitize_error(self, text: Any) -> str:
        """Strip password/token secrets from error messages before returning or logging."""
        msg = str(text or "")
        for secret in (self.password, self._token):
            if secret and len(secret) >= 3:
                msg = msg.replace(secret, "***")
        msg = re.sub(r"(?i)(x-captain-auth|token|password)\s*[:=]\s*[^\s,;\"']+", r"\1=***", msg)
        return msg

    def validate_url(self, raw_url: Optional[str] = None) -> str:
        """Validate CAPROVER_URL against the public-URL SSRF policy."""
        url = (raw_url if raw_url is not None else self.base_url).strip().rstrip("/")
        if not url:
            raise ValueError("CAPROVER_URL is empty")
        try:
            parsed = urlparse(url)
        except Exception as exc:
            raise ValueError(f"CAPROVER_URL is not parseable: {exc}")
        if parsed.username or parsed.password:
            raise ValueError("Inline credentials (user:pass) are not allowed in CAPROVER_URL")
        validate_public_url(url)
        return url

    @staticmethod
    def _guard_test_mode() -> None:
        if os.environ.get("CRM_TEST_MODE", "").strip().lower() in ("1", "true", "yes", "on"):
            raise RuntimeError(
                "CapRover network call blocked in test mode (CRM_TEST_MODE=1): "
                "no live CapRover access allowed during automated tests."
            )

    @staticmethod
    def _normalize_domain(domain: str) -> str:
        clean = str(domain or "").strip().lower().rstrip(".")
        if not clean or "." not in clean or any(ch in clean for ch in (" ", "/", "\\", "*", "?")):
            raise ValueError(f"Invalid domain name for CapRover: {domain!r}")
        return clean

    def _raw_request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: int = DEFAULT_TIMEOUT,
    ) -> Dict[str, Any]:
        self._guard_test_mode()
        base = self.validate_url()
        req_headers = {
            "x-namespace": "captain",
            "Content-Type": "application/json",
        }
        if headers:
            req_headers.update(headers)
        url = f"{base}{path}"
        resp = requests.request(
            method,
            url,
            json=json_body,
            headers=req_headers,
            timeout=timeout,
            allow_redirects=False,
        )
        if resp.status_code in (301, 302, 303, 307, 308):
            raise RuntimeError("CapRover HTTP redirect blocked (anti-SSRF)")
        if resp.status_code >= 400:
            err = RuntimeError(
                f"CapRover HTTP {resp.status_code}: {self._sanitize_error((resp.text or '')[:200])}"
            )
            setattr(err, "_http_status", resp.status_code)
            raise err
        try:
            data = resp.json()
        except Exception as exc:
            raise RuntimeError(f"CapRover returned invalid JSON: {exc}")
        if not isinstance(data, dict):
            raise RuntimeError("CapRover returned non-object JSON payload")
        status_code = data.get("status")
        if status_code is not None and status_code not in (100, 101, 102):
            desc = self._sanitize_error(data.get("description") or "operation failed")
            err = RuntimeError(f"CapRover API status {status_code}: {desc[:200]}")
            setattr(err, "_caprover_status", status_code)
            raise err
        return data

    def login(self, force_refresh: bool = False) -> str:
        """Authenticate against POST /api/v2/login and cache the x-captain-auth token."""
        if not self.is_configured():
            raise RuntimeError("CapRover credentials not configured (CAPROVER_URL / CAPROVER_PASSWORD)")
        fp = hashlib.sha256(f"{self.base_url}\x00{self.password}".encode("utf-8")).hexdigest()
        if (
            not force_refresh
            and self._token
            and self._token_fingerprint == fp
            and (time.monotonic() - self._token_ts) < self.TOKEN_TTL_SECONDS
        ):
            return self._token
        data = self._raw_request(
            "POST",
            "/api/v2/login",
            json_body={"password": self.password},
            timeout=self.DEFAULT_TIMEOUT,
        )
        token = str(((data.get("data") or {}).get("token")) or "").strip()
        if not token:
            raise RuntimeError("CapRover login succeeded without returning a token")
        self._token = token
        self._token_ts = time.monotonic()
        self._token_fingerprint = fp
        return token

    def _auth_request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: int = DEFAULT_TIMEOUT,
    ) -> Dict[str, Any]:
        for attempt in range(2):
            token = self.login(force_refresh=(attempt > 0))
            try:
                return self._raw_request(
                    method,
                    path,
                    json_body=json_body,
                    headers={"x-captain-auth": token},
                    timeout=timeout,
                )
            except RuntimeError as exc:
                http_st = getattr(exc, "_http_status", None)
                cap_st = getattr(exc, "_caprover_status", None)
                err_low = str(exc).lower()
                is_auth_err = (
                    http_st == 401
                    or cap_st in (1105, 1106)
                    or "token expired" in err_low
                    or "not authenticated" in err_low
                    or "invalid token" in err_low
                )
                if attempt == 0 and is_auth_err:
                    self._token = None
                    continue
                raise
        raise RuntimeError("CapRover request failed after auth retry")

    def get_app_definition(self, app_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Return the CapRover appDefinition dict for app_name, or None if absent."""
        target = (app_name or self.lander_app).strip()
        data = self._auth_request("GET", "/api/v2/user/apps/appDefinitions", timeout=self.DEFAULT_TIMEOUT)
        defs = (data.get("data") or {}).get("appDefinitions") or []
        for item in defs:
            if isinstance(item, dict) and str(item.get("appName") or "").strip() == target:
                return item
        return None

    def list_custom_domains(self, app_name: Optional[str] = None) -> List[Dict[str, Any]]:
        """List attached custom domains and SSL status for the target CapRover app."""
        app_def = self.get_app_definition(app_name)
        if not app_def:
            return []
        out: List[Dict[str, Any]] = []
        for cd in app_def.get("customDomain") or []:
            if not isinstance(cd, dict):
                continue
            dom = str(cd.get("publicDomain") or "").strip().lower()
            if dom:
                out.append({"domain": dom, "has_ssl": bool(cd.get("hasSsl"))})
        return out

    def probe(self) -> Dict[str, Any]:
        """Validate CapRover connectivity, login, app presence, and custom domains."""
        app_name = self.lander_app
        if not self.is_configured():
            return {
                "status": "not_configured",
                "message": "CAPROVER_URL or CAPROVER_PASSWORD not configured",
                "app_name": app_name,
                "app_found": False,
                "custom_domains": [],
            }
        try:
            self.login(force_refresh=True)
            app_def = self.get_app_definition(app_name)
            if app_def is None:
                return {
                    "status": "error",
                    "message": f"CapRover connected but app '{app_name}' not found",
                    "app_name": app_name,
                    "app_found": False,
                    "custom_domains": [],
                }
            domains = [
                {
                    "domain": str(cd.get("publicDomain") or "").strip().lower(),
                    "has_ssl": bool(cd.get("hasSsl")),
                }
                for cd in (app_def.get("customDomain") or [])
                if isinstance(cd, dict) and cd.get("publicDomain")
            ]
            return {
                "status": "ok",
                "message": f"CapRover connected; app '{app_name}' ready ({len(domains)} custom domain(s))",
                "detail": f"App: {app_name} | Custom domains: {len(domains)}",
                "app_name": app_name,
                "app_found": True,
                "custom_domains": domains,
                "custom_domains_count": len(domains),
            }
        except Exception as exc:
            return {
                "status": "error",
                "message": self._sanitize_error(str(exc))[:200],
                "app_name": app_name,
                "app_found": False,
                "custom_domains": [],
            }

    check_api_status = probe

    def provision_domain(
        self,
        domain: str,
        include_www: bool = True,
        app_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Idempotently attach custom domain(s) and enable Let's Encrypt SSL on CapRover."""
        clean = self._normalize_domain(domain)
        target_app = (app_name or self.lander_app).strip()
        hosts = [clean, f"www.{clean}"] if (include_www and not clean.startswith("www.")) else [clean]
        app_def = self.get_app_definition(target_app)
        if app_def is None:
            return {
                "success": False,
                "status": "error",
                "app_name": target_app,
                "domain": clean,
                "attached": False,
                "ssl_enabled": False,
                "ssl_pending": False,
                "hosts": [],
                "error": f"CapRover app '{target_app}' not found",
            }

        existing = {
            str(cd.get("publicDomain") or "").strip().lower(): bool(cd.get("hasSsl"))
            for cd in (app_def.get("customDomain") or [])
            if isinstance(cd, dict) and cd.get("publicDomain")
        }

        host_results: List[Dict[str, Any]] = []
        all_attached = True
        all_ssl_enabled = True
        any_ssl_pending = False
        first_error: Optional[str] = None

        for host in hosts:
            attach_state = "failed"
            ssl_state = "skipped"
            host_err: Optional[str] = None
            ssl_err: Optional[str] = None

            if host in existing:
                attach_state = "already_attached"
                host_attached = True
            else:
                try:
                    self._auth_request(
                        "POST",
                        "/api/v2/user/apps/appDefinitions/customdomain",
                        json_body={"appName": target_app, "customDomain": host},
                        timeout=self.DEFAULT_TIMEOUT,
                    )
                    attach_state = "attached"
                    host_attached = True
                except Exception as exc:
                    err_s = self._sanitize_error(str(exc))
                    if "already" in err_s.lower():
                        attach_state = "already_attached"
                        host_attached = True
                    else:
                        host_attached = False
                        all_attached = False
                        host_err = err_s[:200]
                        if first_error is None:
                            first_error = host_err

            if host_attached:
                if existing.get(host) is True:
                    ssl_state = "already_enabled"
                else:
                    try:
                        self._auth_request(
                            "POST",
                            "/api/v2/user/apps/appDefinitions/enablecustomdomainssl",
                            json_body={"appName": target_app, "customDomain": host},
                            timeout=self.SSL_TIMEOUT,
                        )
                        ssl_state = "enabled"
                    except Exception as exc:
                        err_s = self._sanitize_error(str(exc))
                        if "already" in err_s.lower():
                            ssl_state = "already_enabled"
                        else:
                            ssl_state = "ssl_pending"
                            all_ssl_enabled = False
                            any_ssl_pending = True
                            ssl_err = err_s[:200]
            else:
                all_ssl_enabled = False

            entry: Dict[str, Any] = {"host": host, "attached": attach_state, "ssl": ssl_state}
            if host_err:
                entry["error"] = host_err
            if ssl_err:
                entry["ssl_error"] = ssl_err
            host_results.append(entry)

        if not all_attached:
            status = "error"
        elif any_ssl_pending:
            status = "ssl_pending"
        else:
            status = "ok"

        return {
            "success": all_attached,
            "status": status,
            "app_name": target_app,
            "domain": clean,
            "attached": all_attached,
            "ssl_enabled": all_attached and all_ssl_enabled,
            "ssl_pending": all_attached and any_ssl_pending,
            "hosts": host_results,
            "error": first_error,
        }

    def detach_domain(
        self,
        domain: str,
        include_www: bool = True,
        app_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Idempotently remove custom domain(s) from the CapRover app."""
        clean = self._normalize_domain(domain)
        target_app = (app_name or self.lander_app).strip()
        hosts = [clean, f"www.{clean}"] if (include_www and not clean.startswith("www.")) else [clean]
        app_def = self.get_app_definition(target_app)
        if app_def is None:
            return {
                "success": False,
                "status": "error",
                "app_name": target_app,
                "domain": clean,
                "detached": False,
                "hosts": [],
                "error": f"CapRover app '{target_app}' not found",
            }

        existing = {
            str(cd.get("publicDomain") or "").strip().lower()
            for cd in (app_def.get("customDomain") or [])
            if isinstance(cd, dict) and cd.get("publicDomain")
        }

        host_results: List[Dict[str, Any]] = []
        all_ok = True
        any_detached = False
        first_error: Optional[str] = None

        for host in hosts:
            if host not in existing:
                host_results.append({"host": host, "status": "already_absent"})
                continue
            try:
                self._auth_request(
                    "POST",
                    "/api/v2/user/apps/appDefinitions/removecustomdomain",
                    json_body={"appName": target_app, "customDomain": host},
                    timeout=self.DEFAULT_TIMEOUT,
                )
                host_results.append({"host": host, "status": "detached"})
                any_detached = True
            except Exception as exc:
                err_s = self._sanitize_error(str(exc))
                err_l = err_s.lower()
                if any(tok in err_l for tok in ("not found", "does not exist", "absent")):
                    host_results.append({"host": host, "status": "already_absent"})
                else:
                    all_ok = False
                    if first_error is None:
                        first_error = err_s[:200]
                    host_results.append({"host": host, "status": "failed", "error": err_s[:200]})

        return {
            "success": all_ok,
            "status": "ok" if all_ok else "error",
            "app_name": target_app,
            "domain": clean,
            "detached": any_detached,
            "hosts": host_results,
            "error": first_error,
        }
