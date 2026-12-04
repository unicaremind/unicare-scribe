#!/usr/bin/env python3
"""Register the legacy/v1 memory schema as v2. Stop all memory consumers first."""
import argparse
import os
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'services/core'))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--schema',required=True,help='Core schema name; memory uses its _memory suffix')
    args=parser.parse_args();engine=None
    try:
        from sqlalchemy import create_engine
        from unicare_scribe.adapters.memory import DoctorMemory
        dsn=os.environ.get('SCRIBE_DATABASE_URL')
        if not dsn:raise ValueError('missing_database_configuration')
        engine=create_engine(dsn,connect_args={'options':'-c statement_timeout=15000 -c lock_timeout=5000'})
        DoctorMemory(engine,args.schema).migrate_legacy()
        print('memory_schema_version=2')
    except Exception:raise SystemExit('memory_migration_failed') from None
    finally:
        if engine is not None:engine.dispose()


if __name__=='__main__':main()
