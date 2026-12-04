#!/usr/bin/env python3
"""Explicit v3 -> v4 capture storage migration; stop Core/worker writers first."""
import argparse
import os
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'services/core'))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--schema',required=True)
    args=parser.parse_args();engine=None
    try:
        from sqlalchemy import create_engine
        from unicare_scribe.adapters.persistence.schema import upgrade_capture_schema
        dsn=os.environ.get('SCRIBE_DATABASE_URL')
        if not dsn:raise ValueError('missing_database_configuration')
        engine=create_engine(dsn,connect_args={'options':'-c statement_timeout=15000 -c lock_timeout=5000'})
        upgrade_capture_schema(engine,args.schema)
        from sqlalchemy import select
        from unicare_scribe.adapters.persistence.schema import tables
        _, t = tables(args.schema)
        with engine.connect() as c:
            print('schema_version='+str(c.execute(select(t['schema_versions'].c.version)).scalar_one()))
    except Exception:raise SystemExit('capture_migration_failed') from None
    finally:
        if engine is not None:engine.dispose()


if __name__=='__main__':main()
