"""
API Views for Planner AI backend.
"""
import concurrent.futures
import json
import logging
import mimetypes
import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, timedelta
from typing import AsyncGenerator, Iterator

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import authenticate
from django.http import FileResponse, StreamingHttpResponse
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import (
    AnonRateThrottle,
    ScopedRateThrottle,
    SimpleRateThrottle,
    UserRateThrottle,
)
from rest_framework.views import APIView
from rest_framework.authtoken.models import Token
from rest_framework_simplejwt.tokens import RefreshToken

from .models import (
    UserProfile,
    UploadedDocument,
    RecurringBlock,
    RecurringBlockCompletion,
    RecurringBlockException,
    Task,
    Reminder,
    RecurrenceSeries,
    ScheduledBlock,
    ConversationMessage,
    TaskHistory,
    SharedSchedule,
    McpOAuthCode,
    Goal,
)
from .serializers import (
    UserSerializer,
    UserRegistrationSerializer,
    UserProfileSerializer,
    UploadedDocumentSerializer,
    UserPlaceSerializer,
    RecurringBlockSerializer,
    RecurringBlockCompletionSerializer,
    RecurringBlockExceptionSerializer,
    TaskSerializer,
    ReminderSerializer,
    RecurrenceSeriesSerializer,
    TaskCompleteSerializer,
    ScheduledBlockSerializer,
    ConversationMessageSerializer,
    ChatInputSerializer,
    ChatResponseSerializer,
    ScheduleGenerateSerializer,
    ScheduleResponseSerializer,
    OnboardingStatusSerializer,
    SharedScheduleSerializer,
    CreateShareSerializer,
    GoalSerializer,
)
from services import DocumentProcessor, AIScheduler
from services.ai_insights import AIInsightsService
from services.agent import PlannerAgent
from core.ai_consent import ai_consent_denied
from core import chat_turns

logger = logging.getLogger(__name__)


def _agent_pour(user):
    """Aiguillage v1 / v2. Un seul endroit, pour que la bascule soit un UPDATE.

    L'import de v2 est LOCAL: tant qu'aucun compte n'est bascule, le paquet
    agent_v2 n'est jamais charge en production, donc il ne peut pas casser un
    demarrage. Un profil absent retombe sur v1: la bascule est un confort, pas
    une dependance.
    """
    if getattr(getattr(user, 'profile', None), 'agent_v2', False):
        from services.agent_v2.conversation import AgentConversation
        return AgentConversation()
    return PlannerAgent()


def _tap_de(request):
    """Le postback structure d'une puce touchee, ou None.

    Le front envoie `tap_demande` (cle de la demande en attente) et
    `tap_option` (id de l'option) quand l'utilisateur TOUCHE une puce qui
    les porte. Seul v2 les lit (accepte_tap); ils n'autorisent rien par
    eux-memes: demandes.option_choisie ne les accepte que contre la demande
    en attente qui porte exactement cette cle.
    """
    demande = str(request.data.get('tap_demande') or '').strip()
    option = str(request.data.get('tap_option') or '').strip()
    if not demande or not option:
        return None
    tap = {'demande': demande, 'option': option}
    if 'tap_shifts' in request.data:
        try:
            shifts = json.loads(request.data['tap_shifts'])
        except (ValueError, TypeError):
            shifts = []
        # A malformed shift must never fall back to releasing the old slots.
        tap['shifts'] = shifts if isinstance(shifts, list) else []
    return tap


def _reponse_question_de(request):
    """Charge le postback de formulaire; sa validite est verifiee dans le tour."""
    brut = request.data.get('question_answer')
    if not brut:
        return None
    try:
        charge = json.loads(brut) if isinstance(brut, str) else brut
    except (TypeError, ValueError):
        return {"id": "", "values": None}
    return charge if isinstance(charge, dict) else {"id": "", "values": None}


def _as_bool(value):
    """Coerce a request value (bool, int, or string) to a boolean.

    Form-encoded payloads deliver booleans as strings ("true", "1"), while
    JSON payloads deliver real booleans; both must be interpreted the same way.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in ('true', '1', 'yes', 'on')


def _as_int_or_none(value):
    """Coerce a request value to an int, or None when empty/invalid."""
    if value is None or value == '':
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class CheckEmailRateThrottle(ScopedRateThrottle):
    """Scoped throttle for CheckEmailView (S8: account-existence oracle).

    Uses the ``check_email`` scope that A1 wires into ``DEFAULT_THROTTLE_RATES``.
    Falls back to a conservative default if that scope has not been configured
    so the endpoint never raises ImproperlyConfigured (500) at runtime.
    """

    def get_rate(self):
        try:
            return super().get_rate()
        except ImproperlyConfigured:
            return '10/min'


class AnonymousChatThrottle(ScopedRateThrottle):
    """Quota du chat selon le type de compte.

    Les comptes anonymes partagent le scope ``chat_anon`` (10/min par defaut),
    resserre par rapport au scope ``chat`` (30/min) des comptes inscrits :
    meme endpoint, compteurs independants. Sans ca, rester deconnecte
    contournerait toute limite de cout.
    """

    def get_rate(self):
        try:
            return super().get_rate()
        except ImproperlyConfigured:
            return '10/min' if self.scope == 'chat_anon' else '30/min'

    def allow_request(self, request, view):
        from core.anonyme import est_anonyme
        # Scope choisi selon l'utilisateur, pas selon la vue : on rejoue
        # ScopedRateThrottle.allow_request en court-circuitant la lecture du
        # scope sur la vue (ChatView/ChatStreamView n'ont pas de
        # throttle_scope, le ScopedRateThrottle par defaut y est neutre).
        self.scope = 'chat_anon' if est_anonyme(request.user) else 'chat'
        self.rate = self.get_rate()
        self.num_requests, self.duration = self.parse_rate(self.rate)
        return SimpleRateThrottle.allow_request(self, request, view)


class HealthCheckView(APIView):
    """Health check endpoint."""

    permission_classes = [AllowAny]

    def get(self, request):
        """Return API health status."""
        return Response({
            'status': 'healthy',
            'timestamp': timezone.now().isoformat(),
        })


# ============== Auth Views ==============

class RegisterView(APIView):
    """User registration endpoint."""

    permission_classes = [AllowAny]

    def post(self, request):
        """Register a new user."""
        serializer = UserRegistrationSerializer(data=request.data)
        if serializer.is_valid():
            user = serializer.save()
            refresh = RefreshToken.for_user(user)
            return Response({
                'user': UserSerializer(user).data,
                'tokens': {
                    'refresh': str(refresh),
                    'access': str(refresh.access_token),
                }
            }, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class PasswordResetRequestView(APIView):
    """Demande de réinitialisation de mot de passe.

    Anti-énumération: répond TOUJOURS 200 avec le même message, que l'email
    existe ou non. Pour chaque compte correspondant (doublons d'email
    historiques inclus), envoie un lien de reset signé (uid + token Django,
    invalidé automatiquement dès que le mot de passe change).
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'password_reset'

    def post(self, request):
        from django.conf import settings as dj_settings
        from django.contrib.auth.tokens import default_token_generator
        from django.core.mail import send_mail
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        email = (request.data.get('email') or '').strip().lower()
        generic = {'message': ("Si un compte existe avec cet email, un lien de "
                               "réinitialisation vient d'être envoyé.")}
        if not email:
            return Response({'error': 'Email requis.'},
                            status=status.HTTP_400_BAD_REQUEST)

        for user in User.objects.filter(email__iexact=email, is_active=True):
            uid = urlsafe_base64_encode(force_bytes(user.pk))
            token = default_token_generator.make_token(user)
            reset_url = f"{dj_settings.FRONTEND_URL}/reset-password?uid={uid}&token={token}"
            try:
                send_mail(
                    subject="Planner AI : réinitialise ton mot de passe",
                    message=(
                        f"Salut {user.username},\n\n"
                        "Quelqu'un (toi, normalement) a demandé à réinitialiser le "
                        "mot de passe de ton compte Planner AI.\n\n"
                        f"Clique ici pour choisir un nouveau mot de passe :\n{reset_url}\n\n"
                        "Le lien expire automatiquement. Si tu n'es pas à l'origine "
                        "de cette demande, ignore simplement ce message."
                    ),
                    from_email=None,  # DEFAULT_FROM_EMAIL
                    recipient_list=[user.email],
                    fail_silently=False,
                )
            except Exception as e:  # noqa: BLE001 - ne jamais révéler l'échec au client
                logger.error(f"Password reset email failed for user {user.id}: {e}")
        return Response(generic)


class PasswordResetConfirmView(APIView):
    """Applique le nouveau mot de passe si (uid, token) est valide.

    Le token Django est à usage unique par construction (dérivé du hash du mot
    de passe + last_login): dès que le mot de passe change, il devient invalide.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'password_reset'

    def post(self, request):
        from django.contrib.auth.password_validation import validate_password
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.encoding import force_str
        from django.utils.http import urlsafe_base64_decode

        uid = request.data.get('uid') or ''
        token = request.data.get('token') or ''
        new_password = request.data.get('new_password') or ''
        if not uid or not token or not new_password:
            return Response({'error': 'uid, token et new_password requis.'},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            user = User.objects.get(pk=force_str(urlsafe_base64_decode(uid)),
                                    is_active=True)
        except (User.DoesNotExist, ValueError, TypeError, OverflowError):
            return Response({'error': 'Lien invalide ou expiré.'},
                            status=status.HTTP_400_BAD_REQUEST)

        if not default_token_generator.check_token(user, token):
            return Response({'error': 'Lien invalide ou expiré.'},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            validate_password(new_password, user)
        except ValidationError as exc:
            return Response({'error': ' '.join(exc.messages)},
                            status=status.HTTP_400_BAD_REQUEST)

        user.set_password(new_password)
        user.save(update_fields=['password'])
        logger.info(f"Password reset completed for user {user.id}")
        return Response({'message': 'Mot de passe mis à jour. Tu peux te connecter.'})


class LoginView(APIView):
    """User login endpoint."""

    permission_classes = [AllowAny]

    def post(self, request):
        """Login and return JWT tokens."""
        username = request.data.get('username')
        password = request.data.get('password')

        if not username or not password:
            return Response(
                {'error': 'Username et password requis.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Use Django's authenticate() so the auth backend enforces is_active:
        # a deactivated account must never receive tokens (B24).
        user = authenticate(request, username=username, password=password)
        if user is None and '@' in username:
            # Le formulaire de connexion demande l'EMAIL, mais authenticate()
            # n'authentifie que par USERNAME: tout compte inscrit avec un pseudo
            # était enfermé dehors (« Identifiants invalides » avec le bon mot de
            # passe — bug attrapé par le parcours Playwright réel). On résout
            # l'email vers le(s) username(s) correspondant(s); en cas de doublon
            # d'email historique, le mot de passe départage.
            candidates = User.objects.filter(email__iexact=username.strip())
            for candidate in candidates:
                user = authenticate(
                    request, username=candidate.username, password=password)
                if user is not None:
                    break
        if user is None:
            return Response(
                {'error': 'Identifiants invalides.'},
                status=status.HTTP_401_UNAUTHORIZED
            )

        refresh = RefreshToken.for_user(user)
        return Response({
            'user': UserSerializer(user).data,
            'tokens': {
                'refresh': str(refresh),
                'access': str(refresh.access_token),
            }
        })


class CheckEmailView(APIView):
    """Check if email exists in database for lazy auth flow."""

    permission_classes = [AllowAny]
    throttle_classes = [CheckEmailRateThrottle]
    throttle_scope = 'check_email'

    def post(self, request):
        """Check if email exists and return status."""
        email = request.data.get('email', '').strip().lower()

        if not email:
            return Response(
                {'error': 'Email requis.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Check if user exists with this email
        exists = User.objects.filter(email=email).exists()

        return Response({
            'exists': exists,
            'email': email,
        })


class MeView(APIView):
    """Get current user information."""

    def get(self, request):
        """Return current user data."""
        return Response(UserSerializer(request.user).data)


class DeleteAccountView(APIView):
    """Suppression definitive du compte, depuis l'app.

    Exigence App Store 5.1.1(v): une app qui permet de creer un compte doit
    permettre de le SUPPRIMER, dans l'app — pas par courriel, pas par
    formulaire externe. Le reviewer le teste systematiquement.

    Garde-fou: le client doit envoyer confirmation="SUPPRIMER". Pas de mot de
    passe exige, car les comptes Google/Apple n'en ont pas d'utilisable — le
    type-to-confirm est le denominateur commun des trois modes de connexion.

    Toutes les FK vers User sont en CASCADE (verifie ligne a ligne dans
    models.py): profil, blocs, taches, placements, objectifs, conversations,
    documents, partages, connexions sociales, webhooks, abonnements push,
    jetons MCP. Un seul user.delete() emporte tout. Les fichiers uploades
    (stockage externe) sont retires AVANT, en best-effort: un orphelin de
    stockage vaut mieux qu'une suppression de compte qui echoue.
    """

    def post(self, request):
        if request.data.get('confirmation') != 'SUPPRIMER':
            return Response(
                {'error': 'Confirmation invalide. Envoyer confirmation="SUPPRIMER".'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = request.user
        username = user.username

        # Exigence Apple: revoquer les jetons Sign in with Apple AVANT
        # d'effacer le compte. Best-effort — un endpoint Apple en panne ne
        # doit pas rendre la suppression impossible.
        try:
            profile = user.profile
            if profile.apple_refresh_token and profile.apple_client_id:
                from services.apple_revocation import revoke_refresh_token
                revoked = revoke_refresh_token(profile.apple_refresh_token, profile.apple_client_id)
                logger.info('Revocation Apple pour %s: %s', username, 'ok' if revoked else 'echec (non bloquant)')
        except Exception as e:  # noqa: BLE001
            logger.warning('Revocation Apple sautee pour %s: %s', username, e)

        # Fichiers du stockage externe: best-effort, jamais bloquant.
        for doc in user.documents.all():
            try:
                if doc.file:
                    doc.file.delete(save=False)
            except Exception as e:
                logger.warning(f"Fichier non supprime pour {username}: {e}")

        user.delete()
        logger.info(f"Compte supprime a la demande de l'utilisateur: {username}")
        return Response(status=status.HTTP_204_NO_CONTENT)


class McpTokenView(APIView):
    """Long-lived per-user API token for the MCP server.

    Authenticated via the normal session (JWT). GET returns the caller's token
    (creating it on first use); POST rotates it. The MCP server then calls the
    Planner API on the user's behalf with 'Authorization: Token <key>'.
    """

    def get(self, request):
        token, _ = Token.objects.get_or_create(user=request.user)
        return Response({"token": token.key, "username": request.user.username})

    def post(self, request):
        Token.objects.filter(user=request.user).delete()
        token = Token.objects.create(user=request.user)
        return Response({"token": token.key, "username": request.user.username})


class McpOAuthApproveView(APIView):
    """L'utilisateur (connecté, JWT) autorise Claude: on frappe un code OAuth
    éphémère lié à son compte + au PKCE du client. Appelé par la page
    /mcp-authorize du front. Renvoie l'URL de redirection vers Claude."""

    def post(self, request):
        import secrets as _secrets
        from datetime import timedelta as _td
        from django.utils import timezone as _tz

        d = request.data
        client_id = (d.get('client_id') or '').strip()
        redirect_uri = (d.get('redirect_uri') or '').strip()
        code_challenge = (d.get('code_challenge') or '').strip()
        state = d.get('state') or ''
        if not client_id or not redirect_uri or not code_challenge:
            return Response({'error': 'Paramètres OAuth incomplets.'},
                            status=status.HTTP_400_BAD_REQUEST)
        # Claude enregistre ses clients en DCR avec des redirect_uri de
        # confiance (claude.ai / localhost pour Claude Code). On borne quand
        # même aux schémas attendus pour ne jamais rediriger vers n'importe où.
        if not (redirect_uri.startswith('https://') or
                redirect_uri.startswith('http://localhost') or
                redirect_uri.startswith('http://127.0.0.1')):
            return Response({'error': 'redirect_uri refusée.'},
                            status=status.HTTP_400_BAD_REQUEST)

        code = _secrets.token_urlsafe(32)
        McpOAuthCode.objects.create(
            code=code,
            user=request.user,
            client_id=client_id,
            redirect_uri=redirect_uri,
            redirect_uri_explicit=bool(d.get('redirect_uri_provided_explicitly', True)),
            code_challenge=code_challenge,
            scopes=d.get('scopes') or ['planner'],
            resource=d.get('resource') or None,
            expires_at=_tz.now() + _td(minutes=5),
        )
        sep = '&' if '?' in redirect_uri else '?'
        from urllib.parse import quote
        redirect = f"{redirect_uri}{sep}code={quote(code)}"
        if state:
            redirect += f"&state={quote(str(state))}"
        return Response({'redirect': redirect})


