"""
Socle partagé de manipulation de l'historique d'articles (docs/feed.json).

Ce module ne fait AUCUN appel réseau et n'importe aucune dépendance externe :
il est donc importable aussi bien par le robot de collecte (fetch_feeds.py)
que par l'outil de fusion appelé depuis le workflow (merge_feed.py), et
testable hors-ligne (test_pipeline.py).

Il centralise les trois règles qui doivent absolument rester identiques
partout, sous peine de corrompre l'historique :
  1. comment on interprète la date d'un article (parse_date_key) ;
  2. dans quel ordre les articles sont rangés (sort_items) ;
  3. combien on en garde (MAX_HISTORY_DAYS et ses bornes / cap_items).
"""

import hashlib
import html
import json
import os
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

# Combien d'articles on garde — exprimé en JOURS, borné en nombre.
#
# Ce que l'historique complet sert vraiment : l'ouverture de l'app lit
# feed-recent.json (300 articles) ; le fichier complet n'est téléchargé que
# pour la RECHERCHE et le bouton « Tout charger ». Ces réglages décident donc
# de la profondeur de recherche, pas de ce qui s'affiche.
#
# Trois étapes, et chacune répare la précédente :
#
#   20000  (jusqu'au 18/09/2026) — pas un plafond, une absence de plafond. À
#          74 articles/jour il n'aurait mordu que dans huit mois, et feed.json
#          aurait alors pesé 15 Mo réécrits vingt-quatre fois par jour.
#    1500  (18/09) — un vrai plafond, mais un nombre FIXE face à un volume
#          variable. 1500 vaut dix-sept jours à 74/jour… et six jours à
#          249/jour, le régime d'une journée d'annonce comme le 17/09.
#   jours  (22/09) — l'intention est une profondeur, pas un nombre. Ce qui
#          suit vise MAX_HISTORY_DAYS et laisse le nombre flotter.
#
# Les deux bornes ne sont pas décoratives. Sans PLANCHER, une semaine creuse
# réduirait l'historique à peau de chagrin ; sans PLAFOND, le jour de la
# sortie du jeu ramènerait exactement le problème qu'on vient de régler — à
# 1000 articles/jour, trente jours feraient 30 000 articles et 27 Mo.
#
# Le plafond dur est un arbitrage sur la recherche : le fichier complet ne
# se télécharge qu'à la recherche et au bouton « Tout charger », jamais à
# l'ouverture. Voir plus bas pour la valeur et ce qu'elle coûte.
#
# QUINZE JOURS -> TRENTE, le 22/09/2026, quand le projet est devenu une veille
# durable et non un compte à rebours. La mesure a dit que c'était bon marché,
# contre mon attente :
#
#   - l'ouverture de l'app ne paie rien : elle lit feed-recent.json, dont la
#     taille est fixée par RECENT_FEED_SIZE et ne bouge pas d'un octet ;
#   - le dépôt git ne paie presque rien : un commit du robot ne pèse pas le
#     fichier mais son DELTA, et le delta suit le nombre d'articles qui ont
#     changé, pas la profondeur. Mesuré : 1028 passages, 7,2 Mo de pack ;
#   - la déduplication ne paie rien non plus : ses deux passes sont déjà
#     bornées indépendamment de l'historique (FENETRE_MAX = 5000 et
#     FUSION_RETRO_MAX = 3000 dans fetch_feeds).
#
# Reste le seul vrai coût : le téléchargement du fichier complet, à la
# recherche et au bouton « Tout charger ». ~1,5 Mo devient ~2,6 Mo bruts, 465
# Ko devient ~800 Ko compressés — sur une action explicite, pas à chaque
# ouverture.
#
# Trente jours et non quatre-vingt-dix : au-delà, c'est un problème d'ARCHIVE
# et non de plafond. Chercher ce qui s'est dit d'un DLC six mois plus tôt
# demande un découpage de l'historique en fichiers qu'on n'interroge qu'au
# besoin, pas un fichier unique qu'on télécharge en entier. Voir JOURNAL.md.
# QUATRE MILLE -> DOUZE MILLE, le 13/10/2026, et c'est la répétition
# générale du jour J qui l'a imposé.
#
# Le plafond est un NOMBRE D'ARTICLES, pas un nombre de jours. Tant que le
# fil reçoit 125 articles par jour, 4000 couvrent 32 jours et c'est
# MAX_HISTORY_DAYS qui lie — les deux bornes étaient cohérentes. Mesuré en
# rejouant une journée de sortie à partir des vrais titres du corpus :
#
#       125 articles/jour  ->  4000 couvrent  32 jours
#       900 articles/jour  ->  4000 couvrent   4,4 jours
#      1800 articles/jour  ->  4000 couvrent   2,2 jours
#
# Autrement dit, la semaine de la sortie, la rétention de trente jours
# annoncée partout devenait une fiction : l'app n'aurait plus montré que
# l'avant-veille, sans le dire. Rien n'aurait été PERDU — l'archive garde
# tout et se charge mois par mois — mais le fil principal et les
# statistiques calculées dessus auraient travaillé sur deux jours.
#
# Douze mille couvrent 13 jours à 900/jour et 6,6 à 1800 : une vraie semaine
# sous les yeux le jour où il y a le plus à lire.
#
# CE QUE ÇA COÛTE, et ce que ça ne coûte pas. À 732 octets par article
# (mesuré le 13/10), 12 000 articles font ~8,4 Mo bruts contre ~2,9. La
# croissance du dépôt passe d'environ 1,1 à ~3 Mo par jour. En revanche la
# déduplication ne paie RIEN : ses deux passes sont bornées indépendamment
# de l'historique (FENETRE_MAX et FUSION_RETRO_MAX), et la mesure le
# confirme — la durée d'un passage suit le nombre d'articles REÇUS, pas la
# profondeur gardée. L'ouverture de l'app ne paie rien non plus, elle lit
# feed-recent.json dont la taille est fixée par RECENT_FEED_SIZE.
MAX_HISTORY_DAYS = 30
MIN_HISTORY_SIZE = 1500
MAX_HISTORY_SIZE = 12000

# Nombre de sources distinctes à partir duquel un sujet est considéré comme
# une actualité majeure. Un article isolé est en général une reprise ou de
# la supputation ; quatre rédactions dans la foulée signalent un trailer,
# une date ou une annonce.
#
# Vit ici parce que trois modules en dépendent et doivent s'accorder :
# fetch_feeds le publie dans feed.json (l'app y lit le seuil du badge), et
# libelle_recap ci-dessous décide du ton de la notification.
#
# Abaissé de 4 à 3 le 29/08/2026. À 4, le badge était inatteignable : après
# la correction du comptage (record_coverage n'ajoute une source que si elle
# apporte un lien différent), le maximum réellement observé sur 1 299
# articles est de 3 rédactions, et un seuil qu'aucun article n'atteint est
# une fonction morte.
HOT_SOURCE_THRESHOLD = 3

# Combien d'annonces officielles reçoivent leur PROPRE notification avant
# qu'on les regroupe.
#
# La boucle d'envoi était sans plafond : un article officiel, une
# notification, autant de fois qu'il le faut.
#
# CE COMMENTAIRE A ÉTÉ FAUX, et la façon dont il l'est vaut d'être gardée.
# Il affirmait : « le maximum est de 3 dans une même heure et 4 par jour —
# le problème est donc théorique aujourd'hui », et justifiait le plafond de
# cinq par « c'est au-dessus de tout ce qu'on a jamais observé : le plafond
# ne se verra jamais ». Remesuré le 13/10/2026 sur le fil réel :
#
#     maximum par HEURE : 16   (08/10/2026, 18h)
#     maximum par JOUR  : 27   (08/10/2026)
#
# Le plafond avait donc déjà servi, et il avait été dépassé d'un facteur
# trois, pendant que le commentaire continuait d'annoncer qu'il ne servirait
# jamais. Une mesure vieillit ; une mesure DATÉE se rattrape.
#
# DIX, choisi par Antoni le 13/10/2026 pour les notifications push, retirées
# du dépôt le 03/11/2026. Il ne plafonne plus que les alertes de report de
# Discord (send_alertes_report) : dix messages rouges d'affilée suffisent à
# réveiller, et une rafale de plus ne dirait rien de plus.
NOTIFS_OFFICIELLES_MAX = 10

FEED_PATH = "docs/feed.json"

# Nombre d'articles publiés dans le fichier allégé, que l'app charge en
# premier : ~50 Ko compressés contre ~164 Ko pour l'historique complet.
RECENT_FEED_SIZE = 300

# Date de repli pour un article dont la date est absente ou illisible : le
# plancher les envoie en fin de liste plutôt que de faire planter le tri.
DATE_FLOOR = datetime(1970, 1, 1, tzinfo=timezone.utc)

_ISO_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}T")


def parse_date_key(value):
    """Convertit une date d'article en datetime comparable, toujours
    timezone-aware.

    Trois formats coexistent dans l'historique, pour des raisons historiques :
      - ISO 8601 ("2026-08-28T12:45:37+00:00"), le format normal aujourd'hui ;
      - RFC 822 ("Wed, 29 Jul 2026 20:05:05 GMT"), hérité des articles
        collectés avant l'introduction de normalize_date() — le flux ne
        fournissait pas de date structurée et la chaîne brute était stockée
        telle quelle ;
      - vide ou illisible.

    Renvoyer systématiquement un datetime aware est indispensable : trier une
    liste mélangeant datetimes naïfs et aware lève un TypeError, et comparer
    ces dates sous forme de CHAÎNES donne un ordre faux (en ASCII "W" > "2",
    donc toutes les dates RFC 822 remontent avant les dates ISO).
    """
    if not value:
        return DATE_FLOOR

    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    text = str(value).strip()
    if not text:
        return DATE_FLOOR

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        pass

    try:
        parsed = parsedate_to_datetime(text)
        if parsed is not None:
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass

    return DATE_FLOOR


def is_iso_date(value):
    """Vrai si la date est déjà au format ISO 8601 attendu."""
    return bool(value) and bool(_ISO_PREFIX.match(str(value)))


def https_les_vignettes(items):
    """Repasse en https les vignettes servies en http. Rend le nombre corrigé.

    L'app est servie en HTTPS. Une image en `http://` est du CONTENU MIXTE :
    le navigateur la bloque, sans rien dire. `onerror` masque proprement la
    vignette, donc ça dégrade bien — mais ce sont des cartes sans image pour
    une raison purement mécanique. Mesuré le 13/10/2026 : 26 articles, et
    presque tous sur deux domaines (gamekyo.com, geeknplay.fr).

    ON NE PERD RIEN À ESSAYER, et c'est ce qui rend le correctif évident :
    l'image est DÉJÀ bloquée. Si l'hôte ne répond pas en https, elle reste
    masquée exactement comme aujourd'hui ; s'il répond, la carte gagne sa
    vignette. Le pire cas est le statu quo.

    Même famille que normalize_stored_dates : l'historique est rechargé tel
    quel à chaque passage et ne repasse jamais par la collecte, donc une
    vignette posée par une version antérieure y resterait pour toujours.
    """
    corriges = 0
    for item in items:
        img = item.get("image")
        if isinstance(img, str) and img.startswith("http://"):
            item["image"] = "https://" + img[len("http://"):]
            corriges += 1
    return corriges


def normalize_stored_dates(items):
    """Réécrit en ISO 8601 les dates stockées qui n'y sont pas déjà.

    Même logique que recheck_official_status : l'historique est rechargé tel
    quel à chaque exécution et n'est jamais repassé dans le pipeline de
    collecte, donc une donnée mal formée lors d'une ancienne version y reste
    indéfiniment. Sans cette repasse, les ~214 articles au format RFC 822
    fausseraient le tri et la fenêtre de déduplication pour toujours.

    Idempotente : une fois les dates converties, les exécutions suivantes ne
    corrigent plus rien. Renvoie le nombre d'articles corrigés.
    """
    fixed = 0
    for item in items:
        raw = item.get("date")
        if is_iso_date(raw):
            continue
        parsed = parse_date_key(raw)
        if parsed == DATE_FLOOR:
            # Illisible : on n'invente pas une date, on laisse tel quel — le
            # tri s'appuie de toute façon sur le plancher pour ces cas-là.
            continue
        item["date"] = parsed.isoformat()
        fixed += 1
    return fixed


def sort_items(items):
    """Trie les articles du plus récent au plus ancien, sur la date réelle."""
    return sorted(items, key=lambda item: parse_date_key(item.get("date")), reverse=True)


def item_protege(item):
    """Un article que le plafond ne retirera jamais, quel que soit son âge.

    Trois familles, et la même raison pour les trois : ce qu'on ne retrouve
    pas ailleurs. Une reprise d'actualité se re-trouve sur dix sites ; ces
    trois-là, non.

      - « official » : les publications de Rockstar. Ce sont les PLUS
        ANCIENNES de l'historique — l'annonce, le premier trailer, toute la
        période d'attente — donc exactement celles qu'une troncature par la
        fin emporterait en premier.
      - « rockstarmag » : la source française de référence du fil, suivie
        pour elle-même et pas pour sa reprise d'une dépêche.
      - une actualité MAJEURE (HOT_SOURCE_THRESHOLD rédactions ou plus) :
        quand trois rédactions couvrent le même sujet, c'est un évènement.
        Les grosses journées sont précisément celles qu'un plafond au
        compte emporte en premier, puisqu'elles produisent le plus de
        volume.

    Elles sont 116 sur 3 202 au 18/09/2026, soit 3,6 % : les protéger pour
    toujours ne coûte presque rien en place.
    """
    if item.get("official") or item.get("rockstarmag"):
        return True
    return 1 + len(item.get("extraSources") or []) >= HOT_SOURCE_THRESHOLD


# Sur combien de jours RÉVOLUS on mesure le débit. Sept : assez pour qu'un
# jour creux ou un jour d'annonce ne décide pas à lui seul, assez court pour
# suivre un changement de régime en une semaine.
#
# Le jour EN COURS est exclu. Il est incomplet par construction — à midi il
# ne porte que la moitié de ses articles — et le compter tirerait la mesure
# vers le bas à chaque passage de la matinée.
# LE DÉBIT SE MESURE SUR DES JOURNÉES CIVILES, et c'est une correction de
# fond, pas un détail de présentation. L'ancienne version rangeait les
# articles par âge en jours ENTIERS depuis l'instant du passage. À mesure
# que l'heure avance, les articles basculent d'un seau à l'autre, la médiane
# saute, et la fenêtre visée — débit × 30 — saute avec elle.
#
# Relevé sur les 29 VRAIS passages du 14/10/2026, en recalculant la cible
# sur le contenu réel de l'historique à chaque commit de docs/feed.json :
#
#     mesure par âge         3 390 → 4 830, 14 descentes, la pire de 180
#     mesure par jour civil  4 170 à chaque passage, 0 descente
#
# Une descente ne fait pas que retirer des articles : elle relève aussi le
# plancher d'entrée, qui sort du MÊME calcul, donc elle refuse en prime ce
# que les flux servent encore. Les mêmes versions de feed.json relues dans
# Git montrent le résultat : 337 articles sortis de l'historique dans la
# journée, 113 revenus aux passages suivants, recomptés neufs à chaque
# retour.
#
# Le fuseau de Paris et non UTC : c'est déjà la convention du robot pour la
# pause nocturne, et une journée doit vouloir dire la même chose partout.
# Repli explicite sur UTC si les données de fuseaux manquent — l'artefact
# reviendrait en partie, mais le robot ne doit pas s'arrêter pour ça.
try:
    from zoneinfo import ZoneInfo
    FUSEAU_MESURE = ZoneInfo("Europe/Paris")
except Exception:  # pragma: no cover - dépend de l'image, pas du code
    FUSEAU_MESURE = timezone.utc

JOURS_MESURE_DEBIT = 7


def debit_quotidien(items, maintenant=None):
    """Articles ordinaires par jour, en MÉDIANE sur les jours révolus.

    La médiane et non la moyenne : le 18/09/2026 a produit 300 articles
    quand la médiane de la semaine est à 94. Une moyenne aurait laissé ce
    seul jour élargir la fenêtre d'un tiers, puis la laisser rétrécir dès
    qu'il sort de la mesure — l'historique respirerait au rythme des
    journées d'annonce au lieu de suivre le régime de fond.
    """
    maintenant = maintenant or datetime.now(timezone.utc)
    aujourdhui = maintenant.astimezone(FUSEAU_MESURE).date()
    par_jour = {}
    for item in items:
        if item_protege(item):
            continue
        quand = parse_date_key(item.get("date"))
        if quand == DATE_FLOOR:
            continue
        # JOURNÉES CIVILES, pas un âge en heures. Voir FUSEAU_MESURE.
        ecart = (aujourdhui - quand.astimezone(FUSEAU_MESURE).date()).days
        if 1 <= ecart <= JOURS_MESURE_DEBIT:
            par_jour[ecart] = par_jour.get(ecart, 0) + 1
    if not par_jour:
        return 0.0
    comptes = sorted(par_jour.get(j, 0) for j in range(1, JOURS_MESURE_DEBIT + 1))
    milieu = len(comptes) // 2
    if len(comptes) % 2:
        return float(comptes[milieu])
    return (comptes[milieu - 1] + comptes[milieu]) / 2


