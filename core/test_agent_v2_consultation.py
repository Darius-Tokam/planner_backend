"""La consultation aboutit toujours a une liste ou a une vraie question.

Defaut A, mesure en production le 2026-09-29 sur des comptes jetables: sur
« Mon planning d'aujourd'hui stp » en PREMIER message, 2 tours sur 3 rendaient
« Je n'ai pas compris. Tu veux ajouter, deplacer ou voir quelque chose ? ».
Chaine reproduite localement: la boucle n'appelait aucun outil (le prompt lui
interdisait de relire le jour courant), ecrivait le planning en prose en
l'annoncant par « Voici ... », la regle (e) de composer retirait cette phrase
faute de liste affichee, et le code servait son repli.

La suite d'evals FR ne pouvait pas voir ce defaut: ses tests appellent
eux-memes get_today_schedule. Ici la boucle est SIMULEE et n'appelle AUCUN
outil, comme en prod. Aucun appel reseau: le juge est scripte.

TransactionTestCase, comme les scenarios FR: le filet execute la lecture par
un asyncio.run, et une transaction de test non committee verrouille SQLite des
qu'un autre contexte lit la table.
"""
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone

from core.models import RecurringBlock
from core.test_agent_v2_jugement import juger_script
from services.agent_v2.redaction import ReponseDire

PROSE_QUI_ANNONCE = ("Voici ton planning d'aujourd'hui : Conception "
                     "d'applications de 8 h à 11 h, puis L'entreprise et ses "
                     "systèmes de 13 h à 16 h.")


def _boucle_muette(reponse):
    """Une boucle qui repond sans appeler le moindre outil (le cas de prod)."""
    def _boucle(self_agent, user, message, registre):
        return reponse
    return _boucle


SALUT = "Salut !"


def _boucle_qui_lit(reponse):
    """Une boucle qui lit vraiment (au registre) puis repond: le cas de
    prod ou le modele appelle get_today_schedule sans qu'on le lui demande."""
    def _boucle(self_agent, user, message, registre):
        from services.agent.tools.base import ToolResult
        registre.ajouter(
            "get_today_schedule", {},
            ToolResult(success=True, message="ok", data={
                "blocks": [{"title": "Conception d'applications",
                            "start_time": "08:00", "end_time": "11:00",
                            "block_type": "course"}]}))
        return reponse
    return _boucle


class ConsultationTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='consultation', password='x')
        aujourdhui = timezone.localdate().weekday()
        RecurringBlock.objects.create(
            user=self.user, title="Conception d’applications", block_type='course',
            day_of_week=aujourdhui, start_time='08:00', end_time='11:00')
        RecurringBlock.objects.create(
            user=self.user, title="L’entreprise et ses systèmes", block_type='course',
            day_of_week=aujourdhui, start_time='13:00', end_time='16:00')
        from services.agent_v2 import PlannerAgentV2
        self.Agent = PlannerAgentV2

    def _tour(self, message, juge):
        with patch('services.agent_v2.jugement.juger', juge), \
                patch.object(self.Agent, '_boucle',
                             _boucle_muette(ReponseDire(ouverture=PROSE_QUI_ANNONCE))):
            return self.Agent().process_message(self.user, message)

    def test_le_code_lit_la_journee_quand_la_boucle_ne_l_a_pas_fait(self):
        message = "Mon planning d'aujourd'hui stp"
        res = self._tour(message, juger_script(
            {message: {"consultation": ("journee", 0.95)},
             # Le tour passe par les autres jugements du chemin normal; les
             # laisser indisponibles est le comportement prudent attendu.
             }))
        self.assertIn('Conception', res['response'])
        self.assertIn("L’entreprise", res['response'])
        self.assertNotIn("Je n'ai pas compris", res['response'])
        # La prose du modele ne raconte pas la liste que le code affiche.
        self.assertNotIn("Voici ton planning", res['response'])

    def test_sans_decision_du_juge_on_demande_quoi_voir(self):
        """Juge indisponible: pas de liste devinee, mais pas « je n'ai pas
        compris » non plus, puisque la boucle annoncait bien une liste."""
        res = self._tour("Mon planning d'aujourd'hui stp", juger_script({}))
        self.assertIn('ta journée', res['response'])
        self.assertNotIn("Je n'ai pas compris", res['response'])
        self.assertEqual([p['label'] for p in res['quick_replies']],
                         ['Ma journée', 'Ma semaine', 'Mes tâches'])

    def test_le_juge_qui_dit_aucune_ne_declenche_aucune_lecture(self):
        """« aucune »: la personne ne demandait pas a voir son horaire. Le
        code n'affiche rien qu'elle n'a pas demande."""
        message = "Merci beaucoup"
        res = self._tour(message, juger_script(
            {message: {"consultation": ("aucune", 0.95)}}))
        self.assertNotIn('Conception', res['response'])

    def test_une_confiance_faible_ne_declenche_aucune_lecture(self):
        message = "Mon planning d'aujourd'hui stp"
        res = self._tour(message, juger_script(
            {message: {"consultation": ("journee", 0.7)}}))
        self.assertNotIn('Conception', res['response'])


