"""
La couche de jugement : des decisions typees au lieu des regex d'intention.

Principe (2026-09-29, Darius) : jamais de vocabulaire ecrit a la main, de
listes de declencheurs ou de regex pour detecter l'intention utilisateur afin
de declencher ou restreindre une action. L'intention peut etre tout autre.
Le code pose donc des QUESTIONS typees (choice/score/noul) sur l'etat du tour,
et un modele de decision y repond. Le code ne lit plus les mots, il lit des
decisions.

Fournisseur principal : Jev (TypeSafe AI), modele de decision non
autoregressif. POST {JEV_API_URL} (defaut
https://api.typesafe.ai/v1/systemone, d'apres la doc officielle
docs.typesafe.ai),
Bearer JEV_API_KEY, body {model, state, questions}. Reponse
{model, answers: {qid: {choice|score|noul, confidence, probabilities}}, usage}.

Repli sans cle : un LLM en sortie structuree (meme pattern que lecture.py
LIRE, pydantic-ai, output_type). Si ca echoue aussi : indisponible.

Regle d'or : un echec de validation ou un timeout rend INDISPONIBLE, jamais
une approbation par defaut. Sur une action destructive, un jugement incertain
ou indisponible impose le comportement prudent (demander), jamais une
execution silencieuse. C'est l'appelant qui applique cette politique ; ici on
ne fait que dire ce qu'on sait, avec un niveau de confiance.
"""
from __future__ import annotations

import hashlib
import json
import logging
import asyncio
import time
from typing import Any, Optional

from django.conf import settings

from services.agent_v2.trace_tour import trace_courante

logger = logging.getLogger(__name__)

# -- types de questions ----------------------------------------------------
TYPE_NOUL = "noul"
TYPE_CHOICE = "choice"
TYPE_SCORE = "score"
TYPES_QUESTION = frozenset({TYPE_NOUL, TYPE_CHOICE, TYPE_SCORE})

# -- statuts d'une reponse ---------------------------------------------------
STATUT_DECISION = "decision"       # confiance >= seuil : le code peut trancher
STATUT_INCERTAIN = "incertain"     # reponse valide mais confiance trop basse
STATUT_INDISPONIBLE = "indisponible"  # Jev puis le repli ont echoue


def _cle_jev() -> str:
    # Convention officielle des SDK TypeSafe: TYPESAFE_API_KEY. JEV_API_KEY
    # reste le nom historique du projet, prioritaire s'il est defini.
    # Les deux noms passent par les REGLAGES, jamais par os.environ: une
    # lecture directe contournait la coupure de test (settings._EN_TEST) et
    # la suite repartait vers le fournisseur avec les cles du poste.
    return (getattr(settings, "JEV_API_KEY", "")
            or getattr(settings, "TYPESAFE_API_KEY", "") or "")


def _url_jev() -> str:
    # Endpoint officiel verifie sur docs.typesafe.ai (quickstart + API
    # reference). thejevai.com est un tiers non affilie: ne pas l'utiliser.
    return getattr(settings, "JEV_API_URL",
                   "https://api.typesafe.ai/v1/systemone") or \
        "https://api.typesafe.ai/v1/systemone"


def _modele_jev() -> str:
    return getattr(settings, "JEV_MODEL", "jev-latest") or "jev-latest"


def _delai_jev() -> float:
    try:
        return max(0.5, float(getattr(settings, "JEV_TIMEOUT", 2.5)))
    except (TypeError, ValueError):
        return 2.5


def _seuil_decision() -> float:
    """Confiance minimale pour qu'une reponse devienne une decision."""
    try:
        seuil = float(getattr(settings, "JUGEMENT_SEUIL_DECISION", 0.8))
    except (TypeError, ValueError):
        return 0.8
    return min(1.0, max(0.0, seuil))


def _repli_llm_actif() -> bool:
    return str(getattr(settings, "JUGEMENT_REPLI_LLM", "1")).lower() not in (
        "0", "false", "non")


