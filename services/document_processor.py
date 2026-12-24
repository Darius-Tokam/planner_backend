"""
Document processing service using pdfplumber text extraction + LLM structuring.
Fallback to Gemini Vision for scanned PDFs.
Includes caching to avoid re-processing identical documents.
"""
import base64
import hashlib
import json
import logging
import os
import re
import tempfile
import time as time_module
from copy import copy, deepcopy
from concurrent.futures import Future
from contextvars import copy_context
from math import ceil
from functools import wraps
from io import BytesIO
from typing import Optional, Tuple
from contextlib import contextmanager, nullcontext

import fitz  # PyMuPDF
from PIL import Image
from django.conf import settings
from django.db import transaction
from django.utils import timezone

# Import our new PDF text extractor + resource-cap guards (S4 hardening)
from services.pdf_extractor import (
    PDFTextExtractor,
    MAX_PDF_PAGES,
    MAX_RENDER_PIXELS,
    max_zoom_for_page,
)
from services.word_extractor import (
    WordExtractionError, WordServiceUnavailable, extract_word_text,
)

# S4: cap the streamed download size and the vision rasterization zoom.
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024  # 25 MB
PDF_RENDER_ZOOM = 3  # ~216 DPI at zoom=3

# Les photos sont envoyees a Gemini en PNG inline: une photo 12 MP
# re-encodee depasse vite les limites de l'API. On downscale au-dela de
# 2000 px sur le grand cote (comme le path PDF), largement suffisant
# pour lire un horaire.
MAX_IMAGE_SIDE_PX = 2000

# Generic message persisted to / returned to the client on processing failure.
# Raw exception strings must never leak to users (they can expose internals).
GENERIC_PROCESSING_ERROR = (
    "Le traitement du document a échoué. "
    "Vérifiez le fichier et réessayez, ou contactez le support."
)

# Message persisted when every LLM provider answered but none produced valid
# JSON. The file itself is fine: the failure is on our side, so the user
# should simply retry, not resend a "clearer" file.
PARSE_PROCESSING_ERROR = (
    "L'analyse du document a échoué à cause d'un problème technique "
    "temporaire de notre côté. Réessayez dans un instant."
)
WORD_PROCESSING_ERROR = "Impossible de lire ce document Word. Vérifie qu'il n'est pas protégé ou endommagé."
WORD_SERVICE_ERROR = "La lecture des anciens fichiers .doc est momentanément indisponible. Réessaie plus tard."


class DocumentResolutionError(ValueError):
    """Refus métier sûr à afficher lors d'une précision documentaire."""


class DocumentParseError(ValueError):
    """Le LLM a répondu mais son JSON est invalide, après tous les essais."""

try:
    from google import genai
    from google.genai import types
    GEMINI_AVAILABLE = True
except ImportError:
    GEMINI_AVAILABLE = False

try:
    from huggingface_hub import InferenceClient
    HF_AVAILABLE = True
except ImportError:
    HF_AVAILABLE = False

try:
    # Lecture des photos iPhone (HEIC/HEIF). Absent par defaut: _load_image
    # leve alors une erreur EXPLICITE au lieu d'un crash PIL obscur.
    from pillow_heif import register_heif_opener
    HEIF_AVAILABLE = True
except ImportError:
    register_heif_opener = None
    HEIF_AVAILABLE = False

from datetime import time as dt_time
from core.models import UploadedDocument, RecurringBlock
from services.schedule_intent import has_schedule_signal
from services.scheduling.overlap import find_recurring_conflicts
from utils.helpers import is_retryable_error, run_in_background
from services.agent_v2.trace_tour import trace_courante
from services.agent_v2.budget_tour import appel_fournisseur, borne_texte, ouvrir_trace, fermer_trace

logger = logging.getLogger(__name__)


def _retry_extraction(max_retries, base_delay):
    """Chaque tentative reste dans le délai et ne journalise aucun secret."""
    def decorate(func):
        @wraps(func)
        def call(self, *args, **kwargs):
            for attempt in range(max_retries + 1):
                self._verifier_echeance()
                try:
                    return func(self, *args, **kwargs)
                except Exception as exc:
                    if attempt == max_retries or not is_retryable_error(exc):
                        raise
                    delay = min(base_delay * (2 ** attempt), 30)
                    trace = trace_courante.get()
                    if trace is None or trace.restant() <= delay:
                        raise TimeoutError('Délai insuffisant pour réessayer') from None
                    logger.warning('Nouvelle tentative %s pour %s (%s)',
                                   attempt + 1, func.__name__, type(exc).__name__)
                    time_module.sleep(delay)
        return call
    return decorate

# Below this extraction confidence, a block is created as 'pending' (hidden from
# the planning until the user confirms it) instead of activated silently.
PENDING_CONFIDENCE_THRESHOLD = 0.6


def compute_block_confidence(*, start_defaulted, end_defaulted, title_generic, llm_confidence=None,
                           day_ambiguous=False):
    """Confidence 0-1 that an extracted block is correct.

    Deterministic completeness score (penalise defaulted times / a generic
    title / an ambiguous day), optionally blended with the model's own
    per-item confidence when the extraction JSON provides one. Kept pure +
    module-level so it is unit-testable.
    """
    score = 1.0
    if start_defaulted:
        score -= 0.35
    if end_defaulted:
        score -= 0.20
    if title_generic:
        score -= 0.25
    if day_ambiguous:
        # Jour resolu par heuristique (ex: "M" seul -> mardi ou mercredi):
        # on ne veut PAS que ce bloc parte en planification sans validation.
        # 1.0 - 0.45 = 0.55 < PENDING_CONFIDENCE_THRESHOLD (0.6) -> pending.
        score -= 0.45
    score = max(0.0, min(1.0, score))
    if llm_confidence is not None:
        try:
            lc = float(llm_confidence)
            if 0.0 <= lc <= 1.0:
                score = (score + lc) / 2.0
        except (TypeError, ValueError):
            pass
    return round(score, 3)


def parse_time_string(time_str: str) -> Optional[dt_time]:
    """
    Parse a time string like "08:00", "8h30" or "8h" to a time object.

    Les minutes sont conservees EXACTES: l'ancien arrondi silencieux au
    quart d'heure (8h07 -> 8h00) detruisait de l'information sans prevenir.
    Si une quantisation est un jour necessaire en aval, elle se fera
    explicitement la-bas, pas ici.

    Args:
        time_str: Time string in HH:MM, "8h30" or "8h" format

    Returns:
        time object or None if parsing fails
    """
    if not time_str:
        return None
    try:
        s = str(time_str).strip().lower().replace('h', ':').replace(' ', '')
        parts = s.split(':')
        if len(parts) >= 2:
            hour = int(parts[0])
            minute = int(parts[1]) if parts[1] else 0
            if 0 <= hour <= 23 and 0 <= minute <= 59:
                return dt_time(hour, minute)
    except (ValueError, TypeError) as e:
        logger.warning(f"Could not parse time string '{time_str}': {e}")
    return None


def is_night_shift(start_time: dt_time, end_time: dt_time) -> bool:
    """
    Determine if a work shift is a night shift.

    A night shift is when:
    - Work starts after 20:00 OR
    - Work ends before 08:00 (next day) OR
    - End time is before start time (crosses midnight)

    Args:
        start_time: Shift start time
        end_time: Shift end time

    Returns:
        bool: True if it's a night shift
    """
    if start_time is None or end_time is None:
        return False

    # Crosses midnight (end time < start time)
    if end_time < start_time:
        return True

    # Starts after 20:00
    if start_time.hour >= 20:
        return True

    # Ends very early (before 8:00) but doesn't cross midnight
    # This would be unusual, but let's handle it
    if end_time.hour < 8 and start_time.hour < 8:
        return True

    return False