def taille_historique_visee(items, maintenant=None):
    """Combien d'articles garder pour couvrir MAX_HISTORY_DAYS, bornes comprises.

    Le calcul part du DÉBIT observé — combien d'articles arrivent par jour —
    et le multiplie par la profondeur voulue. Ce n'est pas un détail
    d'implémentation, c'est la correction d'un défaut de conception.

    LA VERSION PRÉCÉDENTE COMPTAIT LES ARTICLES DÉJÀ STOCKÉS qui tombaient
    dans la fenêtre. C'est circulaire : la liste stockée est elle-même
    plafonnée par le nombre que cette fonction rend. Conséquence mesurée le
    22/09/2026 sur le vrai historique, 45 jours de robot simulés :

        débit        gardés / profondeur obtenue
        40/jour      1500 / 33 j      le plancher commande
        94/jour      1500 / 14 j      <- le régime réel, et 14 n'est pas 30
        142/jour     1500 /  9 j
        200/jour     4000 / 19 j      la visée décolle enfin

    Le seuil de bascule se calcule : la visée ne dépasse 1500 que si
    l'apport d'un passage suffit à faire franchir ce nombre aux articles
    ORDINAIRES stockés, soit un débit supérieur au nombre de protégés — 142
    aujourd'hui. En dessous, la fenêtre est gelée à MIN_HISTORY_SIZE et
    MAX_HISTORY_DAYS n'a AUCUN effet, quelle que soit sa valeur. Le passage
    de 15 à 30 jours, le matin même, n'avait donc rien changé du tout.

    Le débit, lui, ne dépend pas de ce qu'on garde : il se lit sur les jours
    révolus, qui sont complets quoi qu'on élague. La même simulation avec ce
    calcul-ci donne 28 jours à 94/jour et 27 à 142/jour, et retombe bien à
    19 puis 7 jours aux gros débits — le plafond dur reprend la main, comme
    voulu.

    DEUX ESTIMATIONS, ET ON GARDE LA PLUS GÉNÉREUSE. Le débit dit ce que la
    fenêtre DEVRAIT contenir ; le comptage dit ce qu'elle contient DÉJÀ.
    Prendre le maximum, c'est refuser les deux erreurs opposées :

      - le comptage seul ne peut pas faire grandir la fenêtre, pour la
        raison circulaire ci-dessus ;
      - le débit seul jetterait ce qu'on a la place de garder. Un afflux
        massif sur un historique jeune n'a pas encore de jour révolu à
        mesurer : le débit vaut alors zéro, et il faudrait couper au
        plancher 4050 articles tous publiés dans la fenêtre. C'est un test
        de la suite qui l'a dit, pas une relecture.

    On compte les articles ORDINAIRES : les protégés ne sont jamais retirés,
    les inclure ferait rétrécir la fenêtre à mesure qu'ils s'accumulent.
    Une date illisible (DATE_FLOOR) ne compte pas non plus.
    """
    maintenant = maintenant or datetime.now(timezone.utc)

    par_le_debit = int(debit_quotidien(items, maintenant) * MAX_HISTORY_DAYS)

    limite = maintenant - timedelta(days=MAX_HISTORY_DAYS)
    deja_la = 0
    for item in items:
        if item_protege(item):
            continue
        quand = parse_date_key(item.get("date"))
        if quand == DATE_FLOOR:
            continue
        if quand >= limite:
            deja_la += 1

    vise = max(par_le_debit, deja_la)
    return max(MIN_HISTORY_SIZE, min(MAX_HISTORY_SIZE, vise))


def plancher_de_retention(items, maintenant=None):
    """La date sous laquelle un article ORDINAIRE serait élagué dès son entrée.

    Sert à refuser en amont ce que cap_items retirerait de toute façon à la
    fin du même passage. Le plancher vient donc du MÊME calcul que le
    plafond — pas d'une constante parallèle qui divergerait au premier
    ajustement.

    Renvoie None quand il n'y a rien à refuser : historique pas encore
    plein, ou plus aucun article ordinaire.

    Attention au piège, rencontré en écrivant ceci : interroger cap_items
    ne marche PAS. L'historique stocké sort déjà plafonné du passage
    précédent, donc cap_items n'a plus rien à retirer et le plancher serait
    toujours None — le filtre ne se déclencherait jamais. Ce qu'il faut
    regarder, c'est si l'historique est PLEIN.

    Pourquoi c'est sûr. Quand il est plein, ajouter un article plus ancien
    que le plus vieux des ordinaires conservés le condamne : le plafond
    retirera le plus ancien, et ce sera lui. Le refuser à l'entrée donne
    donc exactement le même fichier publié — ce n'est pas une estimation
    prudente, c'est une équivalence.

    Une date illisible ne fixe jamais le plancher : elle vaut DATE_FLOOR,
    donc elle l'écraserait à 1970 et le filtre ne refuserait plus rien.
    Même raison qu'au calcul de la fenêtre.
    """
    if len(items) < taille_historique_visee(items):
        return None
    dates = [parse_date_key(i.get("date")) for i in items
             if not item_protege(i)]
    dates = [d for d in dates if d != DATE_FLOOR]
    return min(dates) if dates else None


def cap_items(items, max_size=None):
    """Plafonne l'historique en retirant les articles NON PROTÉGÉS les plus anciens.

    À n'appeler que sur une liste DÉJÀ triée par sort_items : sur une liste
    mal triée, la troncature retirerait les mauvais articles.

    Ce qui est protégé, et pourquoi : voir item_protege.

    Le plafond reste un vrai plafond : ce qui est épargné à un article
    protégé est pris sur un article ordinaire plus ancien, la liste retombe
    bien à max_size.

    Un seul cas la dépasse : s'il n'y a pas assez d'articles ordinaires à
    retirer, parce que les protégés seuls rempliraient l'historique. La
    liste reste alors plus longue que le plafond — dépasser d'un peu vaut
    mieux que jeter ce qu'on a promis de garder. Loin d'être atteint
    aujourd'hui (116 protégés pour un plafond de 1500), mais une fonction ne
    doit pas dépendre d'un « ça n'arrivera pas ».
    """
    if max_size is None:
        max_size = taille_historique_visee(items)
    a_retirer = len(items) - max_size
    if a_retirer <= 0:
        return items, 0

    # Parcours du plus ancien au plus récent : les premiers retirés sont
    # bien les plus vieux, l'ordre d'origine est rendu tel quel.
    gardes = []
    retires = 0
    for item in reversed(items):
        if retires < a_retirer and not item_protege(item):
            retires += 1
            continue
        gardes.append(item)
    gardes.reverse()
    return gardes, retires


# Paramètres de pistage ajoutés aux URL par les régies et les réseaux
# sociaux. Ils ne changent jamais la page servie, mais rendent deux liens
# vers le MÊME article différents pour la déduplication — le même article
# partagé par deux canaux passait donc deux fois.
TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
    "utm_name", "utm_reader", "utm_brand", "utm_social", "utm_social-type",
    "fbclid", "gclid", "gbraid", "wbraid", "dclid", "msclkid", "twclid",
    "igshid", "mc_cid", "mc_eid", "ref_src", "ref_url", "spm",
    "at_medium", "at_campaign", "at_custom1", "at_custom2",
    "xtor", "ncid", "cmpid", "_ga", "_gl", "yclid",
}


def canonical_link(url):
    """Nettoie une URL d'article pour servir de clé de déduplication stable.

    Retire les paramètres de pistage et l'ancre (#...), qui désignent une
    position dans la page et jamais un article différent. Tout le reste est
    conservé tel quel : certains sites font transiter l'identifiant de
    l'article par un paramètre (?p=123, ?id=456), les supprimer casserait
    le lien.

    En cas d'URL illisible, renvoie la valeur d'origine — mieux vaut un
    doublon qu'un lien cassé.
    """
    if not url or "://" not in url:
        return url
    try:
        parts = urlparse(url)
        gardes = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                  if k.lower() not in TRACKING_PARAMS]
        return urlunparse((parts.scheme, parts.netloc, parts.path, parts.params,
                           urlencode(gardes), ""))
    except Exception:
        return url


def canonicalize_stored_links(items):
    """Applique canonical_link à l'historique déjà stocké.

    Même raison que normalize_stored_dates : l'historique n'est jamais
    repassé dans le pipeline de collecte, donc les liens engrangés avant
    cette règle garderaient leurs paramètres de pistage indéfiniment — et
    continueraient de faire doublon avec leurs équivalents propres.

    Les articles qui deviennent identiques après nettoyage sont fusionnés,
    le premier rencontré étant conservé. Renvoie (liste nettoyée, liens
    modifiés, doublons retirés).
    """
    nettoyes = 0
    vus = set()
    resultat = []
    for item in items:
        origine = item.get("link", "")
        propre = canonical_link(origine)
        if propre != origine:
            item["link"] = propre
            nettoyes += 1
        if propre in vus:
            continue
        vus.add(propre)
        resultat.append(item)
    return resultat, nettoyes, len(items) - len(resultat)


def load_feed(path=FEED_PATH):
    """Charge le fichier de sortie complet (métadonnées + articles).

    Renvoie une structure vide plutôt que de lever si le fichier est absent
    ou corrompu — le robot doit pouvoir repartir même d'un fichier illisible.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"items": []}
        data.setdefault("items", [])
        return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {"items": []}


def load_items(path=FEED_PATH):
    """Charge uniquement la liste des articles déjà connus."""
    return load_feed(path).get("items", [])


def recent_path_for(path):
    """Chemin du fichier allégé correspondant à un fichier de flux."""
    if path.endswith("feed.json"):
        return path[:-len("feed.json")] + "feed-recent.json"
    return path + ".recent.json"


def write_feed_pair(data, path=FEED_PATH):
    """Écrit le fichier complet ET sa version allégée.

    Les deux doivent toujours être générés ensemble : après une fusion
    consécutive à un conflit de push, republier le fichier complet sans
    régénérer l'allégé laisserait l'app afficher un état périmé sans que
    rien ne le signale.
    """
    write_feed(data, path)

    allege = dict(data)
    items = data.get("items", [])
    # Tri défensif : prendre les N premiers de la liste telle quelle
    # supposerait qu'elle est déjà triée. C'est vrai des appelants
    # actuels, mais un fichier allégé qui contiendrait silencieusement des
    # articles au hasard serait invisible à l'œil nu — l'invariant est donc
    # garanti ici plutôt que documenté. Sans effet si la liste est triée.
    allege["items"] = sort_items(items)[:RECENT_FEED_SIZE]
    # Prévient l'app qu'elle ne voit pas tout : sans ce drapeau, une
    # recherche renverrait silencieusement des résultats incomplets.
    allege["partial"] = len(items) > RECENT_FEED_SIZE
    allege["full_url"] = os.path.basename(path)
    # Les aperçus de la nuit ne servent qu'à discord_notify, qui lit le
    # fichier COMPLET. L'app, elle, retélécharge celui-ci à chaque ouverture :
    # y laisser cinq articles en double se paierait à chaque visite, pour
    # quelque chose qu'aucune ligne de docs/index.html ne lit.
    #
    # dict() et non une écriture directe : `allege` est une copie de surface
    # de `data`, modifier son attente_recap modifierait aussi celui du fichier
    # complet — donc effacerait l'arriéré qu'on est en train de reporter.
    attente = allege.get("attente_recap")
    if isinstance(attente, dict) and "apercus" in attente:
        sans = dict(attente)
        sans.pop("apercus", None)
        allege["attente_recap"] = sans
    write_feed(allege, recent_path_for(path))
    return len(allege["items"])


# ---------------------------------------------------------------------------
# Fichiers de liaison entre le robot et les notifications
# ---------------------------------------------------------------------------
# fetch_feeds.py dépose ce qu'il a trouvé dans des fichiers hors du dépôt, et
# discord_notify.py comme push_notify.py les relisent. Ces deux lecteurs
# vivaient en double, à l'identique, dans les deux modules — la duplication
# exacte que check_sources_sync.py existe pour surveiller ailleurs, et qui
# avait déjà dérivé en silence sur la liste des sources fin août.
#
# Ils sont ici parce que les deux canaux doivent lire EXACTEMENT la même
# chose : deux copies qui divergeraient feraient annoncer deux nombres
# différents pour le même passage.


def lire_liste(path):
    """Lit un fichier JSON contenant une liste, ou renvoie [].

    Tolérante par construction : un fichier absent est le cas NORMAL (le
    robot ne l'écrit que s'il a quelque chose à dire), et un fichier abîmé
    ne doit pas empêcher la notification de partir.
    """
    if not path:
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []


def lire_json_objet(path):
    """Lit un fichier JSON contenant un objet, ou renvoie {} (même tolérance que lire_liste)."""
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def lire_totaux_recap(variable="RECAP_TOTALS_FILE"):
    """Ce que le récapitulatif doit annoncer, déposé par fetch_feeds.py.

    Contient les comptes du passage PLUS ceux mis de côté pendant la pause
    nocturne : les articles de la nuit ont été publiés au fil de l'eau, donc
    à 5h ils ne sont plus « nouveaux » et la liste ne les contient plus.
    Sans ce fichier — lancement local, version antérieure — on retombe sur
    le comptage direct de la liste, qui reste juste hors pause.

    Renvoie None à la moindre anomalie plutôt qu'un tuple partiel : un
    compte à moitié lu ferait annoncer un nombre faux, ce qui est pire que
    de retomber sur le comptage direct.
    """
    chemin = os.environ.get(variable, "")
    if not chemin:
        return None
    try:
        with open(chemin, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return (int(data.get("articles", 0)),
                int(data.get("officiels", 0)),
                int(data.get("sommet", 0)))
    except (TypeError, ValueError):
        return None


def lire_apercus_recap(variable="RECAP_TOTALS_FILE"):
    """Les articles que le récapitulatif peut citer, déposés par le robot.

    Lecture SÉPARÉE de lire_totaux_recap, qui rend trois entiers et est
    appelée aussi bien par Discord que par les notifications push. Élargir son
    tuple aurait cassé le second pour un besoin qui ne concerne que le
    premier.

    Rend [] à la moindre anomalie : un récapitulatif sans liens reste un
    récapitulatif juste, un récapitulatif avec des liens inventés ne l'est
    pas.
    """
    chemin = os.environ.get(variable, "")
    if not chemin:
        return []
    try:
        with open(chemin, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []
    if not isinstance(data, dict):
        return []
    return apercus_assainis(data.get("apercus"))


class FeedInvalide(Exception):
    """Le fichier qu'on s'apprête à écrire est abîmé — on n'écrit pas."""


# En dessous de ce seuil on considère que la perte est trop grosse pour être
# une purge légitime. Les deux conditions sont exigées ensemble : un dépôt
# jeune peut perdre un fort pourcentage sur quelques articles sans que ce
# soit grave, et un gros historique peut perdre 50 articles sur 20 000 lors
# d'une déduplication normale.
PERTE_MAX_RATIO = 0.10
PERTE_MAX_ABSOLUE = 50