# -- questions pretes a l'emploi ----------------------------------------------
#
# Les instructions sont en francais (le repo est francophone, l'etat juge est
# du francais quebecois). Si le banc montre que Jev juge moins bien le
# francais que l'anglais, ces instructions passeront a l'anglais ; l'etat
# restera en francais.

def q_suppression() -> dict:
    """Noul : le message demande-t-il de SUPPRIMER quelque chose ?"""
    return {
        "type": TYPE_NOUL,
        "instructions": (
            "Ce message demande-t-il de SUPPRIMER quelque chose (un cours, "
            "un bloc, une tache, un evenement, des donnees) ? Reponds oui "
            "seulement si la suppression est l'action demandee par le message."
        ),
        "criteria": {
            "oui": "le message demande une suppression",
            "non": "le message ne demande pas de suppression",
        },
    }


def q_jour_vise() -> dict:
    """Noul : le message vise-t-il un jour precis pour son action ?"""
    return {
        "type": TYPE_NOUL,
        "instructions": (
            "Le message vise-t-il un jour precis (nom de jour, demain, "
            "apres-demain, une date) pour l'action qu'il demande ? Reponds "
            "oui seulement si un jour est nomme ou clairement designe."
        ),
        "criteria": {
            "oui": "un jour precis est vise",
            "non": "aucun jour precis n'est vise",
        },
    }


def q_intention(question_posee: str, cible: str = "") -> dict:
    """Choice : que fait ce message face a la question en attente ?

    Remplace les regex _MARQUE_GARDE, _VERBE_SUPPRESSION, _NOUVELLE_REQUETE,
    _NOUVELLE_DESTRUCTION, _CHANGE_D_AVIS, _PORTEE_NIEE, _OCCURRENCE,
    _TOMBER_AVEC_OBJET et les listes _OUI/_NON/_POLITESSE.
    """
    precision = f' (au sujet de : {cible})' if cible else ""
    return {
        "type": TYPE_CHOICE,
        "instructions": (
            f"Une question a ete posee a l'utilisateur : "
            f"\u00ab {question_posee} \u00bb{precision}. "
            "Que fait son message en reponse ? Ne devine pas au-dela de ce "
            "qui est ecrit : en cas de doute, choisis incertain."
        ),
        "options": {
            "confirme": "il confirme, dit oui, accepte",
            "annule": ("il annule, garde, laisse tomber : il ne veut rien "
                       "changer"),
            "precise": ("il repond a la question : il choisit une option ou "
                        "donne la precision demandee"),
            "nouvelle_requete": ("il fait une nouvelle demande sans rapport "
                                 "avec la question posee"),
            "incertain": "impossible a trancher",
        },
    }


def q_portee() -> dict:
    """Choice : quelle portee l'utilisateur choisit-il pour la suppression ?"""
    return {
        "type": TYPE_CHOICE,
        "instructions": (
            "Pour la suppression en question, quelle portee l'utilisateur "
            "choisit-il ? En cas de doute, choisis incertain."
        ),
        "options": {
            "occurrence": "cette occurrence seulement (une fois, ce jour-la)",
            "serie": "toute la serie (toujours, chaque semaine)",
            "annuler": "annuler : ne rien supprimer",
            "incertain": "impossible a trancher",
        },
    }


def q_saut_ou_suppression() -> dict:
    """Choice : le message veut-il sauter une occurrence, ou supprimer large ?

    Remplace _saut_suspect (outils.py) et ses regex _TOUT/_UNE_SEULE_FOIS.
    """
    return {
        "type": TYPE_CHOICE,
        "instructions": (
            "L'utilisateur parle de sauter ou d'enlever quelque chose un jour "
            "donne. S'agit-il vraiment d'un saut ponctuel (une seule "
            "occurrence, un jour precis), ou veut-il en fait supprimer "
            "largement (tout, tous les jours, toute la serie) ? En cas de "
            "doute, choisis incertain."
        ),
        "options": {
            "saut_ponctuel": "sauter une seule occurrence, un jour precis",
            "suppression_large": "supprimer largement : tout, tous, la serie",
            "incertain": "impossible a trancher",
        },
    }


