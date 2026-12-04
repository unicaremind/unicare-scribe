#!/usr/bin/env python3
"""Explicit v4 -> v6 durable ASR and context authorization migration. Stop all old ASR consumers first."""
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
        from unicare_scribe.adapters.persistence.schema import upgrade_asr_schema,upgrade_context_schema
        dsn=os.environ.get('SCRIBE_DATABASE_URL')
        if not dsn:raise ValueError('missing_database_configuration')
        engine=create_engine(dsn,connect_args={'options':'-c statement_timeout=15000 -c lock_timeout=5000'})
        upgrade_asr_schema(engine,args.schema)
        upgrade_context_schema(engine,args.schema)
        print('schema_version=6')
    except Exception:raise SystemExit('asr_migration_failed') from None
    finally:
        if engine is not None:engine.dispose()


if __name__=='__main__':main()
