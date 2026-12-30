"""
GTA6_WATCH — Backend de récupération des flux RSS.

Ce script tourne sur un planning via GitHub Actions (voir
.github/workflows/update-feeds.yml). Il n'a pas besoin d'être lancé
manuellement — il s'exécute automatiquement toutes les heures et publie
son résultat dans docs/feed.json, servi ensuite par GitHub Pages.

Ce que fait ce script, dans l'ordre :
1. Lit la liste des sources ci-dessous (FEEDS), partagée avec le tracker HTML
2. Récupère chaque flux RSS — aucun souci de CORS ici, on est côté serveur
3. Pour les flux Google News : décode le vrai lien de l'article (au lieu du
   lien de redirection news.google.com) via le package googlenewsdecoder
4. Va chercher la vraie miniature (og:image) de chaque article sans image
5. Filtre par mots-clés selon le type de source (identique au tracker HTML)
6. Déduplique par lien + par similarité de titre
7. Écrit tout dans docs/feed.json, un fichier statique servi par GitHub Pages

Le tracker HTML n'aura plus qu'à lire ce seul fichier JSON, au lieu de
contacter lui-même toutes les sources + des proxys CORS à chaque
vérification.

Aucun compte de sources n'est écrit ici, à dessein : il vit dans le code
(len(FEEDS)) et dans feed.json (sources_count). Un nombre recopié dans une
docstring dérive tout seul — voir JOURNAL.md, « La dérive documentaire ».
"""

import json
import re
import socket
import sys
import threading
import time
import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlparse

import feedparser
import requests
from bs4 import BeautifulSoup

import feed_store

# Le décodeur est optionnel : sans lui, les liens Google News restent tels
# quels et le robot continue de tourner. Mais un repli muet est exactement
# ce qui a coûté trois jours le 03/10/2026 — selectolax 1.0 a rendu
# googlenewsdecoder inimportable, HAS_DECODER est passé à False, et plus
# rien n'a été décodé sans qu'un seul message le dise. La RAISON est donc
# conservée, et main() la crie au lieu de l'avaler (voir requirements.txt).
try:
    from googlenewsdecoder import GoogleDecoder
    HAS_DECODER = True
    DECODEUR_ABSENT = None
except ImportError as e:
    HAS_DECODER = False
    DECODEUR_ABSENT = str(e)

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"

# Ce qu'on annonce à reddit.com, et à lui seul.
#
# Leurs règles d'API sont explicites sur les deux points qu'on violait :
#
#   « NEVER lie about your user-agent. This includes spoofing popular
#     browsers […] We will ban liars with extreme prejudice. »
#   « Many default User-Agents […] are drastically limited to encourage
#     unique and descriptive user-agent strings. »
#
# On envoyait donc un Chrome falsifié depuis une IP de runner GitHub —
# partagée, de datacenter, et exactement le profil qu'ils étranglent. Le
# format qu'ils documentent est « <plateforme>:<identifiant>:<version>
# (by /u/<pseudo>) ».
#
# Le pseudo est volontairement absent : Reddit le demande mais ne l'impose
# pas, ce dépôt est public, et le cœur de leur règle est de ne pas se faire
# passer pour un navigateur — ce que cette chaîne respecte. Décision
# d'Antoni le 22/09/2026.
#
# La version n'est pas décorative : « Including the version number and
# updating it as you build your application allows us safely block old
# buggy/broken versions of your app. » À incrémenter si le robot se met un
# jour à mal se tenir envers eux.
USER_AGENT_REDDIT = "python:gta6-watch:v1.0"


def agent_pour(url):
    """Le User-Agent à envoyer à cette adresse.

    Une fonction et non deux constantes recopiées aux points d'appel : cinq
    endroits envoient un User-Agent (le flux, l'image de prévisualisation,
    la découverte de flux de la sonde, et les deux appels YouTube). En
    corriger quatre et en oublier un, c'est continuer de mentir à Reddit une
    fois sur cinq, sans que rien ne le dise.
    """
    hote = (urlparse(url or "").netloc or "").lower().split(":")[0]
    if hote == "reddit.com" or hote.endswith(".reddit.com"):
        return USER_AGENT_REDDIT
    return USER_AGENT

# Délai maximal d'attente sur une opération réseau, en secondes.
#
# feedparser.parse() n'accepte PAS de paramètre de timeout : il passe par
# urllib, qui utilise le délai par défaut des sockets — et ce défaut est
# None, c'est-à-dire une attente infinie. Une source qui accepte la
# connexion puis ne répond jamais bloquait donc son fil indéfiniment. Les
# autres sources continuaient (elles sont sur d'autres fils), mais le
# passage ne se terminait jamais : rien n'était publié, et seul le
# timeout-minutes du workflow finissait par tuer le job vingt minutes plus
# tard. Un site qui traîne coûtait le run entier.
#
# 20 s est très large : un passage complet dure ~1 min 25 pour 50 sources,
# et la source la plus lente répond en quelques secondes. Le seuil n'existe
# que pour les cas pathologiques, pas pour discipliner les sites lents.
#
# setdefaulttimeout agit sur tout le processus, ce qui est exactement ce
# qu'on veut : feedparser, mais aussi les appels réseau de googlenewsdecoder
# qui n'en fixaient aucun non plus. fetch_og_image garde le sien (8 s), plus
# strict, parce qu'un timeout explicite passé à requests prime sur ce défaut.
FETCH_TIMEOUT = 20
socket.setdefaulttimeout(FETCH_TIMEOUT)

# ---------------------------------------------------------------------------
# Parallélisme de la récupération.
#
# Les 35 sources étaient interrogées à la suite, avec une pause d'une seconde
# entre chacune : 35 s de sommeil pur, plus ~2 min 30 d'attente réseau
# séquentielle, pour une étape qui durait un peu plus de 3 minutes. Or ces
# sources sont indépendantes — rien n'oblige à attendre la réponse de l'une
# avant d'appeler l'autre.
#
# La règle de politesse, elle, ne concerne qu'un même serveur. On répartit
# donc les sources en files : au plus PER_HOST_LIMIT files par domaine, et à
# l'intérieur d'une file les sources s'enchaînent avec HOST_PAUSE entre
# elles. Deux sources d'un même domaine ne partent donc jamais à plus de
# PER_HOST_LIMIT en même temps, quel que soit le nombre de fils.
#
# Ce découpage évite aussi la famine : avec un simple sémaphore par domaine,
# les 8 fils pouvaient tous se retrouver bloqués sur news.google.com (20 flux
# à lui seul) pendant que les 29 autres domaines attendaient leur tour.
FETCH_WORKERS = 8       # sources traitées de front, tous domaines confondus
PER_HOST_LIMIT = 3      # files simultanées pour un même domaine
HOST_PAUSE = 1.0        # pause entre deux requêtes d'une même file
REPRISE_PAUSE = 3.0     # respiration avant la seconde tentative

# Décodages Google News simultanés, tous flux confondus. Le plafond est
# global (et non par flux) : sans lui, 3 flux Google News traités en même
# temps auraient multiplié d'autant la charge envoyée à Google.
#
# 4 jusqu'au 03/12/2026, 2 depuis. Mesuré sur les trois passages de 15 h, 16 h et 17 h (Paris)
# du 02/12 : 33, 36 et 37 échecs, TOUS des HTTP 429 (Google limite le débit du robot ; aucune
# page sans signature, aucune erreur réseau). Avec 4 fils et une pause d'une seconde par lien,
# le robot envoyait environ 4 requêtes par seconde. Les passages durent 57 à 87 s sur un
# plafond de 45 min : diviser le débit par deux ne coûte rien d'important.
DECODE_WORKERS = 2
# Après un 429, une seule seconde tentative, après cette pause (secondes). Prise sous le
# plafond global (_DECODE_SEMA) : pendant l'attente, aucun autre fil n'envoie de requête,
# ce qui est voulu, c'est le but de la pause. Les autres causes ne sont pas retentées : une
# page sans signature ou un lien invalide ne changeront pas en cinq secondes.
DECODE_PAUSE_429 = 5.0
# Coupe-circuit (29/12/2026). Au passage de 23 h, 74 liens sur 74 ont reçu un 429, seconde
# tentative comprise : 148 requêtes envoyées à un Google qui refusait tout. Après ce nombre de
# liens D'AFFILÉE en 429, on n'en décode plus aucun jusqu'au passage suivant ; les liens restent
# tels quels et sont retentés alors. Les 29 passages lus avant avaient 5 échecs au plus. 10 vaut
# aussi DECODAGE_MIN_POUR_JUGER : assez de tentatives pour que l'alerte « à l'arrêt » parte.
SEUIL_429_DE_SUITE = 10

# Miniatures récupérées de front (lot 3 : 5 -> 8). Ces requêtes visent
# chacune un site différent, il n'y a pas de politesse par domaine à tenir.
IMAGE_WORKERS = 8

_DECODE_SEMA = threading.Semaphore(DECODE_WORKERS)

# Échecs de décodage Google News du passage en cours.
#
# Pourquoi compter : 20 des 50 sources passent par Google News, et
# gnewsdecoder dépend d'un format que Google peut changer sans prévenir. Un
# échec ne perd JAMAIS l'article — decode_google_news_link renvoie le lien
# d'origine — mais le lien reste un redirecteur news.google.com, ce qui a
# deux conséquences discrètes : la déduplication par lien ne reconnaît plus
# le même article vu ailleurs, et le classement par domaine ne peut plus
# décider de l'onglet. La couverture se dégrade sans que rien n'échoue.
#
# Le compteur rend cette dégradation visible dans le bilan du passage, au
# lieu de la laisser dans les logs. Verrou nécessaire : predecode_links est
# appelé depuis plusieurs fils, un par flux Google News.
_DECODE_ECHECS = 0
# Les TENTATIVES, et pas seulement les échecs : « 430 échecs » ne dit pas si
# c'est 430 sur 440 (un mauvais jour chez Google) ou 430 sur 430 (le
# décodeur ne marche plus du tout). Seul le second cas est une panne, et
# c'est celui qu'on veut crier.
_DECODE_TENTATIVES = 0
_DECODE_ECHECS_LOCK = threading.Lock()
# Les RAISONS des échecs, par catégorie (voir cause_echec_decodage). Mesuré le
# 02/12/2026 sur 12 passages : 22 à 53 échecs pour 95 à 187 liens, mais le
# décodeur répond « Failed to fetch data attributes » aussi bien pour un 429
# que pour une page sans signature : sans la raison, impossible de savoir
# s'il faut ralentir (429) ou s'il n'y a rien à faire (page sans signature).
_DECODE_CAUSES = {}
# Coupe-circuit : 429 consécutifs, et liens laissés de côté une fois ouvert.
_DECODE_429_DE_SUITE = 0
_DECODE_SAUTES = set()


def liens_mis_en_pause():
    """Liens refusés puis repoussés quand le coupe-circuit s'est ouvert ; 0 sinon.

    Publié à part des échecs : l'app dit alors « Google limite le robot »
    au lieu d'une alerte, puisque rien n'est cassé ni perdu.
    """
    with _DECODE_ECHECS_LOCK:
        if _DECODE_429_DE_SUITE < SEUIL_429_DE_SUITE:
            return 0
        return _DECODE_CAUSES.get("429", 0) + len(_DECODE_SAUTES)


def reinitialise_echecs_decodage():
    global _DECODE_ECHECS, _DECODE_TENTATIVES, _DECODE_429_DE_SUITE
    with _DECODE_ECHECS_LOCK:
        _DECODE_ECHECS = 0
        _DECODE_TENTATIVES = 0
        _DECODE_429_DE_SUITE = 0
        _DECODE_CAUSES.clear()
        _DECODE_SAUTES.clear()


def liens_sautes():
    """Liens que le coupe-circuit a laissés sans les envoyer à Google ce passage."""
    with _DECODE_ECHECS_LOCK:
        return set(_DECODE_SAUTES)


# Les liens bruts que les flux ont montrés CE passage, décodés ou déjà en cache.
# Sert à l'élagage du cache de décodage (voir feed_store.elague_cache_decodage) :
# un vieux lien que le plancher de rétention refuse après décodage doit rester en
# cache, sinon il est redécodé à chaque passage (19/12/2026, ~530 par passage).
_LIENS_VUS = set()
_LIENS_VUS_LOCK = threading.Lock()


def reinitialise_liens_vus():
    with _LIENS_VUS_LOCK:
        _LIENS_VUS.clear()


def causes_decodage():
    """Copie triée des raisons d'échec du passage : {catégorie -> nombre}."""
    with _DECODE_ECHECS_LOCK:
        return dict(sorted(_DECODE_CAUSES.items()))


def bilan_decodages(cles_depart, cache_avant_elagage, cache_final):
    """Combien de liens ce passage a décodés, et combien l'élagage a retirés aussitôt (18/12/2026).

    Mesuré le 18/12/2026 sur 13 passages : depuis le passage de 11 h, 500 à 650 liens Google décodés par passage (0 à 170 le 03/12) et, à chaque passage, presque autant d'entrées de cache retirées
    en fin de passage (« périmé(s) retiré(s) »). Un lien décodé puis aussitôt retiré est re-décodé au passage suivant : c'est la boucle qu'on soupçonne, et rien ne la montrait. Ce bilan sépare, parmi
    les liens décodés CE passage (absents du cache de départ), ceux que l'élagage retire parce que leur article n'est pas dans le fil. `cles_depart` : les clés du cache en début de passage ;
    `cache_avant_elagage` : le dict juste avant l'élagage ; `cache_final` : le dict gardé.
    """
    from collections import Counter
    from urllib.parse import urlsplit
    decodes = [k for k in cache_avant_elagage if k not in cles_depart]
    ecartes = [k for k in decodes if k not in cache_final]
    domaines = Counter(urlsplit(cache_avant_elagage[k]).netloc for k in ecartes)
    return {"decodes": len(decodes), "ecartes": len(ecartes), "domaines": domaines.most_common(5),
            "exemples": [cache_avant_elagage[k] for k in ecartes[:3]]}


def lignes_bilan_decodages(bilan):
    """Les lignes de journal du bilan ci-dessus ; aucune quand ce passage n'a rien décodé."""
    if not bilan["decodes"]:
        return []
    ligne = (f"Décodages de ce passage : {bilan['decodes']} lien(s) résolu(s), dont {bilan['ecartes']} "
             f"écarté(s) à l'élagage (leur article n'est pas dans le fil)")
    if bilan["ecartes"]:
        ligne += " — domaines : " + ", ".join(f"{d or '?'} {n}" for d, n in bilan["domaines"])
    return [ligne] + [f"   exemple écarté : {e[:110]}" for e in bilan["exemples"]]


def cause_echec_decodage(resultat, statuts):
    """Classe un échec de décodage dans une catégorie stable.

    `resultat` est ce que renvoie le décodeur ({"success": False, "message"}) ou
    None quand il a levé une exception ; `statuts` les codes HTTP vus pendant ce
    décodage, dans l'ordre. Le code prime sur le message : googlenewsdecoder 0.2.2
    rend le même message pour un 429, un 5xx et une page sans signature.
    """
    message = ((resultat or {}).get("message") or "").lower()
    if 429 in statuts:
        return "429"
    if any(c >= 500 for c in statuts):
        return "http_5xx"
    if any(c >= 400 for c in statuts):
        return "http_4xx"
    if resultat is None or message.startswith("request error"):
        return "reseau"
    if "invalid google news url" in message:
        return "lien_invalide"
    if "failed to fetch data attributes" in message:
        return "sans_signature"
    return "autre"


def echecs_decodage():
    with _DECODE_ECHECS_LOCK:
        return _DECODE_ECHECS


def tentatives_decodage():
    with _DECODE_ECHECS_LOCK:
        return _DECODE_TENTATIVES