class _McpSecretPermission:
    """Vérif du secret partagé serveur MCP -> backend (jamais exposé au client)."""

    @staticmethod
    def check(request) -> bool:
        from django.conf import settings as dj_settings
        secret = getattr(dj_settings, 'MCP_OAUTH_SECRET', '')
        provided = request.headers.get('X-MCP-Secret', '')
        import hmac as _hmac
        return bool(secret) and _hmac.compare_digest(secret, provided)


class McpOAuthLookupView(APIView):
    """Le serveur MCP relit un code (sans le consommer) pour valider PKCE."""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        if not _McpSecretPermission.check(request):
            return Response(status=status.HTTP_403_FORBIDDEN)
        from django.utils import timezone as _tz
        try:
            c = McpOAuthCode.objects.select_related('user').get(
                code=request.data.get('code') or '')
        except McpOAuthCode.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if c.used or c.expires_at < _tz.now():
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response({
            'client_id': c.client_id,
            'redirect_uri': c.redirect_uri,
            'redirect_uri_explicit': c.redirect_uri_explicit,
            'code_challenge': c.code_challenge,
            'scopes': c.scopes,
            'resource': c.resource,
            'expires_at': c.expires_at.timestamp(),
        })


class McpOAuthRedeemView(APIView):
    """Échange final: le serveur MCP consomme le code et reçoit le token DRF
    de l'utilisateur (celui-là même que la carte Claude & MCP affiche)."""
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        if not _McpSecretPermission.check(request):
            return Response(status=status.HTTP_403_FORBIDDEN)
        from django.utils import timezone as _tz
        try:
            c = McpOAuthCode.objects.select_related('user').get(
                code=request.data.get('code') or '')
        except McpOAuthCode.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if c.used or c.expires_at < _tz.now():
            return Response(status=status.HTTP_404_NOT_FOUND)
        c.used = True
        c.save(update_fields=['used'])
        token, _ = Token.objects.get_or_create(user=c.user)
        return Response({'token': token.key, 'username': c.user.username})


# ============== Comptes anonymes ==============
# Mode sans inscription (modele Firebase Anonymous Auth : signInAnonymously
# puis linkWithCredential). Voir core/anonyme.py.

def _compte_anonyme_convertible(request):
    """Le compte anonyme porte par le JWT (header Authorization), ou None.

    Les vues d'auth sont en AllowAny : request.user est renseigne quand un
    JWT valide est fourni, Anonyme sinon. On ne convertit que ce cas.
    """
    from core.anonyme import est_anonyme
    user = request.user
    if getattr(user, 'is_authenticated', False) and est_anonyme(user):
        return user
    return None


def _conflit_email_reel(email) -> bool:
    """Un compte REEL (non anonyme) possede-t-il deja cet email ?

    Boucle Python volontaire : avec un exclude() SQL, un profil manquant
    (jointure NULL) serait ecarte du test et l'email ecrase en silence.
    Ici un profil manquant vaut compte reel (direction prudente), et les
    doublons d'email restent rarissimes.
    """
    for u in User.objects.filter(email__iexact=email):
        profil = getattr(u, 'profile', None)
        if not getattr(profil, 'is_anonymous', False):
            return True
    return False


def _convertir_anonyme(user, email, first_name='', last_name=''):
    """Attache l'email (deja verifie par le fournisseur) au compte anonyme.

    Conversion, pas creation : les donnees (planning, conversation,
    preferences) suivent sans migration. Le device_id est libere pour qu'un
    futur appel /auth/anonymous/ sur cet appareil reparte sur un compte
    frais au lieu de percuter la contrainte d'unicite.
    """
    user.email = email
    champs = ['email']
    if not user.first_name and first_name:
        user.first_name = first_name[:150]
        champs.append('first_name')
    if not user.last_name and last_name:
        user.last_name = last_name[:150]
        champs.append('last_name')
    user.save(update_fields=champs)
    profil = user.profile
    profil.is_anonymous = False
    profil.device_id = None
    profil.save(update_fields=['is_anonymous', 'device_id'])
    # Jamais de token dans les logs : seul l'identifiant interne.
    logger.info("anonyme_converti user_id=%s", user.pk)


def _reponse_conflit_email():
    """409 : l'email appartient deja a un vrai compte, on ne l'ecrase pas."""
    return Response(
        {'code': 'email_deja_utilise',
         'error': ("Cet email est déjà lié à un compte existant. "
                   "Connecte-toi directement avec ce compte.")},
        status=status.HTTP_409_CONFLICT,
    )


