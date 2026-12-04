import tempfile
import unittest
from unittest.mock import Mock
from pathlib import Path

import _bootstrap
from unicare_scribe.dashscope import ENDPOINT, extractor_from_file, DashScopeTranscriber
from unicare_scribe.providers import ChatExtractor, ProviderError


class DashScopeConfigTests(unittest.TestCase):
    def test_non_thinking_request_and_single_fence(self):
        gateway = Mock()
        gateway.call.return_value = {'choices': [{'finish_reason': 'stop', 'message': {'content': '```json\n[]\n```'}}]}
        extractor = ChatExtractor(gateway, 'qwen3.6-plus', enable_thinking=False)
        self.assertEqual(extractor.extract([], {}, 'rules'), [])
        self.assertIs(gateway.call.call_args.args[0]['enable_thinking'], False)
        gateway.call.return_value['choices'][0]['message']['content'] = 'Explanation\n```json\n[]\n```'
        with self.assertRaises(ProviderError):
            extractor.extract([], {}, 'rules')

    def test_asr_base64_and_incomplete_response(self):
        gateway = Mock()
        gateway.call.return_value = {'choices': [{'finish_reason': 'stop', 'message': {'content': '咳嗽三天'}}]}
        asr = DashScopeTranscriber(gateway, 'qwen3-asr-flash')
        self.assertEqual(asr.transcribe(b'audio', 'audio/webm'), '咳嗽三天')
        payload = gateway.call.call_args.args[0]
        self.assertEqual(payload['messages'][0]['content'][0]['input_audio']['data'], 'data:audio/webm;base64,YXVkaW8=')
        self.assertIs(payload['asr_options']['enable_itn'], False)
        gateway.call.return_value['choices'][0]['finish_reason'] = 'length'
        with self.assertRaises(ProviderError):
            asr.transcribe(b'audio', 'audio/webm')

    def test_native_key_preferred_and_no_shell_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'credentials.env'
            path.write_text("VAULT_LLM_API_KEY='llm-test'\nVAULT_DASHSCOPE_API_KEY='native-test'\nIGNORED=$(exit 1)\n")
            path.chmod(0o600)
            extractor = extractor_from_file(path)
            self.assertEqual(extractor.gateway.token, 'native-test')
            self.assertEqual(extractor.gateway.url, ENDPOINT)
            self.assertEqual(extractor.model, 'qwen3.6-plus')
            self.assertEqual(extractor.request_options, {'enable_thinking': False})
            path.write_text('VAULT_LLM_API_KEY=llm-test\n')
            self.assertEqual(extractor_from_file(path).gateway.token, 'llm-test')

    def test_bad_credentials_fail_without_disclosing_contents(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'credentials.env'
            path.write_text('VAULT_LLM_API_KEY="secret-test\n')
            path.chmod(0o600)
            with self.assertRaises(ValueError) as result:
                extractor_from_file(path)
            self.assertNotIn('secret-test', str(result.exception))
            path.write_text('VAULT_LLM_API_KEY=test\n')
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                extractor_from_file(path)