def valide_avant_ecriture(data, precedent=None, elagues=0, maintenant=None):
    """Vérifie qu'un flux est publiable, et lève FeedInvalide sinon.

    Publier un fichier abîmé est pire que ne rien publier : l'app le charge,
    l'affiche, et le prochain passage repart de cet état corrompu. Mieux
    vaut échouer bruyamment — le job passe en échec, le signal de vie part
    en /fail, et l'ancien feed.json reste en place et servi.

    `precedent` : le flux tel qu'il était avant ce passage, pour détecter une
    chute anormale du nombre d'articles. Une déduplication rétroactive en
    retire légitimement quelques-uns ; en perdre un dixième d'un coup est un
    bug, pas un nettoyage.

    `elagues` : le nombre d'articles que cap_items a retirés VOLONTAIREMENT.
    Sans ce paramètre, abaisser le plafond ferait échouer le premier passage
    qui l'applique — au 18/09/2026, l'historique tombe de 3202 à ~1600, soit
    la moitié : très au-delà du seuil de perte. Or ce n'est pas une perte,
    c'est la purge demandée, et cap_items en rend le compte exact.

    Le garde-fou n'en est pas affaibli : on ne soustrait que ce qui a été
    délibérément retiré et compté. Un article qui disparaît EN PLUS de
    l'élagage fait toujours monter le total et déclenche l'alerte.
    """
    items = data.get("items")
    if not isinstance(items, list):
        raise FeedInvalide("« items » absent ou n'est pas une liste")

    sans_lien = sum(1 for i in items if not (isinstance(i, dict) and i.get("link")))
    if sans_lien:
        raise FeedInvalide(f"{sans_lien} article(s) sans lien exploitable")

    sans_titre = sum(1 for i in items if not i.get("title"))
    if sans_titre:
        raise FeedInvalide(f"{sans_titre} article(s) sans titre")

    liens = [i["link"] for i in items]
    doublons = len(liens) - len(set(liens))
    if doublons:
        raise FeedInvalide(f"{doublons} lien(s) en double — la déduplication a échoué")

    avant = len((precedent or {}).get("items") or [])
    perdus = avant - len(items) - max(0, elagues)
    if avant and perdus > PERTE_MAX_ABSOLUE and perdus > avant * PERTE_MAX_RATIO:
        raise FeedInvalide(
            f"{perdus} articles perdus sur {avant} "
            f"({100 * perdus / avant:.0f} %) hors élagage volontaire "
            f"({max(0, elagues)}) — trop pour une purge normale")

    # LE RESTE DU FICHIER, et pas seulement les articles.
    #
    # Jusqu'au 13/10/2026 ce garde-fou ne regardait que `items`. Le choix de
    # portée était défendable — les articles sont le produit — mais il
    # laissait passer en silence un bug qui viderait la mémoire des
    # incidents ou ferait reculer un compteur cumulatif. Or ces champs ont
    # exactement la propriété qui rend une perte invisible : personne ne les
    # regarde au quotidien, et le passage suivant repart de l'état publié.
    #
    # Deux règles seulement, et volontairement grossières. On ne vérifie pas
    # que les valeurs sont JUSTES — c'est le travail des tests — mais qu'un
    # champ cumulatif ne disparaît pas et ne recule pas d'un coup.
    for cle in ("sources_incidents", "sources_incidents_compte",
                "sources_entries_history", "sources_silence"):
        if cle in (precedent or {}) and (precedent or {}).get(cle) and cle not in data:
            raise FeedInvalide(f"« {cle} » a disparu du fichier à publier")

    # Le journal des incidents ne rétrécit que par la fenêtre de rétention. On compare donc à ce
    # qui SURVIT à la rétention, pas au journal brut : le 11/11/2026, vingt-deux des trente-trois
    # incidents dataient du même jour (la panne du 12/10) et sont sortis ensemble de la fenêtre de
    # 30 jours ; le garde-fou y a vu une perte de 33 à 11, a refusé d'écrire, et le robot est
    # resté bloqué à chaque passage. Les entrées sans date de fin lisible comptent comme survivantes.
    av = (precedent or {}).get("sources_incidents")
    ap = data.get("sources_incidents")
    if isinstance(av, list) and isinstance(ap, list) and len(av) >= 10:
        limite = (maintenant or datetime.now(timezone.utc)) - timedelta(days=INCIDENTS_JOURS)

        def _expire(i):
            try:
                return bool(i.get("fin")) and parse_date_key(i["fin"]) < limite
            except Exception:
                return False
        attendus = sum(1 for i in av if not _expire(i))
        if len(ap) < attendus / 2:
            raise FeedInvalide(
                f"le journal des incidents tombe de {len(av)} à {len(ap)} entrées "
                f"(attendu : environ {attendus} après la fenêtre de rétention)")

    return len(items)


def write_feed(data, path=FEED_PATH):
    """Écrit le fichier de sortie.

    L'indentation est conservée volontairement : sur GitHub Pages le fichier
    est servi compressé, donc la retirer ne ferait gagner que ~3 % sur le
    réseau réel (155 Ko -> 151 Ko une fois gzippé), au prix d'un feed.json
    illisible dans l'interface GitHub et de diffs de commit sur une seule
    ligne. Le compromis n'en vaut pas la peine.
    """
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Le cache de décodage Google News
#
# POURQUOI IL A SON PROPRE FICHIER, HORS DE docs/
#
# `source_link` — le lien de kiosque d'où vient un article — était publié
# sur chaque article. Mesuré le 06/10/2026 sur le fil réel :
#
#     feed.json      994 Ko gzip, dont 533 Ko de source_link  (53,6 %)
#     archives      1116 Ko gzip, dont 593 Ko de source_link  (53 %)
#
# 33 % des octets BRUTS, mais 54 % des octets COMPRESSÉS : les liens de
# kiosque sont du base64, donc à haute entropie, donc quasi incompressibles
# là où tout le reste se tasse. Un chargement complet coûtait 2,27 Mo au
# téléphone ; la moitié servait à un cache que l'app n'ouvre jamais.
#
# Car le lecteur de ce cache est le ROBOT, et lui seul : sans lui, chaque
# passage re-décoderait les liens Google News déjà résolus, à une seconde
# par lien. Le besoin est réel, sa place sur le réseau ne l'était pas.
#
# Le fichier vit donc à la racine et non dans docs/ : GitHub Pages ne sert
# que docs/, si bien que l'app ne peut même pas le demander par erreur.
# C'est de l'état de travail, pas du contenu de site.
#
# Les articles gardent tout de même source_link pendant
# JOURS_SOURCE_LINK_PUBLIE jours, pour que l'app puisse suivre un lien
# corrigé jusqu'à sa nouvelle adresse — voir elague_source_link.
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Le journal des incidents
#
# POURQUOI IL EXISTE
#
# Le 05/10/2026 au soir, j'ai annoncé à Antoni que `reddit-leaks` rendait un
# flux vide « depuis deux passages » et qu'une alerte Discord partirait le
# lendemain. Les deux étaient faux. En rejouant 120 versions de feed.json :
# la source n'avait été muette QU'UNE FOIS, le 02/10 à 00h02, revenue à
# 02h02, et aucune alerte n'était partie ni n'aurait pu partir.
#
# Il n'y avait pas d'autre moyen de le savoir. Le projet sait dire « elle va
# mal MAINTENANT » (sources_health) et « DEPUIS QUAND » (sources_silence).
# Il ne savait pas dire « elle est tombée deux fois ce mois-ci, et les deux
# fois elle est revenue seule » — parce que suivre_sources_muettes cesse de
# suivre une source rétablie et jette, à cette ligne, tout ce qu'elle savait
# de l'épisode.
#
# LA RÈGLE QUI SÉPARE LES DEUX
#
#     sources_silence   est l'ÉTAT    : ce qui va mal en ce moment.
#     sources_incidents est la MÉMOIRE : ce qui est allé mal et n'y va plus.
#
# Une panne EN COURS n'entre donc jamais dans le journal. L'y écrire en plus
# créerait deux sources de vérité qui finiraient par se contredire, et
# obligerait à réécrire une entrée ouverte à chaque passage.
# ---------------------------------------------------------------------------

# Trente jours, comme SILENT_SOURCE_DAYS : c'est déjà l'horizon du projet,
# et le bloc affiché annonce une période.
INCIDENTS_JOURS = 30

# Ceinture. Elle ne devrait plus servir maintenant que la liste est filtrée
# (voir INCIDENTS_DUREE_MIN_H) : sur les 21 jours reconstruits, huit
# incidents par mois passaient le filtre.
INCIDENTS_MAX = 100

# Durée en dessous de laquelle un incident est COMPTÉ mais pas LISTÉ.
#
# Mesuré en rejouant les 630 versions de docs/feed.json de l'historique Git
# à travers incidents_termines, le 07/10/2026 — 21,3 jours, du 15/09 au
# 06/10 :
#
#     319 pannes terminées, soit 15 PAR JOUR
#        moins d'1 h     25
#        1 à 3 h        246
#        3 à 12 h        48
#        plus de 12 h     0     <- aucune, jamais
#
# Le journal tel qu'il a été livré le 06/10 au soir en aurait enregistré
# 449 par mois pour un plafond de 100 : quinze lignes par jour, rempli en
# une semaine, et « aucun incident depuis 30 jours » plus jamais affiché —
# c'est-à-dire précisément la ligne qui justifiait de l'écrire.
#
# Trois heures laissent 8 incidents par mois une fois les flux nocturnes
# écartés. Les 380 autres ne disparaissent pas pour autant : ils alimentent
# compte_incidents, qui répond à « est-ce que cette source va bien ces
# temps-ci ? » sans noyer la liste.
INCIDENTS_DUREE_MIN_H = 3.0

# Mois de comptage gardés. Deux suffisent pour « ce mois-ci » et « le mois
# dernier » ; au-delà, l'historique Git reste la source de vérité.
INCIDENTS_MOIS_GARDES = 2


def incident_notable(incident):
    """Cet incident mérite-t-il sa LIGNE, ou seulement son trait au compteur ?

    Deux raisons de ne pas lister :

    - il a duré moins de INCIDENTS_DUREE_MIN_H. Un hoquet d'un passage n'est
      pas une panne, et il y en a onze par jour ;
    - sa source est déclarée `tombe_la_nuit`. Les deux flux YouTube
      descendent chaque nuit entre 4 h et 8 h — 43 épisodes sur 21 jours,
      soit 61 par mois à eux deux, les deux plus gros « fautifs » du
      classement. Ce n'est pas une panne, c'est un horaire, et le journal
      (JOURNAL.md) le documente depuis le 16/09/2026.

    Rien n'est caché pour autant : l'un comme l'autre comptent au compteur
    par source. Une source non déclarée qui se mettrait à tomber toutes les
    nuits s'y verrait tout de suite, et c'est ce qui permet de n'avoir à
    déclarer que ce qu'on a observé.
    """
    if incident.get("routine"):
        return False
    return (incident.get("heures") or 0) >= INCIDENTS_DUREE_MIN_H


def ajoute_incidents(journal, nouveaux, maintenant=None):
    """Ajoute au journal les incidents clos NOTABLES. Rend le journal.

    Élagué dans cet ordre : d'abord par l'âge, ensuite par le nombre. Le
    plafond s'applique en dernier pour qu'un afflux d'incidents récents ne
    puisse pas pousser dehors un incident d'hier au profit d'un d'il y a
    trois semaines.
    """
    maintenant = maintenant or datetime.now(timezone.utc)
    limite = maintenant - timedelta(days=INCIDENTS_JOURS)
    tout = list(journal or []) + [i for i in (nouveaux or []) if incident_notable(i)]
    gardes = [i for i in tout
              if i.get("fin") and parse_date_key(i["fin"]) >= limite]
    gardes.sort(key=lambda i: i["fin"], reverse=True)
    return gardes[:INCIDENTS_MAX]


def compte_incidents(compteur, nouveaux, maintenant=None):
    """Le nombre de pannes par source et par mois, hoquets compris.

    C'est la réponse à « est-ce que cette source va bien ces temps-ci ? » —
    la question à laquelle je n'ai pas su répondre le 05/10/2026, et qui
    m'avait fait rejouer 120 versions de feed.json pour découvrir que je
    m'étais trompé.

    Compté par MOIS plutôt que sur une fenêtre glissante : un cumul exact et
    deux clés suffisent, là où une fenêtre exigerait de garder la date de
    chaque hoquet — 456 par mois, soit plus de poids que la liste qu'on
    vient justement d'alléger.

    Le poids est borné des deux côtés : INCIDENTS_MOIS_GARDES mois et autant
    de sources qu'il en existe. Mesuré sur l'historique réel, 320 coupures
    réparties sur deux mois et 38 sources tiennent en 5 ko bruts.
    """
    # Copie en PROFONDEUR : une copie de surface partagerait les entrées
    # {nom, n, heures} avec `stored`, et incrémenter le compteur réécrirait
    # l'état d'AVANT ce passage. Le garde-fou de publication compare les
    # deux — il comparerait alors une valeur à elle-même.
    compteur = {mois: {sid: dict(e) for sid, e in sources.items()}
                for mois, sources in (compteur or {}).items()}
    for incident in (nouveaux or []):
        fin = incident.get("fin")
        sid = incident.get("source")
        if not fin or not sid:
            continue
        mois = parse_date_key(fin).strftime("%Y-%m")
        entree = compteur.setdefault(mois, {}).setdefault(
            sid, {"nom": incident.get("nom") or sid, "n": 0, "heures": 0.0})
        entree["nom"] = incident.get("nom") or entree["nom"]
        entree["n"] += 1
        entree["heures"] = round(entree["heures"] + (incident.get("heures") or 0), 1)
    for mois in sorted(compteur, reverse=True)[INCIDENTS_MOIS_GARDES:]:
        del compteur[mois]
    return compteur


CACHE_DECODAGE_PATH = "decode-cache.json"


def lire_cache_decodage(path=CACHE_DECODAGE_PATH):
    """{lien de kiosque -> vrai lien}, ou {} si le fichier manque.

    Un cache absent ou abîmé n'est JAMAIS une erreur : il se reconstruit
    tout seul au fil des passages, au prix de quelques décodages. Le faire
    échouer priverait le fil de sa mise à jour pour une donnée dérivée.
    """
    try:
        with open(path, encoding="utf-8") as f:
            brut = json.load(f)
    except (OSError, ValueError):
        return {}
    liens = brut.get("liens") if isinstance(brut, dict) else None
    if not isinstance(liens, dict):
        return {}
    return {k: v for k, v in liens.items()
            if isinstance(k, str) and isinstance(v, str) and k and v}


def ecrire_cache_decodage(cache, path=CACHE_DECODAGE_PATH, maintenant=None):
    """Écrit le cache, TRIÉ. Rend le nombre d'entrées.

    Le tri n'est pas cosmétique. Le robot réécrit ce fichier 28 fois par
    jour ; dans l'ordre d'insertion, deux passages voisins le brasseraient
    différemment et Git ne saurait plus en faire un petit delta. Trié, un
    passage qui ajoute trois liens produit un diff de trois lignes.
    """
    write_feed({"generated_at": _horodatage(maintenant),
                "liens": dict(sorted(cache.items()))}, path)
    return len(cache)


# ---------------------------------------------------------------------------
# La mémoire des élagués : un article qui revient n'est pas une nouveauté
# ---------------------------------------------------------------------------
#
# Le fil accepte à l'entrée des articles plus vieux que ce que la fenêtre
# garde. Un article élagué peut donc être reservi par sa source, rentrer,
# repartir, rentrer encore — et il est recompté NEUF à chaque retour.
# Mesuré le 14/10/2026 : 309 articles élagués dans la matinée, 112 revenus
# dans les trois passages suivants, soit 40 % des « nouveaux » de la
# journée.
#
# La cause de fond — une fenêtre qui oscillait avec l'heure — est corrigée
# ailleurs (voir FUSEAU_MESURE). Cette mémoire-ci est indépendante : elle
# tient même si la fenêtre bouge pour une vraie raison, et c'est pour ça
# qu'elle existe plutôt que de faire confiance à l'autre correction.
#
# CE QU'ELLE NE FAIT PAS : empêcher l'article de rentrer. Il rejoint
# l'historique comme avant. Elle l'empêche seulement d'être COMPTÉ neuf,
# donc d'être annoncé et de gonfler le « N nouveaux ».
#
# ELLE NE VIT PAS DANS feed.json. Le fichier publié est lu par l'app, et
# cette mémoire ne la regarde pas : un fichier à part, comme le cache de
# décodage, écrit par le robot et jamais servi.
MEMOIRE_ELAGUES_PATH = "elagues-recents.json"

# Quinze jours : un article élagué vers trente jours d'âge peut encore
# être reservi jusqu'à quarante-cinq (MAX_ARTICLE_AGE_DAYS côté robot),
# donc quinze jours de mémoire couvrent toute la queue. Au-delà, l'entrée
# le refuse d'elle-même.
JOURS_MEMOIRE_ELAGUES = 15

# Et un plafond, parce qu'un fichier réécrit à chaque passage ne doit pas
# pouvoir enfler sans borne. Les plus récemment élagués sont gardés : ce
# sont eux qui risquent de revenir.
MEMOIRE_ELAGUES_MAX = 5000


def lire_elagues_recents(path=MEMOIRE_ELAGUES_PATH):
    """{lien élagué -> date de l'élagage}, ou {} si le fichier manque.

    Comme le cache de décodage, un fichier absent ou abîmé n'est jamais une
    erreur : au pire quelques articles seront recomptés neufs une fois.
    """
    try:
        with open(path, encoding="utf-8") as f:
            brut = json.load(f)
    except (OSError, ValueError):
        return {}
    liens = brut.get("liens") if isinstance(brut, dict) else None
    if not isinstance(liens, dict):
        return {}
    return {k: v for k, v in liens.items()
            if isinstance(k, str) and isinstance(v, str) and k and v}


