"""
La partie factuelle de la reponse est rendue par du CODE, pas par un modele.

Depuis le 2026-09-14, UN SEUL NARRATEUR. Avant, DIRE ecrivait une phrase par
action ET le code imprimait une ligne pour la meme action: « J'ai mis a jour
le bloc Gym » trois fois, puis « Bloc Gym mis a jour » trois fois, sans heure.
Desormais le compte rendu des actions vient uniquement de rendu.py (lot b4),
et la prose de DIRE ne le repete jamais: les phrases `actions` ne sont plus
rendues, elles ne servent qu'a compter les references inventees.

Un tour s'affiche en trois sections, dans l'ordre ou elles sont streamees:
FAITS (code), PROSE (ouverture + suite de DIRE, epurees), QUESTION (une seule
par tour, choisie par agent.py selon PRIORITE).
"""
from __future__ import annotations

import re
import unicodedata
from copy import copy
from dataclasses import dataclass, field
from typing import Any, Optional

from pydantic import BaseModel, Field

from services.agent_v2.registre import Registre

# La lecture typee que la boucle unique produit pour les deux regles qui en
# ont besoin (formulaire_cours, creneaux). Avant la boucle unique, elle venait
# d'un appel modele separe (LIRE); desormais le meme tour la remplit, sans
# appel supplementaire.
try:
    from services.agent_v2.lecture_schema import LectureTour
except Exception:  # noqa: BLE001 - schema indisponible dans le portage seul
    LectureTour = Any  # type: ignore[assignment,misc]

# Les cinq lectures dont le resultat merite une liste rendue par le code. Un
# tour ou l'une d'elles a reussi sans que rien ne s'affiche est compte dans
# read_without_list: c'est le defaut « que voici » suivi de rien. Un
# masquage VOULU (lecture sans demande, garde de rendu) n'y entre pas: il
# a son compteur propre, masques.
LECTURES_RENDUES = ("get_week_schedule", "get_today_schedule", "list_blocks",
                    "find_free_slots", "list_tasks")


class ActionCitee(BaseModel):
    ref: str = Field(description="Identifiant EXACT d'une entree du registre, par exemple a1")
    phrase: str = Field(description="Une phrase courte au sujet de CETTE action")


class ReponseDire(BaseModel):
    ouverture: str = Field(
        default="",
        description="Réponds à la demande après les résultats d'outils, y compris une valeur absente ou un échec. N'annonce aucun effet non vérifié.")
    suite: str = Field(
        default="",
        description="Précision utile à la réponse. Donne la liste lue si elle est demandée; n'affirme pas d'action sans reçu vérifié.")
    question: str = Field(
        default="",
        description="Au plus UNE question, finit par '?'. Vide si le code pose déjà une question.")
    options: list[str] = Field(
        default_factory=list,
        description="0, ou 2 à 4 réponses courtes à `question`, tirées des vraies "
                    "entités du registre (créneaux, blocs, jours).")
    refs: list[str] = Field(
        default_factory=list,
        description="Ids EXACTS des reçus de mutation vérifiés (a1, a2, ...). "
                    "Ces références n'autorisent jamais une affirmation en prose.")
    # Garde pour compatibilite: un modele qui la remplit encore voit ses
    # references verifiees, mais ses phrases ne sont JAMAIS rendues.
    actions: list[ActionCitee] = Field(
        default_factory=list, description="Obsolète: laisse vide.")
    # Lecture typee pour les regles du code (formulaire_cours, creneaux).
    # Remplis-la quand le message demande un ajout, une suppression, un
    # deplacement ou une consultation ciblee; sinon laisse null. Ne complete
    # jamais: ce que le message ne donne pas reste vide.
    lecture: Optional[LectureTour] = Field(
        default=None,
        description="Lecture typee du message (regles formulaire_cours/creneaux), ou null.")


# ── Couture avec rendu.py ────────────────────────────────────────────────


def _charger_rendu():
    """rendu.py, charge par une fonction pour que les tests puissent le simuler."""
    from services.agent_v2 import rendu
    return rendu


def bloc_lecture(registre: Registre, aujourdhui=None) -> str:
    """Ce que l'agent a VU, rendu par du code, sur un tour sans mutation."""
    return _charger_rendu().rendre_lecture(registre, aujourdhui)