class SalutationSansLectureTests(TransactionTestCase):
    """Rien ne s'affiche sans demande, et la regle n'enumere aucun mot.

    Deux tentatives ratees avant celle-ci, toutes deux par enumeration: des
    exemples entre guillemets (« hey », « salut »), puis une liste de formules
    (salutation, remerciement, acquiescement). « Je suis la » n'entrait dans
    aucune, et la journee s'affichait. Une liste de mots ne converge jamais:
    la regle pose le PRINCIPE, et le juge porte sur ce que la personne attend.
    """

    def test_la_description_n_appelle_la_lecture_que_sur_une_demande(self):
        from services.agent_v2 import outils as outils_v2
        d = outils_v2.DESCRIPTIONS_V2['get_today_schedule']
        self.assertIn('QUE si la personne DEMANDE a voir', d)
        self.assertIn('quels que soient ses mots', d)

    def test_le_prompt_dit_rien_sans_demande(self):
        from services.agent_v2.prompts import REGLES_AGIR
        self.assertIn("Rien ne s'affiche sans demande", REGLES_AGIR)
        self.assertIn('aucune lecture', REGLES_AGIR.lower())
        self.assertIn('quels que soient ses mots', REGLES_AGIR)

    def test_le_prompt_dit_mois_sans_annee_prochaine_occurrence(self):
        # 2026-10-14: « fin mai » dit en octobre ne doit pas devenir
        # mai de l'annee en cours (passe), mais le prochain mai.
        from services.agent_v2.prompts import REGLES_AGIR
        self.assertIn('MOIS SANS ANNEE', REGLES_AGIR)
        self.assertIn('PROCHAINE occurrence', REGLES_AGIR)
        self.assertIn('jamais une date passee', REGLES_AGIR)

    def test_language_instruction_shared_across_chat_paths(self):
        from types import SimpleNamespace
        from services.agent.context_builder import build_context
        from services.agent.system_prompt import build_system_prompt
        from services.agent_v2.prompts import prompt_agir, prompt_planification
        from services.chat_language import CHAT_LANGUAGE
        user = User.objects.create_user(username="langue-test")
        decision = SimpleNamespace(objectif="Show tasks", consultation=True, autoriser_modifications=False)
        for prompt in (prompt_agir(user), prompt_planification(user, decision),
                       build_system_prompt(user, build_context(user))):
            self.assertEqual(prompt.count(CHAT_LANGUAGE), 1)

    def test_aucune_regle_n_enumere_des_formules_de_politesse(self):
        """La garde contre la faute commise deux fois."""
        from services.agent_v2 import jugement, outils as outils_v2
        from services.agent_v2.prompts import PROSE_BOUCLE, REGLES_AGIR
        textes = {
            'description': outils_v2.DESCRIPTIONS_V2['get_today_schedule'],
            'regles': REGLES_AGIR,
            'prose': PROSE_BOUCLE,
            'juge': jugement.q_interaction_sociale()['instructions'],
        }
        for ou, texte in textes.items():
            with self.subTest(ou=ou):
                plat = texte.lower()
                # Une enumeration se reconnait a ses exemples accoles.
                self.assertNotIn('saluer, remercier', plat)
                self.assertNotIn('salutation, un remerciement', plat)
                self.assertNotIn('« hey »', plat)
                self.assertNotIn('« salut »', plat)