# ---------------------------------------------------------------------------
# Liste des sources — copiée depuis DEFAULT_FEEDS dans gta6-watch.html.
# Si tu ajoutes/retires une source dans le tracker HTML, reporte le
# changement ici aussi pour garder les deux synchronisés.
# ---------------------------------------------------------------------------
FEEDS = [
    {"id": "rockstar-en", "name": "Rockstar Games (officiel EN)",
     "url": "https://news.google.com/rss/search?q=site:rockstargames.com&hl=en&gl=US&ceid=US:en",
     "official": True, "max_entrees": 100, "garder_les_archives": True, "lang": "en"},
    {"id": "rockstar-fr", "name": "Rockstar Games (officiel FR)",
     "url": "https://news.google.com/rss/search?q=site:rockstargames.com&hl=fr&gl=FR&ceid=FR:fr",
     "official": True, "lang": "fr", "max_entrees": 100, "garder_les_archives": True},
    # Ces deux-là s'appelaient « Rockstar Games (annonces) » et « GTA 6 x
    # Netflix », des noms qui promettaient un flux ciblé. Ce n'en sont pas :
    # Google News ne traite ni « Netflix » ni « (announce OR reveals OR
    # confirms) » comme un filtre dur, seulement comme un poids de
    # pertinence. Au relevé du 16/09/2026 elles apportaient 261 et 127
    # articles exclusifs — la 3e et la 5e source du fil, ce qu'aucune
    # requête réellement ciblée ne pourrait faire. Ce sont deux recherches
    # larges de plus, et elles portent maintenant le nom des quatre autres.
    #
    # Le drapeau `official` de la première ne dit PAS que ses articles sont
    # officiels — statut_officiel() exige que le LIEN soit sur un domaine
    # Rockstar. Il ne fait que durcir son filtre de titres. Vérifié le
    # 16/09/2026 : 38 articles officiels dans le fil, aucun venu d'ici.
    {"id": "rockstar-announce", "name": "Google News (annonces Rockstar)", "url": "https://news.google.com/rss/search?q=%22Rockstar+Games%22+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+(announce+OR+announces+OR+reveals+OR+confirms)&hl=en&gl=US&ceid=US:en", "official": True, "max_entrees": 100, "lang": "en"},
    {"id": "gta6-netflix", "name": "Google News (Netflix)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+Netflix&hl=en&gl=US&ceid=US:en", "official": False, "specialist_source": True, "max_entrees": 100, "lang": "en"},
    {"id": "take2-ir", "name": "Take-Two Investor Relations (officiel)", "url": "https://ir.take2games.com/rss/news-releases.xml?items=15", "official": True, "garder_les_archives": True, "lang": "en"},
    # Chaîne YouTube officielle de Rockstar.
    #
    # C'est LA source primaire : un trailer sort ici, la presse en parle dix
    # à trente minutes plus tard. Sans elle, le robot apprend l'événement
    # par ceux qui le commentent.
    #
    # Deux réglages spécifiques, sans quoi elle serait inutile :
    #
    #   official_domains — les liens pointent vers youtube.com, pas vers
    #     rockstargames.com. Avec la liste par défaut, la vérification de
    #     domaine retirerait le statut « officiel » à chaque passage et les
    #     vidéos n'apparaîtraient jamais dans l'onglet Rockstar de l'app,
    #     qui filtre précisément sur ce statut.
    #
    #   official_keywords_extra — « trailer » s'ajoute aux mots-clés GTA 6. Une
    #     vidéo intitulée simplement « Trailer 3 » ne contient aucun de ces
    #     mots-clés et serait rejetée : précisément le jour qui compte.
    #     Contrepartie assumée : quelques bandes-annonces GTA Online
    #     passeront aussi. Rater LA vidéo coûte infiniment plus cher que
    #     d'en afficher deux de trop.
    #
    # Le filtre reste actif, contrairement à RockstarMag : cette chaîne
    # publie régulièrement du contenu GTA Online et Red Dead qui n'a rien à
    # faire dans l'onglet Rockstar.
    {"id": "rockstar-youtube", "name": "Rockstar Games (YouTube)",
     "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCULwHhkI31JHAKe57LZdzcA",
     "official": True,
     # youtu.be par précaution : le flux Atom de YouTube donne des liens
     # complets youtube.com, mais un lien raccourci perdrait son statut.
     "official_domains": ["youtube.com", "youtu.be"],
     "official_keywords_extra": ["trailer"],
     # Une bande-annonce de GTA 6 ne périme pas. Le flux ne porte de toute
     # façon que 15 entrées, donc l'exemption ne peut pas déverser grand-
     # chose — mais sans elle, la seule vidéo GTA 6 un peu ancienne des 15
     # était écartée à chaque passage.
     "garder_les_archives": True,
     # Voir SOURCES_NOCTURNES : cette chaîne ne répond plus entre 4 h et
     # 8 h du matin, et ce n'est pas une panne.
     "tombe_la_nuit": True, "lang": "en"},
    {"id": "gnews-fr", "name": "Google News (FR)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=fr&gl=FR&ceid=FR:fr", "official": False, "lang": "fr", "max_entrees": 100},
    {"id": "gnews-en", "name": "Google News (EN)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=en&gl=US&ceid=US:en", "official": False, "max_entrees": 100, "lang": "en"},
    # ------------------------------------------------------------------
    # Les mêmes recherches, bornées aux sept derniers jours par l'opérateur
    # `when:7d` de Google News. Ajoutées À CÔTÉ des deux précédentes, pas à
    # leur place.
    #
    # Pourquoi : une recherche Google News rend 100 entrées classées par
    # PERTINENCE, pas par date. Les créneaux se remplissent donc d'articles
    # bien classés de n'importe quelle époque, et un article d'aujourd'hui
    # mal classé n'y figure pas. `when:7d` force les 100 créneaux à être
    # récents.
    #
    # Mesuré le 15/09/2026 : la version bornée rend 30 retenues sur 30
    # examinées en français, 29 sur 30 en anglais — le plafond était atteint,
    # donc le filtre n'était pas la contrainte. C'est ce relevé qui a fait
    # passer les recherches Google News de 30 à 100 entrées examinées.
    #
    # La déduplication par lien fera le ménage entre les deux versions ; ce
    # qu'on saura dans une semaine, en comparant leurs articles exclusifs,
    # c'est laquelle attrape ce que l'autre manque.
    # ------------------------------------------------------------------
    {"id": "gnews-fr-7j", "name": "Google News (FR, 7 jours)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+when:7d&hl=fr&gl=FR&ceid=FR:fr", "official": False, "lang": "fr", "max_entrees": 100},
    {"id": "gnews-en-7j", "name": "Google News (EN, 7 jours)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+when:7d&hl=en&gl=US&ceid=US:en", "official": False, "max_entrees": 100, "lang": "en"},
    {"id": "pcgamer", "name": "PC Gamer", "url": "https://www.pcgamer.com/rss.xml", "official": False, "lang": "en"},
    {"id": "insider", "name": "Insider Gaming", "url": "https://insider-gaming.com/feed/", "official": False, "lang": "en"},
    {"id": "tomshw", "name": "Tom's Hardware", "url": "https://www.tomshardware.com/feeds/all", "official": False, "lang": "en"},
    {"id": "jvcom", "name": "Jeuxvideo.com", "url": "https://www.jeuxvideo.com/rss/rss.xml", "official": False, "lang": "fr"},
    {"id": "gamekult", "name": "Gamekult", "url": "https://www.gamekult.com/feed.xml", "official": False, "lang": "fr"},
    {"id": "ignfr", "name": "IGN France", "url": "https://fr.ign.com/feed.xml", "official": False, "lang": "fr"},
    # Les neuf sources qui suivent (RockstarMag, RockstarINTEL, IGN,
    # GameSpot, Polygon, Kotaku, GamesRadar+, Rock Paper Shotgun, Eurogamer)
    # passaient par rss.app. Le 29/08/2026 vers 13h00 UTC elles se sont tues
    # toutes les neuf d'un coup : d'abord des flux valides mais vides, puis
    # un franc HTTP 402 Payment Required — le quota du plan gratuit, pas une
    # panne. Rien ne serait revenu tout seul.
    #
    # Chaque flux natif retenu ici a été VÉRIFIÉ depuis un runner GitHub
    # (26 URL sondées avec le même agent utilisateur et le même filtre que
    # le robot) : il répond, il est frais, et on sait
    # combien de ses entrées passent le filtre GTA 6. Deux pièges relevés au
    # passage :
    #   - RockstarINTEL DOIT rester sans « www » : les variantes www.
    #     échouent au handshake TLS (TLSV1_ALERT_INTERNAL_ERROR) côté serveur.
    #   - GameSpot : /feeds/news/ (30 entrées) et non /feeds/game-news/ (15),
    #     qui donnait deux fois moins de GTA 6.
    # Polygon est le seul dont aucune entrée récente ne passait le filtre —
    # son flux est bien vivant, c'est leur couverture GTA 6 qui est rare.
    #
    # Bénéfice de structure : plus aucun point de défaillance unique à 18 %
    # des sources, et 30 domaines distincts au lieu de 20.
    {"id": "rockstarmag", "name": "RockstarMag", "url": "https://www.rockstarmag.fr/feed/", "official": False, "rockstarmag": True, "specialist_source": True, "no_filter_at_all": True, "lang": "fr"},
    # La chaîne YouTube du même média. rockstarmag=True la range dans son
    # onglet : le lien pointe vers youtube.com, donc le classement par
    # domaine ne peut pas la reconnaître — c'est le chemin « la source le
    # déclare » de statut_rockstarmag qui prend le relais.
    #
    # PAS de no_filter_at_all, contrairement au flux d'articles : la chaîne
    # couvre toute la production Rockstar (Red Dead, GTA Online, GTA 5), et
    # tout accepter sans filtre y noierait GTA 6. Le filtre porte sur le
    # titre ET la description, et le flux Atom de YouTube fournit les deux —
    # une vidéo au titre elliptique passe donc quand même si sa description
    # parle de GTA 6.
    {"id": "rockstarmag-youtube", "name": "RockstarMag (YouTube)",
     "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCmU6lJbZKzpAU_S1h6Ec-dg",
     "official": False, "rockstarmag": True, "specialist_source": True,
     # Voir SOURCES_NOCTURNES. Même horaire que la chaîne officielle : ce
     # n'est pas la chaîne, c'est YouTube.
     "tombe_la_nuit": True, "lang": "fr"},
    {"id": "rockstarintel", "name": "RockstarINTEL", "url": "https://rockstarintel.com/feed/", "official": False, "specialist_source": True, "lang": "en"},
    {"id": "ign", "name": "IGN", "url": "https://feeds.ign.com/ign/games-all", "official": False, "lang": "en"},
    {"id": "gamespot", "name": "GameSpot", "url": "https://www.gamespot.com/feeds/news/", "official": False, "lang": "en"},
    {"id": "polygon", "name": "Polygon", "url": "https://www.polygon.com/rss/index.xml", "official": False, "lang": "en"},
    # /rss répond 301 vers /feed depuis le 29/08/2026, de façon stable et
    # reproductible — contrairement aux 404 intermittents de YouTube, qui
    # eux étaient du rationnement. feedparser suit bien la redirection, mais
    # ce qu'il reçoit au bout n'est pas toujours un flux : la source
    # apparaissait muette la moitié du temps. Autant demander directement
    # l'adresse que le serveur réclame.
    {"id": "kotaku", "name": "Kotaku", "url": "https://kotaku.com/feed", "official": False, "lang": "en"},
    {"id": "gamesradar", "name": "GamesRadar+", "url": "https://www.gamesradar.com/rss/", "official": False, "lang": "en"},
    {"id": "rps", "name": "Rock Paper Shotgun", "url": "https://www.rockpapershotgun.com/feed", "official": False, "lang": "en"},
    {"id": "eurogamer", "name": "Eurogamer", "url": "https://www.eurogamer.net/feed", "official": False, "lang": "en"},
    {"id": "gtaboom", "name": "GTA BOOM", "url": "https://www.gtaboom.com/feed.xml", "official": False, "lang": "en"},
    {"id": "vgtimes", "name": "VGTimes", "url": "https://vgtimes.com/news/rss.xml", "official": False, "lang": "en"},
    {"id": "ginjfo", "name": "GinjFo", "url": "https://www.ginjfo.com/feed", "official": False, "lang": "fr"},
    {"id": "gameblog", "name": "Gameblog.fr", "url": "https://www.gameblog.fr/rssmap/rss_all.xml", "official": False, "lang": "fr"},
    {"id": "jeuxactu", "name": "JeuxActu", "url": "https://www.jeuxactu.com/rss/ja.rss", "official": False, "lang": "fr"},
    {"id": "actugaming", "name": "ActuGaming", "url": "https://www.actugaming.net/feed/", "official": False, "lang": "fr"},
    {"id": "gamerant", "name": "Game Rant", "url": "https://gamerant.com/feed", "official": False, "lang": "en"},
    # Jumeau du précédent. Game Rant est la 4e source native du fil en
    # articles exclusifs (59), mais son flux n'expose que DIX entrées pour
    # environ 77 articles publiés sur trente jours : relever MAX_ENTREES n'y
    # change rien, c'est le flux lui-même qui est court. Une recherche
    # Google News sur le domaine voit large où le flux voit court.
    # Sondé le 16/09/2026 : 100 entrées, 16 pertinentes, la plus récente
    # d'un jour. Doublé et non remplacé — le flux natif reste plus rapide.
    {"id": "gamerant-gnews", "name": "Google News (Game Rant)", "url": "https://news.google.com/rss/search?q=site:gamerant.com+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=en&gl=US&ceid=US:en", "official": False, "max_entrees": 100, "lang": "en"},
    {"id": "dualshockers", "name": "DualShockers", "url": "https://www.dualshockers.com/feed", "official": False, "lang": "en"},
    # GTA6 Times retirée le 29/12/2026 : domaine introuvable depuis le 28/12.
    {"id": "gameinformer", "name": "Game Informer", "url": "https://gameinformer.com/news.xml", "official": False, "lang": "en"},
    {"id": "pcgamesn", "name": "PCGamesN", "url": "https://www.pcgamesn.com/mainrss.xml", "official": False, "lang": "en"},
    {"id": "vgc", "name": "VGC", "url": "https://www.videogameschronicle.com/category/news/feed/", "official": False, "lang": "en"},

    # ------------------------------------------------------------------
    # Sources ajoutées le 29/08/2026.
    #
    # Toutes passent par une recherche Google News restreinte au domaine
    # plutôt que par le flux RSS natif de chaque site. Ce n'est pas un
    # choix esthétique : les adresses de flux natives n'étaient pas
    # vérifiables au moment de l'ajout, alors que ce format-là est déjà
    # éprouvé par sept sources en production. Une recherche qui ne renvoie
    # rien (domaine erroné) fait basculer la source en « muette » et
    # déclenche l'alerte de source morte sous trois heures — l'erreur se
    # signale donc d'elle-même.
    #
    # Le garde-fou MAX_ARTICLE_AGE_DAYS est indispensable ici : ces
    # recherches classent par pertinence et remontent volontiers des
    # archives de plusieurs années.
    # ------------------------------------------------------------------
    {"id": "xboxygen", "name": "Xboxygen", "url": "https://news.google.com/rss/search?q=site:xboxygen.com+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=fr&gl=FR&ceid=FR:fr", "official": False, "lang": "fr", "max_entrees": 100},
    {"id": "purexbox", "name": "Pure Xbox", "url": "https://news.google.com/rss/search?q=site:purexbox.com+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=en&gl=US&ceid=US:en", "official": False, "max_entrees": 100, "lang": "en"},
    {"id": "trueach", "name": "TrueAchievements", "url": "https://news.google.com/rss/search?q=site:trueachievements.com+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=en&gl=US&ceid=US:en", "official": False, "max_entrees": 100, "lang": "en"},
    {"id": "jdg", "name": "Journal du Geek", "url": "https://news.google.com/rss/search?q=site:journaldugeek.com+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=fr&gl=FR&ceid=FR:fr", "official": False, "lang": "fr", "max_entrees": 100},
    {"id": "numerama", "name": "Numerama", "url": "https://news.google.com/rss/search?q=site:numerama.com+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=fr&gl=FR&ceid=FR:fr", "official": False, "lang": "fr", "max_entrees": 100},
    {"id": "gamergen", "name": "Gamergen", "url": "https://news.google.com/rss/search?q=site:gamergen.com+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=fr&gl=FR&ceid=FR:fr", "official": False, "lang": "fr", "max_entrees": 100},
    {"id": "frandroid", "name": "Frandroid", "url": "https://news.google.com/rss/search?q=site:frandroid.com+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=fr&gl=FR&ceid=FR:fr", "official": False, "lang": "fr", "max_entrees": 100},
    {"id": "theverge", "name": "The Verge", "url": "https://news.google.com/rss/search?q=site:theverge.com+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=en&gl=US&ceid=US:en", "official": False, "max_entrees": 100, "lang": "en"},
    {"id": "engadget", "name": "Engadget", "url": "https://news.google.com/rss/search?q=site:engadget.com+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=en&gl=US&ceid=US:en", "official": False, "max_entrees": 100, "lang": "en"},
    {"id": "pushsquare", "name": "Push Square", "url": "https://news.google.com/rss/search?q=site:pushsquare.com+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=en&gl=US&ceid=US:en", "official": False, "max_entrees": 100, "lang": "en"},
    {"id": "schreier", "name": "Jason Schreier", "url": "https://news.google.com/rss/search?q=%22Jason+Schreier%22+(Rockstar+OR+%22Take-Two%22+OR+%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=en&gl=US&ceid=US:en", "official": False, "max_entrees": 100, "lang": "en"},

    # ------------------------------------------------------------------
    # Sources ajoutées le 15/09/2026, en remplacement des trois retirées
    # le même jour (VG247, Xbox Wire, Ars Technica).
    #
    # Toutes les trois sont des flux RSS NATIFS, et c'est le point : les
    # trois sources retirées étaient des recherches Google News
    # `site:domaine`, qui classent par PERTINENCE et resservent donc
    # indéfiniment la couverture historique d'un média. Un flux natif est
    # chronologique — quand le site publie, l'article arrive en tête, point.
    # C'est la leçon de VG247 appliquée à l'endroit.
    #
    # Chacune a été sondée depuis un runner GitHub (workflow sonde.yml),
    # avec le même agent utilisateur et le même filtre que le robot. Ce que
    # la sonde a répondu, le 15/09/2026 :
    #
    #   rockstaractu  20 entrées, 9 retenues, plus récente 11 j
    #   tweaktown     15 entrées, 2 retenues, plus récente le jour même
    #   dexerto-fr    50 entrées, 2 retenues, plus récente 4 j
    #
    # Neuf sur vingt pour Rockstar Actu : le meilleur ratio de toute la
    # liste. C'est un média 100 % Rockstar, comme RockstarMag — il n'y en
    # avait qu'un seul en français, pour un sujet qui est le cœur de cette
    # veille.
    #
    # Les trois écartées au même moment, faute de flux : Millenium (404),
    # GTABase (404), Leonidaverse (aucun flux déclaré, même en suivant sa
    # redirection). Aucune n'est exploitable par le robot, quelle que soit
    # sa qualité éditoriale. Clubic a bien un flux mais zéro entrée GTA 6
    # sur ses 50 dernières : écartée pour l'instant, à revoir — son flux
    # étant chronologique, un article sur GTA 6 y arriverait normalement.
    # ------------------------------------------------------------------
    {"id": "rockstaractu", "name": "Rockstar Actu", "url": "https://rockstaractu.com/feed/", "official": False, "lang": "fr"},
    {"id": "dexerto-fr", "name": "Dexerto FR", "url": "https://www.dexerto.fr/feed/", "official": False, "lang": "fr"},
    {"id": "tweaktown", "name": "TweakTown", "url": "https://www.tweaktown.com/feeds/news-mf.xml", "official": False, "lang": "en"},

    # Ajoutée le 15/09/2026 après une sonde de dix candidates dont elle est
    # la SEULE rescapée. 100 entrées, 2 retenues, la plus récente du jour :
    # « Rockstar and IWGB outline arguments at start of tribunal » et
    # « GTA 6 Netflix preview drove more than 100,000 sign-ups ». Procès,
    # syndicats, chiffres d'audience — un angle INDUSTRIE que les 50 autres
    # sources ne couvraient pas, et qui complète le fil investisseurs de
    # Take-Two sans le doubler : celui-ci ne parle que de Take-Two, celle-là
    # parle du secteur qui l'entoure.
    {"id": "gamesindustry", "name": "GamesIndustry.biz", "url": "https://www.gamesindustry.biz/feed", "official": False, "lang": "en"},

    # ------------------------------------------------------------------
    # Ajoutées le 15/09/2026, troisième vague. Sondées, comme les autres.
    #
    # Les deux premières DOUBLENT volontairement une source existante :
    # Journal du Geek et Frandroid sont déjà là, mais par une recherche
    # Google News. Ces flux-ci sont leurs flux NATIFS, restreints au tag
    # « gta-6 », et la sonde les donne bien plus denses :
    #
    #   journaldugeek  30 entrées, 27 retenues, la plus récente du jour
    #   frandroid      15 entrées, 14 retenues, la plus récente à 5 jours
    #
    # Pourquoi doubler au lieu de remplacer. Un flux par tag dépend du
    # balisage du média : si un journaliste oublie le tag, l'article
    # n'existe pas pour le robot, et RIEN ne le signale — la source a
    # simplement l'air calme. Le tri par Google News, lui, ne dépend pas
    # d'eux. Entre perdre un article sans le savoir et payer deux requêtes
    # de plus sur un passage de 50 secondes, le choix est vite fait pour
    # une veille dont le but est de ne rien rater.
    #
    # La déduplication par lien fera le ménage : un article remonté des
    # deux côtés ne comptera qu'une fois. Ce qu'on saura dans une semaine,
    # en comparant, c'est si l'un des deux attrape ce que l'autre manque.
    #
    # La troisième est une RECHERCHE Reddit, pas un fil brut. La nuance
    # est tout : /r/GTA6/new/.rss déverserait les mèmes du subreddit à la
    # journée, alors que search.rss sur r/GamingLeaksAndRumours filtre sur
    # « GTA 6 » et remonte du suivi de fuites — 25 entrées, 12 retenues.
    # C'est le seul moyen propre d'atteindre Reddit, et le seul angle
    # « leak-tracking » de toute la liste.
    # ------------------------------------------------------------------
    # Journal du Geek : ses deux flux directs (tag « gta-6 », ajouté ici, et
    # flux natif, ajouté le 22/09) ont été retirés le 29/12/2026 à la demande
    # d'Antoni : HTTP 403 sur les 30 passages lus. La recherche Google News
    # « Journal du Geek » reste.
    {"id": "frandroid-natif", "name": "Frandroid (tag)", "url": "https://www.frandroid.com/tag/gta-6/feed", "official": False, "lang": "fr"},
    # Reddit « fuites et rumeurs » retirée le 29/12/2026 : muette depuis le 21/11.

    # ------------------------------------------------------------------
    # Sondées le 15/09/2026. Trois ajouts sur quatre candidates, et les
    # deux premières se contredisent — c'est tout l'intérêt de sonder.
    #
    # Destructoid passe par son FLUX NATIF, et seulement lui. Sa page
    # d'accueil répond 403 à un runner GitHub, ce qui donnait l'air d'un
    # site hors de portée ; son flux, lui, répond 200 avec 30 entrées dont
    # une sur GTA 6 datée du jour. À l'inverse, une recherche Google News
    # `site:destructoid.com` ne retient RIEN sur 100 entrées. Sans le flux
    # natif, ce site nous resterait invisible.
    #
    # Dexerto passe par GOOGLE NEWS, et surtout pas par son flux natif.
    # Ce dernier répond bien (50 entrées) mais n'en retient qu'UNE : c'est
    # un flux généraliste esport où GTA 6 se noie. C'est exactement ce qui
    # fait afficher « tarie » à Dexerto FR, ajoutée quelques heures plus
    # tôt. La recherche `site:` en sort 6, dont une du jour.
    #
    # MGG (Millenium) n'a pas de flux natif du tout : /rss et /feed
    # répondent 404, et la page d'accueil ne déclare aucun
    # <link rel="alternate">. Google News en sort 3, la plus fraîche à
    # 4 jours. Modeste, mais on en recevait zéro : sur les 2594 articles
    # du feed, millenium.org n'apparaissait que 3 fois.
    #
    # GTA Base a été SONDÉE ET ÉCARTÉE, alors que c'était la candidate que
    # je plaçais en tête sur sa réputation de fansite Rockstar historique.
    # Pas de flux natif (404 sur /feed/ comme sur /gta-6/news/feed/), et
    # ses 3 résultats Google News sont des pages de guide permanentes —
    # « GTA 6 Map: Full Leonida Map », « Characters Guide », « Cars &
    # Vehicles Database » — re-datées à chaque mise à jour. Elles
    # remonteraient comme des nouveautés sans qu'il se soit rien passé.
    # Une réputation n'est pas une mesure.
    # ------------------------------------------------------------------
    {"id": "destructoid", "name": "Destructoid", "url": "https://www.destructoid.com/feed/", "official": False, "lang": "en"},
    {"id": "dexerto", "name": "Dexerto", "url": "https://news.google.com/rss/search?q=site:dexerto.com+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=en&gl=US&ceid=US:en", "official": False, "max_entrees": 100, "lang": "en"},
    {"id": "mgg", "name": "MGG (Millenium)", "url": "https://news.google.com/rss/search?q=site:millenium.org+(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)&hl=fr&gl=FR&ceid=FR:fr", "official": False, "lang": "fr", "max_entrees": 100},

    # ------------------------------------------------------------------
    # Sondées le 22/09/2026, en cherchant à réduire la dépendance à Google
    # News : 22 des 60 sources passent par news.google.com, et une panne
    # de ce seul domaine en éteindrait un tiers d'un coup.
    #
    # La recherche a surtout CONFIRMÉ les choix déjà en place. Les flux
    # natifs de The Verge, Engadget, Numerama et Push Square répondent tous
    # 200 et ne retiennent RIEN — ce sont des flux généralistes courts (10 à
    # 25 entrées) où GTA 6 ne passe presque jamais. TrueAchievements répond
    # 403, millenium.org/rss.xml répond 404 : ni l'un ni l'autre n'a de flux
    # natif, exactement comme la sonde du 15/09 le disait déjà. Aucune de
    # ces six sources ne bascule.
    #
    # Deux seulement méritaient d'être ajoutées, et elles sont AJOUTÉES,
    # pas substituées — même raison que pour les flux par tag plus haut :
    # un flux maison peut cesser de couvrir un sujet sans que rien le
    # signale, alors qu'une source qui disparaît de Google News, ça se voit.
    #
    #   xboxygen.com/spip.php?page=backend  301 -> /feed, 50 entrées, 3
    #     retenues, la plus récente du jour — contre UN seul article
    #     exclusif en quinze jours par la recherche Google News.
    #   journaldugeek.com/feed/  30 entrées, 1 retenue du jour. Les deux
    #     accès existants à ce média ne rapportent rien : la recherche
    #     Google News n'a rien sorti depuis 22 jours, et le flux par tag
    #     « gta-6 » revient vide — c'est précisément le défaut de balisage
    #     annoncé plus haut, pris sur le fait.
    # ------------------------------------------------------------------
    {"id": "xboxygen-natif", "name": "Xboxygen (flux natif)", "url": "https://www.xboxygen.com/feed", "official": False, "lang": "fr"},

    # ------------------------------------------------------------------
    # Sondée le 22/09/2026, en préparation de l'APRÈS-SORTIE. Toute la
    # liste ci-dessus a été choisie pour couvrir une attente ; une veille
    # de correctifs, de DLC et de GTA Online n'a pas les mêmes bons flux,
    # et il vaut mieux s'en apercevoir maintenant qu'en décembre.
    #
    # Sept candidates sondées, une seule retenue, et c'est le résultat
    # honnête plutôt qu'un score :
    #
    #   rockstargames.com/newswire.rss   HTTP 500, deux fois, sur les deux
    #     formes d'adresse. Le Newswire N'A PAS de flux RSS natif — il
    #     reste couvert par les deux recherches Google News officielles,
    #     qui, elles, répondent.
    #   support.rockstargames.com/rss    aucune réponse (délai dépassé).
    #   gtaforums.com/discover/1.xml     403.
    #   gtabase.com/feed/                404, comme au 15/09.
    #   gtanet.com/feed/                 200 mais 0 retenue sur 10.
    #   r/gtaonline (recherche GTA 6)    200, 2 retenues, la plus récente à
    #     29 jours. Le sujet n'y existe pas encore ; à re-sonder après le
    #     19/11, pas avant.
    #   rockstarintel.com/feed/          9 retenues sur 10, du jour — mais
    #     c'est DÉJÀ une source du fil. La sonde confirme qu'elle va bien,
    #     elle n'ajoute rien.
    #
    # Celle qui reste vise précisément l'angle manquant : les mots
    # « update », « patch », « DLC » et « online » plutôt que « GTA 6 »,
    # qui va de soi sur ce subreddit. 25 entrées, 3 retenues, la plus
    # récente à 4 jours — dont une sur « GTA 6 Online en 2027 ».
    #
    # Une réserve, dite plutôt que tue : c'est la DEUXIÈME source sur
    # reddit.com, et une première sonde groupée s'est fait renvoyer un 429.
    #
    # La suite a donné tort à ce qui était écrit ici. « PER_HOST_LIMIT et
    # HOST_PAUSE espacent déjà les requêtes d'un même domaine » : faux avec
    # deux sources: min(PER_HOST_LIMIT, 2) fait DEUX files d'une source
    # chacune, et HOST_PAUSE ne joue qu'entre deux sources d'une même file.
    # Les deux requêtes Reddit partaient donc à ~0 seconde d'écart, et c'est
    # toujours celle-ci qui tombait (25,25,25,25,0,0,0,0,25 contre 12 sur 12
    # pour l'autre). Corrigé le 22/09/2026 : voir ROTATION_REDDIT, qui les
    # fait se relayer, et USER_AGENT_REDDIT, qui arrête de mentir sur le
    # navigateur. Un 429 laisse toujours la source « muette » et jamais
    # « cassée », donc elle revient seule sans fausse alerte.
    # ------------------------------------------------------------------
    # Reddit « mises à jour et DLC » retirée le 29/12/2026 : muette depuis le 21/11.
    # ------------------------------------------------------------------
    # SIX SOURCES POUR L'APRÈS-SORTIE, ajoutées le 20/10/2026 — et qui ne
    # ramèneront rien avant le 19 novembre.
    #
    # C'est voulu, et c'est le choix d'Antoni entre « maintenant, elles
    # dormiront » et « le 20 novembre ». Les ajouter le soir même
    # supposerait une session ce soir-là ; ajoutées aujourd'hui, elles se
    # remplissent toutes seules sans que personne n'ait rien à faire.
    #
    # POURQUOI DES REQUÊTES ET PAS DES SITES. Les tests et les soluces de
    # GTA 6 paraîtront chez des médias DÉJÀ présents dans cette liste —
    # JVC, Gamekult, IGN France, GameRant y sont tous. Ce qui manque n'est
    # pas le média, c'est l'angle : leur flux général est trié par date et
    # Google News plafonne chaque requête à cent entrées, si bien qu'un
    # test publié un jour à trois cents articles passe sous la ligne de
    # flottaison. C'est exactement la raison d'être des quinze requêtes
    # ciblées déjà en place (gamerant-gnews, schreier, numerama…).
    #
    # Aucun domaine nouveau, donc : aucun risque de 429, aucune sonde à
    # faire, et rien à retirer si ça ne donne rien — une source muette est
    # signalée comme telle par l'audit et ne casse rien.
    #
    # support.rockstargames.com A ÉTÉ ÉCARTÉ, bien que ce soit la source
    # primaire des notes de patch : Google News n'indexe pas les pages
    # d'assistance, la requête aurait donc été vide pour toujours. La
    # couverture presse des notes de patch, elle, passe par gta6-patch-fr.
    {"id": "gta6-tests-fr", "name": "Google News (tests FR)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+(test+OR+critique+OR+%22notre+avis%22+OR+not%C3%A9)&hl=fr&gl=FR&ceid=FR:fr", "official": False, "lang": "fr", "max_entrees": 100},
    {"id": "gta6-tests-en", "name": "Google News (reviews EN)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+(review+OR+reviewed+OR+verdict+OR+%22review+score%22)&hl=en&gl=US&ceid=US:en", "official": False, "lang": "en", "max_entrees": 100},
    {"id": "gta6-guides-fr", "name": "Google News (soluces FR)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+(soluce+OR+guide+OR+astuce+OR+astuces)&hl=fr&gl=FR&ceid=FR:fr", "official": False, "lang": "fr", "max_entrees": 100},
    {"id": "gta6-guides-en", "name": "Google News (guides EN)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+(guide+OR+walkthrough+OR+%22how+to%22+OR+tips)&hl=en&gl=US&ceid=US:en", "official": False, "lang": "en", "max_entrees": 100},
    {"id": "gta6-patch-fr", "name": "Google News (mises à jour)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+(patch+OR+%22mise+%C3%A0+jour%22+OR+correctif+OR+hotfix)&hl=fr&gl=FR&ceid=FR:fr", "official": False, "lang": "fr", "max_entrees": 100},
    # ------------------------------------------------------------------
    # ASSISTANCE ROCKSTAR, et c'est la CORRECTION d'une erreur à moi.
    #
    # Le 20/10/2026 au matin, en ajoutant les six sources de l'après-sortie,
    # j'ai écarté ce domaine en écrivant « Google News n'indexe pas les
    # pages d'assistance, la requête aurait été vide pour toujours ».
    # C'était faux, et le fil le prouvait déjà : cinq articles de
    # support.rockstargames.com y sont, tous marqués officiels, dont
    # « Grand Theft Auto VI Pre-Order Details ». Je l'ai vu le soir même en
    # mesurant tout autre chose.
    #
    # Ils entrent aujourd'hui par rockstar-en (site:rockstargames.com), qui
    # couvre les sous-domaines — mais cette requête est plafonnée à cent
    # entrées comme toutes les autres. Le 19 novembre, le Newswire seul
    # peut la remplir et les notes de patch passeraient dessous. D'où une
    # requête à elle, qui garantit leur place.
    #
    # `official: True` durcit le filtre sur le TITRE seul : les cinq
    # existants portent tous « Grand Theft Auto VI », donc ils passent.
    {"id": "rockstar-support", "name": "Rockstar Assistance (officiel)", "url": "https://news.google.com/rss/search?q=site:support.rockstargames.com&hl=en&gl=US&ceid=US:en", "official": True, "max_entrees": 100, "garder_les_archives": True, "lang": "en",
     # 03/11/2026 : une page « Rockstar Games Service Status » ne nomme aucun jeu et
     # était jetée par le filtre de titre. « service status » SEUL : « title update »
     # laisserait passer les notes de GTA V (« GTAV Title Update 1.73 Notes »), et un
     # titre officiel déclenche une notification Discord.
     "official_keywords_extra": ["service status"]},
    {"id": "gta6-online-en", "name": "Google News (GTA Online 6)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+(online+OR+multiplayer+OR+servers+OR+%22game+mode%22)&hl=en&gl=US&ceid=US:en", "official": False, "lang": "en", "max_entrees": 100},
    {"id": "gta6-patch-en", "name": "Google News (patchs EN)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+(patch+OR+%22patch+notes%22+OR+%22title+update%22+OR+hotfix)&hl=en&gl=US&ceid=US:en", "official": False, "lang": "en", "max_entrees": 100},
    {"id": "gta6-serveurs-en", "name": "Google News (serveurs EN)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+(outage+OR+%22servers+down%22+OR+%22server+status%22+OR+maintenance+OR+%22server+issues%22)&hl=en&gl=US&ceid=US:en", "official": False, "lang": "en", "max_entrees": 100},
    {"id": "gta6-serveurs-fr", "name": "Google News (serveurs FR)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+(panne+OR+%22serveurs%22+OR+maintenance+OR+%22serveurs+HS%22)&hl=fr&gl=FR&ceid=FR:fr", "official": False, "lang": "fr", "max_entrees": 100},
    {"id": "gta6-streamers-en", "name": "Google News (streamers EN)", "url": "https://news.google.com/rss/search?q=(%22GTA+6%22+OR+%22GTA6%22+OR+%22GTA+VI%22+OR+%22GTAVI%22+OR+%22Grand+Theft+Auto+6%22+OR+%22Grand+Theft+Auto+VI%22)+(Twitch+OR+Kick+OR+streamer+OR+streamers)&hl=en&gl=US&ceid=US:en", "official": False, "lang": "en", "max_entrees": 100},
]

# Vidéos trop anciennes pour le flux de leur chaîne.
#
# Le flux Atom d'une chaîne YouTube ne porte que 15 entrées et ne pagine
# pas : tout ce qui précède est hors de portée du robot, définitivement.
# Les deux bandes-annonces de GTA 6 comptent trop pour qu'on les laisse
# manquer sous prétexte que Rockstar a publié quinze vidéos depuis.
#
# CHAQUE CHAMP VIENT D'UNE MESURE, jamais de mémoire. Les titres sortent
# de `--video` (oEmbed, lancé depuis un runner) ; les vignettes se
# déduisent de l'identifiant ; les dates ont été lues sur les fiches
# YouTube elles-mêmes. Deux tentatives automatiques les avaient données
# fausses — « 2 days ago » pour une vidéo de 2025, puis un dateCreated de
# 2026 — parce que la page servie à un serveur n'est pas celle d'un
# navigateur. Une date approximative rangerait la vidéo au mauvais endroit
# du fil et plus rien ne viendrait la corriger.
#
# Midi UTC quand seul le jour est connu : à minuit, un décalage horaire
# ferait afficher la veille.
VIDEOS_ARCHIVEES = [
    {"source": "rockstar-youtube", "video": "QdBZY2fkU-0",
     "title": "Grand Theft Auto VI Trailer 1",
     "date": "2023-12-05T12:00:00+00:00"},
    {"source": "rockstar-youtube", "video": "VQRLujxTm3c",
     "title": "Grand Theft Auto VI Trailer 2",
     "date": "2025-05-06T12:00:00+00:00"},
    {"source": "rockstar-youtube", "video": "tJbzMqJGH4k",
     "title": "Grand Theft Auto VI: An Extended Look",
     "date": "2026-08-27T18:00:48-07:00"},
]

# Les 35 mots-clés du filtre : un article entre si son TITRE ou sa
# DESCRIPTION en contient au moins un. Le lien n'est pas lu.
#
# matches_keywords fait `k in texte` — une SOUS-CHAÎNE, pas un mot. D'où les
# deux coupes qui ont mené la liste fournie au départ (139 termes) jusqu'ici,
# chacune rejouée sur le fil entier avant d'être appliquée, à verdict
# identique article par article :
#   139 → 42  97 termes inatteignables : dès que « gta 6 » correspond,
#             « gta 6 news » ou « gta 6 trailer » ne peuvent rien prendre
#             de plus. test_filtre_par_mots_cles() empêche la liste de
#             regonfler de cette façon.
#    42 → 35  7 formes d'URL (« gta-6 », « gta_vi », « taketwo »…) : 2110
#             liens, zéro titre. On écrit « GTA 6 » dans une phrase.
#
# Quinze mots n'attrapent rien aujourd'hui (« gta sequel », « cyber leak »,
# « rockstar san diego ») et sont gardés volontairement : plausibles dans un
# titre à venir, sans risque de faux positif.
#
# Cette liste est dupliquée dans DEFAULT_FEEDS (docs/index.html) pour le mode
# de secours ; check_sources_sync.py fait échouer la CI si les deux divergent.
KEYWORDS = [
    "gta 6", "gta vi", "gta6", "gtavi", "grand theft auto vi", "grand theft auto 6", "gtaonline6", "rockstar next game", "rockstar new game", "rockstar upcoming game", "next gta", "new gta", "future gta", "upcoming gta", "gta next", "grand theft auto next", "gta sixth game", "gta sequel", "vice city", "vicecity", "leonida", "cyberleek", "cyber leak", "cyberleak", "take-two", "take two", "rockstar games", "rockstar north", "rockstar san diego", "rockstargames", "rockstar studio", "rockstar dev", "lucia caminos", "jason duval", "gta online 2"
]
# Nom affiché -> identifiant. Les articles portent le NOM de leur source,
# le journal de santé son ID : sans cette table, on ne peut pas confronter
# les deux.
FEEDS_PAR_NOM = {f["name"]: f["id"] for f in FEEDS}

OFFICIAL_KEYWORDS = ["gta 6", "gta vi", "gta6", "gtavi", "grand theft auto vi", "grand theft auto 6"]

# Domaines dont un lien peut porter le statut « officiel ». Les flux dits
# officiels sont en réalité des recherches Google News sur un domaine : elles
# remontent aussi des articles TIERS qui mentionnent ce domaine, d'où cette
# vérification sur le lien réellement décodé.
#
# Une source peut déclarer sa propre liste via "official_domains" — c'est le
# cas de la chaîne YouTube de Rockstar, dont les liens pointent
# légitimement vers youtube.com et perdraient sinon leur statut officiel à
# chaque passage.
OFFICIAL_DOMAINS = ("rockstargames.com", "take2games.com")


def domaines_officiels(feed):
    return tuple(feed.get("official_domains") or OFFICIAL_DOMAINS)


def mots_cles_officiels(feed):
    """Mots-clés du filtre officiel, plus ceux que la source ajoute.

    La source déclare un SUPPLÉMENT, pas une liste complète : recopier les
    six mots-clés de base dans une entrée de FEEDS les ferait diverger au
    premier ajustement. Et FEEDS est défini avant OFFICIAL_KEYWORDS, donc
    une entrée ne peut de toute façon pas y faire référence.
    """
    return OFFICIAL_KEYWORDS + list(feed.get("official_keywords_extra") or [])


# Sous-domaines d'un domaine officiel dont le contenu n'est PAS publié par
# l'éditeur. Social Club héberge les créations des joueurs : le 22/09/2026,
# « Follow affmalyt on yt by DEV_GTA6 », une course GTA Online faite par un
# joueur, est entrée dans l'onglet Rockstar comme publication officielle —
# et une publication officielle déclenche une notification.
DOMAINES_NON_OFFICIELS = ("socialclub.rockstargames.com",)


def sur_domaine(url, domaines):
    """Le lien est-il sur l'un de ces domaines, ou sur un de leurs sous-domaines ?

    Comparaison STRICTE, sur le nom d'hôte. Jusqu'au 23/09/2026 on cherchait
    le domaine n'importe où dans `netloc` : « faux-rockstargames.com »,
    « rockstargames.com.arnaque.net » ou « rockstargames.com@arnaque.net »
    passaient pour officiels. Aucun article ne l'avait exploité — vérifié sur
    le fil et l'archive entiers avant la correction —, mais un faux officiel
    part en notification.
    """
    try:
        hote = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(hote == d or hote.endswith("." + d) for d in domaines)


def lien_officiel(url, domaines):
    if sur_domaine(url, DOMAINES_NON_OFFICIELS):
        return False
    return sur_domaine(url, domaines)


# Le site de Rockstar publie chaque article dans plusieurs langues, avec le
# même identifiant (/newswire/article/7599a881942544/… en anglais, sous /de/
# en allemand, sous /mx/ en espagnol du Mexique). Antoni suit l'anglais et le
# français ; les autres langues faisaient apparaître la même annonce plusieurs
# fois.
#
# Liste EXPLICITE, tirée des liens réellement vus dans tout l'historique du
# dépôt — le site lui-même est inaccessible d'ici. Surtout pas « deux
# lettres » : /VI/, les pages du jeu, se lirait comme le vietnamien. Une
# langue qui apparaîtrait plus tard est signalée par audit_donnees.py, pour
# être ajoutée ici en connaissance de cause.
#
# C'est exactement ce qui s'est passé le 09/10/2026 : l'audit a signalé
# /it/ et /es/, et br, it, es rejoignent la liste. Relevé sur le fil ET
# l'archive avant de décider :
#
#     /fr/ : 34   gardé — Antoni lit le français
#     /VI/ : 16   GARDÉ, ce n'est PAS une langue (voir ci-dessus)
#     /it/ :  2   écarté
#     /br/ :  2   écarté
#     /es/ :  2   écarté
#     /ru/ :  1   écarté — apparu le 09/10 PENDANT ce changement
#     /zh/ :  1   écarté — signalé par l'audit le 13/10, quatre jours après
#
# Et la raison d'écarter, mesurée : 10 des 12 articles du Newswire présents
# dans l'historique y sont en PLUSIEURS langues. L'annonce des stations de
# radio (o3982oa93a23k4) y figure maintenant SIX fois — en, fr, es, br, ru,
# zh. La cinquième est arrivée pendant l'écriture de ce commentaire le
# 09/10, la sixième quatre jours plus tard, ce qui dit assez que ce n'est
# pas une projection pour novembre mais le rythme réel du fil. Chaque
# nouvelle langue coûte exactement une ligne ici, parce que l'audit la
# nomme avant qu'elle ne fasse du bruit.
#
# CE QUE ÇA COÛTE, dit ici parce que ce n'est pas nul : la page boutique
# du vinyle (store.rockstargames.com/it/…/buy-gta-vi-album-standard-vinyl)
# n'a AUCUN équivalent en ou fr dans le fil. Elle part. C'est un article
# perdu contre trois doublons retirés, et le choix est assumé.
#
# L'exclusion s'applique aussi à l'archive, via le `exclure=` passé à
# archiver() : ces liens disparaissent du fil ET des mois déjà rangés.
LANGUES_ROCKSTAR_ECARTEES = ("br", "de", "es", "it", "mx", "ru", "zh")


# Les plateformes d'échange de cryptomonnaies publient une page de cours
# par jeton, et un jeton nommé « RICH OFF GTA 6 » suffit à faire entrer
# Coinbase, OKX et Binance dans un fil d'actualité de jeu vidéo. Quatre
# articles au 06/10/2026, et il y en aura d'autres : la spéculation sur le
# nom d'un jeu s'intensifie à l'approche de sa sortie.
#
# LE FILTRE EST SUR LE DOMAINE, ET SEULEMENT SUR LUI. Mon premier réflexe
# avait été d'écarter les titres contenant « price », « charts » ou
# « marketcap ». Mesuré avant de l'écrire : 43 titres du fil les
# contiennent, dont 41 parfaitement légitimes — le prix de GTA 6 à 80 $, le
# coffret à 400 $, les audiences Netflix. Le filtre par mots-clés aurait
# supprimé l'un des sujets les plus chauds du moment.
#
# Une bourse ne publie jamais d'article de jeu vidéo : le domaine ne se
# trompe pas, là où le vocabulaire se trompait quarante et une fois.
BOURSES_CRYPTO = ("coinbase.com", "okx.com", "binance.com", "coinmarketcap.com",
                  "coingecko.com", "kucoin.com", "bybit.com", "crypto.com",
                  "gate.io", "mexc.com", "bitget.com", "kraken.com")


def page_de_cotation_crypto(url):
    """Une page de cours de jeton, qui n'a rien d'un article."""
    return sur_domaine(url or "", BOURSES_CRYPTO)


def page_rockstar_hors_langue(url):
    """Une page du site de Rockstar dans une langue qu'on ne suit pas."""
    if not sur_domaine(url, ("rockstargames.com",)):
        return False
    try:
        segments = [s for s in urlparse(url).path.split("/") if s]
    except Exception:
        return False
    return bool(segments) and segments[0].lower() in LANGUES_ROCKSTAR_ECARTEES


# Domaine de Rockstar Mag. Même logique que pour les domaines officiels : ce
# qui compte est QUI PUBLIE, pas qui a trouvé l'article.
ROCKSTARMAG_DOMAINS = ("rockstarmag.fr",)


def statut_officiel(url, feed=None):
    """Un article est officiel s'il est PUBLIÉ par Rockstar ou Take-Two.

    Deux chemins, parce qu'il y a deux façons de tomber dessus :

    - le lien est sur un domaine officiel, quelle que soit la source qui l'a
      remonté. Sans ce cas, un article du Newswire trouvé par Google News
      atterrissait dans « Non Rockstar » alors que son lien est
      irréprochable — et comme la déduplication garde le premier trouvé, le
      même article changeait d'onglet selon le flux qui gagnait la course ;
    - la source est déclarée officielle ET le lien confirme SES domaines.
      Ce second cas existe pour la chaîne YouTube de Rockstar, dont les
      liens pointent légitimement vers youtube.com : ce domaine ne peut pas
      entrer dans la liste globale, sinon n'importe quelle vidéo deviendrait
      officielle.
    """
    if lien_officiel(url, OFFICIAL_DOMAINS):
        return True
    if feed and feed.get("official") and lien_officiel(url, domaines_officiels(feed)):
        return True
    return False


def statut_rockstarmag(url, feed=None):
    """Même principe : le domaine prime, la déclaration de source complète.

    La déclaration reste utile pour les liens que le flux RSS ne fait pas
    pointer directement sur le site (redirections, agrégateurs).
    """
    if lien_officiel(url, ROCKSTARMAG_DOMAINS):
        return True
    return bool(feed and feed.get("rockstarmag"))
# Deux titres au-dessus de ce score sont le même article.
#
# 0,75 jusqu'au 06/10/2026, et c'était un cran trop strict. En comparant
# tous les titres du fil deux à deux, 307 paires d'articles de SOURCES
# DIFFÉRENTES se ressemblaient sans être fusionnées — et les huit plus
# proches, toutes la même actualité, étaient groupées entre 0,743 et 0,747.
# Pas une dispersion : un mur, juste sous le seuil.
#
# L'ABAISSEMENT A ÉTÉ VÉRIFIÉ PAR REJEU, pas par raisonnement — le journal
# (JOURNAL.md) le demandait déjà. La passe de fusion a été rejouée sur le fil (3 248
# articles) et sur l'archive entière (3 637) à chaque seuil, et les
# fusions SUPPLÉMENTAIRES ont été lues une par une :
#
#     0,74   +5 fusions
#     0,73   +9
#     0,72  +13 sur le fil, +15 sur l'archive
#
# Les 28 sont de vrais doublons, sans exception : le coffret à 400 $ chez
# cinq médias, le teasing Spotify en français et en anglais, les 4,1
# millions d'écoutes de l'album, la blague de Steven Adams sur la NBA, la
# carte « deux fois plus grande ». Aucune fusion abusive.
#
# On s'arrête à 0,72 et pas plus bas : c'est la limite de ce qui a été
# RELU. En dessous, je ne saurais plus dire.
SIMILARITY_THRESHOLD = 0.72


def matches_keywords(text, keywords):
    text_low = text.lower()
    return any(k in text_low for k in keywords)


