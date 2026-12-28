"""
Django settings for Planner AI backend.
"""
import os
import sys
from pathlib import Path
from datetime import timedelta

from dotenv import load_dotenv
import dj_database_url

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

# Rollout only for capable clients creating new conversations. Existing chats
# keep their engine, including pending human interactions during a rollback.
PLANNER_RUNTIME_DEFAULT = os.getenv('PLANNER_RUNTIME_DEFAULT', 'v2')
PLANNER_V3_USER_IDS = os.getenv('PLANNER_V3_USER_IDS', '')

DEBUG = os.getenv('DEBUG', 'False').lower() in ('true', '1', 'yes')

# Vrai sous `manage.py test` et sous pytest. Sert a couper tout appel sortant
# par defaut dans la suite (un test qui veut exercer un client passe par
# override_settings, jamais par les cles du poste) et a neutraliser les
# reglages de transport qui n'ont aucun sens hors d'un vrai serveur.
_EN_TEST = (len(sys.argv) > 1 and sys.argv[1] == 'test') or 'pytest' in sys.modules

# SECRET_KEY (S1): never ship a hardcoded fallback in production.
# Fail fast at boot when SECRET_KEY is missing and DEBUG is off; keep an
# insecure default ONLY for local development (DEBUG=True).
SECRET_KEY = os.getenv('SECRET_KEY')
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = 'django-insecure-dev-only-not-for-production'
    else:
        raise RuntimeError(
            'SECRET_KEY environment variable is required when DEBUG is False.'
        )

ALLOWED_HOSTS = [h.strip() for h in os.getenv('ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',')]

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    # Third party
    'rest_framework',
    'rest_framework.authtoken',  # per-user API tokens (used by the MCP server)
    'rest_framework_simplejwt',
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders',
    'cloudinary_storage',
    'cloudinary',
    # Local
    'core',
    'courriels',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'planner.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'planner.wsgi.application'

# Database
DATABASE_URL = os.getenv('DATABASE_URL')
if DATABASE_URL:
    DATABASES = {
        'default': dj_database_url.parse(DATABASE_URL)
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# Internationalization
LANGUAGE_CODE = 'fr-fr'
# Fuseau PRODUIT: le public est quebecois et toutes les heures de blocs sont
# des heures murales locales. Europe/Paris (heritage) faisait chercher les
# rappels sur l'horloge de Paris: un bloc de 9h se rappelait a 3h du matin
# Quebec, et le jour basculait a 18h (vecu: "je ne recois jamais de notifs").
TIME_ZONE = 'America/Toronto'
USE_I18N = True
USE_TZ = True

# Static files
STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Media files
MEDIA_URL = 'media/'
MEDIA_ROOT = BASE_DIR / 'media'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# REST Framework
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
        'rest_framework.authentication.TokenAuthentication',  # MCP per-user token
    ),
    'DEFAULT_PERMISSION_CLASSES': (
        'rest_framework.permissions.IsAuthenticated',
    ),
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 20,
    # Throttling (S3): default per-user and per-anon limits + tight scopes on
    # the expensive AI endpoints (chat / upload) to prevent cost abuse / DoS.
    'DEFAULT_THROTTLE_CLASSES': (
        'rest_framework.throttling.UserRateThrottle',
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.ScopedRateThrottle',
    ),
    'DEFAULT_THROTTLE_RATES': {
        'user': os.getenv('THROTTLE_RATE_USER', '1000/day'),
        'anon': os.getenv('THROTTLE_RATE_ANON', '50/day'),
        'chat': os.getenv('THROTTLE_RATE_CHAT', '30/min'),
        'upload': os.getenv('THROTTLE_RATE_UPLOAD', '20/min'),
        # Comptes anonymes : quotas resserres (anti-abus du mode sans
        # inscription). Scopes consommes par AnonymousChatThrottle (chat) et
        # AnonymousAuthView (creation de compte).
        'chat_anon': os.getenv('THROTTLE_RATE_CHAT_ANON', '10/min'),
        'auth_anon': os.getenv('THROTTLE_RATE_AUTH_ANON', '10/hour'),
        # Anti-abus du reset de mot de passe (spam d'emails / énumération).
        'password_reset': os.getenv('THROTTLE_RATE_PASSWORD_RESET', '10/hour'),
    },
}

# ---------------------------------------------------------------------------
# Email (reset de mot de passe). Sans SMTP configuré, backend CONSOLE: le mail
# part dans les logs Railway (lien de reset lisible là — dépannage manuel).
# Quand le domaine + fournisseur (Resend/SES/SMTP) seront en place, poser
# EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend + EMAIL_* +
# DEFAULT_FROM_EMAIL sur Railway. FRONTEND_URL = base des liens de reset.
# ---------------------------------------------------------------------------
EMAIL_BACKEND = os.getenv(
    'EMAIL_BACKEND', 'django.core.mail.backends.console.EmailBackend')
EMAIL_HOST = os.getenv('EMAIL_HOST', '')
EMAIL_PORT = int(os.getenv('EMAIL_PORT', '587'))
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', '')
EMAIL_USE_TLS = os.getenv('EMAIL_USE_TLS', 'True') == 'True'
DEFAULT_FROM_EMAIL = os.getenv('DEFAULT_FROM_EMAIL', 'Planner AI <no-reply@planner.local>')
FRONTEND_URL = os.getenv('FRONTEND_URL', 'https://day-wise-bot.vercel.app')

# JWT Settings
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(hours=1),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'AUTH_HEADER_TYPES': ('Bearer',),
}