class DocumentProcessor:
    """
    Process uploaded documents (PDF, images) using Gemini Vision.

    Extracts schedule information from course schedules and work schedules.
    """

    # Version du pipeline d'extraction. Incrementer a chaque evolution de
    # prompt ou de structure: le cache par hash de fichier ne doit JAMAIS
    # resservir une extraction d'une version anterieure (vecu: une photo de
    # matchs re-importee resservait l'extraction SANS dates d'avant le fix).
    # v3 (2026-09-27): prompt durci (M seul positionnel, heures exactes),
    # parse_time_string sans arrondi, _resolve_day, canal d'avertissements.
    EXTRACTION_VERSION = 4

    # Unified extraction prompt that extracts all types of schedule data
    UNIFIED_EXTRACTION_PROMPT = """Tu es un expert en extraction de données d'emploi du temps. Analyse cette image avec une EXTRÊME PRÉCISION.

=== ÉTAPE 1: IDENTIFIER LA STRUCTURE ===
Regarde attentivement l'image et identifie:
- Est-ce une GRILLE (tableau avec jours en colonnes et heures en lignes)?
- Est-ce une LISTE (événements listés un par un)?
- Où sont les JOURS? (en haut? sur le côté?)
- Où sont les HEURES? (à gauche? dans chaque case?)

=== ÉTAPE 2: LIRE CHAQUE CELLULE/BLOC ===
Pour CHAQUE bloc coloré ou case remplie:
1. Note le JOUR de la colonne
2. Note l'HEURE DE DÉBUT (regarder l'axe des heures à gauche)
3. Note l'HEURE DE FIN (fin du bloc sur l'axe des heures)
4. Note le CONTENU (nom du cours, code, salle, prof)

=== FORMATS DE PLANNING COURANTS ===

FORMAT GRILLE UNIVERSITAIRE:
- Colonnes = Jours (Lun, Mar, Mer, Jeu, Ven)
- Lignes = Créneaux horaires (8h, 9h, 10h...)
- Cases = Cours avec code + nom + salle

FORMAT PLANNING TRAVAIL:
- Peut être hebdomadaire ou mensuel
- Cherche les horaires de shift (ex: "9h-17h", "14h-22h")

FORMAT LISTE/AGENDA:
- Événements listés avec date et heure

=== CONVERSION DES JOURS ===
TOUJOURS convertir en français minuscule:
- Lun/L/Mon/Monday/Lu → "lundi"
- Mar/Ma/Tue/Tuesday → "mardi"
- Mer/Me/Wed/Wednesday → "mercredi"
- Jeu/Je/Thu/Thursday → "jeudi"
- Ven/Ve/Fri/Friday → "vendredi"
- Sam/Sa/Sat/Saturday → "samedi"
- Dim/Di/Sun/Sunday → "dimanche"
- M SEUL (en-têtes type L M M J V) : utilise la POSITION de la colonne.
  Le 1er M après L = "mardi", le 2e M = "mercredi". Ne JAMAIS renvoyer "M"
  seul dans le JSON : résous toujours avec la position avant d'écrire.

=== CONVERSION DES HEURES ===
TOUJOURS format HH:MM (24h), avec les minutes EXACTES, JAMAIS arrondies :
- "8h" ou "8:00" → "08:00"
- "8h30" ou "8:30" → "08:30"
- "8h07" → "08:07" (PAS "08:00")
- "14h52" → "14:52" (PAS "14:45" ni "15:00")
- "14h" → "14:00"
- "2pm" → "14:00"
- "midi" → "12:00"

=== FORMAT JSON REQUIS ===
{
    "detected_type": "course_schedule|work_schedule|mixed",
    "schedule_structure": "grid|list|other",
    "courses": [
        {
            "name": "Nom LISIBLE du cours (si le code est illisible, utilise juste le nom simple ex: 'Programmation', 'Mathématiques', 'Projets')",
            "day": "lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche",
            "start_time": "HH:MM",
            "end_time": "HH:MM",
            "location": "Salle/Local (laisser null si pas visible ou illisible)",
            "professor": "Prof si visible",
            "course_code": "Code du cours si présent (ex: INF1120)"
        }
    ],
    "shifts": [
        {
            "day": "lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche",
            "start_time": "HH:MM",
            "end_time": "HH:MM",
            "is_night_shift": false,
            "role": "Poste si mentionné",
            "notes": ""
        }
    ],
    "events": [
        {
            "name": "Nom de l'evenement (ex: Match: Jonquiere vs Alma)",
            "date": "YYYY-MM-DD (OBLIGATOIRE si une date calendaire est visible)",
            "day": "lundi|mardi|... (seulement si AUCUNE date, evenement hebdomadaire)",
            "start_time": "HH:MM",
            "end_time": "HH:MM (si absent: null)",
            "location": "Lieu si visible"
        }
    ]
}

=== RÈGLES ABSOLUES ===
1. UN BLOC = UNE ENTRÉE (si "Math" apparaît lundi ET mercredi = 2 entrées séparées)
2. Si un bloc s'étend sur plusieurs heures, calcule la durée totale (ex: bloc de 8h à 10h = start 08:00, end 10:00)
3. Si une heure est absente ou illisible, renvoie null. N'invente aucune heure ni durée.
4. Extrait TOUS les blocs visibles, même partiellement lisibles
5. Arrays vides [] si aucune donnée de ce type
6. UNIQUEMENT le JSON, aucun texte avant/après
7. is_night_shift = true SEULEMENT si shift après 20h ou finit après minuit
8. BORNES DE RÉCURRENCE: si le document précise un début ou une fin pour une
   activité hebdomadaire ("(24 août début)", "à partir du...", "jusqu'au...",
   "fin de session le..."), ajoute "start_date" et/ou "end_date" (YYYY-MM-DD)
   sur cette entrée de courses/shifts/events
9. ANNÉE: nous sommes le __TODAY__. Si l'année n'est PAS écrite sur une date,
   déduis-la pour que la date soit l'occurrence la plus PROCHE d'aujourd'hui:
   une date des dernières semaines = passé récent de l'année EN COURS (pas
   l'an prochain), une date à venir = cette année ou la suivante. JAMAIS une
   année lointaine: "29 août" sans année vu un 5 août = le 29 août qui vient;
   "26 juillet" vu un 5 août = le 26 juillet d'il y a 10 jours

=== IMPORTANT ===
- Lis TRÈS attentivement chaque case de la grille
- Ne rate aucun cours/bloc
- Vérifie que chaque jour de la semaine a été parcouru
- Pour le champ "name": préfère un nom COURT et LISIBLE. Ex: "Programmation" plutôt que "420KWAJQ-00001 Programmation I"
- Si le code est incompréhensible (ex: 420KWAJQ), mets-le dans "course_code" et utilise juste le nom du cours dans "name"
- Si location est illisible ou absent, mets null (pas "None" ou "-")"""

    EXTRACTION_PROMPTS = {
        'course_schedule': UNIFIED_EXTRACTION_PROMPT,
        'work_schedule': UNIFIED_EXTRACTION_PROMPT,
        'other': UNIFIED_EXTRACTION_PROMPT,
    }

    # New prompt for TEXT-BASED extraction (pdfplumber output)
    TEXT_STRUCTURING_PROMPT = """Tu es un expert en extraction de données d'emploi du temps.
Je te donne le TEXTE BRUT extrait d'un PDF d'horaire. Analyse-le et structure les données en JSON.

=== RÈGLES D'ANALYSE DU TEXTE ===

1. STRUCTURE GRILLE (tableau horaire):
   - Les jours sont généralement en colonnes: Lundi | Mardi | Mercredi | Jeudi | Vendredi
   - Les heures sont à gauche: 8h, 9h, 10h, etc.
   - Chaque cellule contient: [Code cours] [Nom] [Salle]

2. LECTURE DES HORAIRES:
   - "8h à 9h" ou "8h-9h" = start_time: "08:00", end_time: "09:00"
   - Si un bloc couvre "8h à 10h" = 2 heures de cours
   - Les créneaux qui se répètent (ex: même cours 8h-9h ET 9h-10h) = UN SEUL bloc de 8h à 10h

3. ASSOCIATION JOUR/HORAIRE:
   - Dans une grille, le contenu sous "Mardi" appartient au mardi
   - Cherche la légende/tableau des cours pour les noms complets et profs

=== CONVERSION DES JOURS ===
- Lun/L/Mon → "lundi"
- Mar/Ma/Tue → "mardi"
- Mer/Me/Wed → "mercredi"
- Jeu/Je/Thu → "jeudi"
- Ven/Ve/Fri → "vendredi"
- Sam/Sa/Sat → "samedi"
- Dim/Di/Sun → "dimanche"

=== FORMAT JSON REQUIS ===
{{
    "detected_type": "course_schedule|work_schedule|mixed",
    "courses": [
        {{
            "name": "Nom du cours (ex: Programmation avancée)",
            "day": "lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche",
            "start_time": "HH:MM",
            "end_time": "HH:MM",
            "location": "Salle (ex: 316.1)",
            "professor": "Nom du prof si trouvé",
            "course_code": "Code du cours (ex: 420KWAJQ)"
        }}
    ],
    "shifts": [
        {{
            "day": "lundi|mardi|...",
            "start_time": "HH:MM",
            "end_time": "HH:MM",
            "role": "Poste si mentionné"
        }}
    ],
    "events": [
        {{
            "name": "Nom de l'evenement (ex: Match: Jonquiere vs Alma)",
            "date": "YYYY-MM-DD (OBLIGATOIRE si une date calendaire est visible)",
            "day": "lundi|mardi|... (seulement si AUCUNE date, evenement hebdomadaire)",
            "start_time": "HH:MM",
            "end_time": "HH:MM (si absent: null)",
            "location": "Lieu si visible"
        }}
    ]
}}

=== RÈGLES ABSOLUES ===
1. UN CRÉNEAU PAR JOUR = UNE ENTRÉE (même cours lundi et mardi = 2 entrées)
2. FUSIONNER les créneaux consécutifs du même cours le même jour (8h-9h + 9h-10h = 8h-10h)
3. Extraire TOUS les cours/shifts visibles
4. Si "Cours inclus à l'horaire" ou légende présente, utiliser les VRAIS NOMS des cours
5. DATES CALENDAIRES = EVENEMENTS DATES: un tableau avec des dates explicites
   (matchs, rendez-vous, tournois) va dans "events" avec le champ "date" :
   JAMAIS dans courses/shifts (ce ne sont PAS des habitudes hebdomadaires)
6. BORNES DE RÉCURRENCE: si le document précise un début ou une fin pour une
   activité hebdomadaire ("(24 août début)", "à partir du...", "jusqu'au...",
   "fin de session le..."), ajoute "start_date" et/ou "end_date" (YYYY-MM-DD)
   sur cette entrée de courses/shifts/events
7. ANNÉE: nous sommes le __TODAY__. Si l'année n'est PAS écrite sur une date,
   déduis-la pour que la date soit l'occurrence la plus PROCHE d'aujourd'hui:
   une date des dernières semaines = passé récent de l'année EN COURS (pas
   l'an prochain), une date à venir = cette année ou la suivante. JAMAIS une
   année lointaine: "29 août" sans année vu un 5 août = le 29 août qui vient;
   "26 juillet" vu un 5 août = le 26 juillet d'il y a 10 jours
8. Si une heure est absente ou illisible, renvoie null. N'invente aucune heure ni durée.
9. UNIQUEMENT le JSON, aucun texte avant/après

=== TEXTE EXTRAIT DU PDF ===
{text}

Analyse ce texte et retourne le JSON structuré:"""

    # Extended day mapping with various abbreviations and formats
    DAY_MAPPING = {
        # French full names
        'lundi': 0, 'mardi': 1, 'mercredi': 2, 'jeudi': 3,
        'vendredi': 4, 'samedi': 5, 'dimanche': 6,
        # French abbreviations
        'lun': 0, 'lun.': 0, 'lu': 0,
        'mar': 1, 'mar.': 1, 'ma': 1,
        'mer': 2, 'mer.': 2,
        'jeu': 3, 'jeu.': 3, 'je': 3,
        'ven': 4, 'ven.': 4, 've': 4,
        'sam': 5, 'sam.': 5, 'sa': 5,
        'dim': 6, 'dim.': 6, 'di': 6,
        # Single letters (French) - careful with 'm' which could be mardi or mercredi
        'l': 0, 'j': 3, 'v': 4, 's': 5, 'd': 6,
        # English full names
        'monday': 0, 'tuesday': 1, 'wednesday': 2, 'thursday': 3,
        'friday': 4, 'saturday': 5, 'sunday': 6,
        # English abbreviations
        'mon': 0, 'tue': 1, 'wed': 2, 'thu': 3, 'fri': 4, 'sat': 5, 'sun': 6,
    }

    @staticmethod
    def _resolve_day(day_str, sibling_days=()):
        """Resout un token de jour en 0-6. Retourne (jour, ambigu).

        Le "M" seul est intrinsequement ambigu (mardi/mercredi): le prompt
        demande au modele de le resoudre par la position de la colonne, mais
        en filet de securite on tente ici une desambiguisation par les autres
        jours du meme document (un document n'utilise pas deux tokens
        differents pour le meme jour). Si ca echoue, on retourne
        (None, True): l'appelant doit SIGNALER l'entree ignoree au lieu de
        la jeter en silence.
        """
        if not day_str:
            return None, False
        key = str(day_str).strip().lower()
        day = DocumentProcessor.DAY_MAPPING.get(key)
        if day is not None:
            return day, False
        if key == 'm':
            sibs = {str(s).strip().lower() for s in sibling_days if s}
            mardi_tokens = {'mardi', 'mar', 'mar.', 'ma'}
            mercredi_tokens = {'mercredi', 'mer', 'mer.', 'me'}
            if (sibs & mardi_tokens) and not (sibs & mercredi_tokens):
                return 2, True
            if (sibs & mercredi_tokens) and not (sibs & mardi_tokens):
                return 1, True
            return None, True
        return None, False

    def __init__(self):
        """Initialize the document processor with pdfplumber + Gemini."""
        # PDF Text Extractor (pdfplumber + OCR fallback)
        self.pdf_extractor = PDFTextExtractor()

        # Primary: Gemini (for text structuring + vision fallback)
        if GEMINI_AVAILABLE and settings.GEMINI_API_KEY:
            self.gemini_client = genai.Client(api_key=settings.GEMINI_API_KEY)
            self.gemini_model = 'gemini-2.5-flash'
        else:
            self.gemini_client = None
            self.gemini_model = None

        # Fallback: Hugging Face
        if HF_AVAILABLE and settings.HF_API_KEY:
            self.hf_client = InferenceClient(token=settings.HF_API_KEY)
            self.hf_model = settings.HF_MODEL
        else:
            self.hf_client = None
            self.hf_model = None

        # Legacy alias
        self.client = self.gemini_client
        self.model_name = self.gemini_model

        if not self.gemini_client and not self.hf_client:
            logger.warning("No AI API configured. Document processing will be limited.")

    @contextmanager
    def _get_local_file(self, document):
        """
        Get a local file path for the document.

        For local storage: returns the path directly
        For Cloudinary: downloads to a temp file and returns that path

        Yields:
            str: Path to a local file that can be read
        """
        # Check if we have a local path (local storage)
        try:
            local_path = document.file.path
            if os.path.exists(local_path):
                logger.info(f"Using local file: {local_path}")
                yield local_path
                return
        except (NotImplementedError, AttributeError):
            # Cloudinary storage doesn't have .path
            pass

        # Remote storage (Cloudinary) - download to temp file
        logger.info(f"Downloading file from remote storage: {document.file.name}")
        file_url = document.file.url if hasattr(document.file, 'url') else None
        logger.debug("Remote file URL available: %s", bool(file_url))

        # Determine file extension
        file_name = document.file.name
        _, ext = os.path.splitext(file_name)
        if not ext:
            ext = '.pdf'  # Default to PDF

        # Create temp file with correct extension
        temp_fd, temp_path = tempfile.mkstemp(suffix=ext)
        try:
            # Download file content
            with os.fdopen(temp_fd, 'wb') as temp_file:
                total_bytes = 0

                # Try chunks() method first
                try:
                    try:
                        document.file.seek(0)
                    except Exception as e:
                        logger.warning("Could not seek file (%s)", type(e).__name__)

                    for chunk in document.file.chunks():
                        total_bytes += len(chunk)
                        if total_bytes > MAX_DOWNLOAD_BYTES:
                            raise ValueError(
                                f"File exceeds maximum allowed size ({MAX_DOWNLOAD_BYTES} bytes)"
                            )
                        temp_file.write(chunk)
                except ValueError:
                    # Size-cap breach: do not fall back, re-raise to abort.
                    raise
                except Exception as chunks_error:
                    logger.warning("chunks() failed (%s), trying URL download", type(chunks_error).__name__)

                    # Fallback: stream download from URL with a size cap so a
                    # "bomb" file cannot be read entirely into memory.
                    if file_url:
                        import requests
                        temp_file.seek(0)
                        temp_file.truncate(0)
                        total_bytes = 0
                        with requests.get(file_url, timeout=60, stream=True) as response:
                            response.raise_for_status()
                            for chunk in response.iter_content(chunk_size=65536):
                                if not chunk:
                                    continue
                                total_bytes += len(chunk)
                                if total_bytes > MAX_DOWNLOAD_BYTES:
                                    raise ValueError(
                                        f"Downloaded file exceeds maximum allowed size "
                                        f"({MAX_DOWNLOAD_BYTES} bytes)"
                                    )
                                temp_file.write(chunk)
                    else:
                        raise RuntimeError("No URL available for file download")

                logger.info(f"Downloaded {total_bytes} bytes to temp file")

            logger.info(f"Downloaded to temp file: {temp_path}")
            yield temp_path
        finally:
            # Clean up temp file
            if os.path.exists(temp_path):
                os.unlink(temp_path)
                logger.info(f"Cleaned up temp file: {temp_path}")

    def _compute_file_hash(self, file_path: str) -> str:
        """
        Compute SHA-256 hash of file content.

        Args:
            file_path: Path to the file

        Returns:
            str: Hex digest of the hash
        """
        sha256_hash = hashlib.sha256()
        with open(file_path, "rb") as f:
            for byte_block in iter(lambda: f.read(4096), b""):
                sha256_hash.update(byte_block)
        return sha256_hash.hexdigest()

    def _check_cache(self, user, content_hash: str) -> Optional[dict]:
        """
        Check if we've already processed a document with the same content.

        Args:
            user: The user who owns the document
            content_hash: SHA-256 hash of the file content

        Returns:
            dict or None: Cached extracted_data if found, None otherwise
        """
        if not content_hash:
            return None

        # Look for a previously processed document with same hash for this user
        cached_doc = UploadedDocument.objects.filter(
            user=user,
            content_hash=content_hash,
            processed=True,
            processing_error__isnull=True
        ).exclude(extracted_data={}).first()

        if cached_doc:
            cached = cached_doc.extracted_data or {}
            if cached.get('extraction_version') != self.EXTRACTION_VERSION:
                logger.info(
                    "Cache STALE: version %s != %s pour hash %s..., re-extraction",
                    cached.get('extraction_version'), self.EXTRACTION_VERSION, content_hash[:16],
                )
                return None
            logger.info(f"Cache HIT: Found previously processed document with hash {content_hash[:16]}...")
            return cached

        logger.info(f"Cache MISS: No cached document found for hash {content_hash[:16]}...")
        return None

    @_retry_extraction(max_retries=3, base_delay=2.0)
    def _call_gemini(self, contents, json_mode=False):
        """
        Call Gemini API with retry logic for rate limits.

        Args:
            contents: Content to send to Gemini (prompt + images)
            json_mode: When True, force a JSON-only response
                (response_mime_type="application/json"). The model can still
                emit malformed JSON on rare occasions, so callers must keep
                validating the parse.

        Returns:
            Response from Gemini
        """
        parts = [contents] if isinstance(contents, str) else contents
        entree = 1024
        for part in parts:
            if isinstance(part, str):
                entree += len(part.encode('utf-8'))
            elif getattr(part, 'inline_data', None) is not None:
                with Image.open(BytesIO(part.inline_data.data)) as img:
                    # Google documente des tuiles de 258 jetons. Marge conservatrice
                    # pour le découpage, y compris les images très allongées.
                    unit = max(1, int(min(img.size) / 1.5))
                    entree += max(8192, 516 * ceil(img.width / unit) * ceil(img.height / unit))
            else:
                raise ValueError('Format multimodal sans borne de jetons')
        with appel_fournisseur(phase='extraction', fournisseur='gemini',
                               jetons_entree=entree, max_sortie=4096) as appel:
            config_kwargs = dict(
                max_output_tokens=appel.max_sortie,
                # L'extraction est mecanique : la reflexion (thinking) de
                # Gemini 2.5 consommait ~3900 des 4096 tokens, ne laissant
                # que ~150 tokens pour le JSON -> troncature MAX_TOKENS.
                # On la desactive ici pour garder tout le budget en sortie.
                thinking_config=types.ThinkingConfig(thinking_budget=0),
                http_options=types.HttpOptions(timeout=max(1, int(appel.delai * 1000)),
                    retry_options=types.HttpRetryOptions(attempts=1)),
            )
            logger.info(
                f"Gemini extraction: max_sortie effectif={appel.max_sortie} "
                f"(demande=4096)")
            if json_mode:
                config_kwargs["response_mime_type"] = "application/json"
            response = self.gemini_client.models.generate_content(
                model=self.gemini_model, contents=contents,
                config=types.GenerateContentConfig(**config_kwargs),
            )
            usage = getattr(response, 'usage_metadata', None)
            appel.terminer(usage={
                'entree': getattr(usage, 'prompt_token_count', None),
                'sortie': getattr(usage, 'candidates_token_count', None),
                'total': getattr(usage, 'total_token_count', None),
            }, succes=True)
            return response

    @_retry_extraction(max_retries=2, base_delay=3.0)
    def _call_hf_vision(self, prompt: str, images: list) -> str:
        """
        Call Hugging Face vision model as fallback.

        Args:
            prompt: Text prompt for the model
            images: List of PIL Image objects

        Returns:
            str: Model response text
        """
        if not self.hf_client:
            raise RuntimeError("Hugging Face client not configured")

        # Prepare messages with images
        content = [{"type": "text", "text": prompt}]

        for img in images:
            # Convert image to base64
            img_bytes = BytesIO()
            img.save(img_bytes, format='JPEG', quality=85)
            img_b64 = base64.b64encode(img_bytes.getvalue()).decode('utf-8')
            content.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}
            })

        messages = [{"role": "user", "content": content}]

        # Le modèle HF est configurable : provision prudente sur le contenu
        # transmis plutôt qu'une formule d'image propre à un autre fournisseur.
        with appel_fournisseur(phase='extraction', fournisseur='huggingface',
                               jetons_entree=borne_texte(messages), max_sortie=4096) as appel:
            client = copy(self.hf_client)
            client.timeout = appel.delai
            response = client.chat_completion(
                model=self.hf_model, messages=messages, max_tokens=appel.max_sortie,
            )
            usage = getattr(response, 'usage', None)
            appel.terminer(usage={
                'entree': getattr(usage, 'prompt_tokens', None),
                'sortie': getattr(usage, 'completion_tokens', None),
                'total': getattr(usage, 'total_tokens', None),
            }, succes=True)

        return response.choices[0].message.content

    def process_document_async(self, document_id: int) -> Future:
        """
        Process a document asynchronously in background.

        Args:
            document_id: ID of the UploadedDocument to process
        """
        context = copy_context()
        future = Future()
        def execute():
            if not future.set_running_or_notify_cancel():
                return
            try:
                future.set_result(context.run(self._process_document_by_id, document_id))
            except Exception as exc:
                future.set_exception(exc)
        run_in_background(execute)
        return future

    def _process_document_by_id(self, document_id: int) -> dict:
        """
        Process a document by its ID (for background processing).

        Args:
            document_id: ID of the document

        Returns:
            dict: Extracted data
        """
        logger.info(f"_process_document_by_id called for doc {document_id}")
        from django.db import connections
        # Close ALL database connections to get fresh ones for this greenlet
        # This is required for gevent greenlets to avoid "asynchronous query underway" errors
        connections.close_all()
        logger.debug("Closed all DB connections for greenlet")

        document = UploadedDocument.objects.get(id=document_id)
        logger.info(f"Document loaded: {document.file.name}")
        return self.process_document(document)

    def process_document(self, document: UploadedDocument) -> dict:
        """Réutilise le budget du chat ou réserve celui d'un import autonome."""
        document.refresh_from_db()
        if document.processed:
            return document.extracted_data
        trace = trace_courante.get()
        owns_trace = trace is None
        token = None
        try:
            if owns_trace:
                trace = ouvrir_trace(document.user)
                token = trace_courante.set(trace)
            return self._process_document(document)
        except Exception as exc:
            logger.error('Import %s échoué (%s)', document.pk, type(exc).__name__)
            public_error = (str(exc) if isinstance(exc, RuntimeError) and str(exc) in (
                GENERIC_PROCESSING_ERROR, PARSE_PROCESSING_ERROR,
                WORD_PROCESSING_ERROR, WORD_SERVICE_ERROR,
            ) else GENERIC_PROCESSING_ERROR)
            UploadedDocument.objects.filter(pk=document.pk, processed=False).update(
                processing_error=public_error)
            document.refresh_from_db()
            raise RuntimeError(public_error) from None
        finally:
            if owns_trace and trace is not None:
                fermer_trace(trace)
                if token is not None:
                    trace_courante.reset(token)

    def _process_document(self, document: UploadedDocument) -> dict:
        """
        Process an uploaded document and extract schedule data.

        NEW PIPELINE:
        0. Check cache - if same file was processed before, reuse the result
        1. PDF → pdfplumber text extraction (preserves structure)
        2. If text found → send TEXT to Gemini for structuring
        3. If no text (scanned PDF) → fallback to Gemini Vision

        Args:
            document: The UploadedDocument instance to process

        Returns:
            dict: Extracted data from the document
        """
        # Une nouvelle requête pour un document terminé ne relance ni le
        # fournisseur ni la matérialisation. L'état en mémoire peut être périmé.
        document.refresh_from_db()
        if document.processed:
            return document.extracted_data
        try:
            # Use context manager to handle both local and remote (Cloudinary) storage
            with self._get_local_file(document) as file_path:
                # The stored name carries a neutral extension (Cloudinary blocks
                # delivery of a .pdf public_id), so decide the extraction path
                # from the file's magic bytes, never the suffix.
                from core.validators import sniff_kind
                with open(file_path, 'rb') as _fh:
                    file_kind = sniff_kind(_fh.read(16))
                word_text = None
                if file_kind in ('doc', 'docx'):
                    word_text = extract_word_text(file_path, file_kind)
                    document.text_preview = word_text
                    document.save(update_fields=['text_preview'])

                # Step 0: Compute file hash and check cache
                content_hash = self._compute_file_hash(file_path)
                document.content_hash = content_hash
                # Keep the human-facing original filename set at upload time;
                # only fall back to the (opaque) stored name if none was saved.
                if not document.file_name:
                    document.file_name = document.file.name.split('/')[-1]
                document.save(update_fields=['content_hash', 'file_name'])

                cached_data = self._check_cache(document.user, content_hash)
                if cached_data:
                    # Use cached result - much faster!
                    extracted_data = deepcopy(cached_data)
                    extracted_data['from_cache'] = True
                    logger.info(f"Using cached extraction for document {document.id}")

                    return self._materialize_document(document, extracted_data)

                response_text = None
                extraction_method = None

                if file_kind == 'pdf':
                    # Try text extraction first (pdfplumber), vision fallback.
                    response_text, extraction_method = self._process_pdf_smart(file_path, document.document_type)
                elif word_text is not None:
                    response_text = self._structure_text_with_llm(word_text)
                    extraction_method = f'text_{file_kind}'
                else:
                    # Images always use vision.
                    response_text, extraction_method = self._process_image(file_path, document.document_type)

                if response_text is None:
                    raise RuntimeError("Aucun service AI disponible")

                # Parse response
                logger.info(f"Raw response ({extraction_method}): {response_text[:1000]}...")
                extracted_data = self._parse_response(response_text)
                logger.info(f"Parsed data keys: {list(extracted_data.keys())}")

                # Add extraction method to data
                extracted_data['extraction_method'] = extraction_method
                extracted_data['extraction_version'] = self.EXTRACTION_VERSION

                # Log extraction results
                courses_count = len(extracted_data.get('courses', []))
                shifts_count = len(extracted_data.get('shifts', []))
                events_count = len(extracted_data.get('events', []))
                logger.info(f"Extracted ({extraction_method}): {courses_count} courses, {shifts_count} shifts, {events_count} events")

                if courses_count == 0 and shifts_count == 0:
                    logger.warning(f"No schedule data extracted from document {document.id}")
                    if 'parse_error' in extracted_data:
                        logger.error(f"Parse error in response: {extracted_data.get('raw_response', '')[:300]}")

                return self._materialize_document(document, extracted_data)

        except Exception as e:
            # Log the real cause server-side, but never persist/return the raw
            # exception string to the client (may leak paths, config, internals).
            # A parse failure is our model's fault, not the file's: the user
            # gets a "retry in a moment" message instead of being told to
            # resend a "clearer" file.
            public_error = (PARSE_PROCESSING_ERROR if isinstance(e, DocumentParseError)
                            else WORD_SERVICE_ERROR if isinstance(e, WordServiceUnavailable)
                            else WORD_PROCESSING_ERROR if isinstance(e, WordExtractionError)
                            else GENERIC_PROCESSING_ERROR)
            logger.error("Document %s : traitement échoué (%s)", document.id, type(e).__name__)
            # Une tentative concurrente réussie garde son résultat.
            UploadedDocument.objects.filter(pk=document.pk, processed=False).update(
                processing_error=public_error)
            document.refresh_from_db()
            raise RuntimeError(public_error) from None

    def _materialize_document(self, document, data):
        trace = trace_courante.get()
        reservation = getattr(trace, 'reservation', None)
        # Le coordinateur ne peut fermer la réservation entre le contrôle du
        # délai et le commit. Le verrou local couvre la sortie de transaction.
        with getattr(reservation, 'verrou', nullcontext()):
            return self._persist_document(document, data)

    @transaction.atomic
    def _persist_document(self, document, data):
        """Valide le lot, puis publie son succès dans la même transaction."""
        # Sérialise les imports d'un utilisateur, y compris les copies du même
        # fichier, pour rendre le contrôle de doublons et les créations atomiques.
        type(document.user).objects.select_for_update().get(pk=document.user_id)
        current = UploadedDocument.objects.select_for_update().get(pk=document.pk)
        if current.processed:
            document.refresh_from_db()
            return current.extracted_data
        if not isinstance(data, dict) or data.get('parse_error'):
            raise DocumentParseError('Extraction invalide')
        # Les reçus d'une résolution humaine ne viennent jamais du modèle
        # ou d'un autre document réutilisé comme cache d'extraction.
        data.pop('_resolved_entries', None)
        self._verifier_echeance()
        self._create_recurring_blocks(current, data)
        self._verifier_echeance()
        current.extracted_data = data
        current.processing_error = None
        current.processed = True
        current.save(update_fields=['extracted_data', 'processing_error', 'processed'])
        document.refresh_from_db()
        self._verifier_echeance()
        return data

    def resolve_entry(self, user, document_id, source, index, values):
        """Complète une seule entrée, avec provenance et clôture atomiques."""
        trace = trace_courante.get()
        reservation = getattr(trace, 'reservation', None)
        with getattr(reservation, 'verrou', nullcontext()):
            return self._resolve_entry(user, document_id, source, index, values)

    @transaction.atomic
    def _resolve_entry(self, user, document_id, source, index, values):
        from services.agent_v2.importation import resume_precision, message_precision
        type(user).objects.select_for_update().get(pk=user.pk)
        doc = UploadedDocument.objects.select_for_update().filter(pk=document_id, user=user).first()
        if doc is None:
            raise DocumentResolutionError('Document introuvable.')
        if not doc.processed or doc.processing_error:
            raise DocumentResolutionError("L'analyse du document doit être terminée avant cette précision.")
        if source not in ('courses', 'shifts', 'events') or isinstance(index, bool) or not isinstance(index, int):
            raise DocumentResolutionError('Référence de précision invalide.')
        data = deepcopy(doc.extracted_data or {})
        entries = data.get(source) or []
        if not 0 <= index < len(entries) or not isinstance(entries[index], dict):
            raise DocumentResolutionError('Entrée documentaire introuvable.')
        if not values or set(values) - {'date', 'day', 'start_time', 'end_time'}:
            raise DocumentResolutionError('Fournis au moins un champ manquant de cette entrée.')
        key = f'{source}:{index}'
        pending = next((p for p in data.get('_pending_entries', [])
                        if p.get('source') == source and p.get('index') == index), None)
        entry = deepcopy(entries[index])
        if pending is None:
            ledger = (data.get('_resolved_entries') or {}).get(key)
            current = resume_precision(user, document_id, source, index)
            if not ledger or current is None or current['targets'] != ledger.get('targets'):
                raise DocumentResolutionError('Cette entrée ne possède plus de résolution vérifiable.')
            if any(entry.get(k) != value for k, value in values.items()):
                raise DocumentResolutionError('Cette précision est déjà résolue. Demande une modification du créneau.')
            return {'resolution': current, 'already_resolved': True}
        for field, value in values.items():
            if not isinstance(value, str) or not value.strip():
                raise DocumentResolutionError('Chaque précision doit contenir une valeur explicite.')
            date_au_lieu_du_jour = (field == 'date' and not entry.get('date')
                                   and 'day' in pending.get('missing_fields', []))
            if field not in pending.get('missing_fields', []) and not date_au_lieu_du_jour and entry.get(field) != value:
                raise DocumentResolutionError('Cet outil complète seulement les champs manquants.')
            entry[field] = value
        single = {source: [entry]}
        validated = self._validated_entries(single, [])
        remaining = single['_pending_entries']
        if remaining and any(k in remaining[0]['missing_fields'] for k in values):
            raise DocumentResolutionError('La précision fournie est invalide ou reste ambiguë.')
        self._verifier_echeance()
        data[source][index] = entry
        if remaining:
            pending['entry'] = entry
            pending['missing_fields'] = remaining[0]['missing_fields']
        else:
            created = self._create_recurring_blocks(doc, {source: validated[source]}, exact_dates=True)
            if not created:
                # Un doublon d'un autre import garde sa provenance. Un conflit
                # ne clôt pas la demande et ne confirme aucune nouvelle création.
                raise DocumentResolutionError("Ce créneau existe déjà ou chevauche un bloc. Aucune précision n'a été appliquée.")
            targets = [{'model': 'ScheduledBlock' if isinstance(b, dict) else 'RecurringBlock',
                        'id': b['id'] if isinstance(b, dict) else b.pk} for b in created]
            data['_pending_entries'] = [p for p in data.get('_pending_entries', [])
                                        if not (p.get('source') == source and p.get('index') == index)]
            data.setdefault('_resolved_entries', {})[key] = {'targets': targets}
        data['_warnings'] = [message_precision(p) for p in data.get('_pending_entries', [])]
        doc.extracted_data = data
        doc.save(update_fields=['extracted_data'])
        current = resume_precision(user, document_id, source, index)
        if current is None:
            raise DocumentResolutionError('La résolution ne peut pas être vérifiée.')
        if not current['pending']:
            data['_resolved_entries'][key]['targets'] = current['targets']
            doc.save(update_fields=['extracted_data'])
        self._verifier_echeance()
        return {'resolution': current, 'already_resolved': False}

    @staticmethod
    def _verifier_echeance():
        trace = trace_courante.get()
        if trace is not None and (trace.restant() <= 0 or
                getattr(trace.reservation, 'fermee', False)):
            raise TimeoutError('Import hors délai')

    def _process_pdf_smart(self, file_path: str, doc_type: str) -> Tuple[Optional[str], str]:
        """
        Smart PDF processing: text extraction first, vision fallback.

        Args:
            file_path: Path to PDF file
            doc_type: Document type for prompt selection

        Returns:
            Tuple of (response_text, extraction_method)
        """
        # Step 1: Try pdfplumber text extraction
        logger.info(f"Extracting text from PDF with pdfplumber...")
        extraction_result = self.pdf_extractor.extract(file_path)

        extracted_text = extraction_result.get('text', '')
        tables = extraction_result.get('tables', [])
        method = extraction_result.get('method', 'unknown')

        logger.info(f"PDF extraction method: {method}, text length: {len(extracted_text)}, tables: {len(tables)}")

        # Step 2: Check if we got meaningful text. Intent gate: enough text AND
        # a real schedule signal (days + times + vocab). Reuses the shared
        # detector so the same heuristic gates text everywhere.
        has_meaningful_text = (
            len(extracted_text.strip()) > 100 and has_schedule_signal(extracted_text)
        )

        if has_meaningful_text:
            # Use TEXT-BASED extraction (much more accurate!)
            logger.info("Using TEXT-BASED extraction (pdfplumber + LLM structuring)")
            return self._structure_text_with_llm(extracted_text, tables), f"text_{method}"
        else:
            # Fallback to VISION-BASED extraction
            logger.info("Text extraction insufficient, falling back to VISION-BASED extraction")
            return self._process_pdf_vision(file_path, doc_type), "vision"

    def _build_structuring_prompt(self, text: str, tables: list = None) -> str:
        """Assemble le prompt de structuration texte -> JSON (sans l'envoyer)."""
        from django.utils import timezone as _tz
        prompt = self.TEXT_STRUCTURING_PROMPT.format(text=text[:15000])  # Limit to 15k chars
        prompt = prompt.replace('__TODAY__', _tz.localdate().isoformat())

        # Add tables if available
        if tables:
            table_text = "\n\n=== TABLEAUX EXTRAITS ===\n"
            for i, table in enumerate(tables[:5]):  # Max 5 tables
                table_text += f"\nTableau {i+1}:\n"
                for row in table[:20]:  # Max 20 rows per table
                    table_text += " | ".join(str(cell) for cell in row) + "\n"
            prompt += table_text
        return prompt

    def _structure_text_with_llm(self, text: str, tables: list = None) -> Optional[str]:
        """
        Send extracted text to LLM for structuring into JSON.

        Tries Gemini (JSON strict mode) first, then the configured text model. A provider that
        answers with malformed JSON does NOT count as a success: the other
        provider is tried before giving up. Returns the last raw response when
        both answered but neither produced valid JSON, so the caller can log
        a parse_error instead of a generic crash.

        Args:
            text: Extracted text from PDF
            tables: Extracted tables (optional)

        Returns:
            LLM response with structured JSON

        Raises:
            RuntimeError: when no provider could answer at all.
        """
        prompt = self._build_structuring_prompt(text, tables)
        last_raw = None

        if self.gemini_client:
            try:
                gemini_response = self._call_gemini(prompt, json_mode=True)
                raw = gemini_response.text
                # Observabilite troncature : longueur reelle + finish_reason.
                try:
                    cands = getattr(gemini_response, 'candidates', None) or []
                    fr = getattr(cands[0], 'finish_reason', None) if cands else None
                    fr_name = getattr(fr, 'name', None) or (str(fr) if fr else None)
                    um = getattr(gemini_response, 'usage_metadata', None)
                    tok_sortie = getattr(um, 'candidates_token_count', None) if um else None
                    tok_pensee = getattr(um, 'thoughts_token_count', None) if um else None
                    nb_parts = len(getattr(getattr(cands[0], 'content', None), 'parts', None) or []) if cands else 0
                except Exception:
                    fr_name, tok_sortie, tok_pensee, nb_parts = None, None, None, None
                logger.info(
                    f"Gemini structuration: {len(raw or '')} chars, "
                    f"finish_reason={fr_name}, tokens_sortie={tok_sortie}, "
                    f"tokens_pensee={tok_pensee}, nb_parts={nb_parts}")
                if fr_name and str(fr_name).upper() in ('MAX_TOKENS', 'LENGTH'):
                    logger.warning(
                        "Gemini a tronqué la réponse (finish_reason=%s)", fr_name)
            except Exception as e:
                logger.error("Gemini text structuring failed (%s); trying text fallback", type(e).__name__)
                raw = None
            if raw and not self._parse_response(raw).get('parse_error'):
                return raw
            if raw:
                last_raw = raw
                logger.warning("Gemini a renvoyé un JSON invalide, essai du modèle de secours")

        fallback = self._structure_text_with_deepseek(prompt)
        if fallback:
            if not self._parse_response(fallback).get('parse_error'):
                return fallback
            last_raw = fallback
            logger.warning("Le modèle de secours a aussi renvoyé un JSON invalide")
        if last_raw is not None:
            return last_raw
        raise RuntimeError("No LLM available for text structuring")

    def _structure_text_with_deepseek(self, prompt: str) -> Optional[str]:
        """Fallback texte-seulement via le fournisseur configuré. Retourne None si indisponible
        ou en echec (l'appelant decide de lever)."""
        try:
            from services.llm import get_provider
            provider = get_provider('openai' if settings.LLM_PROVIDER == 'openai' else 'deepseek')
            if not provider.is_available():
                logger.warning("LLM fallback ignoré: provider indisponible (clé absente ?)")
                return None
            with appel_fournisseur(phase='extraction', fournisseur=provider.name,
                                   jetons_entree=borne_texte(prompt), max_sortie=4096) as appel:
                provider.max_tokens = appel.max_sortie
                client = provider._client.with_options(timeout=appel.delai, max_retries=0)
                raw = client.chat.completions.create(**provider._request_kwargs(
                    [{'role': 'user', 'content': prompt}], None))
                usage = getattr(raw, 'usage', None)
                appel.terminer(usage={
                    'entree': getattr(usage, 'prompt_tokens', None),
                    'sortie': getattr(usage, 'completion_tokens', None),
                    'total': getattr(usage, 'total_tokens', None),
                }, succes=True)
                response = provider._parse_response(raw)
                if response.is_error or not (response.text or '').strip():
                    logger.warning(
                        "LLM fallback sans contenu exploitable "
                        "(is_error=%s, texte_vide=%s)",
                        response.is_error, not (response.text or '').strip())
                    return None
            logger.info("LLM text structuring fallback succeeded")
            return response.text
        except Exception as e:  # noqa: BLE001 - fallback must never crash the pipeline
            logger.error('LLM text structuring fallback failed (%s)', type(e).__name__)
            return None

    def _process_pdf_vision(self, file_path: str, doc_type: str) -> Optional[str]:
        """
        Process PDF using vision (for scanned PDFs).

        Args:
            file_path: Path to PDF file
            doc_type: Document type

        Returns:
            LLM response text
        """
        # Extract PDF as images
        images = self._extract_pdf_content(file_path)

        # Get vision prompt
        prompt = self._get_extraction_prompt(doc_type)

        if len(images) > 1:
            full_prompt = f"""Ce document contient {len(images)} page(s). Analyse TOUTES les pages et combine les informations.

{prompt}

IMPORTANT: Si l'emploi du temps s'étend sur plusieurs pages, fusionne toutes les données dans une seule réponse JSON."""
        else:
            full_prompt = prompt

        # Use Gemini Vision
        if self.gemini_client:
            try:
                parts = [full_prompt]
                for idx, img in enumerate(images):
                    img_bytes = BytesIO()
                    if img.width > 2000 or img.height > 2000:
                        img.save(img_bytes, format='JPEG', quality=95)
                        mime_type = 'image/jpeg'
                    else:
                        img.save(img_bytes, format='PNG')
                        mime_type = 'image/png'
                    logger.info(f"Vision: page {idx + 1}: {img.width}x{img.height}px as {mime_type}")
                    parts.append(types.Part.from_bytes(data=img_bytes.getvalue(), mime_type=mime_type))
                response = self._call_gemini(parts, json_mode=True)
                return response.text
            except Exception as e:
                logger.warning("Gemini vision failed (%s)", type(e).__name__)
                # Try HF fallback
                if self.hf_client:
                    return self._call_hf_vision(full_prompt, images)
                raise

        # HF fallback
        if self.hf_client:
            return self._call_hf_vision(full_prompt, images)

        return None

    def _process_image(self, file_path: str, doc_type: str) -> Tuple[Optional[str], str]:
        """
        Process image file using vision.

        Args:
            file_path: Path to image file
            doc_type: Document type

        Returns:
            Tuple of (response_text, extraction_method)
        """
        image = self._load_image(file_path)
        prompt = self._get_extraction_prompt(doc_type)

        if self.gemini_client:
            try:
                img_bytes = BytesIO()
                image.save(img_bytes, format='PNG')
                response = self._call_gemini([
                    prompt,
                    types.Part.from_bytes(data=img_bytes.getvalue(), mime_type='image/png')
                ], json_mode=True)
                return response.text, "vision_gemini"
            except Exception as e:
                logger.warning("Gemini vision failed (%s)", type(e).__name__)
                if self.hf_client:
                    return self._call_hf_vision(prompt, [image]), "vision_hf"
                raise

        if self.hf_client:
            return self._call_hf_vision(prompt, [image]), "vision_hf"

        return None, "none"

    def _extract_pdf_content(self, file_path: str) -> list:
        """
        Extract content from PDF file as high-resolution images.

        Args:
            file_path: Path to the PDF file

        Returns:
            list: List of PIL Image objects (one per page)
        """
        images = []
        doc = fitz.open(file_path)
        try:
            page_count = len(doc)
            # S4: reject PDF bombs before rendering any pixels.
            if page_count > MAX_PDF_PAGES:
                raise ValueError(
                    f"PDF has too many pages ({page_count} > {MAX_PDF_PAGES})"
                )

            for page_num in range(page_count):
                page = doc.load_page(page_num)
                # Render at 3x zoom (~216 DPI) but downscale if the page is so
                # large it would exceed the per-page pixel cap.
                zoom = min(
                    PDF_RENDER_ZOOM,
                    max_zoom_for_page(page.rect.width, page.rect.height, MAX_RENDER_PIXELS),
                )
                mat = fitz.Matrix(zoom, zoom)
                pix = page.get_pixmap(matrix=mat)

                # Convert to PIL Image
                img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)

                # Log image dimensions for debugging
                logger.info(
                    f"PDF page {page_num + 1}: {img.width}x{img.height}px (zoom={zoom:.2f})"
                )

                images.append(img)
        finally:
            doc.close()

        logger.info(f"Extracted {len(images)} page(s) from PDF")
        return images

    def _load_image(self, file_path: str) -> Image.Image:
        """
        Load an image file.

        - HEIC/HEIF (photos iPhone): Pillow ne les lit pas sans pillow-heif.
          Si la librairie manque, erreur EXPLICITE plutot qu'un crash obscur.
        - Downscale: une photo 12 MP re-encodee en PNG inline depasse vite les
          limites de l'API vision. On plafonne le grand cote a
          MAX_IMAGE_SIDE_PX (meme logique que le path PDF), largement
          suffisant pour lire un horaire.

        Args:
            file_path: Path to the image file

        Returns:
            PIL.Image: The loaded image
        """
        if self._is_heic_file(file_path):
            if not HEIF_AVAILABLE:
                raise RuntimeError(
                    "Photo HEIC non prise en charge sur ce serveur "
                    "(librairie pillow-heif manquante)"
                )
            register_heif_opener()
        image = Image.open(file_path)
        if max(image.size) > MAX_IMAGE_SIDE_PX:
            image = image.copy()
            image.thumbnail((MAX_IMAGE_SIDE_PX, MAX_IMAGE_SIDE_PX), Image.LANCZOS)
            logger.info(
                f"Image downscaled to {image.size} (cap {MAX_IMAGE_SIDE_PX}px)"
            )
        return image

    @staticmethod
    def _is_heic_file(file_path: str) -> bool:
        """Detecte un conteneur HEIC/HEIF par ses magic bytes (ftyp@4)."""
        try:
            with open(file_path, 'rb') as f:
                header = f.read(16)
            return (
                len(header) >= 12
                and header[4:8] == b'ftyp'
                and header[8:12] in (
                    b'heic', b'heix', b'hevc', b'hevx', b'heim', b'heis',
                    b'hevm', b'hevs', b'mif1', b'msf1',
                )
            )
        except OSError:
            return False

    def _get_extraction_prompt(self, doc_type: str) -> str:
        """
        Get the appropriate extraction prompt for document type.

        Args:
            doc_type: Type of document

        Returns:
            str: The extraction prompt
        """
        from django.utils import timezone as _tz
        prompt = self.EXTRACTION_PROMPTS.get(doc_type, self.EXTRACTION_PROMPTS['other'])
        return prompt.replace('__TODAY__', _tz.localdate().isoformat())

    def _parse_response(self, response_text: str) -> dict:
        """
        Parse the Gemini response to extract JSON data.

        Args:
            response_text: Raw response text from Gemini

        Returns:
            dict: Parsed JSON data
        """
        # Try to extract JSON from response
        # Sometimes the model adds markdown code blocks
        json_match = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', response_text)
        if json_match:
            json_str = json_match.group(1)
        else:
            # Try to find JSON object directly
            json_match = re.search(r'\{[\s\S]*\}', response_text)
            if json_match:
                json_str = json_match.group(0)
            else:
                logger.warning(f"Could not find JSON in response: {response_text[:200]}")
                return {"raw_response": response_text, "parse_error": True}

        try:
            return json.loads(json_str)
        except json.JSONDecodeError as e:
            # Les LLM oublient parfois une virgule (",}" surnumeraire ou
            # "," manquante entre deux objets d'un tableau). Ces deux
            # reparations minimales suffisent souvent a sauver l'import.
            repaired = re.sub(r',(\s*[}\]])', r'\1', json_str)
            repaired = re.sub(r'\}\s*\{', '},{', repaired)
            repaired = re.sub(r'\]\s*\[', '],[', repaired)
            if repaired != json_str:
                try:
                    data = json.loads(repaired)
                    logger.warning(f"JSON réparé (virgules) après erreur: {e}")
                    return data
                except json.JSONDecodeError:
                    pass
            # Loggue la zone exacte de l'échec en repr (pas de troncature
            # aveugle) pour un diagnostic serveur précis.
            start = max(0, e.pos - 120)
            logger.warning(
                f"JSON decode error: {e} ; zone: {json_str[start:e.pos + 80]!r}")
            return {"raw_response": response_text, "parse_error": True}

    def _confidence_status(self, *, start_defaulted, end_defaulted, title_generic, llm_confidence=None,
                           day_ambiguous=False):
        """Return (confidence, status) for one extracted block.

        Blocks below PENDING_CONFIDENCE_THRESHOLD are created as 'pending' so
        they stay out of the planning until the user confirms them.
        """
        conf = compute_block_confidence(
            start_defaulted=start_defaulted,
            end_defaulted=end_defaulted,
            title_generic=title_generic,
            llm_confidence=llm_confidence,
            day_ambiguous=day_ambiguous,
        )
        status = (
            RecurringBlock.STATUS_PENDING
            if conf < PENDING_CONFIDENCE_THRESHOLD
            else RecurringBlock.STATUS_ACTIVE
        )
        return conf, status

    @staticmethod
    def _normalize_future_date(d):
        """Corrige une annee hallucinee par l'extraction (page manuscrite sans
        annee -> Gemini a deja renvoye 2023). Un horaire importe concerne le
        present: une date a plus de ~6 mois dans le PASSE est avancee d'annee
        en annee jusqu'a retomber dans la fenetre plausible. Les dates
        recemment passees (ex: 25 juillet vs 5 aout) restent intactes."""
        from datetime import timedelta
        from django.utils import timezone as _tz
        if d is None:
            return None
        today = _tz.localdate()
        floor = today - timedelta(days=180)
        guard = 0
        while d < floor and guard < 10:
            try:
                d = d.replace(year=d.year + 1)
            except ValueError:  # 29 fevrier
                d = d.replace(year=d.year + 1, day=28)
            guard += 1
        # Sur-correction inverse ("26 juillet" vu le 5 aout -> 2027): une date
        # a plus de ~9 mois devant dont la version -1 an tombe dans les 45
        # derniers jours est du passe recent, pas de l'an prochain. Fenetre
        # volontairement etroite pour ne pas toucher une fin de session
        # explicite (ex: juin de l'an prochain).
        if d > today + timedelta(days=270):
            try:
                back = d.replace(year=d.year - 1)
            except ValueError:
                back = d.replace(year=d.year - 1, day=28)
            if today - timedelta(days=45) <= back <= today:
                d = back
        return d

    @staticmethod
    def _entry_bounds(entry: dict):
        """(start_date, end_date) d'une entree recurrente, None si absents/invalides."""
        from datetime import date as dt_date
        out = []
        for key in ('start_date', 'end_date'):
            raw = str(entry.get(key) or '').strip()
            try:
                out.append(dt_date.fromisoformat(raw[:10]) if raw else None)
            except ValueError:
                out.append(None)
        return (DocumentProcessor._normalize_future_date(out[0]),
                DocumentProcessor._normalize_future_date(out[1]))

    def _create_dated_entry(self, document, entry: dict, fallback_title: str, created_blocks: list,
                            *, exact_dates=False) -> bool:
        """Materialise une ligne portant une DATE calendaire en entree
        PONCTUELLE (Task + ScheduledBlock verrouille). Retourne True si la
        ligne etait datee (creee ou deja presente), False sinon.

        Filet de securite transverse: meme si le LLM classe une ligne datee en
        course/shift (vecu: matchs extraits comme 'courses' avec course_code),
        la date PRIME sur la recurrence.
        """
        from datetime import date as dt_date, datetime, time
        from core.models import Task, ScheduledBlock
        user = document.user

        date_str = str(entry.get('date') or '').strip()
        if not date_str:
            return False
        try:
            event_date = dt_date.fromisoformat(date_str[:10])
        except ValueError:
            return False
        if not exact_dates:
            event_date = self._normalize_future_date(event_date)

        raw_title = (entry.get('title') or entry.get('name') or '').strip()
        title = raw_title if raw_title and raw_title.lower() not in ('none', 'n/a', 'null', '-') else fallback_title
        location = (entry.get('location') or '').strip()
        if location.lower() in ('none', 'n/a', 'null', '-'):
            location = ''

        start_time = parse_time_string(entry.get('start_time', ''))
        end_time = parse_time_string(entry.get('end_time', ''))
        if start_time is None or end_time is None:
            raise ValueError('Heures requises pour matérialiser une entrée datée')

        # idempotence inter-documents: re-importer le meme horaire ne duplique rien
        existing = ScheduledBlock.objects.filter(
            user=user, task__user=user, date=event_date, start_time=start_time,
            end_time=end_time, task__title=title,
        ).first()
        if existing is not None:
            if existing.source_document_id != document.pk:
                self._record_ignored(document.extracted_data, entry, title, 'duplicate')
            return True

        task = Task.objects.create(
            user=user, title=title,
            description=(f"📍 {location}" if location else ''),
            task_type='errand', priority=6,
            deadline=timezone.make_aware(datetime.combine(event_date, time.min)),
        )
        block = ScheduledBlock.objects.create(
            user=user, task=task, date=event_date,
            start_time=start_time, end_time=end_time,
            source_document=document,
            locked=True,  # sanctuaire: la replanification ne bouge pas un evenement date
        )
        created_blocks.append({
            'id': block.pk,
            'type': 'event', 'title': title, 'date': event_date.isoformat(),
            'start': start_time.strftime('%H:%M'), 'end': end_time.strftime('%H:%M'),
        })
        logger.info("Created dated entry '%s' on %s", title, event_date)
        return True

    @staticmethod
    def _record_ignored(data, entry, title, reason):
        data.setdefault('_ignored_entries', []).append({
            'titre': title, 'jour': str(entry.get('date') or entry.get('day') or '?'),
            'debut': str(entry.get('start_time') or '?'),
            'fin': str(entry.get('end_time') or '?'), 'reason': reason,
        })

    def _validated_entries(self, data, warnings):
        """Les champs requis manquants restent des précisions, sans créneau."""
        from datetime import date
        valid = {}
        data['_pending_entries'] = []
        data['_ignored_entries'] = []
        data['_import_receipt_version'] = 1
        labels = {'date': 'date', 'day': 'jour', 'start_time': 'heure de début',
                  'end_time': 'heure de fin'}
        sibling_days = [entry.get('day') for section in ('courses', 'shifts', 'events')
                        for entry in (data.get(section) or []) if isinstance(entry, dict)]
        for section in ('courses', 'shifts', 'events'):
            entries = data.get(section) or []
            if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
                raise ValueError('Structure des entrées invalide')
            valid[section] = []
            for index, entry in enumerate(entries):
                missing = []
                raw_date = str(entry.get('date') or '').strip()
                if raw_date:
                    try:
                        date.fromisoformat(raw_date)
                    except ValueError:
                        missing.append('date')
                elif self._resolve_day(entry.get('day'), sibling_days)[0] is None:
                    missing.append('day')
                for key in ('start_time', 'end_time'):
                    if parse_time_string(entry.get(key)) is None:
                        missing.append(key)
                if missing:
                    data['_pending_entries'].append({
                        'source': section, 'index': index, 'entry': deepcopy(entry),
                        'missing_fields': missing,
                    })
                    title = entry.get('title') or entry.get('name') or entry.get('role') or 'Entrée'
                    detail = f" (jour lu : {entry.get('day')})" if 'day' in missing and entry.get('day') else ''
                    warnings.append(f"« {title} » : précise {', '.join(labels[k] for k in missing)}{detail}.")
                else:
                    valid[section].append(entry)
        return valid

    @transaction.atomic
    def _create_recurring_blocks(self, document: UploadedDocument, data: dict,
                                 *, exact_dates=False) -> list:
        """
        Create RecurringBlock instances from ALL extracted data types.

        Les degradations (jour ignore, heure par defaut, jour ambigu) sont
        collectees dans data['_warnings']: fini le silence, l'agent voit ce
        qui a ete perdu ou approxime et peut le dire a l'utilisateur.

        Args:
            document: The source document
            data: Extracted data dictionary

        Returns:
            list: List of created RecurringBlock instances
        """
        created_blocks = []
        warnings = []
        user = document.user
        entries = self._validated_entries(data, warnings)
        # Les reçus sont propres à ce document, même si l'extraction vient du cache.
        document.extracted_data = data

        # Tous les tokens de jour du document: sert a desambiguiser le "M"
        # seul (mardi/mercredi) par le contexte.
        sibling_days = (
            [c.get('day') for c in entries['courses']]
            + [s.get('day') for s in entries['shifts']]
            + [e.get('day') for e in entries['events']]
        )

        # Update document type based on detected type
        if 'detected_type' in data:
            detected = data['detected_type']
            if detected in ['course_schedule', 'work_schedule', 'mixed']:
                document.document_type = detected
                document.save(update_fields=['document_type'])

        # Create blocks from courses
        logger.info(f"Creating blocks from extracted data: courses={len(data.get('courses', []))}, shifts={len(data.get('shifts', []))}")
        if entries['courses']:
            for idx, course in enumerate(entries['courses']):
                logger.info(f"Processing course {idx}: {course}")
                if self._create_dated_entry(document, course, 'Cours', created_blocks, exact_dates=exact_dates):
                    continue
                day_str = course.get('day', '')
                day, day_ambiguous = self._resolve_day(day_str, sibling_days)

                if day is None:
                    msg = (f"Entrée « {course.get('name', 'Cours')} » ignorée : "
                           f"jour « {day_str} » non reconnu")
                    logger.warning(msg)
                    warnings.append(msg)
                    continue
                if day_ambiguous:
                    warnings.append(
                        f"Jour ambigu « {day_str} » pour « {course.get('name', 'Cours')} » "
                        f"résolu par heuristique ({'mercredi' if day == 2 else 'mardi'}) : "
                        "bloc en attente de confirmation"
                    )

                # Parse time strings to time objects
                start_time = parse_time_string(course.get('start_time', ''))
                end_time = parse_time_string(course.get('end_time', ''))
                start_defaulted = start_time is None
                end_defaulted = end_time is None

                # Handle None values from JSON (including string "None" from Gemini)
                location = course.get('location') or ''
                if location.lower() in ('none', 'n/a', 'null', '-'):
                    location = ''

                # Anti-doublon EXACT inter-documents: find_recurring_conflicts
                # ne voit que les blocs 'fixed', or les blocs d'import naissent
                # 'flexible' -> un re-upload dupliquait tout (vecu: 19->43 blocs).
                course_title = course.get('name') or 'Cours'
                existing = RecurringBlock.all_objects.filter(
                    user=user, title=course_title, day_of_week=day, start_time=start_time,
                ).first()
                if existing is not None:
                    if existing.source_document_id != document.pk:
                        self._record_ignored(data, course, course_title, 'duplicate')
                    logger.info("Skip duplicate course '%s' day %s", course_title, day)
                    continue

                # Skip a course that overlaps an existing block (prevents
                # duplicates on re-upload and internal overlaps).
                if find_recurring_conflicts(
                    user, day, start_time, end_time, night_flag=(end_time <= start_time)
                ):
                    self._record_ignored(data, course, course_title, 'overlap')
                    logger.info("Skip overlapping course '%s' day %s", course.get('name'), day)
                    continue

                confidence, block_status = self._confidence_status(
                    start_defaulted=start_defaulted,
                    end_defaulted=end_defaulted,
                    title_generic=not (course.get('name') or '').strip(),
                    llm_confidence=course.get('confidence'),
                    day_ambiguous=day_ambiguous,
                )

                course_start, course_end = self._entry_bounds(course)
                block = RecurringBlock.objects.create(
                    user=user,
                    title=course_title,
                    block_type='course',
                    day_of_week=day,
                    start_time=start_time,
                    end_time=end_time,
                    location=location,
                    source_document=document,
                    confidence=confidence,
                    status=block_status,
                    start_date=course_start,
                    end_date=course_end,
                )
                created_blocks.append(block)
                logger.info(f"Created course block: {block.title} (conf={confidence}, {block_status}) on day {day}")


        # Create blocks from work shifts
        if entries['shifts']:
            for shift in entries['shifts']:
                if self._create_dated_entry(document, shift, 'Travail', created_blocks, exact_dates=exact_dates):
                    continue
                day_str = shift.get('day', '')
                day, day_ambiguous = self._resolve_day(day_str, sibling_days)

                if day is None:
                    msg = (f"Shift « {shift.get('role', 'Travail')} » ignoré : "
                           f"jour « {day_str} » non reconnu")
                    logger.warning(msg)
                    warnings.append(msg)
                    continue
                if day_ambiguous:
                    warnings.append(
                        f"Jour ambigu « {day_str} » pour un shift "
                        f"résolu par heuristique ({'mercredi' if day == 2 else 'mardi'}) : "
                        "bloc en attente de confirmation"
                    )

                # Parse time strings to time objects
                start_time = parse_time_string(shift.get('start_time', ''))
                end_time = parse_time_string(shift.get('end_time', ''))
                start_defaulted = start_time is None
                end_defaulted = end_time is None

                # Handle None values from JSON (including string "None" from Gemini)
                role = shift.get('role') or ''
                if role.lower() in ('none', 'n/a', 'null', '-'):
                    role = ''
                title = f"Travail - {role}" if role else 'Travail'

                existing = RecurringBlock.all_objects.filter(
                    user=user, title=title, day_of_week=day, start_time=start_time,
                ).first()
                if existing is not None:
                    if existing.source_document_id != document.pk:
                        self._record_ignored(data, shift, title, 'duplicate')
                    logger.info("Skip duplicate shift '%s' day %s", title, day)
                    continue

                # Auto-detect night shift based on times (more reliable than Gemini)
                is_night = is_night_shift(start_time, end_time)
                if is_night:
                    logger.info(f"Auto-detected night shift: {start_time}-{end_time}")

                if find_recurring_conflicts(user, day, start_time, end_time, night_flag=is_night):
                    self._record_ignored(data, shift, title, 'overlap')
                    logger.info("Skip overlapping shift day %s", day)
                    continue

                confidence, block_status = self._confidence_status(
                    start_defaulted=start_defaulted,
                    end_defaulted=end_defaulted,
                    title_generic=not role,
                    llm_confidence=shift.get('confidence'),
                    day_ambiguous=day_ambiguous,
                )

                block = RecurringBlock.objects.create(
                    user=user,
                    title=title,
                    block_type='work',
                    day_of_week=day,
                    start_time=start_time,
                    end_time=end_time,
                    is_night_shift=is_night,
                    source_document=document,
                    confidence=confidence,
                    status=block_status,
                    start_date=self._entry_bounds(shift)[0],
                    end_date=self._entry_bounds(shift)[1],
                )
                created_blocks.append(block)
                logger.info(f"Created work block: {title} (conf={confidence}, {block_status}) on day {day}")


        # Create blocks from events. DEUX cas radicalement differents:
        #  - evenement DATE (match, rendez-vous): une entree PONCTUELLE a cette
        #    date (Task + ScheduledBlock). L'ancien code en faisait un bloc
        #    HEBDOMADAIRE A VIE ("Événement" anonyme repete chaque semaine :
        #    faille vecue: l'horaire de matchs de l'ami de Darius).
        #  - evenement sans date (hebdomadaire assume): bloc recurrent 'other'.
        if entries['events']:
            for event in entries['events']:
                if self._create_dated_entry(document, event, 'Événement', created_blocks, exact_dates=exact_dates):
                    continue

                raw_title = event.get('title') or event.get('name') or ''
                title_generic = not raw_title.strip() or raw_title.lower() in ('none', 'n/a', 'null', '-')
                title = 'Événement' if title_generic else raw_title.strip()

                day_str = event.get('day', '')
                day, day_ambiguous = self._resolve_day(day_str, sibling_days)

                if day is None:
                    msg = (f"Événement « {raw_title or 'Événement'} » ignoré : "
                           f"jour « {day_str} » non reconnu")
                    logger.warning(msg)
                    warnings.append(msg)
                    continue
                if day_ambiguous:
                    warnings.append(
                        f"Jour ambigu « {day_str} » pour « {raw_title or 'Événement'} » "
                        f"résolu par heuristique ({'mercredi' if day == 2 else 'mardi'}) : "
                        "bloc en attente de confirmation"
                    )

                # Parse time strings to time objects
                start_time = parse_time_string(event.get('start_time', ''))
                end_time = parse_time_string(event.get('end_time', ''))
                start_defaulted = start_time is None
                end_defaulted = end_time is None

                # Handle None values from JSON (including string "None" from Gemini)
                # titre deja resolu plus haut (title/name)

                existing = RecurringBlock.all_objects.filter(
                    user=user, title=title, day_of_week=day, start_time=start_time,
                ).first()
                if existing is not None:
                    if existing.source_document_id != document.pk:
                        self._record_ignored(data, event, title, 'duplicate')
                    logger.info("Skip duplicate event '%s' day %s", title, day)
                    continue

                if find_recurring_conflicts(user, day, start_time, end_time, night_flag=(end_time <= start_time)):
                    self._record_ignored(data, event, title, 'overlap')
                    logger.info("Skip overlapping event '%s' day %s", raw_title, day)
                    continue

                confidence, block_status = self._confidence_status(
                    start_defaulted=start_defaulted,
                    end_defaulted=end_defaulted,
                    title_generic=title_generic,
                    llm_confidence=event.get('confidence'),
                    day_ambiguous=day_ambiguous,
                )

                ev_start, ev_end = self._entry_bounds(event)
                block = RecurringBlock.objects.create(
                    user=user,
                    title=title,
                    block_type='other',
                    day_of_week=day,
                    start_time=start_time,
                    end_time=end_time,
                    source_document=document,
                    confidence=confidence,
                    status=block_status,
                    start_date=ev_start,
                    end_date=ev_end,
                )
                created_blocks.append(block)
                logger.info(f"Created event block: {block.title} (conf={confidence}, {block_status}) on day {day}")


        # Canal d'avertissements: ce qui a ete ignore ou approxime est
        # persisté dans extracted_data pour que l'agent le voie (il dump ce
        # JSON dans son contexte) au lieu de croire a une extraction parfaite.
        data['_warnings'] = warnings
        document.extracted_data = data
        document.save(update_fields=['extracted_data'])
        if warnings:
            logger.info(f"Document {document.id}: {len(warnings)} extraction warning(s)")

        return created_blocks
