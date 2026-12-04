#!/usr/bin/env python3
"""边说边转 technical validation: stream one WAV (16 kHz mono 16-bit, non-patient audio) to
qwen3-asr-flash-realtime at real-time pace, and transcribe the same file with the batch qwen3-asr-flash used today.

Prints, for the doctor-facing decision:
  - wait after the doctor stops: realtime (last audio chunk → final)  vs  batch (whole file → result)
  - time to the first live partial
  - both transcripts and their character similarity (verbatim differences matter: batch runs with ITN off)

Key: DASHSCOPE_API_KEY, or the existing .local/scribe/dashscope.env (0600). Nothing is stored.
  python scripts/smoke_dashscope_realtime.py sample.wav [--context "阿莫西林、上呼吸道感染"] [--speed 1]
"""
import argparse
import difflib
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/core'))
from unicare_scribe.adapters.capture.wav import inspect_wav
from unicare_scribe.adapters.transcription.compatible import CompatibleTranscriber
from unicare_scribe.adapters.transcription.realtime import RealtimeTranscriber

CHUNK_MS = 100


def api_key():
    if os.environ.get('DASHSCOPE_API_KEY'):
        return os.environ['DASHSCOPE_API_KEY']
    from unicare_scribe.dashscope import extractor_from_file
    return extractor_from_file(ROOT / '.local/scribe/dashscope.env').gateway.token


def pcm_frames(wav):
    info = inspect_wav(wav)
    if info['sample_rate'] != 16000:
        raise SystemExit('need 16 kHz mono 16-bit WAV (ffmpeg -i in -ar 16000 -ac 1 -sample_fmt s16 out.wav)')
    data = wav[wav.index(b'data') + 8:]
    step = 16000 * 2 * CHUNK_MS // 1000
    return [data[i:i + step] for i in range(0, len(data), step)], info['duration_ms']


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('audio', type=Path)
    p.add_argument('--context', default='', help='hotword context (same idea as habit memory)')
    p.add_argument('--speed', type=float, default=1.0, help='1 = real time; 0 = as fast as possible')
    p.add_argument('--endpoint', default=os.environ.get('SCRIBE_ASR_REALTIME_URL', 'wss://dashscope.aliyuncs.com/api-ws/v1/realtime'))
    p.add_argument('--model', default='qwen3-asr-flash-realtime')
    p.add_argument('--batch-endpoint', default=os.environ.get('SCRIBE_ASR_BASE_URL', 'https://dashscope.aliyuncs.com/compatible-mode/v1'))
    p.add_argument('--skip-batch', action='store_true')
    a = p.parse_args()
    wav = a.audio.read_bytes(); frames, duration = pcm_frames(wav); key = api_key()

    print(f'音频 {duration / 1000:.1f} 秒，{len(frames)} 块 × {CHUNK_MS} ms')
    last = ['']
    def partial(text):
        if text != last[0]:
            last[0] = text; print(f'  … {text[-60:]}', flush=True)
    rt = RealtimeTranscriber(endpoint=a.endpoint, model=a.model, api_key=key)
    t0 = time.monotonic(); session = rt.session(context=a.context or None, on_partial=partial)
    for frame in frames:
        session.send(frame)
        if a.speed: time.sleep(CHUNK_MS / 1000 / a.speed)
    stopped = time.monotonic(); realtime = session.finish(); done = time.monotonic()
    first = (session.first_partial_at - t0) if session.first_partial_at else None
    print(f'\n[实时] 停止后等待 {done - stopped:.2f} 秒；首个实时文字 {first:.2f} 秒' if first is not None else f'\n[实时] 停止后等待 {done - stopped:.2f} 秒')
    print('[实时] ' + realtime)

    if not a.skip_batch:
        batch = CompatibleTranscriber(endpoint=a.batch_endpoint, model='qwen3-asr-flash', api_key=key, timeout=60)
        b0 = time.monotonic(); text = batch.transcribe(wav, mime='audio/wav', context=a.context or None); b1 = time.monotonic()
        print(f'\n[整段] 停止后等待 {b1 - b0:.2f} 秒（不含上传；当前流程另有上传与排队）')
        print('[整段] ' + text)
        ratio = difflib.SequenceMatcher(None, realtime, text, autojunk=False).ratio()
        print(f'\n两者字符相似度 {ratio:.1%}')


if __name__ == '__main__':
    main()
