# MCP Mi Coach

Mi Coach expose un serveur MCP distant à l'adresse :

```text
https://<ton-deploiement-mi-coach>/mcp
```

## Connexion OAuth recommandée

Les clients MCP compatibles découvrent normalement les métadonnées OAuth depuis :

```text
https://<ton-deploiement-mi-coach>/.well-known/oauth-protected-resource/mcp
```

Ils peuvent ensuite enregistrer leur client, ouvrir la page de consentement Mi Coach et obtenir un token OAuth 2.1 protégé par PKCE. L'athlète se connecte avec son compte Mi Coach dans le navigateur, puis choisit les permissions accordées.

Les permissions sont séparées :

- `profile:read`, lire le profil et les allures ;
- `plan:read`, lire le programme et les séances ;
- `activity:read`, lire les ressentis et activités ;
- `garmin:read`, lire les données Garmin Connect (activités de tous sports, sommeil, santé, performances) ;
- `plan:write`, proposer et appliquer des changements de programme.

## Outils disponibles

Tous les tokens peuvent utiliser :

- `get_my_profile`, pour lire le profil, les allures et le plan actif ;
- `get_my_training_plan`, pour lire les séances, les étapes, les ressentis et les informations Garmin disponibles ;
- `get_my_recent_activities`, pour lire les séances passées et les données réellement enregistrées afin d'adapter le coaching.

Un token qui possède `garmin:read` peut aussi lire Garmin Connect, en réutilisant le compte Garmin déjà connecté dans Mi Coach (aucun nouvel identifiant Garmin n'est demandé) :

- `garmin_list_activities`, toutes les activités, tous sports confondus (course, padel, vélo, renforcement...), avec FC, calories, Training Effect, charge, zones et totaux par sport, filtrables par type (`activity_type="padel"`), sur 366 jours maximum ;
- `garmin_get_activity`, le détail d'une activité : résumé, laps, intervalles, zones FC et puissance, météo, séries de renforcement, équipement, séries temporelles et GPS ;
- `garmin_get_sleep`, le sommeil nuit par nuit avec moyennes : phases, score, horaires, HRV, FC repos, respiration, SpO2, stress, Body Battery, sur 31 nuits maximum ;
- `garmin_get_daily_health`, les métriques journalières : résumé, FC, HRV, stress, Body Battery, respiration, SpO2, pas, étages, minutes intensives, hydratation, Training Readiness, Training Status, VO2 max, âge physique, nutrition, cycle... ;
- `garmin_get_trends`, les tendances : pas, stress, minutes intensives, Body Battery, poids et composition, tension, Endurance Score, Hill Score, tolérance de course, prédictions de course ;
- `garmin_get_profile_and_performance`, le profil et les performances : réglages et zones, records, prédictions, seuil lactique, FTP, appareils, objectifs, badges, plans Garmin Coach ;
- `garmin_call`, outil avancé qui appelle directement une méthode de lecture de `python-garminconnect` figurant dans une liste blanche.

Les longues séries temporelles sont résumées par défaut ; `include_timeseries=true` renvoie les séries complètes. Une métrique indisponible (montre non compatible, aucune donnée) est signalée dans `errors` sans bloquer le reste. Les tokens créés avant l'ajout de `garmin:read` doivent être recréés, ou la connexion OAuth refaite, pour voir ces outils.

Un token OAuth qui possède `plan:write` peut aussi utiliser :

- `preview_program_change`, pour valider un fichier Markdown et créer une proposition ;
- `apply_program_change`, pour appliquer une proposition après confirmation explicite ;
- `preview_session_changes`, pour créer, modifier, déplacer ou supprimer plusieurs séances futures ;
- `apply_session_changes`, pour appliquer ces opérations après confirmation explicite.

Les opérations individuelles acceptées sont :

- `create`, créer une séance future avec ses étapes ;
- `update`, modifier la date, le nom, la description, la difficulté, les étapes ou les cibles d'allure ;
- `move`, déplacer une séance future à une autre date ;
- `delete`, supprimer une séance future.

## Écriture sécurisée

Une modification ne se fait jamais en un seul appel :

1. l'assistant appelle `preview_program_change` ;
2. Mi Coach valide le format Markdown et calcule les changements ;
3. Mi Coach crée une proposition temporaire ;
4. l'athlète confirme explicitement la proposition dans l'assistant ;
5. l'assistant appelle `apply_program_change` avec `confirm=true` et le `proposal_id` ;
6. Mi Coach vérifie que le programme n'a pas changé depuis l'aperçu ;
7. Mi Coach applique exactement la proposition, ou refuse si elle a expiré ou est devenue obsolète.

Les séances passées, validées, réalisées ou envoyées vers Garmin restent protégées. Les séances futures non validées peuvent être créées, modifiées, déplacées ou supprimées uniquement via une proposition confirmée. Une proposition est limitée à 20 opérations et expire après dix minutes.

## Token manuel de lecture

Pour les clients MCP qui ne proposent pas encore la connexion OAuth :

1. ouvre **Connecter une IA** dans Mi Coach ;
2. crée un token personnel ;
3. copie-le immédiatement, car il n'est affiché qu'une seule fois ;
4. configure l'URL `/mcp` et le token dans ton client MCP ;
5. révoque le token depuis Mi Coach si nécessaire.

Les tokens manuels sont limités à la lecture. Ils ne peuvent pas modifier le programme.

## Sécurité

- Chaque token est associé à un seul compte Mi Coach.
- Les tokens sont stockés uniquement sous forme de hash.
- Les tokens OAuth expirent après une heure.
- Les codes d'autorisation expirent après cinq minutes et ne peuvent être utilisés qu'une fois.
- Les propositions de modification expirent après dix minutes.
- Les requêtes navigateur cross-origin sont rejetées par le serveur MCP.
- L'accès à Garmin passe par la permission séparée `garmin:read`, en lecture seule : aucune méthode Garmin d'écriture ou de suppression n'est exposée.
- Le token Garmin reste chiffré dans Mi Coach et n'est jamais transmis au client MCP.

## Permissions des outils

Les outils de lecture déclarent explicitement qu'ils sont non destructifs et idempotents. Cela permet aux clients comme Claude de mieux distinguer la lecture d'une modification. Les outils d'écriture restent marqués comme destructifs et doivent conserver une confirmation explicite.