def bloc_factuel(registre: Registre, aujourdhui=None, cles_posees=None,
                 sans_lecture: bool = False, titres_vises=None) -> str:
    """Le compte rendu deterministe du tour: les faits, sinon la lecture.

    `cles_posees` dit quelles actions retenues sont couvertes par la question
    du tour: rendu.py tait celles-la et donne une ligne aux autres.
    `sans_lecture`: la lecture n'a servi qu'a preparer un formulaire ou un
    choix, elle ne se deverse pas au-dessus (banc du round 4, s02-1).
    """
    r = _charger_rendu()
    # Le narrateur historique reçoit seulement les réussites relues. Une
    # proposition structurée ne confirme aucune écriture et reste affichable.
    incertaines = {a.id for a in registre.mutations() if a.succes and not a.etat_verifie
                   and not (a.outil in ("optimize_week", "organize_day")
                            and a.donnees.get("applied") is False)
                   and not (a.outil == "update_preferences"
                            and a.donnees.get("updated_fields") == [])}
    verifie = copy(registre)
    verifie.actions = [a for a in registre.actions if a.id not in incertaines]
    verifie.ecarts = [e for e in registre.ecarts if e.action_id not in incertaines]
    faits = r.rendre_faits(verifie, aujourdhui, cles_posees)
    if incertaines:
        avertissement = "Je ne peux pas confirmer les changements : la relecture ne les a pas vérifiés."
        faits = f"{faits}\n\n{avertissement}" if faits else avertissement
    if faits and not sans_lecture and _abandons_seuls(registre):
        # Revue du round 6: la ligne d'abandon (D2) remplacait la lecture que
        # le message demandait (« c'est quoi mon horaire demain ? »). Elle la
        # precede maintenant.
        lecture = _lecture(r, registre, aujourdhui, titres_vises)
        return f"{faits}\n\n{lecture}" if lecture else faits
    if faits or sans_lecture:
        return faits or ""
    return _lecture(r, registre, aujourdhui, titres_vises)


def _lecture(r, registre: Registre, aujourdhui, titres_vises) -> str:
    """La lecture rendue; les titres vises ne passent que s'il y en a."""
    if titres_vises:
        return r.rendre_lecture(registre, aujourdhui, titres_vises)
    return r.rendre_lecture(registre, aujourdhui)


def _abandons_seuls(registre: Registre) -> bool:
    """Les seuls faits du tour sont des demandes laissees tombees par le code:
    aucune autre mutation (reussie ou retenue), aucun ecart, aucun arret."""
    abandons = {id(a) for a in registre.actions
                if (a.donnees or {}).get("abandonnee_par_le_code")}
    if not abandons:
        return False
    if any(a.est_mutation for a in registre.actions if id(a) not in abandons):
        return False
    if any(getattr(e, "genre", None) for e in registre.ecarts):
        return False
    return not (registre.budget_epuise or getattr(registre, "boucle_interrompue", False))


def question_code(demandes: list[dict], aujourdhui=None) -> tuple[str, list[dict], list[str]]:
    """(question, chips avec leur option, cles rendues) pour les demandes du tour."""
    if not demandes:
        return "", [], []
    return _charger_rendu().rendre_demandes(demandes, aujourdhui)


def marqueurs_bruts(texte: str) -> list[str]:
    """Les traces de texte ecrit pour le modele dans ce que lit l'utilisateur."""
    return list(_charger_rendu().marqueurs_bruts(texte or ""))



# ── Composition de la reponse ────────────────────────────────────────────

_FIN_DE_PHRASE = re.compile(r"(?<=[.!?…])\s+")
_VOICI = re.compile(r"\b(?:que\s+)?voici\b", re.IGNORECASE)
# Un compte nu: « 3 créneaux », « deux blocs ». « un bloc » n'est pas un
# compte, et le retirer tuerait des offres legitimes.
_COMPTE_NU = re.compile(
    r"\b(?:\d+|deux|trois|quatre|cinq|six|sept|huit|neuf|dix)\s+"
    r"(?:blocs?|cr[ée]neaux?|t[âa]ches?)\b",
    re.IGNORECASE)