class GoogleAuthView(APIView):
    """Google OAuth2 authentication endpoint."""

    permission_classes = [AllowAny]

    def post(self, request):
        """Verify Google ID token and login/register user."""
        from django.conf import settings
        import requests

        credential = request.data.get('credential')
        if not credential:
            return Response(
                {'error': 'Google credential requis.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Verify the Google ID token
        try:
            # Verify token with Google
            google_response = requests.get(
                f'https://oauth2.googleapis.com/tokeninfo?id_token={credential}'
            )

            if google_response.status_code != 200:
                return Response(
                    {'error': 'Token Google invalide.'},
                    status=status.HTTP_401_UNAUTHORIZED
                )

            google_data = google_response.json()

            # Verify the token is for our app. Liste et non valeur unique: le
            # web envoie l'audience du client web, l'app iOS native peut
            # envoyer celle du client iOS.
            if google_data.get('aud') not in settings.GOOGLE_ALLOWED_CLIENT_IDS:
                return Response(
                    {'error': 'Token non autorise pour cette application.'},
                    status=status.HTTP_401_UNAUTHORIZED
                )

            email = google_data.get('email')
            if not email:
                return Response(
                    {'error': 'Email non fourni par Google.'},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # S6: reject the token unless Google asserts the email is verified.
            # Google tokeninfo returns email_verified as the string "true".
            # Without this check an attacker can mint a token for an unverified
            # address and get auto-linked to a victim's account (takeover).
            email_verified = google_data.get('email_verified')
            if email_verified not in (True, 'true', 'True'):
                return Response(
                    {'error': 'Adresse email Google non vérifiée.'},
                    status=status.HTTP_401_UNAUTHORIZED
                )

            # Shared account resolution (dedupe-aware): a Google-verified email
            # has one owner, so duplicates are the same person -> sign into the
            # account holding their data instead of hard-blocking. See
            # services/social_login.resolve_social_user (also used by Apple).
            #
            # Conversion d'un compte anonyme : le JWT anonyme arrive dans le
            # header Authorization. Le credential Google est DEJA verifie a ce
            # stade (email verifie ci-dessus) ; la verification elle-meme est
            # inchangee. On attache l'email AU COMPTE EXISTANT au lieu d'en
            # creer un nouveau.
            from services.social_login import resolve_social_user

            anonyme = _compte_anonyme_convertible(request)
            if anonyme is not None:
                if _conflit_email_reel(email):
                    return _reponse_conflit_email()
                user = anonyme
                _convertir_anonyme(
                    user, email,
                    first_name=google_data.get('given_name', ''),
                    last_name=google_data.get('family_name', ''),
                )
                created, converted = False, True
            else:
                user, created = resolve_social_user(
                    email,
                    first_name=google_data.get('given_name', ''),
                    last_name=google_data.get('family_name', ''),
                )
                converted = False

            # Update profile with Google data (avatar, name)
            profile = user.profile
            picture_url = google_data.get('picture')
            if picture_url:
                profile.avatar_url = picture_url
                profile.save()

            # Update user name if not set
            if not user.first_name and google_data.get('given_name'):
                user.first_name = google_data.get('given_name', '')
                user.last_name = google_data.get('family_name', '')
                user.save()

            # Generate JWT tokens
            refresh = RefreshToken.for_user(user)
            return Response({
                'user': UserSerializer(user).data,
                'tokens': {
                    'refresh': str(refresh),
                    'access': str(refresh.access_token),
                },
                'created': created,
                'converted': converted,
            })

        except Exception as e:
            logger.error(f"Google auth error: {e}")
            return Response(
                {'error': 'Erreur lors de l\'authentification Google.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class AppleAuthView(APIView):
    """Sign in with Apple: verify the identity token, then login/register."""

    permission_classes = [AllowAny]

    def post(self, request):
        from services.apple_auth import apple_configured, verify_apple_identity_token
        from services.social_login import resolve_social_user

        if not apple_configured():
            return Response(
                {'error': "Connexion Apple non configurée."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        id_token = request.data.get('id_token') or request.data.get('identityToken')
        if not id_token:
            return Response({'error': 'id_token requis.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            claims = verify_apple_identity_token(id_token)
        except Exception as e:  # noqa: BLE001 - never leak the raw reason
            logger.warning("Apple auth failed: %s", e)
            return Response({'error': 'Token Apple invalide.'}, status=status.HTTP_401_UNAUTHORIZED)

        email = claims.get('email')
        if not email:
            return Response(
                {'error': 'Email non fourni par Apple.'}, status=status.HTTP_400_BAD_REQUEST
            )
        # Apple sends email_verified as bool True or the string "true" (private
        # relay addresses are verified). Reject anything else.
        if claims.get('email_verified') not in (True, 'true', 'True'):
            return Response(
                {'error': 'Adresse email Apple non vérifiée.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # Apple only sends the name on the FIRST authorization, in the client
        # payload (not the token). Accept it if present.
        name = request.data.get('name') or {}
        first_name = (name.get('firstName') or name.get('given_name') or '') if isinstance(name, dict) else ''
        last_name = (name.get('lastName') or name.get('family_name') or '') if isinstance(name, dict) else ''

        # Conversion d'un compte anonyme (meme contrat que GoogleAuthView) :
        # le JWT anonyme arrive dans le header Authorization, le credential
        # Apple est DEJA verifie a ce stade. On attache l'email au compte
        # existant au lieu d'en creer un nouveau.
        anonyme = _compte_anonyme_convertible(request)
        if anonyme is not None:
            if _conflit_email_reel(email):
                return _reponse_conflit_email()
            user = anonyme
            _convertir_anonyme(user, email, first_name=first_name,
                               last_name=last_name)
            created, converted = False, True
        else:
            user, created = resolve_social_user(email, first_name=first_name, last_name=last_name)
            converted = False

        # Exigence Apple (suppression de compte): garder de quoi REVOQUER.
        # Le client envoie le code d'autorisation; on l'echange contre un
        # refresh token, stocke sur le profil avec l'audience du flux (web ou
        # natif) — la revocation devra utiliser le meme client_id. Best-effort:
        # un echange rate ne bloque jamais la connexion.
        auth_code = request.data.get('authorization_code') or ''
        if auth_code:
            from services.apple_revocation import exchange_authorization_code, revocation_configured
            if revocation_configured():
                token = exchange_authorization_code(auth_code, claims.get('aud', ''))
                if token:
                    profile = user.profile
                    profile.apple_refresh_token = token
                    profile.apple_client_id = claims.get('aud', '')
                    profile.save(update_fields=['apple_refresh_token', 'apple_client_id'])

        refresh = RefreshToken.for_user(user)
        return Response({
            'user': UserSerializer(user).data,
            'tokens': {'refresh': str(refresh), 'access': str(refresh.access_token)},
            'created': created,
            'converted': converted,
        })


class AnonymousAuthView(APIView):
    """Creation / reprise d'un compte anonyme (sans inscription).

    Modele Firebase Anonymous Auth : l'app appelle une fois avec son
    device_id, recoit un User + des JWT, et travaille ensuite comme un compte
    normal (quotas resserres : throttle chat_anon, budget jetons reduit). Au
    prochain lancement, le meme device_id reprend le meme compte. A la
    connexion Google/Apple, le compte est CONVERTI (voir ci-dessus), jamais
    duplique : les donnees suivent sans migration.

    Anti-abus : 10 appels/heure par IP (scope ``auth_anon``). Le device_id est
    valide strictement pour eviter les collisions malveillantes.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth_anon'

    def post(self, request):
        from core.anonyme import device_id_valide

        device_id = request.data.get('device_id')
        if not device_id_valide(device_id):
            return Response(
                {'error': 'device_id invalide (8-64 caracteres : lettres, chiffres, - et _).'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user, created = _obtenir_ou_creer_anonyme(device_id)
        # Jamais de token dans les logs : identifiants internes uniquement.
        logger.info("anonyme_cree user_id=%s device_id=%s created=%s",
                    user.pk, device_id, created)
        refresh = RefreshToken.for_user(user)
        return Response({
            'user': UserSerializer(user).data,
            'tokens': {
                'refresh': str(refresh),
                'access': str(refresh.access_token),
            },
            'created': created,
            'converted': False,
        })


def _obtenir_ou_creer_anonyme(device_id):
    """Reprend le compte anonyme du device_id, ou le cree. -> (user, created).

    La course entre deux creations simultanees (double appel au premier
    lancement) est absorbee : la contrainte d'unicite sur device_id fait
    echouer le perdant, qui retombe sur la reprise.
    """
    import secrets

    from django.db import IntegrityError, transaction

    profil = UserProfile.objects.filter(
        device_id=device_id, is_anonymous=True,
    ).select_related('user').first()
    if profil is not None:
        return profil.user, False

    try:
        with transaction.atomic():
            username = f"anon_{secrets.token_hex(6)}"
            while User.objects.filter(username=username).exists():
                username = f"anon_{secrets.token_hex(6)}"
            # create_user (et pas create) : mot de passe inutilisable, le
            # compte anonyme ne se connecte jamais par mot de passe.
            user = User.objects.create_user(username=username, email='')
            profil = user.profile
            profil.is_anonymous = True
            profil.device_id = device_id
            profil.save(update_fields=['is_anonymous', 'device_id'])
            return user, True
    except IntegrityError:
        # Un autre appel a cree le compte entre-temps : reprise.
        profil = UserProfile.objects.filter(
            device_id=device_id, is_anonymous=True,
        ).select_related('user').first()
        if profil is None:  # pragma: no cover - ne devrait pas arriver
            raise
        return profil.user, False


# ============== Profile Views ==============

class ProfileView(APIView):
    """User profile management."""

    def get(self, request):
        """Get user profile."""
        return Response(UserProfileSerializer(request.user.profile).data)

    def patch(self, request):
        """Update user profile."""
        serializer = UserProfileSerializer(
            request.user.profile,
            data=request.data,
            partial=True
        )
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class AIConsentView(APIView):
    """Consentement IA (Apple 5.1.2(i)): état et bascule.

    GET -> {granted, granted_at}. POST {granted: bool} -> même forme.
    granted=false révoque (remet granted_at à null); les endpoints IA
    répondront 403 ai_consent_required jusqu'au prochain consentement.
    """

    def get(self, request):
        profile = request.user.profile
        return Response({
            "granted": bool(profile.ai_consent_at),
            "granted_at": profile.ai_consent_at,
        })

    def post(self, request):
        granted = request.data.get('granted')
        if not isinstance(granted, bool):
            return Response(
                {"error": "granted (booléen) requis."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        profile = request.user.profile
        profile.ai_consent_at = timezone.now() if granted else None
        profile.save(update_fields=['ai_consent_at', 'updated_at'])
        return Response({
            "granted": bool(profile.ai_consent_at),
            "granted_at": profile.ai_consent_at,
        })


class OnboardingStatusView(APIView):
    """Get onboarding status."""

    def get(self, request):
        """Return onboarding status."""
        profile = request.user.profile
        total_steps = 3

        if profile.onboarding_completed:
            next_action = "completed"
        elif profile.onboarding_step == 0:
            next_action = "upload_schedule"
        elif profile.onboarding_step == 1:
            next_action = "confirm_schedule"
        else:
            next_action = "set_preferences"

        data = {
            'completed': profile.onboarding_completed,
            'current_step': profile.onboarding_step,
            'total_steps': total_steps,
            'next_action': next_action,
        }
        return Response(OnboardingStatusSerializer(data).data)


# ============== Chat View ==============

@contextmanager
def _contexte_budget(trace):
    from services.agent_v2.trace_tour import trace_courante
    jeton = trace_courante.set(trace)
    try:
        yield
    finally:
        trace_courante.reset(jeton)


class _FermetureBudget:
    """Ferme après la requête et ses futurs, au plus tard à l'échéance commune."""

    def __init__(self, trace):
        self.trace = trace
        self._verrou = threading.Lock()
        self._futurs = set()
        self._requete_terminee = False
        self._fermee = False
        self._minuteur = threading.Timer(trace.restant(), self._echeance)
        self._minuteur.daemon = True
        try:
            self._minuteur.start()
        except BaseException:
            self._terminer(force=True)
            raise

    def suivre(self, futur):
        if not isinstance(futur, concurrent.futures.Future):
            return
        with self._verrou:
            if self._fermee:
                return
            self._futurs.add(futur)
        # Le callback peut s'exécuter ici si le travail est déjà terminé.
        futur.add_done_callback(lambda termine: self._terminer(futur=termine))

    def terminer_requete(self):
        self._terminer(requete=True)

    def _terminer(self, *, futur=None, requete=False, force=False):
        from services.agent_v2.budget_tour import fermer_trace
        with self._verrou:
            if futur is not None:
                self._futurs.discard(futur)
            self._requete_terminee |= requete
            if self._fermee or (not force and (not self._requete_terminee or self._futurs)):
                return
            self._fermee = True
            self._minuteur.cancel()
        fermer_trace(self.trace)

    def _echeance(self):
        # Ce thread n'appartient à aucun cycle de requête Django.
        from django.db import connections
        close_old_connections()
        try:
            self._terminer(force=True)
        finally:
            connections.close_all()


def _ouvrir_budget_chat(user, turn):
    from services.agent_v2.budget_tour import ouvrir_trace, BudgetEpuise, BudgetIndisponible, statut_usage
    try:
        return ouvrir_trace(user), None
    except BudgetIndisponible as exc:
        code = 429 if isinstance(exc, BudgetEpuise) else 503
        if code == 429:
            from services.agent_v2.agent import prose_budget_jour
            usage = statut_usage(user)
            motif = exc.motif
            payload_data = {
                'error': prose_budget_jour(user, motif),
                'code': 'quota_mesure_epuise' if motif == 'quota_mesure' else 'garde_cout_atteint',
                'reprise_a': usage['reprise_a'],
            }
        else:
            payload_data = {'error': 'Le contrôle du budget est indisponible. Réessaie plus tard.',
                            'code': 'budget_unavailable'}
        payload = chat_turns.finish(turn, payload_data, code)
        return None, Response(payload, status=code)


class ChatUsageView(APIView):
    """Usage mesuré du jour pour la jauge des conversations."""

    def get(self, request):
        from services.agent_v2.budget_tour import statut_usage
        return Response(statut_usage(request.user))


def _create_chat_attachment(request, attachment_file):
    """Validate + persist a chat upload and kick off async processing.

    Shared by ChatView and ChatStreamView. Returns (attachment, error_response):
    exactly one of the two is non-None when a file was provided.
    """
    if not attachment_file:
        return None, None
    logger.debug(
        "Chat attachment name=%s size=%s",
        attachment_file.name,
        attachment_file.size,
    )

    # S4: validate the upload (size + extension allowlist + magic bytes)
    # BEFORE persisting it, so a smuggled SVG/HTML/executable payload or
    # an oversized file never reaches storage or the processor.
    from core.validators import validate_upload_file
    from rest_framework.exceptions import ValidationError as DRFValidationError
    try:
        validate_upload_file(attachment_file)
    except DRFValidationError as exc:
        return None, Response(
            {'error': 'Fichier invalide.', 'detail': exc.detail},
            status=status.HTTP_400_BAD_REQUEST
        )

    doc_type = request.data.get('document_type', 'other')
    doc = UploadedDocument.objects.create(
        user=request.user,
        file=attachment_file,
        document_type=doc_type,
        # Keep the original human-facing name; the stored name is an
        # opaque extensionless id (Cloudinary blocks .pdf delivery).
        file_name=getattr(attachment_file, 'name', '') or '',
    )
    logger.debug("Chat document created id=%s", doc.id)

    # Process document ASYNCHRONOUSLY to avoid timeout
    try:
        processor = DocumentProcessor()
        doc._processing_future = processor.process_document_async(doc.id)
        logger.debug("Chat async processing started for doc %s", doc.id)
    except Exception as e:
        logger.error("Document processing error type=%s", type(e).__name__)
        doc.processing_error = "Le traitement du document n'a pas pu démarrer."
        doc.save(update_fields=['processing_error'])
    return doc, None


def _validate_chat_files(files):
    """Validate a whole batch before a turn can create any document."""
    from core.validators import validate_upload_file
    from rest_framework.exceptions import ValidationError as DRFValidationError
    if len(files) > 5:
        return Response({'error': 'Maximum 5 fichiers par message.'}, status=400)
    if sum(file.size for file in files) > 20 * 1024 * 1024:
        return Response({'error': 'Le lot dépasse 20 Mo.'}, status=400)
    for index, file in enumerate(files):
        try:
            validate_upload_file(file)
        except DRFValidationError as exc:
            return Response({'error': 'Fichier invalide.', 'file_index': index,
                             'file_name': file.name, 'detail': exc.detail}, status=400)
    return None


def _create_chat_files(request, files, fermeture):
    docs = []
    try:
        for file in files:
            doc, error = _create_chat_attachment(request, file)
            if error is not None:
                for created in docs:
                    created.delete()
                return [], error
            docs.append(doc)
            fermeture.suivre(getattr(doc, '_processing_future', None))
    except Exception:
        for doc in docs:
            doc.delete()
        raise
    return docs, None


def _chat_doc_data(doc, *, refresh=False):
    if refresh:
        doc.refresh_from_db()
    return {
        'id': doc.pk,
        'file_name': doc.file_name,
        'file': f'/chat/documents/{doc.pk}/file/',
        'document_type': doc.document_type,
        'extracted_data': doc.extracted_data,
        'processed': doc.processed,
        'processing_error': doc.processing_error,
        'status': 'failed' if doc.processing_error else 'ready' if doc.processed else 'processing',
        'text_preview': doc.text_preview,
        'uploaded_at': doc.uploaded_at.isoformat(),
    }


class ChatDocumentView(APIView):
    """Owner-scoped status and authenticated original-file access."""
    permission_classes = [IsAuthenticated]

    def get(self, request, pk, original=False):
        try:
            doc = UploadedDocument.objects.get(pk=pk, user=request.user)
        except UploadedDocument.DoesNotExist:
            return Response({'error': 'Document introuvable.'}, status=404)
        if not original:
            return Response(_chat_doc_data(doc))
        kind, _ = mimetypes.guess_type(doc.file_name)
        try:
            source = doc.file.open('rb')
        except Exception:
            logger.warning('Chat document %s unavailable', pk)
            return Response({'error': 'Fichier momentanément indisponible.'}, status=503)
        inline = (kind or '').startswith('image/') or kind == 'application/pdf'
        return FileResponse(source, as_attachment=not inline,
                            filename=os.path.basename(doc.file_name),
                            content_type=kind or 'application/octet-stream')


# ============== Flux de chat detache ==============
#
# UN TOUR SE TERMINE COTE SERVEUR, que le client reste ou non.
#
# Avant, la vue pompait le generateur de l'agent pas a pas depuis la boucle
# asynchrone: quand le client partait (onglet ferme, reseau coupe, app mise en
# arriere-plan), Django annulait la reponse et plus personne ne demandait
# l'element suivant. Le tour s'arretait la ou il en etait: des outils avaient
# deja ecrit, mais ni message de l'assistant ni ligne de tour n'etaient
# sauves. En production, 12 messages utilisateur sur 138 sont restes sans
# reponse de cette facon.
#
# Le generateur tourne maintenant dans un thread du pool qui le draine
# JUSQU'AU BOUT et depose chaque trame dans une file. La boucle asynchrone ne
# fait que lire la file: si elle est annulee, seul le lecteur disparait.
#
# POOL REUTILISE, jamais un threading.Thread par requete: services/agent_v2/
# agent.py (_POOL_AGIR) documente un blocage silencieux au deuxieme tour d'un
# meme processus avec des threads neufs.
_POOL_FLUX = ThreadPoolExecutor(
    max_workers=getattr(settings, 'CHAT_STREAM_THREADS', 8),
    thread_name_prefix='flux',
)

# La lecture attend par tranches: un get() sans delai bloquerait un thread de
# l'executeur pour toujours si le drain mourait sans poser sa sentinelle, et
# une annulation devrait attendre la fin de ce get() pour aboutir.
ATTENTE_FLUX = 0.5

# Au-dela, un drain qui n'a pas demarre attend une place dans le pool: on le
# dit plutot que de laisser trois points muets.
DELAI_STATUT_ATTENTE = 1.0
STATUT_ATTENTE = {
    'type': 'status',
    'text': 'Un instant, je termine une autre demande...',
}

# Octet pour octet la trame d'erreur d'avant le drain detache (json.dumps
# sans ensure_ascii=False, le texte est en ASCII).
TRAME_ERREUR = "data: " + json.dumps({
    'type': 'error',
    'error': 'Erreur interne lors du traitement du message.',
}) + "\n\n"

_FIN_FLUX = object()


def _trame(evenement) -> str:
    # default=str: un evenement non serialisable ne doit pas interrompre le
    # drain, sinon le tour s'arreterait avant de sauver sa reponse. Pour tout
    # evenement serialisable, les octets sont identiques a ceux d'avant.
    return f"data: {json.dumps(evenement, ensure_ascii=False, default=str)}\n\n"


def _journaliser_fin_abandon(user_id, etat) -> None:
    logger.info(
        'tour abandonne termine user=%s evenements=%d done=%s',
        user_id, etat['evenements'], etat['done'],
    )


def lancer_flux(
    evenements: Iterator[dict], user_id: int,
) -> tuple[AsyncGenerator[str, None], concurrent.futures.Future]:
    """Draine `evenements` dans le pool et rend (lecteur asynchrone, futur).

    Le drain part des l'appel, pas a la premiere lecture: un client qui coupe
    avant meme de lire ne doit pas empecher le tour d'aboutir. Le lecteur rend
    des trames SSE `data: {json}\\n\\n`. Le futur se termine quand le
    generateur est epuise (ou en panne), que le lecteur soit encore la ou non.
    """
    file: queue.Queue = queue.Queue()  # sans borne: le drain n'attend jamais le client
    verrou = threading.Lock()
    etat = {
        'demarre': False,
        'abandonne': False,
        'fini': False,
        'evenements': 0,
        'done': False,
        'outils': [],  # (nom, ok) des evenements tool, dans l'ordre
    }

    def drainer():
        etat['demarre'] = True
        # Ce thread vit hors du cycle de requete Django, qui ferme les
        # connexions: on s'en charge des deux cotes.
        close_old_connections()
        try:
            for evenement in evenements:
                if isinstance(evenement, dict):
                    genre = evenement.get('type')
                    if genre == 'tool':
                        etat['outils'].append(
                            (str(evenement.get('name') or ''), bool(evenement.get('ok'))))
                    elif genre == 'done':
                        etat['done'] = True
                etat['evenements'] += 1
                file.put(_trame(evenement))
        except Exception as e:  # noqa: BLE001 - never leak internals into the stream
            logger.error(f"PlannerAgent stream error: {e}", exc_info=True)
            file.put(TRAME_ERREUR)
        finally:
            file.put(_FIN_FLUX)
            close_old_connections()
            # Le verrou garantit UNE seule ligne « termine » par abandon, que
            # le client parte avant ou apres la fin du drain.
            with verrou:
                etat['fini'] = True
                abandonne = etat['abandonne']
            if abandonne:
                _journaliser_fin_abandon(user_id, etat)

    futur = _POOL_FLUX.submit(drainer)

    async def lire():
        prendre = sync_to_async(
            lambda: file.get(timeout=ATTENTE_FLUX), thread_sensitive=False)
        debut = time.monotonic()
        fin_lue = False
        deja_emis = False
        try:
            while True:
                try:
                    morceau = await prendre()
                except queue.Empty:
                    if futur.done() and file.empty():
                        # Drain termine sans sentinelle lisible (futur annule
                        # avant de demarrer): rien d'autre ne viendra.
                        fin_lue = True
                        return
                    if (not deja_emis and not etat['demarre']
                            and time.monotonic() - debut >= DELAI_STATUT_ATTENTE):
                        deja_emis = True
                        yield _trame(STATUT_ATTENTE)
                    continue
                if morceau is _FIN_FLUX:
                    fin_lue = True
                    return
                deja_emis = True
                yield morceau
        finally:
            # Couvre aclose() (GeneratorExit sur un yield) et l'annulation
            # (CancelledError leve dans l'attente du get). Aucun await ici.
            if not fin_lue:
                with verrou:
                    etat['abandonne'] = True
                    deja_fini = etat['fini']
                outils = list(etat['outils'])
                logger.warning(
                    'tour abandonne user=%s outils=%d ok=%d noms=%s',
                    user_id, len(outils), sum(1 for _, ok in outils if ok),
                    ','.join(nom for nom, _ in outils) or '-',
                )
                if deja_fini:
                    _journaliser_fin_abandon(user_id, etat)

    return lire(), futur


def _runtime_required(request):
    from core.models import Conversation
    identifier = request.data.get('conversation_id')
    if identifier and str(identifier).isdigit() and Conversation.objects.filter(
            pk=identifier, user=request.user, engine_version='v3').exists():
        return Response({'code': 'runtime_required',
            'error': 'Cette conversation utilise le nouveau chat. Actualise Planner pour la continuer.'}, status=409)
    return None


class ChatView(APIView):
    """Chat endpoint for conversational AI."""

    parser_classes = [MultiPartParser, FormParser]
    # Quotas par defaut (user/anon) conserves ; AnonymousChatThrottle ajoute
    # le scope chat_anon resserre pour les comptes anonymes. Le
    # ScopedRateThrottle par defaut est neutre ici (pas de throttle_scope).
    throttle_classes = [UserRateThrottle, AnonRateThrottle, AnonymousChatThrottle]

    def post(self, request):
        """Send a message and get AI response."""
        runtime = _runtime_required(request)
        if runtime is not None:
            return runtime
        denied = ai_consent_denied(request.user)
        if denied is not None:
            return denied
        logger.debug("Chat POST received from user %s", request.user.id)
        message = request.data.get('message', '')
        attachment_files = request.FILES.getlist('attachment')
        logger.debug(
            "Chat message len=%s attachment=%s",
            len(message) if message else 0,
            bool(attachment_files),
        )

        if not message and not attachment_files:
            return Response(
                {'error': 'Message ou fichier requis.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        invalid = _validate_chat_files(attachment_files)
        if invalid is not None:
            return invalid
        turn, prior_response = chat_turns.admit(request)
        if prior_response is not None:
            return prior_response
        trace, budget_error = _ouvrir_budget_chat(request.user, turn)
        if budget_error is not None:
            return budget_error
        fermeture = _FermetureBudget(trace)
        try:
            with _contexte_budget(trace):
                return self._post_admis(request, turn, message, attachment_files, fermeture)
        finally:
            fermeture.terminer_requete()

    def _post_admis(self, request, turn, message, attachment_files, fermeture):
        try:
            docs, error_response = _create_chat_files(request, attachment_files, fermeture)
        except Exception:
            return Response(chat_turns.fail(turn), status=500)
        if error_response is not None:
            error_response.data = chat_turns.finish(turn, error_response.data, error_response.status_code)
            return error_response

        # When the client fetches quick replies out-of-band (deferred endpoint),
        # skip the second LLM round-trip here so the answer returns faster.
        # Absent/false keeps the legacy inline behaviour (backward compatible).
        defer_quick_replies = str(
            request.data.get('defer_quick_replies', '')
        ).lower() in ('true', '1', 'yes')

        # Generate chat response via PlannerAgent
        try:
            agent = _agent_pour(request.user)
            agent._chat_attachments = docs
            tap = _tap_de(request)
            extra = {'tap': tap} if tap and getattr(agent, 'accepte_tap', False) else {}
            answer = _reponse_question_de(request)
            if answer is not None and getattr(agent, 'accepte_tap', False):
                extra['question_answer'] = answer
            # V2 accepte conversation_id ; V1 l'ignore (pas de conversations).
            import inspect as _inspect
            conversation_id = request.data.get('conversation_id')
            if conversation_id:
                try:
                    if 'conversation_id' in _inspect.signature(agent.process_message).parameters:
                        extra['conversation_id'] = conversation_id
                except (TypeError, ValueError):
                    pass
            result = agent.process_message(
                request.user,
                message or ("J'ai envoyé plusieurs documents." if len(docs) > 1
                            else "J'ai envoyé un document."),
                docs[0] if docs else None,
                generate_quick_replies=not defer_quick_replies,
                **extra,
            )
            logger.info(f"Agent response generated: {result.get('response', '')[:100]}...")
        except Exception as e:
            # Log the detail server-side; never leak the raw exception string
            # (paths, provider errors, tokens) to the client.
            logger.error(f"PlannerAgent error: {e}", exc_info=True)
            return Response(chat_turns.fail(turn), status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        response_data = {
            'response': result['response'],
        }
        if docs:
            response_data['attachments'] = [_chat_doc_data(doc, refresh=True) for doc in docs]
        if result.get('quick_replies'):
            response_data['quick_replies'] = result['quick_replies']
        if result.get('interactive_inputs'):
            response_data['interactive_inputs'] = result['interactive_inputs']
        if result.get('blocks_created'):
            response_data['blocks_created'] = result['blocks_created']
        if result.get('tasks_created'):
            response_data['tasks_created'] = result['tasks_created']
        # Relayes des qu'ils sont presents, meme faux ou vides: une question
        # vide est celle d'un formulaire, et le client doit savoir qu'une
        # question a ete posee pour ne pas demander de suggestions par-dessus.
        for cle in ('question_posee', 'question', 'question_motif', 'assistant_message_id',
                    'conversation_id', 'mail_card', 'activation_notifications', 'question_custom'):
            if cle in result:
                response_data[cle] = result[cle]

        return Response(chat_turns.finish(turn, response_data))


class ChatTurnView(APIView):
    """Récupération par identité exacte, sans relancer le traitement."""

    def get(self, request, turn_id):
        turn = chat_turns.ChatTurn.objects.filter(user=request.user, turn_id=turn_id).first()
        if turn is None:
            return Response({'code': 'turn_not_found', 'error': 'Demande introuvable.'}, status=404)
        return Response(chat_turns.snapshot(turn))


class ChatQuickRepliesView(APIView):
    """Deferred, out-of-band contextual quick replies for the last exchange.

    The client sends the just-completed {message, response}; we return 2-3
    contextual reply buttons. Kept off the /chat/ critical path so the answer
    lands first and the chips appear a moment later.
    """

    def post(self, request):
        denied = ai_consent_denied(request.user)
        if denied is not None:
            return denied
        # Import local, comme _agent_pour: le paquet agent_v2 ne se charge
        # que si une vue en a besoin.
        from services.agent_v2.suggestions import (filtrer_suggestions,
                                                   tour_a_pose_une_question)

        # Le tour vient de poser une question: des suggestions generiques
        # sous ses choix brouilleraient la reponse attendue. Pas d'appel au
        # modele du tout.
        try:
            if tour_a_pose_une_question(request.user):
                return Response({'quick_replies': []})
        except Exception as e:  # noqa: BLE001 - suggestions never fail the client
            logger.debug("quick-replies question check error: %s", e, exc_info=True)
            return Response({'quick_replies': []})

        message = request.data.get('message', '') or ''
        response_text = request.data.get('response', '') or ''
        try:
            replies = _agent_pour(request.user).quick_replies_for(
                request.user, message, response_text
            )
        except Exception as e:  # noqa: BLE001 - suggestions never fail the client
            logger.debug("quick-replies endpoint error: %s", e, exc_info=True)
            replies = []
        # Jamais destructives: ces suggestions ne passent par aucune garde,
        # un tap enverrait une suppression que l'utilisateur n'a pas formulee.
        return Response({'quick_replies': filtrer_suggestions(replies or [])})


class DailyBriefView(APIView):
    """Brief quotidien proactif (cerveau): calculé/caché une fois par jour.

    Même source de vérité que le worker daily_brain — le premier lecteur du
    jour (worker OU app) calcule, les suivants relisent le cache.
    """

    def get(self, request):
        from services.daily_brain import build_daily_brief
        return Response(build_daily_brief(request.user))


class ChatStreamView(APIView):
    """Streaming chat endpoint (SSE over POST).

    Emits the agent's events as `data: {json}\\n\\n` frames: status (outil en
    cours), delta (fragments de texte), turn_discard, puis un done TERMINAL dont
    `response` fait autorité (le client remplace la bulle par done.response).
    Quick replies: jamais inline ici, le client passe par /chat/quick-replies/.
    Le front retombe sur /chat/ classique si ce flux échoue.
    Le tour tourne dans un drain detache (lancer_flux): il se termine et se
    sauve meme si le client se deconnecte en cours de route.
    """

    parser_classes = [MultiPartParser, FormParser]
    # Comme ChatView : quotas par defaut conserves + chat_anon resserre.
    throttle_classes = [UserRateThrottle, AnonRateThrottle, AnonymousChatThrottle]

    def post(self, request):
        runtime = _runtime_required(request)
        if runtime is not None:
            return runtime
        denied = ai_consent_denied(request.user)
        if denied is not None:
            return denied
        message = request.data.get('message', '')
        attachment_files = request.FILES.getlist('attachment')
        if not message and not attachment_files:
            return Response(
                {'error': 'Message ou fichier requis.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        invalid = _validate_chat_files(attachment_files)
        if invalid is not None:
            return invalid
        turn, prior_response = chat_turns.admit(request)
        if prior_response is not None:
            return prior_response
        trace, budget_error = _ouvrir_budget_chat(request.user, turn)
        if budget_error is not None:
            return budget_error
        fermeture = _FermetureBudget(trace)
        try:
            with _contexte_budget(trace):
                docs, error_response = _create_chat_files(request, attachment_files, fermeture)
            tap = _tap_de(request)
            answer = _reponse_question_de(request)
            conversation_id = request.data.get('conversation_id')
        except Exception:
            fermeture.terminer_requete()
            return Response(chat_turns.fail(turn), status=500)
        if error_response is not None:
            fermeture.terminer_requete()
            error_response.data = chat_turns.finish(turn, error_response.data, error_response.status_code)
            return error_response

        user = request.user
        final_message = message or ("J'ai envoyé plusieurs documents." if len(docs) > 1
                                    else "J'ai envoyé un document.")
        # Lu ICI, dans le thread de la requete: le drain tourne detache et ne
        # doit plus toucher request.data.

        def evenements():
            # Execute dans le thread du drain, pas dans la requete: une panne
            # ici (agent introuvable, crash du flux) devient la trame
            # d'erreur habituelle, posee par lancer_flux.
            if chat_turns.refresh_turn(turn).status != 'running':
                yield {'type': 'error', 'turn_id': str(turn.turn_id),
                       'error': 'Cette demande a été interrompue avant son exécution.'}
                return
            completed = False
            try:
                agent = _agent_pour(user)
                agent._chat_attachments = docs
                extra = {'tap': tap} if tap and getattr(agent, 'accepte_tap', False) else {}
                if answer is not None and getattr(agent, 'accepte_tap', False):
                    extra['question_answer'] = answer
                import inspect as _inspect2
                if conversation_id:
                    try:
                        if 'conversation_id' in _inspect2.signature(agent.process_message_stream).parameters:
                            extra['conversation_id'] = conversation_id
                    except (TypeError, ValueError):
                        pass
                for event in agent.process_message_stream(user, final_message, docs[0] if docs else None, **extra):
                    if event.get('type') == 'done':
                        if not isinstance(event.get('response'), str):
                            raise ValueError('Invalid terminal event')
                        # Sauver AVANT d'émettre : une coupure ne perd pas le résultat.
                        if docs:
                            event['attachments'] = [_chat_doc_data(doc, refresh=True) for doc in docs]
                        event = chat_turns.finish(turn, event)
                        completed = True
                        yield event
                        return
                    yield {**event, 'turn_id': str(turn.turn_id)}
            finally:
                if not completed:
                    chat_turns.fail(turn)

        # ITERATEUR ASYNCHRONE, et ce n'est pas un detail de style.
        #
        # Un generateur SYNCHRONE, Django sous ASGI ne sait pas le servir au
        # fil de l'eau: il le draine et n'envoie qu'a la fin, en le disant
        # dans les logs (« StreamingHttpResponse must consume synchronous
        # iterators in order to serve them asynchronously »).
        #
        # Mesure au navigateur le 2026-08-29, sur un tour de 9,4 s: le serveur
        # emettait `status` a 0,07 s, le raisonnement des 2,78 s et les outils
        # a 16,7 s, mais le CLIENT recevait status, thinking, tool, delta et
        # done tous ensemble a 9,34 s. L'utilisateur ne voyait donc que trois
        # points pendant tout le tour, et le streaming ne servait a rien.
        #
        # lancer_flux garde cette propriete (chaque trame part des qu'elle est
        # dans la file) ET detache le tour du client: voir le bloc « Flux de
        # chat detache » plus haut.
        def evenements_admis():
            try:
                with _contexte_budget(trace):
                    yield from evenements()
            finally:
                fermeture.terminer_requete()

        try:
            flux, _futur = lancer_flux(evenements_admis(), user.id)
            # Couvre aussi un futur annulé avant le premier pas du générateur.
            if isinstance(_futur, concurrent.futures.Future):
                _futur.add_done_callback(lambda _termine: fermeture.terminer_requete())
        except Exception:
            fermeture.terminer_requete()
            return Response(chat_turns.fail(turn), status=500)

        response = StreamingHttpResponse(flux, content_type='text/event-stream')
        response['Cache-Control'] = 'no-cache'
        # Anti-buffering (nginx/proxies): chaque frame doit partir immédiatement.
        response['X-Accel-Buffering'] = 'no'
        return response


class ChatTranscriptionView(APIView):
    """La dictée du bouton micro : audio vers texte, rien d'autre.

    Le texte rendu atterrit dans le champ de saisie du client, où
    l'utilisateur le relit avant d'envoyer. AUCUN tour d'agent ne part
    d'ici : transcrire n'autorise rien, les gardes du chat gardent tout
    leur sens. Consentement IA requis : l'audio part chez Gemini.
    """

    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        from services.transcription import (MIMES_ACCEPTES, TAILLE_MAX_OCTETS,
                                            TranscriptionIndisponible,
                                            transcrire_audio)
        denied = ai_consent_denied(request.user)
        if denied is not None:
            return denied
        fichier = request.FILES.get('audio')
        if not fichier:
            return Response({'error': "Fichier 'audio' requis."},
                            status=status.HTTP_400_BAD_REQUEST)
        mime = (fichier.content_type or '').split(';')[0].strip().lower()
        if mime not in MIMES_ACCEPTES:
            return Response({'error': 'Format audio non pris en charge.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if fichier.size and fichier.size > TAILLE_MAX_OCTETS:
            return Response({'error': 'Audio trop long (5 Mo maximum).'},
                            status=status.HTTP_400_BAD_REQUEST)
        donnees = fichier.read()
        if len(donnees) > TAILLE_MAX_OCTETS:
            return Response({'error': 'Audio trop long (5 Mo maximum).'},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            texte = transcrire_audio(donnees, mime)
        except TranscriptionIndisponible:
            # Le detail (URL, cle) reste au serveur; le client recoit un
            # message actionnable et le front garde le texte deja saisi.
            return Response({'error': 'La transcription est indisponible pour le moment.'},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response({'texte': texte})


# ============== Conversation Views ==============
# Style OpenCode : chaque conversation a son fil d'historique. « Nouvelle
# conversation » = nouveau fil, historique vierge.

class ConversationListView(APIView):
    """Liste les conversations de l'utilisateur + en crée une neuve."""

    def get(self, request):
        from core.models import Conversation
        convs = (Conversation.objects
                 .filter(user=request.user, archivee=False)
                 .order_by('-epinglee', '-updated_at')[:50])
        return Response([{
            'id': c.pk,
            'titre': c.titre,
            'epinglee': c.epinglee,
            'engine_version': c.engine_version,
            'updated_at': c.updated_at.isoformat(),
            'created_at': c.created_at.isoformat(),
        } for c in convs])

    def post(self, request):
        from core.models import Conversation
        from services.agent_runtime.admission import default_engine
        conv = Conversation.objects.create(
            user=request.user,
            titre=str(request.data.get('titre') or "Nouvelle conversation")[:200],
            engine_version=default_engine(request.user) if request.data.get('client_runtime') == 'v3' else 'v2',
        )
        return Response({
            'id': conv.pk,
            'titre': conv.titre,
            'epinglee': conv.epinglee,
            'engine_version': conv.engine_version,
            'updated_at': conv.updated_at.isoformat(),
            'created_at': conv.created_at.isoformat(),
        }, status=status.HTTP_201_CREATED)


class ConversationDetailView(APIView):
    """Renomme ou archive une conversation."""

    def patch(self, request, pk):
        from core.models import Conversation
        try:
            conv = Conversation.objects.get(pk=pk, user=request.user)
        except Conversation.DoesNotExist:
            return Response({'error': 'Conversation introuvable.'},
                            status=status.HTTP_404_NOT_FOUND)
        if 'titre' in request.data:
            conv.titre = str(request.data['titre'])[:200] or conv.titre
        if 'archivee' in request.data:
            conv.archivee = bool(request.data['archivee'])
        if 'epinglee' in request.data:
            if not isinstance(request.data['epinglee'], bool):
                return Response({'error': 'epinglee doit être un booléen.'}, status=status.HTTP_400_BAD_REQUEST)
            conv.epinglee = request.data['epinglee']
        conv.save()
        return Response({'id': conv.pk, 'titre': conv.titre, 'archivee': conv.archivee,
                         'epinglee': conv.epinglee})

    def delete(self, request, pk):
        from core.models import Conversation
        try:
            conv = Conversation.objects.get(pk=pk, user=request.user)
        except Conversation.DoesNotExist:
            return Response({'error': 'Conversation introuvable.'},
                            status=status.HTTP_404_NOT_FOUND)
        conv.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class ConversationMessagesView(APIView):
    """Historique d'une conversation (pour rouvrir un fil)."""

    def get(self, request, pk):
        from core.models import Conversation, ConversationMessage
        try:
            conv = Conversation.objects.get(pk=pk, user=request.user)
        except Conversation.DoesNotExist:
            return Response({'error': 'Conversation introuvable.'},
                            status=status.HTTP_404_NOT_FOUND)
        msgs = (ConversationMessage.objects
                .filter(conversation=conv)
                .select_related('attachment')
                .prefetch_related('attachments')
                .order_by('-created_at', '-pk')[:200])
        msgs = list(reversed(msgs))
        return Response({
            'conversation': {'id': conv.pk, 'titre': conv.titre, 'engine_version': conv.engine_version},
            'messages': [{
                'id': m.pk,
                'role': m.role,
                'content': m.content,
                'created_at': m.created_at.isoformat(),
                'metadata': m.metadata or {},
                'attachments': [_chat_doc_data(doc) for doc in
                                (sorted(m.attachments.all(), key=lambda doc: doc.pk)
                                 or ([m.attachment] if m.attachment else []))],
            } for m in msgs],
        })


# ============== Document Views ==============

class DocumentViewSet(viewsets.ModelViewSet):
    """ViewSet for document management."""

    serializer_class = UploadedDocumentSerializer
    parser_classes = [MultiPartParser, FormParser]

    def get_queryset(self):
        return UploadedDocument.objects.filter(user=self.request.user)

    def create(self, request, *args, **kwargs):
        # L'upload part en extraction LLM (Gemini/DeepSeek/HF): même gate de
        # consentement que le chat.
        denied = ai_consent_denied(request.user)
        if denied is not None:
            return denied
        from services.agent_v2.budget_tour import (ouvrir_trace,
                                                  BudgetIndisponible, BudgetEpuise)
        try:
            trace = ouvrir_trace(request.user)
        except BudgetIndisponible as exc:
            return Response({'error': 'Le budget de traitement est indisponible. Réessaie plus tard.'},
                            status=429 if isinstance(exc, BudgetEpuise) else 503)
        self._document_future = None
        fermeture = _FermetureBudget(trace)
        try:
            with _contexte_budget(trace):
                return super().create(request, *args, **kwargs)
        finally:
            fermeture.suivre(self._document_future)
            fermeture.terminer_requete()

    def perform_create(self, serializer):
        uploaded = serializer.validated_data.get('file')
        original_name = getattr(uploaded, 'name', '') or ''
        doc = serializer.save(user=self.request.user, file_name=original_name)

        # Process document ASYNCHRONOUSLY after upload
        try:
            processor = DocumentProcessor()
            self._document_future = processor.process_document_async(doc.id)
        except Exception as e:
            logger.error("Document processing error type=%s", type(e).__name__)
            doc.processing_error = "Le traitement du document n'a pas pu démarrer."
            doc.save(update_fields=['processing_error'])


# ============== UserPlace Views ==============

from .journey_views import JourneyActions


class UserPlaceViewSet(JourneyActions, viewsets.ModelViewSet):
    """CRUD for the user's places (travel-time engine, Phase 1).

    Each place carries the usual trip duration from home; the scheduler derives
    the latest-departure / unavailability window from it for any recurring
    block attached to the place.
    """

    serializer_class = UserPlaceSerializer

    def get_queryset(self):
        from core.models import UserPlace
        return UserPlace.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        place = serializer.save(user=self.request.user)
        self._geocode(place)

    def perform_update(self, serializer):
        address_changed = 'address' in serializer.validated_data
        place = serializer.save(**({'confirmed':False,'latitude':None,'longitude':None} if address_changed else {}))
        if address_changed or not place.has_coordinates:
            self._geocode(place)

    @staticmethod
    def _geocode(place):
        """Best-effort: renseigne lat/lng depuis l'adresse (rappels géoloc)."""
        if not place.address:
            return
        from services.geocoding import geocode_address
        coords = geocode_address(place.address)
        if coords:
            place.latitude, place.longitude = coords
            place.save(update_fields=['latitude', 'longitude'])


# ============== RecurringBlock Views ==============

class RecurringBlockViewSet(viewsets.ModelViewSet):
    """ViewSet for recurring blocks."""

    serializer_class = RecurringBlockSerializer

    def get_queryset(self):
        # Default manager hides 'pending' blocks, so the normal list/detail
        # endpoints only ever expose confirmed blocks.
        qs = RecurringBlock.objects.filter(user=self.request.user)
        # Un bloc archive (soft delete: active=False, chemin delete_block du
        # chat et clear_all_blocks) n'est plus un bloc du planning: la LISTE
        # ne le montre pas. Le detail reste adressable par id: le contrat
        # PATCH active en depend (desactiver = metadonnee, reactiver = valide
        # contre l'horaire, voir test_qa_supervision_fixes).
        if self.action == 'list':
            qs = qs.filter(active=True)
        return qs

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    def perform_update(self, serializer):
        # Reporter un rappel manque ou deja envoye le remet en attente.
        if 'due_at' in serializer.validated_data:
            serializer.save(status='pending', sent_at=None, delivered_count=0)
        else:
            serializer.save()

    @action(detail=False, methods=['get'])
    def pending(self, request):
        """List blocks awaiting confirmation (low-confidence extractions)."""
        qs = RecurringBlock.all_objects.filter(
            user=request.user, status=RecurringBlock.STATUS_PENDING
        )
        return Response(RecurringBlockSerializer(qs, many=True).data)

    @action(detail=True, methods=['post'])
    def confirm(self, request, pk=None):
        """Confirm a pending block -> it becomes active (visible in the planning)."""
        block = RecurringBlock.all_objects.filter(user=request.user, pk=pk).first()
        if block is None:
            return Response({'error': 'Bloc introuvable.'}, status=status.HTTP_404_NOT_FOUND)
        if block.status != RecurringBlock.STATUS_ACTIVE:
            block.status = RecurringBlock.STATUS_ACTIVE
            block.save(update_fields=['status'])
        return Response(RecurringBlockSerializer(block).data)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        """Reject a pending (or any) block -> deleted."""
        block = RecurringBlock.all_objects.filter(user=request.user, pk=pk).first()
        if block is None:
            return Response({'error': 'Bloc introuvable.'}, status=status.HTTP_404_NOT_FOUND)
        block.delete()
        return Response({'deleted': 1})

    @action(detail=False, methods=['post'])
    def deduplicate(self, request):
        """Remove exact-duplicate recurring blocks (same day/time/type)."""
        from services.blocks_maintenance import dedupe_recurring_blocks
        return Response(dedupe_recurring_blocks(request.user))

    @action(detail=False, methods=['post'])
    def confirm_all(self, request):
        """Confirm every pending block at once (bulk 1-tap accept)."""
        updated = RecurringBlock.all_objects.filter(
            user=request.user, status=RecurringBlock.STATUS_PENDING
        ).update(status=RecurringBlock.STATUS_ACTIVE)
        # update() n'emet aucun signal: les blocs confirmes doivent pourtant
        # avoir leurs alarmes sans que l'utilisateur rouvre l'app.
        from services.apns import reveiller_utilisateur
        utilisateur = request.user
        transaction.on_commit(lambda: reveiller_utilisateur(utilisateur, "planning"))
        return Response({'confirmed': updated})

    @action(detail=False, methods=['delete'])
    def clear_all(self, request):
        """Delete all recurring blocks for the current user (incl. pending)."""
        deleted_count, _ = RecurringBlock.all_objects.filter(user=request.user).delete()

        # Also delete associated completions
        RecurringBlockCompletion.objects.filter(user=request.user).delete()

        # Reset onboarding to allow re-setup
        profile = request.user.profile
        profile.onboarding_completed = False
        profile.onboarding_step = 0
        profile.save()

        return Response({
            'message': f'{deleted_count} blocs supprimés',
            'deleted_count': deleted_count
        }, status=status.HTTP_200_OK)


# ============== RecurringBlockCompletion Views ==============

class RecurringBlockCompletionViewSet(viewsets.ModelViewSet):
    """ViewSet for recurring block completions."""

    serializer_class = RecurringBlockCompletionSerializer
    http_method_names = ['get', 'post', 'delete']

    def get_queryset(self):
        queryset = RecurringBlockCompletion.objects.filter(user=self.request.user)

        # Filter by date range
        start_date = self.request.query_params.get('start_date')
        end_date = self.request.query_params.get('end_date')

        if start_date:
            queryset = queryset.filter(date__gte=start_date)
        if end_date:
            queryset = queryset.filter(date__lte=end_date)

        return queryset

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    def create(self, request, *args, **kwargs):
        """Create or return existing completion (idempotent)."""
        recurring_block_id = request.data.get('recurring_block')
        date_str = request.data.get('date')

        # Check if completion already exists
        existing = RecurringBlockCompletion.objects.filter(
            user=request.user,
            recurring_block_id=recurring_block_id,
            date=date_str
        ).first()

        if existing:
            return Response(
                RecurringBlockCompletionSerializer(existing).data,
                status=status.HTTP_200_OK
            )

        return super().create(request, *args, **kwargs)

    @action(detail=False, methods=['delete'])
    def uncomplete(self, request):
        """Remove a completion by block and date."""
        recurring_block_id = request.query_params.get('recurring_block')
        date_str = request.query_params.get('date')

        if not recurring_block_id or not date_str:
            return Response(
                {'error': 'recurring_block et date requis.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        deleted, _ = RecurringBlockCompletion.objects.filter(
            user=request.user,
            recurring_block_id=recurring_block_id,
            date=date_str
        ).delete()

        if deleted:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(
            {'error': 'Complétion non trouvée.'},
            status=status.HTTP_404_NOT_FOUND
        )


# ============== RecurringBlockException Views ==============

class RecurringBlockExceptionViewSet(viewsets.ModelViewSet):
    """ViewSet for recurring block exceptions (skipped/cancelled occurrences)."""

    serializer_class = RecurringBlockExceptionSerializer
    http_method_names = ['get', 'post', 'delete']

    def get_queryset(self):
        queryset = RecurringBlockException.objects.filter(user=self.request.user)
        start_date = self.request.query_params.get('start_date')
        end_date = self.request.query_params.get('end_date')
        if start_date:
            queryset = queryset.filter(date__gte=start_date)
        if end_date:
            queryset = queryset.filter(date__lte=end_date)
        return queryset

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    def create(self, request, *args, **kwargs):
        """Create or return existing exception (idempotent)."""
        recurring_block_id = request.data.get('recurring_block')
        date_str = request.data.get('date')

        existing = RecurringBlockException.objects.filter(
            user=request.user,
            recurring_block_id=recurring_block_id,
            date=date_str
        ).first()

        if existing:
            return Response(
                RecurringBlockExceptionSerializer(existing).data,
                status=status.HTTP_200_OK
            )

        return super().create(request, *args, **kwargs)

    @action(detail=False, methods=['delete'])
    def restore(self, request):
        """Remove an exception by block and date (un-skip the occurrence)."""
        recurring_block_id = request.query_params.get('recurring_block')
        date_str = request.query_params.get('date')

        if not recurring_block_id or not date_str:
            return Response(
                {'error': 'recurring_block et date requis.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        deleted, _ = RecurringBlockException.objects.filter(
            user=request.user,
            recurring_block_id=recurring_block_id,
            date=date_str
        ).delete()

        if deleted:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(
            {'error': 'Exception non trouvée.'},
            status=status.HTTP_404_NOT_FOUND
        )


# ============== Task Views ==============

class GoalViewSet(viewsets.ModelViewSet):
    """CRUD des objectifs.

    Le queryset est filtré sur `request.user`: `get_object()` traverse ce même
    queryset, donc un id qui appartient à quelqu'un d'autre rend 404, pas 403
    (pas d'énumération d'ids).
    """

    serializer_class = GoalSerializer

    def get_queryset(self):
        queryset = Goal.objects.filter(user=self.request.user)

        status_filter = self.request.query_params.get('status')
        if status_filter:
            queryset = queryset.filter(status=status_filter)

        goal_type = self.request.query_params.get('type')
        if goal_type:
            queryset = queryset.filter(goal_type=goal_type)

        return queryset

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


class ReminderViewSet(viewsets.ModelViewSet):
    """Rappels autonomes de l'utilisateur, dont les occurrences recurrentes."""

    serializer_class = ReminderSerializer

    def get_queryset(self):
        queryset = Reminder.objects.filter(user=self.request.user)
        wanted = self.request.query_params.get('status')
        return queryset.filter(status=wanted) if wanted else queryset.exclude(status='cancelled')

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    def perform_update(self, serializer):
        reminder = serializer.save(status='pending', sent_at=None, delivered_count=0)
        return reminder

    def perform_destroy(self, instance):
        instance.status = 'cancelled'
        instance.save(update_fields=['status'])


class RecurrenceSeriesViewSet(viewsets.ModelViewSet):
    """Gestion explicite d'une serie, sans effacer ses occurrences passees."""

    serializer_class = RecurrenceSeriesSerializer

    def get_queryset(self):
        return RecurrenceSeries.objects.filter(user=self.request.user, active=True)

    def perform_create(self, serializer):
        from services.reminder_series import materialize
        series = serializer.save(user=self.request.user)
        materialize(series, timezone.localdate() + timedelta(days=35))

    @transaction.atomic
    def perform_update(self, serializer):
        from services.reminder_series import materialize
        series = serializer.instance
        today = timezone.localdate()
        Reminder.objects.filter(
            recurrence=series, occurrence_date__gte=today, status='pending',
        ).delete()
        Task.objects.filter(
            recurrence=series, occurrence_date__gte=today, completed=False,
        ).delete()
        series = serializer.save(generated_through=today - timedelta(days=1))
        materialize(series, today + timedelta(days=35))

    @transaction.atomic
    def perform_destroy(self, instance):
        today = timezone.localdate()
        instance.active = False
        instance.save(update_fields=['active'])
        Reminder.objects.filter(
            recurrence=instance, occurrence_date__gte=today, status='pending',
        ).update(status='cancelled')
        Task.objects.filter(
            recurrence=instance, occurrence_date__gte=today, completed=False,
        ).delete()


class TaskViewSet(viewsets.ModelViewSet):
    """ViewSet for task management."""

    serializer_class = TaskSerializer

    def get_queryset(self):
        # select_related: is_blocked lit la dependance; sans lui, une liste
        # de N taches chainees ferait N requetes de plus.
        queryset = Task.objects.filter(user=self.request.user).select_related('depends_on')

        # Filter by completed status
        completed = self.request.query_params.get('completed')
        if completed is not None:
            queryset = queryset.filter(completed=completed.lower() == 'true')

        # Filter by deadline
        has_deadline = self.request.query_params.get('has_deadline')
        if has_deadline is not None:
            if has_deadline.lower() == 'true':
                queryset = queryset.filter(deadline__isnull=False)
            else:
                queryset = queryset.filter(deadline__isnull=True)

        return queryset

    def perform_create(self, serializer):
        task = serializer.save(user=self.request.user)

        # Fan out to any automation the user wired up (n8n, etc.).
        try:
            from services.webhooks import dispatch
            dispatch(self.request.user, "task.created", {
                "task": {
                    "id": task.id,
                    "title": task.title,
                    "deadline": task.deadline.isoformat() if task.deadline else None,
                    "priority": task.priority,
                    "task_type": task.task_type,
                },
            })
        except Exception as e:
            logger.error(f"Webhook dispatch (task.created) failed: {e}")

        # Auto-schedule the task if it has a deadline or estimated duration
        if task.deadline or task.estimated_duration_minutes:
            try:
                scheduler = AIScheduler()
                scheduled_blocks = scheduler.generate_schedule(
                    user=self.request.user,
                    tasks=[task],
                    num_days=7
                )
                if scheduled_blocks:
                    logger.info(f"Auto-scheduled task '{task.title}' into {len(scheduled_blocks)} block(s)")
            except Exception as e:
                logger.error(f"Error auto-scheduling task '{task.title}': {e}")
                # Don't fail task creation if scheduling fails

    @action(detail=True, methods=['post'])
    def complete(self, request, pk=None):
        """Mark a task as completed.

        D9: routes through ``Task.mark_completed`` (the canonical sync helper
        added by T1) so ``Task.completed`` / ``completed_at``, the active
        ``ScheduledBlock.actually_completed`` and the ``TaskHistory`` record
        never diverge. The helper is idempotent and records history itself, so
        the view no longer touches those representations directly. A fallback
        replicates the same reconciliation on schemas without the helper.
        """
        task = self.get_object()

        serializer = TaskCompleteSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        actual_duration = serializer.validated_data.get('actual_duration_minutes')

        if hasattr(task, 'mark_completed'):
            task.mark_completed(actual_minutes=actual_duration)
        else:
            # Fallback for environments without the T1 sync helpers: keep the
            # exact prior behaviour (mark task, sync the active block, record
            # history) so the four representations stay consistent.
            task.completed = True
            task.completed_at = timezone.now()

            scheduled_time = None
            was_rescheduled = False
            reschedule_count = 0

            if actual_duration:
                scheduled_block = task.scheduled_blocks.filter(
                    actually_completed=False
                ).first()
                if scheduled_block:
                    scheduled_block.actually_completed = True
                    scheduled_block.actual_duration_minutes = actual_duration
                    scheduled_block.save()
                    scheduled_time = scheduled_block.start_time

                    reschedule_count = task.scheduled_blocks.count() - 1
                    was_rescheduled = reschedule_count > 0

                AIInsightsService().record_task_completion(
                    user=request.user,
                    task=task,
                    actual_duration=actual_duration,
                    scheduled_time=scheduled_time,
                    was_rescheduled=was_rescheduled,
                    reschedule_count=reschedule_count,
                )

            task.save()

        try:
            from services.webhooks import dispatch
            dispatch(request.user, "task.completed", {
                "task": {
                    "id": task.id,
                    "title": task.title,
                    "completed_at": task.completed_at.isoformat() if task.completed_at else None,
                    "actual_duration_minutes": actual_duration,
                },
            })
        except Exception as e:
            logger.error(f"Webhook dispatch (task.completed) failed: {e}")

        return Response(TaskSerializer(task).data)


# ============== Schedule Views ==============

class SchedulePlaceView(APIView):
    """Placer un événement PONCTUEL daté (équivalent REST de l'outil agent
    schedule_task_at, déplacement par identifiant, nuit et conflits).
    Exposé pour le MCP et les intégrations, car il
    n'existait AUCUN moyen hors chat de poser une tâche à une date."""

    def post(self, request):
        from services.agent.tools import harnais, schedule_task_at
        allowed = ('title', 'date', 'start_time', 'end_time',
                   'task_type', 'priority', 'description', 'scheduled_block_id', 'task_id','place_id')
        payload = {k: request.data.get(k) for k in allowed
                   if request.data.get(k) is not None}
        result = harnais.appeler(schedule_task_at, request.user, payload)
        return Response(
            {'success': result.success, 'message': result.message,
             'data': result.data},
            status=status.HTTP_200_OK if result.success
            else status.HTTP_400_BAD_REQUEST,
        )


class ScheduleView(APIView):
    """View for schedule management."""

    def get(self, request):
        """Get weekly schedule."""
        start_date_str = request.query_params.get('start_date')
        if start_date_str:
            try:
                start_date = date.fromisoformat(start_date_str)
            except ValueError:
                return Response(
                    {'error': 'Format de date invalide. Utilisez YYYY-MM-DD.'},
                    status=status.HTTP_400_BAD_REQUEST
                )
        else:
            start_date = timezone.now().date()

        end_date = start_date + timedelta(days=7)

        # Get recurring blocks for the week
        recurring_blocks = RecurringBlock.objects.filter(
            user=request.user,
            active=True
        )

        # Get scheduled task blocks
        scheduled_tasks = ScheduledBlock.objects.filter(
            user=request.user,
            date__gte=start_date,
            date__lt=end_date
        )

        # Get unscheduled tasks. « Non planifié » = aucun placement A VENIR,
        # pas « pas placé CETTE semaine » : l'ancienne requête faisait
        # réapparaître en « à planifier » toute tâche placée une autre semaine
        # (vécu: les matchs datés importés). Un placement passé non complété
        # reste « à planifier » (le rollover s'en occupe par ailleurs).
        from django.utils import timezone as _tz
        from django.db.models import Q
        # locked=True inclus sans regard a la date: un evenement date importe
        # (match, RDV) deja passe n'est pas « a planifier », il a eu lieu.
        future_scheduled_ids = ScheduledBlock.objects.filter(
            Q(date__gte=_tz.localdate()) | Q(locked=True),
            user=request.user,
        ).values_list('task_id', flat=True)
        unscheduled_tasks = Task.objects.filter(
            user=request.user,
            completed=False
        ).exclude(id__in=future_scheduled_ids)

        # Get recurring block completions for the week
        recurring_completions = RecurringBlockCompletion.objects.filter(
            user=request.user,
            date__gte=start_date,
            date__lt=end_date
        )

        # Get recurring block exceptions (skipped occurrences) for the week
        recurring_exceptions = RecurringBlockException.objects.filter(
            user=request.user,
            date__gte=start_date,
            date__lt=end_date
        )

        # Placement quotidien des blocs SOUPLES (sommeil/repas/sport placés autour
        # du fixe), pour que l'agenda les affiche à leur heure RÉELLE du jour (et
        # pas à l'heure figée du template). Les blocs fixes n'apparaissent pas ici
        # (ils gardent leur heure). start_time/end_time sont None si `skipped`.
        from services.scheduling.placement import place_day
        recurring_placements = []
        day_cursor = start_date
        while day_cursor < end_date:
            for placement in place_day(request.user, day_cursor):
                recurring_placements.append({
                    'date': day_cursor.isoformat(),
                    'recurring_block': placement['block_id'],
                    'start_time': placement['start_time'],
                    'end_time': placement['end_time'],
                    'skipped': placement['skipped'],
                    'preferred': placement['preferred'],
                    'shrunk': placement['shrunk'],
                    'overnight_kept': placement['overnight_kept'],
                    'reporte_au_lendemain': placement.get('reporte_au_lendemain'),
                })
            day_cursor += timedelta(days=1)

        source_context = {'request': request}
        data = {
            'recurring_blocks': RecurringBlockSerializer(recurring_blocks, many=True).data,
            'scheduled_tasks': ScheduledBlockSerializer(scheduled_tasks, many=True, context=source_context).data,
            'unscheduled_tasks': TaskSerializer(unscheduled_tasks, many=True, context=source_context).data,
            'recurring_completions': RecurringBlockCompletionSerializer(recurring_completions, many=True).data,
            'recurring_exceptions': RecurringBlockExceptionSerializer(recurring_exceptions, many=True).data,
            'recurring_placements': recurring_placements,
        }

        return Response(data)


class ScheduleGenerateView(APIView):
    """Generate a new schedule."""

    def post(self, request):
        """Generate schedule for user's tasks."""
        serializer = ScheduleGenerateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        start_date = serializer.validated_data.get('start_date') or timezone.now().date()
        force = serializer.validated_data.get('force', False)

        scheduler = AIScheduler()
        created_blocks = scheduler.generate_schedule(
            request.user,
            start_date=start_date,
            force=force
        )

        return Response({
            'created_blocks': ScheduledBlockSerializer(created_blocks, many=True).data,
            'count': len(created_blocks),
            # Spec §10: never hide an impossible plan — surface what did not
            # fit and why so the UI can propose compromises.
            'unplaced': getattr(scheduler, 'last_unplaced', []),
        })


class ScheduleReplanView(APIView):
    """Partial replan after a delay (spec §7).

    Body: {"resume_time": "HH:MM"} or {"delay_minutes": 30}. Locks fixed events
    and already-started activities, moves only the displaced flexible blocks
    after the resume time, and explains what changed.
    """

    def post(self, request):
        from services.replan import replan_after_delay

        resume_time = request.data.get('resume_time')
        delay_minutes = request.data.get('delay_minutes')
        if delay_minutes is not None:
            try:
                delay_minutes = int(delay_minutes)
            except (TypeError, ValueError):
                return Response(
                    {'error': 'delay_minutes doit être un entier.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        result = replan_after_delay(
            request.user, resume_time=resume_time, delay_minutes=delay_minutes
        )
        return Response(result)


class ScheduleProposalApplyView(APIView):
    """Apply a previously-proposed schedule change (spec §8 suggestion/semi-auto)."""

    def post(self, request):
        from services.replan import apply_proposal
        token = request.data.get('token')
        if not token:
            return Response({'error': 'token requis.'}, status=status.HTTP_400_BAD_REQUEST)
        result = apply_proposal(request.user, token)
        if result is None:
            return Response(
                {'error': 'Proposition introuvable ou déjà traitée.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(result)


class ScheduleUndoView(APIView):
    """Undo an applied schedule change (spec §8: automatique = annulable)."""

    def post(self, request):
        from services.replan import undo_change
        token = request.data.get('token')
        if not token:
            return Response({'error': 'token requis.'}, status=status.HTTP_400_BAD_REQUEST)
        result = undo_change(request.user, token)
        if result is None:
            return Response(
                {'error': 'Changement introuvable ou déjà annulé.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(result)


class ScheduleRollOverView(APIView):
    """Roll missed blocks forward (structural forgiveness — no red, no debt)."""

    def post(self, request):
        from services.rollover import roll_over_missed
        return Response(roll_over_missed(request.user))


class ScheduleResetDayView(APIView):
    """'Remettre à plat': rebase today on reality (bankruptcy antidote)."""

    def post(self, request):
        today = timezone.localdate()
        now_t = timezone.localtime().time()
        # Drop today's not-yet-done blocks, keep completed AND locked (sanctuary)
        # work, then regenerate around what remains.
        ScheduledBlock.objects.filter(
            user=request.user, date=today, actually_completed=False, locked=False
        ).delete()
        scheduler = AIScheduler()
        created = scheduler.generate_schedule(
            request.user, start_date=today, num_days=1,
            earliest_start={today: now_t},
        )
        return Response({
            'created_blocks': ScheduledBlockSerializer(created, many=True).data,
            'count': len(created),
            'unplaced': getattr(scheduler, 'last_unplaced', []),
        })


class StreakView(APIView):
    """Forgiving elastic streak (days you followed OR adjusted your plan)."""

    def get(self, request):
        from services.streak import compute_streak
        return Response(compute_streak(request.user))


class WeeklySummaryView(APIView):
    """Positive peak-end weekly summary (accomplishments only, tied to a stake)."""

    def get(self, request):
        from services.progress import weekly_summary
        return Response(weekly_summary(request.user))


class ScheduledBlockView(APIView):
    """Update a scheduled block (for drag & drop)."""

    def patch(self, request, block_id):
        """Update a scheduled block.

        D9: when the PATCH marks the block completed, the completion is applied
        through ``ScheduledBlock.mark_completed`` (the canonical sync helper
        added by T1) instead of a raw field write, so the parent ``Task`` and
        the ``TaskHistory`` record stay in sync. Other field updates (drag &
        drop of ``start_time`` / ``end_time``) still flow through the serializer.
        """
        try:
            block = ScheduledBlock.objects.get(id=block_id, user=request.user)
        except ScheduledBlock.DoesNotExist:
            return Response(
                {'error': 'Bloc non trouvé.'},
                status=status.HTTP_404_NOT_FOUND
            )

        data = {key: request.data[key] for key in request.data}
        completing = _as_bool(data.get('actually_completed'))
        completion_minutes = None
        if completing:
            # Route the completion transition through the helper rather than the
            # serializer so Task + TaskHistory are reconciled canonically.
            data.pop('actually_completed', None)
            completion_minutes = _as_int_or_none(data.pop('actual_duration_minutes', None))

        serializer = ScheduledBlockSerializer(block, data=data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        if any(k in serializer.validated_data for k in ('date', 'start_time', 'end_time')):
            from datetime import datetime as _dt, timedelta as _td
            from services.commute import task_commute_minutes
            from services.scheduling.overlap import MINUTES_PER_DAY, time_to_min
            from services.scheduling.placement import fixed_busy_intervals

            vd = serializer.validated_data
            candidate_date = vd.get('date', block.date)
            candidate_start = vd.get('start_time', block.start_time)
            # Le drag/drop du front n'envoie que {date, start_time}; la fin est
            # recalculée (durée préservée) DANS ScheduledBlockSerializer.update(),
            # APRÈS ce contrôle. On reproduit ici EXACTEMENT cette dérivation,
            # sinon le check porterait sur l'ancienne fin (faux accept ET faux reject).
            if vd.get('end_time'):
                candidate_end = vd['end_time']
            elif vd.get('start_time'):
                duration = (
                    _dt.combine(_dt.today(), block.end_time)
                    - _dt.combine(_dt.today(), block.start_time)
                )
                if duration.total_seconds() <= 0:
                    duration = _td(minutes=(block.task.estimated_duration_minutes or 60))
                candidate_end = (_dt.combine(_dt.today(), candidate_start) + duration).time()
            else:
                candidate_end = block.end_time

            profile = getattr(request.user, 'profile', None)
            before, after = task_commute_minutes(block.task, profile) if profile else (0, 0)
            s = time_to_min(candidate_start)
            e = time_to_min(candidate_end)
            # Bloc traversant minuit -> occupe [début, fin de journée] ce jour-là.
            if e <= s:
                candidate_interval = (max(0, s - before), MINUTES_PER_DAY)
            else:
                candidate_interval = (max(0, s - before), min(MINUTES_PER_DAY, e + after))

            # Murs FIXES uniquement (récurrents fixes + autres blocs planifiés,
            # soi-même exclu): un bloc SOUPLE cède, il ne bloque pas un déplacement.
            if block.task.place_id and block.task.place.confirmed:
                from services.agent.tools.commun import _reservation_conflict
                from services.scheduling.constraints import source_for
                failure = _reservation_conflict(request.user,candidate_date,s,e if e>s else e+1440,
                    source_for(block,candidate_date,scheduled=True),exclude_ids=[block.pk])
                if failure:
                    return Response({'error': failure.message, **failure.data},status=status.HTTP_400_BAD_REQUEST)
                walls = []
            else:
                walls = fixed_busy_intervals(request.user, candidate_date, exclude_scheduled_id=block.id)
            for busy_start, busy_end in walls:
                if candidate_interval[0] < busy_end and busy_start < candidate_interval[1]:
                    return Response(
                        {
                            'error': "Déplacement refusé: ce créneau chevauche une occupation existante.",
                            'conflict': {
                                'start_time': f"{busy_start // 60:02d}:{busy_start % 60:02d}",
                                'end_time': f"{busy_end // 60:02d}:{busy_end % 60:02d}",
                            },
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
        serializer.save()

        if completing:
            block.refresh_from_db()
            if hasattr(block, 'mark_completed'):
                block.mark_completed(actual_minutes=completion_minutes)
            else:
                # Fallback: preserve prior behaviour (flag-only write) on
                # schemas without the T1 sync helpers.
                block.actually_completed = True
                if completion_minutes is not None:
                    block.actual_duration_minutes = completion_minutes
                block.save()
            block.refresh_from_db()

        return Response(ScheduledBlockSerializer(block).data)


# ============== Conversation Views ==============

class ConversationView(APIView):
    """Get conversation history."""

    def get(self, request):
        """Return conversation messages."""
        limit = request.query_params.get('limit', 50)
        try:
            limit = int(limit)
        except ValueError:
            limit = 50

        messages = ConversationMessage.objects.filter(
            user=request.user
        ).order_by('-created_at')[:limit]

        # Reverse to get chronological order
        messages = list(reversed(messages))

        return Response(ConversationMessageSerializer(messages, many=True).data)


# ============== AI Insights Views ==============

class SuggestionsView(APIView):
    """Get AI-powered proactive suggestions."""

    def get(self, request):
        """Get suggestions for today or a specific date."""
        date_str = request.query_params.get('date')
        if date_str:
            try:
                target_date = date.fromisoformat(date_str)
            except ValueError:
                return Response(
                    {'error': 'Format de date invalide. Utilisez YYYY-MM-DD.'},
                    status=status.HTTP_400_BAD_REQUEST
                )
        else:
            target_date = timezone.now().date()

        limit = int(request.query_params.get('limit', 5))

        insights = AIInsightsService()
        suggestions = insights.get_proactive_suggestions(
            request.user,
            target_date=target_date,
            limit=limit
        )

        return Response({
            'suggestions': [
                {
                    'type': s.type,
                    'message': s.message,
                    'task_id': s.task_id,
                    'task_title': s.task_title,
                    'action': s.action,
                    'metadata': s.metadata,
                }
                for s in suggestions
            ],
            'date': target_date.isoformat(),
        })


class PatternsView(APIView):
    """Get user productivity patterns."""

    def get(self, request):
        """Analyze and return user patterns."""
        insights = AIInsightsService()
        patterns = insights.analyze_user_patterns(request.user)
        return Response(patterns)


class PredictDurationView(APIView):
    """Predict task duration based on history."""

    def post(self, request):
        """Predict duration for a task."""
        task_title = request.data.get('title', '')
        task_type = request.data.get('task_type', 'shallow')
        scheduled_time = request.data.get('scheduled_time')

        if scheduled_time:
            try:
                from datetime import time as dt_time
                parts = scheduled_time.split(':')
                scheduled_time = dt_time(int(parts[0]), int(parts[1]))
            except (ValueError, IndexError):
                scheduled_time = None

        insights = AIInsightsService()
        prediction = insights.predict_duration(
            request.user,
            task_title=task_title,
            task_type=task_type,
            scheduled_time=scheduled_time
        )

        return Response(prediction)


class ConflictsView(APIView):
    """Detect scheduling conflicts."""

    def get(self, request):
        """Get conflicts for the next N days."""
        date_str = request.query_params.get('date')
        if date_str:
            try:
                target_date = date.fromisoformat(date_str)
            except ValueError:
                return Response(
                    {'error': 'Format de date invalide. Utilisez YYYY-MM-DD.'},
                    status=status.HTTP_400_BAD_REQUEST
                )
        else:
            target_date = timezone.now().date()

        days_ahead = int(request.query_params.get('days', 7))

        insights = AIInsightsService()
        conflicts = insights.detect_conflicts(
            request.user,
            target_date=target_date,
            days_ahead=days_ahead
        )

        return Response({
            'conflicts': [
                {
                    'type': c.type,
                    'severity': c.severity,
                    'message': c.message,
                    'blocks_involved': c.blocks_involved,
                    'suggested_resolution': c.suggested_resolution,
                }
                for c in conflicts
            ],
            'count': len(conflicts),
        })


class SmartRescheduleView(APIView):
    """Handle smart rescheduling when tasks overflow."""

    def post(self, request):
        """Reschedule affected blocks after a task overflows."""
        block_id = request.data.get('block_id')
        actual_end_time = request.data.get('actual_end_time')

        if not block_id or not actual_end_time:
            return Response(
                {'error': 'block_id et actual_end_time requis.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            from datetime import time as dt_time
            parts = actual_end_time.split(':')
            end_time = dt_time(int(parts[0]), int(parts[1]))
        except (ValueError, IndexError):
            return Response(
                {'error': 'Format de temps invalide. Utilisez HH:MM.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        insights = AIInsightsService()
        result = insights.smart_reschedule(
            request.user,
            overflowed_block_id=int(block_id),
            actual_end_time=end_time
        )

        if 'error' in result:
            return Response(result, status=status.HTTP_400_BAD_REQUEST)

        return Response(result)


class NaturalLanguageScheduleView(APIView):
    """Parse and execute natural language scheduling requests."""

    def post(self, request):
        """Parse a natural language request and optionally execute it."""
        denied = ai_consent_denied(request.user)
        if denied is not None:
            return denied
        message = request.data.get('message', '')
        execute = request.data.get('execute', False)

        if not message:
            return Response(
                {'error': 'Message requis.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        insights = AIInsightsService()
        parsed = insights.parse_scheduling_request(request.user, message)

        response_data = {
            'parsed': parsed,
            'executed': False,
        }

        if execute and parsed.get('task_title'):
            result = insights.execute_scheduling_request(request.user, parsed)
            response_data['execution_result'] = result
            response_data['executed'] = True

        return Response(response_data)


# ============== Share Schedule Views ==============

class ShareScheduleView(APIView):
    """Create and manage schedule share links."""

    def get(self, request):
        """List all active share links for the user."""
        shares = SharedSchedule.objects.filter(user=request.user, is_active=True)
        return Response(SharedScheduleSerializer(shares, many=True).data)

    def post(self, request):
        """Create a new share link."""
        serializer = CreateShareSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        expires_at = None
        if serializer.validated_data.get('expires_in_days'):
            expires_at = timezone.now() + timedelta(days=serializer.validated_data['expires_in_days'])

        scope = serializer.validated_data.get('scope', SharedSchedule.SCOPE_WEEK)
        titre_defaut = 'Ma journée' if scope == SharedSchedule.SCOPE_TODAY else 'Mon planning'
        share = SharedSchedule.objects.create(
            user=request.user,
            title=serializer.validated_data.get('title') or titre_defaut,
            expires_at=expires_at,
            include_tasks=serializer.validated_data.get('include_tasks', False),
            scope=scope,
        )

        return Response(SharedScheduleSerializer(share).data, status=status.HTTP_201_CREATED)


class ShareScheduleDetailView(APIView):
    """Manage a specific share link."""

    def delete(self, request, share_id):
        """Deactivate a share link."""
        try:
            share = SharedSchedule.objects.get(id=share_id, user=request.user)
        except SharedSchedule.DoesNotExist:
            return Response(
                {'error': 'Lien de partage non trouve.'},
                status=status.HTTP_404_NOT_FOUND
            )

        share.is_active = False
        share.save()
        return Response({'message': 'Lien de partage desactive.'})


class PublicScheduleView(APIView):
    """View a shared schedule (public, no auth required)."""

    permission_classes = [AllowAny]

    def get(self, request, share_token):
        """Get shared schedule data."""
        try:
            share = SharedSchedule.objects.get(share_token=share_token)
        except SharedSchedule.DoesNotExist:
            return Response(
                {'error': 'Lien de partage invalide.'},
                status=status.HTTP_404_NOT_FOUND
            )

        if not share.is_valid():
            return Response(
                {'error': 'Ce lien de partage a expire ou a ete desactive.'},
                status=status.HTTP_410_GONE
            )

        # Increment view count
        share.view_count += 1
        share.save(update_fields=['view_count'])

        # Get recurring blocks
        recurring_blocks = RecurringBlock.objects.filter(
            user=share.user,
            active=True
        )

        # Un lien « journee » est VIVANT: il montre la journee du jour ou on
        # l'ouvre (heure murale America/Toronto), occurrences sautees exclues
        # et fenetres start/end_date respectees. Un lien « semaine » garde le
        # comportement historique: tout l'horaire recurrent.
        aujourd_hui = timezone.localdate()
        mode_journee = share.scope == SharedSchedule.SCOPE_TODAY
        if mode_journee:
            sautes = RecurringBlockException.objects.filter(
                user=share.user, date=aujourd_hui,
            ).values_list('recurring_block_id', flat=True)
            recurring_blocks = (recurring_blocks
                                .filter(day_of_week=aujourd_hui.weekday())
                                .filter(RecurringBlock.bounds_filter(aujourd_hui))
                                .exclude(id__in=list(sautes)))

        response_data = {
            'title': share.title,
            'owner': share.user.first_name or share.user.username,
            'scope': share.scope,
            'recurring_blocks': RecurringBlockSerializer(recurring_blocks, many=True).data,
            'scheduled_tasks': [],
        }
        if mode_journee:
            response_data['date'] = aujourd_hui.isoformat()

        # Include tasks if enabled
        if share.include_tasks:
            end_date = aujourd_hui + timedelta(days=1 if mode_journee else 7)
            scheduled_tasks = ScheduledBlock.objects.filter(
                user=share.user,
                date__gte=aujourd_hui,
                date__lt=end_date
            )
            response_data['scheduled_tasks'] = ScheduledBlockSerializer(scheduled_tasks, many=True).data

        return Response(response_data)


class PublicPlanningByUsernameView(APIView):
    """View a user's planning by username (public, no auth required)."""

    permission_classes = [AllowAny]

    def get(self, request, username):
        """Get a user's public planning data by username.

        S2: this endpoint used to leak every user's schedule AND room/location
        by username enumeration, bypassing the token-based share mechanism. It
        is now gated behind an explicit per-user opt-in
        (UserProfile.public_planning_enabled). Users who did not opt in are
        indistinguishable from a non-existent user (404 either way), so the
        endpoint can no longer be used to enumerate accounts. When a user did
        opt in, exact location/room info is stripped from the response.
        """
        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            return Response(
                {'error': 'Utilisateur introuvable.'},
                status=status.HTTP_404_NOT_FOUND
            )

        profile = getattr(user, 'profile', None)
        if profile is None or not getattr(profile, 'public_planning_enabled', False):
            # Do not reveal whether the account exists or simply did not opt in.
            return Response(
                {'error': 'Utilisateur introuvable.'},
                status=status.HTTP_404_NOT_FOUND
            )

        recurring_blocks = RecurringBlock.objects.filter(user=user, active=True)
        blocks_data = RecurringBlockSerializer(recurring_blocks, many=True).data

        # Strip exact location/room info from the public payload.
        for block in blocks_data:
            block.pop('location', None)

        return Response({
            'title': f'Planning de {user.first_name or user.username}',
            'owner': user.first_name or user.username,
            'username': user.username,
            'avatar_url': getattr(profile, 'avatar_url', None),
            'recurring_blocks': blocks_data,
            'scheduled_tasks': [],
        })


# ============== Web Push (VAPID) ==============
class PushPublicKeyView(APIView):
    """Return the public VAPID key so a client can subscribe."""

    def get(self, request):
        from django.conf import settings as _s
        return Response({"publicKey": _s.VAPID_PUBLIC_KEY})


class PushSubscribeView(APIView):
    """Register (or refresh) a Web Push subscription for the current user."""

    def post(self, request):
        from core.models import PushSubscription
        endpoint = request.data.get("endpoint")
        keys = request.data.get("keys") or {}
        p256dh = keys.get("p256dh") or request.data.get("p256dh")
        auth = keys.get("auth") or request.data.get("auth")
        if not (endpoint and p256dh and auth):
            return Response(
                {"error": "endpoint, keys.p256dh et keys.auth requis."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        _, created = PushSubscription.objects.update_or_create(
            endpoint=endpoint,
            defaults={
                "user": request.user,
                "p256dh": p256dh,
                "auth": auth,
                "user_agent": request.META.get("HTTP_USER_AGENT", "")[:300],
            },
        )
        from services.push import push_configured
        return Response(
            {"ok": True, "created": created, "active": push_configured()},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class PushUnsubscribeView(APIView):
    def post(self, request):
        from core.models import PushSubscription
        endpoint = request.data.get("endpoint")
        if not endpoint:
            return Response({"error": "endpoint requis."}, status=status.HTTP_400_BAD_REQUEST)
        deleted, _ = PushSubscription.objects.filter(
            user=request.user, endpoint=endpoint
        ).delete()
        return Response({"deleted": deleted})


class PushDeviceStatusView(APIView):
    """Statut du terminal courant, sans mettre son jeton dans l'URL."""

    def post(self, request):
        from core.models import AppareilPush, PushSubscription
        from services.apns import apns_configured
        from services.push import push_configured

        platform = request.data.get('platform')
        if platform == 'ios':
            token = request.data.get('token')
            if not isinstance(token, str) or not token.strip():
                return Response({'error': 'token requis.'}, status=status.HTTP_400_BAD_REQUEST)
            device = AppareilPush.objects.filter(user=request.user, token=token.strip()).first()
            configured = apns_configured()
            registered = device is not None
            authorized = bool(device and device.notifications_autorisees)
        elif platform == 'web':
            endpoint = request.data.get('endpoint')
            if not isinstance(endpoint, str) or not endpoint.strip():
                return Response({'error': 'endpoint requis.'}, status=status.HTTP_400_BAD_REQUEST)
            registered = PushSubscription.objects.filter(
                user=request.user, endpoint=endpoint.strip()).exists()
            configured = push_configured()
            authorized = registered
        else:
            return Response({'error': 'platform invalide.'}, status=status.HTTP_400_BAD_REQUEST)

        active = registered and authorized and configured
        reason = ('ready' if active else 'not_registered' if not registered
                  else 'permission_missing' if not authorized else 'server_unconfigured')
        return Response({'active': active, 'reason': reason})


class AppareilPushEnregistrerView(APIView):
    """Enregistre (ou rafraichit) un appareil iOS pour le reveil silencieux APNs.

    update_or_create par token: un token qui change de compte suit le compte.
    """

    def post(self, request):
        from core.models import AppareilPush
        token = request.data.get("token")
        if not isinstance(token, str) or not token.strip():
            return Response({"error": "token requis."}, status=status.HTTP_400_BAD_REQUEST)
        authorized = request.data.get('notifications_autorisees', False)
        if not isinstance(authorized, bool):
            return Response({'error': 'notifications_autorisees doit être un booléen.'},
                            status=status.HTTP_400_BAD_REQUEST)
        _, created = AppareilPush.objects.update_or_create(
            token=token.strip()[:200],
            defaults={
                "user": request.user,
                "plateforme": str(request.data.get("plateforme") or "ios")[:10],
                "app_version": str(request.data.get("app_version") or "")[:20],
                "user_agent": request.META.get("HTTP_USER_AGENT", "")[:300],
                'notifications_autorisees': authorized,
            },
        )
        # La seule trace qu'un telephone est inscrit (le guide la cherche);
        # jamais le jeton entier.
        logger.info(
            "appareil push enregistre: user=%s cree=%s app=%s jeton=%s...",
            request.user.pk, created, request.data.get("app_version") or "?", token.strip()[:8],
        )
        from services.apns import apns_configured
        return Response(
            {"ok": True, "created": created, "active": authorized and apns_configured()},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class TelemetrieAlarmesView(APIView):
    """Le telephone dit pourquoi un rappel est retombe en notification au
    lieu d'une alarme AlarmKit. Vecu 2026-09-01: un bloc cree app fermee a
    donne une notification a l'heure, pas une alarme, et rien ne disait si
    c'etait l'etat d'autorisation ou l'appel natif. Journal seulement, pas de
    stockage: c'est un outil de mise au point."""

    def post(self, request):
        motif = str(request.data.get("motif") or "")[:200]
        if not motif:
            return Response({"error": "motif requis."}, status=status.HTTP_400_BAD_REQUEST)
        logger.info(
            "repli alarmes: user=%s arriere_plan=%s app=%s motif=%s",
            request.user.pk, bool(request.data.get("arriere_plan")),
            str(request.data.get("app_version") or "?")[:20], motif,
        )
        if motif.startswith("bilan:"):
            # Le telephone a repose ses alarmes: le reveil est servi, le filet
            # n'a plus a relancer.
            from services.apns import confirmer_reveil
            confirmer_reveil(request.user.pk)
        return Response({"ok": True})


class AppareilPushRetirerView(APIView):
    """Retire un appareil du reveil silencieux (deconnexion). 200 meme si absent."""

    def post(self, request):
        from core.models import AppareilPush
        token = request.data.get("token")
        deleted = 0
        if isinstance(token, str) and token.strip():
            deleted, _ = AppareilPush.objects.filter(
                user=request.user, token=token.strip()
            ).delete()
        return Response({"deleted": deleted})


class PushTestView(APIView):
    """Send a test push to the current user's devices."""

    def post(self, request):
        from services.push import push_configured, send_to_user
        if not push_configured():
            return Response(
                {"error": "Web push non configuré (VAPID)."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        sent = send_to_user(
            request.user, "Planner AI",
            request.data.get("message") or "Notification de test ✅", url="/",
        )
        return Response({"sent": sent})


class PushSendView(APIView):
    """Send an arbitrary push notification to the current user's devices.

    Porte d'entrée unique pour l'agent IA et les clients MCP: un POST
    {title?, body} part vers tous les appareils autorises de l'utilisateur.
    """

    # Bornes partagées avec l'outil agent send_notification: un seul contrat
    # quel que soit le canal d'entrée (agent, REST direct, MCP).
    MAX_TITLE = 100
    MAX_BODY = 500

    def post(self, request):
        from services.notification_delivery import send_visible

        # Titre par défaut: la notification reste identifiable même si
        # l'appelant n'en fournit pas.
        title = (request.data.get("title") or "").strip() or "Planner AI"
        body = (request.data.get("body") or "").strip()
        if not body:
            return Response(
                {"error": "body requis."}, status=status.HTTP_400_BAD_REQUEST
            )
        # Bornes courtes: au-delà, la bannière système tronque et les services
        # de push plafonnent le payload de toute façon.
        if len(title) > self.MAX_TITLE:
            return Response(
                {"error": f"title trop long (max {self.MAX_TITLE} caractères)."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(body) > self.MAX_BODY:
            return Response(
                {"error": f"body trop long (max {self.MAX_BODY} caractères)."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        sent = send_visible(request.user, title, body, url="/")
        return Response({"sent": sent})


# ============== iCal calendar feed ==============
class CalendarFeedView(APIView):
    """Manage the current user's stable iCal subscription URL.

    GET  -> feed metadata + absolute https/webcal URLs (creates the feed lazily).
    POST -> rotate the token (revokes every existing calendar subscription).
    PATCH-> toggle include_tasks / is_active.
    """

    def _payload(self, request, feed):
        https_url = request.build_absolute_uri(feed.feed_path)
        return {
            "token": str(feed.token),
            "include_tasks": feed.include_tasks,
            "is_active": feed.is_active,
            "url": https_url,
            "webcal_url": https_url.replace("https://", "webcal://").replace(
                "http://", "webcal://"
            ),
            "access_count": feed.access_count,
            "last_accessed_at": feed.last_accessed_at,
        }

    def get(self, request):
        from core.models import CalendarFeed
        feed, _ = CalendarFeed.objects.get_or_create(user=request.user)
        return Response(self._payload(request, feed))

    def post(self, request):
        import uuid as _uuid
        from core.models import CalendarFeed
        feed, _ = CalendarFeed.objects.get_or_create(user=request.user)
        feed.token = _uuid.uuid4()
        feed.is_active = True
        feed.save(update_fields=["token", "is_active"])
        return Response(self._payload(request, feed))

    def patch(self, request):
        from core.models import CalendarFeed
        feed, _ = CalendarFeed.objects.get_or_create(user=request.user)
        if "include_tasks" in request.data:
            feed.include_tasks = bool(request.data["include_tasks"])
        if "is_active" in request.data:
            feed.is_active = bool(request.data["is_active"])
        feed.save(update_fields=["include_tasks", "is_active"])
        return Response(self._payload(request, feed))


class CalendarICSView(APIView):
    """Public, token-secured .ics feed that calendar apps subscribe to."""

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, token):
        from django.http import HttpResponse
        from django.db.models import F
        from core.models import CalendarFeed
        from services.ical import build_calendar

        try:
            feed = CalendarFeed.objects.select_related("user").get(token=token)
        except (CalendarFeed.DoesNotExist, ValueError, ValidationError):
            return Response(
                {"error": "Flux calendrier introuvable."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if not feed.is_active:
            return Response(
                {"error": "Ce flux a été désactivé."}, status=status.HTTP_410_GONE
            )

        ics = build_calendar(feed.user, include_tasks=feed.include_tasks)

        CalendarFeed.objects.filter(id=feed.id).update(
            access_count=F("access_count") + 1, last_accessed_at=timezone.now()
        )

        resp = HttpResponse(ics, content_type="text/calendar; charset=utf-8")
        resp["Content-Disposition"] = 'inline; filename="planner.ics"'
        resp["Cache-Control"] = "no-cache, max-age=0"
        return resp


# ============== Outbound webhooks (n8n / automation) ==============
class WebhookEndpointView(APIView):
    """List and create the current user's outbound webhooks."""

    def get(self, request):
        from core.models import WebhookEndpoint
        hooks = WebhookEndpoint.objects.filter(user=request.user)
        return Response([_webhook_dict(h) for h in hooks])

    def post(self, request):
        import secrets as _secrets
        from core.models import WebhookEndpoint

        url = (request.data.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return Response(
                {"error": "Une URL http(s) valide est requise."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        valid_events = {c[0] for c in WebhookEndpoint.EVENT_CHOICES}
        events = request.data.get("events") or []
        if not isinstance(events, list) or any(e not in valid_events for e in events):
            return Response(
                {"error": f"events doit être une liste parmi {sorted(valid_events)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        hook = WebhookEndpoint.objects.create(
            user=request.user,
            url=url,
            secret=request.data.get("secret") or _secrets.token_hex(16),
            events=events,
            description=(request.data.get("description") or "")[:200],
        )
        return Response(_webhook_dict(hook, reveal_secret=True), status=status.HTTP_201_CREATED)


class WebhookEndpointDetailView(APIView):
    """Update or delete a specific webhook."""

    def _get(self, request, hook_id):
        from core.models import WebhookEndpoint
        return WebhookEndpoint.objects.filter(id=hook_id, user=request.user).first()

    def patch(self, request, hook_id):
        hook = self._get(request, hook_id)
        if hook is None:
            return Response({"error": "Webhook introuvable."}, status=status.HTTP_404_NOT_FOUND)
        if "active" in request.data:
            hook.active = bool(request.data["active"])
        if "url" in request.data:
            hook.url = request.data["url"]
        if "events" in request.data:
            hook.events = request.data["events"]
        hook.save()
        return Response(_webhook_dict(hook))

    def delete(self, request, hook_id):
        hook = self._get(request, hook_id)
        if hook is None:
            return Response({"error": "Webhook introuvable."}, status=status.HTTP_404_NOT_FOUND)
        hook.delete()
        return Response({"deleted": 1})


class WebhookTestView(APIView):
    """Fire a sample event to the user's webhooks synchronously and report status."""

    def post(self, request):
        from services.webhooks import dispatch_sync
        results = dispatch_sync(
            request.user,
            "task.completed",
            {"test": True, "task": {"id": 0, "title": "Webhook de test Planner AI"}},
        )
        return Response(
            {"delivered_to": len(results), "results": [{"id": i, "status": s} for i, s in results]}
        )


# ============== Social co-presence ==============
class SocialConnectView(APIView):
    """Send a connection (friend) request by username; auto-accepts a reverse one."""

    def post(self, request):
        from core.models import Connection
        username = (request.data.get('username') or '').strip()
        if not username:
            return Response({'error': 'username requis.'}, status=status.HTTP_400_BAD_REQUEST)
        target = User.objects.filter(username__iexact=username).first()
        if target is None:
            return Response({'error': 'Utilisateur introuvable.'}, status=status.HTTP_404_NOT_FOUND)
        if target.id == request.user.id:
            return Response({'error': 'Impossible de se connecter à soi-même.'}, status=status.HTTP_400_BAD_REQUEST)

        # If they already sent me a request, accept it (mutual).
        reverse_c = Connection.objects.filter(from_user=target, to_user=request.user).first()
        if reverse_c:
            if reverse_c.status != 'accepted':
                reverse_c.status = 'accepted'
                reverse_c.accepted_at = timezone.now()
                reverse_c.save(update_fields=['status', 'accepted_at'])
            return Response({'status': 'accepted', 'connection_id': reverse_c.id})

        conn, created = Connection.objects.get_or_create(from_user=request.user, to_user=target)
        return Response(
            {'status': conn.status, 'connection_id': conn.id},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class SocialConnectionsView(APIView):
    """List accepted friends + incoming pending requests."""

    def get(self, request):
        from core.models import Connection
        accepted = Connection.objects.filter(status='accepted').filter(
            Q(from_user=request.user) | Q(to_user=request.user)
        ).select_related('from_user', 'to_user')
        friends = []
        for c in accepted:
            other = c.to_user if c.from_user_id == request.user.id else c.from_user
            friends.append({'user_id': other.id, 'username': other.username, 'connection_id': c.id})
        incoming = Connection.objects.filter(
            to_user=request.user, status='pending'
        ).select_related('from_user')
        pending = [
            {'connection_id': c.id, 'from_user_id': c.from_user_id, 'from_username': c.from_user.username}
            for c in incoming
        ]
        return Response({'friends': friends, 'pending_incoming': pending})


class SocialAcceptView(APIView):
    """Accept a received pending connection request."""

    def post(self, request, connection_id):
        from core.models import Connection
        conn = Connection.objects.filter(
            id=connection_id, to_user=request.user, status='pending'
        ).first()
        if conn is None:
            return Response({'error': 'Demande introuvable.'}, status=status.HTTP_404_NOT_FOUND)
        conn.status = 'accepted'
        conn.accepted_at = timezone.now()
        conn.save(update_fields=['status', 'accepted_at'])
        return Response({'status': 'accepted', 'connection_id': conn.id})


class SocialAvailabilityView(APIView):
    """Common free slots with an accepted friend on a date (co-presence)."""

    def get(self, request):
        from core.models import Connection
        from services.social import common_free

        friend_id = request.query_params.get('friend')
        if not friend_id:
            return Response({'error': 'friend requis.'}, status=status.HTTP_400_BAD_REQUEST)
        is_friend = Connection.objects.filter(status='accepted').filter(
            Q(from_user=request.user, to_user_id=friend_id)
            | Q(from_user_id=friend_id, to_user=request.user)
        ).exists()
        if not is_friend:
            return Response(
                {'error': "Cette personne n'est pas dans tes amis."},
                status=status.HTTP_403_FORBIDDEN,
            )
        friend = User.objects.filter(id=friend_id).first()
        if friend is None:
            return Response({'error': 'Introuvable.'}, status=status.HTTP_404_NOT_FOUND)

        date_str = request.query_params.get('date')
        try:
            target = date.fromisoformat(date_str) if date_str else timezone.localdate()
        except ValueError:
            return Response({'error': 'date invalide (YYYY-MM-DD).'}, status=status.HTTP_400_BAD_REQUEST)

        slots = common_free(request.user, friend, target)
        return Response({'friend': friend.username, 'date': str(target), 'common_free': slots})


def _webhook_dict(hook, reveal_secret=False):
    data = {
        "id": hook.id,
        "url": hook.url,
        "events": hook.events,
        "description": hook.description,
        "active": hook.active,
        "created_at": hook.created_at,
        "last_triggered_at": hook.last_triggered_at,
        "last_status": hook.last_status,
        "failure_count": hook.failure_count,
        "has_secret": bool(hook.secret),
    }
    if reveal_secret:
        # Returned once, at creation, so the user can configure their receiver.
        data["secret"] = hook.secret
    return data