def _decode_une_tentative(url):
    """Une tentative de décodage : (lien décodé ou None, résultat du décodeur, codes HTTP vus)."""
    statuts, resultat = [], None
    try:
        # GoogleDecoder et non gnewsdecoder (qui n'en est qu'une enveloppe) :
        # le crochet « response » note les codes HTTP vus, seul moyen de
        # distinguer un 429 d'une page sans signature (02/12/2026).
        with GoogleDecoder(timeout=10.0) as decodeur:
            decodeur.client.event_hooks["response"].append(lambda r: statuts.append(r.status_code))
            resultat = decodeur.decode_google_news_url(url, interval=1)
        # googlenewsdecoder 0.2.1 renvoie {"success": ..., "decoded_url"} ;
        # 0.1.7 renvoyait {"status": ...}. Les deux sont lues : ne tester
        # que la nouvelle clé rendrait un retour en arrière aussi muet que
        # la panne qu'on vient de corriger. Le décodage a continué d'échouer
        # à 100 % après la montée de version du 05/10/2026 pour cette seule
        # raison — la clé lue n'existait plus.
        if (resultat.get("success") or resultat.get("status")) and resultat.get("decoded_url"):
            return resultat["decoded_url"], resultat, statuts
    except Exception as e:
        resultat = None
        print(f"  [decode] échec pour {url[:60]}... : {e}")
    return None, resultat, statuts


def decode_google_news_link(url):
    """Résout le vrai lien d'article derrière un lien news.google.com."""
    if not HAS_DECODER or "news.google.com" not in url:
        return url
    # Le plafond est global : plusieurs flux Google News peuvent être
    # traités en parallèle, mais jamais plus de DECODE_WORKERS
    # décodages en vol au même instant.
    global _DECODE_429_DE_SUITE
    with _DECODE_SEMA:
        with _DECODE_ECHECS_LOCK:
            if _DECODE_429_DE_SUITE >= SEUIL_429_DE_SUITE:
                _DECODE_SAUTES.add(url)
                return url
        vrai, resultat, statuts = _decode_une_tentative(url)
        if vrai is None and cause_echec_decodage(resultat, statuts) == "429":
            time.sleep(DECODE_PAUSE_429)
            vrai, resultat, statuts = _decode_une_tentative(url)
        # Compté sous le plafond global : le lien suivant doit voir ce résultat.
        with _DECODE_ECHECS_LOCK:
            if vrai is None and cause_echec_decodage(resultat, statuts) == "429":
                _DECODE_429_DE_SUITE += 1
            elif _DECODE_429_DE_SUITE < SEUIL_429_DE_SUITE:
                # Une autre réponse casse la série ; une fois ouvert, le
                # circuit ne se referme pas (un fil encore en vol ne compte plus).
                _DECODE_429_DE_SUITE = 0
    if vrai is not None:
        return vrai
    # Échec : on note POURQUOI (celui de la dernière tentative), sans changer
    # ce qui est rendu (le lien d'origine).
    cause = cause_echec_decodage(resultat, statuts)
    with _DECODE_ECHECS_LOCK:
        _DECODE_CAUSES[cause] = _DECODE_CAUSES.get(cause, 0) + 1
    return url


# Identifiant d'une vidéo YouTube, dans les différentes formes d'URL que
# le flux ou une redirection peuvent produire.
_ID_YOUTUBE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:[^#]*&)?v=|embed/|v/|shorts/)"
    r"|youtu\.be/)([A-Za-z0-9_-]{11})")


def vignette_youtube(url):
    """Miniature déduite de l'identifiant de la vidéo, sans appel réseau.

    Filet de sécurité pour les deux chaînes YouTube : même si le flux
    cessait un jour de fournir media:thumbnail, l'adresse reste calculable
    à partir du lien. Zéro requête, et rien à maintenir.

    hqdefault et non maxresdefault : la première existe pour toute vidéo
    publiée, la seconde manque sur les vidéos de faible définition — et une
    vignette absente est exactement ce qu'on cherche à corriger.
    """
    trouve = _ID_YOUTUBE.search(url or "")
    return f"https://i.ytimg.com/vi/{trouve.group(1)}/hqdefault.jpg" if trouve else None


def _media_est_une_image(media):
    """Vrai tant que rien n'indique que ce média N'EST PAS une image.

    Prudence délibérée. Beaucoup de flux ne déclarent ni `medium` ni
    `type`, et leurs URL n'ont pas d'extension : les CDN de Clubic, du
    Jerusalem Post ou d'Unsplash servent de vraies images depuis des
    chemins sans .jpg. Rejeter par défaut ferait perdre des dizaines de
    vignettes valides. On n'écarte donc que ce qui s'annonce explicitement
    comme autre chose qu'une image.
    """
    medium = (media.get("medium") or "").lower()
    if medium:
        return medium == "image"
    type_mime = (media.get("type") or "").lower()
    if type_mime:
        return type_mime.startswith("image/")
    return True


def image_du_flux(entry):
    """Miniature fournie par le flux lui-même, si elle en est vraiment une.

    L'ordre compte, et l'ancien était faux pour YouTube. Son flux Atom
    fournit les deux : un media:thumbnail — la vraie vignette — et un
    media:content qui est l'ancienne URL du lecteur Flash
    (/v/{id}?version=3, type application/x-shockwave-flash). Comme
    media:content était pris en premier sans vérifier ce qu'il annonçait,
    les 17 vidéos du fil enregistraient une adresse qui n'est pas une
    image. L'app masque une image cassée (onerror), donc elles
    s'affichaient simplement sans vignette, sans le moindre signal.
    """
    for media in (getattr(entry, "media_content", None) or []):
        if _media_est_une_image(media) and media.get("url"):
            return media["url"]
    for media in (getattr(entry, "media_thumbnail", None) or []):
        if media.get("url"):
            return media["url"]
    return None


# ---------------------------------------------------------------------------
# MESURE (27/10/2026, spec : tasks/spec-og-description.md) : combien d'articles
# sans résumé en trouveraient un dans la balise og:description de leur page ?
#
# 85,5 % des résumés sont vides (2 746 articles sur 3 210), donc le bouton
# d'aperçu n'existe que sur 14,5 % des cartes. On ne décide RIEN avant d'avoir
# le chiffre : cette mesure ne stocke aucun texte, ne change aucun champ de
# feed.json, et ne laisse dans le journal que des NOMBRES par source.
#
# Le robot ne télécharge la page d'un article que pour lui trouver une image
# (~15 par jour sur 113 articles entrés en 24 h). Les ~84 autres articles sans
# résumé n'ont jamais leur page lue : un échantillon plafonné les complète.
PLAFOND_ECHANTILLON_DESCRIPTION = 8
_MESURES_PAGES = {}
_VERROU_MESURES = threading.Lock()


def mesure_description(soup):
    """Ce que dit la page de sa description — la LONGUEUR, jamais le texte.

    og:description d'abord, puis la balise `description` ordinaire, puis celle
    de Twitter : c'est l'ordre dans lequel un site la renseigne le plus souvent.
    """
    for attrs in ({"property": "og:description"}, {"name": "description"},
                  {"name": "twitter:description"}):
        tag = soup.find("meta", attrs=attrs)
        texte = (tag.get("content") or "").strip() if tag else ""
        if texte:
            return {"etat": "presente", "longueur": len(texte)}
    return {"etat": "absente", "longueur": 0}


def noter_mesure(url, mesure):
    with _VERROU_MESURES:
        _MESURES_PAGES[url] = mesure


def mesure_page(url, timeout=8):
    """Lit la page d'un article pour la seule mesure. Même agent, même délai."""
    try:
        resp = requests.get(url, timeout=timeout,
                            headers={"User-Agent": agent_pour(url)})
        resp.raise_for_status()
        noter_mesure(url, mesure_description(BeautifulSoup(resp.text, "html.parser")))
    except Exception:
        noter_mesure(url, {"etat": "refusee", "longueur": 0})


def echantillonne_descriptions(items, plafond=PLAFOND_ECHANTILLON_DESCRIPTION):
    """Lit au plus `plafond` pages d'articles sans résumé, qui n'ont pas déjà
    été lues pour leur image. Renvoie le nombre de pages lues."""
    a_lire = [i["link"] for i in items
              if not i.get("description") and i.get("image") and i.get("link")
              and i["link"] not in _MESURES_PAGES][:plafond]
    if not a_lire:
        return 0
    with ThreadPoolExecutor(max_workers=IMAGE_WORKERS) as executor:
        list(executor.map(mesure_page, a_lire))
    return len(a_lire)


def rapport_descriptions(items):
    """Une ligne de synthèse, puis une ligne JSON lisible dans le journal.

    Seuls comptent les articles SANS résumé : c'est la question posée. Aucun
    texte de page n'est conservé, seulement des comptes et des longueurs.
    """
    par_source = {}
    for item in items:
        mesure = _MESURES_PAGES.get(item.get("link"))
        if not mesure or item.get("description"):
            continue
        r = par_source.setdefault(item.get("source") or "?",
                                  {"presente": 0, "absente": 0, "refusee": 0, "longueurs": []})
        r[mesure["etat"]] += 1
        if mesure["etat"] == "presente":
            r["longueurs"].append(mesure["longueur"])
    if not par_source:
        return None
    total = {e: sum(r[e] for r in par_source.values()) for e in ("presente", "absente", "refusee")}
    print(f"\n[og:description] mesure — {sum(total.values())} page(s) d'articles sans résumé : "
          f"{total['presente']} avec description, {total['absente']} sans, "
          f"{total['refusee']} refusée(s)")
    print("[og:description] " + json.dumps(
        {"par_source": par_source, "total": total}, ensure_ascii=False, sort_keys=True))
    return par_source


def fetch_og_image(url, timeout=8):
    """Récupère l'image de prévisualisation (og:image) d'une vraie page article."""
    try:
        resp = requests.get(url, timeout=timeout,
                            headers={"User-Agent": agent_pour(url)})
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        # La page est DÉJÀ lue : la mesure ne coûte aucune requête de plus.
        noter_mesure(url, mesure_description(soup))
        tag = soup.find("meta", property="og:image") or soup.find("meta", attrs={"name": "twitter:image"})
        if tag and tag.get("content"):
            return tag["content"]
        # La page a répondu correctement mais n'a aucune balise d'image
        # exploitable — vraie limite du site, pas une erreur réseau.
        print(f"  [og:image] aucune balise og:image/twitter:image sur {url[:60]}...")
    except Exception as e:
        noter_mesure(url, {"etat": "refusee", "longueur": 0})
        print(f"  [og:image] échec pour {url[:60]}... : {e}")
    return None


def normalize_title(title):
    """Nettoie un titre pour la comparaison de similarité (retire ponctuation, minuscules)."""
    return re.sub(r"[^\w\s]", "", title.lower()).strip()


def _sans_nombres(titre):
    return re.sub(r"\s+", " ", re.sub(r"\d+", "", normalize_title(titre))).strip()


# Mots présents dans presque TOUS les titres du fil : ils ne distinguent
# rien, et les compter fait ressembler entre eux des articles qui n'ont
# rien à voir. Le nom du jeu sous ses graphies courantes, et le nom du
# studio qui sert de suffixe à quantité de pages (« … - Rockstar Games »).
#
# Volontairement court. Chaque mot retiré rapproche TOUS les titres entre
# eux ; une liste bavarde ferait fusionner des articles distincts.
_MOTS_SANS_VALEUR = {"grand", "theft", "auto", "vi", "6", "gta", "gta6",
                     "gtavi", "rockstar", "games"}


# Le segment final « … - Kotaku », « … | IGN France », « … - Rockstar
# Games » : 60 % des titres du fil en portent un. C'est le nom du média,
# pas le sujet, et il fait diverger deux reprises du même article.
_SUFFIXE_MEDIA = re.compile(r"\s+[-–—|]\s+([^-–—|]{2,28})$")

# Un titre peut finir par autre chose qu'un nom de média : « GTA 6 : UN
# LARGE APERÇU - ON DÉCOUVRE CELA ENSEMBLE ! ». Couper à l'aveugle ces
# suffixes-là a fait PERDRE 2 fusions justes sur les 500 derniers titres.
# On ne coupe donc qu'un suffixe qui REVIENT : un nom de média apparaît des
# dizaines de fois dans l'historique (mashable 30, kotaku 28, ign france
# 21…), la fin d'un vrai titre n'apparaît qu'une fois. La liste s'apprend
# donc toute seule sur le fil, et accueille sans rien coder les sources
# ajoutées plus tard.
SUFFIXE_MEDIA_MINIMUM = 3

# Sauf ceux-là, qui sont AUSSI des mots du jeu. « Vice » est un média
# (vice.com, 10 titres) mais Vice City est la ville de GTA 6 : un titre
# finissant par « - Vice City » doit rester entier.
_SUFFIXES_PROTEGES = {"vice city", "vice city fm"}

# Appris au chargement de l'historique par memorise_suffixes_medias().
# Vide par défaut : sans historique on ne coupe rien, ce qui est le
# comportement d'avant.
_SUFFIXES_MEDIAS = frozenset()


def apprend_suffixes_medias(items, minimum=SUFFIXE_MEDIA_MINIMUM):
    """Les fins de titre assez fréquentes pour être des noms de média."""
    vus = {}
    for item in items:
        trouve = _SUFFIXE_MEDIA.search(item.get("title") or "")
        if trouve:
            cle = normalize_title(trouve.group(1))
            if cle and cle not in _SUFFIXES_PROTEGES:
                vus[cle] = vus.get(cle, 0) + 1
    return frozenset(cle for cle, n in vus.items() if n >= minimum)


def memorise_suffixes_medias(items, minimum=SUFFIXE_MEDIA_MINIMUM):
    """Apprend la liste et la retient pour toutes les comparaisons du run."""
    global _SUFFIXES_MEDIAS
    _SUFFIXES_MEDIAS = apprend_suffixes_medias(items, minimum)
    return _SUFFIXES_MEDIAS


# Un segment final qui est un NOM DE DOMAINE nu : « suncommercial.com »,
# « newscentermaine.com », « criticalhit.net ». Il est coupé sans attendre
# de l'avoir vu trois fois, parce qu'un vrai bout de titre ne se termine
# jamais par un domaine seul — le risque de couper du sens est nul.
#
# C'EST LE CAS DES DÉPÊCHES D'AGENCE, et c'est pour elles que cette règle
# existe. Une dépêche AP ou Reuters est reprise par des dizaines de petits
# titres qui n'apparaissent qu'une fois chacun dans le fil : le seuil
# d'apprentissage de SUFFIXE_MEDIA_MINIMUM ne les atteint jamais, donc leur
# nom restait dans le titre comparé et faisait diverger deux copies du même
# article. Mesuré le 06/10/2026 : « Could GTA VI bring back casinos? » vu
# chez trois journaux locaux ratait la fusion à 0,747 contre un seuil de
# 0,75, uniquement à cause de ça.
#
# Gain mesuré sur le fil réel : 22 paires rapprochées -> 43, et AUCUN titre
# réduit à moins de deux mots de plus qu'avant.
_SUFFIXE_DOMAINE = re.compile(
    r"^[\w.-]+\.(com|fr|net|org|io|co|ca|ch|be|tv|news|gg|info)$", re.I)


def sans_suffixe_media(titre):
    """Le titre sans son « - Nom du média » final, s'il en a un de reconnu.

    Deux façons de le reconnaître, et pas une seule :

    - il a été APPRIS sur l'historique (vu au moins SUFFIXE_MEDIA_MINIMUM
      fois). C'est la règle d'origine, prudente par construction ;
    - il est un nom de DOMAINE nu, auquel cas la fréquence n'a pas à entrer
      en jeu — voir _SUFFIXE_DOMAINE.

    Ce qui a été ESSAYÉ ET REFUSÉ : couper tout segment final, sans
    condition. Il en ressort 60 paires au lieu de 43, mais sur les 618
    segments vus une seule fois, cinq sont du vrai contenu :

        « GTA 6 cars - all 89 confirmed vehicles »  -> « GTA 6 cars »
        « GTA 6 - La collector en images »          -> « GTA 6 »
        « Cover Reveal – Grand Theft Auto VI »      -> « Cover Reveal »
        « DualSense PS5 – Édition spéciale GTA 6 »  -> la manette
        « GTA 6 : UN LARGE APERÇU - ON DÉCOUVRE CELA ENSEMBLE ! »

    Le dernier est le plus parlant : c'est la série de RockstarMag que
    titres_dune_meme_serie existe justement pour tenir séparée. Couper ce
    suffixe rendrait ses trois épisodes identiques et désarmerait le
    garde-fou. Le minimum d'apprentissage est là pour ça.
    """
    trouve = _SUFFIXE_MEDIA.search(titre or "")
    if not trouve:
        return titre
    segment = trouve.group(1).strip()
    if normalize_title(segment) in _SUFFIXES_PROTEGES:
        return titre
    if (normalize_title(segment) in _SUFFIXES_MEDIAS
            or _SUFFIXE_DOMAINE.match(segment)):
        return titre[:trouve.start()]
    return titre


def titre_comparable(titre):
    """Le titre débarrassé de ce que tous les articles ont en commun.

    Comparer les titres entiers donnait un score trompeur dans les deux
    sens, mesuré sur les 500 articles les plus récents :

    - « Grand Theft Auto VI - Rockstar Games » n'est QUE le nom du jeu et
      celui du studio. Il atteignait 0,750 avec « … Trailer 1 » — pile le
      seuil — et se comportait en aimant. Le 30/08/2026 il a absorbé le
      Trailer 1 et fait PERDRE le Trailer 2 derrière lui. Nettoyé, il ne
      reste rien de ce titre : il ne peut plus rien attirer.

    - à l'inverse, « 20+ New GTA 6 Screenshots Released » et « New Grand
      Theft Auto 6 Screenshots Revealed » restaient sous le seuil (0,71)
      parce que les deux graphies du nom du jeu comptaient comme une
      différence. C'est le MÊME article, montré deux fois dans le fil.

    Nettoyage : 14 paires rapprochées contre 9, sur les mêmes 500 titres.

    S'y ajoute le retrait du « - Nom du média » final (voir
    sans_suffixe_media) : 7 paires de plus, aucune perdue, sur ces mêmes
    500 titres — quatre reprises du même article y étaient affichées
    séparément parce que seul le suffixe les distinguait.
    """
    return " ".join(m for m in normalize_title(sans_suffixe_media(titre)).split()
                    if m not in _MOTS_SANS_VALEUR)


def titres_dune_meme_serie(a, b):
    """Deux titres identiques À LEUR NUMÉRO PRÈS — donc deux contenus distincts.

    « Grand Theft Auto VI Trailer 1 » et « Grand Theft Auto VI Trailer 2 »
    se ressemblent à 0,966 : très au-dessus de n'importe quel seuil
    raisonnable, alors que ce sont deux vidéos différentes séparées d'un an
    et demi. Le numéro EST l'information qui les distingue, et c'est le seul
    endroit d'un titre où un caractère de différence change tout.

    Constaté en versant les bandes-annonces dans l'historique : le Trailer 2
    disparaissait, absorbé par le Trailer 1, et se retrouvait crédité comme
    « autre source » de celui-ci — un lien qui emmène le lecteur sur un
    autre contenu. Le Trailer 3 sortira avant novembre.

    On préfère ici rater une fusion que d'en faire une fausse : deux cartes
    en double se voient et se corrigent, un article escamoté ne se voit pas.
    """
    # Sur le titre débarrassé du nom du média, comme title_similarity : sans
    # ça, « Trailer 1 » et « Trailer 2 - Rockstar Games » n'étaient PAS vus
    # comme une même série (le suffixe faisait diverger _sans_nombres), et
    # se retrouvaient à 0,889 sans garde-fou. Le Trailer 3 sortira avant
    # novembre et se serait fait absorber par le Trailer 2.
    ta, tb = sans_suffixe_media(a), sans_suffixe_media(b)
    if _sans_nombres(ta) != _sans_nombres(tb):
        return False
    return re.findall(r"\d+", ta) != re.findall(r"\d+", tb)


def title_similarity(a, b):
    """Ressemblance de deux titres, nom du jeu et du studio mis de côté.

    Voir titre_comparable : ces mots-là sont dans presque tous les titres,
    les compter brouille la mesure au lieu de l'affiner. Un titre qui n'en
    contient rien d'autre ne ressemble à rien — c'est le bon résultat.
    """
    return ressemblance_comparables(titre_comparable(a), titre_comparable(b))


def ressemblance_comparables(ta, tb):
    """Le même score, mais sur des titres DÉJÀ passés par titre_comparable.

    Existe pour que la passe 3 de find_duplicate ne nettoie pas deux fois
    les mêmes titres : elle a besoin des formes nettoyées pour le préfiltre
    ci-dessous, autant les réutiliser ici.
    """
    if not ta or not tb:
        return 0.0
    return SequenceMatcher(None, ta, tb).ratio()


def peut_atteindre_le_seuil(ta, tb, seuil=SIMILARITY_THRESHOLD):
    """Vrai si ressemblance_comparables(ta, tb) PEUT atteindre le seuil.

    Deux bornes SUPÉRIEURES du score de difflib, calculées sans construire
    de SequenceMatcher — c'est lui qui coûte cher, pas le nettoyage des
    titres (mesuré : le précalculer ne gagne que 10 %).

    Ce sont exactement les bornes que difflib expose sous real_quick_ratio()
    et quick_ratio(), mais les appeler supposerait d'avoir déjà construit
    l'objet, donc d'avoir déjà payé.

      1. Les longueurs. Le score vaut 2M/T, où T est la somme des deux
         longueurs et M le nombre de caractères appariés — au mieux la
         longueur du plus court. Un titre de 20 caractères et un de 90 ne
         peuvent donc pas dépasser 2×20/110 = 0,36.
      2. Les caractères utilisés. Même généreusement, M ne dépasse pas le
         nombre de caractères que les deux titres ont en commun, multiplicité
         comprise. Deux titres qui ne partagent presque aucune lettre sont
         écartés sans être alignés.

    Ce sont des bornes SUPÉRIEURES : elles ne peuvent répondre que « le
    seuil est hors d'atteinte », jamais « c'est un doublon ». Un vrai
    doublon ne peut donc pas leur échapper. Vérifié sur 175 980 paires de
    titres réels : aucune décision différente, pour 6 fois moins de temps.

    Le garde-fou des numéros (titres_dune_meme_serie) reste appliqué APRÈS,
    par l'appelant : l'ordre est sans effet sur le résultat, les deux ne
    font que refuser.
    """
    total = len(ta) + len(tb)
    if not total:
        return False
    if 2.0 * min(len(ta), len(tb)) / total < seuil:
        return False
    communs = sum((Counter(ta) & Counter(tb)).values())
    return 2.0 * communs / total >= seuil


# Un doublon de titre proche n'a de sens qu'entre articles publiés à peu
# près en MÊME TEMPS : deux rédactions qui couvrent l'actu du jour. Comparer
# un article à un autre vieux de plusieurs mois n'arrive jamais en pratique
# et coûte cher une fois l'historique grossi.
#
# La fenêtre se compte donc en HEURES, pas en articles. Comptée en articles,
# elle se refermait exactement quand il aurait fallu qu'elle s'ouvre :
#
#     régime normal      200 articles = 50 h
#     pic du 27/08/2026  200 articles = 16 h     (293 articles ce jour-là)
#
# Autrement dit, le robot voyait le moins loin les jours où il se passait
# quelque chose. Mesuré sur les 26 doublons que la fenêtre avait laissés
# passer : 5 l'étaient uniquement à cause de cette bordure, et une fenêtre
# de 72 h les aurait tous rattrapés avant qu'ils ne fassent sonner le
# téléphone. Les 18 autres étaient à portée et ont été ratés par la règle
# de comparaison, corrigée depuis.
FENETRE_HEURES = 72

# Deux bornes autour de la fenêtre en heures.
#
# Le plancher garantit qu'on ne compare jamais à MOINS qu'avant : trois
# jours creux ne doivent pas réduire la fenêtre à vingt articles.
# Le plafond borne le coût : une fenêtre de 72 h vaut 534 articles
# aujourd'hui et 593 au pic, mais rien n'interdit à un événement futur de
# produire trois mille articles en trois jours.
#
# Plafond porté de 1 500 à 5 000 le 02/09/2026, une fois la comparaison
# rendue six fois moins chère par peut_atteindre_le_seuil. 1 500 tenait
# large aujourd'hui — le plus gros jour observé (296 articles le 27/08)
# ne remplissait la fenêtre de 72 h qu'à 709 articles, 47 % du plafond —
# mais le plafond mord précisément le jour où la fenêtre sert le plus :
# à 1 500, une journée de sortie à 1 000 articles ramènerait les 72 h
# demandées à 36 h effectives, et le robot verrait le moins loin le jour
# où il y a le plus de doublons. 5 000 couvre 72 h jusqu'à 1 600
# articles par jour, cinq fois le pic connu, et reste moins cher que
# 1 500 ne l'était avant le préfiltre.
TITLE_SIMILARITY_WINDOW = 200          # plancher
FENETRE_MAX = 5000                     # plafond


def fenetre_recente(items, heures=FENETRE_HEURES):
    """Les articles publiés dans les dernières `heures`, bornés.

    Le tri est refait ici plutôt que supposé : prendre les N premiers d'une
    liste tiendrait pour acquis qu'elle est déjà triée du plus récent au
    plus ancien. C'est vrai du fichier publié, l'invariant est garanti ici.

    Note : pendant la collecte, la liste n'est pas re-triée à chaque ajout —
    les nouveaux articles rejoignent la fenêtre par la fin. Compromis
    volontaire pour la vitesse ; la dédup par lien exact reste la protection
    principale, la similarité de titre n'est qu'un filet en plus.
    """
    tries = feed_store.sort_items(items)
    if not tries:
        return []
    limite = feed_store.parse_date_key(tries[0].get("date")) - timedelta(hours=heures)
    dedans = 0
    for item in tries:
        if feed_store.parse_date_key(item.get("date")) < limite:
            break
        dedans += 1
    taille = min(max(dedans, TITLE_SIMILARITY_WINDOW), FENETRE_MAX)
    return tries[:taille]


# À partir de combien de sources distinctes une actualité est considérée
# comme majeure. Sur ce sujet, un article isolé est en général une reprise
# ou de la supputation ; quand quatre rédactions publient la même chose
# dans la foulée, c'est un trailer, une date ou une annonce officielle.
# Défini dans feed_store : le seuil sert aussi à décider du ton des
# notifications, et deux valeurs séparées finiraient par diverger.
HOT_SOURCE_THRESHOLD = feed_store.HOT_SOURCE_THRESHOLD

# La taille du fichier allégé vit dans feed_store : l'outil de fusion doit
# le régénérer avec exactement la même règle après un conflit de push.


def index_des_liens(items):
    """Lien -> article, en comptant AUSSI les liens des sources supplémentaires.

    Un article fusionné dans un autre ne figure plus au fil sous son propre
    lien : il n'y survit que comme source supplémentaire. Sans lui dans
    l'index, son flux le rapporte au passage suivant, il n'est reconnu nulle
    part et il RENTRE une seconde fois — la fusion est défaite, et le
    lecteur reçoit une notification pour un article qu'il a déjà lu.

    La troisième passe de find_duplicate ne rattrape pas le cas : elle ne
    compare qu'aux TITLE_SIMILARITY_WINDOW articles les plus récents, et
    pendant un pic à 288 articles par jour cette fenêtre ne couvre plus une
    journée. Le gardien, lui, peut être vieux de plusieurs jours.

    Constaté le 30/08/2026, juste après le premier rejeu de l'historique :
    5 des 21 articles fusionnés étaient revenus dans le même passage.

    Le lien principal l'emporte sur un lien de source supplémentaire : un
    article présent en propre reste son propre représentant.
    """
    index = {}
    for item in items:
        for autre in (item.get("extraSources") or []):
            if autre.get("link"):
                index.setdefault(autre["link"], item)
    for item in items:
        if item.get("link"):
            index[item["link"]] = item
    return index


def find_duplicate(item, existing_items, links_index=None, fenetre_titres=None,
                   titles_index=None):
    """Renvoie l'article déjà connu dont celui-ci est un doublon, ou None.

    Renvoie l'article plutôt qu'un simple booléen : quand plusieurs
    rédactions couvrent la même actualité, le robot jetait purement les
    doublons et perdait au passage une information précieuse — le NOMBRE de
    sources qui en parlent, qui est le meilleur indicateur qu'il se passe
    quelque chose d'important.

    Trois passes, de la moins chère à la plus chère :

    1. `links_index` — correspondance lien -> article. Deux flux qui
       remontent exactement la même URL.

    2. `titles_index` — correspondance titre normalisé -> article, SANS
       limite d'ancienneté. C'est ce qui rattrape le même article publié
       sous deux URL (ign.com et fr.ign.com, bbc.com et bbc.co.uk) : la
       fenêtre de la passe 3 se compte en articles, pas en heures, et lors
       d'un pic à 288 articles/jour elle ne couvre plus que douze heures.
       Onze paires de doublons parfaits avaient ainsi échappé à la
       détection dans l'historique du 29/08. Un dictionnaire n'a ni coût ni
       horizon, là où élargir la fenêtre ne ferait que déplacer la limite.

    3. `fenetre_titres` — comparaison floue, pour les titres seulement
       PROCHES. Doit être fournie par l'appelant, qui seul sait ce qui a
       déjà été ajouté pendant le passage en cours. À défaut, on retombe
       sur les premiers éléments de `existing_items` — le comportement
       d'origine, conservé pour les appels directs.
    """
    if links_index is not None:
        connu = links_index.get(item["link"])
        if connu is not None:
            return connu
    else:
        for other in existing_items:
            if item["link"] == other["link"]:
                return other

    if titles_index is not None:
        # Un titre vide ne prouve rien : deux articles sans titre ne sont
        # pas le même article, et les fusionner ferait disparaître le second.
        cle = normalize_title(item.get("title", ""))
        if cle:
            connu = titles_index.get(cle)
            if connu is not None:
                return connu

    a_comparer = (fenetre_titres if fenetre_titres is not None
                  else existing_items[:TITLE_SIMILARITY_WINDOW])
    # Le titre du candidat n'est nettoyé qu'une fois pour toute la fenêtre.
    ta = titre_comparable(item["title"])
    if not ta:
        return None
    for other in a_comparer:
        tb = titre_comparable(other["title"])
        # Le préfiltre en premier : c'est lui qui écarte la quasi-totalité
        # des paires, et il ne coûte presque rien.
        if not peut_atteindre_le_seuil(ta, tb):
            continue
        if titres_dune_meme_serie(item["title"], other["title"]):
            continue
        if ressemblance_comparables(ta, tb) >= SIMILARITY_THRESHOLD:
            return other
    return None


def record_coverage(existing, item):
    """Note qu'une RÉDACTION de plus couvre la même actualité.

    Alimente le champ extraSources, affiché sous la carte (« + 3 autres
    sources : … ») et sur lequel repose le badge « actu majeure ».

    Le lien fait foi, pas le nom du flux. Quatre requêtes Google News
    différentes remontent souvent la MÊME page : les compter comme quatre
    sources gonflait le badge sans qu'aucune rédaction supplémentaire n'ait
    publié quoi que ce soit. Mesuré sur l'historique du 29/08 : 136 des 168
    articles dits « croisés » n'étaient qu'un seul lien recompté, et le
    premier 🔥 était un article du Newswire trouvé par quatre de nos propres
    requêtes.
    """
    if existing.get("source") == item.get("source"):
        return False
    lien = item.get("link")
    if lien and lien == existing.get("link"):
        return False
    autres = existing.setdefault("extraSources", [])
    if any(a.get("source") == item.get("source") for a in autres):
        return False
    if lien and any(a.get("link") == lien for a in autres):
        return False
    autres.append({"source": item.get("source"), "link": lien})
    return True


def deduplique_couverture(items):
    """Retire des extraSources déjà stockés ceux qui répètent un lien connu.

    L'historique n'est jamais rejoué dans le pipeline de collecte : sans
    cette passe, les 136 articles gonflés avant le correctif garderaient
    leur compte faux indéfiniment, badge « actu majeure » compris.
    """
    nettoyes = 0
    retires = 0
    for item in items:
        autres = item.get("extraSources")
        if not autres:
            continue
        vus = {item.get("link")}
        gardes = []
        for a in autres:
            lien = a.get("link")
            if lien and lien in vus:
                retires += 1
                continue
            vus.add(lien)
            gardes.append(a)
        if len(gardes) != len(autres):
            nettoyes += 1
            if gardes:
                item["extraSources"] = gardes
            else:
                item.pop("extraSources", None)
    if retires:
        print(f"Correction rétroactive : {retires} source(s) en double retirée(s) sur {nettoyes} article(s) (même lien compté plusieurs fois)")
    return items


def is_hot(item):
    """Une actualité couverte par au moins HOT_SOURCE_THRESHOLD sources."""
    return 1 + len(item.get("extraSources") or []) >= HOT_SOURCE_THRESHOLD