OPTIONS_MAX = 4
# Les questions du code apres lesquelles la prose de DIRE ne s'affiche pas.
MOTIFS_CODE_SEUL = frozenset({"destructif", "portee_jour", "portee_changement"})


@dataclass
class Composition:
    faits: str = ""
    prose: str = ""
    question: str = ""
    chips: list[dict] = field(default_factory=list)
    motif: str = ""
    demandes: list[dict] = field(default_factory=list)
    cles_posees: list[str] = field(default_factory=list)
    rejetees: int = 0
    lecture_sans_liste: bool = False
    redites: int = 0

    @property
    def sections(self) -> list[str]:
        return [s for s in (self.faits, self.prose, self.question) if s]

    @property
    def texte(self) -> str:
        return "\n\n".join(self.sections)


# « jeudi 17 sept. ou tous les jeudis ? » est UNE phrase: un point
# d'abreviation de mois ou de jour suivi d'une minuscule ne la coupe pas.
# Sans cette couture, la question restait a moitie dans la prose (round 4).
_ABREVIATION_EN_QUEUE = re.compile(
    r"\b(?:janv|f[ée]vr|avr|juil|sept|oct|nov|d[ée]c|lun|mar|mer|jeu|ven|sam|dim)\.$",
    re.IGNORECASE)
_DEBUT_MINUSCULE = re.compile(r"^[a-zàâçéèêëîïôûùüÿœ0-9]")


def _phrases(texte: str) -> list[str]:
    morceaux = [p.strip() for p in _FIN_DE_PHRASE.split(texte or "") if p.strip()]
    phrases: list[str] = []
    for morceau in morceaux:
        if phrases and _ABREVIATION_EN_QUEUE.search(phrases[-1]) \
                and _DEBUT_MINUSCULE.match(morceau):
            phrases[-1] = f"{phrases[-1]} {morceau}"
        else:
            phrases.append(morceau)
    return phrases


def _sans_annonce_vide(texte: str, *, liste_lue: bool = False) -> tuple[str, int]:
    """Retire une annonce seulement si aucune liste ne la suit dans la phrase."""
    gardees: list[str] = []
    retirees = 0
    for phrase in _phrases(texte):
        if _VOICI.search(phrase) or _COMPTE_NU.search(phrase):
            # La liste peut désormais être rédigée par le modèle. Son titre
            # et ses éléments restent ensemble lorsque le modèle les fournit
            # après les deux-points, sur la même ligne ou sur les suivantes.
            if not liste_lue or not re.search(r":\s*\S", phrase):
                retirees += 1
                continue
        gardees.append(phrase)
    return " ".join(gardees), retirees


# « bloc » et « formulaire » s'y ajoutent: « Remplis le formulaire »,
# « le bloc de sommeil chevauche ton quart » (banc du 2026-09-14, round 2).
_VOCABULAIRE_INTERNE = re.compile(
    r"\b(?:flexibles?|verrouill\w*|port[ée]e|clarifi\w*|blocs?|formulaires?)\b", re.IGNORECASE)


def _sans_vocabulaire_interne(texte: str) -> str:
    return " ".join(p for p in _phrases(texte) if not _VOCABULAIRE_INTERNE.search(p))


# ── Tiret long, mecanique, questions hors champ (round 4) ──────────────────

# U+2014 ecrit par echappement: la regle zero tiret long vaut aussi pour ce
# fichier. Le premier devient « : », les suivants « ; », un tiret en tete ou
# en queue disparait.
_TIRET_LONG = re.compile("\\s*\u2014\\s*")


def sans_tiret_long(texte):
    """Retire tout tiret long d'un texte montre a l'utilisateur."""
    if not isinstance(texte, str) or "\u2014" not in texte:
        return texte
    rang = {"n": 0}

    def _remplacer(m):
        if m.start() == 0 or m.end() == len(texte):
            return " "
        rang["n"] += 1
        return " : " if rang["n"] == 1 else " ; "

    return " ".join(_TIRET_LONG.sub(_remplacer, texte).split(" ")).strip()


_FIN_QUESTION = re.compile(r"\?[\s\"'»)\]]*$")