# CORS Settings
CORS_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv('CORS_ALLOWED_ORIGINS', 'http://localhost:5173,http://localhost:8081,https://day-wise-bot.vercel.app').split(',')
]
# La coque native Capacitor sert le bundle depuis sa propre origine, pas depuis
# planneria.app: `capacitor://localhost` sur iOS (WKWebView), `https://localhost`
# sur Android. Sans elles, TOUTES les requetes de l'app installee meurent en
# preflight, y compris /auth/login/. Ajoutees en dur et pas via la variable
# d'environnement: elles font partie du produit, pas de la config d'un deploiement.
CORS_ALLOWED_ORIGINS += ['capacitor://localhost', 'https://localhost']
CORS_ALLOW_CREDENTIALS = True

# ============== Security hardening (S5) ==============
# Trust the X-Forwarded-Proto header from the Railway proxy so Django knows
# requests are HTTPS. Everything below only hardens when DEBUG=False so local
# HTTP development is unaffected.
CSRF_TRUSTED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        'CSRF_TRUSTED_ORIGINS',
        'https://day-wise-bot.vercel.app',
    ).split(',')
    if origin.strip()
]

# Pas sous les tests: le client de test emet du http et recevrait un 301 sur
# chaque requete. Mesure en CI le 2026-09-30, 203 assertions en echec, sur un
# arbre propre.
if not DEBUG and not _EN_TEST:
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000  # 1 year
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_CONTENT_TYPE_NOSNIFF = True

# Google OAuth
GOOGLE_CLIENT_ID = os.getenv('GOOGLE_CLIENT_ID', '')
# Audiences Google ACCEPTEES pour l'ID token. Le web envoie aud=client web;
# l'app iOS native (GoogleSignIn SDK via serverClientID) envoie aussi le client
# web en principe, mais accepter une liste protege un cycle TestFlight si un
# token arrive avec l'audience du client iOS. Extensible par la variable
# d'environnement GOOGLE_EXTRA_CLIENT_IDS (liste separee par des virgules).
GOOGLE_ALLOWED_CLIENT_IDS = [
    cid.strip()
    for cid in ([GOOGLE_CLIENT_ID] + os.getenv('GOOGLE_EXTRA_CLIENT_IDS', '').split(','))
    if cid.strip()
]
# Sign in with Apple audience(s): web Services ID and/or native bundle ID,
# comma-separated (e.g. "com.planner.web,com.planner.app").
APPLE_CLIENT_ID = os.getenv('APPLE_CLIENT_ID', '')
# Revocation Sign in with Apple (exigence Apple liee a la suppression de
# compte): cle « Sign in with Apple » du portail developpeur. Le .p8 complet
# vit dans la variable d'environnement, jamais dans le depot.
APPLE_SIGNIN_KEY_ID = os.getenv('APPLE_SIGNIN_KEY_ID', '')
APPLE_SIGNIN_PRIVATE_KEY = os.getenv('APPLE_SIGNIN_PRIVATE_KEY', '')
APPLE_TEAM_ID = os.getenv('APPLE_TEAM_ID', '')

# ============== Web Push (VAPID) ==============
# Push notifications for the PWA and downstream apps. Generate a keypair once
# and set these on Railway. Absent -> push disabled (degrades silently).
VAPID_PUBLIC_KEY = os.getenv('VAPID_PUBLIC_KEY', '')
VAPID_PRIVATE_KEY = os.getenv('VAPID_PRIVATE_KEY', '')
VAPID_SUBJECT = os.getenv('VAPID_SUBJECT', 'mailto:tokamdarius@gmail.com')