def note_elagues(memoire, liens, maintenant=None):
    """Retient que ces liens viennent d'être élagués. Rend la mémoire."""
    quand = _horodatage(maintenant)
    for lien in liens:
        if lien:
            memoire[lien] = quand
    return memoire


def elague_memoire_elagues(memoire, maintenant=None):
    """Oublie ce qui est trop vieux, puis ce qui dépasse le plafond."""
    maintenant = maintenant or datetime.now(timezone.utc)
    limite = maintenant - timedelta(days=JOURS_MEMOIRE_ELAGUES)
    vivants = {}
    for lien, quand in memoire.items():
        note = parse_date_key(quand)
        # Une date illisible ne doit pas rendre l'entrée immortelle.
        if note != DATE_FLOOR and note >= limite:
            vivants[lien] = quand
    if len(vivants) <= MEMOIRE_ELAGUES_MAX:
        return vivants
    recents = sorted(vivants.items(), key=lambda kv: kv[1], reverse=True)
    return dict(recents[:MEMOIRE_ELAGUES_MAX])


def ecrire_elagues_recents(memoire, path=MEMOIRE_ELAGUES_PATH, maintenant=None):
    """Écrit la mémoire, TRIÉE — même raison que pour le cache de décodage :
    un fichier réécrit vingt-huit fois par jour doit produire de petits
    diffs, sinon chaque passage réécrit tout le fichier dans Git."""
    write_feed({"generated_at": _horodatage(maintenant),
                "liens": dict(sorted(memoire.items()))}, path)
    return len(memoire)


def elague_cache_decodage(cache, items, vus=()):
    """Ne garde que les entrées encore susceptibles de servir.

    Une entrée sert dans deux cas.

    1. Son ARTICLE est encore dans le fil : un lien de kiosque qui reparaît
       dans un flux pointe vers un article déjà connu, et le cache évite de
       le décoder une seconde fois.
    2. Son lien brut a été VU dans un flux ce passage (`vus`), même si
       l'article a été refusé ensuite. Corrigé le 19/12/2026 : ce second cas
       manquait, et le commentaire qui était ici affirmait que le refus du
       plancher (`plancher_de_retention`) tombe AVANT le décodage. C'est
       l'inverse : le décodage a lieu d'abord, parce que le statut « officiel »,
       qui protège un article du plancher, dépend du lien DÉCODÉ. Mesuré le
       19/12/2026 sur cinq passages : 534 à 650 liens décodés par passage,
       530 à 647 retirés aussitôt du cache (journal du robot, « Décodages de
       ce passage »), et « 604 article(s) refusé(s) à l'entrée : plus anciens
       que le plancher » dans le même journal. Chaque heure, Google resservait
       ces vieux articles, le robot les décodait, le plancher les refusait,
       l'élagage les oubliait, et on recommençait. Les garder tant que Google
       les renvoie les décode une seule fois ; le cache reste borné par ce que
       les flux renvoient réellement.

    Les liens des « autres sources » comptent aussi : un article dédupliqué
    y survit sous son propre lien, et c'est lui que le flux resservira.
    """
    vivants = set()
    for item in items:
        if item.get("link"):
            vivants.add(item["link"])
        for autre in (item.get("extraSources") or []):
            if autre.get("link"):
                vivants.add(autre["link"])
    return {brut: vrai for brut, vrai in cache.items() if vrai in vivants or brut in vus}


# Combien de jours un article publié garde son `source_link`.
#
# Ce champ ne sert plus qu'à une chose côté app : suivre un article jusqu'à
# sa nouvelle adresse quand le robot corrige son lien, pour qu'il ne
# redevienne pas « non lu » (voir migreLiensDecodes).
#
# TROIS JOURS depuis le 10/11/2026 (choix d'Antoni, à la place de sept, puis
# de la suppression complète décidée le 27/10 et jamais faite). Sept jours
# couvraient tout téléphone ouvert une fois par semaine ; trois couvrent un
# téléphone ouvert au moins tous les trois jours — ce qui est le cas du sien.
# CE QUI SE PERD, et c'est écrit : si le robot corrige un lien et que le
# téléphone n'est pas ouvert pendant plus de trois jours, l'article repasse
# « non lu » (comme les 453 articles du 03 au 06/10/2026).
#
# Mesuré le 10/11/2026 avec elague_source_link sur le fil publié (5 754
# articles, 1 498 portaient le champ) : feed.json gzippé 1 044 Ko à sept
# jours, 876 Ko à trois (−16,1 %, 862 champs retirés). Les autres fenêtres,
# sur le même fil : aucune 748 Ko, 1 j 827 Ko, 2 j 852 Ko, 3 j 871 Ko. Mesure
# antérieure (06/10/2026) : aucune 461 Ko, 2 j 504 Ko, 7 j 615 Ko, 14 j 749
# Ko, 30 j 966 Ko.
JOURS_SOURCE_LINK_PUBLIE = 3


def elague_source_link(items, maintenant=None, jours=JOURS_SOURCE_LINK_PUBLIE):
    """Retire `source_link` des articles publiés trop vieux. Rend le compte.

    À n'appeler QU'APRÈS avoir écrit le cache de décodage : c'est lui qui
    garde la correspondance pour le robot. Ici on ne décide que de ce que le
    téléphone télécharge.
    """
    maintenant = maintenant or datetime.now(timezone.utc)
    limite = maintenant - timedelta(days=jours)
    retires = 0
    for item in items:
        if not item.get("source_link"):
            continue
        if parse_date_key(item.get("date")) < limite:
            item.pop("source_link", None)
            retires += 1
    return retires


# ---------------------------------------------------------------------------
# L'archive mensuelle
#
# feed.json est une FENÊTRE : il garde MAX_HISTORY_DAYS de profondeur et
# jette le reste. Tant que le projet visait le 19/11/2026, jeter allait de
# soi — personne ne cherche l'actualité d'il y a six mois d'un jeu qui n'est
# pas sorti. Le projet est devenu une veille durable le 22/09/2026, et ce
# geste est devenu une perte : chercher ce qui s'est dit d'un DLC six mois
# plus tôt ne rentrera jamais dans une fenêtre, quel que soit son réglage.
#
# L'archive est l'autre moitié : un fichier par MOIS, sous docs/archives/,
# plus un index. Ce qui sort de la fenêtre y est déjà, et y reste.
#
# Pourquoi le mois, et pas un seul gros fichier ni un fichier par jour :
#
#   - un mois RÉVOLU ne change plus jamais. Son fichier est écrit une fois,
#     puis plus aucun commit du robot ne le touche — le dépôt ne grossit
#     donc pas de son poids à chaque passage, et le navigateur peut le
#     garder en cache indéfiniment. C'est toute la différence avec un
#     fichier unique, qui serait réécrit vingt-quatre fois par jour ;
#   - un fichier par jour ferait des centaines de requêtes pour couvrir une
#     recherche d'un an. Le mois est le grain où l'on demande « et en
#     mars ? » sans avoir à demander trente fois.
#
# CE N'EST PAS UN ÉLAGAGE DÉGUISÉ. On n'archive pas « ce qui va être jeté »,
# on archive TOUT ce qui est publié, à chaque passage. La différence compte :
#
#   - si l'archive rate un article une fois (passage interrompu, conflit de
#     push, bogue), le passage suivant le remet — tant qu'il est encore dans
#     la fenêtre. N'archiver que les élagués n'offrirait aucun rattrapage :
#     l'article serait perdu des deux côtés, et rien ne le dirait ;
#   - la première exécution remplit l'archive avec l'historique entier au
#     lieu de partir de zéro.
#
# Le prix est de réécrire le fichier du mois EN COURS à chaque passage. Les
# autres ne bougent pas. C'est exactement le comportement voulu.
# ---------------------------------------------------------------------------

# Premier jour — heure de Paris — dont le fil, archive comprise, garde TOUS
# les articles. Publié dans feed.json pour que l'app sache où commence une
# statistique honnête.
#
# Ce n'est pas une valeur qu'on peut recalculer à partir des articles, et
# c'est pour ça qu'elle est écrite ici en dur. Elle vient de deux faits
# datés, qu'aucun article ne porte :
#
#   - jusqu'au 22/09/2026 à 14h44, la fenêtre de rétention était de 15 jours
#     (MAX_HISTORY_DAYS). Au-delà, le robot élaguait, et ce qui a survécu
#     avant le 07/09 n'est qu'un reste : ce que le plancher de 1 500
#     articles a gardé, plus les articles protégés ;
#   - le 22/09 l'archive a été créée à partir de cette fenêtre, et elle
#     reçoit depuis le fil ENTIER à chaque passage (`archiver(all_items)`).
#     Tout ce qui quitte la fenêtre y reste.
#
# Le 07/09 est donc le premier jour conservé, mais il est partiel (la limite
# tombe en cours de journée) : le premier jour COMPLET est le 08/09. Mesuré
# sur le fil le 23/09/2026 — 7 à 8 articles par jour jusqu'au 07/09, puis
# 33 à 299 à partir du 08/09.
#
# Tant que l'archive tient, cette date ne bouge plus. audit_donnees.py
# vérifie qu'aucun mois ne manque depuis : un trou la rendrait fausse, et
# les statistiques de l'app avec elle.
COUVERTURE_COMPLETE_DEPUIS = "2026-09-08"

ARCHIVE_DIR = "docs/archives"

# Au-delà, le mois est coupé en tranches numérotées. Un mois ordinaire
# (~94 articles/jour) en fait environ 2800 et tient en une tranche. Le mois
# de la sortie n'en fera pas 2800 mais plusieurs dizaines de milliers, et un
# fichier de 25 Mo ne se télécharge pas depuis un téléphone.
#
# Les tranches existent DÈS MAINTENANT, avant d'en avoir besoin, et l'index
# donne toujours une LISTE de fichiers même quand elle n'en contient qu'un.
# Les ajouter en novembre voudrait dire changer le format publié pendant le
# mois le plus chargé de la vie du projet — soit le pire moment possible,
# exactement l'argument qui a fait avancer le plancher de rétention au 22/09
# plutôt qu'en octobre.
ARCHIVE_MAX_PAR_FICHIER = 2500


def mois_de(item):
    """Le mois d'un article, « YYYY-MM », d'après sa date."""
    return parse_date_key(item.get("date")).strftime("%Y-%m")


def _nom_tranche(mois, rang):
    """« 2026-09.json » pour la première tranche, « 2026-09.2.json » ensuite.

    La première tranche garde le nom nu pour que l'adresse la plus évidente
    — celle qu'on tape à la main pour vérifier — soit la bonne.
    """
    return f"{mois}.json" if rang == 0 else f"{mois}.{rang + 1}.json"


def tranches_du_mois(mois, repertoire=ARCHIVE_DIR):
    """Les fichiers existants d'un mois, dans l'ordre."""
    noms = []
    rang = 0
    while True:
        chemin = os.path.join(repertoire, _nom_tranche(mois, rang))
        if not os.path.exists(chemin):
            return noms
        noms.append(chemin)
        rang += 1


def _lire_tranches(mois, repertoire=ARCHIVE_DIR):
    """Les articles d'un mois, ET les tranches qu'on n'a pas su lire.

    La distinction n'est pas cosmétique. Une tranche illisible veut dire
    « je ne sais pas ce qu'il y avait dedans », ce qui n'est pas la même
    chose que « il n'y avait rien » — et confondre les deux fait perdre des
    articles pour de bon, voir `archiver`.
    """
    items, illisibles = [], []
    for chemin in tranches_du_mois(mois, repertoire):
        try:
            with open(chemin, encoding="utf-8") as f:
                items.extend(json.load(f).get("items") or [])
        except (OSError, ValueError):
            illisibles.append(os.path.basename(chemin))
    return items, illisibles


def lire_mois(mois, repertoire=ARCHIVE_DIR):
    """Tous les articles archivés d'un mois, toutes tranches confondues.

    Au mieux : une tranche illisible est sautée plutôt que de faire échouer
    la lecture entière. C'est ce que veut un LECTEUR — l'app, l'audit —
    parce que la moitié d'un mois vaut mieux que rien. Ce n'est PAS ce que
    veut celui qui va réécrire : lui doit passer par
    `lire_mois_pour_reecriture`.
    """
    return _lire_tranches(mois, repertoire)[0]


def lire_mois_pour_reecriture(mois, repertoire=ARCHIVE_DIR):
    """Les articles d'un mois ET la liste des tranches illisibles.

    Ce que `lire_mois` refuse de dire, et que doit savoir quiconque va
    réécrire le mois : une tranche illisible n'est pas une tranche vide.
    Réécrire sans le savoir remplacerait le mois par un sous-ensemble —
    voir le garde-fou d'`archiver`, qui lit par ici pour cette raison.
    """
    return _lire_tranches(mois, repertoire)


def mois_archives(repertoire=ARCHIVE_DIR):
    """Les mois présents dans l'archive, du plus récent au plus ancien."""
    if not os.path.isdir(repertoire):
        return []
    return sorted({nom.split(".")[0] for nom in os.listdir(repertoire)
                   if nom.endswith(".json") and nom != "index.json"},
                  reverse=True)


def ecrire_mois(mois, items, repertoire=ARCHIVE_DIR, maintenant=None):
    """Réécrit TOUTES les tranches d'un mois à partir de `items`. Rend leur nombre d'articles.

    Sans égard pour ce qui s'y trouvait : l'appelant a déjà fusionné. Il
    lui revient donc d'avoir lu le mois par `lire_mois_pour_reecriture` et
    de s'être arrêté sur une tranche illisible.
    """
    ranges = sort_items(list(items))

    # Les tranches se remplissent du plus RÉCENT au plus ancien, dans
    # l'ordre du fil. La tranche nue est donc toujours celle qu'on veut
    # d'abord, et un mois qui grossit ajoute une tranche à la fin sans
    # redistribuer les précédentes.
    tranches = [ranges[d:d + ARCHIVE_MAX_PAR_FICHIER]
                for d in range(0, len(ranges), ARCHIVE_MAX_PAR_FICHIER)] or [[]]
    for rang, tranche in enumerate(tranches):
        write_feed({"mois": mois, "tranche": rang + 1,
                    "tranches": len(tranches),
                    "generated_at": _horodatage(maintenant),
                    "items": tranche},
                   os.path.join(repertoire, _nom_tranche(mois, rang)))

    # Un mois qui a rétréci (déduplication rétroactive) laisserait traîner
    # ses anciennes tranches, que l'index ne citerait plus mais que le site
    # servirait encore.
    rang = len(tranches)
    while True:
        reste = os.path.join(repertoire, _nom_tranche(mois, rang))
        if not os.path.exists(reste):
            break
        os.remove(reste)
        rang += 1

    return len(ranges)


def archiver(items, repertoire=ARCHIVE_DIR, maintenant=None, exclure=None):
    """Range `items` dans les fichiers de leur mois. Idempotent.

    Rend un dictionnaire {mois: nombre d'articles archivés}, limité aux mois
    RÉELLEMENT réécrits — un mois dont rien n'a changé n'est pas touché, et
    c'est ce qui garde les commits du robot légers.

    La fusion se fait par lien, l'article de `items` gagne : c'est la version
    la plus à jour, celle qui a pu gagner des sources supplémentaires ou une
    miniature depuis son archivage.

    `exclure(lien)`, s'il est donné, retire de l'archive les articles déjà
    rangés que le fil ne veut plus — l'archive n'a pas d'autre moyen
    d'oublier, puisqu'elle garde par construction ce qui sort du fil. Il ne
    s'applique qu'aux mois que `items` touche : ce sont les seuls qu'on
    relit, et un article à retirer qui était encore dans le fil y est
    forcément. Même garde-fou qu'ailleurs : un mois dont une tranche est
    illisible n'est jamais réécrit.
    """
    par_mois = {}
    for item in items:
        if not item.get("link"):
            continue
        par_mois.setdefault(mois_de(item), []).append(item)

    ecrits = {}
    for mois, neufs in par_mois.items():
        existants, illisibles = _lire_tranches(mois, repertoire)

        # LE GARDE-FOU DE L'ARCHIVE. Une tranche qu'on ne sait pas lire n'est
        # pas une tranche vide. Réécrire le mois à partir de ce qu'on a pu
        # lire remplacerait son contenu par un sous-ensemble, et l'archive
        # étant le dernier endroit où vivent les articles sortis de la
        # fenêtre, ils disparaîtraient pour de bon.
        #
        # Mesuré avant le correctif, sur un mois de 6000 articles en trois
        # tranches : une seule tranche tronquée, et le passage suivant
        # emportait 2500 articles définitivement, sans un mot. Exactement la
        # perte que l'archive existe pour empêcher.
        #
        # On ne touche donc pas au mois. Perdre la mise à jour d'un passage
        # est sans conséquence — le passage suivant la refera, tant que les
        # articles sont encore dans la fenêtre — alors que réécrire est
        # irréversible. L'audit, lui, le signalera comme grave.
        if illisibles:
            print(f"  [archive] {mois} NON réécrit : tranche(s) illisible(s) "
                  f"({', '.join(illisibles)}). Réécrire le mois à partir du "
                  f"reste effacerait ce qu'elles contenaient.")
            continue

        fusion = {i["link"]: i for i in existants if i.get("link")}
        if exclure:
            retires = [lien for lien in fusion if exclure(lien)]
            for lien in retires:
                del fusion[lien]
            neufs = [i for i in neufs if not exclure(i["link"])]
        else:
            retires = []
        avant = len(fusion)
        inchange = all(fusion.get(i["link"]) == i for i in neufs)
        if inchange and len(neufs) <= avant and not retires:
            # Rien de neuf et rien de modifié : ne pas réécrire, pour ne pas
            # produire un commit qui ne dit rien.
            continue
        fusion.update({i["link"]: i for i in neufs})
        ecrits[mois] = ecrire_mois(mois, fusion.values(), repertoire, maintenant)
    return ecrits