def _est_question(phrase: str) -> bool:
    return bool(_FIN_QUESTION.search(phrase or ""))


def contient_question(texte: str) -> bool:
    """Une phrase du texte finit-elle par « ? » ?"""
    return any(_est_question(p) for p in _phrases(texte or ""))


# La mecanique de l'interface decrite a l'utilisateur (banc du round 3):
# « le tout est pré-rempli », « Réponds « Tous les jeudis » », « touche un des
# boutons ». Round 8: seule la mecanique de l'interface tombe (bouton, puce,
# formulaire, champ, coche, clique, appuie). Les tournures du banc du round 5
# (« Choisis tes trois jours », « dans la liste », « l'étendue », « heures
# proposées », « ajuste si besoin », « réponds par ») retiraient aussi des
# conseils ordinaires (« Choisis une matière à la fois. »): elles sont
# retirees. Une phrase de mecanique qui passe coute une phrase de trop, comme
# sur main; un conseil retire coutait une reponse.
_MECANIQUE = re.compile(
    r"\brempli(?:s|r)\s+(?:le|les|ce|ces)\s+(?:formulaires?|champs?)\b"
    r"|\bpr[ée][- ]?rempli\w*"
    r"|\br[ée]ponds?\s*[«\"“]"
    # Round 9 (K5): « puce » seule avalait « marché aux puces ». Elle ne tombe
    # qu'avec un determinant d'interface (la, les, une, cette, ces, chaque,
    # une des, l'une des), jamais apres « aux », ni devant « électronique ».
    r"|\bboutons?\b"
    r"|\b(?:la|les|une|cette|ces|chaque|(?:l['’])?(?:une|un)\s+des)\s+puces?\b(?!\s+[ée]lectroniques?\b)"
    r"|\bcoch(?:e|es|er|ez|ée|ées)\b|\bclique\w*|\bappuie\w*\s+sur\b"
    r"|\bci-(?:dessous|dessus)\b"
    r"|\b(?:le|les|ce|ces|chaque|un|des)\s+champs?\b",
    re.IGNORECASE)
# Une absence affirmee alors que le code affiche la liste lue (banc du round
# 4, s03-1). Round 6 (D7): la phrase ne tombe que si elle nomme un TITRE que
# la liste affiche. « Tu n'as pas d'examen lundi. » est une vraie reponse et
# doit survivre; « Il n'y a pas de cours de maths » au-dessus de « Calcul
# différentiel » survit aussi, faute de meme titre (ecart accepte: le code
# ne devine pas qu'un cours de maths est ce calcul).
_ABSENCE = re.compile(
    r"\bil\s+n['’]?\s*y\s+a\s+(?:pas|aucun\w*|rien)\b|\btu\s+n['’]?\s*as\s+(?:pas|aucun\w*)\b"
    r"|\bn['’]?\s*(?:appara[iî]\w*|figure\w*)\s+pas\b|\baucun\w*\s+\w+\s+(?:dans|à|a)\s+ton\b",
    re.IGNORECASE)
# Une demande a l'imperatif, seconde question deguisee quand le code demande
# deja: « Dis-moi aussi vers quel jour tu veux le déplacer. »
_DEMANDE_EN_PROSE = re.compile(
    r"^(?:et\s+|alors\s+|sinon\s+)?(?:dis|donne|indique|pr[ée]cise|confirme)[- ]moi\b",
    re.IGNORECASE)


_BLOC_TEXTE = re.compile(r"^(.*\S)\s\(\d{1,2}:\d{2}-\d{1,2}:\d{2}\)$")


def _plat(texte: str) -> str:
    """Minuscules, sans accents ni ponctuation, espaces simples.

    Les apostrophes courbes des titres en base (« Conception d’applications »)
    deviennent droites AVANT la normalisation: sinon NFKD les efface et
    « d’applications » ne se rapproche plus de « d'applications ».
    """
    droit = (texte or "").replace("’", "'").replace("‘", "'")
    sans_accents = unicodedata.normalize("NFKD", droit).encode("ascii", "ignore").decode("ascii")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", sans_accents.lower()).split())