def normalize_date(entry):
    """Convertit la date d'un article en un vrai format ISO 8601 comparable,
    peu importe le format d'origine du flux (RFC 822, ISO, etc.) — un tri
    par texte brut sur des formats mélangés donne un ordre chronologique
    faux, donc on passe systématiquement par la structure de temps déjà
    parsée par feedparser plutôt que par la chaîne de texte brute."""
    struct = entry.get("published_parsed") or entry.get("updated_parsed")
    if struct:
        try:
            dt = datetime(*struct[:6], tzinfo=timezone.utc)
            # L'époque Unix n'est pas une date, c'est une absence de date.
            # Repéré le 22/09/2026 : la page de support de Rockstar arrivait
            # datée du 01/01/1970 et se rangeait pour toujours en fin de
            # liste. Comme elle est officielle, elle est protégée de
            # l'élagage — elle y serait donc restée indéfiniment, avec une
            # date qui ne veut rien dire.
            if dt != feed_store.DATE_FLOOR:
                return dt.isoformat()
        except Exception:
            pass
    # Filet de sécurité si aucune date structurée n'est disponible : on
    # parse le texte brut (RFC 822 le plus souvent) pour le convertir en ISO
    # malgré tout. Stocker la chaîne brute telle quelle, comme le faisait la
    # version précédente, produisait un historique où ~20 % des articles
    # avaient une date d'un autre format — et un tri par texte les remontait
    # tous en tête du fichier (en ASCII, "W" de "Wed, ..." > "2" de "2026").
    raw = entry.get("published", entry.get("updated", ""))
    if not raw:
        return ""
    parsed = feed_store.parse_date_key(raw)
    return raw if parsed == feed_store.DATE_FLOOR else parsed.isoformat()


def date_ou_premiere_vue(date_iso, maintenant=None):
    """Une date exploitable, ou l'instant où le robot découvre l'article.

    Sans ce repli, un article sans date utilisable se range au 01/01/1970 et
    y reste : en fin de liste, invisible, pour toujours.

    On ne réécrit JAMAIS une date lisible — inventer une date est
    précisément ce que normalize_date refuse de faire. On ne comble qu'une
    absence, et la date de première vue est la seule information vraie dont
    on dispose : « le robot l'a trouvé ce jour-là ».

    L'effet de bord assumé : un article réellement ancien mais mal daté
    remonte en tête. C'est cohérent avec le reste du passage, qui le compte
    déjà comme nouveau puisqu'il vient d'entrer. Un seul article du fil était
    dans ce cas au 22/09/2026.
    """
    if date_iso and feed_store.parse_date_key(date_iso) != feed_store.DATE_FLOOR:
        return date_iso
    return (maintenant or datetime.now(timezone.utc)).isoformat()


def trop_vieux(date_iso, maintenant=None):
    """L'article est-il une archive plutôt qu'une nouvelle ?

    Renvoie False quand la date est absente ou illisible : dans le doute on
    garde. Rejeter un article parce qu'on ne sait pas le dater reviendrait
    à vider les flux qui ne fournissent pas de date propre.
    """
    if not date_iso:
        return False
    quand = feed_store.parse_date_key(date_iso)
    if quand == feed_store.DATE_FLOOR:
        return False
    maintenant = maintenant or datetime.now(timezone.utc)
    return (maintenant - quand).days > MAX_ARTICLE_AGE_DAYS


def passe_le_filtre(feed, title, description):
    """Décide si une entrée du flux est retenue.

    Sorti de la boucle principale pour que le pré-décodage des liens Google
    News puisse s'appliquer aux seules entrées réellement retenues. Les
    règles sont identiques à ce qu'elles étaient à l'intérieur de la boucle.

    Les sources "officielles" ont un filtre strict sur GTA 6 uniquement
    (titre). Les sources "spécialistes" (specialist_source) sont des sites
    dédiés à la série GTA en général — elles couvrent aussi GTA Online,
    FiveM, GTA RP, etc., donc elles ont BESOIN du même filtre GTA 6 que les
    sources normales pour ne pas remonter du contenu hors-sujet.
    Exception : RockstarMag (no_filter_at_all) — choix explicite de tout
    récupérer sans filtre, quitte à inclure du contenu GTA Online/RP en plus
    du GTA 6, plutôt que de risquer de rater un article. Réservé à cette
    seule source, pas aux autres spécialistes.
    """
    if feed.get("no_filter_at_all"):
        return True
    if feed.get("official"):
        return matches_keywords(title, mots_cles_officiels(feed))
    return matches_keywords(title + " " + description, KEYWORDS)


def predecode_links(liens, decoded_cache=None, journal=None):
    """Résout d'un coup les liens Google News encore inconnus du cache.

    gnewsdecoder impose une pause d'une seconde par lien. Résolus à la
    suite, une poignée d'articles neufs suffisait à ajouter une dizaine de
    secondes par flux Google News. Ils sont donc résolus à plusieurs — le
    plafond réel reste DECODE_WORKERS pour l'ensemble du processus, tenu par
    _DECODE_SEMA à l'intérieur de decode_google_news_link.

    Renvoie {lien brut -> lien résolu} pour les seuls liens traités ici ; le
    cache fourni est mis à jour au passage, ce qui évite à deux flux Google
    News de résoudre deux fois le même article.
    """
    cache = decoded_cache if decoded_cache is not None else {}
    with _LIENS_VUS_LOCK:
        _LIENS_VUS.update(lien for lien in liens if lien)
    a_faire = [lien for lien in dict.fromkeys(liens) if lien and lien not in cache]
    if not a_faire:
        return {}
    resolus = {}
    rates = 0
    global _DECODE_TENTATIVES
    with _DECODE_ECHECS_LOCK:
        _DECODE_TENTATIVES += len(a_faire)
    with ThreadPoolExecutor(max_workers=min(DECODE_WORKERS, len(a_faire))) as executor:
        for lien, vrai in zip(a_faire, executor.map(decode_google_news_link, a_faire)):
            resolus[lien] = vrai
            if vrai == lien and lien not in liens_sautes():
                rates += 1
            # On ne met en cache QUE les décodages réussis. En cas d'échec
            # la fonction renvoie le lien d'origine inchangé ; le mettre en
            # cache empêcherait un autre flux portant le même article de
            # retenter, alors qu'en séquentiel il retentait.
            # Un succès, lui, ne dépend que du lien d'entrée : deux flux
            # aboutissent au même résultat, l'écriture partagée est sûre.
            if vrai != lien:
                cache[lien] = vrai
    # Un lien sauté n'est ni une tentative ni un échec : le bilan et l'alerte
    # ne comptent que ce qui a réellement été demandé à Google.
    sautes = len(liens_sautes().intersection(a_faire))
    if sautes:
        with _DECODE_ECHECS_LOCK:
            _DECODE_TENTATIVES -= sautes
    if rates:
        global _DECODE_ECHECS
        with _DECODE_ECHECS_LOCK:
            _DECODE_ECHECS += rates
    if journal is not None:
        detail = f" — {rates} échec(s)" if rates else ""
        if sautes:
            detail += f" — {sautes} laissé(s) pour le passage suivant (429 en série)"
        journal.append(f"  {len(a_faire) - sautes} lien(s) Google News décodé(s) "
                       f"({DECODE_WORKERS} à la fois){detail}")
    return resolus


def collect_feed_items(feed, decoded_cache=None, http_state=None):
    """Récupère et filtre les articles d'une source, SANS aller chercher les
    miniatures manquantes sur les pages.

    Le scraping des og:image a été sorti d'ici volontairement : il tournait
    avant toute déduplication, donc le robot allait chercher la miniature de
    ~30 articles par source × 35 sources à chaque exécution pour en jeter la
    quasi-totalité juste après (sur un run typique, une vingtaine d'articles
    sont réellement nouveaux sur près d'un millier examinés). La
    récupération a lieu maintenant dans main(), une seule fois, sur les
    seuls articles retenus.

    decoded_cache : correspondance {lien Google News brut -> vrai lien déjà
    résolu lors d'une exécution précédente}. Le décodage doit rester AVANT
    la déduplication (elle travaille sur le lien final), or gnewsdecoder
    impose une pause d'une seconde par lien — soit ~120 s par run pour les 4
    flux Google News, payées à chaque fois sur des articles déjà connus.

    Renvoie (items, info, journal). Le journal remplace les impressions
    directes : plusieurs sources étant traitées en parallèle, des `print`
    entrelaceraient les lignes de sources différentes et rendraient les logs
    illisibles. main() les réimprime dans l'ordre de FEEDS.
    """
    journal = [f"[{feed['name']}] récupération..."]

    # Requête conditionnelle : on redemande le flux en précisant la version
    # qu'on a déjà. Si rien n'a changé, le serveur répond 304 sans corps —
    # quelques octets au lieu de plusieurs dizaines de kilo-octets. Sans ça
    # le robot retélécharge intégralement 35 flux 48 fois par jour, même
    # inchangés. Au-delà de la vitesse, c'est une question d'hygiène : la
    # documentation de feedparser prévient qu'un client qui ignore ces
    # en-têtes peut se faire bannir par l'éditeur.
    precedent = (http_state or {}).get(feed["id"], {})

    # Un validateur décrit une URL PRÉCISE, pas une source. Quand l'adresse
    # d'une source change dans FEEDS, l'etag de l'ancienne ne veut plus rien
    # dire — et le danger n'est pas qu'il soit refusé, c'est qu'il soit
    # ACCEPTÉ : deux chemins d'un même site partagent souvent le même
    # backend (kotaku.com/rss et kotaku.com/feed), et le serveur peut
    # répondre 304. Le robot noterait alors « inchangé » pour un flux qu'il
    # n'a jamais lu, indéfiniment, sans le moindre message d'erreur.
    #
    # Un état enregistré avant l'ajout de ce champ n'a pas d'URL : il est
    # écarté lui aussi. Ça coûte un téléchargement complet, une fois, pour
    # la quinzaine de sources concernées — et l'état se répare tout seul au
    # passage suivant.
    if precedent and precedent.get("url") != feed["url"]:
        journal.append("  validateurs HTTP ignorés : ils ont été obtenus "
                       "pour une autre adresse")
        precedent = {}

    # Retenu pour la reprise : une réponse obtenue AVEC validateurs et une
    # réponse obtenue sans ne sont pas la même mesure. Voir merite_reprise.
    conditionnelle = bool(precedent.get("etag") or precedent.get("modified"))

    try:
        parsed = feedparser.parse(
            feed["url"], agent=agent_pour(feed["url"]),
            etag=precedent.get("etag") or None,
            modified=precedent.get("modified") or None,
        )
    except Exception as e:
        journal.append(f"  échec réseau : {e}")
        return [], {"raw_count": 0, "not_modified": False,
                    "conditionnelle": conditionnelle,
                    "injoignable": True}, journal

    statut = getattr(parsed, "status", None)

    # Où la requête a réellement abouti. feedparser suit les redirections et
    # expose l'adresse finale dans `href` : quand elle diffère de l'URL
    # demandée, c'est le flux qui a déménagé, et cette adresse est
    # exactement ce qu'il faut mettre dans FEEDS.
    #
    # Sans ça, une redirection vers une page d'accueil produit « 0 entrée »
    # et un code 301/302 — on sait que ça a bougé, pas vers où. Constaté le
    # 30/08/2026 sur IGN (302) et Kotaku (301), deux sources qu'il a fallu
    # laisser muettes le temps d'un passage de plus faute de cette ligne.
    arrivee = getattr(parsed, "href", None)
    redirige = arrivee if arrivee and arrivee != feed["url"] else None
    if redirige:
        journal.append(f"  redirigé vers {redirige}")

    if statut == 304:
        journal.append("  inchangé depuis la dernière fois (304), rien à retélécharger")
        # On renvoie l'état précédent tel quel : un 304 ne fournit pas de
        # nouveaux validateurs, les réécrire à vide ferait retélécharger le
        # flux entier au prochain passage.
        return [], {"raw_count": 0, "not_modified": True,
                    "url": feed["url"],
                    "etag": precedent.get("etag"),
                    "modified": precedent.get("modified")}, journal

    if parsed.bozo and not parsed.entries:
        journal.append(f"  échec : {parsed.bozo_exception}{detail_reponse(parsed)}")
        # Même test de `version` que plus bas : une réponse que feedparser
        # refuse ET qui ne s'annonce comme aucun format de flux n'est pas un
        # flux du tout (page HTML servie en text/html, le plus souvent). Un
        # flux réellement malformé, lui, garde sa version — c'est une source
        # cassée d'une autre nature, à ne pas confondre.
        #
        # `statut is not None` est indispensable : feedparser range AUSSI les
        # pannes réseau dans bozo, sans code HTTP. Sans cette condition, un
        # site injoignable était annoncé « ce n'est pas un flux » — un
        # diagnostic faux, et le pire genre : il accuse l'URL alors que
        # c'est le réseau qui n'a pas répondu.
        #
        # Une panne serveur (5xx, 429) ne prouve rien sur l'URL : le serveur
        # a renvoyé sa page d'erreur, que feedparser refuse évidemment de
        # lire. L'accuser d'« être devenue une page web » est un diagnostic
        # faux, et il coûte cher — voir panne_de_serveur.
        panne = panne_de_serveur(statut)
        pas_un_flux = (statut is not None and not panne
                       and not (getattr(parsed, "version", "") or ""))
        return [], {"raw_count": 0, "not_modified": False,
                    "conditionnelle": conditionnelle,
                    "http_status": statut, "redirect": redirige,
                    "not_a_feed": pas_un_flux,
                    "panne_serveur": panne,
                    "injoignable": statut is None}, journal

    # Un flux vide ne dit pas POURQUOI il est vide, et feedparser ne aide
    # pas : il avale une page HTML sans protester — bozo reste faux et la
    # liste d'entrées est vide, exactement comme un flux valide mais sans
    # article. Seul le champ `version` les sépare : il est renseigné
    # ("rss20", "atom10"…) uniquement quand le document EST un flux.
    #
    # Sans cette distinction, une page de blocage anti-robot et un flux
    # réellement vide produisent la même ligne « 0 entrée(s) » et la même
    # source « muette » — c'est arrivé le 30/08/2026 sur IGN et Kotaku, et
    # le journal ne permettait pas de trancher. Le code HTTP est ajouté
    # pour la même raison : un 403 déguisé en page HTML se lit alors d'un
    # coup d'œil.
    if not parsed.entries:
        version = getattr(parsed, "version", "") or ""
        if not version:
            if panne_de_serveur(statut):
                journal.append(
                    f"  SERVEUR EN PANNE — HTTP {statut}, réessai au passage "
                    f"suivant (rien à corriger ici)")
                return [], {"raw_count": 0, "not_modified": False,
                            "conditionnelle": conditionnelle,
                            "http_status": statut, "redirect": redirige,
                            "panne_serveur": True}, journal
            cause = ("redirigé vers une page qui n'est pas un flux — "
                     "corriger l'URL dans FEEDS" if redirige
                     else "page de blocage ? URL devenue une page web ?")
            journal.append(
                f"  PAS UN FLUX — réponse HTTP {statut or '?'} reçue mais ce "
                f"n'est pas du RSS/Atom ({cause})")
            return [], {"raw_count": 0, "not_modified": False,
                        "conditionnelle": conditionnelle,
                        "http_status": statut, "redirect": redirige,
                        "not_a_feed": True}, journal
        journal.append(f"  flux {version} valide mais vide "
                       f"(HTTP {statut or '?'}) — le site ne publie rien")

    raw_count = len(parsed.entries)

    # Validateurs à renvoyer au prochain passage. feedparser les expose
    # directement quand le serveur les fournit ; beaucoup de flux n'en
    # donnent aucun, auquel cas on retélécharge comme avant.
    nouvel_etat = {
        "raw_count": raw_count,
        "not_modified": False,
        "conditionnelle": conditionnelle,
        # Enregistrée avec les validateurs pour que le passage suivant
        # sache à quelle adresse ils se rapportent. Voir plus haut.
        "url": feed["url"],
        "http_status": statut,
        "redirect": redirige,
        "etag": getattr(parsed, "etag", None),
        "modified": getattr(parsed, "modified", None),
    }

    # Premier passage : on ne garde que les entrées qui passent le filtre par
    # mots-clés, sans encore toucher au réseau.
    #
    # Le plafond reste réglable source par source, mais son défaut vaut
    # désormais 100 comme les flux Google News : voir MAX_ENTREES pour
    # pourquoi 30 ne protégeait plus rien sur les sources natives.
    #
    # Il garde son utilité de garde-fou : un flux malformé qui annoncerait
    # cent mille entrées ne fera pas exploser le passage.
    retenues = [entry for entry in parsed.entries[:feed.get("max_entrees", MAX_ENTREES)]
                if passe_le_filtre(feed, entry.get("title", ""), entry.get("summary", ""))]

    # Les archives sont écartées AVANT le décodage Google News : inutile de
    # payer une seconde de décodage pour un article qu'on jette la ligne
    # suivante. L'âge se lit sur la date de l'entrée, aucun décodage requis.
    #
    # Le commentaire disait déjà cela, mais le code ne le faisait plus : le
    # décodage groupé, introduit après, avait été posé AVANT la boucle, donc
    # avant le filtre d'âge qu'il était censé suivre. Mesuré sur le passage
    # du 01/09/2026 : 199 liens décodés, dont 91 pour des articles jetés
    # aussitôt — 46 %, soit une vingtaine de secondes sur un passage de 90.
    #
    # L'exemption vaut pour les canaux de Rockstar eux-mêmes. Le garde-fou
    # existe contre les recherches Google News qui déversent des archives
    # classées par pertinence — huit articles de 2022 à 2024 annoncés comme
    # neufs le 29/08/2026. Mais sur le fil de Rockstar, une vieille
    # publication n'est pas du bruit : c'est précisément ce qu'on cherche.
    # Le drapeau est posé source par source, jamais déduit de `official` :
    # « Google News (annonces Rockstar) » est officiel ET une recherche web
    # généraliste, l'exempter rouvrirait le défaut.
    garder_archives = feed.get("garder_les_archives")
    vieux = 0
    gardees = []
    for entry in retenues:
        date = normalize_date(entry)
        archive = trop_vieux(date)
        if archive and not garder_archives:
            vieux += 1
            continue
        gardees.append((entry, date, archive))

    # Deuxième passage : les liens Google News encore inconnus sont résolus
    # à plusieurs, une bonne fois, au lieu d'une seconde chacun à la suite.
    est_google = "news.google.com" in feed["url"]
    resolus = {}
    if est_google:
        resolus = predecode_links([entry.get("link", "") for entry, _, _ in gardees],
                                  decoded_cache, journal)

    items = []
    hors_langue = 0
    for entry, date, archive in gardees:
        title = entry.get("title", "")
        link = entry.get("link", "")
        description = entry.get("summary", "")

        # Décodage du vrai lien pour les flux Google News, en réutilisant
        # le résultat des exécutions précédentes quand on l'a déjà.
        # L'identifiant d'un article dans un flux Google News est stable
        # d'une exécution à l'autre, donc le cache touche presque à chaque
        # fois ; s'il rate, on décode comme avant (dégradation propre).
        source_link = None
        if est_google:
            cached = (decoded_cache or {}).get(link)
            real_link = cached or resolus.get(link) or decode_google_news_link(link)
            if real_link != link:
                source_link = link
        else:
            real_link = link

        # Nettoyage des paramètres de pistage : deux liens vers le même
        # article ne doivent pas compter pour deux.
        real_link = feed_store.canonical_link(real_link)

        if page_rockstar_hors_langue(real_link):
            hors_langue += 1
            continue

        if page_de_cotation_crypto(real_link):
            continue

        # Les flux "officiels" sont en réalité des recherches Google News sur
        # site:rockstargames.com — Google peut aussi indexer des articles
        # tiers qui MENTIONNENT ce domaine sans être eux-mêmes publiés par
        # Rockstar (ex: un article IGN qui cite une page du site officiel).
        # On vérifie donc le vrai domaine du lien décodé avant de garder le
        # statut officiel, plutôt que de se fier uniquement au flux d'origine.
        is_official = statut_officiel(real_link, feed)

        # Miniature trouvée directement dans le flux RSS, si présente — pas
        # besoin d'aller la chercher sur la page dans ce cas. La déduction
        # YouTube ne sert qu'en dernier recours : quand le flux donne une
        # vraie vignette, c'est la sienne qui fait foi.
        image = image_du_flux(entry) or vignette_youtube(real_link)

        items.append({
            "title": title,
            "link": real_link,
            # Lien Google News d'origine, conservé uniquement pour éviter de
            # repayer le décodage au prochain run. Absent pour les sources
            # qui ne passent pas par Google News.
            "source_link": source_link,
            "date": date_ou_premiere_vue(date),
            "source": feed["name"],
            # Rapatrié alors qu'il date d'avant la fenêtre habituelle. Il
            # entre bien dans l'historique, mais ne doit déclencher AUCUNE
            # notification : annoncer d'un coup cinquante publications de
            # 2025 ferait vibrer le téléphone cinquante fois pour des
            # nouvelles vieilles d'un an.
            **({"archive": True} if archive else {}),
            "official": is_official,
            "rockstarmag": statut_rockstarmag(real_link, feed),
            "specialist": feed.get("specialist_source", False),
            "lang": feed.get("lang"),
            "image": image,
            # Nettoyé ET vidé quand il ne fait que répéter le titre :
            # voir feed_store.nettoie_resume. Le même juge sert à la
            # repasse rétroactive, sans quoi les anciens et les nouveaux
            # auraient deux définitions du « résumé ».
            "description": feed_store.nettoie_resume(description, title),
        })

    resume = f"  {raw_count} entrée(s) dans le flux, {len(items)} pertinente(s) après filtre"
    if vieux:
        # Rendu visible : c'est le signe qu'une source déverse ses archives,
        # et donc qu'il faut regarder si son flux est bien réglé.
        resume += f" ({vieux} archive(s) de plus de {MAX_ARTICLE_AGE_DAYS} jours écartée(s))"
    if hors_langue:
        resume += f" ({hors_langue} page(s) Rockstar dans une autre langue écartée(s))"
    journal.append(resume)
    return items, nouvel_etat, journal


def item_video_archivee(video, feed):
    """Construit l'article d'une vidéo archivée, comme le ferait le flux."""
    lien = f"https://www.youtube.com/watch?v={video['video']}"
    return {
        "title": video["title"],
        "link": lien,
        "source_link": None,
        "date": video["date"],
        "source": feed["name"],
        "official": statut_officiel(lien, feed),
        "rockstarmag": statut_rockstarmag(lien, feed),
        "specialist": feed.get("specialist_source", False),
        "lang": feed.get("lang"),
        "image": vignette_youtube(lien),
        "description": "",
        # Une bande-annonce de 2023 ne s'annonce pas comme une nouveauté.
        # Le drapeau les tient hors des notifications, comme les archives
        # rapatriées des flux — voir `a_annoncer` dans main().
        "archive": True,
    }


def ajoute_videos_archivees(resultats):
    """Verse les vidéos archivées dans le résultat de leur source.

    Versées dans le résultat de la source plutôt qu'importées à part :
    elles empruntent alors exactement le même chemin que tout le reste —
    déduplication par lien puis par titre, statut d'onglet, validation
    avant écriture. Une seconde voie d'entrée serait une seconde occasion
    de diverger.

    Les rejouer à chaque passage est sans effet : la déduplication les
    reconnaît par leur lien, et record_coverage refuse d'ajouter une source
    supplémentaire à un article qui porte déjà le même lien et le même nom
    de source.
    """
    par_id = {f["id"]: f for f in FEEDS}
    ajoutees = 0
    for video in VIDEOS_ARCHIVEES:
        feed = par_id.get(video["source"])
        entree = resultats.get(video["source"])
        if feed is None or entree is None:
            # Source retirée de FEEDS, ou passage où elle n'a pas répondu :
            # on ne fabrique pas un résultat pour une source absente.
            continue
        entree[0].append(item_video_archivee(video, feed))
        ajoutees += 1
    return ajoutees


def chaines_par_hote(feeds, par_hote=PER_HOST_LIMIT):
    """Répartit les sources en files d'attente, au plus `par_hote` par domaine.

    Chaque file est traitée séquentiellement par un fil ; les files, elles,
    tournent en parallèle. Deux sources d'un même domaine ne partent donc
    jamais à plus de `par_hote` en même temps — la politesse due au serveur
    est tenue par construction, sans sémaphore et sans risque de famine.

    Découpage déterministe : à liste de sources identique, mêmes files.
    """
    par_domaine = {}
    for feed in feeds:
        par_domaine.setdefault(urlparse(feed["url"]).netloc.lower(), []).append(feed)
    chaines = []
    for liste in par_domaine.values():
        files = [[] for _ in range(min(par_hote, len(liste)))]
        for rang, feed in enumerate(liste):
            files[rang % len(files)].append(feed)
        chaines.extend(files)
    return chaines


# Sources interrogées À TOUR DE RÔLE plutôt qu'à chaque passage.
#
# Reddit limite le RSS anonyme par IP, et une IP de runner GitHub est
# partagée, de datacenter, et mal vue. Le robot a deux sources sur
# reddit.com — et chaines_par_hote les lançait EN MÊME TEMPS :
# min(PER_HOST_LIMIT, 2) donne 2 files d'une source chacune, or HOST_PAUSE
# ne s'applique qu'entre deux sources d'une MÊME file. Le commentaire écrit
# en ajoutant la seconde source affirmait que « PER_HOST_LIMIT et HOST_PAUSE
# espacent déjà les requêtes d'un même domaine » : c'était faux dans ce cas
# précis, et corrigé là-bas aussi.
#
# Mesuré sur les 12 derniers passages, le 22/09/2026 :
#     reddit-leaks       25,25,25,25,25,25,25,25,25,25,25,25
#     reddit-gta6-suivi  25,25,25,25,0,0,0,0,25
# Toujours la même des deux qui tombe, jamais l'autre.
#
# Une seule par passage, choisie sur la parité de l'heure UTC. Aucun état
# stocké : rien à fusionner après un conflit de push, et deux exécutions de
# la même heure font le même choix. Les passages tournent toutes les ~30 min,
# donc chaque source est interrogée au moins une fois par heure — largement
# assez pour du suivi de fuites.
#
# L'alternative écartée : forcer reddit.com dans une file unique avec une
# longue pause. Il faudrait ~65 s d'attente à l'intérieur d'un passage qui en
# dure 40, soit tripler sa durée pour économiser une requête.
ROTATION_REDDIT = ("reddit-leaks", "reddit-gta6-suivi")


def feeds_a_interroger(feeds, maintenant=None, rotation=ROTATION_REDDIT):
    """Les sources de CE passage, et les identifiants laissés au repos.

    Renvoie (liste à interroger, ensemble des identifiants en attente).

    La rotation est restreinte aux sources RÉELLEMENT présentes. Sans ça,
    supprimer l'une des deux de FEEDS ferait élire une source absente une
    heure sur deux, et mettrait la survivante au repos — c'est-à-dire la
    ferait taire définitivement, une heure sur deux, sans que rien ne le
    signale. Une seule source présente : aucune rotation, elle passe à tous
    les coups.
    """
    presentes = [fid for fid in rotation
                 if any(f.get("id") == fid for f in feeds)]
    if len(presentes) < 2:
        return list(feeds), set()
    maintenant = maintenant or datetime.now(timezone.utc)
    elue = presentes[maintenant.hour % len(presentes)]
    en_attente = {fid for fid in presentes if fid != elue}
    return [f for f in feeds if f.get("id") not in en_attente], en_attente


def resultat_en_attente(feed):
    """Le résultat d'une source qu'on n'a PAS interrogée ce passage.

    Une entrée en bonne et due forme, et pas une absence : tout ce qui suit
    — la fusion, le bilan de santé, l'historique des volumes, le chronomètre
    de silence — parcourt FEEDS et lit resultats[id]. Une clé manquante
    ferait planter la fusion ; un résultat vide non marqué ferait pire, en
    faisant passer la source pour muette.
    """
    return ([], {"raw_count": 0, "not_modified": False, "non_interrogee": True},
            [f"[{feed['name']}] pas son tour ce passage — voir ROTATION_REDDIT"])


def detail_reponse(parsed):
    """Ce que le serveur a répondu, en une courte parenthèse pour la ligne « échec : » du journal.

    19/12/2026 : 17 flux échouaient à chaque passage avec la même erreur « not well-formed (invalid token) » à la même position (ligne 2, colonne 252), et le
    journal ne disait pas ce que le serveur avait répondu : code HTTP, type et taille du contenu. feedparser ne garde pas le corps de la réponse, donc pas
    d'extrait du texte reçu : seulement ce que les en-têtes disent. Une entrée inutilisable (rien lu, ou pas un dictionnaire) donne une chaîne vide : cette ligne
    ne doit jamais faire échouer la récupération d'un flux.
    """
    morceaux = []
    statut = getattr(parsed, "status", None)
    if isinstance(statut, int):
        morceaux.append(f"HTTP {statut}")
    entetes = getattr(parsed, "headers", None)
    if isinstance(entetes, dict):
        for cle, libelle in (("content-type", "{}"), ("content-length", "{} octets")):
            valeur = str(entetes.get(cle) or "").strip()[:80]
            if valeur:
                morceaux.append(libelle.format(valeur))
    return f" ({', '.join(morceaux)})" if morceaux else ""


def panne_de_serveur(statut):
    """Le code HTTP annonce-t-il une panne PASSAGÈRE du serveur ?

    La distinction qui compte n'est pas « ai-je reçu un flux » mais « faut-il
    que quelqu'un aille voir ». Un 503 revient tout seul ; une URL qui ne
    sert plus de RSS ne revient jamais sans qu'on la corrige.

    Mesuré sur 400 passages du 25/08 au 04/09/2026 : quatre épisodes où
    Google News a répondu 503 sur ses vingt flux d'un coup, chaque fois
    résorbés au passage suivant sans que personne ne touche à rien. Ils
    étaient pourtant annoncés « cassées », c'est-à-dire du même mot que la
    chaîne YouTube de Rockstar passée en 404 — qui, elle, demande vraiment
    d'aller voir.

    Le 429 est rangé ici avec les 5xx : « trop de requêtes » est le cas le
    plus passager de tous.

    Un 404 ou un 403 restent en dehors : ils désignent l'adresse, pas le
    serveur, et ne se répareront pas d'eux-mêmes.
    """
    return statut is not None and (statut >= 500 or statut == 429)


def merite_reprise(info):
    """La source n'a rien rapporté, pour une raison qui peut ne pas durer.

    Trois cas sont écartés parce qu'un second essai n'y changerait rien :

      - un 304 : le serveur a répondu, il dit simplement que rien n'a bougé ;
      - la source a rapporté des entrées : il n'y a rien à rattraper ;
      - une redirection obtenue SANS validateurs : le second essai est alors
        strictement la même requête, elle renverra la même réponse. C'est
        l'URL dans FEEDS qu'il faut corriger, et la réessayer masquerait le
        déménagement.

    Une redirection obtenue AVEC validateurs, elle, se réessaie — et c'est le
    cas le moins évident des trois.

    IGN alternait « 20 entrées / 0 entrée » un passage sur deux, avec une
    régularité de métronome : la série du 30/08/2026 se lit
    20,0,20,0,20,0,20,0,20,0,20. Ce motif corrèle 12 fois sur 12 avec la
    présence d'un etag enregistré au passage précédent, et la mécanique est
    la nôtre : un passage réussit et enregistre un validateur ; au passage
    suivant le serveur d'IGN, au lieu du 304 attendu, redirige vers autre
    chose qu'un flux ; ce chemin d'échec n'enregistre aucun validateur, donc
    le passage d'après repart sans et réussit. IGN n'était pas en panne un
    passage sur deux — c'est notre propre requête conditionnelle qui la
    cassait, et la reprise, inconditionnelle par construction, la répare.

    Reste ce qui est réellement volatil : panne réseau, 4xx et 5xx, et la
    page HTML servie à la place du flux — le déguisement habituel d'un
    blocage anti-robot.

    Le 404 est délibérément inclus, alors qu'il annonce « cette ressource
    n'existe pas ». Le 30/08/2026 les deux chaînes YouTube de Rockstar ont
    renvoyé 500 puis 404 sur deux passages, encadrés de 61 passages normaux
    et suivis d'un retour à 200 un quart d'heure plus tard : YouTube
    rationnait l'IP du runner. Un 404 isolé ne prouve donc rien ici. Deux
    404 à quelques secondes d'intervalle, si — et c'est exactement ce que
    la reprise transforme en preuve.
    """
    if info.get("not_modified") or info.get("raw_count"):
        return False
    if info.get("redirect") and not info.get("conditionnelle"):
        return False
    return bool(info.get("injoignable") or info.get("not_a_feed")
                or (info.get("http_status") or 0) >= 400)