def dedoublonne_archives(repertoire=None, maintenant=None):
    """Fait respecter l'invariant : un lien n'est rangé que dans UN mois.

    Rend (articles retirés, [mois réécrits]).

    POURQUOI ÇA N'ALLAIT PAS DE SOI. `archiver` range chaque article dans
    le mois de SA DATE, et ne relit que les mois que la fenêtre touche. Tant
    qu'un article garde sa date, les deux coïncident. Mais un média qui
    republie un article sous la MÊME URL avec une date fraîche — c'est
    courant, et ça l'est de plus en plus à l'approche de la sortie — le fait
    changer de mois : la copie neuve est écrite dans le nouveau mois, et
    l'ancienne reste orpheline dans l'ancien, que plus rien ne relira jamais.

    Mesuré au 13/10/2026, avant ce correctif : 6 articles rangés dans deux
    mois à la fois, contre 3 quatre jours plus tôt. Tous le même motif —
    même URL, deux dates, parfois deux titres (« 7 Major GTA 6 Questions »
    devenu « 12 Biggest GTA 6 Questions »). L'index annonçait 4647 articles
    pour 4641 réellement distincts.

    QUI GAGNE : la copie la plus RÉCENTE. C'est la version mise à jour, et
    c'est déjà la règle de fusion d'`archiver` (« l'article du fil gagne »).
    À égalité de date, celle dont le mois correspond à sa propre date.

    CE QUE ÇA COÛTE, dit ici parce que ce n'est pas nul : un mois révolu
    pouvait jusqu'ici n'être écrit qu'une fois et mis en cache pour
    toujours. Il peut maintenant être réécrit, le jour où il perd un
    doublon. C'est rare (6 en un mois) et c'est le prix de l'invariant —
    sans lui, le compteur de l'archive dérive indéfiniment.

    Garde-fou habituel : un mois dont une tranche est illisible n'est ni lu
    ni réécrit, et ses articles ne participent pas à la comparaison. On ne
    retire jamais une copie en se fiant à un mois qu'on ne sait pas lire.
    """
    repertoire = repertoire or ARCHIVE_DIR

    par_mois = {}
    for mois in mois_archives(repertoire):
        items, illisibles = lire_mois_pour_reecriture(mois, repertoire)
        if illisibles:
            print(f"  [archive] {mois} ignoré par le dédoublonnage : "
                  f"tranche(s) illisible(s) ({', '.join(illisibles)})")
            continue
        par_mois[mois] = items

    vus = {}
    for mois, items in par_mois.items():
        for item in items:
            lien = item.get("link")
            if lien:
                vus.setdefault(lien, []).append((mois, item))

    # Un article dont le mois ne correspond pas à sa date est déjà rangé de
    # travers ; à égalité de date c'est lui qu'on sacrifie en premier.
    def rang(copie):
        mois, item = copie
        return (parse_date_key(item.get("date")), mois_de(item) == mois, mois)

    # On désigne un gagnant par lien, puis on RECONSTRUIT les mois concernés
    # à partir de ces gagnants. Filtrer par lien emporterait aussi le
    # gagnant quand les deux copies sont dans le même mois (deux tranches
    # d'un gros mois), ce qui transformerait un doublon en disparition.
    touches = set()
    gardes = {}
    for lien, copies in vus.items():
        gardes[lien] = max(copies, key=rang)
        if len(copies) > 1:
            touches.update(mois for mois, _ in copies)

    total, ecrits = 0, []
    for mois in sorted(touches):
        restants = [i for i in par_mois[mois]
                    if not i.get("link")
                    or (gardes[i["link"]][0] == mois
                        and gardes[i["link"]][1] is i)]
        retires = len(par_mois[mois]) - len(restants)
        if not retires:
            continue
        ecrire_mois(mois, restants, repertoire, maintenant)
        total += retires
        ecrits.append(mois)
    return total, ecrits


def elague_source_link_archives(repertoire=None, maintenant=None,
                                jours=JOURS_SOURCE_LINK_PUBLIE):
    """Même élagage, dans l'archive. Rend (articles allégés, mois réécrits).

    Indispensable, et pas seulement pour faire bonne mesure : `archiver` ne
    relit que les mois que la fenêtre touche. Les mois plus anciens ne sont
    jamais réécrits, donc ils garderaient leur `source_link` pour toujours —
    or c'est là qu'est la moitié du poids. Mesuré au 06/10/2026 : 593 Ko
    gzippés sur les 1116 de l'archive.

    Idempotente, et soumise au garde-fou habituel : un mois dont une tranche
    est illisible n'est pas touché.
    """
    repertoire = repertoire or ARCHIVE_DIR
    maintenant = maintenant or datetime.now(timezone.utc)
    total, ecrits = 0, []
    for mois in mois_archives(repertoire):
        items, illisibles = lire_mois_pour_reecriture(mois, repertoire)
        if illisibles:
            print(f"  [archive] {mois} NON allégé : tranche(s) illisible(s) "
                  f"({', '.join(illisibles)})")
            continue
        n = elague_source_link(items, maintenant, jours)
        if n:
            ecrire_mois(mois, items, repertoire, maintenant)
            total += n
            ecrits.append(mois)
    return total, ecrits


def ecrire_index_archives(repertoire=ARCHIVE_DIR, maintenant=None):
    """Écrit docs/archives/index.json : ce que l'app lit pour savoir quoi demander.

    L'index porte le POIDS de chaque fichier en plus de son nombre d'articles.
    Sans lui, l'app ne peut pas prévenir avant de lancer un téléchargement de
    plusieurs mégaoctets sur un forfait mobile — et c'est précisément le mois
    de la sortie qui sera le plus lourd.
    """
    if not os.path.isdir(repertoire):
        return {"mois": []}

    mois_vus = mois_archives(repertoire)
    entrees = []
    for mois in mois_vus:
        fichiers = []
        for chemin in tranches_du_mois(mois, repertoire):
            try:
                with open(chemin, encoding="utf-8") as f:
                    nb = len(json.load(f).get("items") or [])
            except (OSError, ValueError):
                continue
            fichiers.append({"fichier": os.path.basename(chemin),
                             "articles": nb,
                             "octets": os.path.getsize(chemin)})
        if fichiers:
            entrees.append({"mois": mois,
                            "articles": sum(f["articles"] for f in fichiers),
                            "octets": sum(f["octets"] for f in fichiers),
                            "fichiers": fichiers})

    index = {"generated_at": _horodatage(maintenant),
             "articles": sum(e["articles"] for e in entrees),
             "mois": entrees}
    write_feed(index, os.path.join(repertoire, "index.json"))
    return index


def _horodatage(maintenant=None):
    return (maintenant or datetime.now(timezone.utc)).isoformat()


# ---------------------------------------------------------------------------
# Hygiène des journaux
#
# Vit ici plutôt que dans discord_notify.py ou push_notify.py parce que les
# DEUX en ont besoin et qu'aucun des deux n'est importable par l'autre :
# feed_store est déjà le socle commun sans réseau ni dépendance.
# ---------------------------------------------------------------------------

def masquer_urls(texte, urls):
    """Retire d'un message d'erreur les URL qui sont elles-mêmes des secrets.

    Un webhook Discord et un endpoint de notification push ont ceci de
    commun : l'URL EST le pouvoir d'agir. Quiconque la possède peut publier
    sur le salon, ou notifier l'appareil. C'est pour ça qu'elles sont
    rangées dans des secrets GitHub et pas dans le dépôt.

    Or les bibliothèques réseau recopient l'URL appelée dans leurs messages
    d'erreur, et ces messages finissent dans les journaux d'exécution —
    publics puisque le dépôt l'est :

        HTTPSConnectionPool(host='discord.com', port=443):
        Max retries exceeded with url: /api/webhooks/123/cXXXXXXXX

    GitHub masque la valeur EXACTE d'un secret dans les journaux, pas un
    fragment extrait au milieu : l'URL seule, sortie du JSON ou de la
    variable qui l'entoure, passe au travers. Une simple panne réseau
    suffisait donc à la publier.

    On masque l'URL complète ET son chemin seul, parce que urllib3 n'affiche
    souvent que le chemin (l'hôte figure déjà dans le préfixe du message).
    L'hôte, lui, est conservé : il aide au diagnostic et n'identifie rien.

    Ne lève jamais : cette fonction tourne dans un gestionnaire d'exception,
    elle ne doit pas devenir elle-même la cause d'un plantage.
    """
    for url in urls or ():
        if not isinstance(url, str) or not url:
            continue
        texte = texte.replace(url, "<url masquée>")
        try:
            chemin = urlparse(url).path
        except Exception:
            continue
        # Un chemin d'un seul caractère ("/") remplacerait toutes les barres
        # obliques du message et le rendrait illisible pour rien.
        if len(chemin) > 1:
            texte = texte.replace(chemin, "/<chemin masqué>")
    return texte


# ---------------------------------------------------------------------------
# Libellé des notifications
# ---------------------------------------------------------------------------

def libelle_recap(new_items, promus=()):
    """Le texte du récapitulatif, écrit UNE seule fois.

    Discord et les notifications push doivent annoncer exactement la même
    chose. Deux formulations écrites séparément dérivent au premier
    ajustement — ce dépôt a déjà connu ça avec les listes de sources, où
    trois divergences silencieuses avaient fini par échapper à tout le
    monde. Ici l'identité est garantie par construction : un seul texte,
    deux appelants.

    Volontairement AUCUN titre d'article : un récapitulatif annonce
    combien, pas quoi. Le détail est dans l'app, à un tap de là.

    Deux tons possibles. Quand un sujet est couvert par au moins
    HOT_SOURCE_THRESHOLD rédactions, le libellé bascule en alerte : c'est
    la différence entre être notifié d'une rumeur et être prévenu d'un
    trailer, et c'est la seule information dont on dispose sans lire les
    articles.

    `promus` : les articles DÉJÀ connus qui viennent de franchir le seuil
    parce qu'une rédaction supplémentaire les a repris. Sans eux, une
    couverture qui s'étale sur deux heures resterait muette : chaque
    reprise est un doublon, donc « rien de neuf » à annoncer, alors que
    c'est précisément le moment où l'actu devient majeure.
    """
    lot = [i for i in (new_items or ()) if isinstance(i, dict)]
    return libelle_recap_depuis_comptes(
        len(lot),
        sum(1 for i in lot if i.get("official")),
        max(nb_sources_max(lot), nb_sources_max(promus)))


def libelle_recap_depuis_comptes(n, officiels, sommet):
    """Le même libellé, mais à partir de TROIS NOMBRES au lieu des articles.

    Nécessaire pour le récapitulatif du matin : les articles arrivés pendant
    la pause nocturne ont été publiés au fil de l'eau, donc à 5h ils ne sont
    plus « nouveaux » et la liste ne les contient plus. Seuls leurs comptes
    survivent, accumulés dans feed.json d'un passage à l'autre.

    C'est le MÊME texte, pas une seconde formulation : libelle_recap
    ci-dessus se contente désormais de compter puis d'appeler cette
    fonction. Deux libellés écrits séparément auraient dérivé au premier
    ajustement — ce dépôt a déjà connu ça.
    """
    compte = f"{n} nouv{'eaux' if n > 1 else 'el'} article{'s' if n > 1 else ''} GTA 6"
    if officiels:
        compte += f" (dont {officiels} officiel{'s' if officiels > 1 else ''} Rockstar)"

    if sommet >= HOT_SOURCE_THRESHOLD:
        alerte = f"🚨 Actu majeure — {sommet} sources sur le même sujet"
        # Un article promu sans aucune nouveauté : annoncer « 0 nouvel
        # article » à côté de l'alerte serait absurde.
        return f"{alerte} · {compte}" if n else alerte
    return f"🎮 {compte}"


# ---------------------------------------------------------------------------
# L'INSTANT DE LA SORTIE
# ---------------------------------------------------------------------------
# Les jalons du compte à rebours, le pied des messages Discord (« Sortie dans… »
# puis « Sorti il y a… ») et l'arrêt des jalons H-1 et J-1 se déduisent tous de
# cette constante : la DATE décide, jamais un interrupteur. Un réglage à basculer
# le soir du 19 est un réglage que personne ne bascule : ce soir-là Antoni jouera.
#
# Le silence du récapitulatif après la sortie (demandé le 20/10/2026) a existé
# pour les notifications push ; Antoni a demandé le 03/11/2026 de ne pas perdre
# les messages ordinaires de Discord, puis de retirer le push : la règle a disparu.
#
# 00:00 heure de Paris le 19 novembre 2026, soit 23:00 UTC la veille :
# Paris est à UTC+1 à cette date.
SORTIE_GTA6 = datetime(2026, 11, 18, 23, 0, 0, tzinfo=timezone.utc)


def recap_a_dire(n, officiels, sommet):
    """Le message a-t-il quelque chose à dire ? Oui dès qu'un article, une annonce
    officielle ou une actu majeure est entré, en tout temps : Antoni ne veut pas
    perdre les messages ordinaires, même après la sortie (03/11/2026).
    """
    return bool(n or officiels or sommet >= HOT_SOURCE_THRESHOLD)

# ---------------------------------------------------------------------------
# LES JALONS DU COMPTE À REBOURS (29/10/2026)
# ---------------------------------------------------------------------------
# Quelques messages rares, un par jalon, demandés par Antoni : J-14, J-7, J-3,
# J-1, H-12, H-1 et « GTA VI est sorti ». Chacun part UNE fois.
#
# Le calendrier se déduit de SORTIE_GTA6 et jamais d'une date recopiée : si la
# sortie bougeait, les jalons bougeraient avec elle, et un test relit la
# constante. Les jalons « J-N » tombent à 9 h, heure de Paris, du jour civil
# qui précède la sortie de N jours (même règle que l'agenda et l'app) ; les
# jalons « H-N » se comptent en heures avant la sortie.
#
# Le robot passe à :03 : un jalon part au PREMIER passage à ou après sa cible.
# Un jalon manqué de plus de 90 minutes ne part pas — un « H-1 » à 23 h 50 ne
# veut plus rien dire — sauf « sorti », qui part jusqu'à 24 h après. L'état
# (les jalons déjà annoncés) vit dans feed.json, comme attente_recap : c'est
# fetch_feeds qui décide, discord_notify qui annonce.
JALON_TOLERANCE_MIN = 90
JALON_SORTI_TOLERANCE_H = 24
JALON_HEURE_JOUR_PARIS = 9
JALONS_JOURS = (14, 7, 3, 1)
JALONS_HEURES = (12, 1)
JALON_PREMIER_DEPUIS_JOURS = 7
# 19/12/2026 (Antoni : « un message Discord à chaque jalon » de la frise) : deux messages APRÈS la sortie, J+100 et un an, à 9 h Paris du jour civil qui suit la
# sortie de N jours (même règle que J-N, de l'autre côté). J+1, J+7 et J+30 sont déjà passés quand le lot arrive : ils ne partiraient pas (plus de 90 min de
# retard), donc ils ne sont pas dans le calendrier. 365 jours civils comme la frise de l'app (JALONS_APRES dans docs/index.html).
JALONS_APRES_JOURS = (100, 365)


