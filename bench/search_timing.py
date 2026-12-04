"""
Mesure le temps de réponse de la route /search de ShopWise, sur un serveur local ou en ligne.

Chaque requête doit être nouvelle pour le serveur : le cache de recherche (10 minutes) ne peut
pas y répondre, donc chaque recherche interroge vraiment les cinq enseignes. La première requête
est renvoyée à la fin pour mesurer une réponse servie par le cache.

--warmup envoie d'abord une requête de réveil, non chronométrée dans la médiane : sur l'offre
gratuite de Render, le serveur s'endort après 15 minutes sans trafic.
--db (serveur lancé par run_server.py) : avant chaque recherche, le script attend que les
écritures en tâche de fond de la précédente soient finies. Sur SQLite, l'insertion dans
search_log faite par chaque recherche attendrait sinon le verrou de ces écritures, ce qui
n'arrive pas sur le Postgres de production. À la fin, il compte ce qui a été stocké.

Bibliothèque standard uniquement. Usage, depuis la racine du dépôt :
  python bench/search_timing.py --base URL [--warmup] [--db subscriptions.db] [--out FICHIER] REQUÊTE [REQUÊTE ...]
"""
import argparse
import json
import sqlite3
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

parser = argparse.ArgumentParser(description="Mesure le temps des recherches ShopWise.")
parser.add_argument("queries", nargs="+")
parser.add_argument("--base", required=True, help="ex : http://127.0.0.1:5055")
parser.add_argument("--warmup", action="store_true", help="réveiller le serveur avant de mesurer")
parser.add_argument("--db", help="base SQLite du serveur local, pour compter ce que les recherches ont stocké")
parser.add_argument("--out", help="fichier JSON de résultats")
args = parser.parse_args()
base = args.base.rstrip("/")


def search(query):
    url = f"{base}/search?query={urllib.parse.quote(query)}"
    t0 = time.perf_counter()
    with urllib.request.urlopen(url, timeout=180) as res:
        body = res.read()
    seconds = time.perf_counter() - t0
    by_source = {}
    for item in json.loads(body):
        by_source[item.get("source")] = by_source.get(item.get("source"), 0) + 1
    return {"query": query, "seconds": round(seconds, 2), "results": sum(by_source.values()), "by_source": by_source}


def counts():
    con = sqlite3.connect(args.db)
    try:
        return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("articles", "price_history", "search_log")}
    finally:
        con.close()


def settle():
    """Attend que les compteurs de la base ne bougent plus (écritures en tâche de fond finies)."""
    if not args.db:
        return None
    previous = None
    for _ in range(120):
        current = counts()
        if current == previous:
            return current
        previous = current
        time.sleep(1)
    return current


warmup = None
if args.warmup:
    t0 = time.perf_counter()
    try:
        urllib.request.urlopen(f"{base}/status", timeout=180).read()  # route légère, sans base de données
    except urllib.error.URLError:
        pass  # seul le réveil compte, pas la réponse
    warmup = round(time.perf_counter() - t0, 2)
    print(json.dumps({"warmup_seconds": warmup}), flush=True)

runs = []
for q in args.queries:
    settle()
    runs.append(search(q))
    print(json.dumps(runs[-1], ensure_ascii=False), flush=True)

settle()
cached = search(args.queries[0])
print(json.dumps({"cache_hit": cached}, ensure_ascii=False), flush=True)
stored = settle()

times = [r["seconds"] for r in runs]
report = {
    "what": "GET /search?query=... : une recherche par requête nouvelle pour le serveur, puis la première relancée (cache)",
    "run": {"date": date.today().isoformat(), "base": base},
    "warmup_seconds": warmup,
    "median_seconds": round(statistics.median(times), 2),
    "min_seconds": min(times),
    "max_seconds": max(times),
    "runs": runs,
    "cache_hit": cached,
    "stored": stored,
}
if args.out:
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(json.dumps({k: report[k] for k in ("median_seconds", "min_seconds", "max_seconds", "stored")}, ensure_ascii=False))