def q_portee_changement() -> dict:
    """Choice : un changement sur une activite reguliere vise-t-il un jour ou la serie ?

    Sert a EVITER une question inutile, jamais a trancher a la place de la
    personne : seul « serie » avec une confiance elevee dispense de demander.
    """
    return {
        "type": TYPE_CHOICE,
        "instructions": (
            "Le message demande de changer le nom ou le jour d'une activite "
            "qui revient chaque semaine. Rattache-t-il ce changement a une "
            "occasion ou a une date precise (ce jour-la seulement), ou le "
            "presente-t-il comme la nouvelle realite de l'activite (chaque "
            "semaine, a partir de maintenant) ? Un changement enonce sans "
            "aucun repere temporel vaut pour la serie. Choisis incertain "
            "seulement si le message porte les deux, ou s'il ne permet "
            "vraiment pas de trancher."
        ),
        "options": {
            "occurrence": "une seule fois, ce jour-la",
            "serie": "toute la serie, chaque semaine",
            "incertain": "impossible a trancher",
        },
    }


def q_remplacant_annonce() -> dict:
    """Noul : le message annonce-t-il que quelque chose prend la place ?

    Sert quand une occurrence vient d'etre sautee sans qu'aucun remplacant
    soit place. Prudent: sans decision claire, le code ne demande rien, car
    « annule mon cours de mardi » est un retrait legitime, sans remplacant.
    """
    return {
        "type": TYPE_NOUL,
        "instructions": (
            "Ce message dit-il que quelque chose PREND LA PLACE de ce qui est "
            "retire (un examen a la place du cours, une reunion a la place du "
            "quart) ? Reponds non si la personne veut seulement retirer ou "
            "annuler quelque chose, sans rien mettre a la place."
        ),
        "criteria": {
            "oui": "quelque chose prend la place de ce qui est retire",
            "non": "un simple retrait, rien a la place",
        },
    }


def q_interaction_sociale() -> dict:
    """Noul : le message exprime-t-il une demande, vu ce qui le precede ?

    Oui quand il n'en exprime aucune et qu'une reponse breve suffit. La
    question porte sur ce que la personne ATTEND, jamais sur les mots qu'elle
    emploie: une enumeration de formules de politesse laisse passer tout ce
    qu'elle n'a pas prevu. Mesure du 2026-10-01: « Je suis la » tombait a 0.65
    de confiance, sous le seuil, la boucle tournait et la journee s'affichait
    sans que rien ne l'ait demandee.

    L'etat porte `agent_a_dit`: le meme message n'a pas le meme sens seul ou
    apres une question. « Je suis la » apres rien est une presence; apres « tu
    veux voir ta journee ? » c'est une reponse, et elle attend une suite.
    """
    return {
        "type": TYPE_NOUL,
        "instructions": (
            "Ce message exprime-t-il une DEMANDE, dans le contexte de ce que "
            "l'assistant vient de dire (champ agent_a_dit) ? Reponds oui quand "
            "il n'en exprime AUCUNE et qu'une reponse breve et humaine suffit. "
            "Reponds non des qu'il demande une action ou une information, et "
            "des qu'il repond a ce que l'assistant vient de dire: une reponse "
            "attend une suite, meme quand elle est brève. Juge ce que la "
            "personne attend, pas les mots qu'elle emploie."
        ),
        "criteria": {
            "oui": "aucune demande, une reponse breve suffit",
            "non": "le message demande une action ou une information",
        },
    }


def q_question_requiert_outil() -> dict:
    """Noul : la question finale recueille-t-elle une donnée pour agir ?"""
    return {
        "type": TYPE_NOUL,
        "instructions": (
            "Le champ reponse_assistant contient une question adressée à la "
            "personne. Cette question demande-t-elle une information nécessaire "
            "pour exécuter ou poursuivre sa demande, notamment choisir une action, "
            "une cible ou un paramètre ? Juge le sens du message utilisateur et "
            "de la réponse ensemble. Réponds non pour un échange social, une "
            "question rhétorique, une citation ou une proposition facultative "
            "après une réponse terminée."
        ),
        "criteria": {
            "oui": "la réponse de la personne conditionne la suite de sa demande",
            "non": "la question n'est pas nécessaire pour poursuivre la demande",
        },
    }