def calendrier_jalons():
    """Les jalons dans l'ordre du temps : id, libellé, cible (UTC), type."""
    jour_sortie = SORTIE_GTA6.astimezone(PARIS).date()
    jalons = []
    for n in JALONS_JOURS:
        jour = jour_sortie - timedelta(days=n)
        cible = datetime(jour.year, jour.month, jour.day, JALON_HEURE_JOUR_PARIS,
                         tzinfo=PARIS).astimezone(timezone.utc)
        jalons.append({"id": f"j{n}", "libelle": f"J-{n}", "cible": cible, "type": "jour"})
    for n in JALONS_HEURES:
        jalons.append({"id": f"h{n}", "libelle": f"H-{n}",
                       "cible": SORTIE_GTA6 - timedelta(hours=n), "type": "heure"})
    jalons.append({"id": "sorti", "libelle": "GTA VI est sorti", "cible": SORTIE_GTA6, "type": "sortie"})
    for n in JALONS_APRES_JOURS:
        jour = jour_sortie + timedelta(days=n)
        cible = datetime(jour.year, jour.month, jour.day, JALON_HEURE_JOUR_PARIS,
                         tzinfo=PARIS).astimezone(timezone.utc)
        jalons.append({"id": f"a{n}", "libelle": "1 an" if n == 365 else f"J+{n}", "cible": cible, "type": "apres"})
    return sorted(jalons, key=lambda j: j["cible"])


def jalons_envoyes_lus(stored):
    """Les identifiants de jalons déjà annoncés, assainis."""
    brut = (stored or {}).get("jalons_envoyes")
    connus = {j["id"] for j in calendrier_jalons()}
    if not isinstance(brut, list):
        return []
    return [x for x in dict.fromkeys(brut) if isinstance(x, str) and x in connus]


def jalons_dus(maintenant, deja_envoyes=()):
    """Les jalons à annoncer à ce passage : atteints, pas encore annoncés, pas trop vieux."""
    envoyes = set(deja_envoyes or ())
    dus = []
    for j in calendrier_jalons():
        if j["id"] in envoyes or maintenant < j["cible"]:
            continue
        # Passé la sortie, « H-1 » ou « J-1 » ne veulent plus rien dire : un
        # passage manqué la veille ne les rattrape pas après minuit.
        if maintenant >= SORTIE_GTA6 and j["type"] not in ("sortie", "apres"):
            continue
        retard = maintenant - j["cible"]
        limite = (timedelta(hours=JALON_SORTI_TOLERANCE_H) if j["type"] == "sortie"
                  else timedelta(minutes=JALON_TOLERANCE_MIN))
        if retard <= limite:
            dus.append(j)
    return dus


def porte_sorti(jalons):
    """Ce passage annonce « GTA VI est sorti » : discord_notify fait alors une pause après ce message, pour qu'il reste seul à l'écran.

    Antoni (18/11/2026) : « on envoie ce message en solo et quelques minutes après je reçois le message normal du robot ». Rien n'est reporté : tout part au même passage,
    seulement plus tard. (Une première version reportait tout au passage suivant, 01h01 : Antoni l'a refusée.)
    """
    return any(isinstance(j, dict) and j.get("type") == "sortie" for j in (jalons or ()))


def derniers_par_type(items, maintenant, heures=24):
    """Le dernier article de chaque type qui compte, au moment de la sortie (message « sorti » du 19/11/2026).

    Trois cartes aux couleurs des onglets de l'app : une annonce OFFICIELLE de Rockstar, l'actu MAJEURE la plus couverte, un article ROCKSTARMAG. Sur les dernières
    `heures` heures, pas sur « depuis le jalon précédent » : à l'heure pile de la sortie, la dernière heure peut très bien n'avoir aucune annonce officielle, et une carte
    vide serait pire qu'une carte d'hier. Un type sans article donne None (la carte n'est alors pas affichée). Forme : celle d'apercu_de.
    """
    depuis = maintenant - timedelta(hours=heures)
    dernier = {"officiel": None, "rockstarmag": None}
    for i in (items or ()):
        if not isinstance(i, dict):
            continue
        quand = parse_date_key(i.get("date") or "")
        if quand == DATE_FLOOR or not (depuis < quand <= maintenant):
            continue
        for cle, vrai in (("officiel", i.get("official")), ("rockstarmag", i.get("rockstarmag"))):
            if vrai and (dernier[cle] is None or quand > dernier[cle][0]):
                dernier[cle] = (quand, i)
    majeurs = resume_depuis(items, depuis, maintenant, nb_sujets=1)["sujets"]
    return {"officiel": apercu_de(dernier["officiel"][1]) if dernier["officiel"] else None,
            "majeur": majeurs[0] if majeurs else None,
            "rockstarmag": apercu_de(dernier["rockstarmag"][1]) if dernier["rockstarmag"] else None}


def jalon_precedent(jalon):
    """La cible du jalon d'avant, ou N jours avant pour le premier."""
    cal = calendrier_jalons()
    ids = [j["id"] for j in cal]
    i = ids.index(jalon["id"])
    if i == 0:
        return jalon["cible"] - timedelta(days=JALON_PREMIER_DEPUIS_JOURS), f"{JALON_PREMIER_DEPUIS_JOURS} jours"
    # « Depuis GTA VI est sorti » ne se lit pas : le premier jalon après la sortie compte depuis « la sortie ».
    return cal[i - 1]["cible"], ("la sortie" if cal[i - 1]["type"] == "sortie" else cal[i - 1]["libelle"])


def resume_depuis(items, depuis, maintenant, nb_sujets=3):
    """Ce qui s'est passé entre deux instants : articles, officiels, sujets les plus couverts."""
    articles, officiels, sujets = 0, 0, []
    for i in (items or ()):
        if not isinstance(i, dict):
            continue
        quand = parse_date_key(i.get("date") or "")
        if quand == DATE_FLOOR or not (depuis < quand <= maintenant):
            continue
        articles += 1
        if i.get("official"):
            officiels += 1
        sujets.append((1 + len(i.get("extraSources") or []), quand, i))
    sujets.sort(key=lambda t: (t[0], t[1]), reverse=True)
    top = [apercu_de(i) for flux, _, i in sujets[:nb_sujets] if flux >= 2]
    return {"articles": articles, "officiels": officiels, "sujets": top}


# Les couleurs de barre du compteur, celles de l'app (docs/index.html,
# palierCompteur et les variables --compte-*). Les seuils sont recopiés ici et
# un test les relit dans la page : ils ne peuvent pas dériver sans que le test
# casse.
# 17/11/2026 (Antoni : « tout en dégradé ») : les paliers suivent le logo, du bleu au rose. Avant : jaune fluo #F7FF00, orange #FF8A00, rose #FF2FA8
# (la palette « Chaude » du 28/10/2026, qu'Antoni a laissée pour le dégradé). Les deux teintes intermédiaires sont le mélange à 1/3 et 2/3 du bleu
# #4A8DFF et du rose #F87DB7, mesurées 5,15 et 5,64:1 contre le trait sombre du compteur en thème clair (le seuil est 4,5).
COULEUR_COMPTEUR_FINAL = 0xF87DB7     # moins de 24 h : le rose du logo
COULEUR_COMPTEUR_URGENT = 0xBE82CF    # moins de 7 jours : aux deux tiers du chemin
COULEUR_COMPTEUR_SOON = 0x8488E7      # moins de 30 jours : au tiers du chemin
COULEUR_COMPTEUR_NEUTRE = 0x3380FF    # sinon : le bleu de base de l'app (--accent, 17/11/2026 ; avant #5493FF)
COULEUR_COMPTEUR_APRES = 0xF87DB7     # à partir de la sortie : le rose du logo (html.apres-sortie ; avant #FF5CAE)
# L'image ronde du robot Discord : le VI sur fond sombre, avec une marge pour le recadrage en cercle (docs/avatar-discord.png, publiée par GitHub Pages).
AVATAR_DISCORD_URL = "https://antoniman31.github.io/gta6-backend/avatar-discord.png"
COMPTEUR_SEUIL_FINAL_H = 24
COMPTEUR_SEUIL_URGENT_J = 7
COMPTEUR_SEUIL_SOON_J = 30


def couleur_compteur(maintenant=None):
    """La couleur de barre du palier du compteur ; le rose du jour J à partir de la sortie."""
    maintenant = maintenant or datetime.now(timezone.utc)
    reste = SORTIE_GTA6 - maintenant
    if reste <= timedelta(0):
        return COULEUR_COMPTEUR_APRES
    if reste < timedelta(hours=COMPTEUR_SEUIL_FINAL_H):
        return COULEUR_COMPTEUR_FINAL
    if reste < timedelta(days=COMPTEUR_SEUIL_URGENT_J):
        return COULEUR_COMPTEUR_URGENT
    if reste < timedelta(days=COMPTEUR_SEUIL_SOON_J):
        return COULEUR_COMPTEUR_SOON
    return COULEUR_COMPTEUR_NEUTRE


# ---------------------------------------------------------------------------
# L'ALERTE DE REPORT, SUR LES SEULS ARTICLES OFFICIELS (29/10/2026)
# ---------------------------------------------------------------------------
# Un report de la sortie serait la nouvelle la plus importante. Mesuré le
# 29/10/2026 : sur 3 300 titres, 39 contiennent un mot de report ou de retard,
# presque tous des démentis (« Has GTA 6 been delayed again? No… ») ou d'autres
# jeux, et AUCUN n'est un article officiel. Un détecteur sur tout le fil serait
# donc un générateur de faux positifs ; limité aux articles officiels
# (Rockstar, Take-Two), le motif restreint ci-dessous ne retient aucun des 85
# officiels du fil — il ne se déclenchera que sur un vrai évènement.
#
# L'anglais « report(s) » est EXCLU exprès : il veut aussi dire « publie »
# (« Take-Two reports results »). Limite assumée : on ne lit que le titre et le
# résumé, pas le corps d'un communiqué.
MOTIF_REPORT = re.compile(
    r"\b(?:delay(?:ed|s)?|postpon\w*|push(?:ed)? back|new release date|"
    r"nouvelle date de sortie|report[ée]e?s? (?:de|à|a|au)\b|"
    r"report de (?:la )?(?:sortie|date)\b|repouss\w*)",
    re.IGNORECASE)


def est_alerte_report(item):
    """Un article OFFICIEL dont le titre ou le résumé parle d'un report."""
    if not isinstance(item, dict) or not item.get("official"):
        return False
    texte = f"{item.get('title') or ''} {item.get('description') or ''}"
    return bool(MOTIF_REPORT.search(texte))


def articles_report(items):
    return [i for i in (items or ()) if est_alerte_report(i)]


# ---------------------------------------------------------------------------
# LE RÉSUMÉ D'UN ARTICLE, NETTOYÉ — ET VIDÉ QUAND IL NE DIT RIEN
# ---------------------------------------------------------------------------
# Signalé par Antoni le 20/10/2026 : « ya des bugs dans les descriptions ».
# Deux défauts, mesurés sur les 4 235 articles du fil.
#
# 1. LES ENTITÉS HTML S'AFFICHAIENT TELLES QUELLES. La collecte retirait
#    les balises (`re.sub("<[^<]+?>", "")`) mais ne décodait rien : 3 700
#    articles sur 4 235 — 87,4 % — portaient un `&nbsp;`, un `&#8217;` ou
#    un `&rsquo;` en toutes lettres, et l'aperçu les affichait ainsi
#    (« …de GTA 6&nbsp;&nbsp;Dexerto.fr »). Le mode de secours, lui, était
#    propre depuis toujours : son stripHtml passe par innerHTML, qui décode.
#    Seul le chemin backend était atteint.
#
# 2. QUATRE RÉSUMÉS SUR CINQ N'ÉTAIENT QUE LE TITRE. Une requête Google
#    News ne fournit pas de résumé : elle renvoie le titre, et y colle le
#    nom du média derrière deux espaces insécables. Le bouton « aperçu »
#    promettait un extrait et rendait le titre qu'on venait de lire.
#    Mesuré : 3 626 articles sur 4 235, soit 85,6 %.
#
# CE QUI NE DIT RIEN EST VIDÉ, pas marqué. Le bouton d'aperçu ne s'affiche
# déjà que si `description` est non vide — le vider le fait donc
# disparaître tout seul, sans second drapeau à tenir d'aplomb. Choix
# d'Antoni : « le cacher quand il n'apprend rien ».
#
# LE SEUIL DES 25 CARACTÈRES est mesuré, pas choisi. Le reste, une fois le
# titre retiré du résumé, est le nom du média collé par Google News ; le
# plus long du fil entier fait exactement 25 caractères
# (« timesofindiaindiatimescom »). Et AUCUN des 609 résumés conservés ne
# commence par son titre, donc aucun vrai résumé n'est perdu par ce seuil.
RE_BALISE_RESUME = re.compile(r"<[^<]+?>")
# Les espaces insécables comptent : Google News sépare le titre du nom du
# média par deux U+00A0, qu'un \s+ ordinaire ne voit pas en Python.
RE_ESPACES_RESUME = re.compile(r"[\s\u00a0\u2007\u202f\u200b]+")
RE_MEDIA_RESUME = re.compile(
    r"\s+-\s+(?:[A-ZÀ-Þ0-9][^-]{0,39}|[a-z0-9.]+\.[a-z]{2,4}|https?://\S+)$")
RE_SQUELETTE = re.compile(r"[^0-9a-zà-ÿ]+")
RESTE_NOM_DE_MEDIA = 25
LONGUEUR_RESUME = 500


def _squelette(texte):
    """Le texte réduit à ses lettres et ses chiffres, en minuscules.

    Comparer deux textes bruts échouerait sur une apostrophe courbe d'un
    côté et droite de l'autre, ou sur un espace insécable : le titre et le
    résumé viennent du même flux mais pas toujours du même champ.
    """
    return RE_SQUELETTE.sub("", (texte or "").lower())


def nettoie_resume(description, titre="", limite=LONGUEUR_RESUME):
    """Balises retirées, entités décodées, espaces normalisés.

    Renvoie une chaîne VIDE quand le résumé ne fait que répéter le titre —
    voir le commentaire ci-dessus. Idempotente : repasser un résumé déjà
    nettoyé ne le change plus.
    """
    texte = RE_BALISE_RESUME.sub("", description or "")
    # Deux passes au plus : un flux qui a échappé son HTML deux fois donne
    # « &amp;nbsp; », que la première passe transforme en « &nbsp; ». La
    # borne évite de poursuivre indéfiniment sur un texte qui contiendrait
    # une esperluette littérale.
    for _ in range(2):
        decode = html.unescape(texte)
        if decode == texte:
            break
        texte = decode
    texte = RE_ESPACES_RESUME.sub(" ", texte).strip()[:limite]
    if not texte:
        return ""
    sq_resume = _squelette(texte)
    sq_titre = _squelette(RE_MEDIA_RESUME.sub("", titre or ""))
    if sq_titre and sq_resume.startswith(sq_titre) \
            and len(sq_resume) - len(sq_titre) <= RESTE_NOM_DE_MEDIA:
        return ""
    return texte


def normalize_stored_descriptions(items):
    """Repasse rétroactive des résumés déjà stockés.

    Même raison d'être que normalize_stored_dates : l'historique est
    rechargé tel quel à chaque exécution et ne repasse jamais par la
    collecte, donc les 3 700 résumés engrangés avec leurs entités les
    garderaient pour toujours. Choix d'Antoni : « au robot + rattrapage des
    anciens ».

    Idempotente. Renvoie (nettoyés, vidés).
    """
    nettoyes = vides = 0
    for item in items:
        avant = item.get("description") or ""
        if not avant:
            continue
        apres = nettoie_resume(avant, item.get("title") or "")
        if apres == avant:
            continue
        item["description"] = apres
        if apres:
            nettoyes += 1
        else:
            vides += 1
    return nettoyes, vides

def comptes_du_recap(new_items, promus, totaux=None):
    """Les trois nombres du récapitulatif : articles, officiels, sommet.

    Soit ils viennent des totaux reportés (récapitulatif du matin, où les
    articles ne sont plus « nouveaux » et ont disparu de la liste), soit
    ils se recomptent sur le lot. Exactement la source que
    libelle_recap_depuis_comptes et libelle_recap utilisent déjà chacun de
    leur côté ; les rassembler ici évite qu'une troisième décision — celle
    d'envoyer ou non — reparte d'un calcul à elle.
    """
    if totaux:
        return int(totaux[0]), int(totaux[1]), int(totaux[2])
    lot = list(new_items or ())
    return (len(lot),
            sum(1 for i in lot if isinstance(i, dict) and i.get("official")),
            max(nb_sources_max(lot), nb_sources_max(promus)))

def articles_officiels(new_items):
    """Les articles publiés par Rockstar ou Take-Two eux-mêmes.

    Le drapeau `official` est posé par la source dans FEEDS : le Newswire de
    Rockstar, sa chaîne YouTube, les relations investisseurs de Take-Two.
    Ce n'est pas une heuristique sur le contenu — c'est l'émetteur.
    """
    return [i for i in (new_items or ())
            if isinstance(i, dict) and i.get("official")]