def _collecter_titres(valeur, sortie: set) -> None:
    if isinstance(valeur, dict):
        for cle, v in valeur.items():
            if cle in ("title", "titre") and isinstance(v, str):
                sortie.add(v)
            else:
                _collecter_titres(v, sortie)
    elif isinstance(valeur, (list, tuple)):
        for v in valeur:
            _collecter_titres(v, sortie)
    elif isinstance(valeur, str):
        m = _BLOC_TEXTE.match(valeur.strip())
        if m:
            sortie.add(m.group(1))


def _titres_affiches(registre: Registre, faits: str) -> set[str]:
    """Les titres (aplatis) lus ce tour ET visibles dans la liste affichee."""
    candidats: set = set()
    for a in registre.actions:
        if a.succes and a.outil in LECTURES_RENDUES:
            _collecter_titres(a.donnees, candidats)
    for ligne in (faits or "").splitlines():
        if "·" in ligne:
            candidats.add(ligne.rsplit("·", 1)[1])
    affiche = f" {_plat(faits)} "
    return {t for t in map(_plat, candidats) if len(t) >= 3 and f" {t} " in affiche}


def _absence_contredite(phrase: str, titres: set[str]) -> bool:
    if not titres or not _ABSENCE.search(phrase or ""):
        return False
    plate = f" {_plat(phrase)} "
    return any(f" {t} " in plate for t in titres)


# Une heure dite par le modele: « 8 h », « 8 h 30 », « 13:00 ». « 2 heures »
# n'en est pas une (pas de frontiere de mot apres le h).
_HEURE_DITE = re.compile(r"\b\d{1,2}\s*h(?:\s*\d{2})?\b|\b\d{1,2}:\d{2}\b")


def _redit_la_liste(phrase: str, titres: set[str]) -> bool:
    """La phrase raconte-t-elle la liste que le code affiche deja ?

    Trois formes, mesurees en prod le 2026-09-29 (« Voici ton mardi ! Deux
    cours au programme, Conception d'applications de 8 h a 11 h puis... »):
    l'annonce d'une liste qui la precede, un element nomme avec son heure, ou
    deux elements nommes. Un conseil qui nomme UN element sans son heure
    survit (« Pense a souper avant ton cours »).
    """
    if _VOICI.search(phrase or "") or _COMPTE_NU.search(phrase or ""):
        return True
    if not titres:
        return False
    plate = f" {_plat(phrase)} "
    nommes = sum(1 for t in titres if f" {t} " in plate)
    if not nommes:
        return False
    return nommes >= 2 or bool(_HEURE_DITE.search(phrase or ""))


def _references_rejetees(brut, registre: Registre) -> int:
    rejetees = 0
    for ref in getattr(brut, "refs", None) or []:
        if registre.par_id(ref) is None:
            rejetees += 1
    for citee in getattr(brut, "actions", None) or []:
        if registre.par_id(getattr(citee, "ref", None)) is None:
            rejetees += 1
    return rejetees


