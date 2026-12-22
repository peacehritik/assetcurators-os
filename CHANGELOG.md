# Changelog

All notable changes to AssetCurators OS are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] - 2026-12-22

### Added

- **CapRover v2 Auto-SSL & deployer**: native CapRover v2 connector,
  Settings card with SSL/auto-heal feedback, and
  `scripts/deploy_caprover.py` tar-based deployment CLI (with
  `--dry-run` support).
- **6-registrar default NS reset & parking-NS auto-heal**: consistent
  default nameserver reset across Spaceship, GoDaddy, Namecheap,
  Dynadot, Porkbun and Unstoppable Domains, plus automatic parking-NS
  cleanup and transient DNS retry.
- **2026 Sovereign Lander & 2-column Storefront**: conversion redesign
  displaying all active domains in a clean 2-column table (without
  public Price column), X/LinkedIn social header pills (replacing the
  "All domains" link), anti-autofill search guard, and Buy now / Make
  an Offer flows only (LTO removed from public landers; `min_offer`
  hidden publicly).
- **Direct secure Logo & Favicon upload**: upload custom white-label
  branding assets directly in Settings with validation and header logo
  sizing fixes.
- **Diagnostic Engine V2**: dual-protocol HTTPS+HTTP lander diagnostic
  engine with CapRover/PurelyMail conflict detection, Spaceship For Sale
  Page diagnostic, NS takeover preflight warnings and UI card.
- **Optional Cloudflare `ns_locked` user choice**: opt-in toggle to
  lock or unlock nameservers on Cloudflare-managed domains with safe
  defaults and `HIGH_RISK_ACTIONS` confirmation guards in the AI
  assistant.
- **WinO v2.1 news pipeline**: hardened news ingestion eliminating bare
  `.com` false positives, Combiner-style UX table, automatic domain
  availability checks, and click-only Jev / DNRater triggers.

### Changed

- **2026 marketplace commissions & native API fixes**: synced 2026
  commission labels, drift alerts and real sale commission tracking;
  Atom `standard` listing default (0 AI credits) with HTTP 200 phantom
  sync read-back guard, ghost purge and 30-day notice; Dynadot API3
  native `set_for_sale`/`disable_for_sale` (`domains` +
  `minimum_offer` + `category=other`), real `NameServerSettings`
  parser, empty-zone guard and DNS limit deduplication/auto-heal.
- **Lander-first unlist flow**: Afternic unlist follows lander-first
  safety order with no premature DNS database writes, plus persistent
  Unstoppable Domains TXT warnings.

### Security

- Secret query masking in logs and runtime terminal stream.
- 5-minute sale polling hardening and Atom Premium NS lock protection.
- No automatic retry on mutating GET requests.
- Redacted private IP fixtures in tests and placeholder CapRover URL in
  `.env.example`.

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