# ---------------------------------------------------------------------------
# MESURER LE RETARD DES ANNONCES OFFICIELLES (29/10/2026)
# ---------------------------------------------------------------------------
# Le robot passe toutes les heures : une annonce peut donc arriver jusqu'à une
# heure après sa publication, plus le temps du passage. Ce délai n'a jamais
# été mesuré, et c'est lui qui déciderait d'un second déclencheur plus
# fréquent sur les seuls flux officiels. Une ligne de journal par annonce, en
# minutes, SANS titre ni lien : le journal d'un dépôt public est public.
#
# Ce que la date d'un article vaut, à lire avec le retard :
#   - une date de publication donnée par le flux n'a pas de microsecondes ;
#   - `date_ou_premiere_vue` (fetch_feeds) pose l'instant de collecte quand le
#     flux ne donne rien, et cet instant a des microsecondes. Un retard calculé
#     là vaudrait toujours zéro : on le range à part au lieu de le compter ;
#   - un article arrivé par Google News porte la date que l'agrégateur lui
#     donne, pas forcément celle de l'éditeur : retard calculé mais étiqueté.
RETARD_FUTUR_TOLERE_MIN = 5

try:
    from zoneinfo import ZoneInfo
    PARIS = ZoneInfo("Europe/Paris")
except Exception:  # pragma: no cover - zoneinfo absent : on retombe sur UTC
    PARIS = timezone.utc


def retard_annonce(item, maintenant=None):
    """Le retard d'une annonce, ou la raison pour laquelle on ne le calcule pas.

    Rend un dict : `categorie` vaut « direct », « agregateur », « sans-date »
    ou « date-future » ; `minutes`, `publication` et `envoi` (heures de Paris)
    n'existent que pour les deux premières.
    """
    maintenant = maintenant or datetime.now(timezone.utc)
    item = item if isinstance(item, dict) else {}
    publie = parse_date_key(item.get("date") or "")
    if publie == DATE_FLOOR or publie.microsecond:
        return {"categorie": "sans-date"}
    ecart = (maintenant - publie).total_seconds() / 60
    if ecart < -RETARD_FUTUR_TOLERE_MIN:
        return {"categorie": "date-future"}
    source = (item.get("source") or "").strip()
    paris_pub = publie.astimezone(PARIS)
    paris_env = maintenant.astimezone(PARIS)
    # Un retard de plus d'un jour ne se lit pas avec l'heure seule.
    jour = "" if paris_pub.date() == paris_env.date() else paris_pub.strftime("%d/%m ")
    return {
        "categorie": "agregateur" if source.startswith("Google News") else "direct",
        "minutes": max(0, int(ecart)),
        "publication": jour + paris_pub.strftime("%H:%M"),
        "envoi": paris_env.strftime("%H:%M"),
    }


def ligne_retard(item, maintenant=None):
    """La ligne de journal d'une annonce : des minutes et des heures, rien d'autre."""
    r = retard_annonce(item, maintenant)
    if r["categorie"] in ("direct", "agregateur"):
        via = " (via agrégateur)" if r["categorie"] == "agregateur" else ""
        return (f"  [officiel] retard{via} : {r['minutes']} min "
                f"(publication {r['publication']}, envoi {r['envoi']})")
    raison = ("sans date de publication du flux" if r["categorie"] == "sans-date"
              else "date de publication dans le futur")
    return f"  [officiel] retard non mesuré : {raison}"


def lignes_retard(items, maintenant=None):
    """Une ligne par annonce officielle du passage."""
    maintenant = maintenant or datetime.now(timezone.utc)
    return [ligne_retard(i, maintenant) for i in (items or ()) if isinstance(i, dict)]


# ---------------------------------------------------------------------------
# LE DÉTAIL D'UNE ANNONCE OFFICIELLE DANS LE MESSAGE (lot 4, 03/11/2026)
# ---------------------------------------------------------------------------
# Mesuré le 03/11/2026 sur les 86 officiels du fil : 23 produits de boutique
# (store.rockstargames.com/merchandise), 16 Newswire en anglais et 15 en
# français, 8 pages /VI, 7 boutique en français, 5 YouTube, 4 articles
# d'assistance, 3 vidéos du site, 2 + 1 pages de boutique, 1 communiqué
# Take-Two. Le TYPE se lit sur le domaine du LIEN, jamais sur le nom du flux :
# le dernier « Original Score by Justice » est arrivé par Google News (EN)
# alors que son lien est sur rockstargames.com.
TYPE_OFFICIEL_GENERIQUE = ("⭐", "Officiel", False)


def type_officiel(lien):
    """(marqueur, libellé, est_boutique) d'une annonce, d'après son lien."""
    try:
        u = urlparse((lien or "").strip())
    except Exception:
        return TYPE_OFFICIEL_GENERIQUE
    hote = (u.hostname or "").lower()
    chemin = u.path.lower()
    if hote == "store.rockstargames.com":
        return ("🛍", "Boutique", True)
    if hote == "support.rockstargames.com":
        return ("🛠", "Assistance", False)
    if hote == "ir.take2games.com":
        return ("📈", "Investisseurs Take-Two", False)
    if hote in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"):
        return ("🎬", "Vidéo", False)
    if hote in ("rockstargames.com", "www.rockstargames.com"):
        if "/newswire/" in chemin:
            return ("📰", "Newswire", False)
        # Les pages /videos/ du site sont des vidéos : 3 sur 86, mesuré.
        if chemin.startswith("/videos/") or chemin.startswith("/fr/videos/"):
            return ("🎬", "Vidéo", False)
    return TYPE_OFFICIEL_GENERIQUE


_ID_NEWSWIRE = re.compile(r"/newswire/article/([^/?#]+)")


def id_newswire(lien):
    """L'identifiant d'un article du Newswire, ou None.

    Le même article existe en anglais et en français sous le MÊME identifiant :
    mesuré le 29/10/2026, 10 des 14 identifiants distincts existaient dans les
    deux langues.
    """
    try:
        chemin = urlparse((lien or "").strip()).path
    except Exception:
        return None
    m = _ID_NEWSWIRE.search(chemin)
    return m.group(1) if m else None


def _lien_francais(lien):
    try:
        return "/fr/" in urlparse((lien or "").strip()).path.lower() + "/"
    except Exception:
        return False


def officiels_du_message(items, maintenant=None):
    """Les annonces d'un passage, prêtes à être citées : fusionnées, ordonnées.

    - Deux articles du même passage au MÊME identifiant du Newswire n'occupent
      qu'une ligne, au titre français, avec le lien de l'autre langue en plus.
      Les articles sans identifiant ne fusionnent jamais.
    - Les annonces d'abord, la boutique ensuite, chacune par date décroissante :
      le 08/10, 28 produits de boutique sur 32 officiels auraient sinon caché
      les 4 vraies annonces. La boutique garde la catégorie « officiel ».
    - `instant` n'existe que si la date est une vraie date de publication
      (retard_annonce écarte la date « première vue » et le futur).
    """
    maintenant = maintenant or datetime.now(timezone.utc)
    groupes, ordre = {}, []
    for i, it in enumerate(x for x in (items or ()) if isinstance(x, dict)):
        lien = (it.get("link") or "").strip()
        cle = id_newswire(lien) or f"#{i}"
        if cle not in groupes:
            groupes[cle] = []
            ordre.append(cle)
        groupes[cle].append(it)

    sortie = []
    for cle in ordre:
        membres = groupes[cle]
        # Le titre français d'abord quand les deux langues sont là.
        membres = sorted(membres, key=lambda m: 0 if _lien_francais(m.get("link")) else 1)
        principal = membres[0]
        lien = (principal.get("link") or "").strip()
        autre = next((m for m in membres[1:]
                      if (m.get("link") or "").strip() and _lien_francais(m.get("link")) != _lien_francais(lien)), None)
        marqueur, libelle, boutique = type_officiel(lien)
        instants = []
        for m in membres:
            r = retard_annonce(m, maintenant)
            if r["categorie"] in ("direct", "agregateur"):
                instants.append((parse_date_key(m.get("date") or ""), r["publication"]))
        instant, heure = min(instants, key=lambda x: x[0]) if instants else (None, "")
        sortie.append({
            "title": (principal.get("title") or "").strip(),
            "link": lien,
            "source": (principal.get("source") or "").strip(),
            "marqueur": marqueur, "libelle": libelle, "boutique": boutique,
            "autre_lien": (autre.get("link") or "").strip() if autre else "",
            "autre_langue": ("EN" if _lien_francais(lien) else "FR") if autre else "",
            "instant": instant, "heure": heure,
        })
    sortie.sort(key=lambda a: a["instant"] or DATE_FLOOR, reverse=True)
    sortie.sort(key=lambda a: 1 if a["boutique"] else 0)
    return sortie


# ---------------------------------------------------------------------------
# LA SECTION ROCKSTARMAG DU MESSAGE (lot 5, 03/11/2026)
# ---------------------------------------------------------------------------
# Mesuré le 29/10/2026 : 130 articles RockstarMag sur 3 300 (3,9 %), sur 54
# jours, médiane de 2 par jour, au plus 14. 57 sont des vidéos YouTube (44 %).
# 100 sur 130 ont un résumé, mais 3 des 4 articles du 29/10, arrivés par Google
# News, n'en ont pas : l'extrait ne sera pas toujours là.
#
# LE REPÈRE N'EST PAS LA DATE DE PUBLICATION. Un article publié à 11 h et
# trouvé à 13 h serait perdu si l'on ne gardait que « ce qui est paru depuis le
# dernier message ». On garde donc les liens DÉJÀ ENVOYÉS (rockstarmag_envoyes
# dans feed.json, les 50 derniers) et l'on annonce tout article RockstarMag des
# 48 dernières heures dont le lien n'y figure pas. Conséquences voulues : une
# relance à la main ne renvoie rien ; un article de la nuit sort à 5 h ; un
# article qui arrive deux fois est comparé après canonical_link.
ROCKSTARMAG_FENETRE_H = 48
ROCKSTARMAG_ENVOYES_MAX = 50
ROCKSTARMAG_EXTRAIT_MAX = 160
COULEUR_ROCKSTARMAG = 0x8488E7    # le violet de RockstarMag dans l'app (--violet-rm, 17/11/2026 ; avant : le bleu du logo 0x3380FF, et avant 0x58B9FF)


def rockstarmag_envoyes_lus(stored):
    """Les liens RockstarMag déjà annoncés lus dans feed.json, ou None si la clé manque.

    None et non [] : un feed.json d'avant ce lot n'a pas la clé, et le robot
    doit alors AMORCER la liste avec l'existant au lieu d'annoncer d'un coup
    deux jours d'articles.
    """
    brut = (stored or {}).get("rockstarmag_envoyes") if isinstance(stored, dict) else None
    if not isinstance(brut, list):
        return None
    return [x for x in dict.fromkeys(brut) if isinstance(x, str) and x]


def est_rockstarmag(item):
    return isinstance(item, dict) and bool(item.get("rockstarmag"))


def articles_rockstarmag(items, deja, maintenant=None):
    """Les articles RockstarMag à annoncer : récents (48 h), jamais envoyés, le plus récent d'abord."""
    maintenant = maintenant or datetime.now(timezone.utc)
    limite = maintenant - timedelta(hours=ROCKSTARMAG_FENETRE_H)
    envoyes = {canonical_link(x) for x in (deja or ())}
    vus, sortie = set(), []
    for it in items or ():
        if not est_rockstarmag(it):
            continue
        lien = canonical_link((it.get("link") or "").strip())
        if not lien or lien in envoyes or lien in vus or not (it.get("title") or "").strip():
            continue
        quand = parse_date_key(it.get("date") or "")
        if quand < limite or quand > maintenant + timedelta(minutes=RETARD_FUTUR_TOLERE_MIN):
            continue
        vus.add(lien)
        sortie.append(it)
    sortie.sort(key=lambda a: parse_date_key(a.get("date") or ""), reverse=True)
    return sortie


def apercu_rockstarmag(item):
    """Ce que Discord a besoin de savoir d'un article RockstarMag : rien de plus."""
    return {"title": (item.get("title") or "").strip(), "link": (item.get("link") or "").strip(),
            "description": (item.get("description") or "")[:LONGUEUR_RESUME],
            "date": item.get("date") or ""}


def prepare_rockstarmag(stored, items, a_notifier, silence, maintenant=None):
    """(à annoncer, liens à retenir dans feed.json).

    Premier passage après ce lot (clé absente) : on retient tout l'existant SAUF
    ce que CE passage vient de trouver, pour ne pas annoncer deux jours d'un coup
    et ne pas perdre pour autant l'article du jour. La nuit, rien n'est annoncé
    ni retenu : à 5 h la section réunit ce qui s'est accumulé.
    """
    maintenant = maintenant or datetime.now(timezone.utc)
    deja = rockstarmag_envoyes_lus(stored)
    mag = [i for i in (items or ()) if est_rockstarmag(i)]
    if deja is None:
        neufs = {canonical_link((i.get("link") or "").strip()) for i in (a_notifier or ())}
        mag_tries = sorted(mag, key=lambda a: parse_date_key(a.get("date") or ""))
        deja = [(i.get("link") or "").strip() for i in mag_tries
                if canonical_link((i.get("link") or "").strip()) not in neufs
                and (i.get("link") or "").strip()]
    if silence:
        return [], deja[-ROCKSTARMAG_ENVOYES_MAX:]
    a_annoncer = articles_rockstarmag(mag, deja, maintenant)
    retenus = (deja + [(i.get("link") or "").strip() for i in reversed(a_annoncer)])[-ROCKSTARMAG_ENVOYES_MAX:]
    return [apercu_rockstarmag(i) for i in a_annoncer], retenus


def marqueur_rockstarmag(lien):
    """🎬 pour une vidéo YouTube, 📰 pour le reste (le site)."""
    try:
        hote = (urlparse((lien or "").strip()).hostname or "").lower()
    except Exception:
        return "📰"
    return "🎬" if hote in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be") else "📰"


# ---------------------------------------------------------------------------
# LE JOUR DE PARIS, ET LE BILAN DU SOIR (lots 7 et 8, 03/11/2026)
# ---------------------------------------------------------------------------
# Les statistiques d'une journée servent à deux messages : le tableau du jour
# (modifié à chaque passage) et le bilan de 22 h. Elles vivent donc ici, une fois.
#
# UN JOUR EST UN JOUR DE PARIS, de minuit à minuit : 25 h le 25/10/2026 (retour à
# l'heure d'hiver), 23 h le 29/03/2026. Un article daté de plus de cinq minutes
# dans le futur n'est pas compté (RETARD_FUTUR_TOLERE_MIN).
BILAN_HEURE_PARIS = 22
BILAN_TOP_MEDIAS = 5
BILAN_TOP_SUJETS = 3


def jour_paris(maintenant):
    return maintenant.astimezone(PARIS).date()


def bornes_du_jour(maintenant):
    """Minuit à minuit, heure de Paris, en UTC."""
    jour = jour_paris(maintenant)
    debut = datetime(jour.year, jour.month, jour.day, tzinfo=PARIS)
    lendemain = jour + timedelta(days=1)
    fin = datetime(lendemain.year, lendemain.month, lendemain.day, tzinfo=PARIS)
    return debut.astimezone(timezone.utc), fin.astimezone(timezone.utc)


def debut_de_semaine(maintenant):
    """Lundi 00:00, heure de Paris, en UTC : la semaine du bilan du dimanche."""
    jour = jour_paris(maintenant)
    lundi = jour - timedelta(days=jour.weekday())
    return datetime(lundi.year, lundi.month, lundi.day, tzinfo=PARIS).astimezone(timezone.utc)


def articles_entre(items, debut, fin, maintenant):
    """[(date, article)] des articles dont la vraie date tombe dans [debut, fin)."""
    plafond = maintenant + timedelta(minutes=RETARD_FUTUR_TOLERE_MIN)
    sortie = []
    for it in items or ():
        if not isinstance(it, dict):
            continue
        quand = parse_date_key(it.get("date") or "")
        if quand == DATE_FLOOR or not (debut <= quand < fin) or quand > plafond:
            continue
        sortie.append((quand, it))
    return sortie


def stats_du_jour(items, maintenant):
    """Le total du jour, les langues, les médias distincts, les officiels, le dernier article."""
    debut, fin = bornes_du_jour(maintenant)
    total = fr = en = officiels = 0
    medias, dernier = set(), None
    for quand, it in articles_entre(items, debut, fin, maintenant):
        total += 1
        fr += it.get("lang") == "fr"
        en += it.get("lang") == "en"
        officiels += bool(it.get("official"))
        site = site_du_lien(it.get("link") or "")
        if site:
            medias.add(site)
        if dernier is None or quand > dernier[0]:
            dernier = (quand, it)
    return {"jour": jour_paris(maintenant).isoformat(), "jj_mm": jour_paris(maintenant).strftime("%d/%m"),
            "total": total, "fr": fr, "en": en, "medias": len(medias), "officiels": officiels,
            "dernier": dernier}


