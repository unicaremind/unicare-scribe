"""Explicit DashScope setup; parse credentials without executing an env file."""
from pathlib import Path
import base64
import shlex

from .providers import ChatExtractor, HTTPGateway, Transcriber, ProviderError

ENDPOINT = 'https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions'


def extractor_from_file(path: Path, model: str = 'qwen3.6-plus') -> ChatExtractor:
    path = Path(path)
    if path.stat().st_mode & 0o077:
        raise ValueError('DashScope 密钥文件必须限制为仅当前用户访问（0600）')
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip().removeprefix('export ')
        if not line or line.startswith('#') or '=' not in line:
            continue
        name, raw = line.split('=', 1)
        if name.strip() not in ('VAULT_LLM_API_KEY', 'VAULT_DASHSCOPE_API_KEY'):
            continue
        try:
            parts = shlex.split(raw, comments=True)
        except ValueError:
            raise ValueError('DashScope 密钥文件格式无效') from None
        if len(parts) != 1:
            raise ValueError('DashScope 密钥文件格式无效')
        values[name.strip()] = parts[0]
    key = values.get('VAULT_DASHSCOPE_API_KEY') or values.get('VAULT_LLM_API_KEY')
    if not key or key.startswith('${') or any(c in key for c in '\r\n'):
        raise ValueError('缺少有效的 DashScope 密钥')
    if not model.strip():
        raise ValueError('千问模型名称不能为空')
    return ChatExtractor(HTTPGateway(ENDPOINT, key, timeout=60), model, enable_thinking=False)


class DashScopeTranscriber(Transcriber):
    """Synchronous Qwen ASR; audio stays in memory, no public file URL needed."""
    def transcribe(self, audio: bytes, mime: str) -> str:
        if mime not in ('audio/webm', 'audio/ogg', 'audio/mp4', 'audio/wav', 'audio/mpeg'):
            raise ProviderError('不支持的音频格式')
        if not audio or len(audio) > 8_000_000:
            raise ProviderError('音频为空或超过大小限制')
        result = self.gateway.call({
            'model': self.model,
            'messages': [{'role': 'user', 'content': [{'type': 'input_audio',
                'input_audio': {'data': 'data:' + mime + ';base64,' + base64.b64encode(audio).decode()}}]}],
            'stream': False, 'asr_options': {'enable_itn': False},
        })
        try:
            choice = result['choices'][0]
            text = choice['message']['content']
            if choice.get('finish_reason') != 'stop' or not isinstance(text, str) or not text.strip() or len(text) > 20000:
                raise ValueError('invalid transcription')
            return text
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            raise ProviderError('千问语音未返回完整有效的转写，可重试') from exc