class VoieRapideSocialeTests(TransactionTestCase):
    """La voie rapide repond a une salutation SANS la boucle.

    Question de Darius le 2026-09-30: « pourquoi il reflechit encore sur
    hey ? ». Mesure directe du juge en production: valeur=True, confiance 0.94
    a 0.96 sur « Hey », « Salut », « Merci ». Le juge disait oui, mais le code
    comparait a la CHAINE « oui » alors qu'une reponse noul est un BOOLEEN
    (jugement.py l.507): la voie etait morte, et chaque salutation payait un
    tour complet de la boucle.

    Les tests ne pouvaient pas le voir: le faux juge rendait la chaine
    scriptee. Il respecte desormais le contrat du vrai.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='voie-rapide', password='x')
        aujourdhui = timezone.localdate().weekday()
        RecurringBlock.objects.create(
            user=self.user, title="Conception d’applications", block_type='course',
            day_of_week=aujourdhui, start_time='08:00', end_time='11:00')
        from services.agent_v2 import PlannerAgentV2
        self.Agent = PlannerAgentV2

    def test_une_salutation_prend_la_voie_rapide(self):
        """La boucle ne tourne pas: on la remplace par une bombe."""
        def _boucle_interdite(self_agent, user, message, registre):
            raise AssertionError('la boucle a tourne sur une salutation')

        with patch('services.agent_v2.jugement.juger',
                   juger_script({'Hey': {'sociale': ('oui', 0.94)}})), \
                patch.object(self.Agent, '_boucle', _boucle_interdite), \
                patch.object(self.Agent, '_reponse_rapide',
                             lambda s, u, m: 'Salut !'):
            res = self.Agent().process_message(self.user, 'Hey')
        self.assertEqual(res['response'], 'Salut !')
        self.assertNotIn('Conception', res['response'])

    def test_une_vraie_demande_ne_prend_pas_la_voie_rapide(self):
        message = "Montre-moi ma journée"
        with patch('services.agent_v2.jugement.juger',
                   juger_script({message: {'sociale': ('non', 0.94)}})), \
                patch.object(self.Agent, '_boucle',
                             _boucle_muette(ReponseDire(ouverture='Voilà.'))):
            res = self.Agent().process_message(self.user, message)
        self.assertTrue(res['response'])

    def test_le_faux_juge_rend_un_booleen_comme_le_vrai(self):
        """Le piege qui a laisse passer le bug: un double trop permissif."""
        from services.agent_v2 import jugement as j
        faux = juger_script({'Hey': {'sociale': ('oui', 0.94)}})
        rep = faux('Hey', {'sociale': j.q_interaction_sociale()})['sociale']
        self.assertIs(rep['valeur'], True)
        choix = juger_script({'m': {'portee': ('serie', 0.95)}})
        rep2 = choix('m', {'portee': j.q_portee_changement()})['portee']
        self.assertEqual(rep2['valeur'], 'serie')


class PlanningDuJourEffectifTests(TransactionTestCase):
    """Le PLANNING AUJOURD'HUI du prompt dit la verite.

    Mesure le 2026-10-01 sur le compte de Darius: il avait saute l'occurrence
    de « Conception d'applications » du jour, et le prompt l'affichait quand
    meme. Or le prompt affirme juste au-dessus que ce bloc EST l'etat effectif:
    le modele raisonnait donc sur un creneau occupe qui etait libre.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='effectif', password='x')
        self.jour = timezone.localdate()
        self.cours = RecurringBlock.objects.create(
            user=self.user, title='Conception', block_type='course',
            day_of_week=self.jour.weekday(), start_time='08:00', end_time='11:00')
        RecurringBlock.objects.create(
            user=self.user, title='Entreprise', block_type='course',
            day_of_week=self.jour.weekday(), start_time='13:00', end_time='16:00')

    def _lignes(self):
        from services.agent.context_builder import build_context
        return build_context(self.user)['today']['blocks']

    def test_une_occurrence_sautee_sort_du_planning_du_jour(self):
        from core.models import RecurringBlockException
        self.assertTrue(any('Conception' in l for l in self._lignes()))
        RecurringBlockException.objects.create(
            user=self.user, recurring_block=self.cours, date=self.jour)
        lignes = self._lignes()
        self.assertFalse(any('Conception' in l for l in lignes))
        # Le reste de la journee ne bouge pas.
        self.assertTrue(any('Entreprise' in l for l in lignes))

    def test_une_occurrence_sautee_un_autre_jour_ne_change_rien(self):
        from datetime import timedelta

        from core.models import RecurringBlockException
        RecurringBlockException.objects.create(
            user=self.user, recurring_block=self.cours,
            date=self.jour + timedelta(days=7))
        self.assertTrue(any('Conception' in l for l in self._lignes()))

    def test_le_planning_du_jour_n_est_plus_dans_le_prompt(self):
        """Sorti le 2026-10-01: le modele lit la journee, il ne la recoit plus.

        Le filtrage des occurrences annulees reste teste ci-dessus: d'autres
        lecteurs du contexte (agent v1) s'en servent encore.
        """
        from services.agent_v2.prompts import prompt_agir
        prompt = prompt_agir(self.user)
        self.assertNotIn("PLANNING AUJOURD'HUI", prompt)
        # Aucune ligne d'horaire du jour: le format du contexte etait
        # «   08:00-11:00 Titre (Cours) », celui de la semaine type est
        # « - Titre: jeu 08:00-11:00 ». Seul le second doit rester.
        self.assertNotIn('08:00-11:00 Conception', prompt)
        self.assertIn('SEMAINE TYPE', prompt)
        jour = ('lun', 'mar', 'mer', 'jeu', 'ven', 'sam', 'dim')[timezone.localdate().weekday()]
        self.assertIn(f'- Conception: {jour} 08:00-11:00', prompt)


