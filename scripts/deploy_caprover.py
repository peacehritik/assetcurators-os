#!/usr/bin/env python3
"""Secret-safe native CapRover deployer for Domain Portfolio CRM.

Builds an in-memory tar archive from a strict whitelist of application files,
verifies zero secrets/databases/forbidden paths are included, enforces a local
compileall syntax gate (unless --skip-tests), deploys to CapRover v2 using
CAPROVER_APP_TOKEN (or CAPROVER_PASSWORD fallback), streams build logs, and
probes /api/health without ever printing tokens or passwords.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.ssrf import validate_public_url

WHITELIST_FILES: Tuple[str, ...] = (
    "captain-definition",
    "Dockerfile",
    "requirements.txt",
    "LICENSE",
    "NOTICE",
    "app.py",
)

WHITELIST_DIRS: Tuple[str, ...] = (
    "blueprints",
    "connectors",
    "services",
    "static",
    "templates",
)

FORBIDDEN_DIR_NAMES = frozenset({
    "__pycache__",
    ".git",
    "backups",
    "logs",
    "tests",
    "docs",
    ".venv",
    ".pytest_cache",
    ".vscode",
    ".crm_runtime",
    ".ai_backups",
    "db_backups",
    ".restore_staging",
    "_archive",
})

FORBIDDEN_EXTENSIONS: Tuple[str, ...] = (
    ".pyc",
    ".pyo",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".db",
    ".db-wal",
    ".db-shm",
    ".sqlite",
    ".sqlite3",
)

COMPILEALL_TARGETS: Tuple[str, ...] = (
    "app.py",
    "blueprints",
    "connectors",
    "services",
    "scripts",
    "tests",
    "run_tests.py",
)

_APP_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}$")
_SECRET_KV_RE = re.compile(
    r"(?i)(x-captain-app-token|x-captain-auth|app_?token|password|secret_?key|api_?key|token)\s*([:=])\s*([^\s,;\"']+)"
)
_BEARER_RE = re.compile(r"(?i)(Bearer)\s+[A-Za-z0-9._\-]+")


def sanitize_text(text: Any, secrets: Sequence[str] = ()) -> str:
    """Redact known secrets and token/password header or query patterns."""
    msg = str(text or "")
    for secret in secrets:
        s = str(secret or "")
        if len(s) >= 3:
            msg = msg.replace(s, "***")
    msg = _SECRET_KV_RE.sub(r"\1\2***", msg)
    msg = _BEARER_RE.sub(r"\1 ***", msg)
    return msg


def load_env_silently(root_dir: Path) -> None:
    """Load root_dir/.env silently without overriding existing env vars or logging values."""
    env_path = Path(root_dir).resolve() / ".env"
    if not env_path.is_file():
        return
    from dotenv import load_dotenv

    load_dotenv(dotenv_path=env_path, override=False)


def is_forbidden_path(rel_posix: str) -> Optional[str]:
    """Return rejection reason if rel_posix is forbidden or outside whitelist."""
    if not rel_posix or rel_posix.startswith("/") or "\\" in rel_posix:
        return "invalid_path"
    norm = rel_posix.lstrip("./")
    if not norm:
        return "empty_path"
    parts = norm.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return "unsafe_traversal"

    for seg in parts[:-1]:
        if seg in FORBIDDEN_DIR_NAMES or seg.startswith("."):
            return f"forbidden_dir:{seg}"

    base = parts[-1]
    low_base = base.lower()
    if low_base.startswith(".env"):
        return "forbidden_env_file"
    if low_base.startswith("portfolio.db"):
        return "forbidden_db_file"
    if low_base == ".bridge_token" or ".bak" in low_base or ".backup_" in low_base:
        return "forbidden_backup_or_token"
    if low_base.endswith(FORBIDDEN_EXTENSIONS):
        return "forbidden_extension"

    if len(parts) == 1:
        if norm not in WHITELIST_FILES:
            return "not_in_root_whitelist"
        return None

    if parts[0] not in WHITELIST_DIRS:
        return f"not_in_dir_whitelist:{parts[0]}"
    return None


def collect_whitelist_files(root_dir: Path) -> List[Tuple[Path, str]]:
    """Collect (abs_path, posix_arcname) pairs strictly from the whitelist."""
    root = Path(root_dir).resolve()
    collected: List[Tuple[Path, str]] = []

    for fname in WHITELIST_FILES:
        fpath = root / fname
        if not fpath.is_file():
            raise FileNotFoundError(f"Required whitelisted file missing: {fname}")
        reason = is_forbidden_path(fname)
        if reason:
            raise RuntimeError(f"Whitelisted file rejected ({reason}): {fname}")
        collected.append((fpath, fname))

    for dname in WHITELIST_DIRS:
        dpath = root / dname
        if not dpath.is_dir():
            raise FileNotFoundError(f"Required whitelisted directory missing: {dname}/")
        dir_files = 0
        for dirpath, dirnames, filenames in os.walk(dpath, topdown=True, followlinks=False):
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in FORBIDDEN_DIR_NAMES and not d.startswith(".")
            )
            for fn in sorted(filenames):
                full_p = Path(dirpath) / fn
                if full_p.is_symlink():
                    continue
                rel_posix = full_p.relative_to(root).as_posix()
                if is_forbidden_path(rel_posix) is not None:
                    continue
                collected.append((full_p, rel_posix))
                dir_files += 1
        if dir_files == 0:
            raise RuntimeError(f"Whitelisted directory has no packagable files: {dname}/")

    collected.sort(key=lambda item: item[1])
    return collected


def audit_tar_bytes(tar_bytes: bytes) -> List[str]:
    """Verify an in-memory tar archive contains only whitelisted regular files."""
    members: List[str] = []
    seen = set()
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
        for info in tf.getmembers():
            if not info.isreg():
                raise RuntimeError(f"Non-regular tar member rejected: {info.name}")
            reason = is_forbidden_path(info.name)
            if reason:
                raise RuntimeError(f"Forbidden tar member rejected ({reason}): {info.name}")
            if info.name in seen:
                raise RuntimeError(f"Duplicate tar member rejected: {info.name}")
            seen.add(info.name)
            members.append(info.name)

    for req_file in WHITELIST_FILES:
        if req_file not in seen:
            raise RuntimeError(f"Required file missing from tar archive: {req_file}")
    for req_dir in WHITELIST_DIRS:
        prefix = f"{req_dir}/"
        if not any(m.startswith(prefix) for m in members):
            raise RuntimeError(f"Required directory missing from tar archive: {req_dir}/")
    return sorted(members)


def build_deploy_tar(root_dir: Path) -> Tuple[bytes, List[str]]:
    """Build and audit an in-memory tar archive using deterministic metadata."""
    files = collect_whitelist_files(root_dir)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for abs_path, arcname in files:
            data = abs_path.read_bytes()
            tinfo = tarfile.TarInfo(name=arcname)
            tinfo.size = len(data)
            tinfo.mode = 0o644
            tinfo.uid = 0
            tinfo.gid = 0
            tinfo.uname = ""
            tinfo.gname = ""
            tinfo.mtime = 0
            tf.addfile(tinfo, io.BytesIO(data))
    tar_bytes = buf.getvalue()
    members = audit_tar_bytes(tar_bytes)
    return tar_bytes, members


def run_compileall_gate(root_dir: Path) -> None:
    """Run Python syntax gate via compileall; raise RuntimeError on any failure."""
    root = Path(root_dir).resolve()
    targets = [t for t in COMPILEALL_TARGETS if (root / t).exists()]
    if not targets:
        raise RuntimeError("No compileall targets found")
    cmd = [sys.executable, "-X", "utf8", "-m", "compileall", "-q", *targets]
    proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        details = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        raise RuntimeError(f"compileall gate failed (exit {proc.returncode}): {details[:400]}")


def validate_target_url(raw_url: str, label: str = "URL") -> str:
    """Validate an HTTPS/HTTP public URL against anti-SSRF rules."""
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        raise ValueError(f"{label} is empty")
    parsed = urlparse(url)
    if parsed.username or parsed.password:
        raise ValueError(f"Inline credentials are not allowed in {label}")
    validate_public_url(url)
    return url


def derive_health_url(base_url: str, app_name: str, explicit_health_url: str = "") -> str:
    """Resolve the /api/health probe URL from CLI flag, env, or Captain host."""
    cand = str(explicit_health_url or "").strip() or (os.environ.get("CAPROVER_HEALTH_URL") or "").strip()
    if cand:
        if cand.endswith("/api/health"):
            return cand
        return cand.rstrip("/") + "/api/health"

    app_url = (os.environ.get("APP_URL") or "").strip().rstrip("/")
    if app_url:
        parsed_app = urlparse(app_url)
        host = (parsed_app.hostname or "").lower()
        if parsed_app.scheme in ("http", "https") and host not in ("", "localhost", "127.0.0.1", "::1"):
            return f"{app_url}/api/health"

    parsed_base = urlparse(base_url)
    host = parsed_base.hostname or ""
    if host.startswith("captain.") and app_name:
        app_host = f"{app_name}." + host[len("captain."):]
        port_part = f":{parsed_base.port}" if parsed_base.port else ""
        return f"{parsed_base.scheme}://{app_host}{port_part}/api/health"
    return ""


def _parse_caprover_json(resp: Any, secrets: Sequence[str]) -> Dict[str, Any]:
    if resp.status_code in (301, 302, 303, 307, 308):
        raise RuntimeError("CapRover HTTP redirect blocked (anti-SSRF)")
    if resp.status_code >= 400:
        raise RuntimeError(f"CapRover HTTP {resp.status_code}: {sanitize_text((resp.text or '')[:300], secrets)}")
    try:
        payload = resp.json()
    except Exception as exc:
        raise RuntimeError(f"CapRover returned invalid JSON: {sanitize_text(exc, secrets)}")
    if not isinstance(payload, dict):
        raise RuntimeError("CapRover returned non-object JSON payload")
    cap_status = payload.get("status")
    if cap_status is not None and cap_status not in (100, 101, 102):
        desc = sanitize_text(payload.get("description") or "CapRover API error", secrets)
        raise RuntimeError(f"CapRover API status {cap_status}: {desc[:300]}")
    return payload


def authenticate_caprover(
    base_url: str,
    app_token: str,
    password: str,
    timeout: int = 20,
) -> Tuple[Dict[str, str], List[str], str]:
    """Return (auth_headers, secrets_to_redact, auth_mode)."""
    tok = str(app_token or "").strip()
    if tok:
        return (
            {"x-namespace": "captain", "x-captain-app-token": tok},
            [tok],
            "app_token",
        )

    pwd = str(password or "").strip()
    if not pwd:
        raise RuntimeError("Missing CapRover credentials: set CAPROVER_APP_TOKEN or CAPROVER_PASSWORD")

    secrets = [pwd]
    resp = requests.request(
        "POST",
        f"{base_url}/api/v2/login",
        json={"password": pwd},
        headers={"x-namespace": "captain", "Content-Type": "application/json"},
        timeout=timeout,
        allow_redirects=False,
    )
    payload = _parse_caprover_json(resp, secrets)
    jwt = str(((payload.get("data") or {}).get("token")) or "").strip()
    if not jwt:
        raise RuntimeError("CapRover login succeeded without returning a token")
    secrets.append(jwt)
    return (
        {"x-namespace": "captain", "x-captain-auth": jwt},
        secrets,
        "password",
    )


def upload_tar_to_caprover(
    base_url: str,
    app_name: str,
    tar_bytes: bytes,
    auth_headers: Dict[str, str],
    secrets: Sequence[str],
    timeout: int = 120,
) -> Dict[str, Any]:
    """Upload the whitelisted tar archive to CapRover detached deploy endpoint."""
    url = f"{base_url}/api/v2/user/apps/appData/{app_name}?detached=1"
    resp = requests.request(
        "POST",
        url,
        files={"sourceFile": ("deploy.tar", io.BytesIO(tar_bytes), "application/x-tar")},
        headers=dict(auth_headers),
        timeout=timeout,
        allow_redirects=False,
    )
    return _parse_caprover_json(resp, secrets)


def _extract_build_log_lines(data_obj: Dict[str, Any]) -> List[str]:
    logs = data_obj.get("logs")
    if isinstance(logs, dict):
        raw_lines = logs.get("lines") or []
    elif isinstance(logs, list):
        raw_lines = logs
    else:
        raw_lines = []
    out: List[str] = []
    for item in raw_lines:
        if item is not None:
            out.append(str(item))
    return out


def _is_app_token_poll_unauth_error(exc: Exception) -> bool:
    msg = str(exc or "").lower()
    markers = (
        "http 401",
        "http 403",
        "status 1105",
        "status 1106",
        "status 1107",
        "auth token",
        "not authorized",
        "unauthorized",
        "forbidden",
    )
    return any(tok in msg for tok in markers)


def poll_build_logs(
    base_url: str,
    app_name: str,
    auth_headers: Dict[str, str],
    secrets: Sequence[str],
    *,
    poll_interval: float = 3.0,
    max_wait_seconds: float = 600.0,
    timeout: int = 20,
    allow_unauth_fallback: bool = False,
    log_cb: Callable[[str], None] = print,
) -> Dict[str, Any]:
    """Poll CapRover appData build logs until build finishes or fails."""
    url = f"{base_url}/api/v2/user/apps/appData/{app_name}"
    deadline = time.monotonic() + max(1.0, float(max_wait_seconds))
    emitted_count = 0
    all_lines: List[str] = []

    while True:
        try:
            resp = requests.request(
                "GET",
                url,
                headers=dict(auth_headers),
                timeout=timeout,
                allow_redirects=False,
            )
            payload = _parse_caprover_json(resp, secrets)
        except RuntimeError as exc:
            if allow_unauth_fallback and _is_app_token_poll_unauth_error(exc):
                log_cb(
                    "[build] GET /appData is not authorized for app_token; "
                    "continuing with /api/health and rollout checks."
                )
                return {
                    "ok": True,
                    "lines": all_lines,
                    "isBuildFailed": False,
                    "logs_unavailable": True,
                }
            raise
        data_obj = payload.get("data") or {}
        if not isinstance(data_obj, dict):
            data_obj = {}
        lines = _extract_build_log_lines(data_obj)
        if len(lines) > emitted_count:
            for line in lines[emitted_count:]:
                clean_line = sanitize_text(line, secrets)
                all_lines.append(clean_line)
                log_cb(f"[build] {clean_line}")
            emitted_count = len(lines)

        is_building = bool(data_obj.get("isAppBuilding"))
        is_failed = bool(data_obj.get("isBuildFailed"))
        if not is_building:
            if is_failed:
                raise RuntimeError(f"CapRover build failed for app '{app_name}'")
            return {"ok": True, "lines": all_lines, "isBuildFailed": False}

        if time.monotonic() >= deadline:
            raise RuntimeError(f"CapRover build timed out after {max_wait_seconds:.0f}s for '{app_name}'")
        if poll_interval > 0:
            time.sleep(poll_interval)


def probe_health(
    health_url: str,
    secrets: Sequence[str],
    *,
    retries: int = 6,
    retry_interval: float = 5.0,
    timeout: int = 15,
) -> Dict[str, Any]:
    """Verify the deployed app responds HTTP 200 on /api/health."""
    validated_url = validate_target_url(health_url, label="health URL")
    attempts = max(1, int(retries))
    last_err = ""
    for idx in range(attempts):
        try:
            resp = requests.request(
                "GET",
                validated_url,
                timeout=timeout,
                allow_redirects=False,
            )
            if resp.status_code == 200:
                body_preview = sanitize_text((resp.text or "")[:300], secrets)
                return {
                    "ok": True,
                    "url": validated_url,
                    "status_code": 200,
                    "body": body_preview,
                }
            last_err = f"HTTP {resp.status_code}: {sanitize_text((resp.text or '')[:200], secrets)}"
        except Exception as exc:
            last_err = sanitize_text(exc, secrets)
        if idx < attempts - 1 and retry_interval > 0:
            time.sleep(retry_interval)
    raise RuntimeError(f"Health probe failed for {validated_url}: {last_err}")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Secret-safe native CapRover deployer for Domain Portfolio CRM."
    )
    parser.add_argument(
        "--app",
        default="",
        help="Target CapRover app name (defaults to CAPROVER_APP_NAME or CAPROVER_DEPLOY_APP).",
    )
    parser.add_argument(
        "--url",
        default="",
        help="CapRover Captain base URL (defaults to CAPROVER_URL).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build and audit the whitelisted tar archive without network calls.",
    )
    parser.add_argument(
        "--skip-tests",
        action="store_true",
        help="Skip the local python -m compileall gate before packaging.",
    )
    parser.add_argument(
        "--health-url",
        default="",
        help="Explicit /api/health URL to probe after deployment.",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=3.0,
        help="Seconds between build log polls (default: 3.0).",
    )
    parser.add_argument(
        "--max-wait",
        type=float,
        default=600.0,
        help="Maximum seconds to wait for CapRover build completion (default: 600).",
    )
    parser.add_argument(
        "--health-retries",
        type=int,
        default=6,
        help="Maximum health probe attempts after build completion (default: 6).",
    )
    parser.add_argument(
        "--health-interval",
        type=float,
        default=5.0,
        help="Seconds between health probe retries (default: 5.0).",
    )
    parser.add_argument(
        "--root",
        default=str(REPO_ROOT),
        help=argparse.SUPPRESS,
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    root_dir = Path(args.root).resolve()

    app_name = (
        str(args.app or "").strip()
        or (os.environ.get("CAPROVER_DEPLOY_APP") or "").strip()
        or (os.environ.get("CAPROVER_APP_NAME") or "").strip()
        or "dashboard-crm-domains"
    )
    if not _APP_NAME_RE.match(app_name):
        print(f"ERROR: Invalid CapRover app name: {app_name!r}", file=sys.stderr)
        return 1

    secrets: List[str] = [
        v for v in (
            os.environ.get("CAPROVER_APP_TOKEN", "").strip(),
            os.environ.get("CAPROVER_PASSWORD", "").strip(),
        )
        if v
    ]

    try:
        if not args.skip_tests:
            print("[gate] Running python -X utf8 -m compileall -q ...")
            run_compileall_gate(root_dir)
            print("[gate] compileall passed.")
        else:
            print("[gate] compileall skipped (--skip-tests).")

        tar_bytes, members = build_deploy_tar(root_dir)
        print(f"[pack] Built whitelisted tar for '{app_name}': {len(members)} files, {len(tar_bytes)} bytes")

        if args.dry_run:
            for item in members:
                print(f"  + {item}")
            print("[audit] PASSED (0 secrets, 0 DB files, 0 forbidden paths; dry-run stopped before network)")
            return 0

        load_env_silently(root_dir)
        for v in (
            os.environ.get("CAPROVER_APP_TOKEN", "").strip(),
            os.environ.get("CAPROVER_PASSWORD", "").strip(),
        ):
            if v and v not in secrets:
                secrets.append(v)
        if not str(args.app or "").strip():
            app_name = (
                (os.environ.get("CAPROVER_DEPLOY_APP") or "").strip()
                or (os.environ.get("CAPROVER_APP_NAME") or "").strip()
                or "dashboard-crm-domains"
            )
            if not _APP_NAME_RE.match(app_name):
                print(f"ERROR: Invalid CapRover app name: {app_name!r}", file=sys.stderr)
                return 1

        raw_url = str(args.url or "").strip() or (os.environ.get("CAPROVER_URL") or "").strip()
        base_url = validate_target_url(raw_url, label="CAPROVER_URL")
        app_token = (os.environ.get("CAPROVER_APP_TOKEN") or "").strip()
        password = (os.environ.get("CAPROVER_PASSWORD") or "").strip()

        auth_headers, auth_secrets, auth_mode = authenticate_caprover(base_url, app_token, password)
        for s in auth_secrets:
            if s not in secrets:
                secrets.append(s)
        print(f"[auth] Authenticated to {base_url} via {auth_mode} (credentials redacted)")

        print(f"[upload] Uploading tar to /api/v2/user/apps/appData/{app_name}?detached=1 ...")
        upload_tar_to_caprover(base_url, app_name, tar_bytes, auth_headers, secrets)

        print(f"[build] Polling build logs for '{app_name}' ...")
        poll_res = poll_build_logs(
            base_url,
            app_name,
            auth_headers,
            secrets,
            poll_interval=args.poll_interval,
            max_wait_seconds=args.max_wait,
            allow_unauth_fallback=(auth_mode == "app_token"),
        )
        if poll_res.get("logs_unavailable"):
            print(f"[build] Build triggered for '{app_name}' (build logs unavailable via app_token).")
        else:
            print(f"[build] Build succeeded for '{app_name}'.")

        health_url = derive_health_url(base_url, app_name, explicit_health_url=args.health_url)
        if health_url:
            print(f"[health] Probing {health_url} ...")
            hres = probe_health(
                health_url,
                secrets,
                retries=args.health_retries,
                retry_interval=args.health_interval,
            )
            print(f"[health] OK ({hres['status_code']}) {hres['url']}")
        else:
            print("[health] Skipped (no --health-url, CAPROVER_HEALTH_URL, or public APP_URL set).")
        return 0
    except Exception as exc:
        print(f"ERROR: {sanitize_text(exc, secrets)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