# ============== Reveil silencieux iOS (APNs) ==============
# Quand un bloc change cote serveur, un push background reveille l'app iOS
# qui relit le planning et pose ses alarmes locales (services/apns.py).
# APNS_AUTH_KEY = contenu complet du fichier .p8, lignes BEGIN/END comprises
# (les "\n" litteraux d'une variable Railway sont normalises a la lecture).
# Absent -> reveil desactive (degrade silencieusement).
APNS_TEAM_ID = os.getenv('APNS_TEAM_ID', '')
APNS_KEY_ID = os.getenv('APNS_KEY_ID', '')
APNS_AUTH_KEY = os.getenv('APNS_AUTH_KEY', '')
APNS_BUNDLE_ID = os.getenv('APNS_BUNDLE_ID', 'com.tokamdarius.planner')

# ============== LLM Configuration ==============
# The desktop may point at a private key file instead of duplicating its contents.
# Offline tests must never load a real OpenAI credential.
def _openai_key():
    if _EN_TEST:
        return ''
    key = os.getenv('OPENAI_API_KEY', '').strip()
    filename = os.getenv('OPENAI_API_KEY_FILE')
    if key or not filename:
        return key
    import re
    from django.core.exceptions import ImproperlyConfigured
    try:
        content = Path(filename).expanduser().read_text(encoding='utf-8-sig')
    except (OSError, UnicodeError):
        raise ImproperlyConfigured('Cannot read OPENAI_API_KEY_FILE.') from None
    keys = re.findall(r'sk-[A-Za-z0-9_-]{30,}', content)
    if len(keys) != 1:
        raise ImproperlyConfigured('Expected exactly one key in OPENAI_API_KEY_FILE.')
    return keys[0]


LLM_PROVIDER = 'gemini' if _EN_TEST else os.getenv('LLM_PROVIDER', 'gemini').lower()
OPENAI_API_KEY = _openai_key()
OPENAI_MODEL = os.getenv('OPENAI_MODEL', 'gpt-5.5')
OPENAI_API_BASE = 'https://api.openai.com/v1'
PLANNER_RUNTIME_MODEL = (OPENAI_MODEL if LLM_PROVIDER == 'openai'
                         else os.getenv('PLANNER_RUNTIME_MODEL', 'deepseek-flash'))

# Gemini API (Google)
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '')

# Claude API (Anthropic)
ANTHROPIC_API_KEY = os.getenv('ANTHROPIC_API_KEY', '')

# DeepSeek API (OpenAI-compatible; base_url https://api.deepseek.com).
# deepseek-v4-pro supports thinking mode together with tool calling. Reasoning
# effort is 'high' by default; set DEEPSEEK_THINKING=false to run the faster
# non-thinking path. The key is a BACKEND secret (never the frontend / VITE_).
DEEPSEEK_API_KEY = '' if LLM_PROVIDER == 'openai' else os.getenv('DEEPSEEK_API_KEY', '')
DEEPSEEK_MODEL = os.getenv('DEEPSEEK_MODEL', 'deepseek-v4-pro')
DEEPSEEK_REASONING_EFFORT = os.getenv('DEEPSEEK_REASONING_EFFORT', 'high')
DEEPSEEK_THINKING = os.getenv('DEEPSEEK_THINKING', 'true').lower() == 'true'
DEEPSEEK_MAX_TOKENS = int(os.getenv('DEEPSEEK_MAX_TOKENS', '8192'))