class ContexteDuJugeTests(TransactionTestCase):
    """Le juge decide sur le message ET ce qui le precede.

    Darius, le 2026-10-01: « le probleme n'est pas que "je suis la" ne
    declenche plus rien, mais que "je suis la" ne declenche plus rien SANS
    CONTEXTE. Il peut poser une question, puis apres on dit "je suis la", et
    la ca doit declencher. »

    `juger(etat, questions)` accepte un dict de contexte depuis le debut, mais
    tous les appels lui passaient la chaine du message. Mesure en production
    apres correction: « Je suis la » seul est juge social; apres « Tu veux voir
    ta journee ? » il ne l'est plus.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='contexte', password='x')
        from services.agent_v2 import PlannerAgentV2
        self.Agent = PlannerAgentV2

    def test_le_juge_recoit_ce_que_l_agent_vient_de_dire(self):
        from core.models import ConversationMessage
        ConversationMessage.objects.create(
            user=self.user, role='assistant', content='Tu veux voir ta journée ?')
        vus = {}

        def _faux(etat, questions):
            vus['etat'] = etat
            return {q: {'valeur': None, 'confiance': 0.0, 'probabilites': None,
                        'statut': 'indisponible'} for q in questions}

        with patch('services.agent_v2.jugement.juger', _faux):
            self.Agent()._voie_rapide_sociale(self.user, 'Je suis la', None)
        self.assertIsInstance(vus.get('etat'), dict)
        self.assertEqual(vus['etat']['message'], 'Je suis la')
        self.assertIn('Tu veux voir ta journée ?', vus['etat']['agent_a_dit'])

    def test_sans_historique_le_contexte_est_vide_et_ne_casse_rien(self):
        vus = {}

        def _faux(etat, questions):
            vus['etat'] = etat
            return {q: {'valeur': None, 'confiance': 0.0, 'probabilites': None,
                        'statut': 'indisponible'} for q in questions}

        with patch('services.agent_v2.jugement.juger', _faux):
            rapide = self.Agent()._voie_rapide_sociale(self.user, 'Bonjour', None)
        self.assertFalse(rapide)  # juge indisponible: comportement prudent
        self.assertEqual(vus['etat']['agent_a_dit'], '')

    def test_le_contexte_est_borne(self):
        """Le juge a besoin du sens, pas de la liste affichee."""
        from core.models import ConversationMessage
        ConversationMessage.objects.create(
            user=self.user, role='assistant', content='x' * 2000)
        self.assertEqual(len(self.Agent()._dernier_mot_de_l_agent(self.user)), 400)

    def test_la_question_du_juge_nomme_le_champ_de_contexte(self):
        from services.agent_v2 import jugement as j
        instructions = j.q_interaction_sociale()['instructions']
        self.assertIn('agent_a_dit', instructions)
        self.assertIn('repond a ce que l\'assistant vient de dire', instructions)


class LectureSansDemandeTests(TransactionTestCase):
    """LIRE n'est pas MONTRER.

    Une lecture reussie pour raisonner (le modele a lu sans que personne ne
    demande a voir) ne s'affiche pas; seule une lecture qui repond a une
    demande est rendue. Le signal n'est PAS la question sociale: mesuree le
    2026-10-01, elle ne separe rien (« Ma journee » sociale 0,60 contre
    « Je suis la » sociale 0,63, chevauchement complet). C'est la question
    consultation, qui demande ce que la personne veut VOIR: « aucune » a
    >= 0,9 masque, l'incertitude ne masque jamais (une demande sans reponse
    est pire qu'un affichage non demande).
    """

    def setUp(self):
        self.user = User.objects.create_user(username='sansdemande', password='x')
        from services.agent_v2 import PlannerAgentV2
        self.Agent = PlannerAgentV2

    def _tour_qui_lit(self, message, juge):
        with patch('services.agent_v2.jugement.juger', juge), \
                patch.object(self.Agent, '_boucle',
                             _boucle_qui_lit(ReponseDire(ouverture=SALUT))):
            return self.Agent().process_message(self.user, message)

    def _metadonnees(self):
        from core.models import ConversationMessage
        return ConversationMessage.objects.filter(
            user=self.user, role='assistant').latest('pk').metadata

    def test_lecture_masquee_quand_rien_n_est_demande(self):
        message = "Je suis la"
        with self.assertLogs("services.agent_v2.agent", level="INFO") as logs:
            res = self._tour_qui_lit(message, juger_script(
                {message: {"sociale": ("oui", 0.63),
                           "consultation": ("aucune", 0.93)}}))
        self.assertNotIn("Conception", res["response"])
        self.assertIn("Salut", res["response"])
        self.assertTrue(any("masques=1" in ligne for ligne in logs.output),
                        logs.output)
        # Un masquage voulu n'est pas le defaut « lu sans rien montrer ».
        self.assertFalse(any("read_without_list=1" in ligne
                             for ligne in logs.output))
        self.assertTrue(self._metadonnees()["lecture_masquee"])

    def test_pas_de_masquage_quand_le_juge_doute(self):
        """Le cas qui tuait le seuil social: « Ma journee » (sociale 0,60)
        est une vraie demande. La consultation dit « incertain » a 0,54:
        pas de masquage, la journee s'affiche."""
        message = "Ma journee"
        res = self._tour_qui_lit(message, juger_script(
            {message: {"sociale": ("non", 0.60),
                       "consultation": ("incertain", 0.54)}}))
        self.assertIn("Conception", res["response"])

    def test_demande_reelle_affichee(self):
        message = "Mes taches"
        res = self._tour_qui_lit(message, juger_script(
            {message: {"consultation": ("taches", 0.98)}}))
        self.assertIn("Conception", res["response"])

    def test_pas_de_masquage_sans_verdict_pre_boucle(self):
        """Message long: les gardes sautent le pre-jugement, et un message
        long est presque toujours une demande. Sans verdict, pas de
        masquage (et aucun appel frais n'est paye au rendu)."""
        message = ("je voulais juste te dire que je suis bien arrive "
                   "a la maison ce soir")
        self.assertGreater(len(message.split()), 8)
        res = self._tour_qui_lit(message, juger_script(
            {message: {"consultation": ("aucune", 0.95)}}))
        self.assertIn("Conception", res["response"])

    def test_le_juge_n_est_pas_reinterroge_au_rendu(self):
        """Les deux questions partent en UN appel pre-boucle; le rendu
        reutilise le verdict plombe, sans appel frais."""
        message = "Je suis la"
        appels = []
        juge = juger_script(
            {message: {"sociale": ("oui", 0.63),
                       "consultation": ("aucune", 0.93)}})

        def compteur(etat, questions):
            appels.append(set(questions))
            return juge(etat, questions)

        res = self._tour_qui_lit(message, compteur)
        self.assertEqual(appels, [{"sociale", "consultation"}])
        self.assertNotIn("Conception", res["response"])


