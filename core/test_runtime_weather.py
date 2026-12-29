from datetime import datetime, timezone as tz
from unittest.mock import Mock, patch
from uuid import uuid4

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from core.models import Conversation
from services.agent_runtime import store, weather
from services.agent_runtime.admission import admit
from services.agent_runtime.engine import CORE_TOOLS
from services.agent_runtime.policy import EFFECTS
from services.agent_runtime.tools import execute_call


def station(code, name):
    return {'id': code, 'properties': {'name': {'fr': name, 'en': name}}}


def response(data):
    return Mock(status_code=200, json=Mock(return_value=data))


class WeatherTests(TransactionTestCase):
    def setUp(self):
        user = get_user_model().objects.create_user('weather-reader')
        user.profile.ai_consent_at = timezone.now()
        user.profile.save()
        self.run = admit(user, Conversation.objects.create(user=user).pk, uuid4(), 'Météo', 'weather')
        self.now = datetime(2027, 1, 2, 4, 30, tzinfo=tz.utc)
        self.cities = {'numberMatched': 3, 'features': [
            station('qc-147', 'Montréal'), station('on-12', 'Windsor'), station('ns-5', 'Windsor')]}
        self.forecast = {
            'identifier': 'qc-147', 'name': {'fr': 'Montréal'},
            'currentConditions': {'timestamp': {'fr': '2027-01-02T04:00:00Z'},
                                  'temperature': {'value': {'fr': 0}}},
            'forecastGroup': {'timestamp': {'fr': '2027-01-02T00:00:00Z'}, 'forecasts': [
                {'period': {'textForecastName': {'fr': 'Samedi'}}, 'textSummary': {'fr': 'Neige.'}}]},
            'hourlyForecastGroup': {'timestamp': {'fr': '2027-01-02T03:00:00Z'}, 'hourlyForecasts': [
                {'timestamp': '2027-01-02T04:00:00Z', 'temperature': {'value': {'fr': -5}}},
                {'timestamp': '2027-01-02T05:00:00Z', 'lop': {'value': {'fr': 0}}}]},
            'warnings': [
                {'description': {'fr': 'Expirée'}, 'expiryTime': {'fr': '2027-01-02T04:00:00Z'}},
                {'description': {'fr': 'Neige'}, 'expiryTime': {'fr': '2027-01-02T08:00:00Z'}}],
        }
        cache.clear()
        self.addCleanup(cache.clear)
        get = patch('services.agent_runtime.weather.requests.get')
        self.get = get.start()
        self.addCleanup(get.stop)
        clock = patch('services.agent_runtime.weather.timezone.now', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def lookup(self, city='Montreal', **kwargs):
        return execute_call(self.run.pk, str(uuid4()), 'get_weather', {'city': city, **kwargs})

    def test_live_and_saved_results_are_read_only_and_do_not_expose_arguments(self):
        self.assertIn(weather.NAME, CORE_TOOLS)
        self.assertNotIn(weather.NAME, EFFECTS)
        def request(url, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            self.assertNotIn('Montreal', str(kwargs))
            if url == weather.URL:
                return response(self.cities)
            self.assertEqual(url, weather.URL + '/qc-147')
            return response({'properties': self.forecast})
        self.get.side_effect = request
        result = self.lookup(province='qc')
        self.assertTrue(result['success'], result)
        self.assertEqual(result['data']['observation']['temp_c'], 0)
        self.assertEqual(result['data']['forecast'][0]['summary'], 'Neige.')
        self.assertEqual([a['title'] for a in result['data']['active_alerts']], ['Neige'])
        saved = store.history_metadata(self.run)['runtime_receipts'][result['operation_id']]
        self.assertEqual(saved, store.public_card(result))
        self.assertEqual(saved['weather_source'], 'eccc')
        self.assertNotIn('data', saved)
        self.assertNotIn('receipt', saved)
        hourly = self.lookup(view='hourly')['data']['hourly']
        self.assertEqual(hourly, [{'at': '2027-01-02T00:00-05:00', 'precipitation_probability_pct': 0}])
        current = self.lookup(view='current')['data']
        self.assertNotIn('forecast', current)
        self.assertEqual(self.get.call_count, 2)

    def test_ambiguous_or_unknown_city_does_not_select_a_station(self):
        self.get.return_value = response(self.cities)
        result = self.lookup('Windsor')
        self.assertEqual(result['cause'], 'ambiguous_place')
        self.assertEqual(result['data']['choices'], ['Windsor, ON', 'Windsor, NS'])
        self.assertEqual(self.lookup('Windsor', province='QC')['outcome'], 'empty')
        self.assertEqual(self.get.call_count, 1)

    def test_connection_timeout_uses_public_relay_and_reuses_it_for_the_station(self):
        self.get.side_effect = [requests.ConnectTimeout(), response(self.cities),
                                response({'properties': self.forecast})]
        result = self.lookup(province='QC')
        self.assertTrue(result['success'])
        self.assertEqual([c.args[0] for c in self.get.call_args_list],
                         [weather.URL, weather.RELAY + 'cities', weather.RELAY + 'qc-147'])
        for c in self.get.call_args_list[1:]:
            self.assertIsNone(c.kwargs['params'])
            self.assertFalse(c.kwargs['allow_redirects'])
        self.assertEqual(store.public_card(result)['weather_source'], 'eccc')

    def test_down_relay_tries_direct_again_and_does_not_accept_other_stations(self):
        cache.set(weather.PREFER_RELAY, True)
        self.get.side_effect = [Mock(status_code=502), response(self.cities),
                                response({'properties': {**self.forecast, 'identifier': 'qc-166'}})]
        self.assertEqual(self.lookup()['cause'], 'weather_unavailable')
        self.assertEqual([c.args[0] for c in self.get.call_args_list],
                         [weather.RELAY + 'cities', weather.URL, weather.URL + '/qc-147'])

    def test_rate_limit_does_not_trigger_another_request(self):
        self.get.return_value = Mock(status_code=429)
        self.assertEqual(self.lookup()['cause'], 'weather_unavailable')
        self.assertEqual(self.get.call_count, 1)

    def test_unavailable_provider_replays_without_secrets_or_extra_requests(self):
        self.get.side_effect = requests.Timeout('private debug string')
        first = execute_call(self.run.pk, 'call', weather.NAME, {'city': 'Montréal'})
        self.assertNotIn('private debug string', str(first))
        self.assertEqual(first['outcome'], 'unavailable')
        self.assertNotIn('weather_source', store.public_card(first))
        self.assertEqual(execute_call(self.run.pk, 'call', weather.NAME, {'city': 'Montréal'}), first)
        self.assertEqual(self.get.call_count, 2)

    def test_missing_or_stale_forecasts_are_not_substituted_with_current_data(self):
        self.forecast['forecastGroup']['timestamp']['fr'] = '2026-12-20T00:00:00Z'
        self.forecast.pop('hourlyForecastGroup')
        self.get.side_effect = [response(self.cities), response({'properties': self.forecast})]
        for view in ('hourly', 'forecast'):
            self.assertEqual(self.lookup(view=view)['cause'], 'weather_unavailable')

    def test_invalid_or_revoked_requests_never_reach_the_provider(self):
        self.assertEqual(self.lookup('  ')['cause'], 'invalid_arguments')
        self.assertEqual(self.lookup(view='year')['cause'], 'invalid_arguments')
        self.run.user.profile.ai_consent_at = None
        self.run.user.profile.save()
        self.assertEqual(self.lookup()['cause'], 'access_denied')
        self.get.assert_not_called()
