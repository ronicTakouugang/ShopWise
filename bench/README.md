# Mesures

Les scripts derrière les temps de recherche cités pour ShopWise, avec leurs résultats bruts dans [`results/`](results/), pour pouvoir vérifier les chiffres et relancer les mesures.

## Temps de recherche

[`search_timing.py`](search_timing.py) envoie des recherches à la route `/search` et chronomètre chaque réponse complète. Chaque requête est nouvelle pour le serveur : le cache de recherche (10 minutes) ne peut pas y répondre, donc chaque recherche interroge vraiment les cinq enseignes en parallèle. La première requête est relancée à la fin pour mesurer une réponse servie par le cache.

### En local

Mesuré le 4 décembre 2026 sur un PC Windows en France, avec le serveur lancé par [`run_server.py`](run_server.py) sur une base SQLite neuve. Avant chaque recherche, le script attend la fin des écritures en base de la précédente : sur SQLite, elles bloqueraient l'insertion dans `search_log`, ce qui n'arrive pas sur Postgres. Résultats : [`results/search-local.json`](results/search-local.json).

| Requête | Temps | Offres | Amazon | E.Leclerc | Auchan | Materiel.net | Glotelho |
|---|---:|---:|---:|---:|---:|---:|---:|
| casque bluetooth | 3,12 s | 261 | – | – | 45 | 96 | 120 |
| souris sans fil | 4,11 s | 336 | 32 | 32 | 56 | 96 | 120 |
| clavier mécanique | 3,39 s | 297 | 32 | 32 | 17 | 96 | 120 |
| ssd 1to | 3,30 s | 224 | 32 | 32 | 60 | 28 | 72 |
| écran 27 pouces | 3,95 s | 252 | 32 | 30 | 35 | 35 | 120 |
| chargeur usb c | 3,71 s | 268 | 32 | 31 | 30 | 55 | 120 |
| enceinte portable | 3,07 s | 311 | 9 | 32 | 60 | 90 | 120 |
| disque dur externe | 3,75 s | 310 | 32 | 32 | 30 | 96 | 120 |
| webcam hd | 3,86 s | 249 | 32 | 32 | 22 | 43 | 120 |
| tapis de souris | 2,80 s | 249 | – | 32 | 60 | 96 | 61 |

- Médiane : 3,55 s (de 2,80 à 4,11 s). Les cinq enseignes ont répondu à 8 recherches sur 10.
- La même recherche relancée dans les 10 minutes, servie par le cache : 0,04 s.
- Ces 10 recherches ont enregistré 2 487 produits et autant de points d'historique de prix : un par produit, car l'historique ne s'allonge que quand un prix change.

### Sur Render (offre gratuite)

Les mêmes requêtes, le même jour, envoyées au serveur en ligne après une requête de réveil (15,5 s : le serveur dormait). Ce jour-là, sa base Postgres n'était plus joignable : les recherches répondaient, mais rien n'était enregistré. Résultats : [`results/search-render.json`](results/search-render.json).

| Requête | Temps | Offres | Amazon | E.Leclerc | Auchan | Materiel.net | Glotelho |
|---|---:|---:|---:|---:|---:|---:|---:|
| casque bluetooth | 13,62 s | 289 | 32 | – | 41 | 96 | 120 |
| souris sans fil | 15,87 s | 336 | 32 | 32 | 56 | 96 | 120 |
| clavier mécanique | 11,92 s | 297 | 32 | 32 | 17 | 96 | 120 |
| ssd 1to | 11,59 s | 208 | 32 | 32 | 44 | 28 | 72 |
| écran 27 pouces | 14,04 s | 247 | 32 | 30 | 30 | 35 | 120 |
| chargeur usb c | 12,82 s | 296 | 32 | 31 | 58 | 55 | 120 |
| enceinte portable | 10,13 s | 309 | 16 | 32 | 51 | 90 | 120 |
| disque dur externe | 12,09 s | 310 | 32 | 32 | 30 | 96 | 120 |
| webcam hd | 11,10 s | 249 | 32 | 32 | 22 | 43 | 120 |
| tapis de souris | 20,10 s | 345 | 96 | 32 | 60 | 96 | 61 |

- Médiane : 12,46 s (de 10,13 à 20,10 s). Les cinq enseignes ont répondu à 9 recherches sur 10.
- Recherche servie par le cache : 0,85 s.

## Relancer les mesures

Depuis la racine du dépôt, avec les dépendances du serveur (sous Windows, `.venv\Scripts\` au lieu de `.venv/bin/`) :

```sh
python -m venv .venv
.venv/bin/pip install -r server/requirements.txt

# terminal 1 : serveur local sur une base SQLite neuve (le chemin de la base s'affiche au démarrage)
.venv/bin/python bench/run_server.py --port 5055

# terminal 2
.venv/bin/python bench/search_timing.py --base http://127.0.0.1:5055 --db <chemin affiché> \
  --out bench/results/search-local.json \
  "casque bluetooth" "souris sans fil" "clavier mécanique" "ssd 1to" "écran 27 pouces" \
  "chargeur usb c" "enceinte portable" "disque dur externe" "webcam hd" "tapis de souris"

# serveur en ligne
.venv/bin/python bench/search_timing.py --base https://shopwise-server-oioj.onrender.com --warmup \
  --out bench/results/search-render.json "casque bluetooth" "souris sans fil" ...
```

Les temps dépendent de la connexion et des enseignes, qui changent leurs pages et bloquent parfois les robots : deux temps ne se comparent qu'avec les mêmes enseignes qui répondent, d'où les colonnes par enseigne. Les mesures ci-dessus ont tourné sous Python 3.14 ; en production, le serveur tourne sous Python 3.11 (voir [`server/Dockerfile`](../server/Dockerfile)).
