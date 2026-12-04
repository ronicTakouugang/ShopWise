"""
Recherche de produits : orchestration des scrapers, calcul de pertinence,
cache court, persistance du catalogue, et marquage favoris/abonnements.
"""
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait as futures_wait

from repositories import (
    articles_repository,
    favorites_repository,
    price_history_repository,
    search_log_repository,
    subscriptions_repository,
)
from scrapers.amazon_scraper import scrape_amazon
from scrapers.auchan_scraper import scrape_auchan
from scrapers.glotelho_scraper import scrape_glotelho
from scrapers.leclerc_scraper import scrape_leclerc
from scrapers.materielnet_scraper import scrape_materielnet
from utils import extract_price, normalize_text

# Délai maximum accordé à un site pour répondre avant qu'on l'écarte de la recherche.
# Mesuré en local : Amazon/Glotelho/Auchan/Leclerc/Materiel.net terminent tous en
# moins de 6s, d'où un premier réglage à 8s. MAIS en production (Render free tier :
# CPU partagé/limité, chemin réseau différent vers ces sites), ce budget s'est révélé
# trop juste : sur 3 recherches réelles en prod, une source différente "gagnait" à
# chaque fois (tantôt Leclerc seul, tantôt Glotelho+Materiel.net sans Leclerc) alors
# qu'aucun site n'est réellement bloqué - juste plus lent que prévu, exclu au hasard
# selon qui finit avant la coupure. Remonté à 20s : le temps total d'une recherche
# est de toute façon dominé par l'écriture en base Postgres après coup (~6-7s observés
# en prod), donc large marge sous le timeout de 60s du worker gunicorn (cf.
# database.py). Walmart (anti-bot systématique, 15-19s pour 0 résultat) a été retiré
# de cette liste et remplacé par Materiel.net (voir git log) : ce budget plus généreux
# ne lui profite plus, il va aux sites qui apportent réellement des résultats.
SCRAPER_TIMEOUT_SECONDS = 20

# Réduit le nombre de requêtes réellement envoyées aux sites pour des recherches
# identiques/répétées (moins de volume = moins de risque de blocage), sans jamais
# ralentir une recherche : un cache "hit" est immédiat, un "miss" se comporte
# exactement comme avant.
SEARCH_CACHE_TTL_SECONDS = 600  # 10 minutes
_search_cache = {}
_search_cache_lock = threading.Lock()

# Correspondance entre les mots de la recherche et le titre d'un produit.
# Les moteurs des sites tolèrent les débuts de mot et les fautes de frappe : pour
# « casque », Glotelho renvoie aussi des casquettes et des masques. Un mot de la
# recherche compte donc s'il figure en entier dans le titre, au pluriel près ; une
# forme voisine (voir _looks_like) ne compte que pour les mots que les résultats
# emploient surtout sous cette forme (voir _loose_words).
# Les mots de moins de 4 lettres n'ont pas de forme voisine : trop de mots plus longs
# leur sont liés (« sac », « sacoche ») ou n'en diffèrent que d'une lettre.
MIN_LOOKALIKE_LENGTH = 4


def _words(text) -> list:
    """
    Mots d'un texte, sans accents ni majuscules, coupés aussi sur la ponctuation :
    « L'écran Anti-Reflet » -> ['l', 'ecran', 'anti', 'reflet'].
    """
    return normalize_text(re.sub(r"[^\w\s]", " ", str(text or ""))).split()


def _same_word(query_word: str, word: str) -> bool:
    """Même mot, au pluriel près : casque/casques, jeu/jeux."""
    return (
        word == query_word
        or word in (query_word + "s", query_word + "x")
        or query_word in (word + "s", word + "x")
    )


def _looks_like(query_word: str, word: str) -> bool:
    """
    Forme voisine d'un mot de la recherche : un mot plus long qui commence par lui
    (« casquette » pour « casque »), ou un mot de même longueur à une lettre près
    (« masque »).
    """
    if len(query_word) < MIN_LOOKALIKE_LENGTH:
        return False
    if word.startswith(query_word):
        return True
    return len(word) == len(query_word) and sum(a != b for a, b in zip(word, query_word)) == 1


