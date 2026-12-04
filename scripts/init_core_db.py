#!/usr/bin/env python3
"""Create the Core schema (idempotent) in SCRIBE_DATABASE_URL: CREATE SCHEMA IF NOT EXISTS + tables at version 6."""
import argparse
import os
from pathlib import Path
import re
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'services/core'))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--schema',required=True)
    args=parser.parse_args()
    if not re.fullmatch(r'[a-z_][a-z0-9_]{0,62}',args.schema):raise SystemExit('invalid schema name')
    dsn=os.environ.get('SCRIBE_DATABASE_URL') or sys.exit('missing SCRIBE_DATABASE_URL')
    from sqlalchemy import create_engine,text
    from unicare_scribe.adapters.persistence.schema import initialize
    engine=create_engine(dsn)
    try:
        with engine.begin() as c:c.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{args.schema}"'))
        initialize(engine,args.schema)
        from unicare_scribe.adapters.memory import DoctorMemory
        DoctorMemory(engine,args.schema).initialize()  # separate memory v2; legacy requires migrate_memory.py
        print(f'schema {args.schema} ready (version 6)')
    finally:
        engine.dispose()


if __name__=='__main__':main()
