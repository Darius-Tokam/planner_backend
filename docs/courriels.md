# Courriels dans Planner

Ce pilote utilise Django, une file en base et les outils de planification communs aux agents V2 et V3. Une connexion nécessite un compte Planner identifié, un accord pour l’IA et une sélection de dossiers. Le chat ne reçoit ni jeton OAuth ni corps de message. Le modèle d’extraction reçoit le texte de la sélection et les pièces autorisées. Il ne dispose d’aucun outil d’écriture.

## Recherche dans le chat V3

- `list_mail_connections` distingue le statut global, le nombre de boîtes et les autorisations par boîte. Vérifier `state` et `readable` séparément. Une boîte en cours de configuration ne reçoit aucune lecture de source.
- `search_mail` interroge les engagements extraits. `period=upcoming` garde les propositions en attente et les ajouts encore à venir à l’heure de Toronto. Une date sans heure reste visible toute la journée. Les bornes inclusives, le fournisseur, le statut et le type s’appliquent avant la pagination par huit. `query` reste un fragment littéral. `list_mail_proposals` sélectionne les décisions en attente dont le report est terminé.
- `search_mail_sources` recherche une information précise dans Gmail, y compris les avis sans engagement. Le modèle propose une question et de un à quatre indices littéraux. Le connecteur filtre par dossier et ancienneté et croise au plus cinquante références par boîte avec les messages traités dans la version actuelle. Il relit au plus trois messages par appel, sans pièce jointe. Vérifier le drapeau `partial` et préciser la recherche si nécessaire.
- Le contrôle de contenu et la sélection des extraits fonctionnent sans outil. Le serveur numérote les passages et résout lui-même les références choisies par le modèle. L’agent reçoit au plus deux passages de 350 caractères par source. Le coût de cette lecture à la demande relève de la catégorie `chat` dans les budgets courriels, réglable avec `MAIL_CHAT_DAILY_TOKENS`. Le retour de recherche ne crée aucune proposition et ne permet aucune écriture directe dans ce tour.
- À l’import, chaque message admis par le contrôle de contenu passe à l’extraction, même s’il est court. Le modèle peut renvoyer une liste vide. Plusieurs engagements ou une intention incertaine déclenchent une revue qui peut uniquement retenir des candidats existants avec un passage source. Deux obligations différentes peuvent partager la même date. Le modèle peut se tromper sur le sens d’un passage, même si le texte est authentique.
- Un message déjà traité dont l’empreinte est inchangée ne déclenche aucune nouvelle analyse en synchronisation normale. Les anciennes omissions restent consultables avec `search_mail_sources` si la source est encore accessible et synchronisée. Aucun retraitement automatique de l’historique.
- Après le retour OAuth, le navigateur reçoit une redirection 303 vers une page de résultat sans paramètres. La carte relit ensuite le compte auprès du serveur.

## Exécuter les vérifications

Depuis le dépôt backend, utiliser Python du projet et une base de test isolée. L’application Django se nomme `courriels`.

```powershell
python manage.py check
python manage.py makemigrations --check --dry-run --noinput
python manage.py test core courriels --noinput --parallel 1
```

Les scripts suivants effectuent des appels OpenAI facturables. Ils exigent la configuration OpenAI de Planner et l’option explicite. Les fournisseurs de messagerie restent simulés. Le premier vérifie l’import sur une base vide, sa répétition, l’arrivée d’un rendez-vous et les résultats de l’outil V3. Le deuxième passe par les deux agents. Le dernier évalue 300 exemples puis 125 tâches sur des exemples fictifs. Les dates fixes de 2027 du banc initial devront avancer avec le temps.

```powershell
python scripts/verify_mail_v3.py --live-models
python scripts/verify_mail_pilot.py --live-models
python scripts/benchmark_mail.py --live-models
```

Pour le parcours local navigateur, utiliser le dossier frère day-wise-bot, avec les dépendances installées et les navigateurs Playwright Chromium et WebKit présents. Choisir un nouveau dossier de sortie. Les ports 56348 et 56349 doivent être libres.

