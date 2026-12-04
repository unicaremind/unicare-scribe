#!/usr/bin/env python3
"""One bounded expiry-cleanup batch; schedule externally at the required interval."""
import argparse
import os
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'services/core'))


def main():
    from sqlalchemy import create_engine
    from unicare_scribe.adapters.persistence.postgres import PostgresRepository
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--schema',required=True)
    parser.add_argument('--batch-size',type=int,default=100,choices=range(1,1001),metavar='1..1000')
    args=parser.parse_args()
    dsn=os.environ.get('SCRIBE_DATABASE_URL')
    if not dsn:parser.error('SCRIBE_DATABASE_URL is required')
    engine=None
    try:
        engine=create_engine(dsn,connect_args={'options':'-c statement_timeout=30000 -c lock_timeout=5000'})
        repository=PostgresRepository(engine,args.schema)
        audio_count=repository.purge_expired_audio(batch_size=args.batch_size)
        count=repository.purge_expired(batch_size=args.batch_size)
        print(f'purged_drafts={count} purged_audio={audio_count}')
    except Exception:
        # No connection strings, SQL parameters, or clinical payloads in cron logs.
        raise SystemExit('expiry_cleanup_failed') from None
    finally:
        if engine is not None:engine.dispose()


if __name__=='__main__':main()
