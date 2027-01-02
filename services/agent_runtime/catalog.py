"""Runtime-only extensions keep the legacy tool catalogue unchanged."""
from services.agent.tools import TOOL_MAP as LEGACY_TOOLS
from . import import_document, mail_sources, places, trip, weather, web_search
from services.agent.tools.mail import NAMES as MAIL_NAMES

TOOL_MAP = {**LEGACY_TOOLS, 'import_document': import_document, mail_sources.NAME: mail_sources,
            trip.NAME: trip, places.NAME: places, weather.NAME: weather, web_search.NAME: web_search}
MAIL_TOOLS = frozenset((*MAIL_NAMES, mail_sources.NAME))

# Adapt legacy contracts once for both discovery and direct calls.
EXCLUDED = {'present_form', 'present_choices', 'poser_question'}
DESCRIPTIONS = {
    'delete_task': ('Prépare la suppression définitive d’une tâche identifiée par list_tasks, avec ses créneaux. '
        'Appelle cet outil directement pour afficher la confirmation sécurisée. '
        'le serveur attend la décision humaine avant toute suppression. Pour cocher, utilise complete_task.'),
    'clear_all_blocks': ('Prépare l’archivage de tous les blocs récurrents si demandé explicitement. '
        'Appelle cet outil pour afficher la confirmation. le serveur attend la décision avant d’archiver.'),
    'create_block': ('Crée des créneaux hebdomadaires uniquement quand la répétition est demandée. '
        'Un jour ou une date unique utilise schedule_task_at. Nécessite titre, jours, début et fin. '
        'Ne déduis jamais la répétition du type d’activité. Une fin avant le début traverse minuit. '
        'Avec des heures explicites, appelle cet outil directement : il valide avant écriture et retourne les conflits.'),
    'ask_question_custom': ('Suspend l’action pour obtenir une information indispensable, résoudre une ambiguïté ou choisir une solution après un conflit. '
        'Reprends toutes les valeurs déjà connues, même un titre générique. '
        'Un horaire explicite en conflit exige un nouveau choix, jamais un déplacement silencieux. '
        'Aucune question facultative ni reconfirmation d’une valeur explicite encore valide. '
        'text: libre. choice: 2 à 4 choix exhaustifs. Pour un formulaire destiné à un outil, indique target_tool et utilise comme id les vrais '
        'paramètres manquants du schéma, ou time_range pour start_time et end_time. Jamais de clé interne. '
        'Pour un choix général, omets target_tool. Utilise form avec checkbox pour plusieurs réponses '
        '(2 à 12 options), radio avec allow_other pour un choix ouvert. Une réponse '
        'reprend exactement cet appel. Les confirmations sont créées par l’outil métier.'),
    'send_notification': ('Prépare un envoi immédiat à tes appareils abonnés. Le serveur affiche le contenu '
                          'à confirmer. En l’absence d’appareil, il propose l’activation sans envoi différé.'),
}


def description_for(name):
    description = DESCRIPTIONS.get(name, TOOL_MAP[name].DESCRIPTION)
    for legacy in EXCLUDED:
        description = description.replace(legacy, 'ask_question_custom')
    return description