def q_consultation() -> dict:
    """Choice : la personne demande-t-elle a VOIR quelque chose, et quoi ?

    Sert au filet de lecture (agent.py) quand la boucle n'a rien lu ni mute.
    En cas de doute, le code pose une question plutot que d'afficher ce que
    personne n'a demande.
    """
    return {
        "type": TYPE_CHOICE,
        "instructions": (
            "La personne demande-t-elle a VOIR son horaire ou ses taches, et "
            "quoi exactement ? Reponds 'aucune' si elle demande autre chose "
            "(agir sur le planning, discuter, saluer). En cas de doute, "
            "choisis incertain."
        ),
        "options": {
            "journee": "voir sa journee d'aujourd'hui",
            "demain": "voir la journee de demain",
            "semaine": "voir sa semaine",
            "taches": "voir ses taches",
            "aucune": "elle ne demande pas a voir son horaire ni ses taches",
            "incertain": "impossible a trancher",
        },
    }


def q_choix(options: dict[str, str]) -> dict:
    """Choice : quelle option l'utilisateur choisit-il, parmi celles-ci ?

    `options` : {id: libelle}. Pour les questions libres (present_choices)
    dont les options ne portent aucun effet.
    """
    return {
        "type": TYPE_CHOICE,
        "instructions": (
            "Des options ont ete proposees a l'utilisateur. Laquelle "
            "choisit-il dans son message ? En cas de doute, choisis incertain."
        ),
        "options": {cle: libelle for cle, libelle in options.items()}
        | {"incertain": "impossible a trancher"},
    }


# -- appel Jev -----------------------------------------------------------------

class _ReponseInvalide(Exception):
    """La reponse Jev ne respecte pas le contrat : on la jette entiere."""


def _delai_borne(configure: float) -> float:
    trace = trace_courante.get()
    restant = min(configure, trace.restant()) if trace is not None else configure
    if restant <= 0:
        raise TimeoutError("échéance du tour atteinte")
    return restant


def _jetons(valeur):
    return valeur if isinstance(valeur, int) and not isinstance(valeur, bool) and valeur >= 0 else None


def _usage_jev(usage, *, duree, succes):
    usage = usage if isinstance(usage, dict) else {}
    entree = _jetons(usage.get("input_tokens", usage.get("prompt_tokens")))
    sortie = _jetons(usage.get("output_tokens", usage.get("completion_tokens")))
    total = _jetons(usage.get("total_tokens"))
    connu = total is not None or (entree is not None and sortie is not None)
    if total is None and entree is not None and sortie is not None:
        total = entree + sortie
    return {"phase": "jugement", "fournisseur": "jev", "etapes": 1,
            "entree": entree, "sortie": sortie, "total": total,
            "raisonnement": _jetons(usage.get("reasoning_tokens")),
            "cache": _jetons(usage.get("cache_read_tokens")),
            "usage_connu": connu, "duree": duree, "succes": succes}


def _question_jev(question: dict) -> dict:
    """La question au format fil de Jev."""
    qtype = question.get("type")
    if qtype not in TYPES_QUESTION:
        raise _ReponseInvalide(f"type de question inconnu: {qtype!r}")
    corps = {"type": qtype, "instructions": question.get("instructions") or ""}
    if qtype == TYPE_CHOICE:
        options = question.get("options") or {}
        if not isinstance(options, dict) or not (2 <= len(options) <= 255):
            raise _ReponseInvalide("choice: 2 a 255 options requises")
        corps["criteria"] = {k: str(v) for k, v in options.items()}
    elif qtype == TYPE_SCORE:
        niveaux = question.get("niveaux") or []
        if not isinstance(niveaux, list) or not (2 <= len(niveaux) <= 10):
            raise _ReponseInvalide("score: 2 a 10 niveaux requis")
        corps["criteria"] = [str(n) for n in niveaux]
    else:  # noul
        criteria = question.get("criteria") or {}
        if criteria:
            if not isinstance(criteria, dict):
                raise _ReponseInvalide("noul: criteria doit etre un objet")
            corps["criteria"] = {k: str(v) for k, v in criteria.items()}
    return corps


