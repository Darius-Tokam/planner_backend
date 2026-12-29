from unittest.mock import Mock, patch
from uuid import uuid4

import requests
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from core.models import Conversation
from services.agent_runtime import capabilities, store, web_search
from services.agent_runtime.admission import admit
from services.agent_runtime.engine import CORE_TOOLS
from services.agent_runtime.policy import EFFECTS
from services.agent_runtime.tools import execute_call


@override_settings(SERPER_API_KEY='test-only')
class WebSearchTests(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('search-test')
        self.user.profile.ai_consent_at = timezone.now()
        self.user.profile.save()
        self.run = admit(self.user, Conversation.objects.create(user=self.user).pk, uuid4(),
                         'Une question publique', 'web')
        http = patch('services.agent_runtime.web_search.requests.post')
        self.post = http.start()
        self.addCleanup(http.stop)

    def search(self, query='bibliothèque Saguenay', call=None):
        return execute_call(self.run.pk, call or str(uuid4()), 'search_web', {'query': query})

    def test_key_only_in_header_bounded_results_and_safe_restored_sources(self):
        self.assertIn('search_web', CORE_TOOLS)
        self.assertNotIn('search_web', EFFECTS)
        self.assertTrue(capabilities.available('search_web', capabilities.snapshot(self.user)))
        def lookup(url, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(url, 'https://google.serper.dev/search')
            self.assertEqual(kwargs['headers']['X-API-KEY'], 'test-only')
            self.assertEqual(kwargs['json'], {'q': 'bibliothèque Saguenay', 'gl': 'ca', 'hl': 'fr', 'num': 5})
            self.assertFalse(kwargs['allow_redirects'])
            rows = [{'title': 'Horaires', 'snippet': 'Extrait ' * 500, 'link': 'https://ville.saguenay.ca/horaire'}]
            rows.extend([{'title': 'Autre', 'link': f'https://example.org/{n}'} for n in range(10)])
            return Mock(status_code=200, json=lambda: {'organic': rows})
        self.post.side_effect = lookup
        result = self.search(call='unique')
        self.assertEqual(result, self.search(call='unique'))
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(len(result['data']['results']), 5)
        self.assertLessEqual(len(result['data']['results'][0]['snippet']), 420)
        saved = store.history_metadata(self.run)['runtime_receipts'][result['operation_id']]
        self.assertEqual(saved, store.public_card(result))
        self.assertEqual(saved['web_sources'][0],
                         {'title': 'Horaires', 'url': 'https://ville.saguenay.ca/horaire'})
        for field in ('snippet', 'bibliothèque', 'test-only', 'receipt'):
            self.assertNotIn(field, str(saved))

    @override_settings(SERPER_API_KEY='')
    def test_missing_key_hides_tool_and_blocks_direct_execution(self):
        self.assertFalse(capabilities.available('search_web', capabilities.snapshot(self.user)))
        self.assertEqual(self.search()['outcome'], 'unavailable')
        self.post.assert_not_called()

    def test_rejects_sensitive_input_and_revoked_consent(self):
        for query in ('nom@example.org', 'https://example.org/?token=private', '418 555 1234', ' ', 'x'*221):
            self.assertEqual(self.search(query)['cause'], 'invalid_arguments')
        self.user.profile.ai_consent_at = None
        self.user.profile.save()
        self.assertEqual(self.search()['cause'], 'access_denied')
        self.post.assert_not_called()

    def test_no_redirects_or_unsafe_sources_and_distinct_empty_state(self):
        invalid = ['javascript:alert(1)', 'file:///a', 'https://127.0.0.1/a', 'https://site.internal/',
                   'https://name:password@example.com/', 'https://[', 'https://localhost/', 'https://a.ca:8000']
        self.post.return_value = Mock(status_code=200, json=lambda: {
            'organic': [{'link': url, 'title': 'Invalide'} for url in invalid]})
        result = self.search()
        self.assertEqual(result['outcome'], 'empty')
        self.assertNotIn('web_sources', store.public_card(result))
        valid = [{'title': 'Page', 'link': 'https://example.org/' + suffix} for suffix in ('#un', '#deux')]
        self.assertEqual(len(web_search._results(valid)), 1)

    def test_provider_failure_and_run_budget(self):
        self.post.side_effect = [requests.Timeout('secret debug string'), Mock(status_code=429),
                                 Mock(status_code=200, json=lambda: {'unexpected': []})]
        for expected in ['search_unavailable', 'search_limit', 'search_unavailable', 'search_limit']:
            result = self.search(query='sujet ' + str(uuid4())[:7])
            self.assertEqual(result['cause'], expected)
            self.assertEqual(result['outcome'], 'unavailable')
            self.assertNotIn('secret debug string', str(result))
        self.assertEqual(self.post.call_count, 3)
