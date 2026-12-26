# Vigie France

Tableau de bord de 31 signaux avancés de crise pour la **France**. Tous les indicateurs sont **automatiques et gratuits**, sans aucune clé d'API (*API key*).

## Comment ça marche

```
GitHub Actions (toutes les heures)
   └─ collect.py interroge ~20 sources publiques
        └─ écrit data.json + history.json dans le dépôt
             └─ index.html (GitHub Pages) lit ces fichiers et affiche les tuiles
```

- **`collect.py`** : le collecteur. Chaque indicateur y est défini avec sa source, ses seuils et son poids.
- **`index.html`** : la page. Elle ne contacte aucune source elle-même. Elle lit `data.json`, ce qui évite les blocages navigateur (*CORS*).
- **`.github/workflows/collect.yml`** : la tâche planifiée qui lance la collecte toutes les heures (trois essais par heure, car GitHub saute parfois des créneaux ; les essais inutiles s'arrêtent aussitôt).
- **`history.json`** : l'historique des valeurs, qui alimente les courbes. Il se remplit au fil des collectes. Toutes les collectes récentes sont gardées (2 mois pour le score, 14 jours pour les indicateurs), puis une moyenne par jour, sans limite de durée.
- **`estimation.json`** : les archives des 12 mois précédant la mise en ligne, signalées comme telles sous les graphiques.

## Installation (15 minutes, sans ligne de commande)

1. **Créer un compte GitHub** sur github.com, si ce n'est pas déjà fait.
2. **Créer un dépôt (*repository*)** : bouton « New », nom `vigie-france`, visibilité **Public**. GitHub Pages gratuit exige un dépôt public ; les données publiées sont de toute façon publiques.
3. **Déposer les fichiers** : « Add file » → « Upload files ». Glissez `collect.py`, `index.html`, `requirements.txt` et `README.md`.
4. **Créer le workflow** : « Add file » → « Create new file ». Nommez-le exactement `.github/workflows/collect.yml` et collez-y le contenu du fichier fourni. Le glisser-déposer ignore souvent les dossiers qui commencent par un point, d'où cette étape à part.
5. **Autoriser l'écriture** : « Settings » → « Actions » → « General » → « Workflow permissions ». Cochez **Read and write permissions**, puis « Save ».
6. **Lancer la première collecte** : onglet « Actions » → « Collecte des indicateurs » → « Run workflow ». Au bout d'une à deux minutes, `data.json` apparaît dans le dépôt.
7. **Publier la page** : « Settings » → « Pages » → « Source : Deploy from a branch », branche `main`, dossier `/ (root)`, puis « Save ». L'adresse sera `https://VOTRE-NOM.github.io/vigie-france/`.

La collecte tourne ensuite seule, toutes les heures. Le bouton fléché en haut de la page recharge les dernières données. Chaque tuile a un bouton **Détails** (description, seuils, historique, source). Les **Détails** du score contiennent le lien **Lancer une collecte**, qui ouvre la page GitHub permettant de déclencher une collecte immédiate.

## Installer sur le téléphone

- **Android (Chrome)** : ouvrir la page, puis toucher **Installer** à côté de la jauge, ou menu ⋮ → « Installer l'application ».
- **iPhone (Safari)** : bouton Partager → « Sur l'écran d'accueil ».

Hors connexion, l'application affiche les dernières données connues. Fichiers concernés : `manifest.webmanifest`, `sw.js` et `icons/`.

## Tester en local (optionnel)

```bash
pip install -r requirements.txt
python collect.py              # collecte complète
python collect.py F09 N12      # seulement certains indicateurs
python -m http.server          # puis ouvrir http://localhost:8000
```

Ajoutez `--debug` pour afficher le détail des erreurs.

## Historique depuis 2000

Les collectes réelles commencent le 26 décembre 2026. Avant, `reconstituer.py` a recalculé le score et les indicateurs depuis le 1er janvier 2000 à partir des archives des sources : un point par semaine, puis un par jour sur les 12 derniers mois. Le résultat est rangé à part, dans `estimation.json`, et ne se mélange jamais aux collectes réelles.

À savoir avant de comparer deux époques :

- **Le nombre d'indicateurs change** : il est affiché au survol du graphique. Chacun entre dans le score quand ses archives commencent. F11, F12, N05 et N11 en sont absents, faute d'archives utilisables.
- **Les seuils sont ceux d'aujourd'hui**, sans correction de l'inflation. L'or, le pétrole ou les défaillances d'entreprises des années 2000 leur sont donc comparés tels quels.
- **Des séries voisines précèdent les sources trop récentes** : taux allemands avant la courbe BCE (F02, 2004), Eonia avant l'€STR (F06, 2019), or de New York converti en euros (F08), Brent au comptant (F09, 2007), prix du gaz du FMI (F10, 2017).
- Les délais de publication sont approchés et les chiffres sont ceux d'aujourd'hui, révisions comprises.

## Les 31 indicateurs

**Type de connexion** : API = interface de programmation (*API*) ; fichier = fichier téléchargé et lu automatiquement (*flat file*).

### Financier

| # | Indicateur | Source | Connexion | Fréquence |
|---|---|---|---|---|
| F01 | Spread OAT–Bund 10 ans | BCE (+ Bund quotidien Bundesbank) | API SDMX | Mensuelle |
| F02 | Pente des taux 10 ans – 2 ans | BCE | API SDMX | Quotidienne |
| F03 | Volatilité du CAC 40 sur 20 jours (remplace le VCAC) | Yahoo Finance | API non officielle | Quotidienne |
| F04 | Banques françaises vs CAC 40 | Yahoo Finance | API non officielle | Quotidienne |
| F05 | Spread du crédit à haut rendement européen (remplace l'iTraxx) | FRED | Fichier CSV | Quotidienne |
| F06 | Euribor 3 mois – €STR | BCE | API SDMX | Mensuelle / quotidienne |
| F07 | EUR/CHF | BCE | API SDMX | Quotidienne |
| F08 | Or en euros | CoinGecko (PAXG) | API | Temps réel |
| F09 | Brent | Yahoo Finance | API non officielle | Temps réel |
| F10 | Gaz TTF | Yahoo Finance | API non officielle | Temps réel |
| F11 | Électricité spot France | Energy-Charts (Fraunhofer) | API | Quotidienne |
| F12 | Prix SP95-E10 | data.economie.gouv.fr | API Opendatasoft | Temps réel |
| F13 | Défaillances d'entreprises, 12 mois (+ BODACC 7 jours) | INSEE, BODACC | API SDMX + Opendatasoft | Mensuelle / quotidienne |
| F14 | Nouveaux crédits à l'habitat | BCE (statistiques MIR) | API SDMX | Mensuelle |
| F15 | Climat des affaires (remplace le PMI) | INSEE | API SDMX | Mensuelle |
| F16 | Bitcoin, variation sur 24 h | CoinGecko | API | Temps réel |
| F17 | Pression sur les chaînes d'approvisionnement (remplace Drewry) | Fed de New York | Fichier Excel | Mensuelle |

### Non financier

| # | Indicateur | Source | Connexion | Fréquence |
|---|---|---|---|---|
| N01 | Covid dans les eaux usées | Santé publique France (SUM'Eau) | API Opendatasoft | Hebdomadaire |
| N02 | Urgences pour infections respiratoires | Santé publique France (Oscour) | API Opendatasoft | Hebdomadaire |
| N03 | Consommation électrique vs J-7 | RTE (ODRÉ) | API Opendatasoft | Quart d'heure |
| N04 | Production nucléaire | RTE (ODRÉ) | API Opendatasoft | Quart d'heure |
| N05 | Avions en vol au-dessus de la France | OpenSky Network | API | Temps réel |
| N06 | Offres d'emploi en ligne vs N-1 | Indeed Hiring Lab (GitHub) | Fichier CSV | Quotidienne |
| N07 | Climat de l'emploi (nouveau) | INSEE | API SDMX | Mensuelle |
| N08 | Créations de micro-entreprises vs N-1 | INSEE | API SDMX | Mensuelle |
| N09 | Immatriculations de voitures neuves vs N-1 | INSEE / SDES | API SDMX | Mensuelle |
| N10 | Logements autorisés, 12 mois | INSEE / SDES | API SDMX | Mensuelle |
| N11 | Tonalité de la presse française | GDELT | API | 15 minutes |
| N12 | Départements en crise sécheresse | VigiEau | API | Quotidienne |
| N13 | Pannes Internet majeures | IODA (Georgia Tech) | API | Temps réel |
| N14 | Manifestations déclarées en préfecture (8 préfectures) | Démarche numérique (État) | Lecture de pages web | Hebdomadaire |

### Retirés de la V1, faute de source automatique gratuite

CDS France, adjudications AFT, collecte du Livret A, dossiers de surendettement, ruptures de médicaments ANSM, ventes en pharmacie, pollution NO₂, validations IDFM, trafic poids lourds, Google Trends, entrées au cinéma.

## Personnaliser

Dans `collect.py`, chaque indicateur commence par un bloc `@indicator(...)` :

- `warn` / `bad` : seuils divergent / alerte ;
- `dir` : `"up"` si une hausse est inquiétante, `"down"` si c'est une baisse ;
- `w` : poids dans le score (3 = signal majeur) ;
- `scale` : bornes de la barre affichée ;
- `month` : la mesure porte sur un mois entier, affiché « nov. 2026 » ;
- `max_age` : âge limite en jours, si celui de la fréquence ne convient pas.

Pour ajouter un indicateur, copiez un bloc existant et changez la fonction de collecte.

## Limites connues

- **Yahoo Finance** (F03, F04, F09, F10) : API gratuite mais non officielle. Elle peut changer sans préavis. La tuile garde alors sa dernière valeur.
- **OpenSky** (N05) peut refuser les appels venant des serveurs de GitHub. **GDELT** (N11) limite le nombre de requêtes. Le collecteur réessaie, puis garde la dernière valeur.
- **Le spread OAT–Bund** est une moyenne mensuelle, car aucune source gratuite sans clé ne diffuse l'OAT 10 ans au jour le jour. Le Bund quotidien est affiché en complément.
- **Manifestations déclarées** (N14) : il n'existe pas de fichier national. L'indicateur suit 8 préfectures dont le formulaire en ligne publie des statistiques exploitables. Aucun n'a été trouvé pour Paris. Il compte les déclarations à la date de leur traitement, pas du défilé, et certains formulaires couvrent aussi des événements festifs.
- **Fraîcheur** : une mesure trop ancienne est marquée « Périmé » et sort du score (2 jours pour le temps réel, 7 pour le quotidien, 35 pour l'hebdomadaire, 100 pour le mensuel, 45 pour N06).
- Les seuils sont fixés à la main, sur des ordres de grandeur, sans validation statistique. Ils signalent une montée du risque, pas une date de crise. Ce n'est pas un conseil en investissement.