def media_du_titre(item):
    """Le média d'un article : celui du TITRE, pas le nom du flux.

    « Google News (EN) — 124 » n'apprend rien : ce flux porte des centaines de
    rédactions. Le titre dit « … - IGN France » ; à défaut, le nom du flux s'il
    n'est pas un agrégateur, sinon le site du lien.
    """
    _, media = separe_titre_et_media(item.get("title"), "")
    if media:
        # Un titre qui finit par une ADRESSE (« … - https://tech-insider.org/ »,
        # vu le 01/11/2026) : le média est son site, pas l'adresse entière.
        if "://" in media:
            return site_du_lien(media) or media
        return media
    source = (item.get("source") or "").strip()
    if source and not source.startswith("Google News"):
        return source
    return site_du_lien(item.get("link") or "")


def medias_les_plus_actifs(lignes, nombre=BILAN_TOP_MEDIAS):
    """[(média, nombre d'articles)] des médias les plus actifs, sur le média du TITRE."""
    compte, nom = {}, {}
    for _, it in lignes:
        media = media_du_titre(it)
        if not media:
            continue
        cle = media.casefold()
        compte[cle] = compte.get(cle, 0) + 1
        nom.setdefault(cle, media)
    classes = sorted(compte, key=lambda c: (-compte[c], nom[c].casefold()))
    return [(nom[c], compte[c]) for c in classes[:nombre]]


def sujets_les_plus_couverts(lignes, nombre=BILAN_TOP_SUJETS):
    """Les articles repris par le plus de rédactions (deux au moins), le plus couvert d'abord."""
    candidats = []
    for quand, it in lignes:
        extra = it.get("extraSources")
        sources = 1 + len(extra) if isinstance(extra, list) else 1
        if sources >= 2:
            candidats.append((sources, quand, it))
    candidats.sort(key=lambda c: (-c[0], -c[1].timestamp()))
    return [{"title": it.get("title") or "", "link": (it.get("link") or "").strip(),
             "source": it.get("source") or "", "sources": sources}
            for sources, _, it in candidats[:nombre]]


def bilan_du_soir(items, maintenant):
    """Le bilan d'une journée de Paris ; le dimanche, il porte aussi la semaine."""
    debut, fin = bornes_du_jour(maintenant)
    jour = articles_entre(items, debut, fin, maintenant)
    st = stats_du_jour(items, maintenant)
    bilan = {"jour": st["jour"], "jj_mm": st["jj_mm"], "total": st["total"], "fr": st["fr"], "en": st["en"],
             "medias": st["medias"], "officiels": st["officiels"],
             "top_medias": medias_les_plus_actifs(jour), "sujets": sujets_les_plus_couverts(jour),
             "semaine": None}
    if maintenant.astimezone(PARIS).weekday() == 6:
        semaine = articles_entre(items, debut_de_semaine(maintenant), fin, maintenant)
        bilan["semaine"] = {"total": len(semaine),
                            "officiels": sum(1 for _, it in semaine if it.get("official")),
                            "sujets": sujets_les_plus_couverts(semaine)}
    return bilan


def bilan_envoye_lu(stored):
    """Le jour (AAAA-MM-JJ) du dernier bilan annoncé, ou "" si la clé manque ou est abîmée."""
    v = (stored or {}).get("bilan_envoye_le") if isinstance(stored, dict) else None
    return v if isinstance(v, str) and re.match(r"^\d{4}-\d{2}-\d{2}$", v) else ""


def prepare_bilan(stored, items, maintenant):
    """(bilan à annoncer ou None, valeur de `bilan_envoye_le` à retenir).

    Au PREMIER passage dont l'heure de Paris est 22 h ou plus, un seul bilan par
    jour civil : la date retenue interdit un second envoi, même relancé à la main.
    Décidé ICI, avant la publication, comme les jalons : un bilan est retenu même
    si Discord est en panne, car un bilan du soir annoncé le lendemain ne vaut rien.
    """
    deja = bilan_envoye_lu(stored)
    jour = jour_paris(maintenant).isoformat()
    if maintenant.astimezone(PARIS).hour < BILAN_HEURE_PARIS or deja == jour:
        return None, deja
    return bilan_du_soir(items, maintenant), jour


# ---------------------------------------------------------------------------
# COMBIEN DE SITES DERRIÈRE LES « SOURCES » D'UNE ACTU MAJEURE (29/10/2026)
# ---------------------------------------------------------------------------
# HOT_SOURCE_THRESHOLD compte des FLUX, pas des médias. Mesuré le 29/10/2026 sur
# les 93 articles à trois flux ou plus du fil : en comptant les noms de flux
# hors « Google News », seuls 3 en avaient trois ; en comptant aussi le
# suffixe du titre, 9 sur 93. Les deux mesures sous-estiment : un flux Google
# News porte l'article d'un vrai média, et le robot décode son lien jusqu'à
# l'adresse de l'éditeur (57 liens principaux sur 57). Le DOMAINE du lien est
# donc le meilleur repère disponible, avec ses défauts : deux éditions
# régionales du même média (sea.ign.com, pk.ign.com) sont ramenées à un seul
# site, mais un site qui n'est pas une rédaction (une page de jeu, un
# annonceur) compte quand même.
#
# Cette mesure ne décide rien : elle écrit une ligne de journal par actu
# majeure, pour qu'Antoni tranche le seuil sur des chiffres.
_SOUS_DOMAINES_PAYS = {"co", "com", "org", "net", "gov", "ac"}


def site_du_lien(url):
    """Le site d'un lien : le domaine « enregistrable », sans « www. » ni région.

    « sea.ign.com » et « www.ign.com » donnent « ign.com » ; « bbc.co.uk »
    reste « bbc.co.uk ». Une adresse d'agrégateur (news.google.com) ou illisible
    donne None : elle ne dit rien du média.
    """
    try:
        hote = (urlparse((url or "").strip()).hostname or "").lower()
    except ValueError:
        return None
    if not hote or hote == "news.google.com" or hote.endswith(".news.google.com"):
        return None
    morceaux = hote.split(".")
    if len(morceaux) <= 2:
        return hote
    if len(morceaux[-1]) == 2 and morceaux[-2] in _SOUS_DOMAINES_PAYS:
        return ".".join(morceaux[-3:])
    return ".".join(morceaux[-2:])


def mesure_actu_majeure(item):
    """Les flux d'une actu majeure, et ce qu'on sait des sites derrière.

    `flux` : le nombre de flux (celui que compare HOT_SOURCE_THRESHOLD).
    `sites` : les sites distincts des liens (principal et supplémentaires).
    `non_decodes` : les liens restés sur l'agrégateur, dont le site est
    inconnu. Le nombre de sites réels est entre `sites` et `sites + non_decodes`.
    """
    item = item if isinstance(item, dict) else {}
    extras = [e for e in (item.get("extraSources") or []) if isinstance(e, dict)]
    liens = [item.get("link")] + [e.get("link") for e in extras]
    sites, inconnus = set(), 0
    for lien in liens:
        site = site_du_lien(lien)
        if site:
            sites.add(site)
        else:
            inconnus += 1
    return {"flux": 1 + len(extras), "sites": len(sites), "non_decodes": inconnus}


def lignes_mesure_majeure(items):
    """Une ligne par actu majeure du passage, sans titre ni lien."""
    sorties = []
    for i in (items or ()):
        if not isinstance(i, dict) or 1 + len(i.get("extraSources") or []) < HOT_SOURCE_THRESHOLD:
            continue
        m = mesure_actu_majeure(i)
        sorties.append(f"  [majeur] {m['flux']} flux : {m['sites']} site(s) distinct(s), "
                       f"{m['non_decodes']} lien(s) non décodé(s)")
    return sorties


# ---------------------------------------------------------------------------
# Aperçus : les quelques articles qu'un récapitulatif peut CITER
# ---------------------------------------------------------------------------
# Antoni, le 22/09/2026 : « faut aussi que tu détailles les notif discord avec
# des liens pour les 5 derniers article ». Le récapitulatif Discord annonçait
# un nombre et rien d'autre ; il annonce désormais un nombre ET montre les
# cinq derniers, cliquables.
#
# Le titre du récapitulatif, lui, ne bouge pas : c'est le texte partagé mot
# pour mot avec les notifications push (voir libelle_recap). Seul le corps du
# message Discord s'enrichit — un téléphone ne sait pas afficher cinq liens
# cliquables dans une notification, forcer la symétrie ici ne donnerait rien
# de lisible.

APERCU_RECAP_MAX = 5

# Bornes de ce qui est reconnu comme un nom de MÉDIA en fin de titre.
#
# Les titres venus de Google News finissent par « - IGN », « - Frandroid »,
# « - ixbt.games ». Affichés tels quels à côté du nom de la source, ils
# donnaient des lignes comme « … - GamesRadar+ — Google News (EN) ».
#
# Mesuré sur les 1 811 articles du fil le 22/09/2026 : 1 437 titres
# contiennent « - », et 1 411 de ces queues sont bien un média ou un domaine.
# Les 26 autres sont de vrais morceaux de titre (« and it's finally time to
# book that holiday to New Zealand », « VGC: "There's a bit of noise…" ») —
# toutes trop longues, trop bavardes ou ponctuées, donc écartées par les
# trois bornes ci-dessous. Le doute profite toujours au titre : quand la
# queue ne ressemble pas franchement à un média, on ne coupe rien.
MEDIA_MAX_CARACTERES = 32
MEDIA_MAX_MOTS = 4
MEDIA_PONCTUATION_INTERDITE = '.?!,;:)"»\u2019'


def separe_titre_et_media(titre, source=""):
    """Sépare « Un titre - IGN » en ("Un titre", "IGN").

    Rend (titre inchangé, `source`) dès qu'il y a le moindre doute : mieux
    vaut une ligne un peu redondante qu'un titre amputé de sa fin.
    """
    titre = (titre or "").strip()
    defaut = (source or "").strip()
    if " - " not in titre:
        return titre, defaut
    debut, queue = titre.rsplit(" - ", 1)
    debut, queue = debut.strip(), queue.strip()
    # Un titre réduit à rien n'est pas un titre : « - IGN » seul ne doit pas
    # produire une ligne vide et cliquable.
    if not debut or not queue:
        return titre, defaut
    if len(queue) > MEDIA_MAX_CARACTERES:
        return titre, defaut
    if len(queue.split()) > MEDIA_MAX_MOTS:
        return titre, defaut
    if queue[-1] in MEDIA_PONCTUATION_INTERDITE:
        return titre, defaut
    return debut, queue


def apercu_de(item):
    """La forme MINIMALE d'un article, telle qu'une notification la cite.

    Six champs et pas un de plus. Cette forme est stockée telle quelle dans
    feed.json pendant la pause nocturne (voir attente_recap), et tout champ
    en trop s'y paierait à chaque passage.

    Volontairement NON nettoyée : le titre est gardé brut, la séparation du
    média se fait au moment de l'affichage. Un aperçu écrit à 2h du matin par
    une version du robot ne doit pas figer la mise en forme que la version de
    5h appliquera.
    """
    item = item if isinstance(item, dict) else {}
    return {
        "title": (item.get("title") or "").strip(),
        "link": (item.get("link") or "").strip(),
        "source": (item.get("source") or "").strip(),
        "official": bool(item.get("official")),
        # Un ARTICLE porte extraSources ; un aperçu déjà réduit, relu depuis
        # feed.json après la pause nocturne, porte le compte déjà fait et plus
        # aucune extraSources. Ne lire que le premier faisait retomber tout
        # aperçu stocké à « 1 source » — donc perdre le 🔥 de l'actu majeure
        # entre 2h et 5h, exactement sur le récapitulatif qui en a besoin.
        "sources": (1 + len(item["extraSources"])
                    if isinstance(item.get("extraSources"), list)
                    else _compte_sources(item.get("sources"))),
        "date": item.get("date") or "",
    }


def _compte_sources(valeur):
    """Un nombre de rédactions relu, ou 1 pour tout ce qui n'en est pas un."""
    if isinstance(valeur, int) and not isinstance(valeur, bool) and valeur >= 1:
        return valeur
    return 1


def categorie_apercu(apercu):
    """La section d'un article dans le message : officiel, majeur ou autre.

    Un article officiel n'est jamais « majeur » : il a déjà sa section, et un
    article n'est donné qu'une fois.
    """
    if apercu.get("official"):
        return "officiel"
    if _compte_sources(apercu.get("sources")) >= HOT_SOURCE_THRESHOLD:
        return "majeur"
    return "autre"


def apercus_recap(items, maximum=APERCU_RECAP_MAX):
    """Les articles à citer dans le message, au plus `maximum` PAR SECTION.

    Depuis le 29/10/2026 le message Discord a des sections (officiel, actu
    majeure, autres) de cinq liens chacune : le plafond de cinq vaut donc par
    section et non plus pour l'ensemble. Un plafond global aurait fait
    disparaître l'actu majeure derrière cinq articles plus récents.

    Ordre rendu : les officiels, puis les majeurs, puis les autres ; dans
    chaque section, les plus RÉCENTS d'abord (la lecture littérale de « les 5
    derniers », demandée par Antoni le 22/09/2026).

    Accepte aussi bien des articles complets que des aperçus déjà réduits :
    c'est ce qui permet d'empiler l'arriéré de la nuit passage après passage
    sans jamais garder plus de `maximum` entrées par section.
    """
    lot = [apercu_de(i) for i in (items or ())
           if isinstance(i, dict) and (i.get("title") or "").strip()
           and (i.get("link") or "").strip()]
    # Un même article peut arriver deux fois : une fois par l'arriéré déjà
    # stocké, une fois par le passage en cours qui le redétecte.
    vus, uniques = set(), []
    for a in lot:
        if a["link"] in vus:
            continue
        vus.add(a["link"])
        uniques.append(a)
    uniques.sort(key=lambda a: parse_date_key(a.get("date")), reverse=True)
    rendu = []
    for nom in ("officiel", "majeur", "autre"):
        rendu += [a for a in uniques if categorie_apercu(a) == nom][:maximum]
    return rendu


def compte_majeurs(items):
    """Combien d'articles NON officiels reposent sur assez de rédactions.

    Dédupliqué sur le lien : un article promu qui est aussi dans le lot du
    passage ne compte qu'une fois.
    """
    vus = set()
    for i in items or ():
        if not isinstance(i, dict) or i.get("official"):
            continue
        lien = (i.get("link") or "").strip()
        if lien and lien not in vus and categorie_apercu(apercu_de(i)) == "majeur":
            vus.add(lien)
    return len(vus)


def apercus_assainis(brut, maximum=APERCU_RECAP_MAX):
    """Relit une liste d'aperçus venue de feed.json, en se méfiant de tout.

    Même esprit qu'attente_lue pour les compteurs : un fichier écrit par une
    version antérieure n'a pas le champ, et une entrée aberrante ne doit pas
    faire publier un lien vide ou un titre à rallonge. Tout ce qui n'est pas
    exploitable disparaît silencieusement — une notification dégradée vaut
    mieux qu'une notification absente.
    """
    if not isinstance(brut, list):
        return []
    return apercus_recap([a for a in brut if isinstance(a, dict)], maximum)


def libelle_officiels(n):
    """Le titre du message quand il ne porte que des annonces officielles.

    La pause nocturne n'en laisse passer que de telles annonces : le titre
    dit combien, comme le récapitulatif, et c'est le même texte que le push
    reprendra.
    """
    return f"⭐ {n} annonce{'s' if n > 1 else ''} officielle{'s' if n > 1 else ''} Rockstar"


def lire_majeurs_recap(variable="RECAP_TOTALS_FILE"):
    """Le nombre d'articles « actu majeure » du récapitulatif, ou None.

    Lecture à part de lire_totaux_recap, pour la raison qui a déjà fait
    sortir les aperçus de son tuple : la notification push lit ce tuple, et
    l'élargir l'aurait cassée pour un besoin qui ne concerne que Discord.
    None (fichier absent, ancienne version du robot) laisse l'appelant recompter.
    """
    chemin = os.environ.get(variable, "")
    if not chemin:
        return None
    try:
        with open(chemin, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    v = data.get("majeurs") if isinstance(data, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def nb_sources_max(new_items):
    """Nombre de rédactions couvrant le sujet le plus repris du lot.

    1 (la source principale) + les sources supplémentaires enregistrées à la
    déduplication. Renvoie 0 sur un lot vide.
    """
    return max((1 + len(i.get("extraSources") or [])
                for i in (new_items or ()) if isinstance(i, dict)), default=0)

