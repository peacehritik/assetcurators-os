# Security - AssetCurators OS

## Reporting a vulnerability

Please do NOT open a public issue for a security vulnerability. Public
issues are permanent, indexed and visible to everyone.

Report vulnerabilities privately by e-mail to:

    hafid@AssetCurators.com

Include in your report:

- the affected version,
- a minimal reproduction or proof of concept,
- the impact you observed.

We aim to acknowledge every report within 72 hours and to ship a fix in a
patch release. Please do not publish the details of a vulnerability that
has not been fixed yet.

## Supported versions

| Version | Supported |
| ------- | --------- |
| 1.1.x   | Yes       |
| 1.0.x   | Yes       |
| < 1.0   | No        |

Only the latest 1.1.x (and 1.0.x security-only) patch release receives security fixes.

## Security architecture

AssetCurators OS is a single-process, self-hosted Flask application
backed by one SQLite database in WAL mode. The security model:

- **Secrets at rest (`enc:v3:`)**: every stored secret is encrypted with
  a 256-bit key derived by HKDF-SHA256 and authenticated with AAD bound
  to the record context. Legacy `enc:v1:` values are rejected on read and
  must be re-saved to be upgraded to `enc:v3:`.
- **Anti-SSRF, fail-closed**: outbound probes (lander preview, domain
  checks) resolve the target first and refuse infrastructure ranges
  (link-local, CGNAT, cloud metadata endpoints) before any connection is
  attempted. When in doubt, the request is blocked.
- **Constant-time CSRF**: session and CSRF tokens are compared in
  constant time to prevent timing side channels; tokens are rotated on
  privilege changes.
- **SQLite WAL atomic rate-limit and lockout**: per-IP request rate
  limits and login failure counters live in a shared `rate_limit_state`
  table, so all gunicorn workers see the same state. Fixed 1000
  requests / 300 s window, 15 minute lockout after 5 failed logins.
- **High-risk actions**: the 13 `HIGH_RISK_ACTIONS` (deletes, bulk
  operations, transfers, DNS changes) can only be executed from an
  explicit confirmation card rendered inside the AI assistant
  conversation. Approving a high-risk action through free text is
  rejected.
- **Two-step database restore with a write fence**: restores stage the
  uploaded file, quiesce writers through a cross-process fence
  (`restore_fence` / `restore_epoch`), verify the epoch before and after
  the swap, and keep a durable journal outside the database. A crashed
  restore blocks all mutations (HTTP 409, `restore_incomplete`) until an
  operator reconciles it.
- **Parameterized SQL only**: every query uses `?` placeholders through
  the sqlite3 driver; no raw string-built SQL anywhere.
- **Double input validation**: allowlist-based validation on every
  user-facing input, on the frontend for UX and again on the backend for
  security.
- **Least-privilege CI**: the GitHub Actions workflow runs with
  `permissions: contents: read` only and needs no secret at all.

## Contact

- Security reports: hafid@AssetCurators.com (private, never public)
- Licensing and general contact: see `CITATION.cff` and `LICENSE`
