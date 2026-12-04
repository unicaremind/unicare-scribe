"""Small authenticated HTTP service for the no-HIS pilot; stdlib only."""
from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import sys
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .providers import Extractor, HTTPGateway, ProviderError, Transcriber, ChatExtractor, AudioTranscriber
from .storage import Conflict, NotFound, Store
from .workflow import Blocked, Workflow

WEB = Path(__file__).parent / 'web'


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, workflow, accounts, transcriber=None):
        self.stop_cleanup = threading.Event()
        super().__init__(address, Handler)
        self.workflow, self.accounts = workflow, accounts
        self.transcriber = transcriber or Transcriber()
        self.slots = threading.BoundedSemaphore(16)
        self.cleaner = threading.Thread(target=self._cleanup, daemon=True)
        self.cleaner.start()

    def _cleanup(self):
        while not self.stop_cleanup.wait(60):
            self.workflow.store.cleanup()

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def server_close(self):
        self.stop_cleanup.set()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(40)

    def log_message(self, *args):
        pass  # No paths, case labels or exception payloads in access logs.

    def reply(self, status, payload, content_type='application/json; charset=utf-8'):
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; media-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(body)

    def body(self, limit):
        if self.headers.get('Transfer-Encoding'):
            raise ValueError('不支持分块请求')
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= limit:
            raise ValueError('请求为空或超过大小限制')
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError('请求不完整')
        return raw

    def json_body(self):
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            raise ValueError('请求必须使用 application/json')
        data = json.loads(self.body(300000), parse_constant=lambda _: (_ for _ in ()).throw(ValueError('非有限数字')))
        if not isinstance(data, dict):
            raise ValueError('JSON 必须是对象')
        return data

    def dispatch(self):
        path = urlsplit(self.path).path
        assets = {'/': ('index.html', 'text/html; charset=utf-8'), '/app.js': ('app.js', 'text/javascript; charset=utf-8'), '/privacy.js': ('privacy.js', 'text/javascript; charset=utf-8'), '/vault.js': ('vault.js', 'text/javascript; charset=utf-8'), '/style.css': ('style.css', 'text/css; charset=utf-8')}
        if self.command == 'GET' and path == '/health/live':
            return self.reply(200, {'status': 'live'})
        if self.command == 'GET' and path == '/health/ready':
            workflow = self.server.workflow
            ready = bool(workflow.template and workflow.prompts and workflow.prompt_hash)
            if self.server.transcriber.gateway is not None and not self.server.transcriber.model:
                ready = False
            return self.reply(200 if ready else 503, {'status': 'ready' if ready else 'not_ready',
                                                       'extractor': workflow.extractor.model,
                                                       'asr': self.server.transcriber.model or None})
        if self.command == 'GET' and path == '/favicon.ico':
            # Browsers request this automatically; it is not an application resource.
            return self.reply(204, b'', 'image/x-icon')
        if self.command == 'GET' and path in assets:
            file, content_type = assets[path]
            return self.reply(200, (WEB / file).read_bytes(), content_type)
        token = self.headers.get('Authorization', '').removeprefix('Bearer ')
        account = next((a for a in self.server.accounts if hmac.compare_digest(token.encode(), a['token'].encode())), None)
        if account is None:
            return self.reply(401, {'error': '需要有效的医生访问令牌'})
        owner = (account['tenant_id'], account['doctor_id'])
        workflow = self.server.workflow
        if self.command == 'GET' and path == '/api/session':
            return self.reply(200, {k: account[k] for k in ('tenant_id', 'doctor_id', 'doctor_name', 'department')} |
                              {'asr_enabled': self.server.transcriber.gateway is not None,
                               'extractor_mode': 'gateway' if workflow.extractor.gateway else 'labeled'})
        if self.command == 'GET' and path == '/api/referral':
            code = hmac.new(account['token'].encode(), (account['tenant_id'] + ':' + account['doctor_id']).encode(), 'sha256').hexdigest()[:10].upper()
            return self.reply(200, {'code': code, 'points': 0, 'pending_points': 0, 'reward': '好友订阅成功后双方各得 100 点'})
        if self.command == 'GET' and path == '/api/billing/plans':
            return self.reply(200, {'currency': 'CNY', 'plans': [{'id':'pro_monthly','name':'专业版','amount':9900,'points':1000},{'id':'team_monthly','name':'团队版','amount':29900,'points':4000}], 'wechat_pay_ready': bool(os.environ.get('WECHAT_MCHID'))})
        if self.command == 'POST' and path == '/api/billing/orders':
            if not os.environ.get('WECHAT_MCHID'):
                return self.reply(503, {'error':'微信支付尚未配置商户号；推荐分享可先使用，支付通道待配置'})
            return self.reply(501, {'error':'微信支付订单签名适配待接入商户证书'})
        if self.command == 'GET' and path == '/api/drafts':
            return self.reply(200, {'drafts': workflow.store.list(owner)})
        if self.command == 'GET' and path == '/api/audit':
            return self.reply(200, {'events': workflow.store.audit(owner)})
        if self.command == 'POST' and path == '/api/vision/analyze':
            payload = self.json_body()
            image = payload.get('image', '')
            if not isinstance(image, str) or not image.startswith('data:image/') or len(image) > 11_000_000:
                raise ValueError('图片格式无效或超过 8 MB')
            if not os.environ.get('SCRIBE_VISION_URL'):
                return self.reply(503, {'error': 'AI 图片解析尚未配置视觉模型接口，请先配置 SCRIBE_VISION_URL'})
            return self.reply(501, {'error': '视觉模型适配器待配置'})
        if self.command == 'POST' and path == '/api/transcribe':
            mime = self.headers.get('Content-Type', '').split(';')[0]
            if mime not in ('audio/webm', 'audio/ogg', 'audio/mp4', 'audio/wav', 'audio/mpeg'):
                raise ValueError('不支持的音频格式')
            transcript = self.server.transcriber.transcribe(self.body(8_000_000), mime)
            return self.reply(200, {'text': transcript})
        if self.command == 'POST' and path == '/api/drafts':
            payload = self.json_body()
            if 'case_label' not in payload or set(payload) - {'case_label', 'visit_type', 'patient_ref', 'doc_type'}:
                raise ValueError('仅允许病例标签、就诊类型与本机患者标识')
            payload.update(department=account['department'], doctor_name=account['doctor_name'])
            return self.reply(201, workflow.create(owner, payload, self.headers.get('Idempotency-Key')))
        parts = path.strip('/').split('/')
        if len(parts) in (3, 4) and parts[:2] == ['api', 'drafts']:
            draft_id = parts[2]
            if len(parts) == 3:
                if self.command == 'GET':
                    return self.reply(200, workflow.store.get(owner, draft_id))
                if self.command == 'DELETE':
                    workflow.store.delete(owner, draft_id)
                    return self.reply(200, {'deleted': True})
            if len(parts) == 4:
                if self.command == 'POST' and parts[3] in ('extract', 'edit', 'confirm', 'adopt-plan'):
                    result = workflow.mutate(owner, draft_id, self.json_body(), self.headers.get('Idempotency-Key'), parts[3])
                    return self.reply(200, result)
                if self.command == 'GET' and parts[3] == 'export':
                    revision = int(parse_qs(urlsplit(self.path).query).get('revision', ['0'])[0])
                    return self.reply(200, workflow.export(owner, draft_id, revision))
        self.reply(404, {'error': '接口不存在'})

    def handle_request(self):
        try:
            self.dispatch()
        except NotFound as exc:
            self.reply(404, {'error': str(exc)})
        except Conflict as exc:
            self.reply(409, {'error': str(exc)})
        except Blocked as exc:
            self.reply(422, {'error': str(exc)})
        except ProviderError as exc:
            self.reply(502, {'error': str(exc)})
        except (ValueError, TypeError, KeyError) as exc:
            self.reply(400, {'error': str(exc) if isinstance(exc, ValueError) else '请求参数无效'})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            self.reply(500, {'error': '服务处理失败，草稿未确认，请重试'})

    do_GET = do_POST = do_DELETE = handle_request


