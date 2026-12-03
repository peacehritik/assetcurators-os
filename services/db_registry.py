"""
SQLite connection registry (BATCH-DB-RESTORE-HARDENING, 2026-11-27).

Purpose: make the full set of application-owned portfolio.db connections
VISIBLE to the restore quiesce protocol. The restore must be able to prove
that NO application connection is still OPEN (and therefore able to write
to the old database file) after the atomic swap; an invisible long-lived
connection is exactly the "write to the old inode" hazard.

This module is deliberately dependency-free (no app import) so that it can
be used by app.py, services/wino.py and services/redirect_engine.py without
circular imports.

Mechanics
---------
sqlite3.Connection is a C type: it has no instance dict (an attribute
shadow of ``close`` is impossible - read-only) and it does not support
weak references. The registry therefore:

  * track(conn)  : register a connection (strong reference - this keeps
                   the object alive so the sweep below can still probe it).
                   Calling track() twice on the same connection is a no-op.
  * live_count() : SWEEP + count. Every tracked connection is probed with
                   ``conn.total_changes`` (a non-invasive property read:
                   no SQL is executed, no lock is taken). A connection that
                   has been closed raises ProgrammingError -> it is removed
                   from the registry and NOT counted. The return value is
                   the number of still-OPEN tracked connections.
  * snapshot()   : diagnostics for the status endpoint (never used to
                   force-close anything - closing a foreign connection
                   would corrupt a live request).

The registry is a DETECTION/PROOF mechanism: the restore quiesce first
drains the counters (requests/jobs/crons), whose ``finally: conn.close()``
blocks then close every connection they opened; ``live_count()`` == 0 is
the physical proof that nothing application-owned remains open. Any
mismatch fails the restore (abort), never the other way around.
"""

import threading
import time

_LOCK = threading.Lock()
_TRACKED = {}  # id(conn) -> {"created_at": float, "thread": int, "ref": conn}


def track(conn):
    """Register an application-owned connection (idempotent per connection).
    The standard ``finally: conn.close()`` call sites need no change: a
    closed connection is swept out of the registry by the next
    live_count() probe."""
    if conn is None:
        return conn
    with _LOCK:
        if id(conn) not in _TRACKED:
            _TRACKED[id(conn)] = {
                "created_at": time.time(),
                "thread": threading.get_ident(),
                "ref": conn,
            }
    return conn


def untrack(conn):
    """Explicit unregistration (idempotent, safe on None)."""
    if conn is None:
        return
    with _LOCK:
        _TRACKED.pop(id(conn), None)


def live_count():
    """Sweep closed connections, then return the number of still-OPEN
    tracked connections. ``total_changes`` is a plain property read: it
    raises ProgrammingError on a closed database and performs no I/O on a
    live one, so the sweep is safe to run at any time."""
    dead = []
    with _LOCK:
        for cid, e in _TRACKED.items():
            try:
                _ = e["ref"].total_changes
            except Exception:
                dead.append(cid)
        for cid in dead:
            _TRACKED.pop(cid, None)
        return len(_TRACKED)


def open_count():
    """Raw number of tracked entries (including closed-but-not-yet-swept
    ones) - diagnostics only; use live_count() for the quiesce proof."""
    with _LOCK:
        return len(_TRACKED)


def snapshot():
    """Diagnostics list (never used for force-closing)."""
    with _LOCK:
        return [
            {"created_at": e["created_at"], "thread": e["thread"]}
            for e in _TRACKED.values()
        ]


def _reset_for_tests():
    """Test-only: drop all tracking state (call between isolated tests)."""
    with _LOCK:
        _TRACKED.clear()