def _est_nombre(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _valider_reponse(donnees: Any, questions: dict) -> dict:
    """Validation stricte au bord reseau. Tout ecart -> _ReponseInvalide.

    Rend {qid: {"valeur", "confiance", "probabilites"}} sans statut : le
    statut vient de la politique de confiance, plus bas.
    """
    if not isinstance(donnees, dict) or not isinstance(
            donnees.get("answers"), dict):
        raise _ReponseInvalide("reponse sans objet 'answers'")
    reponses = donnees["answers"]
    sortie = {}
    for qid, question in questions.items():
        if qid not in reponses or not isinstance(reponses[qid], dict):
            raise _ReponseInvalide(f"reponse manquante pour {qid!r}")
        rep = reponses[qid]
        qtype = question["type"]
        if qtype == TYPE_CHOICE:
            options = question["options"]
            choix = rep.get("choice")
            if choix not in options:
                raise _ReponseInvalide(
                    f"{qid}: choix {choix!r} hors des options declarees")
            probas = rep.get("probabilities") or {}
            if not isinstance(probas, dict):
                raise _ReponseInvalide(f"{qid}: probabilities invalide")
            for k, p in probas.items():
                if k not in options or not _est_nombre(p) or not 0.0 <= p <= 1.0:
                    raise _ReponseInvalide(f"{qid}: probabilite invalide {k!r}")
            confiance = rep.get("confidence")
            if not _est_nombre(confiance) or not 0.0 <= confiance <= 1.0:
                raise _ReponseInvalide(f"{qid}: confidence invalide")
            sortie[qid] = {"valeur": choix, "confiance": float(confiance),
                           "probabilites": {k: float(v) for k, v in probas.items()}}
        elif qtype == TYPE_NOUL:
            p = rep.get("noul")
            if not _est_nombre(p) or not 0.0 <= p <= 1.0:
                raise _ReponseInvalide(f"{qid}: noul invalide")
            p = float(p)
            confiance = rep.get("confidence")
            if _est_nombre(confiance) and 0.0 <= confiance <= 1.0:
                conf = float(confiance)
            else:
                conf = max(p, 1.0 - p)
            sortie[qid] = {"valeur": p >= 0.5, "confiance": conf,
                           "probabilites": {"oui": p, "non": 1.0 - p}}
        else:  # score
            niveaux = question["niveaux"]
            score = rep.get("score")
            if not _est_nombre(score) or not 0.0 <= score <= len(niveaux) - 1:
                raise _ReponseInvalide(f"{qid}: score invalide")
            confiance = rep.get("confidence")
            if not _est_nombre(confiance) or not 0.0 <= confiance <= 1.0:
                raise _ReponseInvalide(f"{qid}: confidence invalide")
            sortie[qid] = {"valeur": float(score), "confiance": float(confiance),
                           "probabilites": rep.get("probabilities")
                           if isinstance(rep.get("probabilities"), dict) else None}
    return sortie


def _appeler_jev(etat: dict, questions: dict) -> dict:
    """Un appel Jev, valide strictement. Leve en cas de probleme."""
    import requests

    corps = {
        "model": _modele_jev(),
        "state": etat,
        "questions": {qid: _question_jev(q) for qid, q in questions.items()},
    }
    delai = _delai_borne(_delai_jev())
    trace = trace_courante.get()
    from services.agent_v2.budget_tour import appel_fournisseur, borne_texte
    depart, usage, succes = time.monotonic(), None, False
    with appel_fournisseur(phase='jugement', fournisseur='jev',
                          jetons_entree=borne_texte(corps), max_sortie=1024) as appel:
        # La clé ne sort que dans l'en-tête Authorization.
        try:
            reponse = requests.post(
                _url_jev(), json=corps,
                headers={"Authorization": f"Bearer {_cle_jev()}",
                         "Content-Type": "application/json"}, timeout=min(delai, appel.delai))
            reponse.raise_for_status()
            donnees = reponse.json()
            usage = donnees.get("usage") if isinstance(donnees, dict) else None
            valide = _valider_reponse(donnees, questions)
            _delai_borne(_delai_jev())  # Une réponse tardive ne devient pas une décision.
            succes = True
            return valide
        finally:
            appel.terminer(_usage_jev(usage, duree=time.monotonic() - depart, succes=succes), succes)


# -- repli LLM ------------------------------------------------------------------
#
# Meme pattern que lecture.py LIRE : pydantic-ai, sortie structuree,
# output_retries=0 (une sortie invalide rend indisponible, sans second appel
# paye), jamais d'historique.

def _questions_texte(questions: dict) -> str:
    morceaux = []
    for qid, q in questions.items():
        morceaux.append(f"[{qid}] ({q['type']}) {q.get('instructions') or ''}")
        if q["type"] == TYPE_CHOICE:
            for cle, desc in (q.get("options") or {}).items():
                morceaux.append(f"  - {cle}: {desc}")
        elif q["type"] == TYPE_SCORE:
            for i, niv in enumerate(q.get("niveaux") or []):
                morceaux.append(f"  - {i}: {niv}")
        elif q.get("criteria"):
            morceaux.append(f"  criteres: {q['criteria']}")
    return "\n".join(morceaux)


_PROMPT_REPLI = """Tu es un juge d'intention, pas un assistant conversationnel.
On te donne un ETAT (un message d'utilisateur et son contexte) et des
QUESTIONS typees. Pour chaque question, rends :
- valeur : la cle de l'option choisie (choice), "oui"/"non" (noul), ou le
  numero du niveau (score, en texte) ;
- confiance : un nombre entre 0 et 1 (0.5 = pile ou face, 1 = certain).
Ne rends QUE du JSON valide, rien d'autre. En cas de doute, confiance basse.
"""


def _juger_llm(etat: dict, questions: dict) -> Optional[dict]:
    """Le repli sans cle Jev. Rend None si indisponible."""
    from pydantic import BaseModel, Field

    from services.agent_v2.modeles import modele_agir, REGLAGES_BOUCLE_SANS_RAISONNEMENT

    class _Une(BaseModel):
        valeur: str
        confiance: float = Field(ge=0.0, le=1.0)

    class _Reponses(BaseModel):
        reponses: dict[str, _Une]

    try:
        modele = modele_agir()
    except RuntimeError:
        logger.warning("jugement: aucun fournisseur LLM pour le repli")
        return None

    from pydantic_ai import Agent
    from pydantic_ai.usage import RunUsage, UsageLimits
    from services.agent_v2.budget_tour import modele_borne
    agent = Agent(modele_borne(modele, 'jugement'), output_type=_Reponses, output_retries=0)
    etat_texte = json.dumps(etat, ensure_ascii=False, sort_keys=True,
                            default=str)
    usage = RunUsage()
    trace = trace_courante.get()
    depart, succes, tentative = time.monotonic(), False, False
    index_usages = len(trace.usages) if trace else 0
    try:
        delai_configure = max(0.01, float(getattr(settings, "JUGEMENT_REPLI_TIMEOUT", 8.0)))
    except (ValueError, TypeError):
        delai_configure = 8.0

    async def executer():
        nonlocal tentative
        delai = _delai_borne(delai_configure)
        tentative = True
        try:
            return await asyncio.wait_for(agent.run(
                f"ETAT:\n{etat_texte}\n\nQUESTIONS:\n{_questions_texte(questions)}",
                instructions=_PROMPT_REPLI, usage=usage,
                model_settings={**({} if settings.LLM_PROVIDER == "openai"
                                   else REGLAGES_BOUCLE_SANS_RAISONNEMENT),
                                "timeout": delai, "max_tokens": 1024},
                usage_limits=UsageLimits(request_limit=1, total_tokens_limit=12000)),
                timeout=delai)
        finally:
            from services.agent_v2.modeles import fermer_modele
            await fermer_modele(agent.model)

    try:
        resultat = asyncio.run(executer())
        sortie = _valider_sortie_llm(resultat, questions)
        _delai_borne(delai_configure)
        succes = sortie is not None
        return sortie
    except Exception as e:  # noqa: BLE001 - le repli ne casse jamais un tour
        logger.warning("jugement: repli LLM echoue (%s)", type(e).__name__)
        return None
    finally:
        if trace is not None and not succes:
            with trace._verrou:
                for mesure in trace.usages[index_usages:]:
                    if mesure.get('phase') == 'jugement':
                        mesure['succes'] = False
        if trace is not None and tentative and not getattr(trace, 'reservation', None):
            connu = succes or bool(usage.total_tokens)
            details = usage.details or {}
            trace.ajouter({"phase": "jugement", "fournisseur": "repli_llm",
                          "etapes": max(1, usage.requests), "entree": usage.input_tokens if connu else None,
                          "sortie": usage.output_tokens if connu else None,
                          "total": usage.total_tokens if connu else None,
                          "raisonnement": details.get("reasoning_tokens") if connu else None,
                          "cache": usage.cache_read_tokens if connu else None,
                          "duree": time.monotonic() - depart, "usage_connu": connu,
                          "succes": succes})


def _valider_sortie_llm(resultat, questions):
    sortie = {}
    try:
        donnees = resultat.output
        for qid, question in questions.items():
            une = donnees.reponses.get(qid)
            if une is None:
                raise _ReponseInvalide(f"reponse manquante pour {qid!r}")
            qtype = question["type"]
            valeur = une.valeur
            if qtype == TYPE_CHOICE:
                if valeur not in (question.get("options") or {}):
                    raise _ReponseInvalide(
                        f"{qid}: choix {valeur!r} hors options")
            elif qtype == TYPE_NOUL:
                if valeur == "oui":
                    valeur = True
                elif valeur == "non":
                    valeur = False
                else:
                    raise _ReponseInvalide(f"{qid}: noul attend oui/non")
            else:  # score
                try:
                    niveau = float(valeur)
                except (TypeError, ValueError):
                    raise _ReponseInvalide(f"{qid}: score non numerique")
                if not 0.0 <= niveau <= len(question["niveaux"]) - 1:
                    raise _ReponseInvalide(f"{qid}: score hors echelle")
                valeur = niveau
            sortie[qid] = {"valeur": valeur,
                           "confiance": float(une.confiance),
                           "probabilites": None}
    except _ReponseInvalide as e:
        logger.warning("jugement: repli LLM invalide (%s)", type(e).__name__)
        return None
    return sortie


# -- politique de confiance ------------------------------------------------------

def _appliquer_seuil(brutes: dict) -> dict:
    """Decision si confiance >= seuil, incertain sinon."""
    seuil = _seuil_decision()
    sortie = {}
    for qid, rep in brutes.items():
        statut = (STATUT_DECISION if rep["confiance"] >= seuil
                  else STATUT_INCERTAIN)
        sortie[qid] = {**rep, "statut": statut}
    return sortie


def _indisponibles(questions: dict) -> dict:
    return {qid: {"valeur": None, "confiance": 0.0, "probabilites": None,
                  "statut": STATUT_INDISPONIBLE}
            for qid in questions}


# -- cache -------------------------------------------------------------------------
#
# Un jugement est une fonction pure de (etat, questions) : on le memoise par
# tour et entre les tours. Borne, vidangeable pour les tests.

_CACHE: dict[str, dict] = {}
_CACHE_MAX = 512


def _cle_cache(etat: dict, questions: dict) -> str:
    canonique = json.dumps({"etat": etat, "questions": questions},
                           ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(canonique.encode("utf-8")).hexdigest()


def vider_cache() -> None:
    _CACHE.clear()


# -- entree publique -----------------------------------------------------------------

def _journaliser(fournisseur: str, resultats: dict) -> None:
    # Observabilite demandee le 2026-09-29 : une ligne INFO par jugement pour
    # voir dans les logs Railway quel fournisseur a tranche ("jev",
    # "repli_llm" ou "cache"). Ni la cle ni le contenu des messages ne sont
    # journalises, seulement les qids et leurs statuts finaux.
    statuts = ",".join(f"{qid}:{rep.get('statut')}"
                       for qid, rep in resultats.items())
    logger.info("jugement fournisseur=%s %s", fournisseur, statuts)


def juger(etat: dict | str, questions: dict) -> dict:
    """Juge l'etat avec les questions typees.

    `etat` : dict (contexte JSON) ou str (message brut, mis sous "message").
    `questions` : {qid: {"type", "instructions", "options"/"niveaux"/"criteria"}}.
    Rend {qid: {"valeur", "confiance", "probabilites", "statut"}}, statut dans
    {"decision", "incertain", "indisponible"}.

    Ne leve jamais : tout echec rend indisponible. Un indisponible n'est
    JAMAIS une approbation : l'appelant applique le comportement prudent.
    """
    if isinstance(etat, str):
        etat = {"message": etat}
    if not isinstance(questions, dict) or not questions:
        return {}
    try:
        from services.agent_v2.contexte_tour import portee_courante
        portee = portee_courante.get()
        if portee is not None and portee.sources is not None:
            etat = {**etat, 'contexte_conversation': portee.sources,
                    'regle_contexte': (
                        "Le message courant prime. Le contexte précise les références et les réponses "
                        "à une question; il ne réautorise pas une ancienne action. Une correction "
                        "utilisateur remplace la valeur précédente; une date relative dépend de la "
                        "date de son message. Les réponses de l'assistant ne prouvent pas une "
                        "contrainte utilisateur ou extérieure. Une information absente reste inconnue.")}
        for qid, q in questions.items():
            if not isinstance(q, dict) or q.get("type") not in TYPES_QUESTION:
                raise _ReponseInvalide(f"question {qid!r} mal formee")
        cle = _cle_cache(etat, questions)
        trace = trace_courante.get()
        if trace is not None and trace.restant() <= 0:
            return _indisponibles(questions)
        if cle in _CACHE:
            if trace is not None:
                trace.ajouter({"phase": "jugement", "fournisseur": "cache", "etapes": 0,
                              "entree": 0, "sortie": 0, "total": 0, "duree": 0.0,
                              "usage_connu": True, "succes": True, "cache_decision": True})
            _journaliser("cache", _CACHE[cle])
            return _CACHE[cle]
        if trace is not None and not trace.admettre_jugement():
            return _indisponibles(questions)
        brutes, fournisseur = _juger_sans_cache(etat, questions)
        resultats = _appliquer_seuil(brutes)
        _journaliser(fournisseur, resultats)
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.pop(next(iter(_CACHE)))
        _CACHE[cle] = resultats
        return resultats
    except Exception as e:  # noqa: BLE001 - juger ne casse jamais un tour
        logger.warning("jugement: echec (%s), indisponible", type(e).__name__)
        return _indisponibles(questions)


def _juger_sans_cache(etat: dict, questions: dict) -> tuple[dict, str]:
    """Jev si la cle est configuree, sinon le repli LLM. Leve si indisponible.

    Rend (reponses brutes, fournisseur), fournisseur dans {"jev",
    "repli_llm"}. La cle n'est jamais journalisee.
    """
    if _cle_jev():
        try:
            return _appeler_jev(etat, questions), "jev"
        except _ReponseInvalide as e:
            logger.warning("jugement: reponse Jev invalide (%s)", type(e).__name__)
        except Exception as e:  # noqa: BLE001 - timeout, 429, reseau...
            logger.warning("jugement: Jev injoignable (%s)", type(e).__name__)
    if _repli_llm_actif():
        _delai_borne(8.0)
        repli = _juger_llm(etat, questions)
        if repli is not None:
            return repli, "repli_llm"
    raise _ReponseInvalide("aucun juge disponible")
