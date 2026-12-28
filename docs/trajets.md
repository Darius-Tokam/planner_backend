# Trajets de Planner V2 et V3

## Trajets ponctuels du chat V3 sur OpenStreetMap

La V3 peut estimer un trajet entre deux points canadiens fournis dans le chat, sans créer de lieu dans le profil. Elle peut aussi combiner un lieu personnel confirmé et une destination temporaire. Une municipalité donne une approximation entre centres. Un lieu ambigu appelle une précision. Le calcul prend soit un départ, soit une arrivée imposée. Le serveur vérifie la provenance de l’heure à partir des réponses ou d’une citation du message. L’interprétation d’une citation reste à la charge du modèle.

Pour utiliser ses propres instances, configurer les services API et chat ainsi que les workers qui calculent les temps de route. Les URL de base excluent les chemins d’API, les identifiants et les paramètres. Utiliser HTTPS ou le réseau interne Railway.

| Variable | Valeur |
| --- | --- |
| `PLANNER_ROUTING` | `osm` |
| `PLANNER_PHOTON_URL` | Racine de [Photon](https://github.com/komoot/photon) avec les données canadiennes |
| `PLANNER_OSRM_DRIVE_URL` | Racine d’[OSRM](https://github.com/Project-OSRM/osrm-backend) avec un graphe voiture couvrant les deux points |
| `PLANNER_OSRM_WALK_URL` | Facultatif. Instance distincte avec un graphe piéton |

OSRM estime la durée sans trafic en direct. Une instance absente, une recherche vide et une route introuvable ont des issues distinctes. Conserver les requêtes d’adresses et les coordonnées hors des journaux HTTP des services et des proxys. Les noms des lieux restent dans l’historique du chat. Les coordonnées temporaires ne rejoignent ni les arguments du modèle, ni le profil, ni le cache des trajets. Le choix d’adresse permanent dans le profil conserve son intégration Amazon.

Avant ouverture, vérifier une recherche par ville, une ambiguïté, une route inexistante et les deux sens du calcul. Le mode local `osrm-test` avec DEBUG fait appel aux démonstrations publiques de Photon et d’OSRM pour quelques lieux publics. Il reste exclu en production. Les [conditions de Photon](https://github.com/komoot/photon#demo-server) et [celles du serveur OSRM](https://github.com/Project-OSRM/osrm-backend/wiki/Demo-server) ne permettent pas de les traiter comme services de production de Planner.

### Instances privées de Planner sur Railway

| Service interne | Données initiales | Source de déploiement |
| --- | --- | --- |
| `planner-photon.railway.internal:2322` | [Index Photon du Canada du 20 décembre 2026](https://download1.graphhopper.com/public/north-america/canada/) | `infra/railway-maps/photon` |
| `planner-osrm.railway.internal:5000` | [Réseau du Québec du 27 décembre 2026](https://download.geofabrik.de/north-america/canada/quebec.html), voiture | `infra/railway-maps/osrm` |

Chaque service possède son propre volume monté sur `/data`. Déployer uniquement le sous-dossier concerné avec `railway up infra/railway-maps/<moteur> --path-as-root -e production -s planner-<moteur> --detach`. Conserver les ports internes sans domaine public ni proxy TCP. Configurer les racines HTTP privées sur l’API, le worker de chat et les rappels. Le routage refuse un point à plus de 1 km du réseau automobile afin de limiter les faux trajets hors couverture.

Au premier démarrage, suivre les journaux jusqu’à la fin de l’import et vérifier les deux API depuis le réseau privé. Contrôler une ville avec la couche `city` et une route entre deux points publics. Le démarrage du conteneur ne garantit pas la disponibilité du moteur. Pour actualiser les cartes, changer ensemble la version de l’extrait et sa somme de contrôle chez le fournisseur. Vérifier l’espace libre avant de construire la nouvelle version et garder le répertoire précédent jusqu’à la validation. Pour revenir à l’index précédent, redéployer la version précédente du script avec le même volume. Les fournisseurs ne garantissent pas la conservation indéfinie des archives datées.

## Règles

Les deux agents utilisent les mêmes outils `search_places`, `estimate_trip` et le moteur `services/scheduling/journeys.py`. Un lieu enregistré est propre au compte. Seul un lieu confirmé avec coordonnées entre dans les calculs. Le mode choisi pour la destination s’applique au segment entrant. Pour un retour demandé, le moteur utilise le mode du lieu de départ. Les activités à distance ne changent pas de lieu.

Le moteur déduit la préparation, le temps de parcours et la marge avant chaque rendez-vous physique. Le passage par la maison en début et fin de journée est facultatif. Un trajet inconnu reste signalé sans réservation arbitraire. Les anciens lieux non confirmés avec une durée manuelle gardent leur comportement historique. Le forfait du profil pour les blocs sans lieu demande une activation séparée.

L’ajout de B entre A et C remplace A vers C par A vers B et B vers C. L’outil de remplacement réévalue les trajets avant d’appliquer les décalages approuvés. L’alerte de départ est contrôlée par `dispatch_due_alerts` pour la fenêtre proche, avec dédoublonnage. Le processus `send_reminders` conserve les anciens lieux.

## Configuration serveur

1. Installer `requirements.txt` et appliquer `python manage.py migrate` dans l’environnement cible. Les migrations 0053 et 0054 ajoutent les préférences et la table des estimations.
2. Pour les adresses canadiennes, la voiture et la marche, définir `PLANNER_ROUTING=aws` et `PLANNER_LOCATION_REGION=ca-central-1`. Utiliser les identifiants du rôle ou la chaîne de configuration du SDK AWS. Autoriser SearchText, GetPlace avec conservation et CalculateRoutes. Les clients boto3 s’appellent `geo-places` et `geo-routes`. Vérifier la facturation et les conditions de conservation du compte avant ouverture au public.
3. Pour les bus directs au Saguenay, Nixpacks récupère [l’horaire STS](https://saguenay.tmix.se/Tmix.Cap.TdExport.WebApi/gtfs/) à la compilation. Vérifier le journal « STS timetable ready » puis renouveler le déploiement avant l’expiration du calendrier. Pour fournir un fichier géré séparément, définir `PLANNER_STS_GTFS` avec son chemin sur les services concernés. Une valeur vide désactive le lecteur. Il ne retient que les jours de service explicites. Il estime la marche pour les arrêts à 600 mètres à vol d’oiseau au plus. Le temps réservé peut comprendre le temps d’attente jusqu’au rendez-vous.
4. Pour les autres parcours en transport collectif, configurer `GOOGLE_ROUTES_API_KEY` côté serveur. Le serveur transmet la clé en en-tête. Sans horaire exploitable ni fournisseur disponible, le résultat reste inconnu.
5. Appliquer les mêmes réglages au serveur du chat et au worker. Contrôler les migrations et le lancement de `dispatch_due_alerts` avant d’activer les alertes. Vérifier sur un appareil abonné et sur un compte isolé avant publication.

La recherche d’adresse utilise les résultats d’Amazon Location. Le choix signé est lié au compte et expire au bout de 15 minutes. Les coordonnées manuelles et la position ponctuelle restent disponibles indépendamment. L’ancien géocodage facultatif demande une instance Nominatim privée via `PLANNER_LEGACY_GEOCODER` en HTTPS. Les adresses ne partent plus automatiquement vers une instance publique.

La consultation GPS exige une action de l’utilisateur. Elle est limitée au prochain trajet du jour et contourne le cache. Enregistrer sa position comme lieu exige la confirmation explicite dans Mes lieux. Les résultats Amazon expirent après 3 minutes à l’approche du trajet et 30 minutes autrement. Le nettoyage est effectué par le worker. Le mode `osrm-test` exige DEBUG et est réservé aux lieux publics de test. Ne jamais l’activer sur des données d’utilisateurs.

## Contrôles

Depuis le backend, exécuter `python manage.py test core.test_journeys core.test_commute core.test_planning_constraints core.test_replace_schedule core.test_reminders_recurring`. Les tests locaux simulent les services payants et les canaux push. Ils ne prouvent ni la réception par iOS ni le trafic réel. Depuis le frontend, exécuter `npx vitest run` puis `npm run build`.
