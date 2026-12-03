"""
Database Restore service (BATCH-DB-RESTORE, 2026-11-27).

Secure two-stage replacement of portfolio.db from an uploaded SQLite file:

  Stage 1  validate + stage   (POST /api/settings/restore-db)
  Stage 2  confirm + execute  (POST /api/settings/restore-db/confirm)

Design constraints (see PROGRESS.md "Phase 1 - Restore architecture"):
  * The live DB is NEVER overwritten blindly: the caller (app.py) performs a
    controlled quiesce (maintenance mode, scheduler pause, job drain, write
    barrier, WAL checkpoint) BEFORE the atomic os.replace, and a VALIDATED
    Online-Backup snapshot of the current production DB is created first.
  * No SQL is executed from the uploaded file: only PRAGMAs and reads of
    sqlite_master / application tables in READ-ONLY mode. No triggers fire.
  * Staged files live in a private directory (outside any public/static path)
    under a cryptographically random token; the original filename is used for
    display only.
  * Secrets (config_store enc:v2 vault): compatibility with the TARGET key is
    verified before the swap. Re-encryption of the staged blobs is only
    possible when the source key travels inside the staged DB itself
    (app_settings.secret_key, the development-mode key). A restore that would
    leave the vault undecryptable is REJECTED, never executed.
  * Every restore leaves evidence in TWO places: the db_restore_history table
    (inside the restored DB) and an external JSONL file (survives future
    restores of the database).

Pure functions take explicit paths so the test suite runs on temporary
directories only - this module NEVER touches the production portfolio.db by
itself.
"""

import hashlib
import json
import os
import re
import sqlite3
import threading
import time

from services import config_store

SQLITE_MAGIC = b"SQLite format 3\x00"
SUPPORTED_EXTENSIONS = ('.db', '.sqlite', '.sqlite3')
# Tables that MUST exist in an upload to be a valid portfolio database.
# Everything else is tolerated: _ensure_schema() (idempotent CREATE TABLE IF
# NOT EXISTS) fills any gap left by an older schema after the swap.
REQUIRED_TABLES = ('domains', 'app_settings', 'marketplace_listings')
# Key columns that must exist in the required tables. dns_provider and
# current_nameservers are part of the base domains DDL and are referenced by
# _ensure_schema() data migrations WITHOUT an ALTER guard - an upload missing
# them is not a valid CRM database and must be rejected at stage 1.
REQUIRED_COLUMNS = {
    'domains': ('domain_name', 'status', 'dns_provider', 'current_nameservers'),
    'app_settings': ('key', 'value'),
    'marketplace_listings': ('domain_id',),
}
TOKEN_TTL_SECONDS = 1800  # 30 minutes, single-use
STAGING_DIRNAME = '.restore_staging'
BACKUP_DIRNAME = 'db_backups'
HISTORY_JSONL_NAME = 'db_restore_history.jsonl'
HISTORY_TABLE = 'db_restore_history'
BACKUP_FILENAME_RE = re.compile(r'^[A-Za-z0-9_\-]{1,120}\.db$')

HISTORY_COLUMNS = (
    ('id', 'INTEGER PRIMARY KEY AUTOINCREMENT'),
    ('op_id', 'TEXT NOT NULL UNIQUE'),
    ('created_at', 'TEXT NOT NULL'),
    ('operator', 'TEXT'),
    ('source_filename', 'TEXT'),
    ('source_size', 'INTEGER'),
    ('source_sha256', 'TEXT'),
    ('before_table_count', 'INTEGER'),
    ('before_domain_count', 'INTEGER'),
    ('after_table_count', 'INTEGER'),
    ('after_domain_count', 'INTEGER'),
    ('reencrypted', 'INTEGER NOT NULL DEFAULT 0'),
    ('backup_path', 'TEXT'),
    ('backup_size', 'INTEGER'),
    ('backup_sha256', 'TEXT'),
    ('result', 'TEXT NOT NULL'),
    ('error_detail', 'TEXT'),
)


