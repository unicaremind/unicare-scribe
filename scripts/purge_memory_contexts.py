#!/usr/bin/env python3
"""Clear one bounded batch of revoked ASR context plaintext; schedule externally."""
import argparse
import json
import os
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'services/core'))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--schema',required=True)
    parser.add_argument('--batch-size',type=int,default=100,choices=range(1,1001),metavar='1..1000')
    parser.add_argument('--status',action='store_true',help='Read-only aggregate backlog status as JSON; do not clear anything')
    args=parser.parse_args();engine=None
    try:
        from sqlalchemy import create_engine,select
        from unicare_scribe.adapters.persistence.postgres import PostgresRepository
        from unicare_scribe.adapters.persistence.asr import PostgresASRTasks
        from unicare_scribe.adapters.memory import DoctorMemory
        dsn=os.environ.get('SCRIBE_DATABASE_URL')
        if not dsn:raise ValueError('missing_database_configuration')
        engine=create_engine(dsn,connect_args={'options':'-c statement_timeout=30000 -c lock_timeout=5000'})
        repo=PostgresRepository(engine,args.schema);memory=DoctorMemory(engine,args.schema)
        with engine.connect() as c:
            if c.execute(select(repo.t['schema_versions'].c.version)).scalars().all()!=[6]:raise ValueError('unsupported_schema_version')
            if c.execute(select(memory.versions.c.version)).scalars().all()!=[2]:raise ValueError('unsupported_memory_schema_version')
        tasks=PostgresASRTasks(repo,memory=memory)
        if args.status:
            print(json.dumps(tasks.context_cleanup_status(),sort_keys=True))
        else:
            count=tasks.purge_revoked_contexts(batch_size=args.batch_size)
            print(f'purged_memory_contexts={count}')
    except Exception:raise SystemExit('memory_context_cleanup_failed') from None
    finally:
        if engine is not None:engine.dispose()


if __name__=='__main__':main()