class GardeLectureSansDemandeTests(SimpleTestCase):
    """Le garde de rendu, isole: qui est masque, qui ne l'est jamais."""

    def _registre(self, *outils):
        from services.agent_v2.registre import Registre
        from services.agent.tools.base import ToolResult
        registre = Registre()
        for outil in outils:
            registre.ajouter(outil, {},
                             ToolResult(success=True, message="ok", data={}))
        return registre

    def _garde(self, registre, verdict):
        from services.agent_v2 import PlannerAgentV2
        agent = PlannerAgentV2()
        agent._verdict_consultation = verdict
        return agent._lecture_sans_demande(registre)

    def test_masque_sur_aucune_a_09(self):
        self.assertTrue(self._garde(
            self._registre("get_today_schedule"),
            {"valeur": "aucune", "confiance": 0.93, "statut": "decision"}))

    def test_pas_de_masquage_sur_doute(self):
        self.assertFalse(self._garde(
            self._registre("get_today_schedule"),
            {"valeur": "incertain", "confiance": 0.54, "statut": "incertain"}))

    def test_pas_de_masquage_sous_le_seuil(self):
        self.assertFalse(self._garde(
            self._registre("get_today_schedule"),
            {"valeur": "aucune", "confiance": 0.85, "statut": "decision"}))

    def test_mutation_jamais_masquee(self):
        """Une ecriture reussie garde toujours son recu, meme si le juge
        dit qu'on ne demandait rien a voir."""
        self.assertFalse(self._garde(
            self._registre("get_today_schedule", "create_block"),
            {"valeur": "aucune", "confiance": 0.95, "statut": "decision"}))

    def test_sans_verdict_pas_de_masquage(self):
        self.assertFalse(self._garde(
            self._registre("get_today_schedule"), {}))

    def test_sans_lecture_pas_de_masquage(self):
        self.assertFalse(self._garde(
            self._registre(),
            {"valeur": "aucune", "confiance": 0.95, "statut": "decision"}))