```powershell
$ui = Join-Path $env:TEMP ("mail-ui-build-" + [guid]::NewGuid())
$env:VITE_API_URL = "/api"
Push-Location ../day-wise-bot
try {
  npx tsc --noEmit -p tsconfig.app.json
  if ($LASTEXITCODE -ne 0) { throw "Échec TypeScript" }
  npx vitest run --maxWorkers=3 --minWorkers=1
  if ($LASTEXITCODE -ne 0) { throw "Échec Vitest" }
  npx vite build --outDir $ui
  if ($LASTEXITCODE -ne 0) { throw "Échec Vite" }
} finally {
  Pop-Location
}
python scripts/verify_mail_browser.py $ui
```

Les scripts créent des bases temporaires. Le test navigateur utilise un lecteur fictif et un utilisateur local. Il affiche le chemin des captures. Aucun script ne relie une boîte réelle.

## Préparer deux comptes dédiés au pilote privé

1. Configurer un environnement distinct avec URL HTTPS. Définir `MAIL_PUBLIC_URL` jusqu’à `/api/mail` inclus. Configurer une clé Fernet indépendante et stable dans `MAIL_ENCRYPTION_KEY` pour chiffrer les accès hors ligne et les liens de reprise Microsoft. Les processus web et de synchronisation partagent la même base et la même clé. Empêcher la journalisation du contenu OAuth, des paramètres de retour et des extraits de courriels.
2. Renseigner `MAIL_GMAIL_CLIENT_ID`, `MAIL_GMAIL_CLIENT_SECRET`, `MAIL_OUTLOOK_CLIENT_ID` et `MAIL_OUTLOOK_CLIENT_SECRET` dans le gestionnaire de secrets. Enregistrer les retours `/api/mail/oauth/gmail/` et `/api/mail/oauth/outlook/`. Le code demande gmail.readonly ou Mail.Read, User.Read (identité Microsoft) et offline_access. La connexion Google ordinaire de Planner ne configure pas ces retours.
3. Configurer `MAIL_GMAIL_TOPIC` et `MAIL_GMAIL_PUSH_EMAIL` pour les avis Google. La destination HTTPS et l’audience correspondent à `/api/mail/events/gmail/`. Graph enregistre `/api/mail/events/outlook/`. Les événements réveillent la synchronisation. Les curseurs restent la source des changements.
4. Configurer les plafonds `MAIL_IMPORT_DAILY_TOKENS`, `MAIL_MONITOR_DAILY_TOKENS` et `MAIL_CHAT_DAILY_TOKENS`. Les étapes de sûreté, extraction, lecture de pièces, reprise complexe, revue et sélection de passages utilisent respectivement `MAIL_SAFETY_MODEL`, `MAIL_EXTRACT_MODEL`, `MAIL_DOCUMENT_MODEL`, `MAIL_COMPLEX_MODEL`, `MAIL_REVIEW_MODEL` et `MAIL_LOOKUP_MODEL`. Le dialogue principal garde son propre quota.
5. Garder `MAIL_ENABLE_AUTO=0`. Appliquer les migrations sur la base du pilote, puis exécuter `python manage.py sync_mail --once` pour un passage ou `python manage.py sync_mail` dans un processus dédié. Éviter un déploiement partiel serveur/worker. Arrêter ce processus suspend l’analyse en arrière-plan.
6. Relier deux boîtes de test après validation de la confidentialité. Vérifier le refus d’accès, la portée des dossiers, l’expiration, la reprise, le retrait des autorisations, la livraison d’un document et la conservation du statut lu. Contrôler les doublons sur PostgreSQL avec deux sessions concurrentes, puis tester les liens et notifications sur iPhone. Mesurer séparément le délai fournisseur, le délai d’analyse et le délai d’ouverture de la carte.

## Limites de fonctionnement

Les tâches automatiques demandent le drapeau serveur à 1, le consentement, une boîte active avec option d’autonomie, une règle explicite sur l’auteur, une source reconnue et une seule tâche confirmée sans incertitude ni conflit, lieu, document ou préparation. La date et l’heure éventuelle doivent être citées dans le format attendu. Le résultat des contrôles d’expéditeur doit encore être évalué sur de vrais messages. Une autorisation ne s’étend jamais aux déplacements et suppressions.

Une revue humaine peut accepter un lot avec identifiant de demande, version de carte et relecture de la source. Un échec annule le lot. Une annulation ultérieure compare l’état complet à son reçu. Lors d’une déconnexion, les éléments acceptés restent en place et la capacité de les annuler via ces cartes disparaît. Pour Microsoft, l’utilisateur doit également vérifier ses autorisations dans son compte.
