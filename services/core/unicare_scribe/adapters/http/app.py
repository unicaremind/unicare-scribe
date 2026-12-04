"""Small authenticated Core API. Blocking repository calls use bounded threads."""
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
import json
from pathlib import Path
from uuid import UUID
from fastapi import FastAPI,Request
from fastapi.responses import JSONResponse,FileResponse
from starlette.concurrency import run_in_threadpool
from ...application.errors import ApplicationError
from ...ports.transcription import TranscriptionError
from ...contracts import ContractError,parse
from ...application.drafts import DraftService
from ...application.external_qc import snapshot_binding,bind_result
from ..persistence.workflow import PostgresWorkflow

STATIC=Path(__file__).with_name('static')


MAX_FIELD_DICTATION_MS=20000
MAX_FIELD_DICTATION_BYTES=48000*2*20+1024


def create_app(repository,auth,*,templates,allowed_origin,worker=None,upload_wav=False,asr_worker=None,connotation_qc=None,doctor_memory=None,clipboard_output=False,medication_check=None,output_formats=None,db_slots=16,upload_slots_limit=8):
    """templates maps public refs to immutable RenderPolicy values.

    Optional worker runs serially in Core's background thread, not another service.
    Optional pilot WAV upload stores audio; with asr_worker (requires upload_wav) Core transcribes
    stored audio serially and hands the final to itself in-process.
    Optional connotation_qc (adapters.qc.meddocqc.ConnotationQC) runs advisory 内涵质控 on a readable snapshot.
    Optional medication_check (adapters.safety.medication.MedicationCheck) runs advisory 用药安全核对 via unicare-studio.
    clipboard_output enables 过渡输出: bootstrap provisions the doctor's clipboard device for prepare/confirm.
    Optional output_formats = (formats by profile_version, profile_version by workspace) from rendering.formats.load_formats:
    a workspace mapped to a hospital format gets a clipboard device for that format (layout only; fact text verbatim).
    Optional doctor_memory (adapters.memory.DoctorMemory) learns hotwords/corrections from the doctor's own reviews and
    edits after they commit; learning is best effort and can never fail or alter the clinical write.
    """
    if db_slots<1 or upload_slots_limit<1:raise ValueError('invalid_concurrency_limits')
    policies={p.template_hash:p for p in templates.values()}
    refs={p.template_hash:ref for ref,p in templates.items()}
    formats,format_by_workspace=output_formats or ({},{})
    service=DraftService(PostgresWorkflow(repository,policies,formats))
    stopping=asyncio.Event()
    database_slots=asyncio.Semaphore(db_slots)
    upload_slots=asyncio.Semaphore(upload_slots_limit)
    credential=ContextVar("http_credential",default=None)

    if asr_worker is not None and not upload_wav:raise ValueError('asr_requires_upload_wav')

    async def loop(runner,key):
        while not stopping.is_set():
            status='idle'
            try:
                status=await run_in_threadpool(runner.run_once)
                setattr(app.state,key,status)
            except Exception:
                setattr(app.state,key,'unavailable')
            if status=='completed':continue
            try:await asyncio.wait_for(stopping.wait(),timeout=1)
            except asyncio.TimeoutError:pass

    async def audio_cleanup_loop():
        while not stopping.is_set():
            try:
                await run_in_threadpool(repository.purge_expired_audio,batch_size=100)
            except Exception:
                app.state.audio_cleanup_status='unavailable'
            else:app.state.audio_cleanup_status='ready'
            try:await asyncio.wait_for(stopping.wait(),timeout=15)
            except asyncio.TimeoutError:pass

    @asynccontextmanager
    async def lifespan(app):
        stopping.clear();task=asyncio.create_task(loop(worker,'worker_status')) if worker is not None else None
        asr=asyncio.create_task(loop(asr_worker,'asr_status')) if asr_worker is not None else None
        cleanup=asyncio.create_task(audio_cleanup_loop()) if upload_wav else None
        try:yield
        finally:
            stopping.set()
            if task is not None:await task
            if asr is not None:await asr
            if cleanup is not None:await cleanup

    app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
    app.state.worker_status='starting' if worker is not None else 'not_configured'
    app.state.asr_status='starting' if asr_worker is not None else 'not_configured'

    def error(code,status):
        return JSONResponse({'error':{'code':code}},status_code=status)

    @app.exception_handler(ApplicationError)
    async def application_error(request,exc):return error(exc.code,exc.status)

    @app.exception_handler(ContractError)
    async def contract_error(request,exc):return error('invalid_contract',422)

    @app.middleware('http')
    async def boundaries(request,call_next):
        try:
            if request.headers.get('origin') not in (None,allowed_origin):response=error('origin_not_allowed',403)
            elif len(request.headers.getlist('authorization'))>1:response=error('unauthorized',401)
            else:response=await call_next(request)
        except Exception:
            response=error('internal_error',500)
        response.headers.update({'Cache-Control':'no-store','Pragma':'no-cache',
            'X-Content-Type-Options':'nosniff','X-Frame-Options':'DENY','Referrer-Policy':'no-referrer',
            'Content-Security-Policy':"default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
            'Permissions-Policy':'microphone=(self), camera=(), geolocation=()'})
        return response

    def principal(request,role='doctor'):
        authorization=request.headers.get('authorization')
        result=auth.authenticate(authorization,role)
        credential.set((authorization,role))
        return result

    async def body(request):
        if request.headers.get('content-type','').split(';')[0].strip()!='application/json':
            raise ApplicationError('json_required',415)
        content=bytearray()
        async def collect():
            async for chunk in request.stream():
                if len(content)+len(chunk)>1048576:raise ApplicationError('request_too_large',413)
                content.extend(chunk)
        try:
            await asyncio.wait_for(collect(),timeout=10)
        except asyncio.TimeoutError:raise ApplicationError('request_timeout',408) from None
        try:result=json.loads(content)
        except (ValueError,UnicodeError):raise ApplicationError('invalid_json',400) from None
        if not isinstance(result,dict):raise ApplicationError('invalid_json',400)
        return result

    async def db(call,*args,**kwargs):
        try:await asyncio.wait_for(database_slots.acquire(),timeout=1)
        except asyncio.TimeoutError:raise ApplicationError('server_busy',503) from None
        def checked_call():
            # Recheck after body streaming and queueing, immediately before DB work.
            auth.authenticate(*credential.get())
            return call(*args,**kwargs)
        try:return await run_in_threadpool(checked_call)
        finally:database_slots.release()

    def draft_id(value):
        try:return str(UUID(value))
        except (ValueError,TypeError,AttributeError):raise ApplicationError('not_found',404) from None

    @app.get('/')
    async def index():return FileResponse(STATIC/'index.html')

    @app.get('/assets/{name}')
    async def assets(name):
        if name not in ('app.js','style.css'):raise ApplicationError('not_found',404)
        return FileResponse(STATIC/name)

    @app.get('/health/live')
    async def live():return {'status':'alive'}

    @app.get('/api/bootstrap')
    async def bootstrap(request:Request):
        p=principal(request)
        clipboard=None
        if clipboard_output and 'draft:write' in p.context.scopes:
            version=format_by_workspace.get(str(p.context.workspace_id))
            clipboard=await db(repository.ensure_clipboard_device,p.context,version) if version else await db(repository.ensure_clipboard_device,p.context)
            if version:clipboard=dict(clipboard,format={'id':formats[version].format_id,'name':formats[version].name})
        devices=await db(repository.list_devices,p.context)
        return {'templates':list(templates),'devices':devices,'expires_at':p.expires_at.isoformat(),
                'scopes':sorted(p.context.scopes),'recording_upload':False,'device_input':False,
                'worker_status':app.state.worker_status,'wav_upload':upload_wav,'asr_status':app.state.asr_status,
                'connotation_qc':connotation_qc is not None,'doctor_memory':doctor_memory is not None,'clipboard_output':clipboard,'medication_check':medication_check is not None}

    @app.post('/api/drafts')
    async def create(request:Request):
        actor=principal(request).context;payload=parse('requests','CreateDraft',await body(request))
        policy=templates.get(payload['template_ref'])
        if policy is None:raise ApplicationError('template_not_available',422)
        return await db(repository.create,actor,payload,policy.template_hash)

    @app.get('/api/drafts')
    async def list_drafts(request:Request):
        actor=principal(request).context
        value=request.query_params.get('offset','0')
        if not value.isascii() or not value.isdigit() or len(value)>6:
            raise ApplicationError('invalid_page',422)
        offset=int(value)
        if offset>100000:raise ApplicationError('invalid_page',422)
        result=await db(repository.list_drafts,actor,offset=offset)
        for item in result['items']:item['template_ref']=refs.get(item.pop('template_hash',None))
        return result

    @app.get('/api/drafts/{ident}')
    async def read(ident:str,request:Request):
        actor=principal(request).context
        return await db(repository.read,actor,draft_id(ident))

    @app.get('/api/drafts/{ident}/jobs')
    async def jobs(ident:str,request:Request):
        return await db(repository.job_status,principal(request).context,draft_id(ident))

    @app.get('/api/drafts/{ident}/asr-tasks')
    async def asr_tasks(ident:str,request:Request):
        return await db(repository.asr_status,principal(request).context,draft_id(ident))

    @app.delete('/api/drafts/{ident}')
    async def delete(ident:str,request:Request):
        await db(repository.delete_draft,principal(request).context,draft_id(ident))
        return {'status':'deleted'}

    @app.put('/api/drafts/{ident}/recording-grants/{grant}/audio')
    async def upload_audio(ident:str,grant:str,request:Request):
        if not upload_wav:raise ApplicationError('not_found',404)
        actor=principal(request).context;ident=draft_id(ident);grant=draft_id(grant)
        if request.headers.get('content-type','').split(';')[0].strip()!='audio/wav':
            raise ApplicationError('wav_required',415)
        checksum=request.headers.get('x-audio-sha256','')
        if len(checksum)!=64 or any(ch not in '0123456789abcdef' for ch in checksum):
            raise ApplicationError('invalid_audio_manifest',422)
        await db(repository.check_capture_upload,actor,ident,grant)
        try:await asyncio.wait_for(upload_slots.acquire(),timeout=0.1)
        except asyncio.TimeoutError:raise ApplicationError('upload_busy',503) from None
        from ..capture.buffer import AudioBuffer
        buffer=AudioBuffer(max_bytes=16777216,max_chunk_bytes=16777216,expires_in=60)
        try:
            content=bytearray()
            async def collect():
                async for chunk in request.stream():
                    if len(content)+len(chunk)>16777216:raise ApplicationError('audio_too_large',413)
                    content.extend(chunk)
            try:await asyncio.wait_for(collect(),timeout=60)
            except asyncio.TimeoutError:raise ApplicationError('request_timeout',408) from None
            # File fallback is one logical chunk, independent of HTTP packetization.
            buffer.append(0,bytes(content))
            buffer.finish(last_seq=0,total_bytes=len(content),audio_sha256=checksum)
            result=await db(repository.store_capture_wav,actor,ident,grant,buffer.content())
            statuses=await db(repository.asr_status,actor,ident)
            state=next((s['state'] for s in statuses if s['recording_id']==result['recording_id']),None)
            transcription=state if state and (asr_worker is not None or state!='queued') else 'not_started'
            return {**result,'status':'source_accepted' if state=='completed' else 'audio_stored','transcription':transcription}
        finally:
            buffer.close();upload_slots.release()

    # 语音改稿: the doctor re-dictates one field while editing it. The short clip is transcribed with the doctor's
    # habit context and the text is returned to the editor only: no audio or text is stored, no source is created,
    # and nothing changes until the doctor saves the edit (which records it as doctor_edited, as typing would).
    dictation_slots=asyncio.Semaphore(2)

    @app.post('/api/drafts/{ident}/field-dictation')
    async def field_dictation(ident:str,request:Request):
        if asr_worker is None:raise ApplicationError('asr_not_configured',404)
        p=principal(request);actor=p.context;ident=draft_id(ident)
        if 'draft:write' not in actor.scopes:raise ApplicationError('forbidden',403)
        if request.headers.get('content-type','').split(';')[0].strip()!='audio/wav':raise ApplicationError('wav_required',415)
        current=await db(repository.read,actor,ident)  # ownership and TTL
        if current.get('snapshot') is None:raise ApplicationError('draft_empty',409)
        content=bytearray()
        async def collect():
            async for chunk in request.stream():
                if len(content)+len(chunk)>MAX_FIELD_DICTATION_BYTES:raise ApplicationError('audio_too_large',413)
                content.extend(chunk)
        try:await asyncio.wait_for(collect(),timeout=20)
        except asyncio.TimeoutError:raise ApplicationError('request_timeout',408) from None
        from ..capture.wav import inspect_wav
        info=inspect_wav(bytes(content))
        if info['duration_ms']>MAX_FIELD_DICTATION_MS:raise ApplicationError('audio_duration_exceeded',422)
        try:await asyncio.wait_for(dictation_slots.acquire(),timeout=0.5)
        except asyncio.TimeoutError:raise ApplicationError('upload_busy',503) from None
        try:
            def transcribe():
                context=None
                memory=getattr(asr_worker,'memory',None)
                if memory is not None:
                    try:context=memory.asr_context(actor.workspace_id,actor.doctor_id)
                    except Exception:context=None
                audio=bytes(content)
                if context:return asr_worker.transcriber.transcribe(audio,mime='audio/wav',context=context)
                return asr_worker.transcriber.transcribe(audio,mime='audio/wav')
            try:text=await run_in_threadpool(transcribe)
            except TranscriptionError as exc:
                raise ApplicationError('asr_unavailable' if exc.retryable else 'transcription_failed',503 if exc.retryable else 422) from None
        finally:
            dictation_slots.release();content.clear()
        text=' '.join(text.split())
        if not text:raise ApplicationError('empty_transcript',422)
        return {'text':text[:2000]}

    # 用药安全核对 (advisory; never edits or blocks). Registered before the generic operation route.
    @app.post('/api/drafts/{ident}/medication-check')
    async def medication(ident:str,request:Request):
        if medication_check is None:raise ApplicationError('medcheck_not_configured',404)
        actor=principal(request).context;ident=draft_id(ident);payload=await body(request)
        if set(payload)!={'base_revision'} or type(payload['base_revision']) is not int:raise ApplicationError('invalid_contract',422)
        current=await db(repository.read,actor,ident)
        snapshot=deepcopy(current.get('snapshot'))
        if snapshot is None:raise ApplicationError('draft_empty',409)
        if snapshot['revision']!=payload['base_revision']:raise ApplicationError('stale_revision',409)
        binding=snapshot_binding(snapshot)
        result=await run_in_threadpool(medication_check.check,snapshot)
        latest=await db(repository.read,actor,ident)
        return bind_result(result,binding,latest)

    # 内涵质控 (advisory). Registered before the generic operation route.
    @app.post('/api/drafts/{ident}/connotation-qc')
    async def connotation(ident:str,request:Request):
        if connotation_qc is None:raise ApplicationError('qc_not_configured',404)
        actor=principal(request).context;ident=draft_id(ident);payload=await body(request)
        if set(payload)!={'base_revision'} or type(payload['base_revision']) is not int:raise ApplicationError('invalid_contract',422)
        current=await db(repository.read,actor,ident)
        snapshot=deepcopy(current.get('snapshot'))
        if snapshot is None:raise ApplicationError('draft_empty',409)
        if snapshot['revision']!=payload['base_revision']:raise ApplicationError('stale_revision',409)
        ref=refs.get(snapshot.get('template_hash')) or ''
        binding=snapshot_binding(snapshot)
        result=await run_in_threadpool(connotation_qc.check,actor,ident,snapshot,doc_type=ref.split('.',1)[0])
        latest=await db(repository.read,actor,ident)
        return bind_result(result,binding,latest)

    @app.post('/api/drafts/{ident}/connotation-qc/field')
    async def connotation_field(ident:str,request:Request):
        if connotation_qc is None:raise ApplicationError('qc_not_configured',404)
        actor=principal(request).context;ident=draft_id(ident);payload=await body(request)
        current=await db(repository.read,actor,ident)
        snapshot=deepcopy(current.get('snapshot'))
        if snapshot is None:raise ApplicationError('draft_empty',409)
        binding=snapshot_binding(snapshot)
        result=await run_in_threadpool(connotation_qc.field_check,ident,snapshot,payload)
        latest=await db(repository.read,actor,ident)
        return bind_result(result,binding,latest,working_copy=payload)

    @app.post('/api/drafts/{ident}/connotation-qc/disposition')
    async def connotation_disposition(ident:str,request:Request):
        if connotation_qc is None:raise ApplicationError('qc_not_configured',404)
        actor=principal(request).context;ident=draft_id(ident);payload=await body(request)
        await db(repository.read,actor,ident)  # live access and TTL recheck for this doctor
        result=await run_in_threadpool(connotation_qc.disposition,actor,ident,payload)
        latest=await db(repository.read,actor,ident)
        return bind_result(result,snapshot_binding(result),latest)

    # 个人习惯记忆: the doctor's own view and control. Only this doctor's rows are ever touched.
    def memory_required():
        if doctor_memory is None:raise ApplicationError('memory_not_configured',404)

    @app.get('/api/me/memory')
    async def memory_view(request:Request):
        memory_required();actor=principal(request).context
        return await db(doctor_memory.view,actor)

    @app.put('/api/me/memory')
    async def memory_settings(request:Request):
        memory_required();actor=principal(request).context;payload=await body(request)
        if set(payload)!={'enabled'}:raise ApplicationError('invalid_contract',422)
        return await db(doctor_memory.set_enabled,actor,payload['enabled'])

    @app.post('/api/me/memory/forget')
    async def memory_forget(request:Request):
        memory_required();actor=principal(request).context;payload=await body(request)
        return await db(doctor_memory.forget,actor,payload)

    # 常用语: doctor-authored phrases, inserted into the open editor with one tap.
    @app.get('/api/me/phrases')
    async def phrases_list(request:Request):
        memory_required();return await db(doctor_memory.list_phrases,principal(request).context)

    @app.post('/api/me/phrases')
    async def phrases_add(request:Request):
        memory_required();actor=principal(request).context;payload=await body(request)
        return await db(doctor_memory.add_phrase,actor,payload)

    @app.delete('/api/me/phrases/{phrase}')
    async def phrases_delete(phrase:str,request:Request):
        memory_required();return await db(doctor_memory.delete_phrase,principal(request).context,phrase)

    @app.post('/api/me/phrases/{phrase}/used')
    async def phrases_used(phrase:str,request:Request):
        memory_required();return await db(doctor_memory.use_phrase,principal(request).context,phrase)

    def learn(actor,ident,operation,payload,before,result):
        try:doctor_memory.learn(actor,ident,operation,payload,before,(result or {}).get('snapshot'))
        except Exception:pass  # never affects the committed change

    @app.post('/api/drafts/{ident}/{operation}')
    async def change(ident:str,operation:str,request:Request):
        actor=principal(request).context;ident=draft_id(ident);payload=await body(request)
        if operation in ('edit','review','exclude','add','revise-source','assign-source','edit-medication','delete-medication','create-medication'):
            learning=doctor_memory is not None and operation in ('review','edit','edit-medication')
            before=None
            if learning and operation!='review':
                try:before=(await db(repository.read,actor,ident)).get('snapshot')
                except ApplicationError:before=None
            result=await db(service.change,actor,ident,operation,payload)
            if learning:await run_in_threadpool(learn,actor,ident,operation,payload,before,result)
            return result
        if operation=='undo-source-revision':return await db(service.undo_source_revision,actor,ident,payload)
        if operation=='undo-medication-delete':return await db(service.undo_medication_delete,actor,ident,payload)
        if operation=='resolve-asr':return await db(repository.resolve_asr,actor,ident,payload)
        if operation=='recover-initial':return await db(service.recover_initial,actor,ident,payload)
        if operation=='prepare':return await db(service.prepare,actor,ident,payload)
        if operation=='confirm':return await db(service.confirm,actor,ident,payload)
        if operation=='recording-grants':
            return await db(repository.issue_capture_grant,actor,ident,payload)
        if operation=='cancel-recording-grant':
            if set(payload)!={'grant_id'} or not isinstance(payload['grant_id'],str):
                raise ApplicationError('invalid_contract',422)
            return await db(repository.cancel_capture_grant,actor,ident,draft_id(payload['grant_id']))
        if operation=='cancel-recording':
            if set(payload)-{'recording_id','base_revision','expected_confirmation_id'} or not {'recording_id','base_revision'}<=set(payload):
                raise ApplicationError('invalid_contract',422)
            if type(payload['base_revision']) is not int or payload['base_revision']<1:raise ApplicationError('invalid_contract',422)
            if not isinstance(payload['recording_id'],str):raise ApplicationError('invalid_contract',422)
            if 'expected_confirmation_id' in payload:
                if not isinstance(payload['expected_confirmation_id'],str):raise ApplicationError('invalid_contract',422)
                draft_id(payload['expected_confirmation_id'])
            recording=draft_id(payload['recording_id'])
            await db(repository.cancel_recording,actor,ident,recording,base_revision=payload['base_revision'],
                     expected_confirmation_id=payload.get('expected_confirmation_id'))
            return {'status':'cancelled'}
        raise ApplicationError('not_found',404)

    @app.post('/internal/final')
    async def final(request:Request):
        gateway=principal(request,'gateway').context
        return await db(repository.accept_final,gateway,await body(request))

    return app
