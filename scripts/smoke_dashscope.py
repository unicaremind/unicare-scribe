"""Opt-in real model smoke test using fictional text and temporary storage."""
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/core'))
from unicare_scribe.dashscope import extractor_from_file
from unicare_scribe.providers import ProviderError
from unicare_scribe.storage import Store
from unicare_scribe.workflow import Workflow


def main():
    extractor = extractor_from_file(ROOT / '.local/scribe/dashscope.env')
    with tempfile.TemporaryDirectory(prefix='scribe-qwen-') as directory:
        flow = Workflow(Store(Path(directory) / 'drafts.sqlite3'), ROOT, extractor)
        owner = ('synthetic-test', 'test-doctor')
        record = flow.create(owner, {'case_label': '仿真验证', 'department': '测试科室', 'doctor_name': '测试医生'}, 'create')
        started = time.monotonic()
        try:
            record = flow.mutate(owner, record['draft_id'], {'revision': 1, 'text':
                '主诉：咳嗽三天。现病史：咳嗽三天，伴黄痰，没有发热。查体：双肺呼吸音粗。诊断：急性支气管炎。处置：一周后复诊。'}, 'extract', 'extract')
        except ProviderError as exc:
            cause = exc.__cause__
            print('Model request failed:', type(cause).__name__, 'HTTP status:', getattr(cause, 'code', None))
            content = getattr(cause, 'doc', '')
            if content:
                print('Response format: fenced=', content.lstrip().startswith('```'), 'characters=', len(content))
            return 1
        print('Model:', extractor.model, 'elapsed seconds:', round(time.monotonic()-started, 2))
        print('Accepted fields:', ', '.join(record['fields']))
        print('Rejected fields:', [item['field'] for item in record['rejected']])
        blocking = [item['rule_id'] for item in record['findings'] if item['severity'] == 'blocking']
        print('Blocking rules:', blocking)
        if blocking or record['rejected']:
            return 2
        record = flow.mutate(owner, record['draft_id'], {'revision': record['revision'], 'reviewed': True}, 'confirm', 'confirm')
        result = flow.export(owner, record['draft_id'], record['revision'])
        print('Confirmed export:', len(result['body_text']), 'characters; temporary data removed on exit.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