class RestoreError(Exception):
    """Restore failure with a machine-readable code (route maps it to HTTP)."""

    def __init__(self, code, message, status=400, extra=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra or {}


# === LOW-LEVEL HELPERS ===

def sha256_file(path):
    """Chunked SHA-256 of a file (never loads it fully in memory)."""
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _ro_connect(path):
    """Read-only connection to an existing file (URI mode: a missing file
    raises immediately instead of creating an empty database). Extension
    loading is explicitly DISABLED: validation of an untrusted file must
    never be able to dlopen anything shipped inside it."""
    if not os.path.isfile(path):
        raise RestoreError('file_missing', 'The uploaded file could not be found.', 409)
    conn = sqlite3.connect('file:%s?mode=ro' % os.path.abspath(path), uri=True, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.enable_load_extension(False)
    except (AttributeError, sqlite3.Error):
        pass  # loading is disabled by default anyway
    return conn


def table_names(conn):
    """Application table names (internal sqlite_% tables excluded)."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def column_names(conn, table):
    return [r[1] for r in conn.execute("PRAGMA table_info(%s)" % table).fetchall()]


def _count(conn, table, where=''):
    try:
        return conn.execute("SELECT COUNT(*) FROM %s%s" % (table, where)).fetchone()[0]
    except sqlite3.Error:
        return 0


# === STAGE 1: VALIDATION ===

def validate_sqlite_file(path):
    """Full validation of an uploaded/staged SQLite file (read-only).

    Returns a dict with integrity, FK violations, table inventory and
    preview statistics. Raises RestoreError on any hard failure (bad magic
    header, corrupt file, integrity != ok, FK violations, missing required
    tables or columns, unreadable database).
    """
    with open(path, 'rb') as f:
        header = f.read(20)
    if len(header) < 16 or header[:16] != SQLITE_MAGIC:
        raise RestoreError(
            'invalid_header',
            'This file is not a valid SQLite database (bad header).', 400)
    # HARDENING: file format write/read version must be standard (1,1) or
    # WAL (2,2) - unknown engine variants are rejected.
    check_header_versions(path)

    try:
        conn = _ro_connect(path)
    except sqlite3.Error:
        raise RestoreError(
            'corrupt_database',
            'The uploaded database is unreadable or damaged.', 400)
    try:
        try:
            integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
            integrity = integrity_rows[0][0] if integrity_rows else 'unknown'
            if integrity != 'ok':
                detail = ' '.join(str(r[0]) for r in integrity_rows[:3])[:300]
                raise RestoreError(
                    'corrupt_database',
                    'The uploaded database failed the SQLite integrity check (%s). '
                    'Please create a fresh backup and try again.' % detail, 400)

            fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_violations:
                raise RestoreError(
                    'fk_violations',
                    'The uploaded database contains %d foreign-key violation(s). '
                    'A consistent backup is required.' % len(fk_violations), 400)

            tables = table_names(conn)
            missing = [t for t in REQUIRED_TABLES if t not in tables]
            if missing:
                raise RestoreError(
                    'missing_tables',
                    'The uploaded file is not a Domain Portfolio CRM database: '
                    'required table(s) missing: %s.' % ', '.join(missing), 400)
            missing_cols = []
            for table, cols in REQUIRED_COLUMNS.items():
                have = set(column_names(conn, table))
                missing_cols.extend(c for c in cols if c not in have)
            if missing_cols:
                raise RestoreError(
                    'missing_columns',
                    'Required column(s) missing: %s.' % ', '.join(missing_cols), 400)

            # HARDENING (TASK 2): the uploaded file is UNTRUSTED. Every schema
            # object (tables, indexes, views, triggers, virtual tables, extra
            # columns) must belong to the approved application schema -
            # otherwise a future CRM write could execute SQL that came from
            # the uploaded file. Raises RestoreError('schema_untrusted').
            schema_trust = validate_schema_trust(conn)

            triggers = _count_named(conn, 'trigger')
            domains_total = _count(conn, 'domains')
            domains_active = _count(conn, 'domains', " WHERE status = 'Actif'")
            listings = _count(conn, 'marketplace_listings')
            preview = {
                'table_count': len(tables),
                'tables': tables,
                'triggers': triggers,
                'domains_total': domains_total,
                'domains_active': domains_active,
                'marketplace_listings': listings,
                'watchlist': _count(conn, 'domain_watchlist'),
                'offers': _count(conn, 'offers'),
                'renewal_costs': _count(conn, 'renewal_costs'),
                'expenses': _count(conn, 'expenses'),
                'sent_emails': _count(conn, 'sent_emails'),
            }
            return {
                'integrity': 'ok',
                'fk_violations': 0,
                'tables': tables,
                'schema_trust': schema_trust,
                'preview': preview,
            }
        except sqlite3.Error as e:
            # A truncated / damaged image can make even the PRAGMAs raise
            # (e.g. "database disk image is malformed"): always answer with a
            # clean RestoreError, never a raw SQLite exception.
            raise RestoreError(
                'corrupt_database',
                'The uploaded database is unreadable or damaged (%s). '
                'Please create a fresh backup and try again.' % type(e).__name__, 400)
    finally:
        conn.close()


def _count_named(conn, type_):
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = ?", (type_,)
        ).fetchone()[0]
    except sqlite3.Error:
        return 0


# === SECRET ENCRYPTION COMPATIBILITY (PHASE 4) ===

def _iter_encrypted_fields(conn):
    """Yield (locator, blob, aad) for every encrypted secret stored in a DB:
    app_settings cfg:* enc:* values (enc:v2:/enc:v3:) + wino_custom_news.api_key_enc.
    locator is a display name ONLY (never a secret value); aad is the
    context the blob was written under ('cfg:<KEY>' or 'wino_custom_news')
    and must be passed to _decrypt_secret/_encrypt_secret (SEC-F2)."""
    try:
        for r in conn.execute(
                "SELECT key, value FROM app_settings "
                "WHERE key LIKE 'cfg:%' AND value LIKE 'enc:%'"):
            yield ('app_settings:' + r[0], r[1], r[0])
    except sqlite3.Error:
        pass
    if 'wino_custom_news' in table_names(conn):
        try:
            for r in conn.execute(
                    "SELECT id, api_key_enc FROM wino_custom_news "
                    "WHERE api_key_enc IS NOT NULL AND api_key_enc != ''"):
                yield ('wino_custom_news#%s' % r[0], r[1], 'wino_custom_news')
        except sqlite3.Error:
            pass


def check_secret_compatibility(staged_path, target_secret_key):
    """Verify that the TARGET server can decrypt the uploaded vault.

    target_secret_key: the key the destination will use (env SECRET_KEY in
    production, app_settings.secret_key in development) or None when the
    destination has no key yet (it will adopt the one inside the DB).

    Returns {compatible, total, incompatible_fields, source_key_in_db,
    reencrypt_possible}. Never returns or logs secret VALUES.
    """
    conn = _ro_connect(staged_path)
    try:
        fields = list(_iter_encrypted_fields(conn))
        source_key = None
        try:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = 'secret_key'"
            ).fetchone()
            if row and row[0]:
                source_key = str(row[0]).strip()
        except sqlite3.Error:
            pass
    finally:
        conn.close()

    if target_secret_key is None:
        if fields and not source_key:
            # Destination has no key yet AND the file carries no key of its
            # own: after the swap the app would generate a FRESH key, leaving
            # the uploaded encrypted secrets undecryptable. That is a
            # silently broken vault -> reject, never execute.
            return {
                'compatible': False, 'total': len(fields),
                'incompatible_fields': [loc for loc, _, _ in fields],
                'source_key_in_db': False, 'reencrypt_possible': False,
                'note': 'the uploaded file contains encrypted credentials but '
                        'no secret key, and this server has no key either: '
                        'restoring it would make the credentials permanently '
                        'undecryptable',
            }
        # Destination has no key yet: it will adopt app_settings.secret_key
        # from the restored DB (development mode) - compatible by
        # construction (or the file simply carries no secrets at all).
        return {
            'compatible': True, 'total': len(fields), 'incompatible_fields': [],
            'source_key_in_db': bool(source_key), 'reencrypt_possible': False,
            'note': 'destination has no secret key yet and will adopt the one stored in the database',
        }

    target_mk = config_store._derive_master_key(target_secret_key)
    incompatible = []
    for locator, blob, aad in fields:
        if config_store._decrypt_secret(blob, target_mk, aad=aad) is None:
            incompatible.append(locator)

    reencrypt_possible = False
    if incompatible and source_key:
        # Strict check: EVERY encrypted field must decrypt with the source
        # key, otherwise a partial re-encryption would corrupt the vault.
        source_mk = config_store._derive_master_key(source_key)
        reencrypt_possible = all(
            config_store._decrypt_secret(blob, source_mk, aad=aad) is not None
            for _, blob, aad in fields)
    return {
        'compatible': not incompatible,
        'total': len(fields),
        'incompatible_fields': incompatible,
        'source_key_in_db': bool(source_key),
        'reencrypt_possible': bool(reencrypt_possible),
    }


def reencrypt_staged_secrets(staged_path, source_secret_key, target_secret_key):
    """Re-encrypt every encrypted field of the STAGED file from the source
    key to the target key, in place. Only call after check_secret_compatibility
    reported reencrypt_possible=True. Returns {reencrypted, failed_fields}.
    The plaintext is only held in memory, briefly, and is never logged.
    Supports the enc:v2: and enc:v3: formats on read (dual-read) and always
    re-writes enc:v3: with the field's own AAD (cfg:<KEY> / wino_custom_news)."""
    source_mk = config_store._derive_master_key(source_secret_key)
    target_mk = config_store._derive_master_key(target_secret_key)
    conn = sqlite3.connect(staged_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    reencrypted = 0
    failed = []
    try:
        rows = conn.execute(
            "SELECT key, value FROM app_settings "
            "WHERE key LIKE 'cfg:%' AND value LIKE 'enc:%'").fetchall()
        for r in rows:
            plain = config_store._decrypt_secret(r[1], source_mk, aad=r[0])
            if plain is None:
                failed.append('app_settings:' + r[0])
                continue
            conn.execute(
                "UPDATE app_settings SET value = ? WHERE key = ?",
                (config_store._encrypt_secret(plain, target_mk, aad=r[0]), r[0]))
            reencrypted += 1
        if 'wino_custom_news' in table_names(conn):
            for r in conn.execute(
                    "SELECT id, api_key_enc FROM wino_custom_news "
                    "WHERE api_key_enc IS NOT NULL AND api_key_enc != ''"):
                plain = config_store._decrypt_secret(r[1], source_mk,
                                                     aad='wino_custom_news')
                if plain is None:
                    failed.append('wino_custom_news#%s' % r[0])
                    continue
                conn.execute(
                    "UPDATE wino_custom_news SET api_key_enc = ? WHERE id = ?",
                    (config_store._encrypt_secret(plain, target_mk,
                                                  aad='wino_custom_news'), r[0]))
                reencrypted += 1
        conn.commit()
    finally:
        conn.close()
    return {'reencrypted': reencrypted, 'failed_fields': failed}


# === BACKUP / SWAP / ROLLBACK ===

def create_online_backup(src_db, dst_db):
    """WAL-safe snapshot via the SQLite Online Backup API (the same mechanism
    the existing /api/settings/backup-db endpoint uses). dst must not exist
    (unique names are the caller's responsibility)."""
    src = sqlite3.connect('file:%s?mode=ro' % os.path.abspath(src_db),
                          uri=True, timeout=30.0)
    dst = sqlite3.connect(dst_db, timeout=30.0)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()


def validate_backup_file(backup_path):
    """Independent verification of a pre-restore backup: integrity + FK +
    sha256 + table inventory. Returns {ok, integrity, fk_violations, sha256,
    table_count} or raises RestoreError."""
    result = validate_sqlite_file(backup_path)
    return {
        'ok': True,
        'integrity': result['integrity'],
        'fk_violations': result['fk_violations'],
        'sha256': sha256_file(backup_path),
        'table_count': result['preview']['table_count'],
    }


def _atomic_replace_with_retry(src, dst, attempts=10, delay_s=0.5):
    """os.replace with a short retry loop. On Windows the replace can fail
    with a transient sharing violation while an EXTERNAL process (the
    redirect engine, an antivirus scan, an editor) still holds a read handle
    on the destination path; such handles are released within milliseconds.
    In-process application connections are proven closed by the quiesce
    protocol BEFORE this is called - a PERSISTENT refusal here means a
    non-application holder, and the restore must abort (fail loud)."""
    last_err = None
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as e:
            last_err = e
            if i + 1 < attempts:
                time.sleep(delay_s)
    raise RestoreError(
        'swap_blocked',
        'The database file could not be replaced: it is locked by another '
        'process (close any external tool that has portfolio.db open, then '
        'retry). The restore was NOT performed.', 409,
        extra={'os_error': type(last_err).__name__})


def swap_database(staged_path, db_path):
    """ATOMIC replacement of the live database file by the staged file.

    Correct only AFTER the caller performed the quiesce protocol (maintenance
    gate, scheduler pause, cron drain, job drain, request drain, connection
    registry check, fence+epoch write barrier, WAL checkpoint) and AFTER a
    validated backup exists. Both files MUST be on the same volume (the
    staging dir lives next to the database).

    The stale -wal/-shm of the OLD database are removed best-effort: SQLite
    refuses to replay a WAL whose salt does not match the new file header, so
    leaving them behind is harmless - but a clean state is preferable. On
    Windows the removal fails (and is ignored) while an old connection still
    holds the file open.
    """
    if not os.path.isfile(staged_path):
        raise RestoreError('staged_missing', 'The staged database is gone.', 409)
    _atomic_replace_with_retry(staged_path, db_path)
    for suffix in ('-wal', '-shm'):
        try:
            os.remove(db_path + suffix)
        except OSError:
            pass  # harmless (salt mismatch) or still open - never fatal


def rollback_from_backup(db_path, backup_path):
    """Swap the validated pre-restore backup back into place (used when the
    post-swap validation fails). The backup file is consumed (renamed away)."""
    _atomic_replace_with_retry(backup_path, db_path)
    for suffix in ('-wal', '-shm'):
        try:
            os.remove(db_path + suffix)
        except OSError:
            pass


def validate_restored_db(db_path):
    """Post-swap validation on the NEW database file. Returns the preview
    stats or raises RestoreError."""
    return validate_sqlite_file(db_path)


# === RESTORE HISTORY (PHASE 10) ===

def ensure_history_table(conn):
    """Idempotent creation of the db_restore_history table (the restored DB
    may predate it). conn must be a writable connection."""
    cols = ',\n    '.join('%s %s' % (name, decl) for name, decl in HISTORY_COLUMNS)
    conn.execute("CREATE TABLE IF NOT EXISTS %s (\n    %s\n)" % (HISTORY_TABLE, cols))
    conn.commit()


def record_restore_history(db_path, entry):
    """Append one history entry: (1) table row inside the restored DB,
    (2) external JSONL line that SURVIVES future restores of the database.
    The entry must NEVER contain secrets."""
    conn = _writable_connect(db_path)
    try:
        ensure_history_table(conn)
        cols = [c[0] for c in HISTORY_COLUMNS if c[0] != 'id']
        vals = [entry.get(c) for c in cols]
        conn.execute(
            "INSERT OR REPLACE INTO %s (%s) VALUES (%s)" % (
                HISTORY_TABLE, ', '.join(cols), ', '.join('?' * len(cols))),
            vals)
        conn.commit()
    finally:
        conn.close()
    append_restore_history_jsonl(history_jsonl_path(os.path.dirname(db_path) or '.'), entry)


def history_jsonl_path(data_dir):
    return os.path.join(data_dir, HISTORY_JSONL_NAME)


def append_restore_history_jsonl(jsonl_path, entry):
    try:
        with open(jsonl_path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + '\n')
    except OSError:
        pass  # evidence line is best-effort; the DB row is primary


def _writable_connect(db_path):
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def list_restore_history(db_path, jsonl_path=None):
    """Merged restore history: rows of the current DB + JSONL entries that
    the current DB does not contain (dedup by op_id, JSONL wins on conflict).
    Oldest first."""
    if jsonl_path is None:
        jsonl_path = history_jsonl_path(os.path.dirname(db_path) or '.')
    by_id = {}
    conn = _ro_connect(db_path)
    try:
        cols = [c[0] for c in HISTORY_COLUMNS]
        for r in conn.execute(
                "SELECT %s FROM %s ORDER BY created_at" % (', '.join(cols), HISTORY_TABLE)):
            row = dict(zip(cols, r))
            by_id[row.get('op_id')] = row
    except sqlite3.Error:
        pass  # table absent (pre-P3 database)
    finally:
        conn.close()
    if os.path.isfile(jsonl_path):
        try:
            with open(jsonl_path, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and row.get('op_id'):
                        by_id[row['op_id']] = row
        except OSError:
            pass
    return sorted(by_id.values(), key=lambda r: r.get('created_at') or '')


# === STAGING DIR + FILENAME SAFETY ===

def staging_dir_for(data_dir):
    return os.path.join(data_dir, STAGING_DIRNAME)


def backup_dir_for(data_dir):
    return os.path.join(data_dir, BACKUP_DIRNAME)


def safe_backup_filename(name):
    """Strict whitelist for manual delete/download of server-side backups:
    no separators, no traversal, .db only. Returns the name or None."""
    if not name or not isinstance(name, str):
        return None
    return name if BACKUP_FILENAME_RE.match(name) else None


def unique_backup_path(backup_dir, prefix):
    """Unique destination in backup_dir (never overwrites an existing file)."""
    ts = time.strftime('%Y%m%d_%H%M%S', time.gmtime())
    candidate = os.path.join(backup_dir, '%s%s.db' % (prefix, ts))
    n = 1
    while os.path.exists(candidate):
        candidate = os.path.join(backup_dir, '%s%s_%d.db' % (prefix, ts, n))
        n += 1
    return candidate


# === DURABLE RESTORE JOURNAL (HARDENING TASK 4) ===
# The journal lives OUTSIDE the database being replaced. Success is NEVER
# claimed because os.replace() completed: RESTORE_COMPLETED is written only
# after post-swap validation, history persistence and state refresh. A crash
# at any point leaves a non-terminal journal that the boot check detects.

JOURNAL_NAME = 'restore_journal.json'
JOURNAL_AUDIT_NAME = 'restore_journal.jsonl'
JOURNAL_STATES = (
    'RESTORE_PREPARED', 'BACKUP_VERIFIED', 'MAINTENANCE_ENTERED',
    'SWAP_STARTED', 'DATABASE_SWAPPED', 'POST_RESTORE_VALIDATED',
    'RESTORE_COMPLETED', 'RESTORE_ROLLED_BACK', 'RESTORE_FAILED',
)
JOURNAL_TERMINAL = ('RESTORE_COMPLETED', 'RESTORE_ROLLED_BACK', 'RESTORE_FAILED')


def _utc_now_iso():
    import datetime as _dt
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


class RestoreJournal:
    """Durable, atomic state machine for one restore operation.

    Every transition rewrites restore_journal.json atomically (tmp file +
    flush + fsync + os.replace) and appends one audited line to
    restore_journal.jsonl (append + flush + fsync). The JSONL audit trail
    survives even if the single-state file is corrupted."""

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, JOURNAL_NAME)
        self.audit_path = os.path.join(data_dir, JOURNAL_AUDIT_NAME)

    # -- low-level atomic write ------------------------------------------------
    def _write_state(self, doc):
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(json.dumps(doc, ensure_ascii=False, sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        # Audited transition line (durable, append-only).
        line = json.dumps({'ts': doc.get('updated_at'), 'op_id': doc.get('op_id'),
                           'state': doc.get('state'), 'detail': doc.get('detail')},
                          ensure_ascii=False, sort_keys=True)
        with open(self.audit_path, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
            f.flush()
            os.fsync(f.fileno())

    # -- state machine ----------------------------------------------------------
    def begin(self, op_id, detail=None):
        self._write_state({'op_id': op_id, 'state': 'RESTORE_PREPARED',
                           'states': ['RESTORE_PREPARED'],
                           'updated_at': _utc_now_iso(), 'detail': detail})

    def mark(self, state, detail=None):
        if state not in JOURNAL_STATES:
            raise ValueError('unknown journal state: %s' % state)
        doc = self.load() or {'op_id': None, 'states': []}
        if state == 'RESTORE_PREPARED':
            doc['states'] = ['RESTORE_PREPARED']
        elif state not in doc.get('states', []):
            doc.setdefault('states', []).append(state)
        doc['state'] = state
        doc['updated_at'] = _utc_now_iso()
        if detail is not None:
            doc['detail'] = detail
        self._write_state(doc)

    def load(self):
        try:
            with open(self.path, 'r', encoding='utf-8') as f:
                doc = json.load(f)
            return doc if isinstance(doc, dict) and doc.get('op_id') else None
        except (OSError, ValueError):
            return None

    def is_incomplete(self):
        doc = self.load()
        return bool(doc) and doc.get('state') not in JOURNAL_TERMINAL


def journal_path(data_dir):
    return os.path.join(data_dir, JOURNAL_NAME)


# === CROSS-PROCESS WRITE FENCE (HARDENING TASK 1) ===
# The redirect engine is a SEPARATE process sharing portfolio.db. Its offer
# capture (the only write path) follows this protocol so that the restore can
# prove no cross-process write lands on the old file after the swap:
#
#   writer (engine): BEGIN IMMEDIATE -> read (restore_fence, restore_epoch)
#                    -> if fence active: ROLLBACK + refuse (503)
#                    -> INSERT ... -> UPDATE restore_epoch = epoch + 1 -> COMMIT
#   restore:         fence_acquire  (one write txn: fence=1 + read epoch e0)
#                    fence_verify   (one write txn: read e1; e1 != e0 -> ABORT)
#
# Both sides hold the file-level SQLite write lock while checking/committing,
# so the two protocols cannot interleave silently. Rows are created
# idempotently (app.py _ensure_schema) and missing rows read as (0, 0).

FENCE_KEY = 'restore_fence'
EPOCH_KEY = 'restore_epoch'


def _fence_conn(db_path, timeout_s=30.0):
    conn = sqlite3.connect(db_path, timeout=timeout_s)
    conn.isolation_level = None  # explicit transaction control
    conn.row_factory = sqlite3.Row
    return conn


def _begin_immediate_deadline(conn, timeout_s, label):
    deadline = time.time() + timeout_s
    while True:
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError:
            try:
                conn.rollback()
            except Exception:
                pass
            if time.time() >= deadline:
                conn.close()
                raise RestoreError(
                    'write_fence_timeout',
                    '%s: a database write is still in flight; the restore was '
                    'NOT performed. Wait for it to finish and retry.' % label, 409)
            time.sleep(0.25)


def fence_acquire(db_path, timeout_s=15.0):
    """One write transaction: assert fence rows, set restore_fence=1, return
    the current restore_epoch. Aborts the restore (RestoreError) if the write
    lock cannot be taken before the deadline (a writer is in flight)."""
    conn = _fence_conn(db_path, timeout_s=timeout_s)
    try:
        _begin_immediate_deadline(conn, timeout_s, 'Fence acquire')
        conn.execute(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, '0')",
            (FENCE_KEY,))
        conn.execute(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, '0')",
            (EPOCH_KEY,))
        conn.execute(
            "UPDATE app_settings SET value = '1' WHERE key = ?", (FENCE_KEY,))
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (EPOCH_KEY,)).fetchone()
        try:
            epoch = int(row[0]) if row and str(row[0]).strip() else 0
        except (TypeError, ValueError):
            epoch = 0
        conn.execute("COMMIT")
        return epoch
    except RestoreError:
        raise
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        raise RestoreError('fence_error', 'Fence acquire failed (%s).' % type(e).__name__, 409)
    finally:
        conn.close()


def fence_verify(db_path, expected_epoch, timeout_s=15.0):
    """One write transaction: read the epoch again. If it CHANGED since
    fence_acquire, a cross-process write committed during the quiesce window
    -> the restore MUST abort (its write would be lost in the swap)."""
    conn = _fence_conn(db_path, timeout_s=timeout_s)
    try:
        _begin_immediate_deadline(conn, timeout_s, 'Fence verify')
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (EPOCH_KEY,)).fetchone()
        try:
            epoch = int(row[0]) if row and str(row[0]).strip() else 0
        except (TypeError, ValueError):
            epoch = 0
        conn.execute("COMMIT")
    except RestoreError:
        raise
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        raise RestoreError('fence_error', 'Fence verify failed (%s).' % type(e).__name__, 409)
    finally:
        conn.close()
    if epoch != expected_epoch:
        raise RestoreError(
            'cross_process_write',
            'A write from another process (the lander/redirect engine) '
            'committed during the restore window; the restore was NOT '
            'performed. Retry now - the write is safely in the current '
            'database (or in the pre-restore backup if it landed before the '
            'exclusive phase).', 409)


def fence_release(db_path):
    """Best-effort: restore_fence back to 0 on the CURRENT database file
    (call after swap or rollback, before releasing maintenance)."""
    conn = _fence_conn(db_path, timeout_s=10.0)
    try:
        _begin_immediate_deadline(conn, 10.0, 'Fence release')
        conn.execute(
            "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, '0')",
            (FENCE_KEY,))
        conn.execute(
            "UPDATE app_settings SET value = '0' WHERE key = ?", (FENCE_KEY,))
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        conn.close()


def fence_status(db_path):
    """Read-only (fence, epoch) for the status endpoint."""
    try:
        conn = sqlite3.connect('file:%s?mode=ro' % os.path.abspath(db_path),
                               uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            f = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (FENCE_KEY,)).fetchone()
            e = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (EPOCH_KEY,)).fetchone()
            return (str(f[0]) if f and f[0] else '0',
                    int(e[0]) if e and str(e[0]).strip() else 0)
        finally:
            conn.close()
    except sqlite3.Error:
        return ('0', 0)


# === SCHEMA TRUST VALIDATION (HARDENING TASK 2) ===
# An uploaded database is UNTRUSTED even when uploaded by an authenticated
# operator. A structurally valid SQLite file can carry triggers, views or
# virtual tables that would later execute SQL from the uploaded file on the
# CRM's own writes. The application schema (the golden set produced by
# _ensure_schema on a pristine temp database) is the whitelist: any object
# outside it is rejected. NO SQL from the uploaded file is ever executed.

_SQLITE_FORMAT_VERSIONS = ((1, 1), (2, 2))  # legacy | WAL


def check_header_versions(path):
    """SQLite header: file format write version (byte 18) and read version
    (byte 19) must be (1,1) or (2,2). Anything else is an unsupported or
    unknown engine variant -> reject. (Bytes 16-17 are the PAGE SIZE - do
    not confuse them with the versions.)"""
    with open(path, 'rb') as f:
        hdr = f.read(21)
    if len(hdr) < 21:
        raise RestoreError('invalid_header',
                           'This file is not a valid SQLite database (bad header).', 400)
    write_v = hdr[18]
    read_v = hdr[19]
    if (write_v, read_v) not in _SQLITE_FORMAT_VERSIONS:
        raise RestoreError(
            'unsupported_sqlite_version',
            'Unsupported SQLite file format (write version %d / read version %d); '
            'only standard (1,1) or WAL (2,2) databases are accepted.'
            % (write_v, read_v), 400)
    return (write_v, read_v)


def classify_sqlite_master(rows):
    """Pure classifier of sqlite_master rows into (tables, indexes, views,
    triggers, virtual_tables). rows: iterable of (type, name, sql). Internal
    sqlite_% objects are excluded. Deterministic and unit-testable with
    synthetic rows (e.g. virtual tables without loading a virtual module)."""
    tables, indexes, views, triggers, virtual = {}, set(), set(), set(), set()
    for r in rows:
        typ = (r[0] or '').strip().lower()
        name = r[1] or ''
        sql = r[2] or ''
        if not name or name.startswith('sqlite_'):
            continue
        if typ == 'table':
            if sql.strip().upper().startswith('CREATE VIRTUAL TABLE'):
                virtual.add(name)
            else:
                tables[name] = sql
        elif typ == 'index':
            indexes.add(name)
        elif typ == 'view':
            views.add(name)
        elif typ == 'trigger':
            triggers.add(name)
    return tables, indexes, views, triggers, virtual


def table_columns_from_pragma(rows):
    """rows: PRAGMA table_info rows (cid, name, type, notnull, dflt_value, pk)
    -> ordered list of column names."""
    return [r[1] for r in rows]


def build_golden_schema(ensure_schema_fn):
    """Build the golden whitelist by running the application's own
    _ensure_schema on a PRISTINE temporary database (same DDL as production,
    zero data). ensure_schema_fn(conn) must be app._ensure_schema (which
    accepts an explicit connection). Returns {tables: {name: [cols]},
    indexes: set, views: set, triggers: set, virtual: set}."""
    import tempfile
    fd, tmp_path = tempfile.mkstemp(suffix='.golden.db')
    os.close(fd)
    try:
        conn = sqlite3.connect(tmp_path, timeout=10.0)
        try:
            conn.execute("PRAGMA journal_mode=DELETE")  # never WAL the temp golden
            ensure_schema_fn(conn)
            conn.commit()
            rows = conn.execute(
                "SELECT type, name, sql FROM sqlite_master").fetchall()
            tables, indexes, views, triggers, virtual = classify_sqlite_master(rows)
            golden = {
                'tables': {},
                'indexes': indexes,
                'views': views,
                'triggers': triggers,
                'virtual': virtual,
            }
            for t in sorted(tables):
                cols = conn.execute('PRAGMA table_info(%s)' % _quote_ident(t)).fetchall()
                golden['tables'][t] = table_columns_from_pragma(cols)
            return golden
        finally:
            conn.close()
    finally:
        for suffix in ('', '-wal', '-shm', '-journal'):
            try:
                if os.path.exists(tmp_path + suffix):
                    os.remove(tmp_path + suffix)
            except OSError:
                pass


def _quote_ident(name):
    """Identifier quote for our OWN trusted table names (golden set)."""
    return '"' + str(name).replace('"', '""') + '"'


_GOLDEN_CACHE = {'golden': None, 'lock': threading.Lock()}


def get_golden_schema(force=False):
    """Process-wide cached golden schema (lazy build, single temp DB)."""
    with _GOLDEN_CACHE['lock']:
        if force or _GOLDEN_CACHE['golden'] is None:
            import app as _crm  # lazy: avoid circular import at module load
            _GOLDEN_CACHE['golden'] = build_golden_schema(_crm._ensure_schema)
        return _GOLDEN_CACHE['golden']


def validate_schema_trust(conn):
    """Whitelist validation of EVERY schema object of the uploaded database
    against the golden application schema. conn: read-only connection ALREADY
    opened (extension loading disabled by the caller). Never executes SQL from
    the file (sqlite_master + PRAGMA table_info only)."""
    golden = get_golden_schema()
    rows = conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall()
    tables, indexes, views, triggers, virtual = classify_sqlite_master(rows)

    findings = []
    for name in sorted(tables):
        if name not in golden['tables']:
            findings.append('unexpected_table:%s' % name)
    for name in sorted(virtual):
        if name not in golden.get('virtual', set()):
            findings.append('unexpected_virtual_table:%s' % name)
    for name in sorted(views):
        if name not in golden.get('views', set()):
            findings.append('unexpected_view:%s' % name)
    for name in sorted(triggers):
        if name not in golden.get('triggers', set()):
            findings.append('unexpected_trigger:%s' % name)
    for name in sorted(indexes):
        if name not in golden['indexes']:
            findings.append('unexpected_index:%s' % name)
    if not findings:
        # Column-level: every column of every (allowed) table must be known to
        # the golden schema. Missing columns are OK (older backup -
        # _ensure_schema fills them); EXTRA columns are rejected.
        for name in sorted(tables):
            if name not in golden['tables']:
                continue
            have = set(table_columns_from_pragma(
                conn.execute('PRAGMA table_info(%s)' % _quote_ident(name)).fetchall()))
            extra = have - set(golden['tables'][name])
            for col in sorted(extra):
                findings.append('unexpected_column:%s.%s' % (name, col))

    if findings:
        raise RestoreError(
            'schema_untrusted',
            'The uploaded file contains schema objects that are not part of '
            'the approved application schema (possible tampering or a '
            'different application): %s. The restore is rejected.'
            % ', '.join(findings[:8]) + ('…' if len(findings) > 8 else ''),
            400, extra={'findings': findings})
    return {'tables': len(tables), 'indexes': len(indexes),
            'views': len(views), 'triggers': len(triggers),
            'virtual_tables': len(virtual)}