# Agent v2: garde-fous de disponibilite et de cout (services/agent_v2/agent.py).
# DELAI_TOUR: duree murale maximale d'un tour (AGIR + DIRE), en secondes.
# Au-dela, le tour est tronque et se degrade vers registre + repli au lieu de
# tenir la connexion SSE ouverte indefiniment (incident du 2026-08-29: 397 s).
# BUDGET_JETONS_*: coupe-circuit contre l'emballement, pas un optimiseur de
# cout. Appliques via UsageLimits de pydantic-ai: le depassement leve
# UsageLimitExceeded, deja gere en repli. BUDGET_JETONS_JOUR est suivi en base
# (core.BudgetJetonsJournalier) et bloque les phases LLM du tour.
AGENT_V2_DELAI_TOUR = float(os.getenv('AGENT_V2_DELAI_TOUR', '180'))
AGENT_MODELE_DELAI = int(os.getenv('AGENT_MODELE_DELAI', '25'))
AGENT_DECISION_DELAI = float(os.getenv('AGENT_DECISION_DELAI', '12'))
AGENT_MAX_JUGEMENTS = int(os.getenv('AGENT_MAX_JUGEMENTS', '6'))
AGENT_RESERVATION_INITIALE = int(os.getenv('AGENT_RESERVATION_INITIALE', '12000'))
AGENT_MAX_JETONS_APPEL = int(os.getenv('AGENT_MAX_JETONS_APPEL', '120000'))
AGENT_MAX_JETONS_SORTIE = int(os.getenv('AGENT_MAX_JETONS_SORTIE', '4096'))
# Plafond de sortie pour l'extraction de documents (phase='extraction').
# Déconnecté du plafond du chat : un horaire structuré en JSON dépasse
# largement les ~100 jetons du chat, et l'API tronquait la réponse
# (finish_reason=MAX_TOKENS) quand les deux partageaient le même plafond.
EXTRACTION_MAX_JETONS_SORTIE = int(os.getenv('EXTRACTION_MAX_JETONS_SORTIE', '4096'))
AGENT_V2_BUDGET_JETONS_AGIR = int(os.getenv('AGENT_V2_BUDGET_JETONS_AGIR', '300000'))
AGENT_V2_BUDGET_JETONS_DIRE = int(os.getenv('AGENT_V2_BUDGET_JETONS_DIRE', '100000'))
AGENT_V2_BUDGET_JETONS_JOUR = int(os.getenv('AGENT_V2_BUDGET_JETONS_JOUR', '2000000'))
# Plafond journalier resserre pour les comptes anonymes (anti-abus du mode
# sans inscription). Quand il est epuise, le tour suggere la creation d'un
# compte pour continuer (voir PROSE_BUDGET_JOUR_ANON dans agent.py).
AGENT_V2_BUDGET_JETONS_JOUR_ANON = int(os.getenv('AGENT_V2_BUDGET_JETONS_JOUR_ANON', '400000'))

# Couche de jugement (services/agent_v2/jugement.py): des decisions typees
# (choice/score/noul) au lieu des regex d'intention ecrites a la main.
# Fournisseur principal : Jev, un modele de decision non autoregressif.
# JEV_API_KEY est un secret backend: jamais journalisee, jamais stockee,
# elle ne sort que dans l'en-tete Authorization de l'appel Jev. A defaut,
# le client accepte aussi TYPESAFE_API_KEY (convention des SDK officiels).
# Sans cle, le repli est un LLM en sortie structuree (JUGEMENT_REPLI_LLM="0"
# pour le couper: les jugements deviennent alors indisponibles).
# JUGEMENT_SEUIL_DECISION: confiance minimale pour qu'une reponse devienne
# une decision exploitable par le code; en dessous c'est "incertain" et
# l'appelant applique le comportement prudent (demander, jamais executer).
# Coupes par defaut sous les tests, comme LIRE_OMBRE et pour la meme raison:
# sans cela chaque tour de test appelait Jev (2,5 s de delai) puis son repli
# LLM, la suite passait de 12 minutes a plusieurs heures et consommait du
# credit reel (mesure du 2026-09-29). Juge indisponible = comportement prudent,
# qui est justement ce que la suite doit verifier par defaut.
JEV_API_KEY = '' if _EN_TEST else os.getenv('JEV_API_KEY', '')
# Convention des SDK officiels, lue par jugement._cle_jev via ce reglage (et
# non via os.environ): sinon la coupure de test serait contournee.
TYPESAFE_API_KEY = '' if _EN_TEST else os.getenv('TYPESAFE_API_KEY', '')
# Endpoint officiel verifie sur docs.typesafe.ai (quickstart + reference API).
# thejevai.com est un tiers non affilie a TypeSafe: ne pas l'utiliser.
JEV_API_URL = os.getenv('JEV_API_URL', 'https://api.typesafe.ai/v1/systemone')
JEV_MODEL = os.getenv('JEV_MODEL', 'jev-latest')
JEV_TIMEOUT = float(os.getenv('JEV_TIMEOUT', '2.5'))
JUGEMENT_SEUIL_DECISION = float(os.getenv('JUGEMENT_SEUIL_DECISION', '0.8'))
# Force sous les tests, comme les deux cles: une variable d'environnement
# rouvrirait sinon le repli et la suite repartirait vers un fournisseur.
JUGEMENT_REPLI_LLM = '0' if _EN_TEST else os.getenv('JUGEMENT_REPLI_LLM', '1')