def _match(query_word: str, words: list) -> str | None:
    """
    "whole" si le mot de la recherche figure dans le titre (au pluriel près), "near"
    s'il n'y figure que sous une forme voisine, None sinon.
    """
    if any(_same_word(query_word, w) for w in words):
        return "whole"
    if any(_looks_like(query_word, w) for w in words):
        return "near"
    return None


def _loose_words(query_words: list, titles: list) -> set:
    """
    Mots de la recherche que les résultats contiennent plus souvent sous une forme
    voisine qu'en entier : une abréviation (« télé » : téléviseur, téléphone,
    télécommande) ou une faute de frappe. Pour eux, une forme voisine compte comme une
    correspondance. Sur une vraie recherche « casque », c'est l'inverse : le mot entier
    dans 170 titres, une forme voisine seulement dans 14 (casquette, masque).
    titles : les mots de chaque titre, découpés par _words.
    """
    loose = set()
    for query_word in query_words:
        kinds = [_match(query_word, words) for words in titles]
        near, whole = kinds.count("near"), kinds.count("whole")
        if near and near >= whole:
            loose.add(query_word)
    return loose


def _found(query_word: str, words: list, loose_words) -> bool:
    kind = _match(query_word, words)
    return kind == "whole" or (kind == "near" and query_word in loose_words)


def _is_false_friend(words: list, query_words: list, loose_words) -> bool:
    """
    Vrai quand aucun mot de la recherche ne figure dans le titre, sauf sous une forme
    voisine : « Casquette FC Bayern » ou « Masque visage » pour « casque ». Un titre qui
    n'a aucun mot de la recherche est gardé : Amazon répond en anglais (« Headphones »)
    et Materiel.net ne donne souvent que la marque et le modèle (« Corsair HS35 »).
    """
    if any(_found(q, words, loose_words) for q in query_words):
        return False
    return any(_match(q, words) == "near" for q in query_words)


def compute_deal_attributes(record: dict, query: str = "", loose_words=frozenset()) -> dict:
    """
    Calcule et ajoute les attributs de l'offre et le score de pertinence composite.
    loose_words : voir _loose_words, calculés sur l'ensemble des résultats.
    """
    num_price = extract_price(str(record.get("price", "")))
    # Remplacer Infinity par une valeur numérique finie très élevée pour le JSON
    if num_price == float('inf'):
        record["numeric_price"] = 999999999.0
    else:
        record["numeric_price"] = num_price

    # Calcul de la pertinence
    relevance_score = 0
    if query:
        query_words = _words(query)
        words = _words(record.get("description", ""))

        # 1. Correspondance textuelle (Score de base) : mots entiers, au pluriel près
        matches = 0
        for query_word in query_words:
            if _found(query_word, words, loose_words):
                matches += 1
                # Bonus si le titre commence par ce mot
                if _found(query_word, words[:1], loose_words):
                    relevance_score += 1.0

        # Score basé sur le ratio de mots trouvés
        if query_words:
            relevance_score += (matches / len(query_words)) * 5.0

        # 2. Qualité des données (Bonus)
        # Bonus si une image est présente
        if record.get("imageURL") and record.get("imageURL") != "N/A":
            relevance_score += 2.0

        # Bonus si le prix est valide (pas infini)
        if num_price != float('inf'):
            relevance_score += 1.5

        # 3. Pondération par la source (Optionnel, ex: Amazon souvent plus fiable)
        if record.get("source") == "Amazon":
            relevance_score += 0.5

        # 4. Popularité (Bonus)
        popularity = record.get("popularity", 0)
        if popularity > 1000:
            relevance_score += 1.0
        elif popularity > 100:
            relevance_score += 0.5

    record["relevance_score"] = round(relevance_score, 2)
    return record


def _persist_in_background(records: list) -> None:
    """
    Lance persist_articles() dans un thread séparé, sans bloquer l'appelant. Isolé
    dans sa propre fonction (plutôt qu'un threading.Thread(...) inline dans
    do_search) pour rester mockable simplement dans les tests, sans avoir à
    remplacer threading.Thread globalement (do_search utilise aussi un
    ThreadPoolExecutor, qui s'appuie lui-même sur threading.Thread en interne).
    """
    threading.Thread(target=persist_articles, args=(records,), daemon=True).start()


