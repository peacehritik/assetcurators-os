# -*- coding: utf-8 -*-
"""Test suite launcher for the Domain Portfolio CRM.

Stdlib only (unittest) - zero dependencies, zero install.
Usage:
    python -X utf8 run_tests.py        # normal output
    python -X utf8 run_tests.py -v     # verbose (one test per line)

Guarantees:
- CRM_NO_BOOT=1: import of app.py without boot (no scheduler, no
  migration, no schema write)
- zero external call (RDAP, registrars, marketplaces, webmail)
- portfolio.db read-only; only writes = temporary rows
  systematically removed
- no secret read or displayed (in-memory test session)
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)
os.environ.setdefault('CRM_NO_BOOT', '1')
# Fail-closed SMTP/IMAP guard (2026-11-24): the suite CANNOT
# send a real e-mail nor access the PurelyMail webmail, whatever the
# stub in place (defense in depth on the full test path).
os.environ['CRM_TEST_MODE'] = '1'
sys.path.insert(0, ROOT)

if __name__ == '__main__':
    verbosity = 2 if '-v' in sys.argv else 1
    suite = unittest.TestLoader().discover('tests')
    result = unittest.TextTestRunner(verbosity=verbosity).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