# LIRE en mode ombre (services/agent_v2/lecture.py): une lecture typee du
# message tape, journalisee a cote des lecteurs regex geles, qui ne decide rien.
# Active quand la variable est absente; "0" ou "false" la coupe. Coupee par
# defaut sous `manage.py test` et sous pytest (pytest.ini existe): chaque tour
# de test partirait sinon vers le fournisseur avec les cles du poste. Les
# valeurs restent des chaines, lues par lecture.py: une valeur mal formee ne
# doit pas empecher le demarrage.
LIRE_OMBRE = os.getenv('LIRE_OMBRE', '0' if _EN_TEST else '1')
LIRE_MODELES = os.getenv('LIRE_MODELES', f'{OPENAI_MODEL},gemini-2.5-flash'
                         if LLM_PROVIDER == 'openai' else 'deepseek-flash,gemini-2.5-flash')
LIRE_ATTENTE_S = os.getenv('LIRE_ATTENTE_S', '1.5')
# Les regles ou la lecture DECIDE (services/agent_v2/regles.py), une par nom.
# "" garde le mode ombre seul; retirer un nom coupe sa regle sans deploiement.
LIRE_REGLES = os.getenv('LIRE_REGLES', 'formulaire_cours,creneaux')

# Hugging Face API (fallback for Gemini vision)
HF_API_KEY = os.getenv('HF_API_KEY', '')
# Secret partagé serveur MCP <-> backend pour l'échange de codes OAuth
MCP_OAUTH_SECRET = os.getenv('MCP_OAUTH_SECRET', '')
HF_MODEL = os.getenv('HF_MODEL', 'Qwen/Qwen2.5-VL-72B-Instruct')

# Cloudinary (for media storage in production)
# Supports both CLOUDINARY_URL format and separate variables
CLOUDINARY_URL = os.getenv('CLOUDINARY_URL', '')
CLOUDINARY_CLOUD_NAME = os.getenv('CLOUDINARY_CLOUD_NAME', '')
CLOUDINARY_API_KEY = os.getenv('CLOUDINARY_API_KEY', '')
CLOUDINARY_API_SECRET = os.getenv('CLOUDINARY_API_SECRET', '')

# Parse CLOUDINARY_URL if separate vars not provided
# Format: cloudinary://<api_key>:<api_secret>@<cloud_name>
if CLOUDINARY_URL and not (CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY):
    import re
    match = re.match(r'cloudinary://([^:]+):([^@]+)@(.+)', CLOUDINARY_URL)
    if match:
        CLOUDINARY_API_KEY = match.group(1)
        CLOUDINARY_API_SECRET = match.group(2)
        CLOUDINARY_CLOUD_NAME = match.group(3)

# STORAGES (B5): Django 5.1+ removed DEFAULT_FILE_STORAGE / STATICFILES_STORAGE
# in favor of the STORAGES dict. Default to local media + WhiteNoise static;
# switch the "default" backend to Cloudinary when its credentials are present.
STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
}

if CLOUDINARY_CLOUD_NAME and CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET:
    CLOUDINARY_STORAGE = {
        'CLOUD_NAME': CLOUDINARY_CLOUD_NAME,
        'API_KEY': CLOUDINARY_API_KEY,
        'API_SECRET': CLOUDINARY_API_SECRET,
    }
    STORAGES['default'] = {
        'BACKEND': 'cloudinary_storage.storage.MediaCloudinaryStorage',
    }

# File Upload Settings
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024  # 10 MB
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024  # 10 MB

# Logging
# D6: never force services/core loggers to DEBUG in production (can leak
# sensitive payloads). Gate the verbose level on DEBUG.
APP_LOG_LEVEL = 'DEBUG' if DEBUG else 'INFO'
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'INFO',
    },
    'loggers': {
        'django': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
        # httpx journalise a INFO l'URL complete de chaque requete; celle
        # d'APNs contient le jeton d'appareil en clair (/3/device/<token>).
        'httpx': {'handlers': ['console'], 'level': 'WARNING', 'propagate': False},
        'httpcore': {'handlers': ['console'], 'level': 'WARNING', 'propagate': False},
        'services': {
            'handlers': ['console'],
            'level': APP_LOG_LEVEL,
            'propagate': False,
        },
        'core': {
            'handlers': ['console'],
            'level': APP_LOG_LEVEL,
            'propagate': False,
        },
    },
}
