# -*- coding: utf-8 -*-
"""Deterministic test suite for the Domain Portfolio CRM.

Run:  python -X utf8 run_tests.py [-v]
            (equivalent: python -m unittest discover -s tests)

Suite rules (deterministic, zero external dependencies):
- stdlib only (unittest) - zero install (pytest not available in the environment)
- CRM_NO_BOOT=1: import app.py without boot (no scheduler, no migration)
- zero external calls (RDAP, registrars, marketplaces, webmail)
- portfolio.db: read-only; the only writes are temporary rows
  removed systematically (finally)
- no secret is read or displayed: in-memory test session
"""
