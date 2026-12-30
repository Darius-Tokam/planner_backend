"""Account-scoped prerequisites. Never expose credentials or coordinates to the agent."""
from django.conf import settings
from django.db.models import Exists, Value

from core.models import UserPlace
from courriels.access import READABLE
from courriels.models import Connection
from services import routing
from services.notification_delivery import has_device


# Only restrict direct actions without a useful fallback. Status/connection
# cards must remain reachable even when the corresponding service is offline.
REQUIREMENTS = {
    'search_web': 'web_search',
    'lookup_places': 'place_lookup',
    'estimate_trip': 'confirmed_places',
    'search_mail': 'mail_readable', 'search_mail_sources': 'mail_readable',
    'list_mail_proposals': 'mail_readable', 'read_mail_evidence': 'mail_readable',
    'explain_mail_action': 'mail_readable', 'revise_mail_proposal': 'mail_readable',
    'preview_mail_rule': 'mail_readable',
}


def available(name, flags):
    if name == 'estimate_trip' and flags.get('trip_lookup'):
        return True
    key = REQUIREMENTS.get(name)
    return key is None or flags.get(key) is not False


def snapshot(user):
    """Advisory state, refreshed on resume. The executor still checks access live."""
    places = UserPlace.objects.filter(user=user, confirmed=True)
    boxes = Connection.objects.filter(user=user, state__in=READABLE, consent_at__isnull=False)
    flags = user._meta.model.objects.filter(pk=user.pk).values(
        confirmed_places=Exists(places),
        mail_readable=Value(False) if user.profile.is_anonymous else Exists(boxes),
    ).get()
    aws = routing.enabled()
    drive, walk = bool(routing.osrm_url('drive')), bool(routing.osrm_url('walk'))
    return {
        **flags, 'push_device': has_device(user), 'profile_address_lookup': aws,
        'place_lookup': bool(routing.photon_url()),
        'web_search': bool(settings.SERPER_API_KEY),
        'trip_lookup': bool(routing.photon_url()) and (drive or walk),
        'route_drive': aws or drive, 'route_walk': aws or walk,
    }


# The primary collection is part of the tool's contract. An empty calendar or
# a zero balance can be an informative aggregate, not an unsuccessful search.
COLLECTIONS = {
    'lookup_places': 'candidates',
    'search_web': 'results',
    'list_tasks': 'tasks', 'list_goals': 'goals', 'list_blocks': 'blocks',
    'list_reminders': 'reminders', 'list_recurrences': 'series',
    'search_places': 'places', 'find_free_slots': 'free_slots',
    'list_mail_connections': 'connections', 'search_mail': 'results',
    'list_mail_proposals': 'results', 'search_mail_sources': 'results',
}


def read_outcome(tool, result):
    if result.get('cause') == 'place_not_found':
        return 'empty'
    if result.get('cause') in {'provider_error', 'box_unavailable', 'route_unavailable', 'weather_unavailable', 'aucun_appareil',
                               'search_unavailable', 'search_limit',
                               'capability_unavailable', 'access_denied', 'ai_consent_required'}:
        return 'unavailable'
    key = COLLECTIONS.get(tool)
    data = result.get('data')
    if isinstance(data, dict) and data.get('partial') is True:
        return 'partial'
    if key and result.get('success') is True and isinstance(data, dict) and data.get(key) == []:
        return 'empty'
    return None