def fetch_all_feeds(feeds, decoded_cache=None, http_state=None, collecte=None):
    """Interroge toutes les sources en parallèle. Renvoie {id: (items, info, journal)}.

    Seul le TÉLÉCHARGEMENT est parallélisé. La fusion des résultats reste
    faite par main() dans l'ordre de FEEDS : c'est cet ordre qui décide
    quelle source « possède » un article et dans quel ordre les sources
    supplémentaires s'empilent derrière lui. Le fichier produit est donc
    identique à ce qu'il était en séquentiel.

    `collecte` permet aux tests d'injecter une fausse récupération.
    """
    une = collecte or collect_feed_items

    def traiter(chaine, etat):
        sortie = {}
        for rang, feed in enumerate(chaine):
            if rang:
                # Politesse : jamais deux requêtes consécutives vers le même
                # domaine sans marquer une pause.
                time.sleep(HOST_PAUSE)
            # Le temps de la requête et de la lecture du flux, SANS la pause
            # de politesse ci-dessus : c'est la durée de la source, pas celle
            # de la file où elle attend derrière un autre site du même hôte.
            # Mesurée parce que le robot a doublé de durée les 22 et 23/10
            # (36 s → 70 s) sans qu'aucun temps par source ne permette de
            # dire laquelle.
            debut = time.perf_counter()
            try:
                items, info, journal = une(feed, decoded_cache, etat)
            except Exception as e:
                # Une source qui casse de façon imprévue ne doit pas emporter
                # les 34 autres avec elle. En séquentiel, une exception non
                # rattrapée ici arrêtait tout le passage.
                items, info, journal = (
                    [], {"raw_count": 0, "not_modified": False},
                    [f"[{feed['name']}] récupération...",
                     f"  échec inattendu : {e}"])
            info = dict(info)
            info["duree_ms"] = round((time.perf_counter() - debut) * 1000)
            sortie[feed["id"]] = (items, info, journal)
        return sortie

    def passe(liste, etat):
        chaines = chaines_par_hote(liste)
        sortie = {}
        with ThreadPoolExecutor(
                max_workers=min(FETCH_WORKERS, len(chaines) or 1)) as executor:
            for bloc in executor.map(traiter, chaines, [etat] * len(chaines)):
                sortie.update(bloc)
        return sortie

    resultats = passe(feeds, http_state)

    # Une seule reprise, après coup, et seulement pour les sources qui
    # n'ont rien rapporté pour une raison passagère.
    #
    # Après coup et pas sur place : au moment où une source échoue, son
    # hôte vient d'être sollicité et c'est le pire instant pour insister.
    # Quand la première passe se termine, il s'est écoulé plus d'une
    # minute — le serveur a eu le temps de respirer, et les 45 sources
    # saines n'ont pas attendu.
    #
    # Sans validateurs : une source qui vient d'échouer est justement
    # l'endroit où l'on veut une réponse complète et sans ambiguïté, pas un
    # « rien n'a changé » portant sur un contenu qu'on n'a pas.
    a_reprendre = [f for f in feeds
                   if merite_reprise((resultats.get(f["id"]) or (None, {}, None))[1])]
    if a_reprendre:
        time.sleep(REPRISE_PAUSE)
        for fid, (items, info, journal) in passe(a_reprendre, None).items():
            premier = resultats.get(fid)
            # Le second essai fait foi : il est plus récent et inconditionnel.
            # Le journal du premier est conservé au-dessus, sinon la reprise
            # effacerait la trace de la panne qu'elle vient de rattraper.
            entete = premier[2] if premier else []
            # La source a coûté les DEUX tentatives.
            info = dict(info)
            info["duree_ms"] = (info.get("duree_ms") or 0) + (
                (premier[1].get("duree_ms") or 0) if premier else 0)
            resultats[fid] = (items, info, entete + [
                "  rien rapporté — seconde tentative, sans requête conditionnelle :"
            ] + journal[1:])
    return resultats


def merge_results(feeds, resultats, all_items, links_index, newly_added,
                  decoded_cache=None, afficher=True, promus=None,
                  plancher=None):
    """Fusionne les résultats des sources dans l'historique.

    ORDRE CRITIQUE : on parcourt `feeds`, jamais l'ordre d'arrivée des
    réponses réseau. C'est cet ordre qui détermine quelle source est retenue
    comme propriétaire d'un article et dans quel ordre les sources
    supplémentaires (badge « N SOURCES ») s'empilent derrière lui. Parcourir
    dans l'ordre d'arrivée rendrait le fichier produit dépendant de la
    vitesse des serveurs, donc différent d'un passage à l'autre.

    Sorti de main() pour être testable : c'est ici que se joue l'équivalence
    entre l'ancienne récupération séquentielle et la nouvelle, parallèle.

    `promus` : liste optionnelle, remplie sur place avec les articles DÉJÀ
    connus qui franchissent le seuil d'actu majeure grâce à une reprise
    trouvée pendant ce passage. Sans ce signal, une couverture étalée sur
    plusieurs passages resterait muette — chaque reprise est un doublon,
    donc « rien de neuf » à annoncer, alors que c'est exactement le moment
    où le sujet devient important.

    Modifie `all_items`, `links_index`, `newly_added` et `promus` sur place.
    Renvoie (feed_infos, new_counts, inchanges).
    """
    # Fenêtre de comparaison par titre.
    #
    # Elle contient les articles les plus récents de l'historique ET ceux
    # ajoutés pendant ce passage. Ce second point est le correctif : les
    # nouveaux articles étaient jusqu'ici ajoutés à la FIN de all_items,
    # donc hors des `all_items[:200]` que consultait find_duplicate. Deux
    # rédactions publiant le même sujet dans le même passage n'étaient
    # donc jamais rapprochées dès que l'historique dépassait 200 articles
    # — ce qui est le cas depuis longtemps. Conséquence visible : le badge
    # « N SOURCES » n'a jamais pu dépasser 3, et 13 doublons manifestes
    # subsistaient dans les 400 articles les plus récents.
    #
    # Le tri est refait ici plutôt que supposé : prendre les N premiers
    # d'une liste tiendrait pour acquis qu'elle est déjà triée du plus
    # récent au plus ancien. C'est vrai du fichier publié, mais l'invariant
    # est garanti ici plutôt que documenté.
    # Liste d'un élément plutôt qu'un entier : la boucle qui suit s'exécute
    # dans la même fonction, mais le compteur est lu après, et une liste rend
    # l'intention d'accumulation explicite au relecteur.
    refuses_trop_vieux = [0]

    fenetre = fenetre_recente(all_items)

    # Index par titre exact sur TOUT l'historique, pas seulement la fenêtre.
    # Le premier inscrit gagne : l'ordre de FEEDS décide déjà quelle source
    # possède un article, et setdefault préserve cette règle.
    titles_index = {}
    for connu in all_items:
        cle = normalize_title(connu.get("title", ""))
        if cle:
            titles_index.setdefault(cle, connu)

    feed_infos = {}
    new_counts = {}
    inchanges = 0
    for feed in feeds:
        items, info, journal = resultats[feed["id"]]
        if afficher:
            for ligne in journal:
                print(ligne)
        feed_infos[feed["id"]] = info
        if info.get("not_modified"):
            inchanges += 1
        new_counts[feed["id"]] = 0
        for item in items:
            # Refusé d'emblée : le plafond le retirerait à la fin du même
            # passage. Le laisser entrer, c'était le décoder, le dédupliquer,
            # le compter, puis le jeter — la valse qui a produit le faux
            # compteur du 22/09 (293 annoncés pour 2 réels).
            #
            # Les articles PROTÉGÉS passent toujours, quel que soit leur âge :
            # c'est tout l'intérêt de les protéger. item_protege est appelé
            # ici et pas plus tôt parce que le statut officiel dépend du lien
            # DÉCODÉ, inconnu avant ce point.
            if (plancher is not None
                    and not feed_store.item_protege(item)
                    and feed_store.parse_date_key(item.get("date")) < plancher):
                refuses_trop_vieux[0] += 1
                continue
            deja = find_duplicate(item, all_items, links_index, fenetre, titles_index)
            if deja is None:
                all_items.append(item)
                # L'article rejoint la fenêtre ET l'index : le suivant du
                # même passage lui sera comparé, quelle que soit sa source.
                fenetre.append(item)
                links_index[item["link"]] = item
                cle = normalize_title(item.get("title", ""))
                if cle:
                    titles_index.setdefault(cle, item)
                newly_added.append(item)
                new_counts[feed["id"]] += 1
                if decoded_cache is not None and item.get("source_link"):
                    decoded_cache[item["source_link"]] = item["link"]
            else:
                # Doublon : on ne le garde pas, mais on retient que cette
                # source couvre aussi le sujet.
                avant = 1 + len(deja.get("extraSources") or [])
                if record_coverage(deja, item) and item.get("link"):
                    # Le lien vient d'être crédité sous « deja » : il doit
                    # être reconnu tout de suite, sinon un flux suivant du
                    # même passage le rapporterait comme un article neuf.
                    links_index.setdefault(item["link"], deja)
                apres = 1 + len(deja.get("extraSources") or [])
                # Strictement au franchissement : un sujet déjà majeur qui
                # gagne une 6e puis une 7e reprise ne réalerte pas.
                #
                # Et jamais sur une archive. Rapatrier d'un coup les vieilles
                # publications de Rockstar fait gagner une reprise à des
                # sujets déjà connus : sans cette garde, une vague de « sujet
                # devenu majeur » partirait par la bande, alors même que les
                # archives elles-mêmes sont importées en silence. Le sujet
                # sera promu normalement à la prochaine VRAIE reprise.
                if (promus is not None and not item.get("archive")
                        and avant < HOT_SOURCE_THRESHOLD <= apres):
                    promus.append(deja)
    return feed_infos, new_counts, inchanges, refuses_trop_vieux[0]


def fetch_missing_images(items):
    """Récupère en parallèle (jusqu'à IMAGE_WORKERS à la fois) les miniatures manquantes.

    Appelée une seule fois par exécution, sur les seuls articles NOUVEAUX de
    ce passage — jamais sur l'historique. Un article n'y passe donc qu'une
    fois dans sa vie : les articles du fil restés sans miniature ne sont pas
    redemandés, contrairement à ce que laisse croire leur nombre.

    C'est ce que dit la ligne d'appel, et c'est ce que confirme le journal :
    « Miniatures manquantes à récupérer : 1 article(s) » sur un fil qui en
    comptait 76 sans image. Un garde-fou anti-répétition a été ajouté puis
    retiré le 01/09/2026 pour cette raison — il ne pouvait rien économiser,
    et son abandon après 7 jours privait de miniature les archives, qui
    arrivent justement avec une date ancienne.

    En série avec un timeout de 8 s chacun, quelques sites lents suffisaient
    à ajouter plusieurs minutes au temps total, d'où le parallélisme.
    """
    needing = [item for item in items if not item.get("image") and item.get("link")]
    if not needing:
        return 0

    print(f"\nMiniatures manquantes à récupérer : {len(needing)} article(s)...")
    found = 0
    with ThreadPoolExecutor(max_workers=IMAGE_WORKERS) as executor:
        future_to_item = {executor.submit(fetch_og_image, item["link"]): item for item in needing}
        for future in as_completed(future_to_item):
            item = future_to_item[future]
            try:
                item["image"] = future.result()
                if item["image"]:
                    found += 1
            except Exception as e:
                print(f"  [og:image] erreur inattendue pour {item['link'][:60]}... : {e}")
    print(f"  {found}/{len(needing)} miniature(s) trouvée(s)")
    return found


# Le plafond d'historique, le tri et l'interprétation des dates vivent
# désormais dans feed_store.py : merge_feed.py doit appliquer exactement les
# mêmes règles, sinon une fusion après conflit de push corromprait l'ordre
# ou retirerait les mauvais articles.
MAX_HISTORY_SIZE = feed_store.MAX_HISTORY_SIZE

# Au-delà de ce délai sans le moindre article, une source est signalée comme
# "tarie". Ce n'est pas forcément une panne — Rockstar et Take-Two
# communiquent peu, il est normal qu'ils restent muets des semaines — mais
# sans ce signal un flux réellement mort passerait inaperçu indéfiniment.
SILENT_SOURCE_DAYS = 30

# Nombre d'entrées lues par flux et par passage. Une source peut le relever
# via `max_entrees` quand son flux en offre davantage et qu'on les veut.
# 100 et non 30. Le plafond de 30 se justifiait par le COÛT du décodage des
# liens Google News — 51 s sur un passage de 74 s. Or decode_google_news_link()
# rend la main immédiatement quand l'URL ne contient pas « news.google.com » :
# ce coût ne concerne donc QUE les flux Google News, lesquels déclarent tous
# max_entrees explicitement et ne dépendaient déjà plus de ce défaut.
#
# Sur les 38 sources natives, le plafond ne faisait économiser rien du tout :
# les entrées sont déjà téléchargées et analysées dans la même réponse HTTP,
# et leurs liens n'ont aucun décodage à subir. On jetait du contenu déjà payé.
# Relevé du 16/09/2026, sur 12 passages sur 12 : 18 sources étaient tronquées,
# dont eurogamer et rps qui offrent 100 entrées et dont on n'en regardait 30.
#
# Le gain n'est pas quotidien — à un passage par heure, aucune de ces sources
# ne publie 30 articles entre deux passages. Il est en cas de PANNE : si le
# planificateur externe tombe et que le filet de 3 h prend le relais, une
# source active peut avoir dépassé 30, et ces articles-là sont perdus pour de
# bon puisqu'un flux n'expose qu'une fenêtre récente.
#
# L'autre justification — « les entrées 30 à 100 sont du bruit » — vaut pour
# un flux d'actualité générale et tombe pour gta6times et gtaboom, qui ne
# parlent que de GTA 6 : chez eux l'entrée 35 vaut l'entrée 3.
MAX_ENTREES = 100

# Âge maximal d'un article JAMAIS VU pour être importé.
#
# Un article vieux de plusieurs mois découvert aujourd'hui n'est pas une
# nouvelle : c'est une archive. Le robot l'annoncerait pourtant comme
# « nouvel article », sur Discord et sur le téléphone.
#
# Le cas s'est produit le 29/08/2026 en changeant le flux VG247 : une
# recherche Google News restreinte à un domaine classe par PERTINENCE, pas
# par date, et a remonté 8 articles de 2022 à 2024 — annoncés comme neufs.
# Sans ce garde-fou, ajouter une source revient à déverser ses archives.
#
# Ne s'applique QU'AUX articles dont la date est réellement lisible : un
# flux sans date exploitable continue de passer, sinon on rejetterait tout
# son contenu en le prenant pour du 1ᵉʳ janvier 1970.
MAX_ARTICLE_AGE_DAYS = 45

# Au-delà de combien de jours un article qui ENTRE dans l'historique cesse
# d'être une nouvelle à annoncer.
#
# Entrer dans l'historique et mériter de faire vibrer un téléphone sont deux
# choses différentes, et la liste des vidéos archivées le disait déjà pour un
# cas particulier. Le 22/09/2026 a montré le cas général : l'élargissement de
# la fenêtre a fait entrer 268 articles d'un coup, et Discord comme le push
# ont annoncé « 268 nouveaux articles GTA 6 ». Aucun n'était faux — ils sont
# bien entrés et bien restés — mais aucun n'était une nouvelle non plus.
#
# SEPT JOURS, et le chiffre n'est pas arbitraire : les 268 se répartissaient
# en 1 article de moins d'un jour et 267 entre 14 et 46 jours. Rien entre les
# deux. Sept tombe au milieu de ce vide, donc assez loin des vraies
# nouveautés pour qu'un flux lent ou un décalage horaire ne soit jamais
# coupé, et assez loin du rapatriement pour ne rien en laisser passer.
#
# Ce qui est filtré ENTRE QUAND MÊME dans l'historique et compte dans les
# « N nouveaux » par source publiés dans feed.json. Seules les notifications
# s'en taisent — même règle que pour les archives, et pour la même raison :
# une notification fait sortir le téléphone à tous les coups.
JOURS_NOTIFICATION = 7


def merite_notification(item, maintenant=None):
    """Un article tout juste entré vaut-il de déranger quelqu'un ?

    Deux motifs de se taire, et ils se rejoignent : le drapeau `archive`,
    posé sur ce qu'on rapatrie exprès, et l'âge, qui attrape tout ce qui
    arrive tard sans qu'on l'ait prévu — un flux qui ressert son fond, une
    fenêtre qui s'élargit, une source ajoutée aujourd'hui.
    """
    if item.get("archive"):
        return False
    maintenant = maintenant or datetime.now(timezone.utc)
    quand = feed_store.parse_date_key(item.get("date"))
    if quand == feed_store.DATE_FLOOR:
        # Sans date exploitable, on ne peut pas juger. On se tait : un
        # silence de trop est une gêne, une notification de trop est un
        # téléphone qui sonne pour rien.
        return False
    return (maintenant - quand) <= timedelta(days=JOURS_NOTIFICATION)

# Durée d'indisponibilité continue avant de signaler une source comme
# tombée. En HEURES, pas en passages — et c'est le point important.
#
# Le seuil valait 6 passages. Un passage n'est pas une unité de temps : sur
# les 158 passages du 25 au 30/08/2026, l'écart entre deux passages a une
# médiane de 30 min, un p90 de 100 min et un pire cas de 4 h 56, parce que
# le `schedule` de GitHub abandonne des exécutions. Six passages valaient
# donc 2 h 36 en médiane mais 19 h dans le pire cas observé, et le 27/08 il
# n'y a eu que 9 passages dans la journée entière. Le même seuil signifiait
# des choses dix fois différentes selon le jour.
#
# 24 h au départ, descendu à 12 le 06/10/2026 — et c'est le même
# raisonnement qui donne les deux réponses, avec dix fois plus de données.
#
# L'argument de départ : la panne la plus longue observée durait 8 h 48
# (Kotaku), 12 h ne laissait qu'une marge de 1,4× sur un maximum estimé à
# partir de CINQ JOURS, et cinq jours ne suffisent pas à connaître le pire
# cas. 24 h en laissait 2,7×.
#
# Ce qui a changé : les 630 versions de docs/feed.json ont été rejouées le
# 07/10/2026 à travers incidents_termines, soit 21,3 jours et 319 pannes
# terminées — pas cinq jours, et pas une estimation.
#
#     moins d'1 h     25
#     1 à 3 h        246
#     3 à 12 h        48
#     plus de 12 h     0     <- aucune, jamais
#
# La plus longue de ces 319 dure 8 h 30. Le maximum n'est donc plus estimé,
# il est mesuré, et il confirme le chiffre de départ au lieu de le démentir.
# Mais il dit aussi que le seuil de 24 h ne POUVAIT PAS se déclencher :
# c'était un réveil débranché. À 12 h il sonnera la première fois qu'un flux
# dépassera tout ce qu'on a jamais vu — exactement ce qu'on lui demande.
#
# Ce que ça coûte : rien de mesurable. Les deux flux YouTube tombent toutes
# les nuits, mais 4 h. Si une source se met à osciller autour de 12 h, c'est
# REPRISE_CONFIRMEE qui tient la barrière, pas ce nombre-ci.
#
# À revoir après le 19 novembre : les serveurs des rédactions prendront une
# charge sans rapport avec ce qu'on a mesuré en septembre.
DEAD_SOURCE_HOURS = 12

# Nombre de passages RÉUSSIS D'AFFILÉE avant de considérer qu'une source
# est vraiment rétablie et de remettre son chronomètre à zéro.
#
# Sans ça, une seule réussite suffirait — et une source qui clignote
# échapperait à la détection pour toujours. Ce n'est pas théorique : IGN a
# alterné « 20 entrées / 0 entrée » un passage sur deux pendant des heures
# le 30/08/2026. Elle n'aurait jamais accumulé 24 h de panne continue, ni
# même une heure, tout en étant cassée la moitié du temps.
#
# Deux, et pas trois : deux réussites d'affilée veulent dire que la source
# fonctionne, pas qu'elle a eu de la chance. Une source qui échoue un
# passage sur trois y échappe encore, mais celle-là rapporte vraiment ses
# articles — le passage suivant rattrape ce qui manque.
REPRISE_CONFIRMEE = 2

# Fichier où sont déposées les alertes de source, à destination de
# discord_notify.py. Même mécanique que NEW_ITEMS_FILE : le workflow le
# place hors du dépôt, et son absence désactive simplement l'envoi.
SOURCE_ALERTS_FILE = os.environ.get("SOURCE_ALERTS_FILE", "")

# Articles déjà connus qui viennent de devenir une actu majeure. Séparé de
# NEW_ITEMS_FILE parce qu'ils ne sont PAS nouveaux : les mélanger fausserait
# le décompte « N nouveaux articles ».
PROMOTED_ITEMS_FILE = os.environ.get("PROMOTED_ITEMS_FILE", "")

# Fichier où sont déposés les nouveaux articles de cette exécution, à
# destination de discord_notify.py. Le workflow le place dans $RUNNER_TEMP,
# donc hors du dépôt : aucun risque qu'il finisse committé. Absent en local,
# ce qui désactive simplement la notification.
NEW_ITEMS_FILE = os.environ.get("NEW_ITEMS_FILE", "")

# Pendant la pause nocturne, le robot publie mais ne notifie que pour une
# annonce officielle de Rockstar. Les articles ordinaires de la nuit sont
# donc publiés SANS être annoncés — et à 5h ils ne sont plus « nouveaux »,
# donc plus annonçables. Leurs COMPTES sont mis de côté dans feed.json et
# ressortis au premier passage de la journée.
SILENCE_NOCTURNE = os.environ.get("SEULEMENT_OFFICIELS") == "1"

# Ce que le récapitulatif doit annoncer, déposé pour discord_notify.py. Même
# mécanique que NEW_ITEMS_FILE : hors du dépôt, et lu seulement une fois la
# publication confirmée.
RECAP_TOTALS_FILE = os.environ.get("RECAP_TOTALS_FILE", "")

# Les jalons du compte à rebours à annoncer à CE passage, déposés pour
# discord_notify.py : même mécanique que RECAP_TOTALS_FILE, hors du dépôt.
# L'état (les jalons déjà annoncés) vit, lui, dans feed.json.
JALONS_FILE = os.environ.get("JALONS_FILE", "")

# Les articles RockstarMag à citer dans la section du message, déposés pour
# discord_notify.py. Même mécanique : hors du dépôt. L'état (les liens déjà
# annoncés) vit dans feed.json sous `rockstarmag_envoyes`.
ROCKSTARMAG_FILE = os.environ.get("ROCKSTARMAG_FILE", "")

# Le bilan du soir (22 h, heure de Paris) à annoncer à CE passage, déposé pour
# discord_notify.py. L'état (`bilan_envoye_le`) vit dans feed.json.
BILAN_FILE = os.environ.get("BILAN_FILE", "")


# Trois entiers — c'est tout ce dont feed_store.libelle_recap_depuis_comptes
# a besoin pour écrire le titre du récapitulatif.
ATTENTE_COMPTEURS = ("articles", "officiels", "sommet", "majeurs")

# ... plus, depuis le 22/09/2026, les quelques articles que le récapitulatif
# du matin pourra CITER. Le commentaire d'origine refusait de stocker des
# articles ici, et son argument était juste : feed.json contient déjà tout le
# fil, et le fichier allégé est retéléchargé par l'app à CHAQUE ouverture.
#
# Ce qui a changé, c'est qu'on ne stocke pas des articles mais cinq aperçus
# de six champs (~800 octets), et surtout que feed_store.write_feed_pair les
# retire du fichier allégé : l'app ne les télécharge jamais. Le coût réel est
# donc ~800 octets dans feed.json, et uniquement entre minuit et 5h.
#
# Sans ça, le récapitulatif de 5h — celui qui porte le plus gros lot, donc
# celui où le détail sert le plus — serait le seul à n'avoir aucun lien à
# montrer : à 5h les articles de la nuit sont déjà publiés, donc plus
# « nouveaux », donc absents de toutes les listes.
def attente_vide():
    """Une ardoise propre.

    Une fonction et non une constante recopiée par dict() : l'arriéré
    contient désormais une LISTE, et une copie de surface la partagerait
    entre tous les passages — chacun empilerait ses aperçus dans celle du
    précédent, y compris après l'avoir soi-disant effacée.
    """
    return {"articles": 0, "officiels": 0, "sommet": 0, "majeurs": 0, "apercus": []}



def attente_lue(stored):
    """Les comptes mis de côté par les passages précédents, assainis.

    Tolérante par construction : un fichier d'une version antérieure n'a pas
    le champ, et une valeur aberrante ne doit pas faire annoncer n'importe
    quoi. Tout ce qui n'est pas un entier positif retombe à zéro, et tout
    aperçu inexploitable disparaît.
    """
    brut = (stored or {}).get("attente_recap") or {}
    if not isinstance(brut, dict):
        return attente_vide()
    propre = attente_vide()
    for cle in ATTENTE_COMPTEURS:
        v = brut.get(cle, 0)
        propre[cle] = v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0
    propre["apercus"] = feed_store.apercus_assainis(brut.get("apercus"))
    return propre


def depose_jalons(jalons):
    """Dépose les jalons à annoncer, s'il y en a. Rien n'est écrit sinon."""
    if not JALONS_FILE or not jalons:
        return
    try:
        with open(JALONS_FILE, "w", encoding="utf-8") as f:
            json.dump(jalons, f, ensure_ascii=False)
        print(f"  {len(jalons)} jalon(s) du compte à rebours déposé(s) -> {JALONS_FILE} : "
              + ", ".join(j["id"] for j in jalons))
    except OSError as e:
        print(f"  [notif] impossible d'écrire {JALONS_FILE} : {e}")


def prepare_jalons(stored, items, maintenant):
    """Les jalons dus à ce passage, avec ce qui s'est passé depuis le précédent.

    Rend (à annoncer, identifiants à retenir dans feed.json). La décision est
    prise ICI, avant la publication, comme pour le récapitulatif : un jalon est
    retenu même si Discord est en panne, car un « H-1 » annoncé deux heures
    plus tard ne vaudrait rien — le même raisonnement que la tolérance de 90
    minutes.
    """
    deja = feed_store.jalons_envoyes_lus(stored)
    dus = feed_store.jalons_dus(maintenant, deja)
    a_annoncer = []
    for j in dus:
        depuis, depuis_libelle = feed_store.jalon_precedent(j)
        resume = feed_store.resume_depuis(items, depuis, maintenant)
        jalon = {"id": j["id"], "libelle": j["libelle"], "type": j["type"],
                 "cible": j["cible"].isoformat(), "depuis": depuis_libelle, **resume}
        if j["type"] == "sortie":
            # Les trois cartes du message « sorti » : officiel, actu majeure, RockstarMag (voir feed_store.derniers_par_type).
            jalon["derniers"] = feed_store.derniers_par_type(items, maintenant)
        a_annoncer.append(jalon)
    return a_annoncer, deja + [j["id"] for j in dus]


def depose_rockstarmag(articles):
    """Dépose les articles RockstarMag à annoncer, s'il y en a."""
    if not ROCKSTARMAG_FILE or not articles:
        return
    try:
        with open(ROCKSTARMAG_FILE, "w", encoding="utf-8") as f:
            json.dump(articles, f, ensure_ascii=False)
        print(f"  {len(articles)} article(s) RockstarMag déposé(s) -> {ROCKSTARMAG_FILE}")
    except OSError as e:
        print(f"  [notif] impossible d'écrire {ROCKSTARMAG_FILE} : {e}")


def depose_bilan(bilan):
    """Dépose le bilan du soir à annoncer, s'il y en a un."""
    if not BILAN_FILE or not bilan:
        return
    try:
        with open(BILAN_FILE, "w", encoding="utf-8") as f:
            json.dump(bilan, f, ensure_ascii=False)
        print(f"  bilan du soir déposé -> {BILAN_FILE} : {bilan['jj_mm']}, {bilan['total']} article(s)"
              + (", avec la semaine" if bilan.get("semaine") else ""))
    except OSError as e:
        print(f"  [notif] impossible d'écrire {BILAN_FILE} : {e}")


def depose_totaux_recap(totaux):
    """Dépose ce que le récapitulatif doit annoncer, s'il doit annoncer."""
    if not RECAP_TOTALS_FILE:
        return
    try:
        with open(RECAP_TOTALS_FILE, "w", encoding="utf-8") as f:
            json.dump(totaux, f, ensure_ascii=False)
        # Les aperçus sont résumés à leur nombre : cinq titres complets
        # noieraient la ligne dans un journal qu'on lit pour vérifier trois
        # chiffres.
        resume = {c: totaux.get(c, 0) for c in ATTENTE_COMPTEURS}
        print(f"  totaux du récapitulatif déposés -> {RECAP_TOTALS_FILE} : "
              f"{resume} + {len(totaux.get('apercus') or [])} aperçu(s)")
    except OSError as e:
        print(f"  [notif] impossible d'écrire {RECAP_TOTALS_FILE} : {e}")

def reporte_ou_annonce(attente, a_notifier, promus, officiels_du_run,
                       sommet_du_run, silence, depose=None):
    """Décide ce qui est annoncé maintenant et ce qui attend le matin.

    Extraite de main() le 22/09/2026, et pas par goût du découpage : cette
    arithmétique était le cœur du récapitulatif et AUCUN test ne pouvait
    l'exécuter, puisque rien dans la suite ne lance main(). C'est exactement
    le trou par lequel était passée la profondeur d'historique — une valeur
    changée, une fonction vérifiée, et un robot qui ne bougeait pas.

    Rend la nouvelle ardoise, et dépose les totaux au passage s'il y a
    quelque chose à annoncer. `depose` n'existe que pour les tests.
    """
    depose = depose or depose_totaux_recap

    # Les articles que le récapitulatif citera. apercus_recap accepte aussi
    # bien des articles complets que des aperçus déjà réduits, donc l'arriéré
    # de la nuit et la moisson du passage se mélangent et se reclassent
    # ensemble — officiels en tête, puis les plus récents, cinq au plus.
    #
    # `promus` entre dans le lot : un sujet qui vient de devenir majeur sans
    # qu'aucun article neuf ne soit arrivé déclenche un récapitulatif, et
    # c'est précisément l'article qu'on veut voir. Sans lui, l'alerte
    # « actu majeure » resterait le seul message du robot à ne montrer aucun
    # lien.
    apercus_du_run = feed_store.apercus_recap(
        list(attente.get("apercus") or ()) + list(a_notifier or ())
        + list(promus or ()))

    # Le nombre d'articles « actu majeure » de ce passage, pour que la section
    # dise « + N autres » juste. Un promu qui est aussi dans le lot ne compte
    # qu'une fois (dédoublonné sur le lien).
    majeurs_du_run = feed_store.compte_majeurs(list(a_notifier or ()) + list(promus or ()))

    if silence:
        # On se tait : les comptes s'ajoutent à ceux déjà en attente.
        suite = {
            "articles": attente["articles"] + len(a_notifier),
            "officiels": attente["officiels"] + officiels_du_run,
            # Un sommet est un maximum, pas une somme : trois passages à
            # quatre sources sur le même sujet, ça reste quatre sources.
            "sommet": max(attente["sommet"], sommet_du_run),
            "majeurs": attente["majeurs"] + majeurs_du_run,
            "apercus": apercus_du_run,
        }
        print(f"  Pause nocturne — {len(a_notifier)} article(s) mis de côté, "
              f"{suite['articles']} en attente du récapitulatif du matin "
              f"({len(suite['apercus'])} à citer).")
        return suite

    # On parle : le récapitulatif annonce ce passage ET tout l'arriéré, puis
    # l'ardoise est effacée.
    totaux = {
        "articles": attente["articles"] + len(a_notifier),
        "officiels": attente["officiels"] + officiels_du_run,
        "sommet": max(attente["sommet"], sommet_du_run),
        "majeurs": attente["majeurs"] + majeurs_du_run,
        "apercus": apercus_du_run,
    }
    if totaux["articles"] or totaux["sommet"] >= HOT_SOURCE_THRESHOLD:
        depose(totaux)
    if attente["articles"]:
        print(f"  Récapitulatif du matin : {len(a_notifier)} de ce passage "
              f"+ {attente['articles']} mis de côté cette nuit.")
    return attente_vide()


# "muette" et "cassee" décrivent la même conséquence — la source ne
# rapporte rien — et se distinguent seulement par la cause. Tout ce qui
# raisonne sur « cette source ne produit plus » doit donc les traiter
# ensemble : le compteur de passages muets, l'alerte Discord, le bilan du
# run. Les séparer ici ferait repartir le compteur à zéro le jour où une
# source muette devient cassée, et déclencherait une fausse alerte de
# rétablissement.
STATUTS_SANS_ARTICLE = ("muette", "cassee")


def ne_rapporte_rien(source):
    return source.get("status") in STATUTS_SANS_ARTICLE


# Nombre de passages conservés par source pour juger de ce qui est
# "normal". 12 passages = 6 heures : assez pour établir un régime de
# croisière, assez court pour qu'un site qui change de rythme ne traîne pas
# une référence obsolète pendant des jours.
#
# Sauf pour les sources en tour de rôle (ROTATION_REDDIT), qui n'empilent
# une valeur qu'un passage sur deux : leurs 12 valeurs couvrent 12 heures et
# non 6. C'est moins réactif, pas faux — la série reste une suite de volumes
# comparables entre eux, et un repos n'y écrit rien plutôt qu'un zéro.
HISTORIQUE_PASSAGES = 12

# Une source est "en baisse" quand ses derniers passages tombent nettement
# sous son propre régime. Seuils volontairement prudents : on cherche une
# chute franche, pas une variation de rythme éditorial.
BAISSE_RATIO = 0.35        # moins de 35 % de son habitude
BAISSE_PASSAGES = 3        # confirmée sur 3 passages de suite
BAISSE_PLANCHER = 8        # et seulement si l'habitude est assez fournie


def _serie(texte):
    """Lit une série stockée sous forme « 20,20,18,0 »."""
    valeurs = []
    for morceau in (texte or "").split(","):
        morceau = morceau.strip()
        if morceau.lstrip("-").isdigit():
            valeurs.append(int(morceau))
    return valeurs