def composer(brut: ReponseDire | None, registre: Registre, faits: str,
             question_code: dict | None) -> Composition:
    """Assemble les trois sections a partir d'une sortie DIRE deja epuree.

    (b) une seule reference inconnue et TOUT ce que DIRE a ecrit tombe:
        ouverture, suite, question et options. Un redacteur qui invente une
        action n'est pas cru sur le reste.
    (c) les options ne partent qu'avec une question et seulement a 2, 3 ou 4.
    (e) sans faits affiches, une phrase qui annonce une liste (« que voici »,
        « 3 créneaux ») est retiree: elle promettrait ce qui ne suit pas.
    (f) si le code pose deja une question, celle de DIRE est ecartee.
    (g) si le code affiche déjà une liste lue, une phrase qui la redit
        (annonce, élément nommé avec son heure, ou deux éléments nommés)
        tombe. Sans liste du code, celle du modèle reste visible.
    Les phrases de `actions` ne sont jamais rendues (un seul narrateur).
    """
    faits = faits or ""
    rejetees = _references_rejetees(brut, registre) if brut is not None else 0
    from services.agent_v2.validation_recus import est_attestee
    if (brut is not None and not rejetees and not question_code
            and not brut.suite and est_attestee(registre, brut.ouverture)):
        return Composition(prose=sans_tiret_long(brut.ouverture))

    ouverture = suite = question = ""
    options: list = []
    if brut is not None and not rejetees:
        ouverture = sans_tiret_long((getattr(brut, "ouverture", "") or "").strip())
        suite = sans_tiret_long((getattr(brut, "suite", "") or "").strip())
        question = sans_tiret_long((getattr(brut, "question", "") or "").strip())
        options = [sans_tiret_long(o) for o in list(getattr(brut, "options", None) or [])]

    # Le vocabulaire interne (« flexible », « verrouiller », « portee »,
    # « clarifier ») ne parle pas a l'utilisateur (banc du 2026-09-14), ni la
    # mecanique de l'interface (banc du round 3).
    ouverture = _sans_vocabulaire_interne(ouverture)
    suite = _sans_vocabulaire_interne(suite)
    if _VOCABULAIRE_INTERNE.search(question) or _MECANIQUE.search(question):
        question, options = "", []
    options = [o for o in options if not _VOCABULAIRE_INTERNE.search(str(o or ""))]

    lecture_sans_liste = False
    redites = 0
    if not faits:
        liste_lue = any(a.succes and not a.est_mutation
                        and (a.public or a.donnees) for a in registre.actions)
        ouverture, n1 = _sans_annonce_vide(ouverture, liste_lue=liste_lue)
        suite, n2 = _sans_annonce_vide(suite, liste_lue=liste_lue)
        lecture_sans_liste = bool(n1 or n2)
    elif any(a.succes and a.outil in LECTURES_RENDUES for a in registre.actions):
        titres = _titres_affiches(registre, faits)
        # (g) Si une LECTURE PURE affiche sa liste par le code, une phrase
        # qui la redit est un second narrateur (mesure prod du 2026-09-29).
        # Un tour qui a mute garde sa prose: « je l'ai deplace a 14 h » nomme
        # un titre et une heure sans rien redire.
        lecture_pure = not any(a.succes and a.est_mutation for a in registre.actions)

        # A short reply can be a verbatim list item. Keep every added detail.
        lignes_affichees = {line.strip().removeprefix("- ").strip() for line in faits.splitlines()}

        def _garder(texte: str) -> tuple[str, int]:
            gardees: list[str] = []
            tombees = 0
            for phrase in _phrases(texte):
                if _absence_contredite(phrase, titres):
                    continue
                if lecture_pure and (phrase in lignes_affichees or _redit_la_liste(phrase, titres)):
                    tombees += 1
                    continue
                gardees.append(phrase)
            return " ".join(gardees), tombees

        ouverture, r1 = _garder(ouverture)
        suite, r2 = _garder(suite)
        redites = r1 + r2
        if _absence_contredite(question, titres):
            question, options = "", []

    # Une question par reponse, et dans son champ (lot 3d, banc du round 3).
    # Une question ecrite en prose sort de la prose: elle devient LA question
    # s'il n'y en a aucune, sinon elle tombe. Quand le code, un formulaire ou
    # un choix porte deja la question, toute question de DIRE tombe, et ses
    # demandes a l'imperatif (« Dis-moi aussi... ») avec.
    questions_en_prose: list[str] = []

    def _garder(texte: str) -> str:
        gardees = []
        for phrase in _phrases(texte):
            if _MECANIQUE.search(phrase):
                continue
            if _est_question(phrase):
                questions_en_prose.append(phrase)
                continue
            if question_code and _DEMANDE_EN_PROSE.match(phrase):
                continue
            gardees.append(phrase)
        return " ".join(gardees)

    ouverture = _garder(ouverture)
    suite = _garder(suite)
    prose = " ".join(p for p in (ouverture, suite) if p).strip()

    if question_code:
        if question_code.get("motif") in MOTIFS_CODE_SEUL:
            # Round 10 (P3, banc r9): sous une question destructive du code,
            # DIRE n'avait rien a ajouter et ecrivait l'attente ou la maniere
            # de repondre (« Je comprends, attends ta confirmation. »,
            # « Parfait. Réponds seulement ce jeudi ou tous les jeudis »). La
            # question nomme deja les cibles: le code parle seul.
            prose = ""
        return Composition(
            faits=faits,
            prose=prose,
            question=sans_tiret_long((question_code.get("question") or "").strip()),
            chips=[dict(c) for c in question_code.get("chips") or []],
            motif=question_code.get("motif") or "",
            demandes=list(question_code.get("demandes") or []),
            cles_posees=list(question_code.get("cles_posees") or []),
            rejetees=rejetees,
            lecture_sans_liste=lecture_sans_liste,
            redites=redites,
        )

    propres: list[str] = []
    for option in options:
        texte = str(option or "").strip()
        if texte and texte not in propres:
            propres.append(texte)
    propres = propres[:OPTIONS_MAX]
    if not question and questions_en_prose:
        # Les options de DIRE repondaient a SON champ question, vide ici:
        # elles ne suivent pas une question venue de la prose.
        question, propres = questions_en_prose[0], []
    if not question or len(propres) < 2:
        propres = []
    return Composition(
        faits=faits,
        prose=prose,
        question=question,
        chips=[{"label": o, "value": o} for o in propres],
        motif="dire" if question else "",
        rejetees=rejetees,
        lecture_sans_liste=lecture_sans_liste,
        redites=redites,
    )