def load_accounts(path):
    accounts = json.loads(Path(path).read_text())
    if not isinstance(accounts, list) or not accounts:
        raise ValueError('账号配置必须是非空列表')
    tokens = set()
    for account in accounts:
        for key in ('token', 'tenant_id', 'doctor_id', 'doctor_name', 'department'):
            if not isinstance(account.get(key), str) or not account[key].strip():
                raise ValueError(f'账号缺少 {key}')
        if len(account['token']) < 32 or account['token'] in tokens:
            raise ValueError('令牌至少 32 字符且不可重复')
        tokens.add(account['token'])
    return accounts


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--data-dir', type=Path, default=Path('.local/scribe'))
    parser.add_argument('--assets', type=Path)
    parser.add_argument('--accounts', type=Path)
    parser.add_argument('--dashscope-env', type=Path)
    parser.add_argument('--qwen-model', default='qwen3.6-plus')
    parser.add_argument('--dashscope-asr', action='store_true')
    parser.add_argument('--tls-cert', type=Path)
    parser.add_argument('--tls-key', type=Path)
    parser.add_argument('--init-local', action='store_true', help='创建本地开发账号后退出，不覆盖现有文件')
    args = parser.parse_args()
    args.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    accounts_path = args.accounts or args.data_dir / 'accounts.json'
    if args.init_local:
        fd = os.open(accounts_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump([{'token': secrets.token_urlsafe(32), 'tenant_id': 'local', 'doctor_id': 'local-doctor',
                        'doctor_name': '本地测试医生', 'department': '测试科室'}], f, ensure_ascii=False, indent=2)
        print(f'已创建本地开发账号：{accounts_path}。请在本机打开文件获取令牌。')
        return
    def gateway(name):
        url = os.environ.get(f'SCRIBE_{name}_URL')
        return HTTPGateway(url, os.environ.get(f'SCRIBE_{name}_TOKEN', '')) if url else None
    extractor_gateway = gateway('EXTRACTOR')
    if extractor_gateway and not os.environ.get('SCRIBE_EXTRACTOR_MODEL'):
        raise ValueError('配置抽取网关后必须填写 SCRIBE_EXTRACTOR_MODEL')
    extractor_protocol = os.environ.get('SCRIBE_EXTRACTOR_PROTOCOL', 'gateway')
    asr_protocol = os.environ.get('SCRIBE_ASR_PROTOCOL', 'gateway')
    if extractor_protocol not in ('gateway', 'chat_completions') or asr_protocol not in ('gateway', 'audio_transcriptions'):
        raise ValueError('未知的模型或语音接口协议')
    if extractor_protocol == 'chat_completions' and not extractor_gateway:
        raise ValueError('chat_completions 协议需要 SCRIBE_EXTRACTOR_URL')
    extractor_class = ChatExtractor if extractor_protocol == 'chat_completions' else Extractor
    extractor = extractor_class(extractor_gateway, os.environ.get('SCRIBE_EXTRACTOR_MODEL', 'labeled-v1'))
    if args.dashscope_env:
        if extractor_gateway:
            raise ValueError('DashScope 文件配置不可与 SCRIBE_EXTRACTOR_URL 同时使用')
        from .dashscope import extractor_from_file
        extractor = extractor_from_file(args.dashscope_env, args.qwen_model)
    asr_gateway = gateway('ASR')
    if asr_gateway and not os.environ.get('SCRIBE_ASR_MODEL'):
        raise ValueError('配置语音网关后必须填写 SCRIBE_ASR_MODEL')
    if asr_protocol == 'audio_transcriptions' and not asr_gateway:
        raise ValueError('audio_transcriptions 协议需要 SCRIBE_ASR_URL')
    transcriber_class = AudioTranscriber if asr_protocol == 'audio_transcriptions' else Transcriber
    transcriber = transcriber_class(asr_gateway, os.environ.get('SCRIBE_ASR_MODEL', ''))
    if args.dashscope_asr:
        if not args.dashscope_env or asr_gateway:
            raise ValueError('--dashscope-asr 需要 --dashscope-env，且不可与 SCRIBE_ASR_URL 同时配置')
        from .dashscope import DashScopeTranscriber
        transcriber = DashScopeTranscriber(extractor.gateway, 'qwen3-asr-flash')
    assets = args.assets or (Path.cwd() if (Path.cwd() / 'prompts/manifest.json').exists() else Path(sys.prefix) / 'share/unicare-scribe')
    workflow = Workflow(Store(args.data_dir / 'drafts.sqlite3'), assets, extractor)
    server = Server((args.host, args.port), workflow, load_accounts(accounts_path),
                    transcriber)
    if bool(args.tls_cert) != bool(args.tls_key):
        raise ValueError('--tls-cert 和 --tls-key 必须同时提供')
    if args.tls_cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(args.tls_cert, args.tls_key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    print(f'Scribe 正在监听 http://{args.host}:{args.port}；默认无 HIS 通道。')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