def maj_historique_entrees(feed_infos, precedent):
    """Empile le nombre d'entrées de ce passage, par source.

    Stocké en chaîne « 20,20,18 » et non en liste : feed.json est écrit
    indenté et committé à chaque passage, une liste JSON y mettrait une
    ligne par valeur — 600 lignes de bruit dans chaque diff. Une chaîne
    tient sur une ligne par source et se lit tout aussi bien.

    Les réponses 304 ne sont pas empilées : elles ne disent rien du volume
    du flux, seulement qu'il n'a pas changé. Les compter comme des zéros
    ferait chuter la référence de toutes les sources bien élevées.

    Une source non interrogée non plus, et pour la même raison en plus fort :
    on ne sait même pas ce qu'elle aurait rendu. Un zéro empilé ici la ferait
    voir « en forte baisse » par sources_en_baisse un passage sur deux —
    exactement l'alerte que la rotation ne doit pas provoquer.
    """
    series = {}
    for fid, info in feed_infos.items():
        passe = _serie((precedent or {}).get(fid))
        if not info.get("not_modified") and not info.get("non_interrogee"):
            passe.append(int(info.get("raw_count", 0) or 0))
        passe = passe[-HISTORIQUE_PASSAGES:]
        if passe:
            series[fid] = ",".join(str(v) for v in passe)
    return series