def assembler(brut: ReponseDire, registre: Registre) -> tuple[str, int]:
    """Le texte final (faits, prose, question) et le nombre de references rejetees."""
    compo = composer(brut, registre, bloc_factuel(registre), None)
    return compo.texte, compo.rejetees


# ── La section RESTE: demande contre place, rendu par du code ─────────────
#
# Piece de la spec (6.x, « comparateur de quantite et section RESTE »)
# signalee absente des la verification du plan du 2026-08-24, et reclamee par
# les faits le 2026-08-30: quand l'utilisateur demande 6 h et que l'agent en
# place 2, le compte rendu annonce un succes et rien ne nomme le manque. Le
# modele ne peut pas etre charge de ce calcul: c'est une soustraction, elle
# se rend par du code.

_NOMBRES_EN_MOTS = {
    "un": 1, "une": 1, "deux": 2, "trois": 3, "quatre": 4, "cinq": 5,
    "six": 6, "sept": 7, "huit": 8, "neuf": 9, "dix": 10,
}
# Une DUREE, jamais une heure d'horloge (revue du 2026-09-14: « de 14 h à
# 16 h » donnait « Il manque 12 h », et « 2026-09-17\nHeure du rendez-vous »
# lisait 17 h parce que \s traversait le saut de ligne). Trois formes
# comptent: « N heures », « N h de/d' » + nom, « pendant N h ». Un nombre colle
# a un chiffre, un tiret, deux-points ou une barre (date, plage) ne compte pas,
# ni un « N h » precede de de/à/vers/dès/avant/après ou suivi d'une autre heure.
_NOMBRE = r"(\d+(?:[.,]\d+)?|" + "|".join(_NOMBRES_EN_MOTS) + r")"
_HEURES_DEMANDEES = re.compile(
    r"(?<![\w:/.,\-–])" + _NOMBRE + r"[ \t]*(heures?\b|h\b)",
    re.IGNORECASE)
_AVANT_HORLOGE = re.compile(
    r"(?:\b(?:de|des|dès|a|à|vers|avant|apres|après|jusqu'?(?:a|à)|entre|et|ou|midi|minuit)"
    r"|[\-–])[ \t]*$",
    re.IGNORECASE)
_APRES_HORLOGE = re.compile(r"^[ \t]*(?:\d|[aà][ \t]+\d|[\-–]|jusqu)", re.IGNORECASE)
_SUIVI_DE_NOM = re.compile(r"^[ \t]*(?:de\b|d['’])", re.IGNORECASE)
_AVANT_DUREE = re.compile(r"\b(?:pendant|durant|environ|au total|en tout|total de)[ \t]*$", re.IGNORECASE)
_COMPTE_DEMANDE = re.compile(
    r"(?<![\w:/.,\-–])(\d+|" + "|".join(_NOMBRES_EN_MOTS) + r")[ \t]*"
    r"(?:blocs?|s[ée]ances?|sessions?|cr[ée]neaux?|entra[iî]nements?)\b",
    re.IGNORECASE)
