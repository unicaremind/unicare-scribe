"""Explicit local extraction, or a bounded JSON HTTP adapter to a model/ASR gateway.

The local adapter parses labeled dictation only; it is not an LLM or ASR simulator.
Remote gateway protocol is documented in docs/RUNNING.md.
"""
from __future__ import annotations

import base64
import json
import re
import secrets
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler


class ProviderError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HTTPGateway:
    def __init__(self, url: str, token: str = '', timeout: float = 30):
        parsed = urlsplit(url)
        if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in ('localhost', '127.0.0.1', '::1')):
            raise ValueError('网关必须使用 HTTPS，本机开发可用 HTTP')
        if parsed.username or parsed.password or parsed.fragment:
            raise ValueError('网关 URL 不得包含凭据或 fragment')
        self.url, self.token, self.timeout = url, token, timeout

    def call(self, payload: dict) -> dict:
        return self.request(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(), 'application/json')

    def request(self, body: bytes, content_type: str) -> dict:
        headers = {'Content-Type': content_type}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        request = Request(self.url, data=body, headers=headers)
        try:
            with build_opener(NoRedirect()).open(request, timeout=self.timeout) as response:
                raw = response.read(1_000_001)
            if len(raw) > 1_000_000:
                raise ValueError('response too large')
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError('invalid response')
            return result
        except Exception as exc:
            # Do not propagate provider response bodies or credentials into user errors/logs.
            raise ProviderError('外部服务失败；草稿未被覆盖，可重试或手动填写') from exc


class Extractor:
    def __init__(self, gateway: HTTPGateway | None = None, model: str = 'labeled-v1'):
        self.gateway, self.model = gateway, model

    def extract(self, segments: list[dict], fields: dict, prompt: str) -> list[dict]:
        if self.gateway:
            result = self.gateway.call({'operation': 'extract', 'model': self.model,
                                        'instructions': prompt, 'fields': fields, 'segments': segments})
            patches = result.get('patches')
            if not isinstance(patches, list) or len(patches) > 100:
                raise ProviderError('抽取服务未返回有效 patch 列表')
            return patches
        aliases = {spec.get('label', key): key for key, spec in fields.items()
                   if 'transcribed' in spec.get('source_policy', [])}
        aliases.update({'处理意见': 'plan', '体格检查': 'physical_exam'})
        pattern = re.compile(r'(' + '|'.join(re.escape(x) for x in sorted(aliases, key=len, reverse=True)) + r')[：:]')
        patches = []
        for segment in segments:
            text = segment['text']
            matches = list(pattern.finditer(text))
            for i, match in enumerate(matches):
                key = aliases[match[1]]
                value = text[match.end():matches[i + 1].start() if i + 1 < len(matches) else len(text)].strip(' \n。；;')
                if not value or fields[key].get('type') not in ('text', 'object'):
                    continue
                if key == 'diagnosis':
                    value = {'primary': value, 'others': []}
                patches.append({'field': key, 'value': value, 'evidence': [segment['segment_id']], 'confidence': None})
        return patches


class Transcriber:
    def __init__(self, gateway: HTTPGateway | None = None, model: str = ''):
        self.gateway, self.model = gateway, model

    def transcribe(self, audio: bytes, mime: str) -> str:
        if not self.gateway:
            raise ProviderError('尚未配置语音服务；请粘贴转写或直接填写字段')
        result = self.gateway.call({'operation': 'transcribe', 'model': self.model,
                                    'mime_type': mime, 'audio_base64': base64.b64encode(audio).decode()})
        text = result.get('text')
        if not isinstance(text, str) or not text.strip() or len(text) > 20000:
            raise ProviderError('语音服务未返回有效最终转写')
        return text


class ChatExtractor(Extractor):
    """Chat Completions wire protocol; the deployment chooses endpoint and model."""
    def __init__(self, gateway=None, model='labeled-v1', *, enable_thinking=None):
        super().__init__(gateway, model)
        if enable_thinking is not None and type(enable_thinking) is not bool:
            raise ValueError('enable_thinking must be boolean')
        self.request_options = {} if enable_thinking is None else {'enable_thinking': enable_thinking}

    def extract(self, segments: list[dict], fields: dict, prompt: str) -> list[dict]:
        if self.gateway is None:
            raise ProviderError('未配置模型接口')
        result = self.gateway.call({
            'model': self.model,
            'messages': [
                {'role': 'system', 'content': prompt + '\n字段契约：\n' + json.dumps(fields, ensure_ascii=False)},
                {'role': 'user', 'content': json.dumps({'segments': segments}, ensure_ascii=False)},
            ],
            'stream': False,
            **self.request_options,
        })
        try:
            choice = result['choices'][0]
            if choice.get('finish_reason') != 'stop':
                raise ValueError('incomplete generation')
            content = choice['message']['content']
            if self.request_options.get('enable_thinking') is False and isinstance(content, str):
                fenced = re.fullmatch(r'\s*```(?:json)?\s*\n(.*?)\n```\s*', content, re.DOTALL)
                if fenced:
                    content = fenced.group(1)
            patches = json.loads(content)
            if not isinstance(patches, list) or len(patches) > 100:
                raise ValueError('invalid patches')
            return patches
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            raise ProviderError('模型未返回完整的 JSON patch 数组；草稿未被覆盖') from exc


class AudioTranscriber(Transcriber):
    """Audio Transcriptions multipart wire protocol; audio never goes to disk."""
    def transcribe(self, audio: bytes, mime: str) -> str:
        if self.gateway is None:
            raise ProviderError('未配置语音接口')
        boundary = 'scribe-' + secrets.token_hex(16)
        extensions = {'audio/webm': 'webm', 'audio/ogg': 'ogg', 'audio/mp4': 'mp4', 'audio/wav': 'wav', 'audio/mpeg': 'mp3'}
        if mime not in extensions:
            raise ProviderError('不支持的音频格式')
        parts = []
        for name, value in (('model', self.model), ('response_format', 'json')):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="dictation.{extensions[mime]}"\r\nContent-Type: {mime}\r\n\r\n'.encode())
        parts.extend([audio, f'\r\n--{boundary}--\r\n'.encode()])
        result = self.gateway.request(b''.join(parts), 'multipart/form-data; boundary=' + boundary)
        transcript = result.get('text')
        if not isinstance(transcript, str) or not transcript.strip() or len(transcript) > 20000:
            raise ProviderError('语音接口未返回有效最终转写')
        return transcript
