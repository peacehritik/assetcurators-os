# Changelog

All notable changes to AssetCurators OS are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-12-03

### Added

- **Multi-registrar domain portfolio**: 6 registrars supported (Spaceship,
  GoDaddy, Namecheap, Dynadot, Porkbun, Unstoppable Domains) with live DNS,
  renewals, expiry alerts and a validated price matrix
  (min offer <= floor <= target <= buy now).
- **6 marketplaces**: Afternic, Sedo, Atom, Dynadot, Spaceship SellerHub
  and Unstoppable Domains, each with a read-only sync mirror, sales
  detection and deduplication.
- **5-phase Sales Lander engine**: NS landers, redirects, catch-all
  control and offer capture, plus a **Sovereign VPS Redirect Engine**
  container that serves 301/302 traffic on your own infrastructure with
  trust-proxy control.
- **Dual Mail**: built-in PurelyMail (IMAP/SMTP) webmail with local sent
  history, SPF/DKIM/DMARC checks, catch-all management and fail-closed
  SMTP/IMAP guards in test mode.
- **AI Operations Agent**: a 91-tool conversational assistant with
  persisted multi-turn conversations, persisted tool telemetry, explicit
  confirmation cards for the 13 high-risk actions, and a fail-closed
  untrusted-e-mail policy for inbound content.
- **Valuation stack**: DNRater BIN estimates, TypeSafe Jev portfolio and
  acquisition evaluations, and WinO domain-news research.
- **Interactive Architecture and Flows studio**: an in-app map of the
  system, its data flows and its safety boundaries.
- **Financial journal**: expenses, per-year renewal history, sales P&L
  with ROI, price history and a 12-month installment (LTO) manager.
- **Watchlist and archive**: target-domain monitoring with budget alerts,
  and a restorable archive of deleted or dropped domains with full
  snapshots and post-expiration lifecycle.
- **Two-step database restore**: staged restore with a cross-process
  write fence, durable journal, restore-history audit and reconciliation
  workflow.
- **Docker Compose demo**: one command generates a 100% fictional demo
  database (`scripts/seed_demo.py`) and a second command starts the
  2-container demo stack (CRM + lander engine); CapRover/VPS production
  deployment covered by the single-container Dockerfile flow.
- **530+ deterministic tests**: a full regression battery runnable in a
  few minutes with zero external calls and an isolated data directory.

### Security

- HKDF-SHA256 + AAD secret encryption (`enc:v3:`), legacy `enc:v1:`
  rejected on read.
- Fail-closed anti-SSRF with pre-resolution and infrastructure-range
  blocking.
- Constant-time CSRF comparison and token rotation on privilege changes.
- Shared SQLite WAL rate-limit (1000 req / 300 s) and login lockout
  (5 fails / 15 min) consistent across all workers.
- Parameterized SQL (`?`) only, double input validation, read-only CI.