_RESUME_DE_FORMULAIRE = re.compile(r"^\s*voici mes r[ée]ponses", re.IGNORECASE)


def _duree_demandee(message: str):
    """Le premier « N h » du message qui est une vraie duree, ou None."""
    for m in _HEURES_DEMANDEES.finditer(message):
        avant, apres = message[:m.start()], message[m.end():]
        if _AVANT_HORLOGE.search(avant) or _APRES_HORLOGE.match(apres):
            continue
        unite = m.group(2).lower()
        if unite.startswith("heure") or _SUIVI_DE_NOM.match(apres) or _AVANT_DUREE.search(avant):
            return m
    return None

_CREATEURS = ("create_block", "schedule_task_at")


def _en_nombre(brut: str) -> float:
    brut = brut.lower().replace(",", ".")
    return _NOMBRES_EN_MOTS.get(brut, 0) or float(brut)


def _minutes(debut: str, fin: str, overnight: bool = False) -> int:
    h1, m1 = int(debut[:2]), int(debut[3:5])
    h2, m2 = int(fin[:2]), int(fin[3:5])
    duree = (h2 * 60 + m2) - (h1 * 60 + m1)
    if duree <= 0 or overnight:
        duree += 24 * 60
        duree %= 24 * 60
    return duree


def _fmt_minutes(minutes: int) -> str:
    h, m = divmod(max(0, minutes), 60)
    if h and m:
        return f"{h} h {m:02d}"
    if h:
        return f"{h} h"
    return f"{m} min"


def _creations_du_tour(registre: Registre) -> tuple[int, int]:
    """(nombre cree, minutes creees), dedoublonne par id.

    Le dedoublonnage par id est essentiel: un rejeu idempotent inscrit la
    MEME action une seconde fois au registre, et une somme naive compterait
    double ce qui n'a ete cree qu'une fois.
    """
    vus: set = set()
    compte = 0
    minutes = 0
    for a in registre.actions:
        if not a.etat_verifie or a.outil not in _CREATEURS:
            continue
        donnees = a.donnees or {}
        entrees = list(donnees.get("created") or [])
        sb = donnees.get("scheduled_block")
        if sb:
            entrees.append(sb)
        for e in entrees:
            cle = (a.outil, e.get("id"))
            if e.get("id") is not None and cle in vus:
                continue
            vus.add(cle)
            compte += 1
            debut, fin = e.get("start_time"), e.get("end_time")
            if debut and fin:
                minutes += _minutes(debut, fin, bool(e.get("overnight") or e.get("is_night_shift")))
    return compte, minutes


def bloc_reste(message: str, registre: Registre) -> str:
    """Nomme le manque quand on a place moins que demande. Sinon, rien.

    Trois conditions, toutes necessaires:
    - le message porte une quantite explicite (heures ou nombre d'elements);
    - le tour a reellement CREE quelque chose (sur une suppression ou un
      refus, comparer n'aurait aucun sens et le succes n'est pas annonce);
    - le place est strictement sous le demande. Quand tout rentre, la ligne
      se tait: annoncer qu'il ne manque rien serait du bruit.
    """
    if not message or _RESUME_DE_FORMULAIRE.match(message):
        # Un formulaire rempli porte des dates et des heures, jamais une
        # quantite demandee.
        return ""
    compte, minutes = _creations_du_tour(registre)
    if compte == 0:
        return ""

    m_heures = _duree_demandee(message)
    if m_heures:
        demande_min = int(round(_en_nombre(m_heures.group(1)) * 60))
        if 0 < minutes < demande_min:
            return (f"- Demandé : {_fmt_minutes(demande_min)}. "
                    f"Placé : {_fmt_minutes(minutes)}. "
                    f"Il manque {_fmt_minutes(demande_min - minutes)}.")
        return ""

    m_compte = _COMPTE_DEMANDE.search(message)
    if m_compte:
        demande_n = int(_en_nombre(m_compte.group(1)))
        if 0 < compte < demande_n:
            manque = demande_n - compte
            return (f"- Demandé : {demande_n}. Créé : {compte}. "
                    f"Il en manque {manque}.")
    return ""