def sources_en_baisse(series):
    """Sources dont le volume s'est effondré sans pour autant tomber à zéro.

    Le cas que rien ne détectait : une source qui passe de 30 entrées à 3
    reste « ok » — elle répond, elle renvoie quelque chose. Elle a pourtant
    perdu 90 % de sa couverture, et personne ne le voit avant de comparer
    deux journaux à la main.
    """
    en_baisse = {}
    for fid, texte in (series or {}).items():
        valeurs = _serie(texte)
        if len(valeurs) < BAISSE_PASSAGES + 2:
            continue
        recents = valeurs[-BAISSE_PASSAGES:]
        avant = sorted(valeurs[:-BAISSE_PASSAGES])
        if not avant:
            continue
        habituel = avant[len(avant) // 2]      # médiane, insensible à un pic
        if habituel < BAISSE_PLANCHER:
            continue
        if all(v <= habituel * BAISSE_RATIO for v in recents):
            en_baisse[fid] = {"habituel": habituel, "recents": recents}
    return en_baisse


def _chrono_precedent(valeur, maintenant):
    """Relit une entrée de `sources_silence`, quelle que soit sa forme.

    L'ancienne forme était un simple nombre de passages. Elle ne porte
    aucune date, donc on ne peut pas reconstituer depuis quand la panne
    dure : on repart de maintenant. Ça ne peut que RETARDER une alerte de
    24 h, jamais en déclencher une fausse — le bon sens du choix par
    défaut quand on migre un état persistant.
    """
    if isinstance(valeur, dict):
        return {"depuis": valeur.get("depuis") or maintenant.isoformat(),
                "succes": int(valeur.get("succes") or 0),
                "alertee": bool(valeur.get("alertee"))}
    if valeur:
        return {"depuis": maintenant.isoformat(), "succes": 0, "alertee": False}
    return None


def lis_silence_precedent(stored):
    """Le suivi des sources muettes du passage précédent, toujours sous forme de dictionnaire.

    Ce qui vient de feed.json est une entrée non fiable : du 18/11/2026 (PR M) au 21/11, le robot y a écrit `false`, puis `true` la nuit, et le passage suivant a planté sur
    `.get` d'un booléen (panne du 21/11 à 02h00 Paris). Tout ce qui n'est pas un dictionnaire repart d'un suivi vide : le robot le réécrit juste au passage même.
    """
    valeur = (stored or {}).get("sources_silence")
    return valeur if isinstance(valeur, dict) else {}


def suivre_sources_muettes(health, silence_precedent, maintenant=None):
    """Suit DEPUIS QUAND chaque source ne rapporte plus rien.

    `sources_health` dit si une source est muette MAINTENANT. Seule la
    durée distingue une panne réelle d'un hoquet : un flux peut répondre
    503 une fois sans être mort. On garde donc, par source et dans
    feed.json faute d'autre stockage persistant, la date du premier échec.

    En heures et non en passages : voir DEAD_SOURCE_HOURS. Un passage n'est
    pas une unité de temps.

    Le chronomètre ne repart à zéro qu'après REPRISE_CONFIRMEE passages
    réussis d'affilée. Une source qui alterne réussite et échec garde donc
    son chronomètre en marche et finit par être signalée, alors qu'une
    seule réussite suffirait à la rendre invisible pour toujours. Tant que
    la reprise n'est pas confirmée, la source reste dans le suivi mais
    n'est plus « muette » pour autant : c'est `sources_health` qui dit
    l'état courant, pas ce dictionnaire.

    Renvoie (suivi, alertes). Une alerte n'est émise qu'au moment où l'état
    BASCULE — à la panne confirmée, puis au retour. Sans ça le robot
    répéterait la même mauvaise nouvelle 48 fois par jour.
    """
    maintenant = maintenant or datetime.now(timezone.utc)
    limite = timedelta(hours=DEAD_SOURCE_HOURS)
    suivi = {}
    alertes = []
    for source in health:
        sid = source["id"]
        chrono = _chrono_precedent((silence_precedent or {}).get(sid), maintenant)

        # Une source non interrogée n'apporte AUCUNE information sur son
        # état : son chronomètre est reconduit tel quel, sans échec ni
        # réussite. Les deux branches suivantes lui feraient dire le
        # contraire de la vérité — la première la déclarerait tombée au bout
        # de DEAD_SOURCE_HOURS, et la seconde, pire encore, compterait ses
        # tours de repos comme des réussites et annoncerait le RETOUR d'une
        # source qu'on n'a jamais rappelée. La fausse bonne nouvelle est
        # celle qui coûte le plus cher : elle clôt le dossier.
        if source.get("status") == "en_attente":
            if chrono is not None:
                suivi[sid] = chrono
            continue

        if ne_rapporte_rien(source):
            if chrono is None:
                chrono = {"depuis": maintenant.isoformat(), "succes": 0,
                          "alertee": False}
            # Un échec annule les réussites accumulées : la reprise doit
            # être consécutive, sinon une source un coup sur deux
            # finirait par cumuler ses bons passages et se croire guérie.
            chrono["succes"] = 0
            debut = feed_store.parse_date_key(chrono["depuis"])
            ecoule = maintenant - debut
            # `alertee` remplace l'égalité stricte d'avant : avec une durée,
            # la condition reste vraie à tous les passages suivants.
            if ecoule >= limite and not chrono["alertee"]:
                chrono["alertee"] = True
                alertes.append({"type": "tombee", "name": source["name"],
                                "heures": round(ecoule.total_seconds() / 3600, 1)})
            suivi[sid] = chrono
        elif chrono is not None:
            chrono["succes"] += 1
            if chrono["succes"] >= REPRISE_CONFIRMEE:
                if chrono["alertee"]:
                    ecoule = maintenant - feed_store.parse_date_key(chrono["depuis"])
                    alertes.append({"type": "retour", "name": source["name"],
                                    "heures": round(ecoule.total_seconds() / 3600, 1)})
                # Rétablie : on cesse de la suivre. Une entrée par source en
                # bonne santé gonflerait feed.json de 50 lignes inutiles à
                # chaque passage.
                continue
            suivi[sid] = chrono
    return suivi, alertes


# En dessous de ce nombre de tentatives, un passage ne prouve rien : deux
# liens ratés peuvent l'être pour deux mauvais jours chez Google.
DECODAGE_MIN_POUR_JUGER = 10


def suit_le_decodage(tentatives, echecs, precedent, absent=None, maintenant=None, coupe=False):
    """Dit si le décodage Google News est tombé, et n'alerte qu'au basculement.

    Même principe que suivre_sources_muettes, et pour la même raison : une
    alerte à chaque passage, c'est 24 messages par jour qu'on finit par ne
    plus lire. On ne signale donc que le moment où l'état change.

    Trois cas, dans cet ordre :

    - la bibliothèque ne s'importe pas : panne certaine, et c'est
      exactement celle du 03/10/2026, restée muette trois jours parce que
      l'ImportError était avalée en silence (voir HAS_DECODER) ;
    - assez de tentatives, et TOUTES ratées : le décodeur répond encore mais
      ne décode plus rien — l'autre forme qu'a prise la même panne après la
      montée de version du 05/10 ;
    - au moins un succès : tout va bien.

    Un passage sans tentative (aucun lien Google News neuf) ne juge de rien
    et reconduit l'état précédent tel quel. Rend (etat, alertes).

    `coupe` : le coupe-circuit 429 s'est ouvert. Un seul passage ainsi coupé
    n'alerte pas (Google limite, l'heure suivante reprend) ; on le note dans
    l'état, et c'est le second de suite qui vaut une panne (29/12/2026).
    """
    maintenant = maintenant or datetime.now(timezone.utc)
    avant = dict(precedent or {})
    etait_casse = bool(avant.get("casse"))

    if not absent and tentatives > 0:
        deja_coupe = avant.pop("coupe", False)
        if coupe and echecs >= tentatives and not etait_casse and not deja_coupe:
            return {**avant, "coupe": True}, []

    if absent:
        casse, raison = True, f"bibliothèque inimportable — {absent}"
    elif tentatives >= DECODAGE_MIN_POUR_JUGER and echecs >= tentatives:
        casse, raison = True, f"{echecs} tentative(s) sur {tentatives}, toutes en échec"
    elif tentatives > 0 and echecs < tentatives:
        casse, raison = False, ""
    else:
        return avant, []

    if casse == etait_casse:
        # L'état n'a pas changé : on garde la date de bascule d'origine,
        # sinon « depuis » repartirait de zéro à chaque passage.
        if casse:
            avant["raison"] = raison
        return avant, []

    if casse:
        return ({"casse": True, "raison": raison,
                 "depuis": maintenant.isoformat()},
                [{"type": "decodage-casse", "raison": raison}])

    heures = None
    if avant.get("depuis"):
        ecoule = maintenant - feed_store.parse_date_key(avant["depuis"])
        heures = round(ecoule.total_seconds() / 3600, 1)
    return {}, [{"type": "decodage-ok", "heures": heures}]


# Identifiant réservé au décodage Google News dans le journal d'incidents.
#
# Il n'est pas une source de FEEDS, mais il tombe comme une source, il est
# suivi comme une source (suit_le_decodage a la même forme que
# suivre_sources_muettes), et sa panne du 03/10/2026 — trois jours, 851
# articles abîmés — est le plus gros incident que le projet ait connu. Un
# journal d'incidents qui l'oublierait raterait sa cible.
#
# Les deux soulignés le mettent hors d'atteinte d'un vrai identifiant de
# source : check_sources_sync vérifie que ceux de FEEDS sont uniques, aucun
# ne peut prendre cette forme par accident.
ID_DECODAGE = "__decodage__"

NOM_DECODAGE = "Décodage Google News"


def source_nocturne(sid):
    """Cette source est-elle déclarée `tombe_la_nuit` dans FEEDS ?

    Les deux flux YouTube ne répondent plus entre 4 h et 8 h du matin — 17
    nuits sur les 19 observées depuis le 1er septembre. Le journal
    (JOURNAL.md) le documente depuis le 16/09/2026 et personne n'a jamais eu à agir : c'est
    un horaire, pas une panne.

    Lu dans FEEDS à chaque appel plutôt que figé en constante : un test qui
    remplace le catalogue doit pouvoir changer la réponse, et parcourir 63
    entrées deux fois par heure ne coûte rien.
    """
    for feed in FEEDS:
        if feed.get("id") == sid:
            return bool(feed.get("tombe_la_nuit"))
    return False


def incidents_termines(health, silence_precedent, suivi, maintenant=None):
    """Les pannes de source qui viennent de se CLORE, à ce passage.

    Déduite plutôt que posée dans suivre_sources_muettes : une source
    rétablie est exactement celle qui était suivie avant et ne l'est plus
    après. Le calculer ici évite de changer la signature de cette
    fonction-là, et donc de toucher aux six contrôles qui l'appellent.

    Deux cas ne sont PAS des rétablissements, et les confondre ferait écrire
    des incidents imaginaires :

    - une source au repos (tour de rôle) garde son chronomètre dans `suivi`,
      donc elle n'en sort pas. Le test `sid in suivi` suffit ;
    - une source RETIRÉE de FEEDS sort du suivi sans être revenue de quoi
      que ce soit. Elle n'a plus d'état dans `health` : c'est ce qui la
      distingue.
    """
    maintenant = maintenant or datetime.now(timezone.utc)
    etats = {s["id"]: s for s in health}
    finis = []
    for sid, chrono in (silence_precedent or {}).items():
        if sid in suivi or sid not in etats:
            continue
        debut = chrono.get("depuis")
        if not debut:
            continue
        ecoule = maintenant - feed_store.parse_date_key(debut)
        incident = {"source": sid, "nom": etats[sid].get("name") or sid,
                    "debut": debut, "fin": maintenant.isoformat(),
                    "heures": round(ecoule.total_seconds() / 3600, 1),
                    "alertee": bool(chrono.get("alertee"))}
        # Marqué, pas écarté : feed_store.incident_notable décide de la
        # LISTE, le compteur par source prend tout le monde. Une source
        # nocturne qui se mettrait à tomber en plein jour verrait quand
        # même son compteur grimper.
        if source_nocturne(sid):
            incident["routine"] = True
        finis.append(incident)
    return finis


def incident_de_decodage(precedent, etat, maintenant=None):
    """L'incident clos du décodage, s'il vient de se rétablir. [] sinon.

    Même raisonnement qu'au-dessus, appliqué à suit_le_decodage : elle rend
    un état vide au rétablissement, et jette ce qu'elle savait de la panne.
    """
    if not (precedent or {}).get("casse") or etat:
        return []
    maintenant = maintenant or datetime.now(timezone.utc)
    debut = precedent.get("depuis")
    if not debut:
        return []
    ecoule = maintenant - feed_store.parse_date_key(debut)
    heures = round(ecoule.total_seconds() / 3600, 1)
    return [{"source": ID_DECODAGE, "nom": NOM_DECODAGE, "debut": debut,
             "fin": maintenant.isoformat(), "heures": heures,
             # Le décodage n'a pas de seuil d'attente : dès qu'il est jugé
             # cassé, l'alerte part. Un incident de décodage est donc
             # toujours un incident qui a été annoncé.
             "alertee": True}]


def write_source_alerts_file(alertes):
    """Dépose les alertes de source pour l'étape de notification."""
    if not SOURCE_ALERTS_FILE or not alertes:
        return
    try:
        with open(SOURCE_ALERTS_FILE, "w", encoding="utf-8") as f:
            json.dump(alertes, f, ensure_ascii=False)
        print(f"  {len(alertes)} alerte(s) de source déposée(s) -> {SOURCE_ALERTS_FILE}")
    except OSError as e:
        # Comme pour les articles : une alerte non transmise ne doit jamais
        # faire échouer la collecte.
        print(f"  [alerte] impossible d'écrire {SOURCE_ALERTS_FILE} : {e}")


def write_promoted_items_file(promus):
    """Dépose les articles devenus majeurs, à destination des notifications."""
    if not PROMOTED_ITEMS_FILE or not promus:
        return
    try:
        with open(PROMOTED_ITEMS_FILE, "w", encoding="utf-8") as f:
            json.dump(promus, f, ensure_ascii=False)
        print(f"  {len(promus)} article(s) devenu(s) majeur(s) déposé(s) -> {PROMOTED_ITEMS_FILE}")
    except OSError as e:
        print(f"  [notif] impossible d'écrire {PROMOTED_ITEMS_FILE} : {e}")


def write_new_items_file(new_items):
    """Dépose les nouveaux articles pour l'étape de notification.

    La notification Discord n'est plus envoyée d'ici : elle a lieu APRÈS que
    le workflow a réellement publié docs/feed.json. Sinon une panne de push
    annonçait des articles jamais publiés, puis l'exécution suivante les
    réannonçait (arrivé les 26/08 et 28/08)."""
    if not NEW_ITEMS_FILE:
        return
    try:
        with open(NEW_ITEMS_FILE, "w", encoding="utf-8") as f:
            json.dump(new_items, f, ensure_ascii=False)
        print(f"  {len(new_items)} nouvel(le)(s) article(s) déposé(s) pour notification -> {NEW_ITEMS_FILE}")
    except OSError as e:
        # Ne doit jamais faire échouer la collecte : au pire il n'y a pas de
        # notification, les articles eux-mêmes sont bien publiés.
        print(f"  [notif] impossible d'écrire {NEW_ITEMS_FILE} : {e}")


def repare_vignettes_stockees(items):
    """Remplace, dans l'historique, les fausses images des vidéos YouTube.

    Corriger la collecte ne suffit pas : un article déjà connu n'y repasse
    jamais, il est simplement rechargé depuis feed.json. Sans cette passe,
    les 17 vidéos déjà publiées garderaient éternellement l'URL du lecteur
    Flash — c'est-à-dire exactement le symptôme qu'on vient de corriger.

    Même raison d'être que recheck_official_status juste en dessous, et
    même prudence : on ne touche qu'aux images dont on peut PROUVER
    qu'elles n'en sont pas, pas à toutes celles qui n'ont pas d'extension
    dans l'URL. Un CDN qui sert une image depuis un chemin sans .jpg est
    parfaitement légitime.
    """
    reparees = 0
    for item in items:
        image = item.get("image") or ""
        # La signature du défaut : l'ancienne URL du lecteur, /v/{id}.
        if "youtube.com/v/" not in image:
            continue
        vraie = vignette_youtube(image) or vignette_youtube(item.get("link", ""))
        if vraie and vraie != image:
            item["image"] = vraie
            reparees += 1
    if reparees:
        print(f"Correction rétroactive : {reparees} vignette(s) de vidéo "
              f"remise(s) d'aplomb (lecteur Flash -> miniature)")
    return items


# Une source débaptisée laisse ses anciens articles orphelins : ils portent
# un nom qui n'existe plus dans FEEDS, donc ils ne comptent plus pour la
# santé de leur source et l'audit les signale sans fin. Neuf articles
# étaient dans ce cas au 30/08/2026.
#
# Une correspondance EXPLICITE, jamais une devinette : un nom proche ne
# prouve rien. Et le domaine du lien doit confirmer, parce que ce qui compte
# est qui publie — même règle que pour le statut officiel.
# Le domaine peut valoir None : voir juste en dessous pourquoi, et quand.
SOURCES_RENOMMEES = {
    "RockstarMag.fr": ("RockstarMag", "rockstarmag.fr"),
    # Flux directs retirés le 29/12/2026 (403) : leurs articles passent sous
    # la recherche « Journal du Geek », qui couvre le même média.
    "Journal du Geek (tag)": ("Journal du Geek", "journaldugeek.com"),
    "Journal du Geek (flux natif)": ("Journal du Geek", "journaldugeek.com"),
    # Rebaptisées le 16/09/2026. Elles s'annonçaient comme des flux ciblés
    # — un fil d'annonces Rockstar, un fil Netflix — alors que Google News
    # ne traite ni « Netflix » ni « (announce OR reveals OR confirms) »
    # comme un filtre : seulement comme un poids de pertinence. Elles
    # apportaient ce jour-là 261 et 127 articles exclusifs, soit la 3e et
    # la 5e source du fil, ce qu'aucune requête réellement ciblée ne peut
    # faire. Ce sont deux recherches larges, elles portent désormais le nom
    # des quatre autres.
    #
    # Domaine None, et c'est le point délicat : le garde-fou de domaine
    # vérifie QUI PUBLIE, ce qui prouve l'identité d'une source-éditeur
    # comme RockstarMag. Une recherche d'agrégateur, elle, renvoie vers
    # cinquante domaines différents — exiger un domaine n'écarterait pas un
    # faux rapprochement, il empêcherait purement et simplement la
    # correction. Ce qui fait preuve ici, c'est que l'ancien nom
    # n'appartenait qu'à cette source et n'existe plus nulle part.
    "Rockstar Games (annonces)": ("Google News (annonces Rockstar)", None),
    "GTA 6 x Netflix": ("Google News (Netflix)", None),
}


# Identifiants retirés de FEEDS. Les journaux de santé publiés les citent encore
# entre la fusion du retrait et le passage suivant du robot, qui les reconstruit
# depuis FEEDS : le contrôle des données tolère ceux-là, et ceux-là seulement.
SOURCES_RETIREES = {"jdg-natif", "jdg-site", "gta6times", "reddit-leaks", "reddit-gta6-suivi"}
# Noms sans successeur dont les articles déjà publiés restent dans le fil, sous
# leur nom : les effacer serait une perte, et ce sont bien eux qui les ont écrits.
NOMS_CONSERVES = {"GTA6 Times"}


def _nom_actuel(nom, lien, connus):
    """Nom de remplacement d'une source débaptisée, ou None si rien à faire."""
    cible = SOURCES_RENOMMEES.get(nom)
    if not cible:
        return None
    remplacant, domaine = cible
    if remplacant not in connus:
        return None
    if domaine is None:
        return remplacant
    try:
        if domaine not in urlparse(lien or "").netloc.lower():
            return None
    except Exception:
        return None
    return remplacant


def repare_dates_epoque(items, maintenant=None):
    """Remplace une date d'époque Unix par celle de la première réparation.

    normalize_date refuse désormais l'époque à l'entrée, mais l'historique
    n'est jamais rejoué : sans cette reprise, les articles déjà engrangés
    garderaient leur 01/01/1970 pour toujours — et ceux qui sont protégés de
    l'élagage, comme la page de support de Rockstar, n'en sortiraient jamais.

    Idempotente : une fois la date corrigée, les passages suivants ne
    touchent plus à rien. Renvoie le nombre d'articles réparés.
    """
    quand = (maintenant or datetime.now(timezone.utc)).isoformat()
    repares = 0
    for item in items:
        if feed_store.parse_date_key(item.get("date")) == feed_store.DATE_FLOOR:
            item["date"] = quand
            repares += 1
    if repares:
        print(f"Correction rétroactive : {repares} article(s) daté(s) de l'époque "
              f"Unix repositionné(s) à aujourd'hui")
    return items


def repare_noms_de_sources(items):
    """Rebranche les articles d'une source débaptisée sur son nom actuel.

    Les « autres sources » sont traitées aussi. Elles portent le même nom de
    source que l'article principal, et la version précédente les oubliait :
    un article pouvait donc afficher, sous son nom de source corrigé, une
    liste de reprises encore étiquetées à l'ancien. Vingt-cinq étaient dans
    ce cas au moment des renommages du 16/09/2026.
    """
    connus = {feed["name"] for feed in FEEDS}
    corriges = 0
    reprises = 0
    for item in items:
        nom = _nom_actuel(item.get("source"), item.get("link"), connus)
        if nom:
            item["source"] = nom
            corriges += 1
        for autre in (item.get("extraSources") or []):
            nom = _nom_actuel(autre.get("source"), autre.get("link"), connus)
            if nom:
                autre["source"] = nom
                reprises += 1
    if corriges or reprises:
        print(f"Correction rétroactive : {corriges} article(s) et {reprises} "
              f"reprise(s) rebranché(s) sur le nom actuel de leur source")
    return items


def repare_langues(items):
    """Donne sa langue à un article qui n'en a pas, d'après sa source.

    Jusqu'au 23/09/2026, 39 sources sur 63 n'avaient pas de champ `lang` —
    toutes anglophones : Google News (EN), IGN, GameSpot, Polygon, Game Rant,
    Reddit… Leurs articles partaient donc sans langue, et 1 210 des 1 873
    articles du fil n'en avaient pas. Deux conséquences, dont une visible :
    l'onglet « News EN » de l'app ne montrait qu'une minorité des articles
    anglais, et une statistique FR/EN aurait été fausse.

    Les sources sont corrigées dans FEEDS ; cette passe répare ce qui a déjà
    été publié. Elle ne fait que COMPLÉTER : un article qui porte déjà une
    langue n'est jamais réétiqueté, et une source inconnue (renommée ou
    retirée depuis) laisse l'article tel quel plutôt que de lui en supposer
    une. Idempotente.
    """
    langue_de = {feed["name"]: feed["lang"] for feed in FEEDS if feed.get("lang")}
    repares = 0
    for item in items:
        if item.get("lang"):
            continue
        lang = langue_de.get(item.get("source"))
        if lang:
            item["lang"] = lang
            repares += 1
    if repares:
        print(f"Correction rétroactive : {repares} article(s) sans langue "
              f"étiqueté(s) d'après leur source")
    return items


def retire_pages_hors_langue(items):
    """Retire du fil ce qui n'y a pas sa place : mauvaise langue, cotation.

    La collecte les écarte depuis le 23/09/2026 ; cette passe retire celles
    qui étaient déjà entrées — la version allemande de l'annonce de l'album,
    et sa version mexicaine rattachée comme « autre source » à l'article
    anglais. Décidé par Antoni : l'anglais et le français seulement, y compris
    pour ce qui était déjà publié. L'article anglais, lui, reste.

    S'y ajoutent depuis le 06/10/2026 les pages de cours de jeton — voir
    BOURSES_CRYPTO. Quatre étaient entrées sous le nom d'un jeton « RICH OFF
    GTA 6 », servies par Coinbase, OKX et Binance.

    Rend la liste filtrée : un article retiré ne doit plus être compté nulle
    part. Idempotente.
    """
    gardes = []
    retires = 0
    sources_retirees = 0
    def ecartee(lien):
        return page_rockstar_hors_langue(lien) or page_de_cotation_crypto(lien)

    for item in items:
        if ecartee(item.get("link", "")):
            retires += 1
            continue
        autres = item.get("extraSources")
        if autres:
            restent = [x for x in autres if not ecartee(x.get("link", ""))]
            if len(restent) != len(autres):
                sources_retirees += len(autres) - len(restent)
                if restent:
                    item["extraSources"] = restent
                else:
                    item.pop("extraSources", None)
        gardes.append(item)
    if retires or sources_retirees:
        print(f"Correction rétroactive : {retires} page(s) écartée(s) et "
              f"{sources_retirees} « autre(s) source(s) » — mauvaise langue "
              f"d'une page Rockstar, ou page de cours de jeton")
    return gardes


def repare_attributions_croisees(items):
    """Retire les « autres sources » qui pointent vers un AUTRE article du fil.

    Une source supplémentaire est censée dire « cette rédaction couvre le
    même sujet ». Quand son lien est le lien PRINCIPAL d'un autre article
    de l'historique, ce n'est pas la même actu vue deux fois : c'est un
    rapprochement erroné, et le lecteur qui clique atterrit sur un autre
    sujet. `audit_donnees.py` les signale depuis le 30/08/2026 sans que
    rien ne vienne les corriger.

    Corrigé rétroactivement parce que rien d'autre ne le fera : un article
    déjà stocké ne repasse jamais par la collecte. Même mécanique que
    repare_vignettes_stockees et recheck_official_status.

    Ne touche QU'AUX liens qui existent par ailleurs comme article à part
    entière — donc à des rapprochements dont on peut prouver qu'ils sont
    faux, jamais à une source supplémentaire légitime.
    """
    principaux = {i.get("link") for i in items if i.get("link")}
    retires = 0
    for item in items:
        autres = item.get("extraSources")
        if not autres:
            continue
        gardes = [s for s in autres
                  if s.get("link") not in principaux or s.get("link") == item.get("link")]
        if len(gardes) != len(autres):
            retires += len(autres) - len(gardes)
            if gardes:
                item["extraSources"] = gardes
            else:
                item.pop("extraSources", None)
    if retires:
        print(f"Correction rétroactive : {retires} « autre(s) source(s) » "
              f"retirée(s) — elles pointaient vers un autre article du fil")
    return items


# Vignette que Google News sert à la place de celle de l'article : la même
# pour tous, reconnaissable à son hôte. Un article qui la porte n'a pas de
# vraie miniature, il a celle du kiosque.
VIGNETTE_GOOGLE_NEWS = "lh3.googleusercontent.com"

# Budget de temps de la repasse de décodage, en secondes. Antoni a demandé
# « tout d'un coup » (06/10/2026) plutôt que par petits lots ; ce budget est
# le filet qui va avec. Le workflow coupe le job à 20 minutes, et un job
# coupé ne publie RIEN — ni les articles du jour, ni les réparations déjà
# faites. Mieux vaut en réparer 300 et publier que 453 et tout perdre. Ce
# qui dépasse repart au passage suivant, puisque rien n'est mis en cache
# tant que le décodage échoue.
BUDGET_REDECODAGE_S = 300


def redecode_liens_stockes(items, decoded_cache=None, budget_s=BUDGET_REDECODAGE_S,
                           horloge=time.monotonic):
    """Re-décode les liens restés sur news.google.com dans l'historique.

    Entre le 03/10/2026 17h23 et le 06/10 07h33, selectolax 1.0 a rendu le
    décodeur inimportable et 453 articles sont entrés avec leur lien de
    kiosque au lieu de celui de l'article (voir requirements.txt). Ils ne
    repassent jamais par la collecte : sans cette passe, ils garderaient
    pour toujours le mauvais lien, le favicon de Google au lieu de celui du
    média, et sa vignette grise.

    Ce qu'elle fait pour chaque lien re-décodé :

    - l'ancien lien part dans `source_link`. Ce n'est pas de l'archivage :
      l'app s'en sert pour retrouver l'article dans ce qui est déjà lu, et
      ne pas remettre 453 articles en « non lus ». Le champ existe déjà et
      sert déjà au cache de décodage, rien de nouveau n'est publié ;
    - la vignette du kiosque est effacée, pour que la récupération de
      miniatures qui tourne plus loin aille chercher la vraie sur la page.

    Le statut officiel n'est PAS recalculé ici : recheck_official_status
    s'en charge au même passage, et c'est son travail. Cette passe lui rend
    simplement des liens sur lesquels il peut enfin se prononcer.

    Rend (items, nombre réparé, articles privés de leur vignette). La
    dernière liste est à passer à fetch_missing_images : elle ne regarde
    d'ordinaire que les articles NEUFS, et ceux-ci sont de l'historique —
    sans elle, ils resteraient sans miniature pour toujours.

    Idempotente : un article déjà décodé n'a plus de lien news.google.com,
    donc plus rien à faire.
    """
    a_reparer = [i for i in items if "news.google.com" in (i.get("link") or "")]
    if not a_reparer:
        return items, 0, []

    debut = horloge()
    sans_vignette = []
    repares = 0
    restants = len(a_reparer)
    # Par paquets, pour rendre la main entre deux : le budget ne peut être
    # vérifié qu'entre deux lots, pas au milieu d'un appel réseau.
    PAQUET = 40
    for depart in range(0, len(a_reparer), PAQUET):
        if horloge() - debut >= budget_s:
            print(f"  [redécodage] budget de {budget_s} s atteint — "
                  f"{restants} article(s) repris au passage suivant")
            break
        lot = a_reparer[depart:depart + PAQUET]
        resolus = predecode_links([i["link"] for i in lot], decoded_cache)
        avant = repares
        for item in lot:
            vrai = resolus.get(item["link"])
            if not vrai or vrai == item["link"]:
                continue
            item["source_link"] = item["link"]
            item["link"] = vrai
            if VIGNETTE_GOOGLE_NEWS in (item.get("image") or ""):
                item["image"] = None
                sans_vignette.append(item)
            repares += 1
            restants -= 1
        # Rien de réparé sur tout un paquet : Google refuse (limitation, ou
        # panne). Insister sur 400 liens ne ferait qu'aggraver le refus et
        # brûler le passage — on s'arrête, le suivant reprendra.
        if repares == avant:
            print("  [redécodage] aucun lien résolu sur ce lot — arrêt, "
                  "reprise au passage suivant")
            break

    if repares:
        print(f"Correction rétroactive : {repares} lien(s) Google News re-décodé(s) "
              f"— l'ancien lien est conservé pour retrouver les articles déjà lus")
        if sans_vignette:
            print(f"  dont {len(sans_vignette)} vignette(s) de kiosque effacée(s), "
                  f"à remplacer par la vraie")
    return items, repares, sans_vignette


# L'archive a sa propre enveloppe de temps, plus courte : l'essentiel de son
# travail est GRATUIT (les liens du fil, déjà résolus au-dessus, lui sont
# donnés par le cache), et il ne lui reste à décoder que les articles sortis
# de la fenêtre — 55 sur 453 au 06/10/2026.
BUDGET_REDECODAGE_ARCHIVE_S = 90


def redecode_archives(decoded_cache=None, liens_du_fil=(),
                      repertoire=feed_store.ARCHIVE_DIR,
                      budget_s=BUDGET_REDECODAGE_ARCHIVE_S,
                      horloge=time.monotonic, maintenant=None,
                      cherche_miniatures=None):
    """Applique la même réparation que redecode_liens_stockes à l'archive.

    Pourquoi une passe séparée plutôt que de laisser `archiver` recopier le
    fil réparé : l'archive garde ce que le fil a perdu. Au 06/10/2026 elle
    comptait 453 liens de kiosque contre 398 dans le fil — les 55 autres ne
    sont plus nulle part ailleurs, et aucune autre passe ne viendrait
    jamais les chercher.

    Et sans elle, la réparation du fil ABÎMERAIT l'archive : `archiver`
    fusionne par lien. Un article dont le lien change y entrerait une
    seconde fois sous son vrai lien, à côté de sa copie restée sous le lien
    news.google.com, que plus rien ne viendrait retirer. Cette passe
    corrige la copie archivée EN PLACE, donc la fusion retrouve sa clé.

    `liens_du_fil` sert à ne pas payer deux fois les miniatures : un
    article encore dans le fil verra sa copie d'archive écrasée par celle
    du fil quelques lignes plus loin, c'est là qu'elle est cherchée.

    Rend (nombre réparé, mois réécrits). Idempotente, et soumise au même
    garde-fou que tout ce qui réécrit l'archive : un mois dont une tranche
    est illisible n'est pas touché.
    """
    if cherche_miniatures is None:
        cherche_miniatures = fetch_missing_images
    cache = decoded_cache if decoded_cache is not None else {}
    liens_du_fil = set(liens_du_fil)

    debut = horloge()
    total = 0
    reecrits = {}          # mois -> articles, gardés pour ne pas relire le disque
    vignettes_a_chercher = []
    for mois in feed_store.mois_archives(repertoire):
        items, illisibles = feed_store.lire_mois_pour_reecriture(mois, repertoire)
        if illisibles:
            print(f"  [archive] {mois} NON re-décodé : tranche(s) illisible(s) "
                  f"({', '.join(illisibles)})")
            continue
        a_reparer = [i for i in items if "news.google.com" in (i.get("link") or "")]
        if not a_reparer:
            continue

        # Le cache d'abord, et sans regarder l'horloge : ce sont les liens
        # que le fil vient de résoudre, ils ne coûtent rien.
        resolus = {}
        restants = []
        for item in a_reparer:
            vrai = cache.get(item["link"])
            if vrai and vrai != item["link"]:
                resolus[item["link"]] = vrai
            else:
                restants.append(item)

        # Puis le réseau, pour ce que le fil n'a pas vu passer.
        PAQUET = 40
        for depart in range(0, len(restants), PAQUET):
            if horloge() - debut >= budget_s:
                print(f"  [archive] budget de {budget_s} s atteint — "
                      f"{len(restants) - depart} article(s) au passage suivant")
                break
            lot = restants[depart:depart + PAQUET]
            gagnes = {brut: vrai
                      for brut, vrai in predecode_links([i["link"] for i in lot], cache).items()
                      if vrai and vrai != brut}
            resolus.update(gagnes)
            if not gagnes:
                print("  [archive] aucun lien résolu sur ce lot — arrêt")
                break

        if not resolus:
            continue

        # La refusion par lien n'est pas décorative : deux liens de kiosque
        # différents peuvent mener au même article, et ils feraient alors
        # doublon sous la même clé.
        fusion = {}
        repares = 0
        for item in items:
            vrai = resolus.get(item.get("link"))
            if vrai:
                item["source_link"] = item["link"]
                item["link"] = vrai
                if VIGNETTE_GOOGLE_NEWS in (item.get("image") or ""):
                    item["image"] = None
                    # Un article encore dans le fil verra sa copie d'archive
                    # écrasée par celle du fil quelques lignes plus loin :
                    # c'est là que sa miniature est cherchée, pas ici.
                    if vrai not in liens_du_fil:
                        vignettes_a_chercher.append(item)
                repares += 1
            if item.get("link"):
                fusion[item["link"]] = item

        ranges = feed_store.sort_items(list(fusion.values()))
        feed_store.ecrire_mois(mois, ranges, repertoire, maintenant)
        reecrits[mois] = ranges
        total += repares
        doublons = len(items) - len(fusion)
        detail = f", {doublons} doublon(s) ainsi révélé(s)" if doublons else ""
        print(f"  [archive] {mois} : {repares} lien(s) re-décodé(s){detail}")

    # Les miniatures APRÈS l'écriture des mois, et c'est délibéré : si le
    # job est coupé pendant cette recherche, l'archive est déjà réparée et
    # le passage suivant n'a plus que les miniatures à finir. Dans l'autre
    # ordre, tout serait à refaire.
    if vignettes_a_chercher:
        print(f"\n  [archive] {len(vignettes_a_chercher)} article(s) sortis du fil "
              f"à pourvoir d'une vraie miniature")
        if cherche_miniatures(vignettes_a_chercher):
            # `items` sont les objets eux-mêmes : ils portent déjà la
            # miniature trouvée, il suffit de réécrire les mois concernés.
            trouves = {id(i) for i in vignettes_a_chercher if i.get("image")}
            for mois, items in reecrits.items():
                if any(id(i) in trouves for i in items):
                    feed_store.ecrire_mois(mois, items, repertoire, maintenant)

    if total:
        print(f"Correction rétroactive de l'archive : {total} lien(s) re-décodé(s) "
              f"sur {len(reecrits)} mois ({', '.join(sorted(reecrits))})")
    return total, sorted(reecrits)


def recheck_official_status(items):
    """Recalcule les drapeaux d'onglet sur les articles déjà stockés.

    L'historique est rechargé tel quel, sans jamais repasser dans le
    pipeline de collecte : sans cette passe, un article mal classé le
    resterait indéfiniment.

    Elle corrige dans LES DEUX SENS. Ne rétrograder que les faux officiels,
    comme avant, laissait à l'abandon le défaut inverse : un article publié
    par Rockstar ou Rockstar Mag mais découvert par Google News n'avait
    jamais été marqué, et rien ne serait jamais venu le chercher.

    La source est retrouvée par son nom pour honorer les domaines qu'elle
    déclare — la chaîne YouTube de Rockstar pointe légitimement vers
    youtube.com et perdrait son statut à chaque passage sinon. Un article
    dont la source a disparu de FEEDS (renommage, retrait) n'est jugé que
    sur son domaine, ce qui reste la bonne réponse.
    """
    par_source = {f["name"]: f for f in FEEDS}
    promus = 0
    retrogrades = 0
    for item in items:
        feed = par_source.get(item.get("source"))
        lien = item.get("link", "")

        officiel = statut_officiel(lien, feed)
        if bool(item.get("official")) != officiel:
            item["official"] = officiel
            if officiel:
                promus += 1
            else:
                retrogrades += 1

        rmag = statut_rockstarmag(lien, feed)
        if bool(item.get("rockstarmag")) != rmag:
            item["rockstarmag"] = rmag
            if rmag:
                promus += 1
            else:
                retrogrades += 1

    if retrogrades:
        print(f"Correction rétroactive : {retrogrades} drapeau(x) retiré(s) (domaine réel ne correspondant pas)")
    if promus:
        print(f"Correction rétroactive : {promus} drapeau(x) posé(s) (article publié par Rockstar ou Rockstar Mag, trouvé via une autre source)")
    return items


def fusionne_doublons_de_titre(items):
    """Fusionne les articles déjà stockés qui portent le MÊME titre exact.

    L'historique n'est jamais rejoué dans le pipeline de collecte : les
    doublons entrés avant l'ajout de l'index par titre y resteraient
    indéfiniment. Onze paires étaient dans ce cas au 29/08 — le même article
    sous deux URL (ign.com et fr.ign.com, bbc.com et bbc.co.uk), séparés par
    plus que ce que la fenêtre floue pouvait couvrir pendant un pic.

    Titre exact UNIQUEMENT, jamais la similarité floue. Rejouer le seuil de
    0,75 sur tout l'historique fusionnerait des articles réellement
    distincts : « Our GTA 6 Extended Look Predictions » et « How Our GTA 6
    Extended Look Predictions Held Up » passent le seuil alors que l'un
    annonce ce que l'autre conclut. Le doute profite à la séparation.

    Le plus ANCIEN est conservé : c'est la publication d'origine, et sa date
    est celle qui situe l'actualité. Le plus récent devient une source
    supplémentaire.
    """
    chronologique = sorted(items, key=lambda i: feed_store.parse_date_key(i.get("date")))
    par_titre = {}
    fusionnes = set()
    for item in chronologique:
        cle = normalize_title(item.get("title", ""))
        if not cle:
            continue
        garde = par_titre.get(cle)
        if garde is None:
            par_titre[cle] = item
        else:
            record_coverage(garde, item)
            fusionnes.add(id(item))
    if not fusionnes:
        return items
    restants = [i for i in items if id(i) not in fusionnes]
    print(f"Correction rétroactive : {len(fusionnes)} doublon(s) de titre fusionné(s) dans l'historique")
    return restants


# Le rejeu de la ressemblance sur l'historique compare chaque article aux
# autres : c'est le seul endroit du script dont le coût grandit avec le
# carré de l'historique. Trois limites le tiennent.
FUSION_RETRO_MAX = 3000          # articles les plus récents balayés
FUSION_RETRO_MOT_COMMUN = 0.15   # un mot présent dans plus de 15 % des titres
                                 # ne désigne plus personne
FUSION_RETRO_MOTS_PARTAGES = 2   # deux candidats en partagent au moins deux

# LE PLAFOND ABSOLU, ET POURQUOI LE RELATIF NE SUFFISAIT PAS.
#
# « 15 % des titres » se desserre à mesure que le fil grandit, c'est-à-dire
# exactement à l'envers de ce qu'on veut. À 3 000 titres, un mot présent
# dans 450 d'entre eux comptait encore comme rare — et il produisait à lui
# seul une centaine de milliers de paires à comparer.
#
# Mesuré le 06/10/2026, sur le fil réel :
#
#     titres   plafond   paires candidates   comparaison
#       500        75           8 404            782 ms
#     1 000       150          28 225          1 977 ms
#     2 000       300         111 443          8 033 ms
#     3 000       450         223 997         18 411 ms
#
# Dix-huit secondes sur un passage qui en dure trente-quatre — 60 % du
# temps du robot — pour trouver DEUX articles à fusionner.
#
# Un mot dans 15 % des titres n'est rare à aucune échelle. Le plafond est
# donc borné en absolu, et le `min` garde le relatif quand il est plus
# serré : en dessous de 533 articles, rien ne change.
#
# La valeur vient d'une mesure du point de rupture, pas d'une intuition.
# Rejoué sur trois corpus (le fil, l'archive entière, le fil d'il y a
# soixante passages), en vérifiant à chaque fois que les MÊMES articles
# sont fusionnés :
#
#     plafond 120 → 4,2 s   identique partout
#     plafond  80 → 2,5 s   identique partout
#     plafond  60 → 1,7 s   identique partout
#     plafond  40 → 1,2 s   PERD une fusion réelle sur l'archive
#
# 80, soit le double du seuil où ça casse. −87 % pour une marge de 2×.
FUSION_RETRO_MOT_RARE_MAX = 80

# Une fois le nom du jeu et celui du média retirés, certains titres ne
# pèsent plus que deux mots — et deux mots génériques se ressemblent
# forcément. « extended look gta 6 - GamerGen » se réduit à « extended
# look », soit exactement la page officielle de Rockstar une fois nettoyée :
# 1,00 de similarité pour deux pages différentes.
#
# C'est le problème de l'aimant sous une autre forme : un titre qui ne dit
# presque rien ne doit attirer personne. Mesuré sur l'historique, le
# minimum de 3 mots écarte cette fusion-là et AUCUNE autre — la plus courte
# des fusions légitimes en compte 3 (« new screenshots revealed »).
FUSION_MOTS_MINIMUM = 3


def _paires_candidates(comparables):
    """Les paires qui partagent assez de mots rares pour valoir la comparaison.

    Comparer les 1366 titres deux à deux coûtait 92 s — plus que le passage
    entier. Les mots rares font le tri : deux articles qui parlent de la
    même chose partagent « microtransactions » ou « subpoena », deux qui
    n'ont rien à voir ne partagent que « the » et « new ». Mesuré : 7,7 s,
    et aucune paire manquée par rapport au balayage complet.

    Ce qui compte pour « rare », c'est le plafond — voir
    FUSION_RETRO_MOT_RARE_MAX, qui explique pourquoi le seuil relatif seul
    laissait passer cent mille paires inutiles.
    """
    index = defaultdict(list)
    for position, titre in enumerate(comparables):
        for mot in set(titre.split()):
            index[mot].append(position)
    plafond = min(max(2, int(FUSION_RETRO_MOT_COMMUN * len(comparables))),
                  FUSION_RETRO_MOT_RARE_MAX)
    partages = defaultdict(int)
    for positions in index.values():
        if len(positions) > plafond:
            continue
        for rang, gauche in enumerate(positions):
            for droite in positions[rang + 1:]:
                partages[(gauche, droite)] += 1
    return sorted(paire for paire, combien in partages.items()
                  if combien >= FUSION_RETRO_MOTS_PARTAGES)


def fusionne_ressemblances_de_titre(items):
    """Fusionne dans l'historique les articles qui se RESSEMBLENT.

    fusionne_doublons_de_titre ne rapproche que les titres strictement
    identiques. Tout ce que la fenêtre glissante de la collecte a laissé
    passer — deux rédactions qui titrent la même actu à quelques mots près,
    séparées par plus de TITLE_SIMILARITY_WINDOW articles pendant un pic —
    restait affiché deux fois. Mesuré au 30/08 : 26 paquets, 28 cartes.

    Rejouer le seuil de 0,75 tel quel sur tout l'historique était refusé
    jusqu'ici, et à raison : sans garde-fou, ça fusionnait aussi trois
    contenus réellement distincts. Deux règles suffisent à les écarter, et
    elles disent POURQUOI le rapprochement serait faux :

    - **jamais deux fois la même source.** Une rédaction ne republie pas le
      même article ; quand elle republie, c'est une suite. C'est ce qui
      sépare les trois vidéos « ON DÉCOUVRE CELA ENSEMBLE ! / (SUITE) /
      (FIN) » de RockstarMag, et « Our GTA 6 Predictions » de « How Our GTA
      6 Predictions Held Up » chez GTA BOOM — le contre-exemple qui servait
      justement d'argument pour ne rien faire.

    - **pas de chaînage.** Un article ne rejoint un paquet que s'il
      ressemble à TOUS ses membres, pas seulement à celui qui l'a attiré.
      Sans ça, la transitivité rassemblait le Trailer 1 et le Trailer 2 :
      chacun ressemble à sa propre reprise, et les deux paquets se
      soudaient par le milieu alors que la comparaison directe est interdite
      par le garde-fou des numéros.

    Le plus ANCIEN est conservé : c'est la publication d'origine, et sa date
    situe l'actualité. Les autres deviennent des sources supplémentaires.
    """
    chronologique = sorted(items, key=lambda i: feed_store.parse_date_key(i.get("date")))
    balayes = chronologique[-FUSION_RETRO_MAX:]
    comparables = [titre_comparable(item.get("title", "")) for item in balayes]

    paquets = {}      # position du gardien -> positions absorbées
    gardien_de = {}   # position absorbée -> position du gardien

    def sources_deja_la(gardien):
        """Le gardien et toutes les rédactions déjà créditées sous lui."""
        noms = {balayes[gardien].get("source")}
        noms.update(autre.get("source")
                    for autre in (balayes[gardien].get("extraSources") or []))
        return noms

    def peut_rejoindre(candidat, gardien):
        # Le candidat se compare au GARDIEN, jamais à un membre absorbé.
        # C'est ce qui interdit le chaînage — chaque membre ressemble
        # directement à l'ancre — et c'est aussi ce qui rend la passe
        # stable : le gardien, lui, ne disparaît jamais du fil, donc le
        # passage suivant reprend exactement la même décision.
        if balayes[candidat].get("source") in sources_deja_la(gardien):
            return False
        # Une vidéo et un article ne sont pas le même contenu, même sous le
        # même titre : l'un se regarde, l'autre se lit. La page du Newswire
        # « Trailer 1 » et le Trailer 1 lui-même restent deux cartes, sinon
        # la vidéo disparaît derrière l'annonce — et pour « An Extended
        # Look », l'annonce du 6 août aurait mangé la vidéo du 27.
        if bool(vignette_youtube(balayes[candidat].get("link") or "")) != \
           bool(vignette_youtube(balayes[gardien].get("link") or "")):
            return False
        if titres_dune_meme_serie(balayes[candidat].get("title", ""),
                                  balayes[gardien].get("title", "")):
            return False
        a, b = comparables[candidat], comparables[gardien]
        if abs(len(a) - len(b)) > 0.4 * max(len(a), len(b)):
            return False
        return SequenceMatcher(None, a, b).ratio() >= SIMILARITY_THRESHOLD

    for ancien, recent in _paires_candidates(comparables):
        if min(len(comparables[ancien].split()),
               len(comparables[recent].split())) < FUSION_MOTS_MINIMUM:
            continue
        # Le plus récent ne rejoint qu'un seul paquet, et n'en amène jamais
        # un autre avec lui : deux paquets ne fusionnent pas entre eux.
        if recent in gardien_de or recent in paquets:
            continue
        gardien = gardien_de.get(ancien, ancien)
        if not peut_rejoindre(recent, gardien):
            continue
        paquets.setdefault(gardien, []).append(recent)
        gardien_de[recent] = gardien

    fusionnes = set()
    for gardien, absorbes in paquets.items():
        for position in absorbes:
            if record_coverage(balayes[gardien], balayes[position]):
                fusionnes.add(id(balayes[position]))
    if not fusionnes:
        return items
    restants = [item for item in items if id(item) not in fusionnes]
    print(f"Correction rétroactive : {len(fusionnes)} article(s) ressemblant(s) "
          f"fusionné(s) dans l'historique ({len(paquets)} paquet(s))")
    return restants


def build_sources_health(all_items, feed_infos, new_counts):
    """Dresse l'état de chaque source, pour repérer un flux mort.

    Deux signaux distincts :
      - "muette"  : le flux n'a renvoyé AUCUNE entrée brute cette fois. C'est
                    le signal net d'une URL cassée, d'un domaine expiré ou
                    d'un blocage — indépendant du filtre par mots-clés.
      - "tarie"   : le flux répond, mais aucun de ses articles n'est présent
                    dans l'historique depuis plus de SILENT_SOURCE_DAYS.
                    Informatif : ça peut être parfaitement normal.
    """
    now = datetime.now(timezone.utc)
    latest = {}

    def noter(source, when):
        if not source:
            return
        if source not in latest or when > latest[source]:
            latest[source] = when

    for item in all_items:
        when = feed_store.parse_date_key(item.get("date"))
        noter(item.get("source"), when)
        # Une source dont l'article a été fusionné comme doublon n'apparaît
        # plus comme source principale, seulement dans extraSources. Sans
        # cette boucle, elle serait signalée « tarie » alors qu'elle publie
        # normalement — elle se contente d'arriver après les autres.
        for autre in (item.get("extraSources") or []):
            noter(autre.get("source"), when)

    # Ce qu'une source apporte VRAIMENT : le nombre d'articles dont elle est
    # la seule porteuse — ceux qui disparaîtraient du fil si on la retirait.
    #
    # Ajouté le 15/09/2026 après s'être fait piéger par
    # days_since_last_article, qui ne répond PAS à cette question. Ce
    # compteur-là est indexé par nom de source : quand l'article d'IGN arrive
    # par le flux large Google News (EN), il est classé sous « Google News
    # (EN) » et le compteur d'IGN reste vieux alors que l'article est dans le
    # fil. Lu comme « on rate les articles d'IGN », il fait supprimer ou
    # doubler des sources pour rien.
    exclusifs = {}
    for item in all_items:
        if item.get("extraSources"):
            continue          # porté par au moins deux sources : pas exclusif
        src = item.get("source")
        if src:
            exclusifs[src] = exclusifs.get(src, 0) + 1

    health = []
    for feed in FEEDS:
        name = feed["name"]
        last = latest.get(name)
        days = None
        if last and last != feed_store.DATE_FLOOR:
            days = (now - last).days

        info = feed_infos.get(feed["id"], {})
        raw = info.get("raw_count", 0)
        # Un flux qui répond 304 ne renvoie aucune entrée, mais il est
        # parfaitement vivant : le confondre avec un flux mort produirait
        # une fausse alerte à chaque passage.
        if info.get("non_interrogee"):
            # Ni muette, ni cassée, ni tarie : on ne lui a rien demandé. Le
            # statut existe pour que ce cas ne se confonde avec AUCUN des
            # trois autres — voir ROTATION_REDDIT, et STATUTS_SANS_ARTICLE
            # qui ne le contient volontairement pas.
            status = "en_attente"
        elif raw == 0 and not info.get("not_modified"):
            # "cassee" est un sous-cas de "muette" : le serveur a répondu,
            # mais avec autre chose qu'un flux. Distingué parce que les
            # gestes ne sont pas les mêmes — une source muette peut revenir
            # seule, une URL qui ne renvoie plus de flux demande d'aller
            # voir.
            #
            # Une panne serveur (5xx, 429) reste donc "muette" et jamais
            # "cassee" : elle revient seule, et l'annoncer comme un défaut
            # d'URL envoie chercher un problème qui n'existe pas. Voir
            # panne_de_serveur, qui porte la mesure.
            status = "cassee" if info.get("not_a_feed") else "muette"
        elif days is None or days > SILENT_SOURCE_DAYS:
            status = "tarie"
        else:
            status = "ok"

        health.append({
            "id": feed["id"],
            "name": name,
            "entries_fetched": raw,
            # Code HTTP du dernier passage, pour lire un 403 sans ouvrir
            # les logs du run. None quand la requête n'a pas abouti.
            "http_status": info.get("http_status"),
            # Durée de la collecte de cette source à ce passage (ms), tentatives
            # comprises, pauses de politesse exclues. None si non mesurée.
            "duree_ms": info.get("duree_ms"),
            # Adresse d'arrivée si le flux a déménagé — l'URL à recopier
            # dans FEEDS pour réparer la source.
            "redirect": info.get("redirect"),
            "not_modified": bool(info.get("not_modified")),
            "new_this_run": new_counts.get(feed["id"], 0),
            # Retirer cette source ferait perdre ce nombre d'articles. Zéro
            # sur plusieurs jours veut dire qu'elle ne sert à rien, quel que
            # soit le nombre d'entrées qu'elle rapporte.
            "articles_exclusifs": exclusifs.get(name, 0),
            "last_article": last.isoformat() if last and last != feed_store.DATE_FLOOR else None,
            "days_since_last_article": days,
            "status": status,
        })

    muettes = [h for h in health if ne_rapporte_rien(h)]
    taries = [h for h in health if h["status"] == "tarie"]
    if muettes:
        print(f"\n⚠ {len(muettes)} source(s) sans aucune entrée :")
        for h in muettes:
            statut = h.get("http_status")
            if h["status"] == "cassee":
                detail = f"réponse HTTP {statut or '?'} mais ce n'est pas un flux"
                if h.get("redirect"):
                    detail += f"\n      redirigé vers : {h['redirect']}"
            elif panne_de_serveur(statut):
                # Dit dans le journal ce que le statut dit déjà dans les
                # données : ce n'est pas la source qui est en cause.
                detail = f"serveur en panne (HTTP {statut}) — repassera seul"
            else:
                detail = "flux vide"
            print(f"    - {h['name']} — {detail}")
    if taries:
        print(f"\n· {len(taries)} source(s) sans article depuis plus de {SILENT_SOURCE_DAYS} jours :")
        for h in taries:
            age = f"{h['days_since_last_article']} j" if h["days_since_last_article"] is not None else "jamais"
            print(f"    - {h['name']} ({age})")
    lentes = sorted((h for h in health if h.get("duree_ms")),
                    key=lambda h: -h["duree_ms"])[:5]
    if lentes:
        print("\n⏱ les sources les plus lentes à ce passage : "
              + " · ".join(f"{h['name']} {h['duree_ms'] / 1000:.1f} s" for h in lentes))
    if not muettes and not taries:
        print(f"\nToutes les sources ont répondu et ont publié dans les {SILENT_SOURCE_DAYS} derniers jours.")

    return health


def reprend_les_revenants(newly_added, elagues_recents, new_counts):
    """Un article déjà élagué puis resservi n'est pas une nouveauté.

    Un article élagué lors d'un passage PRÉCÉDENT, que sa source ressert
    ensuite, rentrait et était recompté neuf à chaque retour — 113 fois le
    14/10/2026, relevé dans les versions successives de docs/feed.json. Le
    garde-fou des éphémères ne voit que le MÊME passage ; celui-ci regarde
    la mémoire des élagages passés.

    L'article RESTE dans l'historique. Il perd son statut de nouveauté,
    donc son annonce, sa place dans le « N nouveaux » et le compte de sa
    source — sans quoi la somme par source contredirait le total.

    Modifie `newly_added` et `new_counts` sur place. Renvoie le nombre de
    revenants.
    """
    revenants = [i for i in newly_added if i.get("link") in elagues_recents]
    if not revenants:
        return 0
    retour = {i.get("link") for i in revenants}
    newly_added[:] = [i for i in newly_added if i.get("link") not in retour]
    for item in revenants:
        fid = FEEDS_PAR_NOM.get(item.get("source"))
        if fid and new_counts.get(fid):
            new_counts[fid] -= 1
    return len(revenants)


def main():
    # Chronométré d'un bout à l'autre, y compris le chargement de
    # l'historique : c'est la durée du passage tel que l'app l'annoncera.
    debut_passage = time.monotonic()
    reinitialise_echecs_decodage()
    reinitialise_liens_vus()
    stored = feed_store.load_feed()
    existing_items = stored.get("items", [])
    # Validateurs HTTP du passage précédent, par source.
    http_state = stored.get("feed_http_state", {}) or {}
    silence_precedent = lis_silence_precedent(stored)
    entrees_precedentes = stored.get("sources_entries_history", {}) or {}
    is_first_run = len(existing_items) == 0
    print(f"Historique chargé : {len(existing_items)} article(s) déjà connus" + (" (premier lancement)" if is_first_run else ""))
    memorise_suffixes_medias(existing_items)
    existing_items = repare_vignettes_stockees(existing_items)
    existing_items = repare_noms_de_sources(existing_items)
    existing_items = repare_langues(existing_items)
    existing_items = retire_pages_hors_langue(existing_items)
    existing_items = repare_attributions_croisees(existing_items)
    # Avant recheck_official_status, qui juge sur le domaine du lien : lui
    # donner les liens réparés, sinon il se prononcerait sur news.google.com.
    existing_items, _redecodes, vignettes_perdues = redecode_liens_stockes(existing_items)
    existing_items = recheck_official_status(existing_items)
    existing_items = deduplique_couverture(existing_items)
    existing_items = fusionne_doublons_de_titre(existing_items)
    existing_items = fusionne_ressemblances_de_titre(existing_items)
    existing_items = repare_dates_epoque(existing_items)

    # Repasse rétroactive des dates : l'historique est rechargé tel quel et
    # ne repasse jamais dans le pipeline de collecte, donc les articles
    # engrangés avant l'introduction de normalize_date() gardent leur date
    # au format brut du flux (RFC 822). Sans cette correction, un tri par
    # date les remonte tous en tête, ce qui fausse aussi la fenêtre de
    # déduplication par similarité de titre (elle ne compare alors plus aux
    # articles réellement récents). Idempotente.
    fixed_dates = feed_store.normalize_stored_dates(existing_items)
    # Même endroit, même raison : les 3 700 résumés engrangés avec leurs
    # entités HTML les garderaient pour toujours, et les 3 626 qui ne font
    # que répéter le titre continueraient de promettre un aperçu vide.
    resumes_propres, resumes_vides = feed_store.normalize_stored_descriptions(
        existing_items)
    if resumes_propres or resumes_vides:
        print(f"  {resumes_propres} résumé(s) nettoyé(s), {resumes_vides} "
              f"vidé(s) (ils ne répétaient que le titre)")
    # Même endroit, même raison : l'historique ne repasse jamais par la
    # collecte, donc une vignette en http y resterait bloquée pour toujours.
    vignettes_https = feed_store.https_les_vignettes(existing_items)
    if vignettes_https:
        print(f"  {vignettes_https} vignette(s) repassée(s) en https "
              f"(contenu mixte, bloqué par le navigateur)")
    if fixed_dates:
        print(f"Correction rétroactive : {fixed_dates} date(s) convertie(s) au format ISO 8601")

    # Même logique pour les liens : ceux engrangés avant la règle de
    # nettoyage gardent leurs paramètres de pistage et continueraient de
    # faire doublon avec leurs équivalents propres. Idempotente.
    existing_items, liens_nettoyes, doublons = feed_store.canonicalize_stored_links(existing_items)
    if liens_nettoyes or doublons:
        print(f"Correction rétroactive : {liens_nettoyes} lien(s) nettoyé(s) de leurs paramètres "
              f"de pistage, {doublons} doublon(s) ainsi révélé(s) et retiré(s)")

    all_items = list(existing_items)  # on part de l'historique, pas de zéro
    links_index = index_des_liens(all_items)  # accès O(1) par lien
    newly_added = []

    # Liens Google News déjà résolus lors des exécutions précédentes : évite
    # de repayer une seconde de décodage par article déjà connu.
    #
    # Il vient de son propre fichier depuis le 06/10/2026, et non plus du
    # champ `source_link` des articles publiés : celui-ci pesait 54 % de ce
    # que le téléphone téléchargeait, pour un cache que l'app n'ouvre
    # jamais. Voir feed_store.CACHE_DECODAGE_PATH.
    decoded_cache = feed_store.lire_cache_decodage()
    elagues_recents = feed_store.lire_elagues_recents()
    depuis_fichier = len(decoded_cache)
    # Amorce, et reprise après un conflit de push : les articles encore
    # jeunes portent leur source_link, et le fichier peut avoir été ramené
    # en arrière par un `git reset --hard`. Les relire ne coûte rien et
    # évite de re-décoder ce qu'on connaît déjà.
    for item in existing_items:
        if item.get("source_link"):
            decoded_cache.setdefault(item["source_link"], item["link"])
    cles_depart = set(decoded_cache)   # pour bilan_decodages : ce que ce passage a décodé en plus
    if decoded_cache:
        repris = len(decoded_cache) - depuis_fichier
        detail = f" (+{repris} repris sur les articles)" if repris else ""
        print(f"Cache de décodage Google News : {len(decoded_cache)} lien(s) "
              f"déjà résolu(s){detail}")

    # Téléchargement en parallèle. Voir fetch_all_feeds : seul le réseau est
    # parallélisé, la fusion qui suit reste séquentielle.
    #
    # Toutes les sources ne partent pas à chaque passage : celles de
    # ROTATION_REDDIT se relaient. Les autres sont interrogées comme avant.
    a_interroger, en_attente = feeds_a_interroger(FEEDS)
    depart = time.time()
    resultats = fetch_all_feeds(a_interroger, decoded_cache, http_state)
    # Les sources au repos reçoivent un résultat MARQUÉ, et pas une absence :
    # merge_results parcourt FEEDS et lit resultats[id] sans filet.
    for feed in FEEDS:
        if feed["id"] in en_attente:
            resultats[feed["id"]] = resultat_en_attente(feed)
    print(f"\n{len(a_interroger)} source(s) interrogée(s) sur {len(FEEDS)} "
          f"en {time.time() - depart:.0f} s "
          f"({FETCH_WORKERS} de front, {PER_HOST_LIMIT} max par domaine)")
    if en_attente:
        noms = {f["id"]: f["name"] for f in FEEDS}
        repos = ", ".join(sorted(noms.get(i, i) for i in en_attente))
        print(f"  ⏸ au repos ce passage (tour de rôle) : {repos}")

    # Ce que la seconde tentative a rattrapé. Sans cette ligne la reprise
    # serait invisible : on ne saurait ni qu'elle a servi, ni qu'elle sert
    # trop souvent — et c'est le second cas qui devrait alerter.
    reprises = [(fid, journal) for fid, (_, _, journal) in resultats.items()
                if any("seconde tentative" in l for l in journal)]
    if reprises:
        sauvees = [fid for fid, _ in reprises if resultats[fid][1].get("raw_count")]
        print(f"  ↻ {len(reprises)} source(s) reprise(s), {len(sauvees)} rattrapée(s)"
              + (f" : {', '.join(sauvees)}" if sauvees else ""))
    print()

    ajoutees = ajoute_videos_archivees(resultats)
    if ajoutees:
        print(f"  + {ajoutees} vidéo(s) archivée(s) versée(s) dans leur source "
              f"(trop anciennes pour son flux)")

    promus = []
    # Sous quelle date un article ordinaire serait élagué à la fin de ce
    # passage — voir feed_store.plancher_de_retention. Calculé sur l'état
    # d'AVANT, donc sur des articles qu'on a effectivement gardés.
    plancher = feed_store.plancher_de_retention(existing_items)
    if plancher:
        print(f"Plancher de rétention : {plancher.date()} — un article ordinaire "
              f"plus ancien serait élagué, il n'entre pas")
    feed_infos, new_counts, inchanges, refuses_vieux = merge_results(
        FEEDS, resultats, all_items, links_index, newly_added, decoded_cache,
        promus=promus, plancher=plancher)
    if refuses_vieux:
        print(f"  {refuses_vieux} article(s) refusé(s) à l'entrée : plus anciens "
              f"que le plancher, donc condamnés d'avance")
    if promus:
        print(f"\n🚨 {len(promus)} sujet(s) devenu(s) majeur(s) ce passage "
              f"(reprises trouvées après coup) :")
        for i in promus[:5]:
            print(f"    - [{1 + len(i.get('extraSources') or [])} sources] {i['title'][:70]}")
    write_promoted_items_file(promus)

    # Le journal de santé doit compter ce qui est RÉELLEMENT entré.
    #
    # Le 15/09/2026, un passage a ajouté 10 articles en n'en annonçant que 3 :
    # Dexerto (6) et MGG (1) revenaient d'un HTTP 503 et leurs articles sont
    # entrés sans être comptés. Le mécanisme n'a pas été élucidé — la piste
    # est la reprise, qui remplace `resultats[fid]` après coup.
    #
    # Plutôt que de deviner, on rend l'écart bruyant. Un compteur
    # silencieusement faux finit par tromper un diagnostic : c'est déjà
    # arrivé avec hot_count, remis à zéro deux fois sans que rien ne le dise.
    # La prochaine fois, le passage nommera lui-même les sources en cause.
    entres = len(all_items) - len(existing_items)
    annonces = sum(new_counts.values())
    if entres != annonces:
        manquants = {}
        for item in all_items[len(existing_items):]:
            src = item.get("source")
            if src:
                manquants[src] = manquants.get(src, 0) + 1
        par_id = {FEEDS_PAR_NOM[n]: c for n, c in manquants.items()
                  if n in FEEDS_PAR_NOM}
        ecarts = {fid: c - new_counts.get(fid, 0) for fid, c in par_id.items()
                  if c != new_counts.get(fid, 0)}
        print(f"\n⚠ compteur incohérent : {entres} article(s) entré(s), "
              f"{annonces} annoncé(s) par new_this_run")
        if ecarts:
            print("  sources concernées : "
                  + ", ".join(f"{fid} ({e:+d})" for fid, e in sorted(ecarts.items())))

    # Tri sur la date RÉELLE (datetime), jamais sur la chaîne : des formats
    # mélangés donnent un ordre faux en comparaison de texte.
    all_items = feed_store.sort_items(all_items)

    # Plafonne la taille de l'historique : au-delà de MAX_HISTORY_SIZE, on
    # retire les articles les plus anciens plutôt que de laisser le fichier
    # (et le temps de dédup) grossir indéfiniment. Les articles protégés
    # sont épargnés, voir cap_items.
    #
    # La taille d'arrivée est lue sur la liste, pas recopiée depuis
    # MAX_HISTORY_SIZE : dans le cas limite où les protégés empêchent de
    # descendre jusqu'au plafond, annoncer le plafond serait un mensonge.
    #
    # ORDRE IMPORTANT — le plafond passe AVANT tout ce qui exploite
    # `newly_added` (miniatures, actus majeures, comptes publiés,
    # notifications). Il était placé après, et ça se voyait : le plafond
    # ramené à 1500 le 18/09/2026 couvre environ dix-sept jours, alors que
    # MAX_ARTICLE_AGE_DAYS en accepte quarante-cinq à l'entrée. Chaque
    # passage réabsorbait donc les articles de 17 à 45 jours que les flux
    # resservent — absents de l'historique élagué, ils passaient pour neufs
    # — puis le plafond les rejetait aussitôt. Deux articles entraient
    # vraiment, Discord en annonçait 270, et 45 secondes partaient à
    # télécharger les miniatures d'articles déjà condamnés.
    avant = len(all_items)
    liens_avant = {i.get("link") for i in all_items}
    all_items, dropped = feed_store.cap_items(all_items)
    if dropped:
        print(f"Historique plafonné : {avant} -> {len(all_items)} "
              f"({dropped} articles retirés, les plus anciens hors protégés)")

    # LES REVENANTS — voir reprend_les_revenants.
    revenus = reprend_les_revenants(newly_added, elagues_recents, new_counts)
    if revenus:
        print(f"{revenus} article(s) déjà élagué(s) par le passé et "
              f"resservi(s) par leur source — repris dans l'historique, pas "
              f"comptés neufs")

    # Ce qui part maintenant rejoint la mémoire, pour le passage suivant.
    partis = liens_avant - {i.get("link") for i in all_items}
    if partis:
        feed_store.note_elagues(elagues_recents, partis)

    # Un article qui ne survit pas au passage n'est pas une nouveauté : il
    # ne doit être ni annoncé, ni compté, ni coûter une miniature.
    survivants = {i.get("link") for i in all_items}
    ephemeres = [i for i in newly_added if i.get("link") not in survivants]
    if ephemeres:
        newly_added[:] = [i for i in newly_added if i.get("link") in survivants]
        # Les compteurs par source publiés dans feed.json doivent suivre,
        # sinon la somme des « nouveaux » par source contredirait le total.
        for item in ephemeres:
            fid = FEEDS_PAR_NOM.get(item.get("source"))
            if fid and new_counts.get(fid):
                new_counts[fid] -= 1
        print(f"{len(ephemeres)} article(s) entré(s) puis élagué(s) dans le même "
              f"passage — ni annoncés ni comptés (trop anciens pour le plafond)")

    # Ce qui est entré, et ce qui mérite d'être annoncé. Les deux listes
    # divergent dès qu'un article arrive en retard : il rejoint bien
    # l'historique, il ne fait sonner aucun téléphone.
    a_notifier = [i for i in newly_added if merite_notification(i)]
    tardifs = len(newly_added) - len(a_notifier)
    if tardifs:
        print(f"{tardifs} article(s) entré(s) mais trop anciens pour être "
              f"annoncés (plus de {JOURS_NOTIFICATION} jours) — ajoutés à "
              f"l'historique en silence")

    chaudes = [i for i in all_items if is_hot(i)]
    chaudes_neuves = [i for i in newly_added if is_hot(i)]
    if chaudes_neuves:
        print(f"\n🔥 {len(chaudes_neuves)} actualité(s) majeure(s) ce passage "
              f"({HOT_SOURCE_THRESHOLD}+ sources sur le même sujet) :")
        for i in chaudes_neuves[:5]:
            n = 1 + len(i.get("extraSources") or [])
            print(f"    - [{n} sources] {i['title'][:70]}")

    if inchanges:
        print(f"\n{inchanges}/{len(FEEDS)} source(s) inchangée(s) depuis le dernier passage "
              "(réponse 304, rien retéléchargé)")

    # Les miniatures ne sont cherchées qu'ici, sur les seuls articles
    # réellement retenus — et non plus sur tout ce que chaque flux renvoie.
    #
    # `vignettes_perdues` est l'exception à « jamais sur l'historique » :
    # ce sont les articles dont redecode_liens_stockes vient d'effacer la
    # vignette du kiosque Google. Ils n'ont plus d'image du tout, et sans
    # cette ligne rien ne viendrait leur en chercher une.
    fetch_missing_images(newly_added + vignettes_perdues)
    # Mesure d'og:description (spec du 27/10/2026) : lecture seule, aucun
    # champ publié. Après les miniatures, dont elle réutilise les pages lues.
    echantillonne_descriptions(newly_added)
    rapport_descriptions(newly_added + vignettes_perdues)

    # État des sources, puis cumul des passages muets. L'état seul ne dit
    # que « muette maintenant » ; c'est le cumul qui distingue une panne
    # d'un hoquet, et qui permet de n'alerter qu'une fois.
    sante = build_sources_health(all_items, feed_infos, new_counts)
    silence, alertes_sources = suivre_sources_muettes(sante, silence_precedent)
    # Ce qui vient de se rétablir, AVANT que le suivi n'en perde la trace.
    # C'est le seul endroit où l'épisode existe encore en entier : voir
    # feed_store, section « Le journal des incidents ».
    incidents_neufs = incidents_termines(sante, silence_precedent, silence)
    for a in alertes_sources:
        if a["type"] == "tombee":
            print(f"⚠️  Source tombée : {a['name']} — ne rapporte plus rien "
                  f"depuis {a['heures']} h")
        else:
            print(f"✅ Source rétablie : {a['name']} — après {a['heures']} h de panne")
    # Le décodage Google News est suivi comme une source : il peut tomber
    # tout seul, et c'est arrivé sans qu'un seul message le dise.
    etat_decodage, alertes_decodage = suit_le_decodage(
        tentatives_decodage(), echecs_decodage(),
        stored.get("decodage_etat"), DECODEUR_ABSENT,
        coupe=liens_mis_en_pause() > 0)
    incidents_neufs += incident_de_decodage(stored.get("decodage_etat"),
                                            etat_decodage)
    journal_incidents = feed_store.ajoute_incidents(
        stored.get("sources_incidents"), incidents_neufs)
    # Le compteur, lui, prend TOUT : les hoquets d'un passage et les nuits
    # YouTube comme le reste. C'est la différence entre « qu'est-ce qui est
    # tombé » et « est-ce que cette source va bien ces temps-ci ».
    compteur_incidents = feed_store.compte_incidents(
        stored.get("sources_incidents_compte"), incidents_neufs)
    for i in incidents_neufs:
        detail = "" if i["alertee"] else ", résolu seul, sans alerte"
        if i.get("routine"):
            detail += ", nocturne"
        if not feed_store.incident_notable(i):
            detail += " — compté, pas listé"
        print(f"📓 Incident clos : {i['nom']} — {i['heures']} h" + detail)
    for a in alertes_decodage:
        if a["type"] == "decodage-casse":
            print(f"⚠️  Décodage Google News TOMBÉ — {a['raison']}")
        else:
            print(f"✅ Décodage Google News rétabli — après {a['heures']} h")
    write_source_alerts_file(alertes_sources + alertes_decodage)

    duree = round(time.monotonic() - debut_passage, 1)
    rates_decodage = echecs_decodage()
    if liens_sautes():
        print(f"Coupe-circuit : {SEUIL_429_DE_SUITE} réponses 429 de suite, "
              f"{len(liens_sautes())} lien(s) Google News laissé(s) pour le passage suivant")

    historique_entrees = maj_historique_entrees(feed_infos, entrees_precedentes)
    # Une source déjà muette ou cassée est signalée par ailleurs : la
    # rapporter aussi « en baisse » dirait deux fois la même chose et
    # noierait le signal utile, qui est la source encore vivante mais
    # amputée.
    deja_signalees = {h["id"] for h in sante if ne_rapporte_rien(h)}
    en_baisse = {fid: d for fid, d in sources_en_baisse(historique_entrees).items()
                 if fid not in deja_signalees}
    if en_baisse:
        noms = {f["id"]: f["name"] for f in FEEDS}
        print(f"\n⚠ {len(en_baisse)} source(s) en forte baisse — elles "
              f"répondent, mais rapportent bien moins qu'à l'habitude :")
        for fid, d in en_baisse.items():
            recents = "/".join(str(v) for v in d["recents"])
            print(f"    - {noms.get(fid, fid)} : {recents} entrées "
                  f"contre {d['habituel']} habituellement")

    # ---- Report des comptes d'un passage à l'autre ----
    #
    # Un article n'est « nouveau » que par comparaison avec le feed.json
    # publié. Dès qu'un passage nocturne publie à 2h, l'article n'est plus
    # nouveau à 5h : sans ce report, le récapitulatif du matin annoncerait
    # « 0 nouveau » alors que la nuit en a apporté douze. Et les articles ne
    # portent aucune date de première vue, donc rien ne permet de le
    # recalculer après coup.
    attente = attente_lue(stored)
    # a_notifier et non newly_added : le récapitulatif Discord est une
    # notification comme une autre. C'est cette ligne-ci qui manquait le
    # 22/09/2026 — la liste du push était bien filtrée sur le drapeau
    # `archive`, le COMPTE annoncé ne l'était pas, et Discord a donc dit
    # « 268 nouveaux » là où le push n'en listait aucun.
    sommet_du_run = max(feed_store.nb_sources_max(a_notifier),
                        feed_store.nb_sources_max(promus))
    officiels_du_run = len(feed_store.articles_officiels(a_notifier))

    # Les jalons d'abord : leur état est retenu avec le reste du passage. Le message « sorti » reste seul à l'écran grâce à une pause dans discord_notify, pas en
    # reportant les articles (refusé par Antoni, 18/11/2026).
    jalons_a_annoncer, jalons_envoyes = prepare_jalons(
        stored, all_items, datetime.now(timezone.utc))
    depose_jalons(jalons_a_annoncer)
    # ATTENTION (panne du 21/11/2026) : ici `silence` est le SUIVI DES SOURCES MUETTES (calculé plus haut, écrit dans feed.json sous `sources_silence`). Ne jamais le
    # réaffecter : la PR M l'avait écrasé par SILENCE_NOCTURNE, un booléen, et feed.json s'est mis à porter `true` puis a fait planter le passage suivant.
    attente = reporte_ou_annonce(attente, a_notifier, promus,
                                 officiels_du_run, sommet_du_run,
                                 SILENCE_NOCTURNE)

    mag_a_annoncer, mag_envoyes = feed_store.prepare_rockstarmag(
        stored, all_items, a_notifier, SILENCE_NOCTURNE)
    depose_rockstarmag(mag_a_annoncer)

    bilan_a_annoncer, bilan_envoye_le = feed_store.prepare_bilan(
        stored, all_items, datetime.now(timezone.utc))
    depose_bilan(bilan_a_annoncer)

    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        # Comptes en attente d'être annoncés. Non nuls uniquement entre
        # minuit et 5h, heure de Paris — voir le report ci-dessus.
        "attente_recap": attente,
        # Les jalons du compte à rebours déjà annoncés (J-14, H-1, sorti…) :
        # chacun ne part qu'une fois, même si le robot est relancé à la main.
        "jalons_envoyes": jalons_envoyes,
        # Les 50 derniers liens RockstarMag déjà annoncés : le repère de la
        # section RockstarMag (la date de publication perdrait un article trouvé
        # en retard).
        "rockstarmag_envoyes": mag_envoyes,
        # Le jour (de Paris) du dernier bilan du soir annoncé : un seul par jour.
        "bilan_envoye_le": bilan_envoye_le,
        # Depuis quand le fil, archive comprise, est complet : voir la
        # constante dans feed_store. C'est elle qui permet à l'app de
        # dessiner un graphique par jour ou par mois sans inventer.
        "couverture_depuis": feed_store.COUVERTURE_COMPLETE_DEPUIS,
        # Durée réelle du passage. Publiée pour que l'app puisse dire l'état
        # du robot sans qu'on aille ouvrir GitHub Actions : une durée qui
        # dérive est le premier signe qu'une source traîne.
        "duration_seconds": duree,
        # Décodages Google News ratés. Zéro en régime normal ; tout autre
        # chiffre annonce que gnewsdecoder se dégrade, bien avant que ça se
        # voie dans les articles.
        "decode_failures": rates_decodage,
        # Pourquoi ils ont échoué, par catégorie (429, sans_signature, reseau…) :
        # {} quand tout a passé. Ne sert qu'à choisir le remède.
        "decode_causes": causes_decodage(),
        # Liens laissés de côté par le coupe-circuit 429 ; 0 en temps normal.
        "decode_paused": liens_mis_en_pause(),
        "total_articles": len(all_items),
        "new_this_run": len(newly_added),
        # Nombre d'actualités couvertes par au moins HOT_SOURCE_THRESHOLD
        # sources : de quoi repérer un trailer ou une annonce sans lire.
        "hot_count": len(chaudes),
        "hot_threshold": HOT_SOURCE_THRESHOLD,
        "sources_count": len(FEEDS),
        # Liste des sources incluse ici pour que le tracker HTML puisse s'en
        # servir (ex: peupler son sélecteur de source) sans avoir à
        # maintenir sa propre copie séparée de FEEDS — les deux listes
        # pouvaient diverger si une source était ajoutée d'un côté sans
        # penser à l'autre.
        "sources": [{"id": f["id"], "name": f["name"], "official": f.get("official", False), "specialist": f.get("specialist_source", False)} for f in FEEDS],
        # État de chaque source : permet de repérer un flux mort sans
        # éplucher les logs du run. Exposé dans feed.json pour pouvoir être
        # affiché plus tard par l'app sans retoucher au backend.
        "sources_health": sante,
        # Compteurs de passages muets consécutifs, uniquement pour les
        # sources en difficulté. Sert à n'alerter qu'une fois par panne.
        "sources_silence": silence,
        "decodage_etat": etat_decodage,
        # Volume des derniers passages, par source, en chaîne compacte.
        # Permet de repérer une source qui se dégrade sans mourir — invisible
        # autrement, puisqu'elle continue de répondre.
        "sources_entries_history": historique_entrees,
        # Sources dont le volume s'est effondré, avec leur régime habituel.
        "sources_declining": {fid: d["habituel"] for fid, d in en_baisse.items()},
        # Validateurs HTTP par source, pour la requête conditionnelle du
        # prochain passage. Conservés dans feed.json faute d'autre stockage
        # persistant : quelques centaines d'octets, négligeables.
        "feed_http_state": {
            fid: {"url": inf.get("url"),
                  "etag": inf.get("etag"),
                  "modified": inf.get("modified")}
            for fid, inf in feed_infos.items()
            if inf.get("etag") or inf.get("modified")
        },
        # La mémoire des pannes closes. `sources_silence` dit ce qui va mal
        # maintenant ; ceci dit ce qui est allé mal et n'y va plus. Filtré
        # aux incidents NOTABLES : voir feed_store.INCIDENTS_DUREE_MIN_H.
        "sources_incidents": journal_incidents,
        # Et le décompte complet, par mois et par source, hoquets compris.
        # Deux mois gardés, quelques centaines d'octets.
        "sources_incidents_compte": compteur_incidents,
        "items": all_items,
    }

    # Dernier rempart avant publication. `stored` est l'état d'avant ce
    # passage : il sert de repère pour distinguer une purge légitime d'une
    # perte massive. Rien n'est écrit si le contrôle échoue — l'ancien
    # feed.json reste servi et le job passe en échec, ce qui déclenche le
    # signalement au service de surveillance.
    # `dropped` vient de cap_items : la purge est DÉCLARÉE au garde-fou,
    # sinon l'abaissement du plafond ferait échouer le passage qui l'applique.
    feed_store.valide_avant_ecriture(output, stored, elagues=dropped)

    # L'archive AVANT le fichier publié, et APRÈS le garde-fou.
    #
    # Après le garde-fou, parce qu'un passage que le contrôle refuse ne doit
    # pas laisser de trace : polluer l'archive avec un état jugé faux serait
    # pire que de ne rien écrire, l'archive n'ayant pas de second contrôle
    # derrière elle.
    #
    # Avant le fichier publié, parce que l'archive est ce qui GARDE. Si
    # l'écriture s'interrompt entre les deux, mieux vaut une archive en
    # avance d'un passage sur la fenêtre que l'inverse : dans un sens il n'y
    # a rien à réparer, dans l'autre des articles élagués n'existeraient
    # plus nulle part.
    # LE CACHE DE DÉCODAGE, puis l'élagage de source_link. Dans cet ordre,
    # et après le garde-fou : le cache est ce qui PERMET de retirer le champ
    # des articles publiés, donc il doit être sur le disque avant qu'on y
    # touche. Un passage que le contrôle refuse ne laisse rien derrière lui,
    # ici comme pour l'archive.
    for item in all_items:
        if item.get("source_link"):
            decoded_cache.setdefault(item["source_link"], item["link"])
    avant_elagage = len(decoded_cache)
    cache_avant_elagage = dict(decoded_cache)
    decoded_cache = feed_store.elague_cache_decodage(decoded_cache, all_items, _LIENS_VUS)
    elagues_recents = feed_store.elague_memoire_elagues(elagues_recents)
    feed_store.ecrire_elagues_recents(elagues_recents)
    feed_store.ecrire_cache_decodage(decoded_cache)
    perimes = avant_elagage - len(decoded_cache)
    print(f"Cache de décodage écrit : {len(decoded_cache)} lien(s)"
          + (f", {perimes} périmé(s) retiré(s)" if perimes else ""))
    for ligne in lignes_bilan_decodages(bilan_decodages(cles_depart, cache_avant_elagage, decoded_cache)):
        print(ligne)

    # Le champ ne sert plus qu'à l'app, et seulement sur les articles
    # récents : le reste est du poids mort sur le réseau.
    alleges = feed_store.elague_source_link(all_items)
    if alleges:
        print(f"source_link retiré de {alleges} article(s) de plus de "
              f"{feed_store.JOURS_SOURCE_LINK_PUBLIE} jours "
              f"(le cache de décodage les garde)")

    # L'archive garde ce que le fil a perdu : elle a ses propres articles
    # mal décodés, que personne d'autre ne viendrait réparer. À faire AVANT
    # la fusion ci-dessous, qui se fait par lien — voir redecode_archives.
    redecode_archives(decoded_cache, liens_du_fil={i["link"] for i in all_items
                                                   if i.get("link")})

    # L'archive s'allège APRÈS redecode_archives, et pas avant : celle-ci
    # pose un source_link tout neuf sur les articles qu'elle répare, et le
    # retirer dans la foulée vaut mieux que le publier pour un passage.
    # Même raison d'être que la passe ci-dessus, d'ailleurs : `archiver` ne
    # relit que les mois que la fenêtre touche, donc les plus anciens
    # garderaient le champ indéfiniment — or c'est là qu'est la moitié du
    # poids de l'archive.
    alleges_arch, mois_alleges = feed_store.elague_source_link_archives()
    if alleges_arch:
        print(f"  [archive] source_link retiré de {alleges_arch} article(s) "
              f"sur {len(mois_alleges)} mois")

    mois_ecrits = feed_store.archiver(
        all_items,
        exclure=lambda lien: (page_rockstar_hors_langue(lien)
                              or page_de_cotation_crypto(lien)))
    # APRÈS archiver, et avant l'index. archiver vient peut-être d'écrire la
    # copie neuve d'un article republié sous la même URL avec une date
    # fraîche : c'est à cet instant précis que l'ancienne copie devient
    # orpheline dans son mois d'origine, et l'index doit compter après le
    # ménage, pas avant.
    doublons, mois_dedoublonnes = feed_store.dedoublonne_archives()
    if doublons:
        print(f"  [archive] {doublons} doublon(s) inter-mois retiré(s) "
              f"sur {', '.join(mois_dedoublonnes)}")

    index_archives = feed_store.ecrire_index_archives()
    if mois_ecrits:
        detail = ", ".join(f"{m} ({n})" for m, n in sorted(mois_ecrits.items(),
                                                           reverse=True))
        print(f"Archive : {detail}")
    print(f"Archive : {index_archives['articles']} article(s) conservé(s) "
          f"sur {len(index_archives['mois'])} mois")

    nb_allege = feed_store.write_feed_pair(output)
    print(f"Fichier allégé écrit : {nb_allege} article(s) dans docs/feed-recent.json")

    print(f"\nTerminé en {duree} s — {len(newly_added)} nouveau(x), "
          f"{len(all_items)} au total dans docs/feed.json")
    if rates_decodage:
        # Jamais silencieux : un décodage raté ne casse rien tout de suite,
        # mais c'est le signe avant-coureur d'une panne de gnewsdecoder qui
        # toucherait 20 sources sur 50.
        causes = causes_decodage()
        detail = " (" + ", ".join(f"{n} {c}" for c, n in causes.items()) + ")" if causes else ""
        print(f"⚠️  {rates_decodage} décodage(s) Google News en échec{detail} — "
              f"liens laissés sur news.google.com")

    # Pas de notification au tout premier lancement : l'historique est vide,
    # donc "tout" serait considéré comme nouveau — ça enverrait des dizaines
    # de messages d'un coup au lieu de rester silencieux jusqu'à la vraie
    # actualité suivante.
    #
    # Les archives rapatriées sont retirées ici, et ici seulement : elles
    # entrent bien dans l'historique et comptent dans « N nouveaux », mais
    # elles ne doivent faire vibrer aucun téléphone. Une notification fait
    # sortir le téléphone à tous les coups ; cinquante publications de 2025
    # annoncées d'un bloc, ce sont cinquante dérangements pour du vieux.
    archives = len([i for i in newly_added if i.get("archive")])
    if archives:
        print(f"{archives} archive(s) rapatriée(s) en silence — ajoutées à "
              f"l'historique, aucune notification")
    if not is_first_run:
        write_new_items_file(a_notifier)
    elif newly_added:
        print(f"Premier lancement : {len(newly_added)} article(s) initiaux, pas de notification envoyée.")


