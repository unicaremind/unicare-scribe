#!/usr/bin/env python3
"""Fail rather than silently skip when the explicit integration target has no DB."""
import os
from pathlib import Path
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
if not os.environ.get('SCRIBE_TEST_DATABASE_URL'):
    raise SystemExit('Set SCRIBE_TEST_DATABASE_URL to a disposable PostgreSQL database (create/drop schema privilege).')
suite=unittest.defaultTestLoader.discover(str(ROOT/'integration'),pattern='test_postgres.py')
result=unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(0 if result.wasSuccessful() and not result.skipped else 1)
