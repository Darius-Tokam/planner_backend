"""Regression checks for the OpenAI migration. No paid calls."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase, override_settings
from openai.types.completion_usage import CompletionUsage
from openai.types.chat import ChatCompletionChunk

from services.agent_v2 import modeles, lecture
from services.llm import get_provider
from services.llm.openai_chat import PlannerStream, PlannerChatModel


@override_settings(LLM_PROVIDER='openai', OPENAI_MODEL='gpt-5.5',
                   OPENAI_API_KEY='test-openai-only', DEEPSEEK_API_KEY='test-old-provider',
                   PLANNER_RUNTIME_MODEL='deepseek-flash', GEMINI_API_KEY='', ANTHROPIC_API_KEY='')
class OpenAIPlannerTests(SimpleTestCase):
    def test_local_file_is_ignored_in_tests_and_must_contain_one_key(self):
        from planner import settings
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'key.txt'
            fake = 'sk-' + 'x' * 40
            path.write_text('key: ' + fake, encoding='utf-8')
            with patch.dict('os.environ', OPENAI_API_KEY='', OPENAI_API_KEY_FILE=str(path)):
                self.assertEqual(settings._openai_key(), '')
                with patch.object(settings, '_EN_TEST', False):
                    self.assertEqual(settings._openai_key(), fake)
                    path.write_text(fake + '\n' + fake, encoding='utf-8')
                    with self.assertRaises(ImproperlyConfigured):
                        settings._openai_key()

    def test_both_engines_and_reader_target_openai_only(self):
        async def check():
            async with lecture._modele('gpt-5.5') as reader:
                for model in (modeles.modele_planner(runtime=True), modeles._chaine(), reader):
                    try:
                        self.assertEqual(model.model_name, 'gpt-5.5')
                        self.assertEqual(model.system, 'openai')
                        self.assertEqual(model.client.base_url.host, 'api.openai.com')
                        self.assertEqual(model.client.api_key, 'test-openai-only')
                        self.assertEqual(model.settings['openai_reasoning_effort'], 'none')
                        self.assertNotIn('extra_body', model.settings)
                        self.assertFalse(model.settings['openai_store'])
                    finally:
                        if model is not reader:
                            await modeles.fermer_modele(model)
            self.assertTrue(reader.client.is_closed())
        async_to_sync(check)()

    @override_settings(OPENAI_API_KEY='')
    def test_missing_key_fails_before_any_external_call(self):
        with self.assertRaisesRegex(RuntimeError, 'OPENAI_API_KEY'):
            modeles.modele_planner(runtime=True)
        self.assertFalse(get_provider('deepseek').is_available())

    def test_stream_usage_from_final_chunk_only(self):
        chunk = ChatCompletionChunk(id='t', model='gpt-5.5', created=1, choices=[],
                                    object='chat.completion.chunk')
        self.assertEqual(PlannerStream._map_usage(None, chunk).total_tokens, 0)
        chunk.usage = CompletionUsage(prompt_tokens=2050, completion_tokens=17, total_tokens=2067,
            prompt_tokens_details={'cached_tokens': 1024, 'audio_tokens': 0},
            completion_tokens_details={'reasoning_tokens': 0, 'audio_tokens': 0})
        for cls in (PlannerStream, PlannerChatModel):
            usage = cls._map_usage(None, chunk)
            self.assertEqual((usage.input_tokens, usage.output_tokens, usage.cache_read_tokens,
                              usage.total_tokens), (2050, 17, 1024, 2067))

    @patch('services.llm.openai_chat.OpenAI')
    def test_legacy_document_provider_keeps_new_credentials_on_openai(self, client):
        provider = get_provider('deepseek')
        self.assertEqual(provider.name, 'openai')
        self.assertEqual(client.call_args.kwargs['base_url'], 'https://api.openai.com/v1')
        request = provider._request_kwargs([], None, stream=True)
        self.assertNotIn('temperature', request)
        self.assertNotIn('extra_body', request)
        self.assertEqual(request['reasoning_effort'], 'none')
        self.assertIn('max_completion_tokens', request)
        self.assertEqual(request['stream_options'], {'include_usage': True})
