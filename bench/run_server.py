"""
Lance le serveur Flask ShopWise en local, sur une base SQLite neuve et sans le reloader, pour
mesurer les recherches avec search_timing.py.

La base (subscriptions.db) est créée dans --workdir ; par défaut, un dossier temporaire neuf à
chaque lancement, dont le chemin est affiché au démarrage. DATABASE_URL est forcé à vide :
load_dotenv() ne remplace pas une variable déjà définie, donc le serveur reste sur SQLite même
si un .env pointe vers une base Postgres.

Usage, depuis la racine du dépôt :
  python bench/run_server.py [--port 5055] [--workdir DOSSIER]
"""
import argparse
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

parser = argparse.ArgumentParser(description="Lance ShopWise en local sur une base SQLite neuve.")
parser.add_argument("--port", type=int, default=5055)
parser.add_argument("--workdir", help="dossier de la base SQLite (par défaut : un dossier temporaire neuf)")
args = parser.parse_args()

workdir = Path(args.workdir).resolve() if args.workdir else Path(tempfile.mkdtemp(prefix="shopwise-bench-"))
workdir.mkdir(parents=True, exist_ok=True)
os.chdir(workdir)  # database.py crée subscriptions.db dans le dossier courant
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, str(ROOT / "server"))
print(f"Base SQLite : {workdir / 'subscriptions.db'}", flush=True)

import app as shopwise  # noqa: E402  (crée le schéma, enregistre les routes, lance la vérification des prix toutes les 2 h)

shopwise.app.run(host="127.0.0.1", port=args.port, debug=False, use_reloader=False)