def persist_articles(records: list) -> None:
    """
    Met à jour le catalogue d'articles et enregistre un point d'historique de prix
    pour chaque produit ramené par une recherche réelle (hors cache).
    Un nouveau point n'est ajouté à price_history que si le prix a changé par
    rapport au dernier point connu, pour éviter de saturer l'historique de points
    identiques à chaque recherche.
    """
    try:
        for record in records:
            product_url = str(record.get("productURL", "")).strip()
            numeric_price = record.get("numeric_price", float('inf'))
            if not product_url or numeric_price == float('inf'):
                continue
            if numeric_price <= 0 or numeric_price > articles_repository.MAX_PLAUSIBLE_PRICE_EUR:
                logging.warning(
                    "Prix invraisemblable ignoré pour '%s' (%s): %s",
                    record.get("description"), product_url, numeric_price
                )
                continue

            articles_repository.upsert_article(
                product_url,
                record.get("description"),
                record.get("imageURL"),
                record.get("source"),
                record.get("sourceLogo"),
                record.get("rating"),
                record.get("reviewCount"),
                numeric_price,
            )

            last_price = price_history_repository.get_last_price_point(product_url)
            if last_price is None or last_price != numeric_price:
                price_history_repository.insert_price_point(product_url, numeric_price)
    except Exception as e:
        logging.error("Erreur lors de la persistance des articles: %s", e)


def rank_results(records: list, query: str) -> list:
    """
    Dédoublonne les résultats bruts des sites, écarte les faux amis (voir
    _is_false_friend), calcule les attributs de chaque offre et trie par pertinence
    décroissante, puis par prix croissant.
    """
    candidates = []
    seen_urls = set()
    for record in records:
        try:
            # Suppression du filtrage strict sur le prix pour permettre l'affichage de tous les produits
            # On s'assure juste que les clés minimales existent
            if not record.get("description"):
                continue

            product_url = record.get("productURL", "").strip()
            if product_url:
                if product_url in seen_urls:
                    continue
                seen_urls.add(product_url)

            candidates.append(record)
        except Exception as e:
            logging.warning("Erreur lors du traitement d'un résultat : %s", e)
            continue

    query_words = _words(query)
    titles = [_words(record.get("description")) for record in candidates]
    loose_words = _loose_words(query_words, titles)

    filtered_results = []
    false_friends = 0
    for record, words in zip(candidates, titles):
        try:
            if _is_false_friend(words, query_words, loose_words):
                false_friends += 1
                continue
            filtered_results.append(compute_deal_attributes(record, query, loose_words))
        except Exception as e:
            logging.warning("Erreur lors du traitement d'un résultat : %s", e)
            continue
    if false_friends:
        logging.info(
            "%d résultat(s) écarté(s) pour '%s' : les mots de la recherche n'y figurent "
            "que sous une forme voisine.", false_friends, query
        )

    try:
        # Tri par pertinence décroissante d'abord, puis par prix croissant
        return sorted(
            filtered_results,
            key=lambda r: (-r.get("relevance_score", 0), r.get("numeric_price", float('inf')))
        )
    except Exception as e:
        logging.error("Erreur lors du tri des résultats : %s", e)
        # En cas d'erreur de tri, retourner les résultats non triés mais fonctionnels
        return filtered_results


