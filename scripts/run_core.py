#!/usr/bin/env python3
"""Serve the authenticated review desk, optionally with the worker in Core."""
import argparse
import os
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'services/core'))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--schema',required=True)
    parser.add_argument('--auth-file',type=Path,help='Operator-issued opaque tokens (pilot doctors, gateway services)')
    parser.add_argument('--jwt-issuer',default=os.environ.get('SCRIBE_JWT_ISSUER',''),help='Accept doctor JWTs from this OIDC issuer (e.g. Zitadel)')
    parser.add_argument('--jwt-audience',default=os.environ.get('SCRIBE_JWT_AUDIENCE',''))
    parser.add_argument('--jwt-jwks-uri',default=os.environ.get('SCRIBE_JWT_JWKS_URI',''))
    parser.add_argument('--jwt-provision-members',action='store_true',help='Create an active membership on first sight of a doctor from the JWT issuer (never reactivates)')
    parser.add_argument('--host',default='127.0.0.1')
    parser.add_argument('--port',type=int,default=8080)
    parser.add_argument('--origin',default='http://127.0.0.1:8080')
    parser.add_argument('--worker',action='store_true')
    parser.add_argument('--upload-wav',action='store_true',help='Enable pilot WAV storage endpoint')
    parser.add_argument('--asr',action='store_true',help='Transcribe stored WAV in Core (requires --upload-wav and SCRIBE_ASR_* env)')
    parser.add_argument('--template',type=Path,action='append',help='Base template dir; repeat for several document types (default: outpatient)')
    parser.add_argument('--overlay',type=Path,help="Hospital overlay; applied to the template named by the overlay's base")
    parser.add_argument('--qc-url',default=os.environ.get('SCRIBE_QC_URL',''),help='meddocqc base URL (internal); enables connotation QC')
    parser.add_argument('--medication-check-url',default=os.environ.get('SCRIBE_MEDCHECK_URL',''),
                        help='unicare-studio medical-http-server base URL (internal); enables 用药安全核对')
    parser.add_argument('--clipboard-output',action='store_true',default=os.environ.get('SCRIBE_CLIPBOARD_OUTPUT')=='1',
                        help='过渡输出: let doctors confirm and copy the note (until the BLE hub ships)')
    parser.add_argument('--output-formats',type=Path,default=Path(os.environ['SCRIBE_OUTPUT_FORMATS_FILE']) if os.environ.get('SCRIBE_OUTPUT_FORMATS_FILE') else None,
                        help='医院输出格式 JSON (formats + workspace mapping) for 过渡输出; layout only, see rendering/formats.py')
    parser.add_argument('--doctor-memory',action='store_true',default=os.environ.get('SCRIBE_DOCTOR_MEMORY')=='1',
                        help='enable per-doctor habit memory (ASR hotwords + correction suggestions); schema <schema>_memory')
    parser.add_argument('--qc-dept-code',default=os.environ.get('SCRIBE_QC_DEPT_CODE','00'))
    args=parser.parse_args();engine=None
    try:
        from sqlalchemy import create_engine,select
        import uvicorn
        from unicare_scribe.adapters.http.auth import BearerAuth
        from unicare_scribe.adapters.http.app import create_app
        from unicare_scribe.adapters.persistence.schema import tables
        from unicare_scribe.adapters.persistence.postgres import PostgresRepository
        from unicare_scribe.template import resolve
        from unicare_scribe.rendering.policy import compile_policy
        dsn=os.environ.get('SCRIBE_DATABASE_URL')
        if not dsn:raise ValueError('missing_database_configuration')
        engine=create_engine(dsn,pool_size=5,max_overflow=0,pool_timeout=5,
            connect_args={'options':'-c statement_timeout=15000 -c lock_timeout=5000'})
        _,t=tables(args.schema)
        with engine.connect() as c:
            if c.execute(select(t['schema_versions'].c.version)).scalars().all()!=[6]:
                raise ValueError('unsupported_schema_version')
        from unicare_scribe.adapters.http.jwt_auth import CompositeAuth,JwtAuth,JwtConfig
        bearer=BearerAuth.from_file(args.auth_file) if args.auth_file else None
        jwt_auth=None
        if args.jwt_issuer:
            if not args.jwt_audience or not args.jwt_jwks_uri:raise ValueError('jwt_requires_audience_and_jwks_uri')
            jwt_auth=JwtAuth(JwtConfig(issuer=args.jwt_issuer,audience=args.jwt_audience,jwks_uri=args.jwt_jwks_uri),
                             provision=(lambda w,d:repository.provision_member(w,d)) if args.jwt_provision_members else None)
        auth=CompositeAuth(jwt_auth,bearer)
        asr_service='core-asr'
        repository=PostgresRepository(engine,args.schema,
            gateway_services=auth.gateway_services|({asr_service} if args.asr else frozenset()))
        import yaml
        bases=args.template or [ROOT/'templates/base/outpatient_note.western_medicine']
        overlay_base=yaml.safe_load((args.overlay/'overlay.yaml').read_text())['base'] if args.overlay else None
        templates={}
        for base in bases:
            probe=resolve(base);ref=f'{probe.template_id}@{probe.version}'
            templates[ref]=compile_policy(resolve(base,args.overlay if ref==overlay_base else None))
        if overlay_base and overlay_base not in templates:raise ValueError('overlay_base_not_loaded')
        policy=next(iter(templates.values()))
        worker=None
        if args.worker:
            from unicare_scribe.adapters.persistence.jobs import PostgresJobs
            from unicare_scribe.adapters.extraction.compatible import CompatibleExtractor
            from unicare_scribe.application.worker import InitialWorker
            extractor=CompatibleExtractor(endpoint=os.environ.get('SCRIBE_MODEL_BASE_URL',''),
                model=os.environ.get('SCRIBE_MODEL_NAME',''),api_key=os.environ.get('SCRIBE_MODEL_API_KEY',''))
            worker=InitialWorker(PostgresJobs(repository),extractor,{p.template_hash:p for p in templates.values()})
        memory=None
        if args.doctor_memory:
            from unicare_scribe.adapters.memory import DoctorMemory
            memory=DoctorMemory(engine,args.schema);memory.initialize()
        asr_worker=None
        if args.asr:
            if not args.upload_wav:raise ValueError('asr_requires_upload_wav')
            from unicare_scribe.adapters.transcription import CompatibleTranscriber
            from unicare_scribe.application.transcription import TranscriptionWorker
            transcriber=CompatibleTranscriber(endpoint=os.environ.get('SCRIBE_ASR_BASE_URL',''),
                model=os.environ.get('SCRIBE_ASR_MODEL',''),api_key=os.environ.get('SCRIBE_ASR_API_KEY',''))
            from unicare_scribe.adapters.persistence.asr import PostgresASRTasks
            asr_worker=TranscriptionWorker(PostgresASRTasks(repository,memory=memory),transcriber,service_id=asr_service,memory=memory)
        connotation=None
        if args.qc_url:
            from unicare_scribe.adapters.qc.meddocqc import MeddocqcClient,ConnotationQC
            key=os.environ.get('SCRIBE_QC_API_KEY','')
            if not key and os.environ.get('SCRIBE_QC_API_KEY_FILE'):key=Path(os.environ['SCRIBE_QC_API_KEY_FILE']).read_text().strip()
            if not key:raise ValueError('qc_requires_api_key')
            connotation=ConnotationQC(MeddocqcClient(args.qc_url,key),dept_code=args.qc_dept_code)
        medcheck=None
        if args.medication_check_url:
            from unicare_scribe.adapters.safety.medication import MedicationCheck
            mkey=os.environ.get('SCRIBE_MEDCHECK_KEY','')
            if not mkey and os.environ.get('SCRIBE_MEDCHECK_KEY_FILE'):mkey=Path(os.environ['SCRIBE_MEDCHECK_KEY_FILE']).read_text().strip()
            medcheck=MedicationCheck(args.medication_check_url,mkey)
        output_formats=None
        if args.output_formats:
            from unicare_scribe.rendering.formats import load_formats
            output_formats=load_formats(args.output_formats)
        app=create_app(repository,auth,templates=templates,
            allowed_origin=args.origin,worker=worker,upload_wav=args.upload_wav,asr_worker=asr_worker,connotation_qc=connotation,doctor_memory=memory,clipboard_output=args.clipboard_output,medication_check=medcheck,output_formats=output_formats)
        uvicorn.run(app,host=args.host,port=args.port,proxy_headers=False,access_log=False)
    except KeyboardInterrupt:
        pass
    except Exception:
        raise SystemExit('core_start_failed') from None
    finally:
        if engine is not None:engine.dispose()


if __name__=='__main__':main()
