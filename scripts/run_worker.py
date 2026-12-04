#!/usr/bin/env python3
"""Run the initial-draft worker; all clinical data stays out of stdout/errors."""
import argparse
import os
from pathlib import Path
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'services/core'))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--schema',required=True)
    parser.add_argument('--template',type=Path,default=ROOT/'templates/base/outpatient_note.western_medicine')
    parser.add_argument('--overlay',type=Path)
    parser.add_argument('--once',action='store_true')
    parser.add_argument('--migrate-from-v2',action='store_true')
    args=parser.parse_args();engine=None
    try:
        from sqlalchemy import create_engine
        from unicare_scribe.adapters.persistence.schema import upgrade_worker_schema,upgrade_capture_schema,upgrade_asr_schema
        dsn=os.environ.get('SCRIBE_DATABASE_URL')
        if not dsn:raise ValueError('missing_database_configuration')
        engine=create_engine(dsn,pool_size=2,max_overflow=0,
            connect_args={'options':'-c statement_timeout=15000 -c lock_timeout=5000'})
        if args.migrate_from_v2:
            upgrade_worker_schema(engine,args.schema)
            upgrade_capture_schema(engine,args.schema)
            upgrade_asr_schema(engine,args.schema)
            from unicare_scribe.adapters.persistence.schema import upgrade_context_schema
            upgrade_context_schema(engine,args.schema)
            print('schema_version=6');return
        # Explicitly check the schema version; do not create tables on worker startup.
        from sqlalchemy import select
        from unicare_scribe.adapters.persistence.schema import tables
        _,t=tables(args.schema)
        with engine.connect() as c:
            if c.execute(select(t['schema_versions'].c.version)).scalars().all()!=[6]:
                raise ValueError('unsupported_schema_version')
        from unicare_scribe.adapters.persistence.postgres import PostgresRepository
        from unicare_scribe.adapters.persistence.jobs import PostgresJobs
        from unicare_scribe.adapters.extraction.compatible import CompatibleExtractor
        from unicare_scribe.application.worker import InitialWorker
        from unicare_scribe.template import resolve
        from unicare_scribe.rendering.policy import compile_policy
        policy=compile_policy(resolve(args.template,args.overlay))
        extractor=CompatibleExtractor(endpoint=os.environ.get('SCRIBE_MODEL_BASE_URL',''),
            model=os.environ.get('SCRIBE_MODEL_NAME',''),api_key=os.environ.get('SCRIBE_MODEL_API_KEY',''))
        worker=InitialWorker(PostgresJobs(PostgresRepository(engine,args.schema)),extractor,{policy.template_hash:policy})
        while True:
            status=worker.run_once()
            if status!='idle' or args.once:print('worker_status='+status,flush=True)
            if args.once:return
            if status=='idle':time.sleep(1)
    except KeyboardInterrupt:
        print('worker_stopped')
    except Exception:
        raise SystemExit('worker_failed') from None
    finally:
        if engine is not None:engine.dispose()


if __name__=='__main__':main()