def do_search(query: str) -> list:
    """
    Effectue une recherche de produits à partir d'un mot-clé en utilisant plusieurs scrapers.
    Retourne une liste de produits filtrés et triés par pertinence, puis par prix.
    Les scrapers tournent en parallèle sous un délai commun : un site lent ou en erreur
    est simplement écarté, sans jamais retarder les résultats des autres sites.
    """
    executor = ThreadPoolExecutor(max_workers=5)
    try:
        futures = {
            executor.submit(scrape_amazon, query): "Amazon",
            executor.submit(scrape_glotelho, query): "Glotelho",
            executor.submit(scrape_materielnet, query): "Materiel.net",
            executor.submit(scrape_leclerc, query): "Leclerc",
            executor.submit(scrape_auchan, query): "Auchan",
        }

        # Un seul délai partagé pour les 4 scrapers en même temps : un site lent
        # ne grignote plus le temps d'attente des autres (contrairement à des
        # future.result(timeout=...) enchaînés un par un).
        done, not_done = futures_wait(futures.keys(), timeout=SCRAPER_TIMEOUT_SECONDS)

        results_by_source = {}
        for future in done:
            source_name = futures[future]
            try:
                records = future.result()
                results_by_source[source_name] = records if records else []
            except Exception as e:
                logging.error("Erreur lors du scraping %s pour '%s': %s", source_name, query, e)
                results_by_source[source_name] = []

        for future in not_done:
            source_name = futures[future]
            logging.warning(
                "Le site %s n'a pas répondu en moins de %ds pour la requête '%s', "
                "il est écarté de cette recherche.", source_name, SCRAPER_TIMEOUT_SECONDS, query
            )
            results_by_source[source_name] = []

        amazon_records = results_by_source.get("Amazon", [])
        glotelho_records = results_by_source.get("Glotelho", [])
        materielnet_records = results_by_source.get("Materiel.net", [])
        leclerc_records = results_by_source.get("Leclerc", [])
        auchan_records = results_by_source.get("Auchan", [])
    finally:
        # wait=False : on ne bloque pas la réponse sur un scraper resté accroché en arrière-plan,
        # il se terminera de lui-même et sera simplement ignoré.
        executor.shutdown(wait=False)

    combined_results = amazon_records + glotelho_records + materielnet_records + leclerc_records + auchan_records
    sorted_results = rank_results(combined_results, query)

    # En tâche de fond : persist_articles() écrit chaque résultat en base une requête
    # à la fois (jusqu'à plusieurs centaines par recherche), ce qui sur le Postgres
    # de prod (aller-retour réseau par requête, cf. database.py) domine largement le
    # temps de réponse - l'utilisateur n'a pas besoin d'attendre ces écritures pour
    # voir ses résultats, seul le prochain /analytics ou la prochaine recherche du
    # même produit en dépend.
    _persist_in_background(sorted_results)
    return sorted_results


def log_search(query: str, email: str | None) -> None:
    """Enregistre une recherche pour les statistiques (recherches les plus fréquentes)."""
    try:
        search_log_repository.insert_search_log(normalize_text(query), email)
    except Exception as e:
        logging.error("Erreur lors de l'enregistrement de la recherche: %s", e)


def do_search_cached(query: str, email: str | None) -> list:
    """Sert les résultats depuis un cache court si disponible, sinon lance do_search."""
    cache_key = normalize_text(query)
    now = time.time()
    log_search(query, email)

    with _search_cache_lock:
        cached = _search_cache.get(cache_key)
        if cached and (now - cached[0]) < SEARCH_CACHE_TTL_SECONDS:
            logging.info("Résultats servis depuis le cache pour '%s'.", query)
            return cached[1]

    results = do_search(query)

    with _search_cache_lock:
        _search_cache[cache_key] = (now, results)

    return results


def mark_favorites(results: list, email: str | None) -> list:
    """
    Retourne une copie des résultats avec isFavorite=True pour ceux déjà en favoris.
    On copie chaque enregistrement (au lieu de muter les objets reçus) car `results`
    peut être la liste partagée par le cache de recherche : sans copie, le marquage
    des favoris d'un utilisateur fuiterait vers les autres utilisateurs via le cache.
    """
    copies = [dict(r) for r in results]
    if not email:
        return copies
    try:
        favorite_urls = favorites_repository.get_favorite_urls_by_email(email)
        for record in copies:
            record["isFavorite"] = record.get("productURL") in favorite_urls
    except Exception as e:
        logging.error("Erreur lors du marquage des favoris: %s", e)
    return copies


def mark_subscriptions(results: list, email: str | None) -> list:
    """
    Retourne une copie des résultats avec isSubscribed=True pour les produits dont
    l'utilisateur suit déjà le prix (alertes activées). Copie les enregistrements
    pour la même raison que mark_favorites (résultats potentiellement partagés via
    le cache de recherche).
    """
    copies = [dict(r) for r in results]
    if not email:
        return copies
    try:
        subscribed_urls = subscriptions_repository.get_subscribed_urls_by_email(email)
        for record in copies:
            record["isSubscribed"] = record.get("productURL") in subscribed_urls
    except Exception as e:
        logging.error("Erreur lors du marquage des abonnements: %s", e)
    return copies
