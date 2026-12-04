"""Opt-in ASR smoke test. Supply a non-patient audio file explicitly."""
import argparse
import json
from pathlib import Path
import sys
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/core'))
from unicare_scribe.dashscope import DashScopeTranscriber, extractor_from_file
from unicare_scribe.providers import ProviderError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('audio', type=Path)
    parser.add_argument('--expect', help='Expected phrase for a synthetic or public fixture')
    parser.add_argument('--service', help='Local workbench base URL; uses the local test account')
    args = parser.parse_args()
    mime = {'.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.webm': 'audio/webm',
            '.ogg': 'audio/ogg', '.mp4': 'audio/mp4', '.m4a': 'audio/mp4'}.get(args.audio.suffix.lower())
    if not mime or not 0 < args.audio.stat().st_size <= 8_000_000:
        parser.error('unsupported format or size')
    if args.service:
        parsed = urlsplit(args.service)
        if parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost') or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/'):
            parser.error('--service must be a local HTTP base URL')
    else:
        extractor = extractor_from_file(ROOT / '.local/scribe/dashscope.env')
        asr = DashScopeTranscriber(extractor.gateway, 'qwen3-asr-flash')
    started = time.monotonic()
    try:
        if args.service:
            account = json.loads((ROOT / '.local/scribe/accounts.json').read_text())[0]
            request = Request(args.service.rstrip('/') + '/api/transcribe', data=args.audio.read_bytes(),
                              headers={'Authorization': 'Bearer ' + account['token'], 'Content-Type': mime})
            with urlopen(request, timeout=70) as response:
                result = json.load(response)['text']
        else:
            result = asr.transcribe(args.audio.read_bytes(), mime)
    except (ProviderError, HTTPError, URLError) as exc:
        cause = exc.__cause__ if isinstance(exc, ProviderError) else exc
        print('ASR failed:', type(cause).__name__, 'HTTP status:', getattr(cause, 'code', None))
        return 1
    print('Route:', 'workbench HTTP' if args.service else 'direct qwen3-asr-flash', 'elapsed seconds:', round(time.monotonic()-started, 2),
          'transcript characters:', len(result))
    if args.expect:
        matched = args.expect in result
        print('Expected phrase found:', matched)
        return 0 if matched else 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