def sonde(url):
    """Interroge une URL et dit ce qu'elle renvoie, sans rien écrire.

    Volontairement un MODE du robot et non un script à côté. La version
    précédente était un fichier séparé (sonde_flux.py) : elle a servi à
    choisir les remplaçants de rss.app, a été supprimée une fois le travail
    fait, et il a fallu la regretter une heure plus tard quand IGN et Kotaku
    se sont tues. Un diagnostic qui vit à côté du code qu'il diagnostique
    finit toujours par en diverger, ou par disparaître.

    Ici, elle emprunte exactement le chemin de récupération du robot :
    collect_feed_items, donc le même agent utilisateur, le même timeout, le
    même filtre, les mêmes verdicts. Elle ne peut pas dire autre chose que
    ce que le robot verra au prochain passage.

        python fetch_feeds.py --sonde https://exemple.com/feed
    """
    # Un feed jetable, sans identifiant réel : rien n'est lu ni écrit dans
    # FEEDS ni dans docs/.
    faux = {"id": "__sonde__", "name": "sonde", "url": url, "official": False}
    items, info, journal = collect_feed_items(faux)

    print(f"\n  {url}")
    for ligne in journal[1:]:
        print("  " + ligne.rstrip())

    statut = info.get("http_status")
    print(f"\n  code HTTP        : {statut if statut is not None else 'aucune réponse'}")
    if info.get("redirect"):
        print(f"  redirigé vers    : {info['redirect']}")
    print(f"  entrées brutes   : {info.get('raw_count', 0)}")
    print(f"  après filtre     : {len(items)}")
    if info.get("not_modified"):
        print("  verdict          : INCHANGÉ (304) — le flux vit, rien de neuf")
    elif info.get("injoignable"):
        print("  verdict          : INJOIGNABLE — aucune réponse HTTP "
              "(DNS, TLS, réseau, ou serveur muet)")
    elif info.get("panne_serveur"):
        print(f"  verdict          : SERVEUR EN PANNE — HTTP {statut}, "
              "passager, rien à corriger dans FEEDS")
    elif info.get("not_a_feed"):
        print("  verdict          : PAS UN FLUX — page de blocage, ou URL qui "
              "ne sert plus de RSS")
    elif info.get("raw_count", 0) == 0:
        print("  verdict          : VIDE — flux valide, mais aucun article")
    else:
        print("  verdict          : OK")

    ages = [jours_depuis(i.get("date")) for i in items]
    ages = [a for a in ages if a is not None]
    if ages:
        print(f"  plus récent      : {min(ages)} j")
    elif items:
        print("  plus récent      : dates illisibles")

    for i in items[:3]:
        print(f"     · {i['title'][:70]}")

    # Quand ce n'est pas un flux, demander à la PAGE où est le sien.
    #
    # Une page web déclare ses flux avec <link rel="alternate"
    # type="application/rss+xml">, c'est le mécanisme que les navigateurs
    # utilisent depuis toujours. Le lire vaut infiniment mieux que d'essayer
    # des adresses au hasard : le 30/08/2026, six candidates sur
    # rockstargames.com ont renvoyé 500 — et un chemin inventé de toutes
    # pièces renvoyait 500 lui aussi. Ce site répond 500 là où un autre
    # répondrait 404, donc essayer des adresses n'apprend rien.
    if info.get("not_a_feed"):
        for trouve in flux_declares(url):
            print(f"  flux déclaré     : {trouve}")

    # Toujours 0 : c'est un rapport, pas un test. Un job rouge parce qu'une
    # adresse candidate n'est pas un flux ferait passer un diagnostic réussi
    # pour une panne. Même principe que audit_donnees.py.
    return 0


def flux_declares(url_page):
    """Adresses de flux que la page déclare elle-même, s'il y en a."""
    try:
        resp = requests.get(url_page, timeout=FETCH_TIMEOUT,
                            headers={"User-Agent": agent_pour(url_page)})
        soup = BeautifulSoup(resp.text, "html.parser")
    except Exception as e:
        print(f"  [sonde] page illisible pour la découverte : {e}")
        return []
    trouves = []
    for lien in soup.find_all("link", rel=lambda v: v and "alternate" in v):
        type_mime = (lien.get("type") or "").lower()
        if "rss" in type_mime or "atom" in type_mime or "xml" in type_mime:
            href = lien.get("href")
            if href:
                trouves.append(urljoin(url_page, href))
    return trouves


def decris_video_youtube(url):
    """Titre et date de publication d'une vidéo, sans clé d'API.

    Sert à constituer l'archive des vidéos trop anciennes pour le flux :
    celui d'une chaîne YouTube ne porte que 15 entrées et ne pagine pas,
    donc tout ce qui est plus vieux est hors de portée du robot.

    Deux sources, parce qu'aucune ne donne les deux informations :
      - oEmbed, l'API publique de YouTube, donne le titre. Pas la date.
      - la page de la vidéo porte la date dans une balise `datePublished`.

    Et non `videos.xml?video_id=` : ce paramètre n'existe pas, le flux Atom
    n'accepte que channel_id et playlist_id. Essayé le 30/08/2026, HTTP 400
    sur les cinq vidéos.
    """
    trouve = _ID_YOUTUBE.search(url or "")
    if not trouve:
        print(f"  {url} : pas un lien de vidéo YouTube reconnaissable")
        return None
    vid = trouve.group(1)

    titre = date = None
    try:
        r = requests.get("https://www.youtube.com/oembed",
                         params={"url": f"https://www.youtube.com/watch?v={vid}",
                                 "format": "json"},
                         timeout=FETCH_TIMEOUT,
                         headers={"User-Agent": agent_pour("https://www.youtube.com/")})
        if r.ok:
            titre = (r.json() or {}).get("title")
        else:
            print(f"  [{vid}] oEmbed a répondu {r.status_code}")
    except Exception as e:
        print(f"  [{vid}] oEmbed illisible : {e}")

    # Plusieurs écritures possibles : la page d'une vidéo YouTube ne rend
    # pas le même balisage selon qu'elle sert une fiche complète ou une
    # version allégée. Le premier essai n'a trouvé la date que sur 1 vidéo
    # sur 5 — chercher une seule forme ne suffit pas.
    motifs = (
        r'itemprop="datePublished"[^>]*content="([^"]+)"',
        r'itemprop="uploadDate"[^>]*content="([^"]+)"',
        r'"datePublished"\s*:\s*"([^"]+)"',
        r'"uploadDate"\s*:\s*"([^"]+)"',
        r'"publishDate"\s*:\s*"([^"]+)"',
    )
    # PAS de repêchage sur `publishedTimeText` : il porte un texte relatif
    # (« 1 year ago »), inexploitable comme date — et surtout il peut
    # appartenir à une vidéo recommandée dans la marge. Le 30/08/2026 il a
    # rendu « 2 days ago » pour le Trailer 2, sorti en 2025. Une date fausse
    # est pire que pas de date : elle range la vidéo au mauvais endroit du
    # fil et plus rien ne vient la corriger.
    try:
        page = requests.get(f"https://www.youtube.com/watch?v={vid}",
                            timeout=FETCH_TIMEOUT,
                            headers={"User-Agent": agent_pour("https://www.youtube.com/")})
        for motif in motifs:
            m = re.search(motif, page.text)
            if m:
                date = m.group(1)
                break
        if not date:
            # Montrer ce que la page contient VRAIMENT plutôt que d'essayer
            # un motif de plus au jugé. Deux tours de devinette coûtent plus
            # cher qu'un tour de mesure.
            print(f"  [{vid}] aucune date ISO — HTTP {page.status_code}, "
                  f"{len(page.text)} caractères. Champs contenant « date » :")
            vus = []
            for cle, valeur in re.findall(
                    r'"([A-Za-z]*[Dd]ate[A-Za-z]*)"\s*:\s*"([^"]{4,40})"',
                    page.text):
                if (cle, valeur) not in vus:
                    vus.append((cle, valeur))
            for cle, valeur in vus[:8]:
                print(f"       {cle} = {valeur}")
            if not vus:
                print("       (aucun)")
    except Exception as e:
        print(f"  [{vid}] page illisible : {e}")

    return {"id": vid, "title": titre, "date": date,
            "link": f"https://www.youtube.com/watch?v={vid}",
            # L'URL complète, pas l'identifiant nu : vignette_youtube attend
            # un lien à analyser. Passer `vid` renvoyait None sans broncher.
            "image": vignette_youtube(f"https://www.youtube.com/watch?v={vid}")}


def decris_videos(urls):
    """Affiche, prêt à recopier, ce qu'il faut pour archiver ces vidéos."""
    trouves = []
    for url in urls:
        infos = decris_video_youtube(url)
        if infos:
            trouves.append(infos)
            print(f"\n  {infos['id']}")
            print(f"    titre : {infos['title'] or '— INTROUVABLE —'}")
            print(f"    date  : {infos['date'] or '— INTROUVABLE —'}")
    print("\n--- à recopier ---")
    print(json.dumps(trouves, ensure_ascii=False, indent=2))
    return 0


def jours_depuis(date_iso):
    """Âge d'un article en jours, ou None si la date est inexploitable."""
    if not date_iso:
        return None
    quand = feed_store.parse_date_key(date_iso)
    if quand == feed_store.DATE_FLOOR:
        return None
    return (datetime.now(timezone.utc) - quand).days


if __name__ == "__main__":
    # Un seul mode alternatif, et il est en lecture seule : sonder une URL
    # pour savoir ce qu'elle renvoie réellement avant de la mettre dans
    # FEEDS, ou pour comprendre pourquoi une source déjà en place se tait.
    if len(sys.argv) > 2 and sys.argv[1] == "--sonde":
        # Plusieurs adresses d'affilée : chercher le flux natif d'un site
        # veut dire essayer cinq ou six adresses candidates, et les lancer
        # une par une depuis Actions coûtait un déclenchement par essai.
        code = 0
        for url in sys.argv[2:]:
            code = sonde(url) or code
        sys.exit(code)
    if len(sys.argv) > 1 and sys.argv[1] == "--sonde":
        print("usage : python fetch_feeds.py --sonde <url> [url...]")
        sys.exit(2)
    # Décrit des vidéos YouTube pour constituer l'archive des anciennes,
    # celles que le flux de la chaîne ne porte plus. Lecture seule.
    if len(sys.argv) > 2 and sys.argv[1] == "--video":
        sys.exit(decris_videos(sys.argv[2:]))
    main()
