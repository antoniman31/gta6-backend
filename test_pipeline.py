"""
Tests du pipeline de données — aucune dépendance, aucun réseau.

    python test_pipeline.py

Couvre les règles dont une régression corromprait l'historique en silence :
l'interprétation des dates, l'ordre de tri, le plafonnement, et surtout la
fusion après conflit de push (c'est elle qui décide si des articles sont
perdus quand deux exécutions se chevauchent).

Volontairement écrit sans pytest : le workflow n'installe que les
dépendances de production, et ces tests doivent pouvoir tourner partout.
"""

import collections
import json
import os
import re
import sys
import tempfile
import time
import types
from datetime import datetime, timedelta, timezone

from pathlib import Path

import feed_store
import merge_feed

FAILURES = []
CHECKS = 0



def resoudre_polices(html):
    """Remplace chaque `var(--fs-xxx)` de la page par sa taille en px (jeton en rem × 16), pour les contrôles qui lisent des tailles de texte.

    Depuis le 03/12/2026 les tailles de texte sont des jetons en rem (--fs-xs: .75rem…) et non plus des « 12px » écrits partout. Les contrôles d'avant (champ de saisie à 16 px
    minimum, rien sous 10 px, rôles typographiques des cartes) gardent exactement leur exigence : ils lisent la page DONT LES JETONS SONT RÉSOLUS, comme le navigateur le fait à 1 rem = 16 px.
    """
    import re as _re
    taille = {m.group(1): float(m.group(2)) * 16 for m in _re.finditer(r"--fs-([a-z0-9]+):\s*([\d.]+)rem", html)}
    return _re.sub(r"var\(--fs-([a-z0-9]+)\)", lambda m: ("%g" % taille[m.group(1)]) + "px" if m.group(1) in taille else m.group(0), html)

def check(condition, label):
    global CHECKS
    CHECKS += 1
    if condition:
        print(f"  ok   {label}")
    else:
        print(f"  ÉCHEC {label}")
        FAILURES.append(label)


def article(link, date, title=None, **extra):
    item = {"link": link, "date": date, "title": title or f"Article {link}", "source": "Test"}
    item.update(extra)
    return item


# ---------------------------------------------------------------------------
def test_parse_date_key():
    print("\n[dates] les trois formats présents dans l'historique")
    iso = feed_store.parse_date_key("2026-08-28T12:45:37+00:00")
    rfc = feed_store.parse_date_key("Wed, 29 Jul 2026 20:05:05 GMT")
    check(iso == datetime(2026, 8, 28, 12, 45, 37, tzinfo=timezone.utc), "ISO 8601 lu correctement")
    check(rfc == datetime(2026, 7, 29, 20, 5, 5, tzinfo=timezone.utc), "RFC 822 lu correctement")
    check(feed_store.parse_date_key("2026-08-28T12:45:37Z").tzinfo is not None, "suffixe Z accepté")
    check(feed_store.parse_date_key("") == feed_store.DATE_FLOOR, "date vide -> plancher")
    check(feed_store.parse_date_key("pas une date") == feed_store.DATE_FLOOR, "date illisible -> plancher")
    check(feed_store.parse_date_key("2026-08-28T12:45:37").tzinfo is not None,
          "date naïve rendue aware (sinon le tri lève un TypeError)")

    # Le bug d'origine : comparées comme du TEXTE, les dates RFC 822 passent
    # avant les dates ISO ("W" > "2" en ASCII).
    check("Wed, 29 Jul 2026 20:05:05 GMT" > "2026-08-28T12:45:37+00:00",
          "reproduction du bug : en texte brut, juillet passe avant août")
    check(rfc < iso, "corrigé : comparées en datetime, les dates s'ordonnent bien")


def test_sort_and_cap():
    print("\n[tri] ordre et plafonnement")
    items = [
        article("a", "2026-01-01T00:00:00+00:00"),
        article("b", "Wed, 29 Jul 2026 20:05:05 GMT"),
        article("c", "2026-08-28T12:00:00+00:00"),
        article("d", ""),
    ]
    ordered = feed_store.sort_items(items)
    check([i["link"] for i in ordered] == ["c", "b", "a", "d"],
          "tri décroissant tous formats confondus, date manquante en dernier")

    capped, dropped = feed_store.cap_items(ordered, max_size=2)
    check(dropped == 2 and [i["link"] for i in capped] == ["c", "b"],
          "le plafond retire les plus anciens, jamais les plus récents")
    unchanged, none_dropped = feed_store.cap_items(ordered, max_size=99)
    check(none_dropped == 0 and len(unchanged) == 4, "sous le plafond, rien n'est retiré")


def test_plafond_epargne_rockstar():
    print("\n[tri] le plafond ne retire jamais une publication de Rockstar")

    def art(lien, jour, officiel=False, rockstarmag=False, extra=0):
        item = article(lien, "2026-%02d-%02dT00:00:00+00:00" % (1 + jour // 28, 1 + jour % 28))
        item["official"] = officiel
        if rockstarmag:
            item["rockstarmag"] = True
        if extra:
            item["extraSources"] = [{"source": "s%d" % n} for n in range(extra)]
        return item

    # Le plus ancien de la liste est officiel : c'est le cas qui comptait,
    # puisque la troncature part par la fin. Ce sont justement les articles
    # de Rockstar qui sont les plus vieux de l'historique — l'annonce, le
    # premier trailer — donc les premiers qu'un plafond emporterait.
    items = feed_store.sort_items([
        art("officiel-vieux", 0, officiel=True),
        art("banal-1", 1), art("banal-2", 2), art("banal-3", 3),
        art("officiel-recent", 4, officiel=True),
        art("banal-4", 5),
    ])
    gardes, retires = feed_store.cap_items(items, max_size=3)
    liens = [i["link"] for i in gardes]
    check(retires == 3 and len(gardes) == 3,
          "le plafond est bien atteint : trois articles retirés sur six")
    check("officiel-vieux" in liens and "officiel-recent" in liens,
          "les deux publications de Rockstar sont là, y compris la plus ancienne")
    check(liens == ["banal-4", "officiel-recent", "officiel-vieux"],
          "ce sont les articles ordinaires les plus anciens qui partent")

    # L'ordre du plus récent au plus ancien doit survivre au retrait : la
    # suite du passage (fenêtre de dédup, publication) le tient pour acquis.
    dates = [feed_store.parse_date_key(i["date"]) for i in gardes]
    check(dates == sorted(dates, reverse=True),
          "la liste reste triée du plus récent au plus ancien")

    # Cas limite : pas assez d'articles ordinaires à retirer. Dépasser le
    # plafond vaut mieux que jeter ce qu'on a promis de garder — et surtout
    # la fonction ne doit pas boucler ni renvoyer un compte faux.
    que_des_officiels = feed_store.sort_items(
        [art("off-%d" % n, n, officiel=True) for n in range(5)])
    gardes, retires = feed_store.cap_items(que_des_officiels, max_size=2)
    check(len(gardes) == 5 and retires == 0,
          "cinq officiels sous un plafond de deux : aucun n'est retiré")

    # Et le mélange : on retire tout ce qu'on peut, sans descendre au
    # plafond, et le compte annoncé est celui des retraits réels.
    mixte = feed_store.sort_items(
        [art("off-%d" % n, n, officiel=True) for n in range(4)]
        + [art("banal-%d" % n, 10 + n) for n in range(2)])
    gardes, retires = feed_store.cap_items(mixte, max_size=3)
    check(retires == 2 and len(gardes) == 4,
          "les deux ordinaires partent, les quatre officiels restent")
    check(all(i.get("official") for i in gardes),
          "il ne reste que du Rockstar")

    # --- Les deux familles protégées ajoutées le 18/09/2026 ---
    #
    # Le plafond est passé de 20000 à 1500, donc il MORD désormais pour de
    # bon : ce qui n'était qu'une précaution théorique décide maintenant, à
    # chaque passage, de ce qui disparaît du fil. Trois familles sont
    # gardées pour la même raison — on ne les retrouve pas ailleurs.
    check(feed_store.item_protege({"official": True}),
          "un article de Rockstar est protégé")
    check(feed_store.item_protege({"rockstarmag": True}),
          "un article de RockstarMag est protégé")
    seuil = feed_store.HOT_SOURCE_THRESHOLD
    chaud = {"extraSources": [{"source": "s%d" % n} for n in range(seuil - 1)]}
    check(feed_store.item_protege(chaud),
          "une actu majeure (%d rédactions) est protégée" % seuil)
    tiede = {"extraSources": [{"source": "s%d" % n} for n in range(seuil - 2)]}
    check(not feed_store.item_protege(tiede),
          "une reprise par %d rédactions ne l'est pas" % (seuil - 1))
    check(not feed_store.item_protege({"title": "x"}),
          "un article ordinaire ne l'est pas")

    # Le cas qui compte : les protégés sont les PLUS ANCIENS, donc ceux
    # qu'une troncature par la fin emporterait en premier.
    vieux_proteges = feed_store.sort_items([
        art("rmag-vieux", 0, rockstarmag=True),
        art("chaud-vieux", 1, extra=seuil - 1),
        art("banal-1", 2), art("banal-2", 3), art("banal-3", 4),
    ])
    gardes, retires = feed_store.cap_items(vieux_proteges, max_size=3)
    liens = [i["link"] for i in gardes]
    check(retires == 2 and len(gardes) == 3,
          "le plafond est atteint sans toucher aux protégés")
    check("rmag-vieux" in liens and "chaud-vieux" in liens,
          "RockstarMag et l'actu majeure survivent malgré leur âge")
    check("banal-1" not in liens and "banal-2" not in liens,
          "ce sont bien les ordinaires les plus anciens qui partent")


def test_elagage_declare_au_garde_fou():
    print("\n[feed] abaisser le plafond ne doit pas faire échouer le passage")
    import feed_store

    # Le piège, trouvé en lisant le code avant de l'écrire : le garde-fou
    # refuse toute écriture qui perd plus de 10 % ET plus de 50 articles.
    # Faire passer le plafond de 20000 à 1500 retire la moitié du fil d'un
    # coup — le premier passage aurait donc planté, et le robot serait
    # tombé en échec sur une purge parfaitement voulue.
    avant = {"items": [{"link": str(i), "title": "t"} for i in range(3202)]}
    apres = {"items": [{"link": str(i), "title": "t"} for i in range(1500)]}
    retires = 1702

    feed_store.valide_avant_ecriture(apres, avant, elagues=retires)
    check(True, "une purge déclarée au garde-fou est acceptée")

    # Et le garde-fou n'est pas affaibli pour autant : il ne pardonne que ce
    # qui a été délibérément retiré ET compté par cap_items.
    for annonce, cas in ((0, "non déclarée"), (retires - 700, "sous-déclarée")):
        try:
            feed_store.valide_avant_ecriture(apres, avant, elagues=annonce)
            check(False, "une perte %s doit être refusée" % cas)
        except feed_store.FeedInvalide:
            check(True, "une perte %s est toujours refusée" % cas)

    # Un élagage négatif ou absurde ne doit pas devenir un passe-droit.
    try:
        feed_store.valide_avant_ecriture(apres, avant, elagues=-5000)
        check(False, "un élagage négatif ne doit pas tout autoriser")
    except feed_store.FeedInvalide:
        check(True, "un élagage négatif n'ouvre aucune brèche")

    # Le paramètre est bien passé par l'appelant : sans ça, tout ce qui
    # précède ne vaudrait que pour un appel qui n'existe pas.
    src = open("fetch_feeds.py", encoding="utf-8").read()
    check("valide_avant_ecriture(output, stored, elagues=dropped)" in src,
          "fetch_feeds déclare au garde-fou ce que cap_items a retiré")


def test_normalize_stored_dates():
    print("\n[repasse rétroactive] conversion des dates héritées")
    items = [
        article("a", "Wed, 29 Jul 2026 20:05:05 GMT"),
        article("b", "2026-08-28T12:45:37+00:00"),
        article("c", "pas une date"),
    ]
    fixed = feed_store.normalize_stored_dates(items)
    check(fixed == 1, "seule la date RFC 822 est convertie")
    check(items[0]["date"] == "2026-07-29T20:05:05+00:00", "conversion en ISO correcte")
    check(items[1]["date"] == "2026-08-28T12:45:37+00:00", "une date déjà ISO n'est pas touchée")
    check(items[2]["date"] == "pas une date", "une date illisible est laissée telle quelle, pas inventée")
    check(feed_store.normalize_stored_dates(items) == 0, "idempotente : le second passage ne corrige rien")


def test_merge_no_loss():
    print("\n[fusion] aucune perte d'article après conflit de push")
    commun = [article(f"commun-{i}", f"2026-08-2{i % 9}T10:00:00+00:00") for i in range(10)]
    distant = {"generated_at": "2026-08-28T13:00:00+00:00", "new_this_run": 3, "sources": ["x"],
               "items": commun + [article("seul-distant-1", "2026-08-28T11:00:00+00:00"),
                                  article("seul-distant-2", "2026-08-28T11:30:00+00:00")]}
    local = {"generated_at": "2026-08-28T13:05:00+00:00", "new_this_run": 2, "sources": ["x"],
             "items": commun + [article("seul-local-1", "2026-08-28T12:00:00+00:00")]}

    merged, recovered, _ = merge_feed.merge_feeds(distant, local)
    links = {i["link"] for i in merged["items"]}
    attendu = {i["link"] for i in distant["items"]} | {i["link"] for i in local["items"]}

    check(links == attendu, "le résultat est exactement l'union des deux côtés")
    check(recovered == 2, "les articles trouvés uniquement par l'autre run sont récupérés")
    check(merged["generated_at"] == "2026-08-28T13:05:00+00:00",
          "generated_at vient du local (indicateur de fraîcheur préservé)")
    check(merged["total_articles"] == len(merged["items"]), "total_articles recalculé")
    dates = [feed_store.parse_date_key(i["date"]) for i in merged["items"]]
    check(dates == sorted(dates, reverse=True), "le résultat fusionné est trié")


def test_merge_keeps_our_version():
    print("\n[fusion] arbitrage sur un article présent des deux côtés")
    distant = {"items": [article("x", "2026-08-28T10:00:00+00:00", image=None)]}
    local = {"items": [article("x", "2026-08-28T10:00:00+00:00", image="https://exemple/img.jpg")]}
    merged, recovered, _ = merge_feed.merge_feeds(distant, local)
    check(len(merged["items"]) == 1 and recovered == 0, "pas de doublon sur un lien commun")
    check(merged["items"][0]["image"] == "https://exemple/img.jpg",
          "notre version est conservée (miniature récupérée pendant ce run)")


def test_merge_normalizes_and_caps():
    print("\n[fusion] la fusion applique les mêmes règles que le robot")
    distant = {"items": [article("vieux", "Mon, 06 Jan 2025 08:00:00 GMT")]}
    local = {"items": [article("neuf", "2026-08-28T12:00:00+00:00")]}
    merged, _, _ = merge_feed.merge_feeds(distant, local)
    check(all(feed_store.is_iso_date(i["date"]) for i in merged["items"]),
          "les dates héritées du distant sont normalisées elles aussi")
    check(merged["items"][0]["link"] == "neuf", "et le tri s'applique au résultat")

    # Le plafond n'est plus un nombre fixe mais une profondeur bornée, donc
    # ce test ne peut plus dater ses articles n'importe quand : la fenêtre
    # décide. Les deux bornes sont vérifiées, puisque ce sont elles qui
    # tiennent le fichier — et non plus une constante unique.
    from datetime import datetime, timedelta, timezone
    maintenant = datetime.now(timezone.utc)

    # Tous dans la fenêtre, et en surnombre : on bute sur le PLAFOND dur.
    recents = {"items": [article(f"a{i}", maintenant.isoformat())
                         for i in range(feed_store.MAX_HISTORY_SIZE + 50)]}
    merged, _, removed = merge_feed.merge_feeds({"items": []}, recents)
    check(len(merged["items"]) == feed_store.MAX_HISTORY_SIZE and removed == 50,
          "le plafond dur s'applique aussi après fusion")

    # Tous hors fenêtre : on retombe sur le PLANCHER, jamais en dessous.
    vieux_iso = (maintenant - timedelta(days=feed_store.MAX_HISTORY_DAYS + 30)).isoformat()
    vieux = {"items": [article(f"v{i}", vieux_iso)
                       for i in range(feed_store.MIN_HISTORY_SIZE + 200)]}
    merged, _, removed = merge_feed.merge_feeds({"items": []}, vieux)
    check(len(merged["items"]) == feed_store.MIN_HISTORY_SIZE and removed == 200,
          "et le plancher tient quand plus rien n'est dans la fenêtre")


def test_merge_refuses_empty_local():
    print("\n[fusion] garde-fou contre l'écrasement du distant")
    with tempfile.TemporaryDirectory() as d:
        distant, local, out = (os.path.join(d, n) for n in ("r.json", "o.json", "m.json"))
        with open(distant, "w") as f:
            json.dump({"items": [article("precieux", "2026-08-28T10:00:00+00:00")]}, f)
        with open(local, "w") as f:
            json.dump({"items": []}, f)
        sys.argv = ["merge_feed.py", distant, local, out]
        code = merge_feed.main()
        check(code == 1, "un local vide fait échouer la fusion au lieu d'écraser le distant")
        check(not os.path.exists(out), "aucun fichier de sortie n'est produit dans ce cas")


def test_feed_store_io():
    print("\n[io] lecture tolérante, écriture relisible")
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "sous-dossier", "feed.json")
        feed_store.write_feed({"generated_at": "x", "items": [article("a", "2026-08-28T10:00:00+00:00")]}, path)
        check(os.path.exists(path), "le dossier de destination est créé si besoin")
        check(len(feed_store.load_items(path)) == 1, "relecture correcte")

        casse = os.path.join(d, "casse.json")
        with open(casse, "w") as f:
            f.write("{ ceci n'est pas du json")
        check(feed_store.load_items(casse) == [], "un fichier corrompu ne fait pas planter le robot")
        check(feed_store.load_items(os.path.join(d, "absent.json")) == [], "un fichier absent non plus")


def test_real_history():
    print("\n[données réelles] docs/feed.json du dépôt")
    items = feed_store.load_items()
    if not items:
        print("  (ignoré : docs/feed.json introuvable)")
        return
    heritees = [i for i in items if not feed_store.is_iso_date(i.get("date"))]
    copie = json.loads(json.dumps(items))
    feed_store.normalize_stored_dates(copie)
    ordered = feed_store.sort_items(copie)
    dates = [feed_store.parse_date_key(i["date"]) for i in ordered]
    check(dates == sorted(dates, reverse=True), f"les {len(items)} articles réels se trient correctement")
    check(all(feed_store.is_iso_date(i["date"]) for i in copie if i.get("date")),
          f"les {len(heritees)} date(s) héritée(s) sont toutes converties")
    check(len({i["link"] for i in items}) == len(items), "aucun lien dupliqué dans l'historique publié")


def test_canonical_link():
    print("\n[liens] nettoyage des paramètres de pistage")
    c = feed_store.canonical_link
    check(c("https://x.fr/a?utm_source=twitter&id=42") == "https://x.fr/a?id=42",
          "pistage retiré, paramètre fonctionnel conservé")
    check(c("https://x.fr/a?utm_source=x&utm_medium=y&fbclid=z") == "https://x.fr/a",
          "tous les paramètres de pistage connus sont retirés")
    check(c("https://x.fr/a#section") == "https://x.fr/a",
          "l'ancre est retirée (elle désigne une position, jamais un autre article)")
    check(c("https://x.fr/a?p=123") == "https://x.fr/a?p=123",
          "un identifiant d'article n'est pas retiré")
    check(c("pas une url") == "pas une url", "valeur illisible renvoyée telle quelle")
    check(c("") == "", "valeur vide tolérée")
    check(c("https://x.fr/a?UTM_SOURCE=X") == "https://x.fr/a",
          "insensible à la casse du nom de paramètre")


def test_canonicalize_stored_links():
    print("\n[liens] repasse rétroactive sur l'historique")
    items = [
        article("https://x.fr/a?utm_source=rss", "2026-08-28T10:00:00+00:00", "Article A"),
        article("https://x.fr/a", "2026-08-28T09:00:00+00:00", "Le même, partagé autrement"),
        article("https://x.fr/b", "2026-08-28T08:00:00+00:00", "Article B"),
    ]
    nettoyes, modifies, doublons = feed_store.canonicalize_stored_links(items)
    check(modifies == 1, "un seul lien portait un paramètre de pistage")
    check(doublons == 1, "le doublon ainsi révélé est retiré")
    check(len(nettoyes) == 2, "il reste deux articles distincts")
    check(nettoyes[0]["title"] == "Article A",
          "c'est la première occurrence qui est conservée (la plus récente après tri)")

    encore, m2, d2 = feed_store.canonicalize_stored_links(nettoyes)
    check(m2 == 0 and d2 == 0, "idempotente : le second passage ne change rien")


def test_mesure_retard_officiel():
    """Le retard d'une annonce, en minutes, sans titre ni lien dans le journal.

    29/10/2026 : le robot passe toutes les heures et ce délai n'a jamais été
    mesuré. La ligne doit être juste (heures de Paris des DEUX côtés du
    changement d'heure), ranger à part ce qu'on ne peut pas mesurer, et ne
    rien révéler d'un article : le journal d'un dépôt public est public.
    """
    print("\n[mesure] le retard des annonces officielles")
    import io, contextlib, json as _json, os as _os, re, tempfile
    from datetime import timedelta
    import discord_notify

    def item(date, source="Rockstar Games (officiel EN)"):
        return {"date": date, "source": source, "official": True,
                "title": "TITRE-SECRET-À-NE-JAMAIS-JOURNALISER",
                "link": "https://secret.example.test/article-privé"}

    hiver = datetime(2026, 10, 29, 14, 3, 0, tzinfo=timezone.utc)
    r = feed_store.retard_annonce(item("2026-10-29T13:08:48+00:00"), hiver)
    check(r["categorie"] == "direct" and r["minutes"] == 54
          and r["publication"] == "14:08" and r["envoi"] == "15:03",
          "annonce d'hiver : 54 min, heures de Paris UTC+1 (%s)" % r)
    ete = datetime(2026, 7, 1, 14, 3, 0, tzinfo=timezone.utc)
    r = feed_store.retard_annonce(item("2026-07-01T13:08:48+00:00"), ete)
    check(r["publication"] == "15:08" and r["envoi"] == "16:03",
          "annonce d'été : les mêmes heures UTC donnent UTC+2, pas UTC+1 (%s)" % r)
    r = feed_store.retard_annonce(item("2026-10-29T13:08:48+00:00", "Google News (EN)"), hiver)
    check(r["categorie"] == "agregateur" and r["minutes"] == 54,
          "via Google News : retard calculé, mais étiqueté à part")
    check("(via agrégateur)" in feed_store.ligne_retard(item("2026-10-29T13:08:48+00:00", "Google News (EN)"), hiver)
          and "(via agrégateur)" not in feed_store.ligne_retard(item("2026-10-29T13:08:48+00:00"), hiver),
          "et la ligne le dit, seulement pour l'agrégateur")
    # Une date posée par le robot (première vue) a des microsecondes : un retard
    # calculé dessus vaudrait toujours zéro, donc on ne le compte pas.
    r = feed_store.retard_annonce(item("2026-10-29T14:02:11.123456+00:00"), hiver)
    check(r["categorie"] == "sans-date", "une date « première vue » (microsecondes) n'est pas mesurée")
    check(feed_store.retard_annonce({"source": "X"}, hiver)["categorie"] == "sans-date"
          and feed_store.retard_annonce(item("pas une date"), hiver)["categorie"] == "sans-date",
          "sans date, ou date illisible : non mesuré")
    r = feed_store.retard_annonce(item("2026-10-29T14:09:30+00:00"), hiver)
    check(r["categorie"] == "date-future", "une date à plus de cinq minutes dans le futur n'est pas mesurée")
    r = feed_store.retard_annonce(item("2026-10-29T14:06:00+00:00"), hiver)
    check(r["categorie"] == "direct" and r["minutes"] == 0,
          "mais l'écart d'horloge toléré donne 0 min, pas un nombre négatif")
    ligne = feed_store.ligne_retard(item("2026-10-08T14:04:00+00:00"), hiver)
    # Le 08/10/2026 Paris est encore à l'heure d'été (UTC+2) : 14:04 UTC = 16:04.
    check("publication 08/10 16:04" in ligne,
          "au-delà d'un jour, la date de publication est dite, à l'heure de ce jour-là (%s)" % ligne.strip())
    ligne = feed_store.ligne_retard(item("2026-10-29T13:08:48+00:00"), hiver)
    check("TITRE-SECRET" not in ligne and "secret.example" not in ligne and "http" not in ligne,
          "la ligne ne porte ni titre, ni lien")
    check(len(feed_store.lignes_retard([item("2026-10-29T13:08:48+00:00"), "pas un dict", None], hiver)) == 1,
          "une entrée qui n'est pas un article est ignorée")

    # Bout en bout : discord_notify.main journalise, sans webhook, sans fuite.
    dossier = tempfile.mkdtemp()
    maintenant = datetime.now(timezone.utc).replace(microsecond=0)
    chaud = {"title": "TITRE-CHAUD-SECRET", "link": "https://secret.example.test/chaud", "source": "Google News (EN)",
             "date": (maintenant - timedelta(minutes=10)).isoformat(), "official": False,
             "extraSources": [{"source": "TweakTown", "link": "https://www.tweaktown.com/a"},
                              {"source": "IGN", "link": "https://sea.ign.com/b"}]}
    chemin = _os.path.join(dossier, "nouveaux.json")
    with open(chemin, "w", encoding="utf-8") as f:
        _json.dump([item((maintenant - timedelta(minutes=30)).isoformat()), chaud], f)
    anciens = {k: _os.environ.get(k) for k in ("NEW_ITEMS_FILE", "PROMOTED_ITEMS_FILE", "RECAP_TOTALS_FILE",
                                              "SOURCE_ALERTS_FILE", "SEULEMENT_OFFICIELS")}
    vrai_url = discord_notify.DISCORD_WEBHOOK_URL
    try:
        _os.environ["NEW_ITEMS_FILE"] = chemin
        for k in ("PROMOTED_ITEMS_FILE", "RECAP_TOTALS_FILE", "SOURCE_ALERTS_FILE", "SEULEMENT_OFFICIELS"):
            _os.environ.pop(k, None)
        discord_notify.DISCORD_WEBHOOK_URL = ""
        sortie = io.StringIO()
        with contextlib.redirect_stdout(sortie):
            code = discord_notify.main()
        texte = sortie.getvalue()
    finally:
        discord_notify.DISCORD_WEBHOOK_URL = vrai_url
        for k, v in anciens.items():
            if v is None:
                _os.environ.pop(k, None)
            else:
                _os.environ[k] = v
    trouves = re.findall(r"\[officiel\] retard : (\d+) min", texte)
    check(code == 0 and len(trouves) == 1 and 29 <= int(trouves[0]) <= 31,
          "discord_notify journalise une ligne de retard par annonce, vers 30 min (%s)" % trouves)
    check("[majeur] 3 flux : 3 site(s) distinct(s), 0 lien(s) non décodé(s)" in texte
          or re.search(r"\[majeur\] 3 flux : \d site\(s\) distinct\(s\), \d lien", texte),
          "et une ligne par actu majeure")
    check("TITRE-SECRET" not in texte and "TITRE-CHAUD-SECRET" not in texte and "secret.example" not in texte,
          "sans que le journal ne porte aucun titre ni aucun lien")


def test_mesure_actu_majeure():
    """Combien de sites derrière les « flux » d'une actu majeure.

    29/10/2026 : sur 93 articles à trois flux ou plus, seuls 39 reposent sur au
    moins trois sites distincts (49 au mieux) : le seuil compte des flux, dont
    plusieurs sont des agrégateurs. La mesure ne décide rien, elle se lit.
    """
    print("\n[mesure] les sites derrière une actu majeure")
    import io, contextlib, json as _json, os as _os, tempfile, hashlib
    import mesure_actu_majeure

    for url, attendu in (("https://www.ign.com/x", "ign.com"), ("https://sea.ign.com/y", "ign.com"),
                         ("https://ign.com", "ign.com"), ("https://www.bbc.co.uk/n", "bbc.co.uk"),
                         ("https://news.google.com/rss/articles/abc", None), ("", None),
                         ("pas une adresse", None), (None, None)):
        check(feed_store.site_du_lien(url) == attendu,
              "site_du_lien(%r) -> %r" % (url, attendu))
    plus = {"link": "https://www.ign.com/a", "source": "Google News (EN)", "title": "T",
            "extraSources": [{"source": "IGN", "link": "https://sea.ign.com/b"},
                             {"source": "TweakTown", "link": "https://www.tweaktown.com/c"},
                             {"source": "Google News (FR)", "link": "https://news.google.com/rss/articles/zz"}]}
    m = feed_store.mesure_actu_majeure(plus)
    check(m == {"flux": 4, "sites": 2, "non_decodes": 1},
          "deux éditions d'un même site = un site ; un lien non décodé est compté à part (%s)" % m)
    seuil = feed_store.HOT_SOURCE_THRESHOLD
    chaud = {"link": "https://secret.example.test/a", "title": "TITRE-SECRET", "source": "X",
             "extraSources": [{"source": "Y", "link": "https://autre.example/b"}] * (seuil - 1)}
    froid = {"link": "https://x.example/a", "title": "T", "source": "X",
             "extraSources": [{"source": "Y", "link": "https://y.example/b"}] * (seuil - 2)}
    lignes = feed_store.lignes_mesure_majeure([chaud, froid, "pas un dict"])
    check(len(lignes) == 1, "une ligne seulement pour l'article au seuil, pas pour celui d'en dessous")
    check("TITRE-SECRET" not in lignes[0] and "secret.example" not in lignes[0] and "http" not in lignes[0],
          "la ligne ne porte ni titre, ni lien")

    dossier = tempfile.mkdtemp()
    chemin = _os.path.join(dossier, "feed.json")
    with open(chemin, "w", encoding="utf-8") as f:
        _json.dump({"items": [plus, chaud, froid]}, f)
    avant = hashlib.sha256(open(chemin, "rb").read()).hexdigest()
    sortie = io.StringIO()
    with contextlib.redirect_stdout(sortie):
        code = mesure_actu_majeure.main([chemin])
    texte = sortie.getvalue()
    check(code == 0 and ("%d article(s) à %d flux ou plus, sur 3." % (2, seuil)) in texte,
          "le script compte les articles au seuil (%s)" % texte.splitlines()[0])
    check(hashlib.sha256(open(chemin, "rb").read()).hexdigest() == avant,
          "et ne modifie pas le fichier lu")
    m = mesure_actu_majeure.mesure([plus, chaud, froid])
    check(m["chauds"] == 2 and m["borne_basse_ok"] == 0 and m["borne_haute_ok"] == 1,
          "bornes basse et haute : %s" % {k: m[k] for k in ("chauds", "borne_basse_ok", "borne_haute_ok")})


def test_jalons_du_compte_a_rebours():
    """Les jalons J-14 à « sorti » : calendrier, état, tolérance, message, bout en bout.

    29/10/2026, demandé par Antoni. Chaque jalon part UNE fois ; le calendrier
    se déduit de SORTIE_GTA6 (jamais recopié) ; un jalon manqué de plus de 90
    minutes ne part pas, et après la sortie plus aucun jalon d'avant ne part.
    """
    print("\n[jalons] le compte à rebours")
    import io, contextlib, json as _json, os as _os, re, tempfile
    from datetime import timedelta
    import discord_notify, fetch_feeds, merge_feed

    cal = feed_store.calendrier_jalons()
    sortie = feed_store.SORTIE_GTA6
    attendu = [f"J-{n}" for n in feed_store.JALONS_JOURS] + [f"H-{n}" for n in feed_store.JALONS_HEURES]
    avant = [j for j in cal if j["type"] != "apres"]
    check(len(avant) == len(attendu) + 1 and avant[-1]["id"] == "sorti" and avant[-1]["cible"] == sortie
          and len(cal) == len(avant) + len(feed_store.JALONS_APRES_JOURS),
          "le calendrier compte les jalons J, les jalons H, « sorti » à l'instant de la sortie, puis les jalons d'après la sortie")
    check([j["cible"] for j in cal] == sorted(j["cible"] for j in cal), "dans l'ordre du temps")
    check(sorted(j["libelle"] for j in cal if j["type"] not in ("sortie", "apres")) == sorted(attendu),
          "libellés : %s" % [j["libelle"] for j in cal])
    jour_sortie = sortie.astimezone(feed_store.PARIS).date()
    for n in feed_store.JALONS_JOURS:
        j = next(j for j in cal if j["id"] == f"j{n}")
        paris = j["cible"].astimezone(feed_store.PARIS)
        check((jour_sortie - paris.date()).days == n and paris.hour == feed_store.JALON_HEURE_JOUR_PARIS and paris.minute == 0,
              f"J-{n} tombe {n} jours civils avant la sortie, à 9 h heure de Paris ({paris:%d/%m %H:%M})")
    for n in feed_store.JALONS_HEURES:
        j = next(j for j in cal if j["id"] == f"h{n}")
        check(j["cible"] == sortie - timedelta(hours=n), f"H-{n} tombe {n} h avant la sortie")

    # 19/12/2026 : J+100 et un an, après la sortie, à 9 h Paris du jour civil N jours après la sortie (heure d'hiver en février, en novembre).
    for n in feed_store.JALONS_APRES_JOURS:
        j = next(j for j in cal if j["id"] == f"a{n}")
        paris = j["cible"].astimezone(feed_store.PARIS)
        check((paris.date() - jour_sortie).days == n and paris.hour == feed_store.JALON_HEURE_JOUR_PARIS and paris.minute == 0 and j["type"] == "apres",
              f"J+{n} tombe {n} jours civils après la sortie, à 9 h heure de Paris ({paris:%d/%m/%Y %H:%M})")
    a100 = next(j for j in cal if j["id"] == "a100")
    a365 = next(j for j in cal if j["id"] == "a365")
    check(a100["libelle"] == "J+100" and a365["libelle"] == "1 an", "libellés après la sortie : J+100 et « 1 an » (%s, %s)" % (a100["libelle"], a365["libelle"]))
    check([j["id"] for j in feed_store.jalons_dus(a100["cible"] - timedelta(minutes=1), ["sorti"])] == []
          and [j["id"] for j in feed_store.jalons_dus(a100["cible"], ["sorti"])] == ["a100"]
          and [j["id"] for j in feed_store.jalons_dus(a100["cible"] + timedelta(minutes=feed_store.JALON_TOLERANCE_MIN))] == ["a100"]
          and feed_store.jalons_dus(a100["cible"] + timedelta(minutes=feed_store.JALON_TOLERANCE_MIN + 1)) == [],
          "J+100 : rien une minute avant, dû à la cible, encore dû à 90 minutes, manqué ensuite (jamais « sorti » ni J-1 à sa place)")
    check([j["id"] for j in feed_store.jalons_dus(a365["cible"])] == ["a365"] and feed_store.jalons_dus(a365["cible"], ["a365"]) == [],
          "un an : dû à sa cible, et une seule fois")
    check(feed_store.jalon_precedent(a100)[1] == "la sortie" and feed_store.jalon_precedent(a365)[1] == "J+100"
          and feed_store.jalon_precedent(a100)[0] == sortie and feed_store.jalon_precedent(a365)[0] == a100["cible"],
          "le bilan de J+100 compte depuis la sortie, celui d'un an depuis J+100 (%s, %s)" % (feed_store.jalon_precedent(a100)[1], feed_store.jalon_precedent(a365)[1]))
    check(feed_store.jalons_envoyes_lus({"jalons_envoyes": ["sorti", "a100", "a365", "a999"]}) == ["sorti", "a100", "a365"],
          "l'état lu connaît les nouveaux identifiants et ignore les inconnus")

    j14 = cal[0]
    juste = j14["cible"]
    check([j["id"] for j in feed_store.jalons_dus(juste - timedelta(minutes=1))] == [],
          "une minute avant la cible : rien")
    check([j["id"] for j in feed_store.jalons_dus(juste)] == [j14["id"]], "à la cible : le jalon est dû")
    tol = timedelta(minutes=feed_store.JALON_TOLERANCE_MIN)
    check([j["id"] for j in feed_store.jalons_dus(juste + tol)] == [j14["id"]],
          "encore dû à la dernière minute de tolérance")
    check([j["id"] for j in feed_store.jalons_dus(juste + tol + timedelta(minutes=1))] == [],
          "manqué d'une minute de plus que la tolérance : il ne part pas")
    check([j["id"] for j in feed_store.jalons_dus(juste, [j14["id"]])] == [],
          "déjà annoncé : il ne repart pas, même relancé à la main")
    check([j["id"] for j in feed_store.jalons_dus(sortie - timedelta(minutes=30))] == ["h1"],
          "H-1 manqué d'une demi-heure, la sortie pas encore passée : rattrapé (tolérance)")
    check([j["id"] for j in feed_store.jalons_dus(sortie + timedelta(minutes=3))] == ["sorti"],
          "passé la sortie, seul « sorti » part : ni H-1 ni J-1 (%s)" %
          [j["id"] for j in feed_store.jalons_dus(sortie + timedelta(minutes=3))])
    check([j["id"] for j in feed_store.jalons_dus(sortie + timedelta(hours=feed_store.JALON_SORTI_TOLERANCE_H))] == ["sorti"]
          and feed_store.jalons_dus(sortie + timedelta(hours=feed_store.JALON_SORTI_TOLERANCE_H, minutes=1)) == [],
          "« sorti » part même en retard, jusqu'à 24 h, puis plus")
    check(feed_store.jalons_envoyes_lus({"jalons_envoyes": ["j14", "j14", "inconnu", 3, None, "sorti"]}) == ["j14", "sorti"]
          and feed_store.jalons_envoyes_lus({}) == [] and feed_store.jalons_envoyes_lus({"jalons_envoyes": "j14"}) == []
          and feed_store.jalons_envoyes_lus(None) == [],
          "l'état lu est assaini : doublons, inconnus et valeurs aberrantes disparaissent")

    # Le résumé « depuis le jalon précédent ».
    debut = datetime(2026, 11, 1, tzinfo=timezone.utc)
    fin = datetime(2026, 11, 5, 8, 3, tzinfo=timezone.utc)
    def art(n, jours, **extra):
        a = {"title": f"A{n}", "link": f"https://x.example/{n}", "source": "S",
             "date": (debut + timedelta(days=jours)).isoformat()}
        a.update(extra)
        return a
    items = [art(1, 1), art(2, 2, official=True), art(3, 3, extraSources=[{"source": "B", "link": "https://b.example/3"}]),
             art(4, 3.5, extraSources=[{"source": "B", "link": "u"}, {"source": "C", "link": "v"}]),
             art(5, -5), art(6, 10), {"title": "sans date", "link": "z"}, "pas un dict"]
    r = feed_store.resume_depuis(items, debut, fin)
    check(r["articles"] == 4 and r["officiels"] == 1,
          "le résumé compte les articles de la fenêtre et leurs officiels (%s)" % {k: r[k] for k in ("articles", "officiels")})
    check([a["title"] for a in r["sujets"]] == ["A4", "A3"],
          "les sujets sont les plus couverts d'abord, et seulement ceux repris par au moins deux flux (%s)" % [a["title"] for a in r["sujets"]])
    a_annoncer, retenus = fetch_feeds.prepare_jalons({"jalons_envoyes": []}, items, j14["cible"] + timedelta(minutes=3))
    check([x["id"] for x in a_annoncer] == ["j14"] and retenus == ["j14"] and a_annoncer[0]["depuis"]
          and a_annoncer[0]["cible"] == j14["cible"].isoformat(),
          "prepare_jalons rend le jalon dû et retient son identifiant (%s)" % retenus)
    a2, retenus2 = fetch_feeds.prepare_jalons({"jalons_envoyes": ["j14"]}, items, j14["cible"] + timedelta(minutes=3))
    check(a2 == [] and retenus2 == ["j14"], "relancé dans la même heure : rien à annoncer, l'état est conservé")
    apres_items = [dict(art(7, 0), date=(a100["cible"] - timedelta(days=3)).isoformat()), dict(art(8, 0), date=(a100["cible"] - timedelta(hours=2)).isoformat(), official=True),
                   dict(art(9, 0), date=(sortie - timedelta(days=1)).isoformat())]
    pa, retenus_a = fetch_feeds.prepare_jalons({"jalons_envoyes": ["sorti"]}, apres_items, a100["cible"] + timedelta(minutes=3))
    check([x["id"] for x in pa] == ["a100"] and retenus_a == ["sorti", "a100"] and pa[0]["depuis"] == "la sortie"
          and pa[0]["articles"] == 2 and pa[0]["officiels"] == 1 and "derniers" not in pa[0],
          "prepare_jalons annonce J+100 avec le bilan depuis la sortie, sans les cartes de « sorti » (%s)" % [(x["id"], x.get("articles"), x.get("depuis")) for x in pa])
    # Les trois cartes du message « sorti » : le dernier de chaque type sur les 24 dernières heures, None sans article de ce type.
    sort = feed_store.SORTIE_GTA6
    def at(titre, heures, **kw):
        return dict({"title": titre, "link": "https://e.example/" + titre, "source": "S",
                     "date": (sort - timedelta(hours=heures)).isoformat()}, **kw)
    lot = [at("off ancien", 6, official=True), at("off recent", 2, official=True), at("off trop vieux", 30, official=True),
           at("mag", 3, rockstarmag=True), at("majeur", 1, extraSources=[{"source": "B", "link": "u"}, {"source": "C", "link": "v"}]),
           at("ordinaire", 0.5), "pas un dict"]
    d = feed_store.derniers_par_type(lot, sort)
    check(d["officiel"]["title"] == "off recent" and d["rockstarmag"]["title"] == "mag" and d["majeur"]["title"] == "majeur" and d["majeur"]["sources"] == 3,
          "derniers_par_type : l'officiel le plus récent, le RockstarMag, l'actu majeure (%s)" % {k: (v or {}).get("title") for k, v in d.items()})
    vide = feed_store.derniers_par_type([at("ordinaire", 1), at("off trop vieux", 30, official=True)], sort)
    check(vide == {"officiel": None, "majeur": None, "rockstarmag": None}, "sans article d'un type dans les 24 h, la carte est None (%s)" % vide)
    ps, _ = fetch_feeds.prepare_jalons({"jalons_envoyes": []}, lot, sort + timedelta(minutes=3))
    check([x["id"] for x in ps] == ["sorti"] and ps[0].get("derniers", {}).get("officiel", {}).get("title") == "off recent"
          and all("derniers" not in x for x in a_annoncer),
          "prepare_jalons joint les derniers au seul jalon « sorti » (%s)" % [x["id"] for x in ps])
    src = open("fetch_feeds.py", encoding="utf-8").read()
    check('"jalons_envoyes": jalons_envoyes' in src and "depose_jalons(jalons_a_annoncer)" in src,
          "fetch_feeds écrit l'état dans feed.json et dépose les jalons pour Discord")
    fusion, _, _ = merge_feed.merge_feeds({"items": [], "jalons_envoyes": ["j14", "j7"]},
                                          {"items": [], "jalons_envoyes": ["j7", "j3"]})
    check(sorted(fusion.get("jalons_envoyes", [])) == ["j14", "j3", "j7"],
          "la fusion après conflit fait l'UNION des jalons annoncés (%s)" % fusion.get("jalons_envoyes"))

    # Le message Discord.
    envoyes = []
    vrai_envoi = discord_notify.send_discord_with_retry
    vrai_url = discord_notify.DISCORD_WEBHOOK_URL
    try:
        discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
        discord_notify.send_discord_with_retry = lambda embed, label, *a, **k: envoyes.append((embed, label)) or True
        ts = int(sortie.timestamp())
        jalon = dict(a_annoncer[0], articles=1, officiels=0, sujets=[{"title": "Sujet - Média", "link": "https://m.example/s", "source": "S", "sources": 3, "official": False}])
        discord_notify.send_jalons([jalon, {"id": "sorti", "libelle": "GTA VI est sorti", "type": "sortie",
                                            "depuis": "H-1", "articles": 12, "officiels": 2, "sujets": []}])
        envoyes_apres = []
        discord_notify.send_discord_with_retry = lambda embed, label, *a, **k: envoyes_apres.append((embed, label)) or True
        discord_notify.send_jalons(pa)
    finally:
        discord_notify.send_discord_with_retry = vrai_envoi
        discord_notify.DISCORD_WEBHOOK_URL = vrai_url
    ea = envoyes_apres[0][0] if envoyes_apres else {}
    check(len(envoyes_apres) == 1 and envoyes_apres[0][1] == "jalon a100" and ea.get("title") == "🎮 GTA VI : J+100"
          and "GTA VI est sorti" in ea.get("description", "") and "GTA VI sort " not in ea.get("description", "")
          and "Depuis la sortie : 2 articles, dont 1 officiel Rockstar" in ea.get("description", "") and "⏳" not in ea.get("title", ""),
          "le message de J+100 dit que GTA VI est sorti, le bilan depuis la sortie, sans le sablier (%s)" % (ea.get("title"), ))
    check(len(envoyes) == 3 and [l for _, l in envoyes] == ["jalon j14", "jalon sorti (ping)", "jalon sorti (V2)"],
          "un message par jalon, et « sorti » en deux messages : le ping, puis le principal en V2 (%s)" % [l for _, l in envoyes])
    e1, ping, v2 = envoyes[0][0], envoyes[1][0], envoyes[2][0]
    # Le message « sorti » (18/11/2026, demandé par Antoni : « le message le plus important depuis que j'ai créé l'appli ») : un message court de ping, puis le principal
    # en composants V2 (conteneur bleu : titre, affiche, chiffres, bouton ; puis un conteneur par type qui a un article, aux couleurs des onglets de l'app).
    check(ping["content"] == "@here\n# 🎮 GTA VI EST SORTI" and ping["allowed_mentions"] == {"parse": ["everyone"]},
          "« sorti » : le ping est un message court avec @here et le plus gros titre (%s)" % ping["content"])
    essai = discord_notify.message_ping_sorti(test=True)
    check(essai["allowed_mentions"] == {"parse": []} and essai["content"].startswith("🧪 TEST") and "(ici sonnerait le @here)" in essai["content"],
          "le ping d'ESSAI ne pingue personne (allowed_mentions vide, @here entre parenthèses)")
    check(v2["flags"] == discord_notify.IS_COMPONENTS_V2 == 32768 and "content" not in v2 and "embeds" not in v2,
          "« sorti » en V2 : le drapeau 1 << 15, ni content ni embeds (Discord répond 400 sinon)")
    cont = v2["components"]
    c0 = cont[0]
    textes0 = [c["content"] for c in c0["components"] if c["type"] == 10]
    check(c0["type"] == 17 and c0["accent_color"] == discord_notify.COULEUR_SORTI == 0x3380FF and [c["type"] for c in c0["components"]] == [10, 12, 14, 10, 14, 1, 10]
          and "# 🎮 GTA VI est sorti" in textes0[0] and "Bonne partie" in textes0[0] and f"<t:{ts}:R>" in textes0[0],
          "« sorti » en V2 : conteneur bleu, titre en gros, balise de temps vivante, galerie, séparateurs, bouton, pied de message")
    check("12" in textes0[1] and "2" in textes0[1] and "la dernière heure" in textes0[1] and "H-1" not in textes0[1],
          "« sorti » en V2 : les chiffres justes, et « la dernière heure » plutôt que « H-1 » (%s)" % textes0[1].replace("\n", " | "))
    galerie = c0["components"][1]["items"][0]["media"]["url"]
    check(galerie == discord_notify.SITE_URL + "sorti-affiche.jpg", "« sorti » : l'affiche est dans la galerie (%s)" % galerie)
    bouton = c0["components"][5]["components"][0]
    check(bouton == {"type": 2, "style": 5, "label": "Ouvrir GTA6_WATCH", "url": discord_notify.SITE_URL}, "« sorti » : un bouton-lien « Ouvrir GTA6_WATCH »")
    check(len(cont) == 1, "« sorti » sans article d'un type : le conteneur principal seul (%d)" % len(cont))
    perso = discord_notify.message_sorti_v2(complet_essai := {"articles": 1, "officiels": 0, "depuis": "H-1", "sujets": []}, test=True, affiche_url="https://exemple.test/a.jpg")
    check(perso["components"][0]["components"][1]["items"][0]["media"]["url"] == "https://exemple.test/a.jpg"
          and discord_notify.message_sorti_classique(complet_essai, test=True, affiche_url="https://exemple.test/a.jpg")["embeds"][0]["image"]["url"] == "https://exemple.test/a.jpg",
          "l'essai peut donner sa propre adresse d'affiche (V2 et classique), le message de minuit garde celle du site")
    affiche = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs", discord_notify.AFFICHE_SORTI_NOM)
    check(os.path.isfile(affiche) and 0 < os.path.getsize(affiche) < 5_000_000 and open(affiche, "rb").read(3) == b"\xff\xd8\xff",
          "l'affiche du message « sorti » existe dans docs/ (elle doit être EN LIGNE avant minuit), c'est un JPEG de moins de 5 Mo (%s octets)" % (os.path.getsize(affiche) if os.path.isfile(affiche) else "absente"))
    derniers = {"officiel": {"title": "Pre-Load - Rockstar Games", "link": "https://rockstargames.com/x", "source": "Rockstar Games", "official": True, "sources": 1},
                "majeur": {"title": "Le lancement - Kotaku", "link": "https://k.example/l", "source": "Kotaku", "official": False, "sources": 5},
                "rockstarmag": {"title": "Les coulisses - RockstarMag", "link": "https://m.example/c", "source": "RockstarMag", "official": False, "sources": 1}}
    complet = {"id": "sorti", "libelle": "GTA VI est sorti", "type": "sortie", "depuis": "H-1", "articles": 12, "officiels": 2, "sujets": [], "derniers": derniers}
    m3 = discord_notify.message_sorti_v2(complet)
    def compte(c):
        return 1 + sum(compte(x) for x in (c.get("components") or ())) + (1 if c.get("accessory") else 0) + len(c.get("items") or ())
    check([c["accent_color"] for c in m3["components"]] == [0x3380FF, discord_notify.COULEUR_OFFICIEL, discord_notify.COULEUR_MAJEURE, feed_store.COULEUR_ROCKSTARMAG]
          and m3["components"][1]["accent_color"] == 0xFFAB00,
          "« sorti » avec les trois types : un conteneur bleu puis orange, rouge, violet, aux couleurs de l'app (%s)" % [hex(c["accent_color"]) for c in m3["components"]])
    sect = [c["components"][0] for c in m3["components"][1:]]
    check(all(s["type"] == 9 and s["accessory"]["style"] == 5 and s["accessory"]["label"] == "Lire" and s["accessory"]["url"].startswith("http") for s in sect)
          and "5 sources" in sect[1]["components"][0]["content"],
          "« sorti » : chaque carte est une section avec un bouton « Lire » vers l'article (%s)" % [s["accessory"]["url"] for s in sect])
    check(m3["components"][-1]["components"][-1]["content"].startswith("-# GTA6_WATCH"), "« sorti » : le pied de message est la dernière ligne")
    total = sum(compte(c) for c in m3["components"])
    check(total <= 40, "« sorti » en V2 reste sous la limite de 40 composants de Discord (%d)" % total)
    sans_lien = discord_notify.message_sorti_v2(dict(complet, derniers={"officiel": dict(derniers["officiel"], link="javascript:alert(1)")}))
    check(sans_lien["components"][1]["components"][0]["type"] == 10, "un lien qui n'est pas http(s) n'obtient pas de bouton (simple texte)")
    cl = discord_notify.message_sorti_classique(complet)
    check("content" not in cl and len(cl["embeds"]) == 4 and cl.get("components") and cl["embeds"][0]["image"]["url"].endswith("sorti-affiche.jpg")
          and "H-1" not in str(cl["embeds"][0]["fields"]),
          "la version classique de repli : quatre cartes, l'affiche, le bouton, sans content (le ping est à part)")
    # Le repli : V2 refusé → la classique avec bouton ; refusée aussi → la classique sans bouton.
    essais = []
    reponses = iter([True, False, False, True])
    try:
        discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
        discord_notify.send_discord_with_retry = lambda embed, label, *a, **k: essais.append((label, embed, k.get("repli"))) or next(reponses)
        discord_notify.send_jalons([complet])
    finally:
        discord_notify.send_discord_with_retry = vrai_envoi
        discord_notify.DISCORD_WEBHOOK_URL = vrai_url
    check([e[0] for e in essais] == ["jalon sorti (ping)", "jalon sorti (V2)", "jalon sorti (classique)"] and essais[1][2] and essais[1][2].get("components")
          and "components" not in essais[2][1] and len(essais[2][1]["embeds"]) == 4,
          "V2 refusé par Discord : la classique avec bouton en repli, puis sans bouton si refusée aussi (%s)" % [e[0] for e in essais])
    # L'envoi réel : un message V2 n'est pas enveloppé dans « embeds », et demande with_components.
    posts = []
    class Rep:
        status_code = 204
        text = ""
    vrai_post = discord_notify.requests.post
    try:
        discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
        discord_notify.requests.post = lambda url, json=None, params=None, timeout=None: posts.append((json, params)) or Rep()
        discord_notify.send_discord_with_retry(m3, "essai V2")
        discord_notify.send_discord_with_retry(discord_notify.message_ping_sorti(), "essai ping")
    finally:
        discord_notify.requests.post = vrai_post
        discord_notify.DISCORD_WEBHOOK_URL = vrai_url
    check("embeds" not in posts[0][0] and posts[0][0]["flags"] == 32768 and posts[0][1] == {"with_components": "true"} and posts[0][0].get("avatar_url")
          and posts[1][0]["content"].startswith("@here") and "embeds" not in posts[1][0],
          "à l'envoi, le V2 part tel quel avec with_components=true, et le ping n'est pas enveloppé non plus")
    check(e1["color"] == feed_store.couleur_compteur(), "la barre prend la couleur du palier du compteur")

    # Bout en bout : JALONS_FILE lu par discord_notify.main.
    dossier = tempfile.mkdtemp()
    chemin_j = _os.path.join(dossier, "jalons.json")
    chemin_n = _os.path.join(dossier, "nouveaux.json")
    _json.dump([jalon], open(chemin_j, "w", encoding="utf-8"))
    _json.dump([], open(chemin_n, "w", encoding="utf-8"))
    anciens = {k: _os.environ.get(k) for k in ("NEW_ITEMS_FILE", "PROMOTED_ITEMS_FILE", "RECAP_TOTALS_FILE",
                                              "SOURCE_ALERTS_FILE", "SEULEMENT_OFFICIELS", "JALONS_FILE")}
    envoyes.clear()
    try:
        _os.environ["NEW_ITEMS_FILE"] = chemin_n
        _os.environ["JALONS_FILE"] = chemin_j
        _os.environ["SEULEMENT_OFFICIELS"] = "1"
        for k in ("PROMOTED_ITEMS_FILE", "RECAP_TOTALS_FILE", "SOURCE_ALERTS_FILE"):
            _os.environ.pop(k, None)
        discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
        discord_notify.send_discord_with_retry = lambda embed, label, *a, **k: envoyes.append((embed, label)) or True
        with contextlib.redirect_stdout(io.StringIO()):
            code = discord_notify.main()
    finally:
        discord_notify.send_discord_with_retry = vrai_envoi
        discord_notify.DISCORD_WEBHOOK_URL = vrai_url
        for k, v in anciens.items():
            if v is None:
                _os.environ.pop(k, None)
            else:
                _os.environ[k] = v
    check(code == 0 and [l for _, l in envoyes] == ["jalon j14"],
          "discord_notify annonce le jalon déposé, même pendant la pause nocturne (%s)" % [l for _, l in envoyes])

    # Le workflow passe bien le fichier aux deux étapes.
    wf = open(".github/workflows/update-feeds.yml", encoding="utf-8").read()
    robot = wf[wf.index("run: python fetch_feeds.py"):wf.index("name: Publier le résultat")]
    discord = wf[wf.index("name: Notifier Discord"):wf.index("name: Tableau du jour Discord")]
    check("JALONS_FILE:" in robot and "JALONS_FILE:" in discord,
          "le workflow transmet JALONS_FILE au robot et à Discord")

    # LA PAUSE APRÈS « SORTI » (Antoni, 18/11/2026) : « sorti » part seul, le reste du passage 3 minutes plus tard, dans le même passage, rien reporté à 01h01.
    sorti_j = {"id": "sorti", "libelle": "GTA VI est sorti", "type": "sortie", "depuis": "H-1", "articles": 3, "officiels": 1, "sujets": [], "derniers": {}}
    check(feed_store.porte_sorti([sorti_j]) and not feed_store.porte_sorti([jalon]) and not feed_store.porte_sorti([]) and not feed_store.porte_sorti(None)
          and not feed_store.porte_sorti(["pas un dict", 3]),
          "porte_sorti : vrai seulement avec le jalon « sorti »")
    check(discord_notify.PAUSE_APRES_SORTI_S == 180, "la pause après « sorti » est de 3 minutes (choix d'Antoni)")
    src_f = open("fetch_feeds.py", encoding="utf-8").read()
    corps = src_f[src_f.index("jalons_a_annoncer, jalons_envoyes = prepare_jalons("):]
    check("                                 SILENCE_NOCTURNE)" in corps and "a_notifier, SILENCE_NOCTURNE)" in corps and "passage_solitaire" not in src_f,
          "fetch_feeds ne reporte plus les articles au passage « sorti » : seule la pause nocturne (SILENCE_NOCTURNE) retient le récapitulatif et RockstarMag, sans variable intermédiaire "
          "(celle de la PR M portait le nom `silence` et écrasait le suivi des sources : panne du 21/11/2026)")
    art_off = {"title": "Annonce - Rockstar Games", "link": "https://r.example/a", "source": "Rockstar Games", "official": True, "date": "2026-11-18T23:00:30+00:00", "sources": 1}
    art_ord = {"title": "Article ordinaire - Média", "link": "https://m.example/o", "source": "Média", "official": False, "date": "2026-11-18T23:00:20+00:00", "sources": 1}
    chemin_s = _os.path.join(dossier, "jalons_sorti.json")
    chemin_n2 = _os.path.join(dossier, "nouveaux2.json")
    chemin_a = _os.path.join(dossier, "alertes.json")
    _json.dump([sorti_j], open(chemin_s, "w", encoding="utf-8"))
    _json.dump([art_ord, art_off], open(chemin_n2, "w", encoding="utf-8"))
    _json.dump([{"id": "x", "libelle": "Source A", "etat": "cassee"}], open(chemin_a, "w", encoding="utf-8"))
    cles = ("NEW_ITEMS_FILE", "PROMOTED_ITEMS_FILE", "RECAP_TOTALS_FILE", "SOURCE_ALERTS_FILE", "SEULEMENT_OFFICIELS", "JALONS_FILE", "ROCKSTARMAG_FILE")
    anciens2 = {k: _os.environ.get(k) for k in cles}
    envoyes3 = []
    vrai_sleep = discord_notify.time.sleep
    try:
        _os.environ["NEW_ITEMS_FILE"] = chemin_n2
        _os.environ["JALONS_FILE"] = chemin_s
        _os.environ["SOURCE_ALERTS_FILE"] = chemin_a
        _os.environ["SEULEMENT_OFFICIELS"] = "0"     # nuit d'exception : la pause nocturne est levée
        for k in ("PROMOTED_ITEMS_FILE", "RECAP_TOTALS_FILE", "ROCKSTARMAG_FILE"):
            _os.environ.pop(k, None)
        discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
        discord_notify.send_discord_with_retry = lambda embed, label, *a, **k: envoyes3.append((embed, label)) or True
        discord_notify.send_message = lambda officiels, *a, **k: envoyes3.append((officiels, "message")) or True
        discord_notify.send_source_alerts = lambda *a, **k: envoyes3.append((a, "alertes de sources")) or True
        discord_notify.time.sleep = lambda s: envoyes3.append((s, "pause"))
        with contextlib.redirect_stdout(io.StringIO()):
            code = discord_notify.main()
    finally:
        discord_notify.time.sleep = vrai_sleep
        discord_notify.send_discord_with_retry = vrai_envoi
        discord_notify.DISCORD_WEBHOOK_URL = vrai_url
        for k, v in anciens2.items():
            if v is None:
                _os.environ.pop(k, None)
            else:
                _os.environ[k] = v
        import importlib
        importlib.reload(discord_notify)
    etiq = [l for _, l in envoyes3]
    check(code == 0 and etiq[:3] == ["jalon sorti (ping)", "jalon sorti (V2)", "pause"] and envoyes3[2][0] == 180,
          "« sorti » (ping et V2) part d'abord, puis une pause de 180 s (%s)" % etiq)
    check("alertes de sources" in etiq[3:] and "message" in etiq[3:],
          "après la pause, le reste du passage part quand même : alertes de sources et message des articles (%s)" % etiq)
    check(etiq.count("pause") == 1, "une seule pause, pas une par message (%s)" % etiq)
    wf2 = open(".github/workflows/update-feeds.yml", encoding="utf-8").read()
    check("passage « sorti »" not in wf2 and "solitaire" not in wf2,
          "le workflow ne porte plus de règle solitaire (tableau du jour et « est reparti » se font au même passage)")


def test_couleur_du_compteur():
    """La couleur de barre suit les paliers du compteur de l'app, lus dans la page."""
    print("\n[compteur] la couleur de barre suit les paliers de l'app")
    from datetime import timedelta
    page = open("docs/index.html", encoding="utf-8").read()
    fn = page[page.index("function palierCompteur"):]
    fn = fn[:fn.index("}")]
    seuils = {}
    for expr, nom in re.findall(r'diff < ([\d \*]+)\) return "(final|urgent|soon)"', fn):
        valeur = 1
        for f in expr.split("*"):
            valeur *= int(f)
        seuils[nom] = valeur / 1000
    check(seuils == {"final": feed_store.COMPTEUR_SEUIL_FINAL_H * 3600,
                     "urgent": feed_store.COMPTEUR_SEUIL_URGENT_J * 86400,
                     "soon": feed_store.COMPTEUR_SEUIL_SOON_J * 86400},
          "les trois seuils du robot sont ceux de palierCompteur (%s)" % seuils)
    m = re.search(r"--compte-soon:(#\w+); --compte-urgent:(#\w+); --compte-final:(#\w+);", page)
    check(m and (int(m.group(1)[1:], 16), int(m.group(2)[1:], 16), int(m.group(3)[1:], 16)) ==
          (feed_store.COULEUR_COMPTEUR_SOON, feed_store.COULEUR_COMPTEUR_URGENT, feed_store.COULEUR_COMPTEUR_FINAL),
          "et les trois couleurs sont celles de la page")
    m = re.search(r"html\.apres-sortie\{\s*--accent:(#\w+);", page)
    check(m and int(m.group(1)[1:], 16) == feed_store.COULEUR_COMPTEUR_APRES,
          "le rose du jour J du robot est l'accent de html.apres-sortie dans la page (%s)" % (m.group(1) if m else "absent"))
    # Le violet des messages RockstarMag est celui du badge et des cartes RockstarMag dans la page (17/11/2026 ; il suivait l'accent bleu) : la page
    # et le robot ne doivent plus se séparer en silence.
    m = re.search(r"--violet-rm:(#[0-9a-fA-F]{6});", page)
    check(m and int(m.group(1)[1:], 16) == feed_store.COULEUR_ROCKSTARMAG,
          "la couleur des messages RockstarMag du robot est le violet des cartes RockstarMag de la page (%s)" % (m.group(1) if m else "absent"))
    sortie = feed_store.SORTIE_GTA6
    for reste, attendu, nom in (
            (timedelta(hours=feed_store.COMPTEUR_SEUIL_FINAL_H) - timedelta(seconds=1), feed_store.COULEUR_COMPTEUR_FINAL, "à une seconde des 24 h"),
            (timedelta(hours=feed_store.COMPTEUR_SEUIL_FINAL_H), feed_store.COULEUR_COMPTEUR_URGENT, "pile 24 h : urgent, comme l'app (diff < 24 h)"),
            (timedelta(days=feed_store.COMPTEUR_SEUIL_URGENT_J) - timedelta(seconds=1), feed_store.COULEUR_COMPTEUR_URGENT, "à une seconde des 7 jours"),
            (timedelta(days=feed_store.COMPTEUR_SEUIL_URGENT_J), feed_store.COULEUR_COMPTEUR_SOON, "pile 7 jours : soon"),
            (timedelta(days=feed_store.COMPTEUR_SEUIL_SOON_J) - timedelta(seconds=1), feed_store.COULEUR_COMPTEUR_SOON, "à une seconde des 30 jours"),
            (timedelta(days=feed_store.COMPTEUR_SEUIL_SOON_J), feed_store.COULEUR_COMPTEUR_NEUTRE, "pile 30 jours : le bleu neutre"),
            (timedelta(0), feed_store.COULEUR_COMPTEUR_APRES, "à l'instant de la sortie : le rose du jour J"),
            (-timedelta(days=3), feed_store.COULEUR_COMPTEUR_APRES, "après la sortie : le rose du jour J")):
        check(feed_store.couleur_compteur(sortie - reste) == attendu, nom)


def test_alerte_report_officielle():
    """L'alerte de report : étroite, limitée aux officiels, et prioritaire.

    Mesuré le 29/10/2026 : 39 titres du fil contiennent un mot de report ou de
    retard, presque tous des démentis, et aucun n'est officiel. Le détecteur
    ne retient que des articles officiels et exclut l'anglais « report(s) ».
    """
    print("\n[report] l'alerte de report, sur les officiels seulement")
    import io, contextlib, json as _json, os as _os, tempfile
    import discord_notify

    def off(titre, desc="", officiel=True):
        return {"title": titre, "description": desc, "official": officiel, "source": "Rockstar Games (officiel EN)",
                "link": "https://www.rockstargames.com/newswire/article/abc/x", "date": "2026-10-29T13:00:00+00:00"}
    for titre in ("Grand Theft Auto VI Delayed", "Grand Theft Auto VI is delayed to 2027", "An update on the GTA VI release: postponed",
                  "GTA VI pushed back", "GTA VI has a new release date", "Nouvelle date de sortie pour GTA VI",
                  "GTA VI reporté à 2027", "Le report de la sortie de GTA VI", "GTA VI repoussé"):
        check(feed_store.est_alerte_report(off(titre)), "officiel + « %s » → alerte" % titre)
    check(feed_store.est_alerte_report(off("Une annonce", desc="The release is delayed until further notice")),
          "le motif est cherché aussi dans le résumé")
    for titre in ("Take-Two Interactive Reports Results for the Second Quarter", "Grand Theft Auto VI Trailer 3",
                  "Pre-orders for Grand Theft Auto VI", "Report of the season", "GTA VI : un rapport sur la sortie"):
        check(not feed_store.est_alerte_report(off(titre)), "officiel + « %s » → pas d'alerte" % titre)
    check(not feed_store.est_alerte_report(off("Has GTA 6 been delayed again? No", officiel=False)),
          "un démenti non officiel ne déclenche rien")
    check(not feed_store.est_alerte_report(None) and not feed_store.est_alerte_report("delayed") and not feed_store.est_alerte_report({}),
          "une entrée qui n'est pas un article ne plante pas")
    check(len(feed_store.articles_report([off("GTA VI delayed"), off("Trailer 3"), off("delayed", officiel=False)])) == 1,
          "articles_report ne garde que l'officiel qui matche")

    envoyes = []
    vrai_envoi = discord_notify.send_discord_with_retry
    vrai_url = discord_notify.DISCORD_WEBHOOK_URL
    dossier = tempfile.mkdtemp()
    chemin = _os.path.join(dossier, "nouveaux.json")
    _json.dump([off("Grand Theft Auto VI Delayed", officiel=True), off("Trailer 3")], open(chemin, "w", encoding="utf-8"))
    anciens = {k: _os.environ.get(k) for k in ("NEW_ITEMS_FILE", "PROMOTED_ITEMS_FILE", "RECAP_TOTALS_FILE",
                                              "SOURCE_ALERTS_FILE", "SEULEMENT_OFFICIELS", "JALONS_FILE")}
    try:
        _os.environ["NEW_ITEMS_FILE"] = chemin
        _os.environ["SEULEMENT_OFFICIELS"] = "1"
        for k in ("PROMOTED_ITEMS_FILE", "RECAP_TOTALS_FILE", "SOURCE_ALERTS_FILE", "JALONS_FILE"):
            _os.environ.pop(k, None)
        discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
        discord_notify.send_discord_with_retry = lambda embed, label, *a, **k: envoyes.append((embed, label)) or True
        with contextlib.redirect_stdout(io.StringIO()):
            code = discord_notify.main()
    finally:
        discord_notify.send_discord_with_retry = vrai_envoi
        discord_notify.DISCORD_WEBHOOK_URL = vrai_url
        for k, v in anciens.items():
            if v is None:
                _os.environ.pop(k, None)
            else:
                _os.environ[k] = v
    etiquettes = [l for _, l in envoyes]
    check(code == 0 and etiquettes[0] == "alerte de report officielle" and len(etiquettes) == 2
          and etiquettes[1].startswith("message ⭐ Officiel"),
          "en pause nocturne, l'alerte de report part, la PREMIÈRE, puis UN message pour les deux annonces (%s)" % etiquettes)
    e = envoyes[0][0]
    check(e["title"].startswith("🚨 Report possible") and e["color"] == 0xE04F5F and "rockstargames.com" in e["url"]
          and "image" not in e and "thumbnail" not in e,
          "rouge, lien vers l'article officiel, aucune image")


def test_message_a_sections():
    """Un seul message par passage, à sections colorées (lot 3, 29/10/2026).

    Décision d'Antoni : officiel, actu majeure et autres articles tiennent
    dans UN message, sous une ligne d'aperçu, avec cinq liens au plus par
    section, un pied à compte à rebours vivant et aucune image.
    """
    print("\n[message] un seul message à sections")
    import io, contextlib, re, json as _json, os as _os
    from datetime import timedelta
    import discord_notify, fetch_feeds, merge_feed

    envoyes = []
    vrai_envoi, vrai_url = discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL
    repli_vus = []
    discord_notify.send_discord_with_retry = lambda charge, label, *a, **k: (envoyes.append(charge), repli_vus.append(k.get("repli"))) and True
    discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
    base = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)

    def art(n, off=False, sources=1, titre=None):
        a = {"title": titre or f"Article {n}", "link": f"https://m.example/{n}", "source": "Média",
             "official": off, "date": (base - timedelta(minutes=n)).isoformat()}
        if sources > 1:
            a["extraSources"] = [{"source": f"S{k}", "link": f"https://s{k}.example/{n}"} for k in range(sources - 1)]
        return a

    def envoie(officiels=(), autres=0, majeurs=0, totaux=None, content="🎮 test", maintenant=base, **kw):
        lot = list(officiels) + [art(100 + k, sources=4) for k in range(majeurs)] + [art(200 + k) for k in range(autres)]
        envoyes.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            discord_notify.send_message(list(officiels), feed_store.apercus_recap(lot), totaux, majeurs, content,
                                        maintenant=maintenant, **kw)
        return envoyes[0] if envoyes else None

    try:
        m = envoie(officiels=[art(1, off=True)], autres=3, majeurs=1, totaux=(5, 1, 4))
        check(len(envoyes) == 1, "un seul message par passage")
        check(set(m) == {"username", "content", "embeds", "components"}, "forme : expéditeur, aperçu, cartes, bouton (%s)" % sorted(m))
        titres = [e["title"] for e in m["embeds"]]
        check(titres == ["⭐ Officiel · 1", "🚨 Actu majeure · 1", "🎮 Les autres · 3"],
              "trois sections dans l'ordre d'importance, chacune avec son total (%s)" % titres)
        check(m["embeds"][0]["color"] == discord_notify.COULEUR_OFFICIEL
              and m["embeds"][1]["color"] == discord_notify.COULEUR_MAJEURE
              and m["embeds"][2]["color"] == discord_notify.COULEUR_AUTRES == 0x9AA7B4,
              "orange du logo Rockstar pour l'officiel, rouge majeur, gris de l'onglet « Autres » pour les autres")
        check(all(k not in e for e in m["embeds"] for k in ("image", "thumbnail", "video")),
              "aucune image, aucune vignette")
        liens = [re.findall(r"\]\(<([^>]+)>\)", e["description"]) for e in m["embeds"]]
        tous = [l for ls in liens for l in ls]
        check(len(tous) == len(set(tous)) == 5, "un article n'apparaît que dans UNE section (%d liens, %d distincts)"
              % (len(tous), len(set(tous))))
        check(m["username"] == "⭐ Rockstar", "expéditeur : la plus forte catégorie présente (%s)" % m["username"])
        check(envoie(autres=2, majeurs=1, totaux=(3, 0, 4))["username"] == "🚨 Actu majeure"
              and envoie(autres=2, totaux=(2, 0, 1))["username"] == "🎮 GTA6_WATCH",
              "puis l'actu majeure, puis le nom du site")
        check(envoie(autres=2, totaux=(2, 0, 4))["username"] == "🚨 Actu majeure",
              "un sommet majeur sans article majeur à citer garde quand même l'expéditeur 🚨")

        # Une section vide n'existe pas.
        m = envoie(autres=2, totaux=(2, 0, 1))
        check([e["title"] for e in m["embeds"]] == ["🎮 Les autres · 2"], "sans officiel ni majeur : une seule section")

        # Cinq liens au plus, et le compte exact de ce qui reste.
        for total in (0, 1, 5, 6, 11, 32):
            if total == 0:
                continue
            m = envoie(autres=total, totaux=(total, 0, 1))
            d = m["embeds"][0]["description"]
            listes = d.count("](<")
            reste = re.search(r"\+ (\d+) autres? dans l'app", d)
            check(listes == min(total, 5) and (int(reste.group(1)) if reste else 0) == max(0, total - 5)
                  and m["embeds"][0]["title"].endswith(f"· {total}"),
                  f"{total} articles : {listes} liens et « + {reste.group(1) if reste else 0} » (total {total})")
        check("autres dans l'app" not in envoie(autres=5, totaux=(5, 0, 1))["embeds"][0]["description"],
              "cinq sur cinq : pas de « + 0 autres »")

        # Le plafond de la section vaut aussi quand on lui donne PLUS que cinq articles.
        sec = discord_notify.nouvelle_section("autres", "🎮 Les autres", 1,
                                              feed_store.apercus_assainis([feed_store.apercu_de(art(300 + k)) for k in range(9)], 9), 9)
        check(len(sec["lignes"]) == 5 == discord_notify.LIGNES_PAR_SECTION and sec["total"] == 9,
              "une section ne montre jamais plus de cinq lignes, même si on lui en donne neuf")

        # L'aperçu est le texte du push, une seule fois écrit.
        c = feed_store.libelle_recap_depuis_comptes(5, 1, 4)
        check(envoie(autres=1, totaux=(5, 1, 4), content=c)["content"] == c, "la ligne d'aperçu est le titre du push")
        check(len(envoie(autres=1, totaux=(1, 0, 1), content="x" * 5000)["content"]) <= 2000,
              "elle ne dépasse jamais 2 000 caractères")

        # Le pied : compte à rebours vivant, ou « sorti ».
        sortie = feed_store.SORTIE_GTA6
        balise = f"<t:{int(sortie.timestamp())}:R>"
        avant = envoie(autres=1, totaux=(1, 0, 1), maintenant=sortie - timedelta(days=3))["embeds"][-1]["description"]
        apres = envoie(officiels=[art(1, off=True)], totaux=(1, 1, 1), maintenant=sortie + timedelta(days=2))["embeds"][-1]["description"]
        check(f"⏳ Sortie {balise}" in avant and "Sorti" not in avant.replace("Sortie", ""),
              "avant la sortie : « ⏳ Sortie » et une balise de temps (pas un nombre figé)")
        check(f"Sorti {balise}" in apres and "⏳" not in apres, "après : « Sorti » avec la même balise")
        check("Ouvrir GTA6_WATCH" not in avant and avant.rstrip().endswith(balise),
              "le pied ne porte que le compte à rebours : le lien est un BOUTON")
        m = envoie(autres=1, totaux=(1, 0, 1))
        bouton = m["components"][0]["components"]
        check(len(m["components"]) == 1 and len(bouton) == 1 and bouton[0]["type"] == 2 and bouton[0]["style"] == 5
              and bouton[0]["url"] == discord_notify.SITE_URL and "custom_id" not in bouton[0],
              "un bouton de style lien « Ouvrir GTA6_WATCH » sous le message")
        repli = repli_vus[-1]
        check(repli is not None and "components" not in repli and repli["content"] == m["content"]
              and repli["embeds"][-1]["description"].rstrip().endswith(f"[Ouvrir GTA6_WATCH]({discord_notify.SITE_URL})"),
              "le repli est le même message, sans bouton, avec le lien en texte")

        # Après la sortie, « Les autres » RESTE dans le message : Antoni ne veut
        # pas perdre les messages ordinaires (03/11/2026).
        m = envoie(officiels=[art(1, off=True)], autres=4, majeurs=1, totaux=(6, 1, 4), maintenant=sortie + timedelta(days=1))
        check([e["title"] for e in m["embeds"]] == ["⭐ Officiel · 1", "🚨 Actu majeure · 1", "🎮 Les autres · 4"],
              "après la sortie : la section « Les autres » est toujours là (%s)" % [e["title"] for e in m["embeds"]])
        m = envoie(autres=4, totaux=(4, 0, 1), maintenant=sortie + timedelta(days=1))
        check([e["title"] for e in m["embeds"]] == ["🎮 Les autres · 4"] and "Sorti" in m["embeds"][-1]["description"],
              "et un message ordinaire part seul après la sortie, avec « Sorti » au pied")

        # Rien à citer : le message reste vrai (ligne d'aperçu + lien).
        m = envoie(totaux=(12, 0, 1), content="🎮 12 nouveaux articles GTA 6")
        check(m["content"].startswith("🎮 12") and len(m["embeds"]) == 1 and "<t:" in m["embeds"][0]["description"]
              and m["components"][0]["components"][0]["url"] == discord_notify.SITE_URL,
              "sans aperçu à citer, le message porte les comptes, le compte à rebours et le bouton")

        # Le garde-fou des 6 000 caractères.
        long = "mot " * 80
        def gros(n, off=False, sources=1):
            a = art(n, off=off, sources=sources, titre=long)
            a["link"] = "https://m.example/" + "x" * 330 + str(n)
            return a
        lot = ([gros(1000 + k, off=True) for k in range(5)] + [gros(2000 + k, sources=4) for k in range(5)]
               + [gros(3000 + k) for k in range(5)])
        envoyes.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            discord_notify.send_message(lot[:5], feed_store.apercus_recap(lot), (15, 5, 4), 5, "🎮 15 nouveaux", maintenant=base)
        m = envoyes[0]
        taille = sum(len(e.get("title", "")) + len(e.get("description", "")) for e in m["embeds"])
        brut = [discord_notify.rend_section(sec) for sec in (
            discord_notify.nouvelle_section("officiel", "⭐ Officiel", 1, feed_store.apercus_recap(lot[:5]), 5),
            discord_notify.nouvelle_section("majeure", "🚨 Actu majeure", 1, [a for a in feed_store.apercus_recap(lot) if feed_store.categorie_apercu(a) == "majeur"], 5),
            discord_notify.nouvelle_section("autres", "🎮 Les autres", 1, [a for a in feed_store.apercus_recap(lot) if feed_store.categorie_apercu(a) == "autre"], 5))]
        check(sum(len(e["title"]) + len(e["description"]) for e in brut) > 6000,
              "le cas de test dépasse bien 6 000 caractères avant la coupe (sinon il ne prouve rien)")
        check(taille + len(m["content"]) <= discord_notify.CARTES_MAX_CARACTERES < 6000,
              "après la coupe, les cartes restent sous la limite de Discord (%d)" % taille)
        check(m["embeds"][0]["description"].count("](<") == 5 and m["embeds"][0]["title"].endswith("· 5"),
              "la coupe n'enlève JAMAIS une annonce officielle")
        par_titre = {e["title"].split(" · ")[0]: e for e in m["embeds"]}
        autres_c, majeur_c = par_titre.get("🎮 Les autres"), par_titre.get("🚨 Actu majeure")
        check(autres_c is None or autres_c["description"].count("](<") < 5,
              "la coupe commence par « Les autres »")
        check(majeur_c is None or majeur_c["description"].count("](<") == 5 or autres_c is None,
              "et n'entame l'actu majeure qu'une fois « Les autres » épuisée")
        check(all(e["title"].endswith("· 5") for e in m["embeds"]),
              "le total du titre reste juste après la coupe (« + N » grossit à la place)")
    finally:
        discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL = vrai_envoi, vrai_url

    # La nuit : seule la section ⭐, seule dans son message.
    dossier = tempfile.mkdtemp()
    chemin = _os.path.join(dossier, "n.json")
    _json.dump([art(1, off=True), art(2), art(3, sources=4)], open(chemin, "w", encoding="utf-8"))
    anciens = {k: _os.environ.get(k) for k in ("NEW_ITEMS_FILE", "RECAP_TOTALS_FILE", "SEULEMENT_OFFICIELS",
                                              "PROMOTED_ITEMS_FILE", "SOURCE_ALERTS_FILE", "JALONS_FILE")}
    try:
        _os.environ.update(NEW_ITEMS_FILE=chemin, SEULEMENT_OFFICIELS="1")
        for k in ("RECAP_TOTALS_FILE", "PROMOTED_ITEMS_FILE", "SOURCE_ALERTS_FILE", "JALONS_FILE"):
            _os.environ.pop(k, None)
        discord_notify.send_discord_with_retry = lambda charge, label, *a, **k: envoyes.append(charge) or True
        discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
        envoyes.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            discord_notify.main()
    finally:
        discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL = vrai_envoi, vrai_url
        for k, v in anciens.items():
            if v is None:
                _os.environ.pop(k, None)
            else:
                _os.environ[k] = v
    check(len(envoyes) == 1 and [e["title"] for e in envoyes[0]["embeds"]] == ["⭐ Officiel · 1"]
          and envoyes[0]["content"] == feed_store.libelle_officiels(1) and envoyes[0]["username"] == "⭐ Rockstar",
          "la nuit : un message, la seule section ⭐, sans « Les autres » ni actu majeure")
    check(feed_store.libelle_officiels(1) == "⭐ 1 annonce officielle Rockstar"
          and feed_store.libelle_officiels(3) == "⭐ 3 annonces officielles Rockstar", "pluriels du titre officiel")

    # Envoi réel : un embed seul est enveloppé, un message complet part tel quel.
    vus = []
    vrai_post = discord_notify.requests.post
    parametres = []
    discord_notify.requests.post = lambda url, json=None, params=None, timeout=0: (vus.append(json), parametres.append(params), types.SimpleNamespace(status_code=204, text=""))[2]
    discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
    try:
        discord_notify.send_discord_with_retry({"title": "t"}, "x")
        discord_notify.send_discord_with_retry({"username": "u", "content": "c", "embeds": [{"title": "t"}]}, "y")
        discord_notify.send_discord_with_retry({"content": "b", "embeds": [], "components": discord_notify.boutons_app()}, "z")
    finally:
        discord_notify.requests.post = vrai_post
        discord_notify.DISCORD_WEBHOOK_URL = vrai_url
    # (17/11/2026 : chaque message part avec l'avatar du VI et le pied de message ; le reste est inchangé.)
    check(vus[0]["embeds"][0]["title"] == "t" and set(vus[0]) == {"embeds", "avatar_url"} and vus[1].get("username") == "u" and vus[1].get("content") == "c",
          "un embed seul est enveloppé comme avant, un message complet part tel quel (avec l'avatar du VI en plus)")
    check(parametres == [None, None, {"with_components": "true"}],
          "le paramètre with_components n'est demandé que pour un message à boutons (%s)" % parametres)

    # Le repli : un refus définitif des boutons renvoie le même message sans eux.
    reponses = [types.SimpleNamespace(status_code=400, text='{"code": 50035}'), types.SimpleNamespace(status_code=204, text="")]
    envois = []
    discord_notify.requests.post = lambda url, json=None, params=None, timeout=0: (envois.append((json, params)), reponses[len(envois) - 1])[1]
    discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            ok = discord_notify.send_discord_with_retry({"content": "c", "embeds": [], "components": discord_notify.boutons_app()}, "bouton",
                                                        repli={"content": "c", "embeds": [{"description": "lien texte"}]})
            del envois[:]
            reponses[:] = [types.SimpleNamespace(status_code=400, text="")]
            sans_repli = discord_notify.send_discord_with_retry({"content": "c", "embeds": []}, "sans repli")
    finally:
        discord_notify.requests.post = vrai_post
        discord_notify.DISCORD_WEBHOOK_URL = vrai_url
    check(ok is True, "après un refus des boutons, le message part quand même")
    check(sans_repli is False and len(envois) == 1, "sans repli, un refus définitif reste un échec, sans nouvel essai")

    # Les compteurs du robot : le « + N » de l'actu majeure est juste.
    check(feed_store.compte_majeurs([art(1, sources=4), art(1, sources=4), art(2, off=True, sources=4), art(3), art(4, sources=3)]) == 2,
          "compte_majeurs : dédoublonné sur le lien, sans les officiels ni les articles à une source")
    deposes = []
    with contextlib.redirect_stdout(io.StringIO()):
        suite = fetch_feeds.reporte_ou_annonce(fetch_feeds.attente_vide(), [art(1, sources=4), art(2)], [art(1, sources=4)], 0, 4,
                                               True, depose=deposes.append)
        suite = fetch_feeds.reporte_ou_annonce(suite, [art(5, sources=3)], [], 0, 3, True, depose=deposes.append)
        fetch_feeds.reporte_ou_annonce(suite, [], [], 0, 1, False, depose=deposes.append)
    check(suite["majeurs"] == 2 and deposes and deposes[0]["majeurs"] == 2,
          "le robot cumule le nombre d'actus majeures de la nuit et le dépose (%s)" % (suite["majeurs"],))
    fusion, _, _ = merge_feed.merge_feeds({"items": [], "attente_recap": {"articles": 1, "majeurs": 4}},
                                          {"items": [], "attente_recap": {"articles": 1, "majeurs": 2}})
    check(fusion["attente_recap"].get("majeurs") == 4, "après un conflit de push, le plus élevé l'emporte")
    _os.environ["RECAP_TOTALS_FILE"] = _os.path.join(dossier, "t.json")
    try:
        _json.dump({"articles": 3, "majeurs": 2}, open(_os.environ["RECAP_TOTALS_FILE"], "w"))
        lu = feed_store.lire_majeurs_recap()
        _json.dump({"articles": 3, "majeurs": "x"}, open(_os.environ["RECAP_TOTALS_FILE"], "w"))
        abime = feed_store.lire_majeurs_recap()
        _os.remove(_os.environ["RECAP_TOTALS_FILE"])
        absent = feed_store.lire_majeurs_recap()
    finally:
        _os.environ.pop("RECAP_TOTALS_FILE", None)
    check(lu == 2 and abime is None and absent is None, "lecture du compte : valeur saine, valeur abîmée et fichier absent")


def test_detail_des_officiels():
    """Le détail d'une annonce officielle dans le message (lot 4, 03/11/2026).

    Type lu sur le domaine du lien, heure de publication, annonces avant
    boutique, fusion des deux langues d'un même article du Newswire.
    """
    print("\n[officiel] type, heure, ordre et fusion FR/EN")
    import io, contextlib
    import discord_notify

    # ---- le type vient du domaine du lien, jamais du nom du flux ----
    attendu = {
        "https://www.rockstargames.com/newswire/article/abc123/x": ("📰", "Newswire", False),
        "https://www.rockstargames.com/fr/newswire/article/abc123/x": ("📰", "Newswire", False),
        "https://www.youtube.com/watch?v=tJbzMqJGH4k": ("🎬", "Vidéo", False),
        "https://youtu.be/tJbzMqJGH4k": ("🎬", "Vidéo", False),
        "https://www.rockstargames.com/videos/rk721912": ("🎬", "Vidéo", False),
        "https://support.rockstargames.com/articles/4Qf/x": ("🛠", "Assistance", False),
        "https://ir.take2games.com/news-releases/x": ("📈", "Investisseurs Take-Two", False),
        "https://store.rockstargames.com/merchandise/buy-x": ("🛍", "Boutique", True),
        "http://store.rockstargames.com/fr/merchandise/buy-x": ("🛍", "Boutique", True),
        "https://www.rockstargames.com/VI/music": ("⭐", "Officiel", False),
        "https://exemple.test/inconnu": ("⭐", "Officiel", False),
        "": ("⭐", "Officiel", False),
        "pas un lien": ("⭐", "Officiel", False),
    }
    for lien, voulu in attendu.items():
        check(feed_store.type_officiel(lien) == voulu, "type de %r → %s" % (lien, voulu[1]))
    check(feed_store.type_officiel(None) == ("⭐", "Officiel", False), "un lien absent ne plante pas")
    check(feed_store.type_officiel("https://store.rockstargames.com.pirate.test/x")[1] == "Officiel",
          "un domaine qui COMMENCE comme la boutique n'est pas la boutique")
    check(feed_store.id_newswire("https://www.rockstargames.com/fr/newswire/article/759875393o5253/x") == "759875393o5253"
          and feed_store.id_newswire("https://www.rockstargames.com/newswire/article/759875393o5253/y") == "759875393o5253"
          and feed_store.id_newswire("https://www.rockstargames.com/VI/music") is None
          and feed_store.id_newswire(None) is None,
          "l'identifiant du Newswire est le même en FR et en EN, absent ailleurs")

    maintenant = datetime(2026, 11, 2, 12, 5, tzinfo=timezone.utc)
    def off(titre, lien, date="2026-11-02T12:00:00+00:00", source="Rockstar Games (officiel EN)"):
        return {"title": titre, "link": lien, "date": date, "source": source, "official": True}
    en = off("The Album arrives - Rockstar Games", "https://www.rockstargames.com/newswire/article/id1/the-album",
             "2026-11-02T11:50:00+00:00")
    fr = off("L'album arrive - Rockstar Games", "https://www.rockstargames.com/fr/newswire/article/id1/l-album",
             "2026-11-02T11:55:00+00:00", "Rockstar Games (officiel FR)")

    # ---- fusion EN/FR ----
    r = feed_store.officiels_du_message([en, fr], maintenant)
    check(len(r) == 1 and r[0]["title"].startswith("L'album") and "/fr/" in r[0]["link"]
          and r[0]["autre_lien"] == en["link"] and r[0]["autre_langue"] == "EN",
          "le même identifiant dans le même passage : UNE ligne, au titre français, avec le lien anglais")
    check(feed_store.officiels_du_message([fr, en], maintenant)[0]["title"].startswith("L'album"),
          "l'ordre d'arrivée n'y change rien")
    check(r[0]["instant"] == datetime(2026, 11, 2, 11, 50, tzinfo=timezone.utc),
          "l'heure est celle de la PREMIÈRE publication des deux")
    autre = off("Autre", "https://www.rockstargames.com/newswire/article/id2/autre")
    check(len(feed_store.officiels_du_message([en, autre], maintenant)) == 2,
          "des identifiants différents ne fusionnent jamais")
    sans_id_a = off("Même titre", "https://www.rockstargames.com/VI/a")
    sans_id_b = off("Même titre", "https://www.rockstargames.com/VI/b")
    check(len(feed_store.officiels_du_message([sans_id_a, sans_id_b], maintenant)) == 2,
          "sans identifiant, jamais de fusion, même titre")
    en2 = dict(en, source="Google News (EN)")
    check(len(feed_store.officiels_du_message([en, en2], maintenant)) == 1
          and feed_store.officiels_du_message([en, en2], maintenant)[0]["autre_lien"] == "",
          "deux copies de la même langue : une ligne, pas de second lien")

    # ---- ordre : les annonces avant la boutique, chacune par date décroissante ----
    def boutique(n):
        return off("Produit %d" % n, "https://store.rockstargames.com/merchandise/p%d" % n,
                   "2026-11-02T11:%02d:00+00:00" % (50 - n))
    vieille = off("Vieille annonce", "https://www.rockstargames.com/newswire/article/idv/v", "2026-10-01T10:00:00+00:00")
    recente = off("Annonce récente", "https://www.rockstargames.com/newswire/article/idr/r", "2026-11-02T10:00:00+00:00")
    lot = [boutique(1), boutique(2), vieille, boutique(3), recente]
    titres = [a["title"] for a in feed_store.officiels_du_message(lot, maintenant)]
    check(titres == ["Annonce récente", "Vieille annonce", "Produit 1", "Produit 2", "Produit 3"],
          "annonces d'abord, boutique ensuite, par date décroissante : %s" % titres)

    # ---- heure : seulement une vraie date de publication ----
    premiere_vue = off("Sans date", "https://www.rockstargames.com/VI/x", "2026-11-02T12:04:00.123456+00:00")
    futur = off("Futur", "https://www.rockstargames.com/VI/y", "2026-11-03T12:00:00+00:00")
    rr = {a["title"]: a for a in feed_store.officiels_du_message([premiere_vue, futur, recente], maintenant)}
    check(rr["Sans date"]["instant"] is None and rr["Futur"]["instant"] is None and rr["Annonce récente"]["instant"],
          "pas d'heure quand la date est une « première vue » ou dans le futur")
    check(rr["Annonce récente"]["heure"] == "11:00",
          "10:00 UTC le 02/11 = 11:00 à Paris (UTC+1 depuis le 25/10) : %s" % rr["Annonce récente"]["heure"])
    ete = feed_store.officiels_du_message([off("Été", "https://www.rockstargames.com/VI/e", "2026-10-20T12:00:00+00:00")],
                                          datetime(2026, 10, 20, 12, 30, tzinfo=timezone.utc))
    check(ete[0]["heure"] == "14:00", "et 12:00 UTC le 20/10 = 14:00 (UTC+2 avant le changement d'heure)")

    # ---- la ligne ----
    ligne = discord_notify.ligne_officiel(r[0])
    haut, bas = ligne.split("\n")
    check(haut.startswith("📰 [L'album arrive](<https://www.rockstargames.com/fr/newswire/")
          and haut.endswith("· [EN](<%s>)" % en["link"]),
          "première ligne : marqueur, titre français cliquable (média retiré), lien anglais : %s" % haut)
    ts = int(r[0]["instant"].timestamp())
    check(bas == "-# Newswire · <t:%d:R> · 12:50" % ts,
          "seconde ligne en petit texte gris : type, balise de temps vivante, heure exacte (%s)" % bas)
    sans = discord_notify.ligne_officiel(feed_store.officiels_du_message([premiere_vue], maintenant)[0])
    check("<t:" not in sans and sans.endswith("\n-# Officiel"), "sans vraie date : le type seul, pas d'heure inventée")
    dur = discord_notify.ligne_officiel({"title": "GTA *VI* [teaser]", "link": "https://x.test/(a b)", "marqueur": "⭐",
                                         "libelle": "Officiel"})
    check("\\*VI\\*" in dur and "](<" not in dur, "Markdown échappé, lien impossible à écrire retiré")
    check(discord_notify.ligne_officiel({"title": "", "link": "https://x.test/"}) == "", "un titre vide ne donne aucune ligne")

    # ---- dans le message ----
    envoyes = []
    vrai_envoi, vrai_url = discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL
    discord_notify.send_discord_with_retry = lambda charge, label, *a, **k: envoyes.append(charge) or True
    discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            discord_notify.send_message([en, fr] + [boutique(n) for n in range(1, 9)], [], None, 0, "x", maintenant=maintenant)
    finally:
        discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL = vrai_envoi, vrai_url
    carte = envoyes[0]["embeds"][0]
    check(carte["title"] == "⭐ Officiel · 9", "la section compte les ANNONCES (une paire FR/EN = une) : %s" % carte["title"])
    check(carte["description"].count("](<") == 5 + 1 and "+ 4 autres dans l'app" in carte["description"],
          "cinq annonces listées (la paire a deux liens) et « + 4 »")
    check(carte["description"].index("L'album arrive") < carte["description"].index("Produit 1"),
          "l'annonce passe devant la boutique")
    nuit_titre = feed_store.libelle_officiels(len(feed_store.officiels_du_message([en, fr])))
    check(nuit_titre == "⭐ 1 annonce officielle Rockstar", "le titre de la nuit compte aussi une paire pour une")


def test_section_rockstarmag():
    """La section RockstarMag du message (lot 5, 03/11/2026)."""
    print("\n[rockstarmag] une section, un repère par liens déjà annoncés")
    import io, contextlib, json as _json, os as _os, re
    import discord_notify, merge_feed

    maintenant = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
    def mag(n, heures=1, titre=None, desc="", lien=None, rm=True):
        return {"title": titre or f"Article {n}", "link": lien or f"https://www.rockstarmag.fr/a{n}",
                "description": desc, "source": "RockstarMag", "rockstarmag": rm,
                "date": (maintenant - timedelta(hours=heures)).isoformat()}

    # ---- le choix des articles ----
    deja = ["https://www.rockstarmag.fr/a1?utm_source=x"]
    lot = [mag(1), mag(2, 5), mag(3, 49), mag(4, rm=False), mag(5, 0.5), mag(6, -3), mag(2, 5)]
    titres = [a["title"] for a in feed_store.articles_rockstarmag(lot, deja, maintenant)]
    check(titres == ["Article 5", "Article 2"],
          "récents (48 h), jamais envoyés (lien comparé après canonical_link), pas de doublon, pas de futur, "
          "le plus récent d'abord : %s" % titres)
    check(feed_store.articles_rockstarmag(lot, [a["link"] for a in lot], maintenant) == [],
          "une relance à la main ne renvoie rien")
    check(feed_store.articles_rockstarmag([{"rockstarmag": True, "title": "", "link": "x", "date": maintenant.isoformat()}], [], maintenant) == [],
          "un article sans titre n'est pas cité")

    # ---- le repère ----
    sans_cle = {"items": []}
    a, retenus = feed_store.prepare_rockstarmag(sans_cle, [mag(1, 30), mag(2, 20), mag(3, 0.5)], [mag(3, 0.5)], False, maintenant)
    check([x["title"] for x in a] == ["Article 3"] and len(retenus) == 3,
          "premier passage (clé absente) : l'existant est retenu sans être annoncé, l'article du passage est annoncé : %s"
          % [x["title"] for x in a])
    stocke = {"rockstarmag_envoyes": retenus}
    a2, retenus2 = feed_store.prepare_rockstarmag(stocke, [mag(1, 30), mag(2, 20), mag(3, 0.5)], [], False, maintenant)
    check(a2 == [] and retenus2 == retenus, "relancé : rien de nouveau, l'état est conservé")
    # Un article PUBLIÉ avant le dernier envoi mais TROUVÉ après : il part quand même.
    tard = mag(9, 10)
    a3, retenus3 = feed_store.prepare_rockstarmag(stocke, [mag(3, 0.5), tard], [tard], False, maintenant)
    check([x["title"] for x in a3] == ["Article 9"] and retenus3[-1] == tard["link"],
          "un article trouvé en retard (publié avant le dernier envoyé) est quand même annoncé")
    a4, retenus4 = feed_store.prepare_rockstarmag(stocke, [mag(7, 2)], [mag(7, 2)], True, maintenant)
    check(a4 == [] and retenus4 == retenus, "la nuit : rien n'est annoncé NI retenu, tout attend 5 h")
    a5, _ = feed_store.prepare_rockstarmag(stocke, [mag(7, 2)], [], False, maintenant)
    check([x["title"] for x in a5] == ["Article 7"], "et à 5 h l'article de la nuit sort, même s'il n'est plus « nouveau »")
    beaucoup = {"rockstarmag_envoyes": ["https://www.rockstarmag.fr/vieux%d" % n for n in range(60)]}
    _, r = feed_store.prepare_rockstarmag(beaucoup, [mag(8, 1)], [mag(8, 1)], False, maintenant)
    check(len(r) == feed_store.ROCKSTARMAG_ENVOYES_MAX == 50 and r[-1].endswith("/a8") and "vieux0" not in " ".join(r),
          "la liste retenue est bornée à 50, les plus récents gardés")
    check(feed_store.rockstarmag_envoyes_lus({"rockstarmag_envoyes": ["a", "a", 3, None, ""]}) == ["a"]
          and feed_store.rockstarmag_envoyes_lus({}) is None and feed_store.rockstarmag_envoyes_lus(None) is None
          and feed_store.rockstarmag_envoyes_lus({"rockstarmag_envoyes": "x"}) is None,
          "l'état lu est assaini ; une clé absente se distingue d'une liste vide")
    check(set(feed_store.apercu_rockstarmag(mag(1))) == {"title", "link", "description", "date"},
          "ce qui est déposé pour Discord se limite à quatre champs")

    # ---- fusion après conflit ----
    f, _, _ = merge_feed.merge_feeds({"items": [], "rockstarmag_envoyes": ["a", "b"]},
                                     {"items": [], "rockstarmag_envoyes": ["b", "c"]})
    check(f["rockstarmag_envoyes"] == ["a", "b", "c"], "la fusion fait l'UNION des liens annoncés : %s" % f["rockstarmag_envoyes"])
    f, _, _ = merge_feed.merge_feeds({"items": [], "rockstarmag_envoyes": [str(n) for n in range(40)]},
                                     {"items": [], "rockstarmag_envoyes": [str(n) for n in range(40, 80)]})
    check(len(f["rockstarmag_envoyes"]) == 50 and f["rockstarmag_envoyes"][-1] == "79", "et reste bornée à 50")

    # ---- les lignes ----
    check(feed_store.marqueur_rockstarmag("https://www.youtube.com/watch?v=x") == "🎬"
          and feed_store.marqueur_rockstarmag("https://youtu.be/x") == "🎬"
          and feed_store.marqueur_rockstarmag("https://www.rockstarmag.fr/a") == "📰"
          and feed_store.marqueur_rockstarmag("https://youtube.com.exemple.test/x") == "📰"
          and feed_store.marqueur_rockstarmag("https://notyoutube.com/x") == "📰"
          and feed_store.marqueur_rockstarmag(None) == "📰",
          "🎬 seulement pour YouTube, 📰 sinon")
    lignes = discord_notify.lignes_rockstarmag([
        mag(1, titre="Sans résumé"),
        mag(2, titre="Avec résumé", desc="<p>Un très long résumé " + "mot " * 80 + "</p>", lien="https://www.youtube.com/watch?v=z"),
        mag(3, titre="Autre avec résumé", desc="Un second résumé")])
    check(lignes[0].startswith("📰 [Sans résumé](<") and "\n" not in lignes[0], "sans résumé : une ligne, pas d'extrait")
    check(lignes[1].startswith("🎬 [Avec résumé](<") and "\n*" in lignes[1], "la vidéo a son 🎬 et l'extrait du premier article qui en a un")
    extrait = lignes[1].split("\n*")[1].rstrip("*")
    check(len(extrait) <= feed_store.ROCKSTARMAG_EXTRAIT_MAX + 1 and extrait.endswith("…") and "<p>" not in extrait,
          "l'extrait est nettoyé et borné à %d (%d)" % (feed_store.ROCKSTARMAG_EXTRAIT_MAX, len(extrait)))
    check("\n" not in lignes[2], "un seul extrait par section")
    check(discord_notify.lignes_rockstarmag([mag(1, titre="Même titre", desc="Même titre")])[0].count("\n") == 0,
          "un résumé qui répète le titre ne fait pas d'extrait")

    # ---- dans le message ----
    envoyes = []
    vrai_envoi, vrai_url = discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL
    discord_notify.send_discord_with_retry = lambda charge, label, *a, **k: envoyes.append(charge) or True
    discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
    try:
        def envoie(**kw):
            envoyes.clear()
            with contextlib.redirect_stdout(io.StringIO()):
                discord_notify.send_message(kw.pop("officiels", []), kw.pop("apercus", []), kw.pop("totaux", None),
                                            kw.pop("majeurs", 0), kw.pop("content", "🎮 test"), maintenant=maintenant, **kw)
            return envoyes[0]
        autre = feed_store.apercu_de({"title": "Ordinaire", "link": "https://m.example/o", "source": "M", "date": maintenant.isoformat()})
        m = envoie(apercus=[autre], totaux=(3, 0, 1), rockstarmag=[mag(1), mag(2)])
        titres = [e["title"] for e in m["embeds"]]
        check(titres == ["📰 RockstarMag · 2", "🎮 Les autres · 1"], "section entre l'actu majeure et « Les autres » : %s" % titres)
        check(m["embeds"][0]["color"] == feed_store.COULEUR_ROCKSTARMAG == 0x8488E7, "couleur violette de RockstarMag")
        check(m["username"] == "📰 RockstarMag" and m["content"].endswith("· 📰 2 RockstarMag"),
              "expéditeur et ligne d'aperçu (%s / %s)" % (m["username"], m["content"]))
        check(envoie(totaux=None, content="", rockstarmag=[mag(1)])["content"] == "📰 1 RockstarMag",
              "sans autre chose à dire, la ligne d'aperçu ne porte que RockstarMag")
        # un article n'est donné qu'une fois
        doublon = feed_store.apercu_de(mag(1))
        m = envoie(apercus=[doublon, autre], totaux=(2, 0, 1), rockstarmag=[mag(1)])
        liens = re.findall(r"\]\(<([^>]+)>\)", " ".join(e["description"] for e in m["embeds"]))
        check(len(liens) == len(set(liens)) == 2, "un article RockstarMag n'est pas répété dans « Les autres » (%s)" % liens)
        maj = feed_store.apercu_de(dict(mag(1), extraSources=[{"source": "a"}, {"source": "b"}]))
        m = envoie(apercus=[maj], totaux=(1, 0, 3), majeurs=1, rockstarmag=[mag(1), mag(2)])
        check([e["title"] for e in m["embeds"]][:2] == ["🚨 Actu majeure · 1", "📰 RockstarMag · 1"],
              "un article déjà cité dans l'actu majeure n'est pas répété dans RockstarMag : %s" % [e["title"] for e in m["embeds"]])
        o = {"title": "Officielle", "link": "https://www.rockstarmag.fr/a1", "date": maintenant.isoformat(), "official": True}
        m = envoie(officiels=[o], totaux=(1, 1, 1), rockstarmag=[mag(1)])
        check(all("RockstarMag" not in e["title"] for e in m["embeds"]) and m["username"] == "⭐ Rockstar",
              "ni répété depuis une annonce officielle, et l'expéditeur reste ⭐")
        m = envoie(totaux=(9, 0, 1), rockstarmag=[mag(n) for n in range(8)])
        d = m["embeds"][0]
        check(d["title"] == "📰 RockstarMag · 8" and d["description"].count("](<") == 5 and "+ 3 autres dans l'app" in d["description"],
              "cinq liens au plus et le compte exact du reste")
        # Ordre de coupe sous la limite de 6 000 caractères : autres, RockstarMag, majeure, jamais l'officiel.
        def sec(nom, k):
            return {"nom": nom, "entete": nom, "couleur": 1, "lignes": ["x" * 400] * 5, "total": 5}
        sections = [sec(discord_notify.SECTION_OFFICIEL, 0), sec(discord_notify.SECTION_MAJEURE, 0),
                    sec(discord_notify.SECTION_ROCKSTARMAG, 0), sec(discord_notify.SECTION_AUTRES, 0)]
        cartes, coupees = discord_notify.compose_message(sections, "c", "pied")
        taille = sum(len(e["title"]) + len(e["description"]) for e in cartes)
        lignes_par = {e["title"].split(" · ")[0]: e["description"].count("x" * 400) for e in cartes}
        check(taille + 1 <= discord_notify.CARTES_MAX_CARACTERES and coupees > 0,
              "quatre sections de cinq lignes de 400 caractères : coupées pour tenir sous la limite (%d)" % taille)
        check(lignes_par.get(discord_notify.SECTION_OFFICIEL) == 5, "l'officiel n'est jamais coupé")
        check(discord_notify.SECTION_AUTRES not in lignes_par and lignes_par.get(discord_notify.SECTION_ROCKSTARMAG) in (1, 2, 3, 4)
              and lignes_par.get(discord_notify.SECTION_MAJEURE) == 5,
              "« Les autres » est épuisée d'abord, puis RockstarMag est entamée, l'actu majeure intacte : %s" % lignes_par)
    finally:
        discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL = vrai_envoi, vrai_url

    # ---- de bout en bout par main() ----
    dossier = tempfile.mkdtemp()
    def passage(mag_liste, nuit, nouveaux=()):
        chemin_n, chemin_m = _os.path.join(dossier, "n.json"), _os.path.join(dossier, "m.json")
        _json.dump(list(nouveaux), open(chemin_n, "w", encoding="utf-8"))
        _json.dump(mag_liste, open(chemin_m, "w", encoding="utf-8"))
        anciens = {k: _os.environ.get(k) for k in ("NEW_ITEMS_FILE", "ROCKSTARMAG_FILE", "SEULEMENT_OFFICIELS", "RECAP_TOTALS_FILE",
                                                  "PROMOTED_ITEMS_FILE", "SOURCE_ALERTS_FILE", "JALONS_FILE")}
        envoyes.clear()
        try:
            _os.environ.update(NEW_ITEMS_FILE=chemin_n, ROCKSTARMAG_FILE=chemin_m, SEULEMENT_OFFICIELS="1" if nuit else "0")
            for k in ("RECAP_TOTALS_FILE", "PROMOTED_ITEMS_FILE", "SOURCE_ALERTS_FILE", "JALONS_FILE"):
                _os.environ.pop(k, None)
            discord_notify.send_discord_with_retry = lambda charge, label, *a, **k: envoyes.append(charge) or True
            discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
            with contextlib.redirect_stdout(io.StringIO()):
                discord_notify.main()
        finally:
            discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL = vrai_envoi, vrai_url
            for k, v in anciens.items():
                if v is None:
                    _os.environ.pop(k, None)
                else:
                    _os.environ[k] = v
        return list(envoyes)
    envoi = passage([feed_store.apercu_rockstarmag(mag(1))], nuit=False)
    check(len(envoi) == 1 and envoi[0]["embeds"][0]["title"] == "📰 RockstarMag · 1",
          "un article RockstarMag SEUL justifie un message (rien de neuf par ailleurs)")
    check(passage([feed_store.apercu_rockstarmag(mag(1))], nuit=True) == [],
          "et la nuit il se tait, aucune exception à la pause")
    check(passage([], nuit=False) == [], "sans article RockstarMag ni nouveauté : aucun message")

    # ---- le câblage ----
    src = open("fetch_feeds.py", encoding="utf-8").read()
    wf = open(".github/workflows/update-feeds.yml", encoding="utf-8").read()
    robot = wf[wf.index("run: python fetch_feeds.py"):wf.index("name: Publier le résultat")]
    discord = wf[wf.index("name: Notifier Discord"):wf.index("name: Tableau du jour Discord")]
    check('"rockstarmag_envoyes": mag_envoyes' in src and "depose_rockstarmag(mag_a_annoncer)" in src
          and "ROCKSTARMAG_FILE:" in robot and "ROCKSTARMAG_FILE:" in discord,
          "le robot écrit l'état et dépose le fichier ; le workflow le transmet aux deux étapes")


def test_le_push_est_retire():
    """Les notifications push sont retirées du robot (lot A, 03/11/2026) : rien n'en revient en silence."""
    print("\n[push] retiré du robot, sans reste")
    import os as _os, re
    check(not _os.path.exists("push_notify.py") and not _os.path.exists(".github/workflows/test-push.yml"),
          "ni push_notify.py ni test-push.yml n'existent plus")
    wf = open(".github/workflows/update-feeds.yml", encoding="utf-8").read()
    actif = "\n".join(l for l in wf.split("\n") if not l.strip().startswith("#"))
    check("push_notify" not in actif and "VAPID" not in actif and "PUSH_SUBSCRIPTIONS" not in actif,
          "le workflow du robot ne lance plus de push et ne lit plus aucun secret VAPID")
    req = open("requirements.txt", encoding="utf-8").read().lower()
    pins = [l.split("==")[0] for l in req.split("\n") if re.match(r"^[a-z0-9_.\-]+==", l)]
    check(not ({"pywebpush", "cryptography", "py-vapid", "http_ece"} & set(pins)),
          "requirements.txt n'épingle plus pywebpush ni son graphe (%d paquets restent)" % len(pins))
    src = open("fetch_feeds.py", encoding="utf-8").read()
    check("VAPID" not in src and "vapid_public_key" not in src,
          "fetch_feeds ne publie plus de clé VAPID dans feed.json")
    import fetch_feeds
    check(not hasattr(fetch_feeds, "VAPID_PUBLIC_KEY"), "et n'expose plus VAPID_PUBLIC_KEY")
    mort = [n for n in ("libelle_officiel", "etiquette_officiel", "corps_recap", "article_le_plus_notable",
                        "est_actu_majeure", "recap_merite_notification") if hasattr(feed_store, n)]
    check(not mort, "le code que seul le push utilisait n'existe plus (%s)" % mort)


def test_le_push_est_retire_de_lapp():
    """Les notifications push sont retirées de l'app (lot B, 03/11/2026) : rien n'en revient en silence."""
    print("\n[app] plus de push, plus de « ne pas déranger », plus de journal")
    import os as _os
    page = open("docs/index.html", encoding="utf-8").read()
    sw = open("docs/sw.js", encoding="utf-8").read()
    for jeton in ("pushManager", "requestPermission", "showNotification", "applicationServerKey", "vapid",
                  "pushGroup", "pushEnableBtn", "silenceChip", "silence-chip", "basculeSilence", "enablePush",
                  "disablePush", "testPushReel", "refreshPushUI", "PREFS_CACHE", "pushTraceBlock", "notif-options",
                  "test-push.yml", "backendVapidKey"):
        check(jeton not in page, "index.html ne contient plus « %s »" % jeton)
    for jeton in ('addEventListener("push"', 'addEventListener("notificationclick"', "pushsubscriptionchange",
                  "importScripts", "showNotification", "lireSilence", "noteTrace"):
        check(jeton not in sw, "sw.js ne contient plus « %s »" % jeton)
    check("getSubscription" in sw and "unsubscribe" in sw,
          "mais sw.js ferme l'ancien abonnement une dernière fois")
    check(not _os.path.exists("docs/notif-options.js") and not _os.path.exists("docs/icon-badge.png"),
          "notif-options.js et icon-badge.png n'existent plus")
    check("Notifications</h3>" not in page, "le panneau de réglages n'a plus de section « Notifications »")
    # Le service worker reste enregistré : c'est lui qui rend l'app installable.
    check('navigator.serviceWorker.register("sw.js")' in page, "le service worker reste enregistré (installation de l'app)")


def test_envoi_discord_de_test():
    """Les messages de TEST Discord : marqués, secrets protégés, échec quand rien ne part."""
    print("\n[test-discord] des messages de test marqués, sans jamais écrire le lien d'envoi")
    import io, contextlib, types
    import discord_notify, test_discord

    wf = open(".github/workflows/test-discord.yml", encoding="utf-8").read()
    check("workflow_dispatch" in wf and "schedule" not in wf and "repository_dispatch" not in wf and "push:" not in wf,
          "le test s'appelle à la demande et ne part jamais tout seul")
    check("contents: read" in wf, "il est en lecture seule")
    check("python test_discord.py" in wf, "il lance le programme de test")
    secrets = sorted(set(re.findall(r"secrets\.(\w+)", wf)))
    check(secrets == ["DISCORD_WEBHOOK_URL"], "il ne reçoit que le lien d'envoi : %s" % secrets)
    check("requirements-dev" not in wf and "echo" not in wf, "il n'installe pas de navigateur et n'écrit pas le secret")

    # ---- marquage ----
    m = test_discord.marque({"username": "⭐ Rockstar", "content": "ligne d'aperçu", "embeds": []})
    check(m["username"] == "TEST · ⭐ Rockstar" and m["content"].startswith("🧪 TEST — ligne d'aperçu"),
          "chaque message porte TEST dans l'expéditeur et dans le texte")
    check(len(test_discord.marque({"username": "x" * 200, "content": "y" * 5000})["username"]) <= 80
          and len(test_discord.marque({"username": "x", "content": "y" * 5000})["content"]) <= 2000,
          "le marquage respecte les limites de Discord (80 et 2 000 caractères)")
    check(test_discord.url_message("https://d.test/api/webhooks/1/TOK?wait=true", "99") == "https://d.test/api/webhooks/1/TOK/messages/99",
          "l'adresse d'un message à modifier se déduit du lien d'envoi")

    # ---- déroulé complet, réseau simulé ----
    jeton = "JETON_SECRET_xyz"
    webhook = "https://d.test/api/webhooks/1/" + jeton
    vus = []
    def reponse(code, corps=None):
        import json as _j
        return types.SimpleNamespace(status_code=code, text=_j.dumps(corps) if corps is not None else "",
                                     json=lambda: corps if corps is not None else {})
    def joue(code_requete, code_post, plante=False):
        del vus[:]
        def requete(methode, url, params=None, json=None, timeout=0):
            vus.append((methode, url, params, json))
            if plante:
                raise RuntimeError("connexion refusée vers " + url)
            return reponse(code_requete, {"id": "777"} if code_requete == 200 else {"code": 50035, "message": "Invalid Form Body"})
        def poste(url, json=None, params=None, timeout=0):
            vus.append(("POST", url, params, json))
            if plante:
                raise RuntimeError("connexion refusée vers " + url)
            return reponse(code_post)
        vrais = (test_discord.requests.request, test_discord.requests.post, test_discord.PAUSE_S, os.environ.get("DISCORD_WEBHOOK_URL"))
        test_discord.requests.request, test_discord.requests.post, test_discord.PAUSE_S = requete, poste, 0
        os.environ["DISCORD_WEBHOOK_URL"] = webhook
        tampon = io.StringIO()
        try:
            with contextlib.redirect_stdout(tampon):
                code = test_discord.main()
        finally:
            (test_discord.requests.request, test_discord.requests.post, test_discord.PAUSE_S, ancien) = vrais
            discord_notify.DISCORD_WEBHOOK_URL = ""
            if ancien is None:
                os.environ.pop("DISCORD_WEBHOOK_URL", None)
            else:
                os.environ["DISCORD_WEBHOOK_URL"] = ancien
        return code, tampon.getvalue()

    code, sortie = joue(200, 204)
    check(code == 0, "tout accepté : code 0")
    check(all((c[3] or {}).get("username", "").startswith("TEST · ") and (c[3] or {}).get("content", "").startswith("🧪 TEST")
              for c in vus), "AUCUN message ne part sans le marquage TEST (%d envois)" % len(vus))
    boutons = next(c for c in vus if c[3] and c[3].get("components"))
    ligne = boutons[3]["components"][0]["components"]
    check(boutons[2].get("with_components") == "true" and len(ligne) == 2
          and all(b["type"] == 2 and b["style"] == 5 and b["url"].startswith("https://") and "custom_id" not in b for b in ligne),
          "deux boutons-LIENS (style 5, sans identifiant interactif) avec le paramètre with_components")
    patch = [c for c in vus if c[0] == "PATCH"]
    check(len(patch) == 1 and patch[0][1] == webhook + "/messages/777",
          "la modification vise le message créé, par l'identifiant que Discord a rendu")
    check(any("<t:" in e.get("description", "") for c in vus for e in ((c[3] or {}).get("embeds") or [])),
          "un message porte la balise de temps")
    check(any("-# " in e.get("description", "") for c in vus for e in ((c[3] or {}).get("embeds") or [])),
          "un message teste le style gris")
    check(any("-# Newswire · <t:" in e.get("description", "") for c in vus for e in ((c[3] or {}).get("embeds") or [])),
          "et les annonces d'exemple portent bien leur heure de publication (dates sans microsecondes)")
    check(any((c[3] or {}).get("components") and (c[2] or {}).get("with_components") == "true"
              for c in vus if c[0] == "POST"),
          "le message du robot part avec ses boutons et le paramètre with_components")
    check(jeton not in sortie, "le journal n'écrit jamais le lien d'envoi")

    code, sortie = joue(400, 400)
    check(code == 1 and "REFUSÉ" in sortie and "50035" in sortie and jeton not in sortie,
          "rien d'accepté : le programme ÉCHOUE (code 1), dit ce que Discord a répondu, sans le lien")
    code, sortie = joue(200, 400)
    check(code == 0, "un envoi du vrai robot refusé n'empêche pas les autres étapes de compter")
    code, sortie = joue(200, 204, plante=True)
    check(code == 1 and jeton not in sortie and "connexion refusée" in sortie,
          "une panne réseau dont le texte contient le lien n'écrit PAS le lien dans le journal")
    del vus[:]
    ancien = os.environ.pop("DISCORD_WEBHOOK_URL", None)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            check(test_discord.main() == 1 and not vus, "sans lien d'envoi : code 1 et rien d'envoyé")
    finally:
        if ancien is not None:
            os.environ["DISCORD_WEBHOOK_URL"] = ancien


def test_tableau_du_jour():
    """Le tableau du jour : un message créé une fois par jour, puis modifié (lot 7, 03/11/2026)."""
    print("\n[tableau] un message créé une fois par jour, modifié à chaque passage")
    import io, contextlib, json as _json, os as _os, re, types
    import discord_notify, tableau_discord as td

    # ---- les statistiques du jour ----
    maintenant = datetime(2026, 11, 2, 19, 0, tzinfo=timezone.utc)      # 20:00 à Paris
    def it(date, lang="en", official=False, lien="https://a.example/x", titre="Titre"):
        return {"title": titre, "link": lien, "date": date, "lang": lang, "official": official, "source": "S"}
    items = [
        it("2026-11-01T23:00:00+00:00", "fr", lien="https://www.ign.com/a"),                   # 00:00 Paris : dedans
        it("2026-11-01T22:59:59+00:00", "fr", lien="https://b.example/hier"),                  # la veille à 23:59:59
        it("2026-11-02T22:59:59+00:00", "en", lien="https://sea.ign.com/b"),                   # dans le futur proche : écarté
        it("2026-11-02T18:00:00+00:00", "en", lien="https://c.example/c"),
        it("2026-11-02T18:10:00+00:00", "en", lien="https://sea.ign.com/b2"),                  # même site qu'un autre : un seul média
        it("2026-11-02T18:30:00+00:00", "fr", official=True, lien="https://www.rockstargames.com/newswire/article/z/x", titre="Dernier titre - Média"),
        it("2026-11-02T19:03:00+00:00", "en", lien="https://d.example/d"),                     # 3 min dans le futur : toléré
        it("2026-11-02T19:10:00+00:00", "en", lien="https://e.example/e"),                     # 10 min dans le futur : écarté
        it("2026-11-03T00:30:00+00:00", "en", lien="https://f.example/f"),                     # demain
        {"title": "sans date", "link": "https://g.example/g", "lang": "en"},
        "pas un article", None,
    ]
    st = td.stats_du_jour(items, maintenant)
    check(st["jour"] == "2026-11-02" and st["jj_mm"] == "02/11", "le jour est celui de Paris : %s" % st["jour"])
    check(st["total"] == 5 and st["fr"] == 2 and st["en"] == 3,
          "total et langues : minuit de Paris inclus, la veille à 23:59:59 exclue, futur au-delà de 5 min exclu (%s/%s/%s)"
          % (st["total"], st["fr"], st["en"]))
    check(st["medias"] == 4 and st["officiels"] == 1, "médias DISTINCTS par site du lien (www.ign.com et sea.ign.com ne comptent qu'une fois) : %s" % st["medias"])
    check(st["dernier"][1]["link"] == "https://d.example/d", "le dernier article est le plus récent des articles comptés")
    check(td.stats_du_jour([], maintenant)["total"] == 0 and td.stats_du_jour(None, maintenant)["dernier"] is None,
          "un fil vide ne plante pas")
    debut, fin = td.bornes_du_jour(datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc))
    check(fin - debut == timedelta(hours=25), "le jour du retour à l'heure d'hiver (25/10/2026) dure 25 h : %s" % (fin - debut))
    debut, fin = td.bornes_du_jour(datetime(2026, 3, 29, 12, 0, tzinfo=timezone.utc))
    check(fin - debut == timedelta(hours=23), "et celui du passage à l'heure d'été (29/03/2026) 23 h")

    # ---- le message ----
    m = td.message_tableau(st, maintenant)
    carte = m["embeds"][0]
    check(carte["title"] == "📊 02/11 · 5 articles" and carte["color"] == td.COULEUR_TABLEAU and m["content"] == "📊 Tableau du jour — 02/11",
          "titre, couleur verte et ligne d'aperçu (%s)" % carte["title"])
    check("🇫🇷 2 · 🇬🇧 3 · 4 médias" in carte["description"] and "⭐ 1 annonce officielle Rockstar" in carte["description"],
          "langues, médias et annonces officielles du jour")
    ts = int(st["dernier"][0].timestamp())
    check(f"Dernier : [Titre](<https://d.example/d>) — <t:{ts}:R>" in carte["description"],
          "le dernier article porte une balise de temps vivante (« il y a N minutes »)")
    check(carte["description"].rstrip().endswith(f"<t:{int(feed_store.SORTIE_GTA6.timestamp())}:R>"), "et le compte à rebours termine la carte")
    check("image" not in carte and "thumbnail" not in carte and len(carte["title"]) <= 256 and len(carte["description"]) <= 4096,
          "aucune image, dans les limites de Discord")
    un = td.message_tableau(td.stats_du_jour([items[0]], maintenant), maintenant)["embeds"][0]
    check(un["title"] == "📊 02/11 · 1 article" and "1 média" in un["description"] and "médias" not in un["description"],
          "les pluriels : « 1 article », « 1 média »")
    zero = td.message_tableau(td.stats_du_jour([], maintenant), maintenant)["embeds"][0]
    check(zero["title"] == "📊 02/11 · 0 article" and "Rien de neuf" in zero["description"] and "Dernier" not in zero["description"],
          "sans article : une phrase honnête, pas de « Dernier »")

    # ---- l'état retenu ----
    dossier = tempfile.mkdtemp()
    chemin = _os.path.join(dossier, "tableau.json")
    check(td.etat_lu(chemin) == {}, "pas de fichier : état vide")
    for brut in ("{tronqué", "[]", '{"jour": "2026-11-02"}', '{"jour": "2026-11-02", "id": "abc"}',
                 '{"jour": "demain", "id": "123456789012345678"}', '{"jour": "2026-11-02", "id": 123456789012345678}'):
        open(chemin, "w", encoding="utf-8").write(brut)
        check(td.etat_lu(chemin) == {}, "état illisible ou incohérent → vide : %s" % brut[:34])
    td.etat_ecrit({"jour": "2026-11-02", "id": "123456789012345678"}, chemin)
    check(td.etat_lu(chemin) == {"jour": "2026-11-02", "id": "123456789012345678"}
          and set(_json.load(open(chemin))) == {"jour", "id"}, "aller-retour : un jour et un identifiant, rien d'autre")
    try:
        td.etat_ecrit({"jour": "2026-11-02", "id": "https://d.test/api/webhooks/1/JETON"}, chemin)
        refuse = False
    except ValueError:
        refuse = True
    check(refuse and "JETON" not in open(chemin, encoding="utf-8").read(),
          "un jeton ou une adresse n'est JAMAIS écrit à la place de l'identifiant")

    # ---- créer ou modifier ----
    jeton = "JETON_SECRET_abc"
    webhook = "https://d.test/api/webhooks/42/" + jeton
    appels = []
    def reponse(code, corps=None):
        return types.SimpleNamespace(status_code=code, text=_json.dumps(corps) if corps is not None else "",
                                     json=lambda: corps if corps is not None else {})
    def joue(etat, patch=(200, None), post=(200, {"id": "999888777666555444"}), plante=False):
        del appels[:]
        def pat(url, json=None, timeout=0):
            appels.append(("PATCH", url, None, json))
            if plante:
                raise RuntimeError("connexion refusée vers " + url)
            return reponse(patch[0], patch[1])
        def poste(url, params=None, json=None, timeout=0):
            appels.append(("POST", url, params, json))
            if plante:
                raise RuntimeError("connexion refusée vers " + url)
            return reponse(post[0], post[1])
        vrais = (td.requests.patch, td.requests.post)
        td.requests.patch, td.requests.post = pat, poste
        tampon = io.StringIO()
        try:
            with contextlib.redirect_stdout(tampon):
                r = td.met_a_jour(webhook, etat, st, maintenant)
        finally:
            td.requests.patch, td.requests.post = vrais
        return r, tampon.getvalue()

    aujourdhui = {"jour": "2026-11-02", "id": "111222333444555666"}
    (etat, action), _ = joue(aujourdhui)
    check(action == "modifié" and etat == aujourdhui and [a[0] for a in appels] == ["PATCH"]
          and appels[0][1] == webhook + "/messages/111222333444555666",
          "même jour : le message est MODIFIÉ, aucun nouveau message, état inchangé")
    check("username" not in appels[0][3] and appels[0][3]["embeds"][0]["title"] == "📊 02/11 · 5 articles",
          "la modification porte la carte à jour")
    (etat, action), _ = joue({"jour": "2026-11-01", "id": "111222333444555666"})
    check(action == "créé" and etat == {"jour": "2026-11-02", "id": "999888777666555444"} and [a[0] for a in appels] == ["POST"]
          and appels[0][2] == {"wait": "true"} and appels[0][3]["username"] == "📊 GTA6_WATCH",
          "un nouveau jour : un NOUVEAU message, avec ?wait=true pour recevoir son identifiant")
    (etat, action), _ = joue({})
    check(action == "créé" and etat["id"] == "999888777666555444", "sans état : création")
    (etat, action), _ = joue(aujourdhui, patch=(404, {"code": 10008, "message": "Unknown Message"}))
    check(action == "créé" and [a[0] for a in appels] == ["PATCH", "POST"] and etat["id"] == "999888777666555444",
          "message supprimé (404) : le robot en recrée un")
    (etat, action), _ = joue(aujourdhui, patch=(500, None))
    check(action == "échec transitoire" and etat == aujourdhui and [a[0] for a in appels] == ["PATCH"],
          "panne passagère à la modification : PAS de second message (il dupliquerait et sonnerait)")
    (etat, action), _ = joue(aujourdhui, patch=(429, None))
    check(action == "échec transitoire" and [a[0] for a in appels] == ["PATCH"], "limite de débit (429) : idem")
    (etat, action), sortie = joue({}, post=(400, {"code": 50035, "message": "Invalid Form Body"}))
    check(action == "échec" and etat == {} and "50035" in sortie, "création refusée : état inchangé, réponse de Discord dans le journal")
    (etat, action), sortie = joue({}, post=(200, {"id": "https://d.test/JETON"}))
    check(action == "échec" and etat == {}, "une réponse sans identifiant numérique n'est pas retenue")
    (etat, action), sortie = joue(aujourdhui, plante=True)
    check(action == "échec transitoire" and jeton not in sortie and "connexion refusée" in sortie,
          "panne réseau dont le texte contient le lien : le journal ne l'écrit pas")
    (etat, action), sortie = joue({}, plante=True)
    check(action == "échec" and jeton not in sortie, "idem à la création")

    # ---- main : bout en bout ----
    def passage(nuit=False, webhook_present=True, feed=None, plante_met_a_jour=False, etat_fichier=None):
        ancien = {k: _os.environ.get(k) for k in ("DISCORD_WEBHOOK_URL", "SEULEMENT_OFFICIELS", "TABLEAU_ETAT")}
        chemin_etat = _os.path.join(dossier, "etat-main.json")
        if etat_fichier is None:
            if _os.path.exists(chemin_etat):
                _os.remove(chemin_etat)
        else:
            td.etat_ecrit(etat_fichier, chemin_etat)
        _os.environ["TABLEAU_ETAT"] = chemin_etat
        _os.environ["SEULEMENT_OFFICIELS"] = "1" if nuit else "0"
        if webhook_present:
            _os.environ["DISCORD_WEBHOOK_URL"] = webhook
        else:
            _os.environ.pop("DISCORD_WEBHOOK_URL", None)
        maintenant_reel = datetime.now(timezone.utc)
        faux_fil = feed if feed is not None else [it((maintenant_reel - timedelta(minutes=10)).replace(microsecond=0).isoformat(), "fr")]
        vrais = (feed_store.load_feed, td.met_a_jour)
        feed_store.load_feed = lambda *a, **k: {"items": faux_fil}
        if plante_met_a_jour:
            def casse(*a, **k):
                raise RuntimeError("explosion " + webhook)
            td.met_a_jour = casse
        del appels[:]
        tampon = io.StringIO()
        vrais_req = (td.requests.patch, td.requests.post)
        td.requests.patch = lambda url, json=None, timeout=0: (appels.append(("PATCH", url)), reponse(200))[1]
        td.requests.post = lambda url, params=None, json=None, timeout=0: (appels.append(("POST", url)), reponse(200, {"id": "555666777888999000"}))[1]
        try:
            with contextlib.redirect_stdout(tampon):
                code = td.main()
        finally:
            feed_store.load_feed, td.met_a_jour = vrais
            td.requests.patch, td.requests.post = vrais_req
            for k, v in ancien.items():
                if v is None:
                    _os.environ.pop(k, None)
                else:
                    _os.environ[k] = v
        return code, tampon.getvalue(), td.etat_lu(chemin_etat)

    code, sortie, etat = passage()
    check(code == 0 and [a[0] for a in appels] == ["POST"] and etat.get("id") == "555666777888999000",
          "premier passage du jour : le message est créé et son identifiant retenu dans le fichier")
    jour_reel = jour_reel = td.jour_paris(datetime.now(timezone.utc)).isoformat()
    code, sortie, etat = passage(etat_fichier={"jour": jour_reel, "id": "555666777888999000"})
    check(code == 0 and [a[0] for a in appels] == ["PATCH"] and etat["id"] == "555666777888999000",
          "passage suivant : une modification, le fichier ne bouge pas")
    code, sortie, etat = passage(nuit=True)
    check(code == 0 and appels == [] and etat == {}, "la nuit : rien n'est envoyé ni retenu")
    code, sortie, etat = passage(webhook_present=False)
    check(code == 0 and appels == [], "sans lien d'envoi : rien, sans échec")
    code, sortie, etat = passage(plante_met_a_jour=True)
    check(code == 0 and jeton not in sortie and "ÉCHEC NON PRÉVU" in sortie,
          "une erreur imprévue ne fait JAMAIS échouer l'étape et n'écrit pas le lien")

    # ---- le câblage du workflow ----
    wf = open(".github/workflows/update-feeds.yml", encoding="utf-8").read()
    i = wf.index("- name: Tableau du jour Discord")
    bloc = wf[i:wf.index("- name: Retenir le tableau du jour")]
    suite = wf[wf.index("- name: Retenir le tableau du jour"):wf.index("- name: Signaler que le robot est vivant")]
    check(wf.index("- name: Notifier Discord") < i < wf.index("- name: Retenir le tableau du jour"),
          "le tableau vient APRÈS la publication et le message du passage")
    check("python tableau_discord.py" in bloc and "DISCORD_WEBHOOK_URL" in bloc and "SEULEMENT_OFFICIELS" in bloc,
          "il reçoit le lien d'envoi et la pause nocturne")
    check("git add tableau-discord.json" in suite and "git add ." not in suite and "git add -A" not in suite
          and "continue-on-error: true" in suite and "secrets." not in suite,
          "l'étape suivante ne commite QUE tableau-discord.json, n'est jamais bloquante et ne voit aucun secret")
    check("git diff --quiet --cached" in suite, "et ne commite que si l'identifiant a changé")
    ci = open(".github/workflows/checks.yml", encoding="utf-8").read().split("paths-ignore:")[1].split("permissions:")[0]
    check("tableau-discord.json" in ci, "la CI ignore ce fichier, comme tout ce que le robot pousse")


def test_bilan_du_soir():
    """Le bilan de 22 h : un par jour de Paris, le dimanche avec la semaine (lot 8, 03/11/2026)."""
    print("\n[bilan] un bilan par soir, décidé par le robot, dit par Discord")
    import io, contextlib, json as _json, os as _os
    import discord_notify, fetch_feeds, merge_feed

    # ---- qui est le média d'un article ----
    def a(titre, source="Google News (EN)", lien="https://exemple.test/x", date="2026-11-02T12:00:00+00:00", extra=0, **kw):
        r = {"title": titre, "source": source, "link": lien, "date": date, "lang": "en"}
        if extra:
            r["extraSources"] = [{"source": "s%d" % n, "link": "https://s%d.test/" % n} for n in range(extra)]
        r.update(kw)
        return r
    check(feed_store.media_du_titre(a("Un titre - IGN France")) == "IGN France", "le média est celui du TITRE, pas du flux")
    check(feed_store.media_du_titre(a("Un titre sans suffixe", source="Kotaku")) == "Kotaku",
          "sans suffixe, le nom du flux s'il n'est pas un agrégateur")
    check(feed_store.media_du_titre(a("Un titre sans suffixe", lien="https://www.gamesradar.com/a")) == "gamesradar.com",
          "sans suffixe et derrière Google News : le site du lien (jamais « Google News »)")
    check(feed_store.media_du_titre(a("Un titre - https://tech-insider.org/")) == "tech-insider.org",
          "un titre qui finit par une adresse donne le site, pas l'adresse")

    # ---- le décompte d'un jour ----
    soir = datetime(2026, 11, 2, 21, 30, tzinfo=timezone.utc)                       # 22:30 à Paris, un lundi
    jour = [a("A - IGN France", lien="https://www.ign.com/1", lang=None) for _ in range(3)]
    for k, x in enumerate(jour):
        x["lang"] = "fr"
        x["link"] = "https://www.ign.com/%d" % k
    jour += [a("B - ign france", lien="https://c.test/b"),                         # même média, autre casse
             a("C - Kotaku", lien="https://d.test/c"), a("D - Kotaku", lien="https://e.test/d"),
             a("E - Zeta", lien="https://f.test/e"), a("F - Alpha", lien="https://g.test/f"),
             a("G - Beta", lien="https://h.test/g"), a("H - Gamma", lien="https://i.test/h"),
             a("Repris par trois", lien="https://j.test/i", extra=3, source="Kotaku"),
             a("Repris par deux", lien="https://k.test/j", extra=1),
             a("Repris par quatre", lien="https://l.test/k", extra=4),
             a("Repris par cinq", lien="https://m.test/l", extra=5),
             a("Officielle", lien="https://www.rockstargames.com/newswire/article/z/x", official=True),
             a("Hier", date="2026-11-01T22:59:59+00:00"), a("Demain", date="2026-11-02T23:00:00+00:00")]
    b = feed_store.bilan_du_soir(jour, soir)
    check(b["jour"] == "2026-11-02" and b["jj_mm"] == "02/11" and b["total"] == 15 and b["fr"] == 3 and b["en"] == 12,
          "total et langues du jour de Paris (la veille à 23:59:59 et demain à 00:00 exclus) : %s/%s/%s" % (b["total"], b["fr"], b["en"]))
    check(b["officiels"] == 1, "annonces officielles du jour")
    noms = [m for m, _ in b["top_medias"]]
    check(len(b["top_medias"]) == feed_store.BILAN_TOP_MEDIAS == 5 and b["top_medias"][0] == ("IGN France", 4),
          "cinq médias au plus, IGN France en tête : « ign france » et « IGN France » ne font qu'un (%s)" % b["top_medias"])
    check(b["top_medias"][1] == ("Kotaku", 3), "puis Kotaku (deux articles plus le sujet repris par trois) : %s" % (b["top_medias"][1],))
    egaux = [m for m, n in b["top_medias"] if n == 1]
    check(egaux == sorted(egaux, key=str.casefold), "à égalité, l'ordre alphabétique : %s" % egaux)
    check([x["sources"] for x in b["sujets"]] == [6, 5, 4] and b["sujets"][0]["title"] == "Repris par cinq",
          "trois sujets au plus, le plus couvert d'abord (un article repris par cinq sources en compte six) : %s" % [x["sources"] for x in b["sujets"]])
    seuls = feed_store.bilan_du_soir([a("X", lien="https://x1.test/a", extra=2), a("Y", lien="https://y1.test/b"), a("Z", lien="https://z1.test/c")], soir)
    check([x["sources"] for x in seuls["sujets"]] == [3],
          "un article à une seule source n'est JAMAIS un « sujet couvert » : un seul sujet ici, pas trois")
    check(b["semaine"] is None, "un lundi : pas de section « Cette semaine »")
    check(feed_store.bilan_du_soir([], soir)["total"] == 0 and feed_store.bilan_du_soir(None, soir)["top_medias"] == [],
          "un jour sans article ne plante pas")

    # ---- le dimanche ----
    dimanche = datetime(2026, 11, 1, 21, 30, tzinfo=timezone.utc)                    # dimanche 22:30 à Paris
    semaine = [a("Lundi - X", date="2026-10-26T08:00:00+00:00"), a("Hors semaine", date="2026-10-25T22:59:59+00:00"),
               a("Dimanche - Y", date="2026-11-01T10:00:00+00:00", official=True),
               a("Sujet - Z", date="2026-10-28T10:00:00+00:00", extra=2)]
    bd = feed_store.bilan_du_soir(semaine, dimanche)
    check(bd["semaine"] is not None and bd["semaine"]["total"] == 3 and bd["semaine"]["officiels"] == 1
          and bd["semaine"]["sujets"][0]["title"] == "Sujet - Z",
          "le dimanche : la semaine va du lundi 00:00 de Paris à maintenant (le 25/10 à 22:59:59 UTC est encore la semaine d'avant)")
    check(feed_store.debut_de_semaine(dimanche) == datetime(2026, 10, 25, 23, 0, tzinfo=timezone.utc),
          "lundi 26/10 00:00 à Paris = dimanche 25/10 23:00 UTC (retour à l'heure d'hiver déjà passé)")
    check(feed_store.bilan_du_soir([], datetime(2026, 11, 1, 22, 30, tzinfo=timezone.utc))["semaine"] is not None
          and feed_store.bilan_du_soir([], datetime(2026, 11, 1, 23, 30, tzinfo=timezone.utc))["semaine"] is None,
          "dimanche 23:30 UTC est déjà lundi à Paris : pas de section semaine")

    # ---- qui décide, et quand ----
    def decide(stored, instant):
        return feed_store.prepare_bilan(stored, jour, instant)
    avant = datetime(2026, 11, 2, 20, 59, tzinfo=timezone.utc)      # 21:59 à Paris
    pile = datetime(2026, 11, 2, 21, 0, tzinfo=timezone.utc)        # 22:00 à Paris
    res, retenu = decide({}, avant)
    check(res is None and retenu == "", "21:59 à Paris : pas de bilan")
    res, retenu = decide({}, pile)
    check(res is not None and retenu == "2026-11-02", "22:00 pile : le bilan part, et le jour est retenu")
    res, retenu = decide({"bilan_envoye_le": "2026-11-02"}, pile + timedelta(minutes=30))
    check(res is None and retenu == "2026-11-02", "une relance à 22 h 30 ne le renvoie PAS")
    res, retenu = decide({"bilan_envoye_le": "2026-11-02"}, datetime(2026, 11, 2, 23, 30, tzinfo=timezone.utc))
    check(res is None, "ni à 00:30 le lendemain (c'est un nouveau jour, mais il n'est pas 22 h)")
    res, retenu = decide({"bilan_envoye_le": "2026-11-02"}, datetime(2026, 11, 3, 21, 5, tzinfo=timezone.utc))
    check(res is not None and retenu == "2026-11-03", "le soir suivant, un nouveau bilan")
    res, _ = decide({}, datetime(2026, 10, 24, 19, 30, tzinfo=timezone.utc))
    check(res is None, "heure d'été : 19:30 UTC est 21:30 à Paris, pas encore 22 h")
    res, _ = decide({}, datetime(2026, 10, 24, 20, 0, tzinfo=timezone.utc))
    check(res is not None, "heure d'été : 20:00 UTC est 22:00 à Paris")
    res, _ = decide({}, datetime(2026, 10, 25, 20, 30, tzinfo=timezone.utc))
    check(res is None, "heure d'hiver : 20:30 UTC est 21:30 à Paris le 25/10, pas encore 22 h")
    check(feed_store.bilan_envoye_lu({"bilan_envoye_le": "2026-11-02"}) == "2026-11-02"
          and feed_store.bilan_envoye_lu({"bilan_envoye_le": "hier"}) == "" and feed_store.bilan_envoye_lu({"bilan_envoye_le": 3}) == ""
          and feed_store.bilan_envoye_lu({}) == "" and feed_store.bilan_envoye_lu(None) == "",
          "l'état lu est assaini")
    f, _, _ = merge_feed.merge_feeds({"items": [], "bilan_envoye_le": "2026-11-03"}, {"items": [], "bilan_envoye_le": "2026-11-02"})
    check(f["bilan_envoye_le"] == "2026-11-03", "la fusion après conflit garde le jour le PLUS RÉCENT")
    src = open("fetch_feeds.py", encoding="utf-8").read()
    check('"bilan_envoye_le": bilan_envoye_le' in src and "depose_bilan(bilan_a_annoncer)" in src,
          "le robot écrit l'état dans feed.json et dépose le bilan")

    # ---- le message ----
    envoyes = []
    vrai_envoi, vrai_url = discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL
    repli_vus = []
    discord_notify.send_discord_with_retry = lambda charge, label, *x, **k: (envoyes.append(charge), repli_vus.append(k.get("repli"))) and True
    discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            discord_notify.send_bilan(b)
        m = envoyes[-1]
        carte = m["embeds"][0]
        check(len(envoyes) == 1 and m["username"] == "🌙 GTA6_WATCH" and m["content"] == "🌙 Bilan du 02/11 : 15 articles"
              and carte["title"] == "🌙 Bilan du 02/11 : 15 articles" and carte["color"] == 0xF87DB7 == discord_notify.COULEUR_BILAN,
              "un message rose (le rose du logo, avant : violet), titre « 🌙 Bilan du JJ/MM : N articles » : %s" % carte["title"])
        check(len(m["embeds"]) == 1 and "🇫🇷 3 · 🇬🇧 12 · 13 médias" in carte["description"],
              "un lundi : une seule carte, avec les langues et les 13 sites distincts (%s)" % carte["description"].splitlines()[0])
        check("• IGN France — 4" in carte["description"] and "**Les plus actifs**" in carte["description"]
              and "🔥 [Repris par cinq](<https://m.test/l>) · 6 sources" in carte["description"],
              "les médias les plus actifs et les sujets les plus couverts")
        check("⭐ 1 annonce officielle Rockstar" in carte["description"], "les annonces officielles du jour")
        check(m["components"][0]["components"][0]["url"] == discord_notify.SITE_URL and "components" not in repli_vus[-1]
              and "Ouvrir GTA6_WATCH" in repli_vus[-1]["embeds"][-1]["description"],
              "bouton « Ouvrir GTA6_WATCH » et repli avec le lien en texte")
        check(all(k not in e for e in m["embeds"] for k in ("image", "thumbnail")) and len(carte["description"]) <= 4096,
              "aucune image, dans les limites de Discord")
        with contextlib.redirect_stdout(io.StringIO()):
            discord_notify.send_bilan(bd)
        check([e["title"] for e in envoyes[-1]["embeds"]][-1] == "📅 Cette semaine" and len(envoyes[-1]["embeds"]) == 2
              and "3 articles depuis lundi" in envoyes[-1]["embeds"][-1]["description"]
              and "⭐ 1 annonce officielle Rockstar" in envoyes[-1]["embeds"][-1]["description"],
              "le dimanche : une SECTION de plus dans le même message, pas un message de plus")
        with contextlib.redirect_stdout(io.StringIO()):
            discord_notify.send_bilan(feed_store.bilan_du_soir([], soir))
        check("Aucun article aujourd'hui." in envoyes[-1]["embeds"][0]["description"], "un jour vide reste un message honnête")
        n = len(envoyes)
        with contextlib.redirect_stdout(io.StringIO()):
            check(discord_notify.send_bilan({}) is False and discord_notify.send_bilan(None) is False and len(envoyes) == n,
                  "un bilan vide ou illisible n'envoie rien")
    finally:
        discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL = vrai_envoi, vrai_url

    # ---- main() : le bilan part même quand le passage n'a rien d'autre à dire ----
    dossier = tempfile.mkdtemp()
    chemin_b = _os.path.join(dossier, "bilan.json")
    _json.dump(b, open(chemin_b, "w", encoding="utf-8"))
    def passage(env, bilan_present=True):
        cles = ("NEW_ITEMS_FILE", "SEULEMENT_OFFICIELS", "BILAN_FILE", "RECAP_TOTALS_FILE", "PROMOTED_ITEMS_FILE",
                "SOURCE_ALERTS_FILE", "JALONS_FILE", "ROCKSTARMAG_FILE")
        anciens = {k: _os.environ.get(k) for k in cles}
        for k in cles:
            _os.environ.pop(k, None)
        _os.environ.update(env)
        if bilan_present:
            _os.environ["BILAN_FILE"] = chemin_b
        del envoyes[:]
        discord_notify.send_discord_with_retry = lambda charge, label, *x, **k: envoyes.append(charge) or True
        discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                code = discord_notify.main()
        finally:
            discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL = vrai_envoi, vrai_url
            for k, v in anciens.items():
                if v is None:
                    _os.environ.pop(k, None)
                else:
                    _os.environ[k] = v
        return code, [c.get("username") for c in envoyes]
    vide = _os.path.join(dossier, "vide.json")
    _json.dump([], open(vide, "w"))
    check(passage({"NEW_ITEMS_FILE": vide}) == (0, ["🌙 GTA6_WATCH"]), "passage sans rien de neuf : le bilan part quand même")
    check(passage({})[1] == ["🌙 GTA6_WATCH"], "même sans fichier d'articles")
    check(passage({"NEW_ITEMS_FILE": vide, "SEULEMENT_OFFICIELS": "1"})[1] == ["🌙 GTA6_WATCH"], "et pendant la pause nocturne")
    check(passage({"NEW_ITEMS_FILE": vide}, bilan_present=False) == (0, []), "sans bilan déposé, rien")

    # ---- le câblage ----
    wf = open(".github/workflows/update-feeds.yml", encoding="utf-8").read()
    robot = wf[wf.index("run: python fetch_feeds.py"):wf.index("name: Publier le résultat")]
    discord = wf[wf.index("name: Notifier Discord"):wf.index("name: Tableau du jour Discord")]
    check("BILAN_FILE:" in robot and "BILAN_FILE:" in discord, "le workflow transmet BILAN_FILE au robot et à Discord")



# ---------------------------------------------------------------------------
# Récupération parallèle des sources
#
# La parallélisation ne doit RIEN changer au fichier produit : c'est l'ordre
# de FEEDS, et lui seul, qui décide quelle source possède un article et dans
# quel ordre les sources supplémentaires s'empilent derrière. Ces tests
# comparent donc le nouveau chemin à une exécution séquentielle de
# référence, sur les mêmes données.
# ---------------------------------------------------------------------------

def _fausses_sources():
    """35 sources réparties comme les vraies : un domaine à 10 flux, un à 6,
    et 19 domaines à 1 flux."""
    sources = []
    for i in range(10):
        sources.append({"id": f"rssapp{i}", "name": f"RSSApp {i}",
                        "url": f"https://rss.app/feeds/{i}.xml"})
    for i in range(6):
        sources.append({"id": f"gnews{i}", "name": f"Google News {i}",
                        "url": f"https://news.google.com/rss/search?q={i}"})
    for i in range(19):
        sources.append({"id": f"site{i}", "name": f"Site {i}",
                        "url": f"https://site{i}.example/rss"})
    return sources


def _article(source, titre, lien, date="2026-08-28T10:00:00+00:00"):
    return {"title": titre, "link": lien, "source_link": None, "date": date,
            "source": source, "official": False, "rockstarmag": False,
            "specialist": False, "lang": "en", "image": None, "description": ""}


def _fausse_collecte(feed, decoded_cache=None, http_state=None):
    """Récupération factice, déterministe et sans réseau.

    Chaque source renvoie un article qui lui est propre, plus un article
    COMMUN à toutes : c'est lui qui met à l'épreuve la déduplication et
    l'ordre d'empilement des sources supplémentaires.

    Le sujet commun porte le même titre mais une URL par source, parce que
    c'est ce que fait le monde réel : trente-cinq rédactions publient
    trente-cinq pages sur la même annonce. Le même lien répété trente-cinq
    fois modéliserait nos propres requêtes qui se recoupent — et depuis que
    la couverture se compte par lien, ça n'ajoute justement aucune source.
    """
    items = [
        _article(feed["name"], f"Exclu {feed['id']}", f"https://exemple.fr/{feed['id']}"),
        _article(feed["name"], "Le meme article partout", f"https://{feed['id']}.exemple.fr/commun"),
    ]
    return items, {"raw_count": 2, "not_modified": False}, [f"[{feed['name']}] ok"]


def test_mesure_og_description():
    """La mesure d'og:description lit des LONGUEURS, plafonnée, sans texte.

    Spec : tasks/spec-og-description.md. Cinq garanties, chacune avec son
    contrôle : la lecture de la balise (et son ordre de repli), zéro requête
    de plus pour une page déjà lue pour son image, le plafond de l'échantillon,
    l'état « refusée », et — surtout — aucun extrait de page dans le journal.
    """
    print("\n[og:description] la mesure, sans stocker de texte")
    import contextlib, io
    import fetch_feeds
    from bs4 import BeautifulSoup

    def soupe(html):
        return BeautifulSoup(html, "html.parser")

    m = fetch_feeds.mesure_description
    check(m(soupe('<meta property="og:description" content="Bonjour le monde">'))
          == {"etat": "presente", "longueur": 16}, "og:description présente : sa longueur")
    check(m(soupe('<meta name="description" content="  abc  ">'))["longueur"] == 3,
          "à défaut, la balise description ordinaire, espaces retirés")
    check(m(soupe('<meta name="twitter:description" content="xy">'))["longueur"] == 2,
          "à défaut encore, celle de Twitter")
    check(m(soupe('<meta property="og:description" content="   "><meta name="description" content="reste">'))
          ["longueur"] == 5, "une og:description vide ne masque pas la description suivante")
    check(m(soupe('<html><head><title>x</title></head></html>')) == {"etat": "absente", "longueur": 0},
          "aucune balise : absente")

    class Rep:
        def __init__(self, texte):
            self.text = texte
        def raise_for_status(self):
            pass

    page = ('<meta property="og:image" content="https://i.example/a.jpg">'
            '<meta property="og:description" content="SECRET-EXTRAIT-DE-PAGE">')
    vrai_get = fetch_feeds.requests.get
    appels = []

    def faux_get(url, **kw):
        appels.append(url)
        if "refuse" in url:
            raise RuntimeError("403")
        return Rep(page)

    fetch_feeds._MESURES_PAGES.clear()
    fetch_feeds.requests.get = faux_get
    sortie = io.StringIO()
    # Les contrôles se font APRÈS la redirection : dans le bloc, leurs lignes
    # (et leurs échecs) partiraient dans le tampon au lieu du terminal.
    try:
        with contextlib.redirect_stdout(sortie):
            image = fetch_feeds.fetch_og_image("https://a.example/1")
            fetch_feeds.fetch_og_image("https://a.example/refuse")
            appels_image = list(appels)
            mesures = dict(fetch_feeds._MESURES_PAGES)

            # L'échantillon : plafonné, sans résumé, avec image, jamais deux fois.
            appels.clear()
            # La page déjà lue vient EN TÊTE : sans le garde « jamais deux fois »
            # elle prendrait une des 8 places, et le contrôle le verrait.
            items = [{"link": "https://a.example/1", "image": "i", "description": "", "source": "S0"}]
            items += [{"link": "https://b.example/%d" % n, "image": "i", "description": "",
                       "source": "S%d" % (n % 2)} for n in range(12)]
            items += [{"link": "https://c.example/avec-resume", "image": "i", "description": "déjà un résumé", "source": "S0"},
                      {"link": "https://c.example/sans-image", "image": None, "description": "", "source": "S0"}]
            lues = fetch_feeds.echantillonne_descriptions(items, plafond=8)
            appels_echantillon = list(appels)

            # Deux pièges pour le rapport : une page mesurée dont l'article A un
            # résumé (hors de la question posée), et une page refusée.
            rapport = fetch_feeds.rapport_descriptions(items + [
                {"link": "https://a.example/1", "image": "i", "description": "un résumé", "source": "S2"},
                {"link": "https://a.example/refuse", "image": None, "description": "", "source": "S1"}])
    finally:
        fetch_feeds.requests.get = vrai_get
        fetch_feeds._MESURES_PAGES.clear()

    check(image == "https://i.example/a.jpg" and appels_image == ["https://a.example/1", "https://a.example/refuse"],
          "fetch_og_image rend toujours l'image, en UNE requête par page")
    check(mesures.get("https://a.example/1") == {"etat": "presente", "longueur": 22}
          and mesures.get("https://a.example/refuse", {}).get("etat") == "refusee",
          "la page lue pour l'image fournit la mesure sans requête de plus, et un refus se note")
    check(lues == 8 and len(appels_echantillon) == 8,
          "l'échantillon est plafonné à 8 pages sur 12 candidates (%d lues, %d requêtes)"
          % (lues, len(appels_echantillon)))
    check(not any("avec-resume" in u or "sans-image" in u or u == "https://a.example/1" for u in appels_echantillon),
          "il saute les articles qui ont un résumé, ceux sans image, et les pages déjà lues")
    check("S2" not in rapport,
          "une page mesurée dont l'article a un résumé n'entre pas dans le rapport")
    check(rapport["S1"]["refusee"] == 1 and rapport["S0"]["presente"] + rapport["S1"]["presente"] == 9
          and all(l == 22 for r in rapport.values() for l in r["longueurs"]),
          "le rapport compte par source : présentes (8 échantillonnées + 1 lue pour son image), refusées, et les longueurs")
    check("SECRET-EXTRAIT-DE-PAGE" not in sortie.getvalue() and "[og:description]" in sortie.getvalue(),
          "le journal porte des nombres, et AUCUN extrait de la page")
    with contextlib.redirect_stdout(io.StringIO()):
        vide = fetch_feeds.rapport_descriptions([{"link": "https://z.example/", "description": ""}])
    check(vide is None, "sans page mesurée, le rapport se tait")


def test_duree_par_source():
    """Chaque source porte le temps de sa collecte dans `sources_health`.

    Trois pièges, chacun avec son contrôle : la pause de politesse entre deux
    flux du même hôte ne compte pas dans la source ; une reprise coûte les
    DEUX tentatives ; et une source jamais mesurée dit `None`, pas zéro.
    """
    print("\n[durée] le temps de collecte de chaque source")
    import fetch_feeds

    appels = {}

    def collecte(feed, decoded_cache=None, http_state=None):
        appels[feed["id"]] = appels.get(feed["id"], 0) + 1
        time.sleep(0.05)
        if feed["id"] == "reprise" and appels[feed["id"]] == 1:
            return [], {"raw_count": 0, "not_modified": False, "injoignable": True}, ["x"]
        return [], {"raw_count": 1, "not_modified": False}, ["ok"]

    sources = [{"id": "a", "name": "A", "url": "https://meme.example/a"},
               {"id": "b", "name": "B", "url": "https://meme.example/b"},
               # Quatre flux sur un hôte : chaines_par_hote en fait trois files,
               # donc le quatrième attend dans la file du premier. Avec deux
               # seulement, personne n'attendait et la pause n'était pas testée.
               {"id": "c", "name": "C", "url": "https://meme.example/c"},
               {"id": "d", "name": "D", "url": "https://meme.example/d"},
               {"id": "reprise", "name": "R", "url": "https://autre.example/r"}]
    pause, reprise = fetch_feeds.HOST_PAUSE, fetch_feeds.REPRISE_PAUSE
    fetch_feeds.HOST_PAUSE, fetch_feeds.REPRISE_PAUSE = 0.4, 0.0
    try:
        res = fetch_feeds.fetch_all_feeds(sources, {}, {}, collecte=collecte)
    finally:
        fetch_feeds.HOST_PAUSE, fetch_feeds.REPRISE_PAUSE = pause, reprise
    d = {k: v[1]["duree_ms"] for k, v in res.items()}
    check(all(40 <= d[k] < 300 for k in ("a", "b", "c", "d")),
          "une source dure ce que dure SA collecte, pas la pause de 400 ms qui la précède (%s)"
          % {k: d[k] for k in ("a", "b", "c", "d")})
    check(appels["reprise"] == 2 and 90 <= d["reprise"] < 400,
          "une source reprise coûte ses deux tentatives (%d ms pour %d appels)"
          % (d["reprise"], appels["reprise"]))

    feeds_avant = fetch_feeds.FEEDS
    fetch_feeds.FEEDS = [{"id": "m", "name": "M", "url": "", "official": False},
                         {"id": "n", "name": "N", "url": "", "official": False}]
    try:
        sante = {h["id"]: h for h in fetch_feeds.build_sources_health(
            [], {"m": {"raw_count": 1, "duree_ms": 1234}, "n": {"raw_count": 1}}, {})}
    finally:
        fetch_feeds.FEEDS = feeds_avant
    check(sante["m"]["duree_ms"] == 1234 and sante["n"]["duree_ms"] is None,
          "sources_health porte la durée, et None quand elle n'a pas été mesurée")


def test_fetch_parallele_identique():
    print("\n== Récupération parallèle : résultat identique au séquentiel ==")
    import fetch_feeds

    sources = _fausses_sources()

    def parcours(resultats):
        """Rejoue la fusion et renvoie l'état final, comparable."""
        all_items, links_index, newly = [], {}, []
        infos, counts, inchanges, _refuses = fetch_feeds.merge_results(
            sources, resultats, all_items, links_index, newly,
            decoded_cache={}, afficher=False)
        return all_items, newly, infos, counts, inchanges

    # Référence : récupération strictement séquentielle, comme avant.
    sequentiel = {f["id"]: _fausse_collecte(f) for f in sources}
    attendu = parcours(sequentiel)

    # Nouveau chemin : récupération parallèle.
    parallele = fetch_feeds.fetch_all_feeds(sources, {}, {}, collecte=_fausse_collecte)
    obtenu = parcours(parallele)

    check(set(parallele) == set(sequentiel), "toutes les sources sont revenues, aucune perdue")
    check(obtenu[0] == attendu[0], "liste finale des articles identique (contenu ET ordre)")
    check(obtenu[1] == attendu[1], "liste des nouveautés identique")
    # `duree_ms` est une MESURE (elle change à chaque passage) et non un
    # contenu : la comparer ferait échouer ce test au hasard. Tout le reste de
    # l'état doit rester identique, et la mesure doit exister partout.
    def sans_duree(infos):
        return {k: {c: v for c, v in i.items() if c != "duree_ms"} for k, i in infos.items()}
    check(sans_duree(obtenu[2]) == sans_duree(attendu[2]), "état HTTP par source identique")
    check(all(isinstance(i.get("duree_ms"), int) and i["duree_ms"] >= 0 for i in obtenu[2].values())
          and not any("duree_ms" in i for i in attendu[2].values()),
          "et le chemin parallèle mesure la durée de chaque source (le séquentiel de référence, non)")
    check(obtenu[3] == attendu[3], "compteurs de nouveautés par source identiques")
    check(obtenu[4] == attendu[4], "nombre de sources inchangées identique")

    # Le cas piégeux : l'article commun n'est gardé qu'une fois, et les 34
    # autres sources doivent s'empiler derrière dans l'ordre de FEEDS.
    communs = [i for i in obtenu[0] if i["title"] == "Le meme article partout"]
    check(len(communs) == 1, "l'article publié par les 35 sources n'est stocké qu'une fois")
    check(communs[0]["source"] == sources[0]["name"],
          "il est attribué à la PREMIÈRE source de la liste, pas à la plus rapide")
    empile = [s["source"] for s in (communs[0].get("extraSources") or [])]
    check(empile == [f["name"] for f in sources[1:]],
          "les 34 autres sources s'empilent derrière dans l'ordre de FEEDS")


def test_libelle_actu_majeure():
    print("\n[notif] le ton change quand plusieurs rédactions couvrent le même sujet")

    def art(sources, officiel=False):
        return {"title": "peu importe", "official": officiel,
                "extraSources": [{"source": f"src{i}"} for i in range(sources - 1)]}

    seuil = feed_store.HOT_SOURCE_THRESHOLD
    sous = feed_store.libelle_recap([art(seuil - 1), art(1)])
    sur = feed_store.libelle_recap([art(seuil), art(1)])

    check("Actu majeure" not in sous, "sous le seuil, le libellé reste celui de routine")
    check("Actu majeure" in sur and str(seuil) in sur,
          "au seuil, le libellé annonce l'alerte et le nombre de rédactions")
    check("2 nouveaux articles" in sur,
          "le décompte habituel reste présent dans l'alerte")

    # Aucun titre d'article, y compris en alerte — la règle posée le 29/08.
    check("peu importe" not in sur, "toujours aucun titre d'article, même en alerte")

    # Le libellé calculé sur les articles et celui calculé sur trois nombres sont
    # le même texte : la ligne d'aperçu du message Discord en dépend.
    for lot in ([art(1)], [art(seuil)], [art(seuil + 3), art(1, True)]):
        n = len(lot)
        off = sum(1 for i in lot if i.get("official"))
        check(feed_store.libelle_recap(lot)
              == feed_store.libelle_recap_depuis_comptes(n, off, feed_store.nb_sources_max(lot)),
              f"les deux écritures du libellé sont identiques ({feed_store.nb_sources_max(lot)} sources)")

    check(feed_store.nb_sources_max([]) == 0, "un lot vide ne fait pas planter le comptage")
    check(feed_store.nb_sources_max([{"title": "x"}]) == 1,
          "un article sans extraSources compte pour une source")


def test_promotion_entre_passages():
    print("\n[notif] un sujet qui devient majeur au fil des passages")
    import fetch_feeds

    seuil = feed_store.HOT_SOURCE_THRESHOLD
    titre = "Rockstar annonce la date de sortie de GTA 6"

    def art(source, lien, date="2026-08-29T08:00:00+00:00"):
        return {"title": titre, "link": lien, "date": date, "source": source,
                "official": False, "rockstarmag": False, "specialist": False,
                "lang": "en", "image": None, "description": "", "source_link": None}

    # L'article existe déjà, repris par seuil-1 rédactions. Une de plus le
    # fait basculer — mais elle arrive dans un passage ULTÉRIEUR, donc c'est
    # un doublon : rien de « nouveau » à annoncer. Sans le signal de
    # promotion, l'utilisateur ne serait jamais prévenu.
    connu = art("IGN", "https://ign.com/a")
    connu["extraSources"] = [{"source": f"Redac{i}"} for i in range(seuil - 2)]
    # Les distracteurs sont PLUS ANCIENS : l'article connu doit rester dans
    # la fenêtre de comparaison, sinon on testerait le bug déjà corrigé
    # ailleurs plutôt que la promotion.
    historique = [connu] + [art("Vieux", f"https://v/{i}", "2026-08-01T00:00:00+00:00")
                            for i in range(300)]
    for vieux in historique[1:]:
        vieux["title"] = f"Sujet sans rapport {vieux['link']}"
    index = {i["link"]: i for i in historique}

    feeds = [{"id": "z", "name": "GameSpot", "url": "https://z.test/rss"}]
    resultats = {"z": ([art("GameSpot", "https://gamespot.com/a")],
                       {"raw_count": 1, "not_modified": False}, [])}
    neufs, promus = [], []
    fetch_feeds.merge_results(feeds, resultats, historique, index, neufs, {},
                              afficher=False, promus=promus)

    check(neufs == [], "la reprise est bien un doublon : aucun article nouveau")
    check(len(promus) == 1, "le sujet qui franchit le seuil est signalé comme promu")
    check(1 + len(promus[0].get("extraSources") or []) == seuil,
          f"il compte désormais {seuil} rédactions")

    # Sans promotion, il n'y aurait rien à dire. Avec, l'alerte part quand
    # même — c'est tout l'intérêt.
    check(feed_store.nb_sources_max(promus) >= feed_store.HOT_SOURCE_THRESHOLD,
          "l'alerte se déclenche sur la seule promotion, sans article nouveau")
    libelle = feed_store.libelle_recap([], promus)
    check("Actu majeure" in libelle, "le libellé annonce bien l'alerte")
    check("0 nouvel" not in libelle,
          "sans article nouveau, on n'annonce pas « 0 nouvel article »")

    check(feed_store.libelle_recap_depuis_comptes(0, 0, feed_store.nb_sources_max(promus)) == libelle,
          "les deux écritures du libellé restent identiques sur une promotion seule")

    # Une reprise DE PLUS ne doit pas réalerter : le sujet est déjà majeur.
    resultats2 = {"z": ([art("Kotaku", "https://kotaku.com/a")],
                        {"raw_count": 1, "not_modified": False}, [])}
    promus2 = []
    fetch_feeds.merge_results(feeds, resultats2, historique, index, [], {},
                              afficher=False, promus=promus2)
    check(promus2 == [], "un sujet déjà majeur ne réalerte pas à chaque reprise")


def test_suivi_sources_muettes():
    print("\n[sources] alerte après une panne de 24 h, pas après 6 passages")
    import fetch_feeds
    from datetime import timedelta

    heures = fetch_feeds.DEAD_SOURCE_HOURS
    t0 = datetime(2026, 8, 30, 8, 0, tzinfo=timezone.utc)

    def sante(statut):
        return [{"id": "a", "name": "VG247", "status": statut}]

    def passage(suivi, statut, apres_heures):
        return fetch_feeds.suivre_sources_muettes(
            sante(statut), suivi, maintenant=t0 + timedelta(hours=apres_heures))

    # Une panne courte ne déclenche rien, quel que soit le NOMBRE de
    # passages : c'est tout l'intérêt de compter en heures. Dix passages en
    # deux heures restent deux heures de panne.
    suivi = {}
    for i in range(10):
        suivi, alertes = passage(suivi, "muette", i * 0.2)
        check(alertes == [], f"panne de {i * 0.2:.1f} h sur {i + 1} passages : rien")
    check("a" in suivi, "la source est suivie, avec la date de son premier échec")
    check(suivi["a"]["depuis"] == t0.isoformat(),
          "la date retenue est celle du PREMIER échec, pas du dernier")

    # Juste avant le seuil : toujours rien.
    suivi, alertes = passage(suivi, "muette", heures - 0.1)
    check(alertes == [], f"à {heures - 0.1} h : toujours rien")

    # Au seuil : une alerte, une seule.
    suivi, alertes = passage(suivi, "muette", heures)
    check(len(alertes) == 1 and alertes[0]["type"] == "tombee",
          f"à {heures} h de panne continue, une alerte « tombée » part")
    check(alertes[0]["name"] == "VG247", "l'alerte nomme la source")
    check(alertes[0]["heures"] >= heures,
          "et donne la durée en heures, pas un nombre de passages")

    for h in (heures + 1, heures + 5, heures + 30):
        suivi, alertes = passage(suivi, "muette", h)
        check(alertes == [],
              f"panne prolongée à {h} h : aucune répétition "
              f"(sinon 48 messages par jour)")

    # Le retour demande DEUX passages réussis d'affilée.
    suivi, alertes = passage(suivi, "ok", heures + 31)
    check(alertes == [], "une seule réussite ne suffit pas à annoncer le retour")
    check("a" in suivi, "le chronomètre tourne encore, la reprise n'est pas confirmée")
    suivi, alertes = passage(suivi, "ok", heures + 32)
    check(len(alertes) == 1 and alertes[0]["type"] == "retour",
          "au second passage réussi d'affilée, le retour est annoncé")
    check(suivi == {},
          "et la source sort du suivi, pas conservée pour rien dans feed.json")

    suivi, alertes = passage(suivi, "ok", heures + 33)
    check(alertes == [], "une source qui va bien ne dit rien")

    # LE CAS IGN. Une source qui alterne réussite et échec ne doit pas
    # échapper à la détection : sans la reprise confirmée, la moindre
    # réussite remettrait le chronomètre à zéro et l'alerte ne partirait
    # jamais, alors que la source est cassée la moitié du temps.
    suivi = {}
    alertes = []
    for i in range(60):
        suivi, alertes = passage(suivi, "muette" if i % 2 == 0 else "ok", i)
        if alertes:
            break
    check(any(a["type"] == "tombee" for a in alertes),
          "une source qui alterne un passage sur deux finit par être signalée")
    check(i >= heures,
          f"et pas avant le seuil : signalée à {i} h de clignotement")

    # Le pendant : une source vraiment rétablie ne traîne pas dans le suivi.
    suivi = {}
    for statut, h in (("muette", 0), ("muette", 1), ("ok", 2), ("ok", 3)):
        suivi, alertes = passage(suivi, statut, h)
        check(alertes == [], f"hoquet court ({statut}) : silence radio")
    check(suivi == {}, "et le chronomètre est bien effacé après deux réussites")

    # Un flux qui répond 304 est vivant : build_sources_health le classe
    # « ok », donc il ne doit jamais entrer dans le comptage.
    suivi, alertes = fetch_feeds.suivre_sources_muettes(sante("tarie"), {})
    check(alertes == [] and suivi == {},
          "une source « tarie » (vivante mais sans actu) n'est pas une panne")

    # Migration : l'ancien format était un simple nombre de passages, sans
    # date. On repart de maintenant plutôt que d'inventer une ancienneté —
    # ça retarde une alerte, ça n'en fabrique jamais une fausse.
    suivi, alertes = passage({"a": 5}, "muette", 0)
    check(alertes == [], "un ancien compteur ne déclenche pas d'alerte immédiate")
    check(suivi["a"]["depuis"] == t0.isoformat(),
          "il est converti en chronomètre démarré maintenant")


def test_chaine_youtube_rockstar():
    print("\n[sources] la chaîne YouTube de Rockstar dans l'onglet Rockstar")
    import fetch_feeds

    yt = next(f for f in fetch_feeds.FEEDS if f["id"] == "rockstar-youtube")
    check(yt.get("official") is True, "la chaîne est déclarée officielle")

    # Sans official_domains, la vérification de domaine retirerait ce statut
    # à chaque passage (les liens pointent vers youtube.com, pas
    # rockstargames.com) et les vidéos n'apparaîtraient JAMAIS dans l'onglet
    # Rockstar de l'app, qui filtre précisément sur ce statut.
    check(fetch_feeds.lien_officiel("https://www.youtube.com/watch?v=abc",
                                    fetch_feeds.domaines_officiels(yt)),
          "un lien YouTube conserve le statut officiel pour CETTE source")
    check(not fetch_feeds.lien_officiel("https://www.youtube.com/watch?v=abc",
                                        fetch_feeds.OFFICIAL_DOMAINS),
          "mais pas avec les domaines par défaut : la règle reste stricte ailleurs")

    # La passe rétroactive doit respecter la même règle, sinon elle
    # déclasserait les vidéos à chaque exécution.
    videos = [{"official": True, "source": "Rockstar Games (YouTube)",
               "link": "https://www.youtube.com/watch?v=abc"},
              {"official": True, "source": "Rockstar Games (officiel EN)",
               "link": "https://www.youtube.com/watch?v=xyz"}]
    fetch_feeds.recheck_official_status(videos)
    check(videos[0]["official"] is True,
          "la vidéo de la chaîne garde son statut à la repasse rétroactive")
    check(videos[1]["official"] is False,
          "un lien YouTube venu d'une AUTRE source officielle est bien déclassé")

    # Le titre : une vidéo « Trailer 3 » ne contient aucun mot-clé GTA 6.
    # Sans le supplément, elle serait rejetée le jour qui compte.
    check(fetch_feeds.passe_le_filtre(yt, "Trailer 3", ""),
          "« Trailer 3 » est retenu (c'est tout l'objet du mot-clé ajouté)")
    check(fetch_feeds.passe_le_filtre(yt, "Grand Theft Auto VI: Trailer 3", ""),
          "un titre explicite passe aussi")
    check(not fetch_feeds.passe_le_filtre(yt, "Red Dead Online: Blood Money", ""),
          "le contenu Red Dead reste écarté : le filtre n'est pas désactivé")
    check(not fetch_feeds.passe_le_filtre(yt, "GTA Online Weekly Update", ""),
          "les mises à jour GTA Online sans « trailer » restent écartées")

    # Aucune contamination des autres sources officielles.
    rs = next(f for f in fetch_feeds.FEEDS if f["id"] == "rockstar-en")
    check(fetch_feeds.mots_cles_officiels(rs) == fetch_feeds.OFFICIAL_KEYWORDS,
          "les autres sources officielles gardent les mots-clés d'origine")
    check(not fetch_feeds.passe_le_filtre(rs, "Trailer 3", ""),
          "« Trailer 3 » reste rejeté partout ailleurs")
    check(tuple(fetch_feeds.domaines_officiels(rs)) == fetch_feeds.OFFICIAL_DOMAINS,
          "et leurs domaines d'origine")


def test_officiel_strict_et_langues_rockstar():
    print("\n[officiel] ce que Rockstar publie, et rien d'autre (23/09/2026)")
    import fetch_feeds, feed_store, tempfile, types
    ff = fetch_feeds
    D = ff.OFFICIAL_DOMAINS

    # ---- Domaines : le nom d'hôte, strictement ----
    check(ff.lien_officiel("https://www.rockstargames.com/newswire/article/1/x", D),
          "www.rockstargames.com est officiel")
    check(ff.lien_officiel("https://support.rockstargames.com/VI", D)
          and ff.lien_officiel("https://store.rockstargames.com/fr", D)
          and ff.lien_officiel("https://ir.take2games.com/news", D)
          and ff.lien_officiel("https://rockstargames.com/VI", D),
          "le domaine nu et ses vrais sous-domaines (support, store, ir) restent officiels")
    for faux in ("https://faux-rockstargames.com/gta6",
                 "https://rockstargames.com.arnaque.net/gta6",
                 "https://rockstargames.com@arnaque.net/gta6",
                 "https://arnaque.net/?u=rockstargames.com"):
        check(not ff.lien_officiel(faux, D),
              f"{faux} n'est PAS officiel — `in netloc` l'acceptait jusqu'au 23/09/2026")
    check(ff.statut_rockstarmag("https://www.rockstarmag.fr/a") is True
          and ff.statut_rockstarmag("https://pasrockstarmag.fr/a") is False,
          "même règle stricte pour Rockstar Mag")

    # ---- Social Club : le contenu des joueurs ----
    sc = "https://socialclub.rockstargames.com/job/gtav/MR7WC_66fEexGbljW_m1eA"
    rs = next(f for f in ff.FEEDS if f["id"] == "rockstar-en")
    check(ff.statut_officiel(sc, rs) is False,
          "une page Social Club n'est pas officielle, même trouvée par la source officielle "
          "(« Follow affmalyt on yt by DEV_GTA6 », 22/09/2026)")
    stock = [{"title": "Follow affmalyt on yt by DEV_GTA6 in Grand Theft Auto Online",
              "link": sc, "source": rs["name"], "official": True}]
    ff.recheck_official_status(stock)
    check(stock[0]["official"] is False,
          "la repasse rétroactive la déclasse au passage suivant — sans rien retirer du fil")

    # ---- Langues : liste explicite, jamais « deux lettres » ----
    de = "https://www.rockstargames.com/de/newswire/article/7599a881942544/album"
    mx = "https://www.rockstargames.com/mx/newswire/article/7599a881942544/album"
    en = "https://www.rockstargames.com/newswire/article/7599a881942544/album"
    fr = "https://www.rockstargames.com/fr/newswire/article/7599a881942544/album"
    # br, es et it ont rejoint la liste le 09/10/2026, signalés par
    # audit_donnees.py exactement comme le mécanisme le prévoit. Mesuré
    # avant de décider : 10 des 12 articles du Newswire de l'historique y
    # sont en plusieurs langues, et celui des stations de radio y figure
    # QUATRE fois (en, fr, es, br).
    br = "https://www.rockstargames.com/br/newswire/article/7599a881942544/album"
    es = "https://www.rockstargames.com/es/newswire/article/7599a881942544/album"
    it = "https://store.rockstargames.com/it/merchandise/buy-gta-vi-album"
    ru = "https://www.rockstargames.com/ru/newswire/article/7599a881942544/album"
    # Le 13/10, quatre jours après avoir écarté br/es/it/ru, l'audit a
    # signalé /zh/ — et c'était la SIXIÈME copie du même article des
    # stations de radio. Le mécanisme a fonctionné comme prévu : l'audit
    # nomme la langue, elle rejoint la liste, une ligne.
    zh = "https://www.rockstargames.com/zh/newswire/article/o3982oa93a23k4/radio"
    for url, langue in ((de, "allemande"), (mx, "mexicaine"), (br, "brésilienne"),
                        (es, "espagnole"), (it, "italienne"), (ru, "russe"),
                        (zh, "chinoise")):
        check(ff.page_rockstar_hors_langue(url),
              "la version %s est écartée" % langue)
    check(not ff.page_rockstar_hors_langue(en) and not ff.page_rockstar_hors_langue(fr),
          "l'anglais et le français passent")
    check(not ff.page_rockstar_hors_langue("https://www.rockstargames.com/VI/music")
          and not ff.page_rockstar_hors_langue("https://www.rockstargames.com/vi/music"),
          "/VI/ — les pages du jeu — n'est pas une langue, en majuscules comme en minuscules")

    # LE GARDE-FOU À LA SOURCE, et pas seulement sur le comportement.
    #
    # Le contrôle au-dessus vérifie que /VI/ passe AUJOURD'HUI. Celui-ci
    # verrouille la cause : « vi » ne doit jamais entrer dans la liste. Le
    # jour où quelqu'un lira l'avertissement de audit_donnees.py — « préfixe
    # jamais vu, à ajouter si ce n'est ni de l'anglais ni du français » — et
    # prendra /VI/ pour du vietnamien, ce sont 16 pages Rockstar qui
    # disparaîtraient du fil ET de l'archive, en silence. Le commentaire le
    # dit depuis le 23/09 ; rien ne l'empêchait.
    check("vi" not in ff.LANGUES_ROCKSTAR_ECARTEES,
          "« vi » n'est PAS dans la liste des langues écartées — c'est le "
          "nom du jeu, pas le vietnamien (%s)" % (ff.LANGUES_ROCKSTAR_ECARTEES,))
    check(all(len(l) == 2 and l.islower() for l in ff.LANGUES_ROCKSTAR_ECARTEES),
          "et la liste ne contient que des codes à deux lettres minuscules, "
          "comparables au premier segment du chemin")
    check(not ff.page_rockstar_hors_langue("https://www.gamekult.com/de/gta6"),
          "la règle ne vaut que pour le site de Rockstar")

    # À la collecte : écartées avant d'exister.
    liens = [en, de, mx, fr, "https://www.rockstargames.com/VI/music", sc]
    flux = types.SimpleNamespace(
        status=200, bozo=False, version="rss20", href=None, etag=None, modified=None,
        entries=[{"title": f"Grand Theft Auto VI {n}", "summary": "", "link": l,
                  "published": datetime.now(timezone.utc).isoformat()}
                 for n, l in enumerate(liens)])
    vrai = ff.feedparser.parse
    ff.feedparser.parse = lambda *a, **k: flux
    try:
        items, _, journal = ff.collect_feed_items(
            {"id": "t", "name": "Rockstar Games (officiel EN)", "official": True,
             "url": "https://example.org/rss", "lang": "en"}, {}, {})
    finally:
        ff.feedparser.parse = vrai
    retenus = [i["link"] for i in items]
    check(de not in retenus and mx not in retenus and len(items) == 4,
          f"la collecte écarte l'allemand et le mexicain, garde les 4 autres ({len(items)})")
    check(any("2 page(s) Rockstar dans une autre langue" in l for l in journal),
          "et le journal dit combien elle en a écarté")
    officiels = {i["link"]: i["official"] for i in items}
    check(officiels[sc] is False and officiels[en] is True and officiels[fr] is True,
          "à la collecte, Social Club entre comme article ordinaire, le Newswire comme officiel")

    # Ce qui était déjà publié : l'article et l'« autre source ».
    fil = [{"title": "Album (de)", "link": de, "date": "2026-09-17T12:00:00+00:00"},
           {"title": "Album", "link": en, "date": "2026-09-17T12:00:00+00:00",
            "extraSources": [{"link": mx, "name": "Rockstar"}]},
           {"title": "Album FR", "link": fr, "date": "2026-09-17T12:00:00+00:00",
            "extraSources": [{"link": mx, "name": "Rockstar"},
                             {"link": "https://www.ign.com/a", "name": "IGN"}]}]
    fil = ff.retire_pages_hors_langue(fil)
    check([i["link"] for i in fil] == [en, fr],
          "la page allemande déjà publiée quitte le fil, l'anglaise et la française restent")
    check("extraSources" not in fil[0]
          and [x["link"] for x in fil[1]["extraSources"]] == ["https://www.ign.com/a"],
          "la version mexicaine rattachée comme « autre source » part aussi, les autres restent")
    check(ff.retire_pages_hors_langue(list(fil)) == fil, "idempotente")
    ordre = ff.main.__code__.co_names
    check("retire_pages_hors_langue" in ordre, "main() l'appelle")

    # Et l'archive, qui garde par construction ce qui sort du fil.
    with tempfile.TemporaryDirectory() as rep:
        feed_store.archiver([{"title": "Album (de)", "link": de,
                              "date": "2026-09-17T12:00:00+00:00"},
                             {"title": "Album", "link": en,
                              "date": "2026-09-17T12:00:00+00:00"}], rep)
        ecrits = feed_store.archiver(fil, rep, exclure=ff.page_rockstar_hors_langue)
        mois = [i["link"] for i in feed_store.lire_mois("2026-09", rep)]
        check(de not in mois and en in mois and fr in mois,
              "l'archive oublie la page allemande et garde le reste")
        check(ecrits == {"2026-09": 2}, f"le mois est bien réécrit ({ecrits})")
        check(feed_store.archiver(fil, rep, exclure=ff.page_rockstar_hors_langue) == {},
              "au passage suivant, rien à réécrire")
        feed_store.archiver([{"title": "x", "link": de,
                              "date": "2026-09-18T12:00:00+00:00"}], rep,
                            exclure=ff.page_rockstar_hors_langue)
        check(de not in [i["link"] for i in feed_store.lire_mois("2026-09", rep)],
              "et un article exclu qu'on lui tend n'y rentre pas")
    src = open("fetch_feeds.py", encoding="utf-8").read()
    # L'exclusion passée à archiver couvre les DEUX règles depuis le
    # 06/10/2026 : la mauvaise langue d'une page Rockstar, et les pages de
    # cours de jeton. L'archive n'a pas d'autre moyen d'oublier.
    appel = src[src.index("mois_ecrits = feed_store.archiver("):]
    appel = appel[:appel.index("\n    index_archives")]
    check("exclure=" in appel and "page_rockstar_hors_langue" in appel,
          "main() archive en excluant les pages Rockstar hors langue")
    check("page_de_cotation_crypto" in appel,
          "et les pages de cotation, sinon l'archive garderait ce que le fil "
          "vient de retirer")

    # L'audit fait voir ce que la liste explicite ne connaît pas encore.
    import audit_donnees
    def codes(liens):
        items = [{"title": "t", "link": l, "date": "2026-09-17T12:00:00+00:00",
                  "source": "S"} for l in liens]
        return {a["code"]: a for a in audit_donnees.audite({"items": items})}
    # L'exemple était /es/ jusqu'au 09/10/2026. Il a cessé d'en être un le
    # jour où l'audit l'a signalé pour de vrai et où es a rejoint la liste :
    # c'est la boucle complète du mécanisme, et c'est ce test qui l'a vue se
    # refermer. /pl/ prend le relais — jamais vu dans l'historique.
    c = codes(["https://www.rockstargames.com/pl/newswire/article/1/x",
               "https://www.rockstargames.com/VI/music",
               "https://www.rockstargames.com/fr/newswire/article/1/x"])
    check("rockstar-langue-inconnue" in c
          and c["rockstar-langue-inconnue"]["exemples"] == ["/pl/ : 1 lien(s)"],
          "une langue jamais vue (/pl/) est signalée — et seulement elle, ni /VI/ ni /fr/")
    check(c["rockstar-langue-inconnue"]["gravite"] == "info", "en simple info : rien n'est cassé")
    c = codes([de])
    check("rockstar-langue-ecartee" in c and "rockstar-langue-inconnue" not in c,
          "une page écartée encore présente est signalée comme telle")
    check(not {"rockstar-langue-ecartee", "rockstar-langue-inconnue"} & set(codes([en, fr])),
          "un fil propre ne déclenche rien")


def test_garde_fou_archives():
    print("\n[collecte] les archives ne sont pas des nouvelles")
    import fetch_feeds
    from datetime import datetime, timedelta, timezone

    maintenant = datetime(2026, 8, 29, 12, 0, tzinfo=timezone.utc)
    plafond = fetch_feeds.MAX_ARTICLE_AGE_DAYS

    def il_y_a(jours):
        return (maintenant - timedelta(days=jours)).isoformat()

    check(not fetch_feeds.trop_vieux(il_y_a(0), maintenant), "un article du jour passe")
    check(not fetch_feeds.trop_vieux(il_y_a(plafond), maintenant),
          f"un article de {plafond} jours passe encore (le seuil est un « au-delà »)")
    check(fetch_feeds.trop_vieux(il_y_a(plafond + 1), maintenant),
          f"un article de {plafond + 1} jours est écarté")

    # Le cas réel du 29/08 : la recherche Google News restreinte au domaine
    # VG247 a remonté 8 articles de 2022 à 2024, annoncés comme « nouveaux ».
    check(fetch_feeds.trop_vieux("2024-07-26T00:00:00+00:00", maintenant),
          "reproduction : l'archive VG247 de 2024 aurait été écartée")
    check(fetch_feeds.trop_vieux("2022-02-04T00:00:00+00:00", maintenant),
          "reproduction : celle de 2022 aussi")

    # LE piège : une date absente ou illisible ne doit PAS valoir 1970.
    # normalize_date renvoie "" quand le flux ne fournit aucune date, et
    # parse_date_key retombe sur DATE_FLOOR — traiter ça comme « vieux de
    # 56 ans » viderait tout flux mal daté.
    check(not fetch_feeds.trop_vieux("", maintenant), "sans date : on garde (dans le doute)")
    check(not fetch_feeds.trop_vieux(None, maintenant), "date absente : on garde")
    check(not fetch_feeds.trop_vieux("pas une date", maintenant), "date illisible : on garde")

    # Une date dans le futur (horloge d'éditeur mal réglée) ne doit pas non
    # plus faire disparaître l'article.
    futur = (maintenant + timedelta(days=3)).isoformat()
    check(not fetch_feeds.trop_vieux(futur, maintenant), "date future : on garde")


def test_dedup_meme_passage():
    print("\n[dedup] deux rédactions, même sujet, même passage")
    import fetch_feeds

    # LE bug : les nouveaux articles étaient ajoutés à la FIN de all_items,
    # donc hors des `all_items[:TITLE_SIMILARITY_WINDOW]` que consultait
    # find_duplicate. Dès que l'historique dépassait la taille de la
    # fenêtre, deux sources publiant le même sujet dans le même passage
    # n'étaient plus jamais rapprochées. Conséquence mesurée sur le vrai
    # feed.json avant correctif : 13 doublons manifestes dans les 400
    # articles les plus récents, et le badge « N SOURCES » plafonné à 3
    # (donc jamais affiché, le seuil étant à 4).
    #
    # Le test balaie de part et d'autre de la fenêtre : c'est exactement
    # là que le comportement basculait.
    titre = "GTA 6 First Gameplay Details Reveal the Return of RPG Mechanics"
    redactions = [
        {"id": "a", "name": "IGN", "url": "https://a.test/rss"},
        {"id": "b", "name": "IGN France", "url": "https://b.test/rss"},
        {"id": "c", "name": "GameSpot", "url": "https://c.test/rss"},
    ]

    def art(source, titre_, lien, date="2026-08-29T08:00:00+00:00"):
        return {"title": titre_, "link": lien, "date": date, "source": source,
                "official": False, "rockstarmag": False, "specialist": False,
                "lang": "en", "image": None, "description": "", "source_link": None}

    def passage(nb_vieux):
        resultats = {
            f["id"]: ([art(f["name"], titre, f"https://{f['id']}.test/article")],
                      {"raw_count": 1, "not_modified": False}, [])
            for f in redactions
        }
        # Les vieux articles sont DEVANT (plus récents dans le tri) pour
        # reproduire l'historique réel, où les nouveaux arrivants sont
        # repoussés hors de la fenêtre.
        historique = [art("Ancienne source", f"Sujet sans rapport numero {i}",
                          f"https://vieux.test/{i}", "2026-08-30T00:00:00+00:00")
                      for i in range(nb_vieux)]
        index = {i["link"]: i for i in historique}
        neufs = []
        fetch_feeds.merge_results(redactions, resultats, historique, index,
                                  neufs, {}, afficher=False)
        garde = [i for i in historique if i["source"] != "Ancienne source"]
        sources = 1 + len(garde[0].get("extraSources") or []) if garde else 0
        return len(neufs), sources

    fenetre = fetch_feeds.TITLE_SIMILARITY_WINDOW
    for nb in (0, fenetre - 1, fenetre, fenetre + 1, fenetre * 6):
        ajoutes, sources = passage(nb)
        check(ajoutes == 1,
              f"{nb} articles en base : un seul gardé sur trois (obtenu : {ajoutes})")
        check(sources == 3,
              f"{nb} articles en base : les 3 rédactions sont comptées (obtenu : {sources})")

    # Le seuil « actu majeure » doit rester atteignable : c'était le fond du
    # problème, un compteur plafonné à 3 avec un seuil à 4.
    check(fetch_feeds.HOT_SOURCE_THRESHOLD <= len(redactions) + 1,
          "le seuil d'actu majeure reste atteignable par le comptage réel")


def test_les_flux_directs_journal_du_geek_sont_rebranches():
    print("\n[sources] les articles des deux flux Journal du Geek retirés sont rebranchés")
    import fetch_feeds
    items = [{"source": nom, "link": "https://www.journaldugeek.com/x",
              "extraSources": [{"source": nom, "link": "https://www.journaldugeek.com/y"}]}
             for nom in ("Journal du Geek (tag)", "Journal du Geek (flux natif)")]
    fetch_feeds.repare_noms_de_sources(items)
    noms = {i["source"] for i in items} | {i["extraSources"][0]["source"] for i in items}
    check(noms == {"Journal du Geek"}, "les quatre étiquettes passent à « Journal du Geek » (%s)" % sorted(noms))


def test_retirer_une_source_ne_laisse_pas_ses_articles():
    print("\n[données réelles] une source retirée ne laisse rien derrière elle")
    import json, collections, fetch_feeds
    if not os.path.exists("docs/feed.json"):
        print("  (ignoré : docs/feed.json introuvable)")
        return

    # Les DEUX fichiers, pas seulement le gros. `feed-recent.json` est
    # l'extrait de 300 articles que l'app télécharge EN PREMIER (voir
    # `urlAllegee()` dans index.html) : ne verrouiller que `feed.json`
    # laisserait le seul fichier réellement lu au démarrage hors de portée.
    # Le trou a été constaté le 15/09/2026, en résolvant le conflit du
    # retrait de VG247 — l'extrait annonçait encore 50 sources.
    fichiers = [f for f in ("docs/feed.json", "docs/feed-recent.json")
                if os.path.exists(f)]
    for chemin in fichiers:
        _verifie_flux_sans_source_fantome(chemin, fetch_feeds)


def _verifie_flux_sans_source_fantome(chemin, fetch_feeds):
    import json, collections
    d = json.load(open(chemin, encoding="utf-8"))
    nom = os.path.basename(chemin)

    # Retirer une source de FEEDS arrête les NOUVEAUX articles, mais ne
    # touche pas à ceux déjà stockés : la fusion les conserve, c'est même
    # tout son travail. Conséquence : une source supprimée continue
    # d'apparaître dans le flux, sous un nom qui n'existe plus nulle part
    # dans le code. Constaté le 15/09/2026 en retirant VG247 — 8 articles
    # de 2022 à 2024 seraient restés à traîner en bas du fil.
    #
    # Ces articles-là sont les pires à débusquer : ils sont vieux, donc en
    # bas du tri par date, donc invisibles à l'usage. Rien ne les signale.
    #
    # Un nom qui figure dans SOURCES_RENOMMEES n'est pas orphelin : il a un
    # successeur déclaré, et repare_noms_de_sources() le rebranche au
    # prochain passage. Le fichier publié, lui, porte forcément encore
    # l'ancien nom entre le renommage et ce passage — l'exiger corrigé ici
    # reviendrait à demander au test de prédire l'avenir. Ce qu'on interdit,
    # c'est le nom qui ne mène à RIEN : ni à une source, ni à un successeur.
    connus = {f["name"] for f in fetch_feeds.FEEDS}
    rebranchables = set(fetch_feeds.SOURCES_RENOMMEES)
    orphelins = collections.Counter(
        i["source"] for i in d["items"]
        if i["source"] not in connus and i["source"] not in rebranchables
        and i["source"] not in fetch_feeds.NOMS_CONSERVES)
    check(not orphelins,
          "%s : aucun article ne vient d'une source absente de FEEDS%s"
          % (nom, "" if not orphelins
             else " — %s" % dict(orphelins.most_common(3))))

    # Et le successeur déclaré doit exister : une table de renommage qui
    # pointe vers un nom absent de FEEDS ne rebrancherait rien du tout, en
    # silence, tout en faisant passer le contrôle ci-dessus.
    morts = sorted(n for n, (cible, _) in fetch_feeds.SOURCES_RENOMMEES.items()
                   if cible not in connus)
    check(not morts,
          "chaque renommage déclaré vise une source qui existe%s"
          % ("" if not morts else " — %s" % morts))

    # Les « autres sources » portent le même nom que l'article principal.
    # Les oublier laissait un article afficher, sous son nom corrigé, des
    # reprises encore étiquetées à l'ancien.
    reprises = collections.Counter(
        a["source"] for i in d["items"] for a in (i.get("extraSources") or [])
        if a.get("source") and a["source"] not in connus
        and a["source"] not in rebranchables
        and a["source"] not in fetch_feeds.NOMS_CONSERVES)
    check(not reprises,
          "%s : aucune reprise ne cite une source absente de FEEDS%s"
          % (nom, "" if not reprises else " — %s" % dict(reprises.most_common(3))))

    # Même chose pour les journaux de santé : une source retirée qui reste
    # dans sources_health se compterait dans le « 48/48 » du bandeau, et
    # afficherait éternellement une ligne tarie pour une source qui n'est
    # plus interrogée.
    # SOURCES_RETIREES : le robot n'a pas encore réécrit le fichier au moment de
    # la PR qui retire une source, et on ne l'édite jamais à la main.
    ids = {f["id"] for f in fetch_feeds.FEEDS}
    check(not (ids & fetch_feeds.SOURCES_RETIREES),
          "aucune source déclarée retirée n'est encore dans FEEDS")
    ids |= fetch_feeds.SOURCES_RETIREES
    # Le suivi des sources muettes est un DICTIONNAIRE : `true` publié par la PR M (panne du 21/11/2026) faisait planter ce contrôle sans dire pourquoi, puis le robot.
    check(isinstance(d.get("sources_silence", {}), dict),
          "%s : sources_silence est un dictionnaire (valeur lue : %r)" % (nom, d.get("sources_silence")))
    for cle in ("sources_health", "sources_silence", "sources_entries_history",
                "sources_declining", "feed_http_state"):
        valeurs = d.get(cle) or []
        if not isinstance(valeurs, (list, dict)):
            continue                                   # déjà signalé ci-dessus, sans planter le contrôle
        restants = ([s["id"] for s in valeurs if s["id"] not in ids]
                    if isinstance(valeurs, list)
                    else [k for k in valeurs if k not in ids])
        check(not restants,
              "%s : %s ne parle que de sources existantes%s"
              % (nom, cle, "" if not restants else " — reste %s" % restants[:3]))

    # Le compteur peut être EN RETARD sur FEEDS, jamais en avance, et
    # l'asymétrie est le fond du sujet.
    #
    # Écrit d'abord en égalité stricte, cette vérification a échoué au
    # premier AJOUT de sources (15/09/2026) : les fichiers annonçaient 47,
    # FEEDS en déclarait 50, et c'était parfaitement normal — le robot
    # n'avait pas encore tourné. Un fichier qui ignore une source neuve se
    # corrige tout seul au passage suivant ; rien n'est faux, rien n'est
    # perdu, il n'y a rien à faire.
    #
    # Le retard est donc toléré. L'avance, non : un compteur SUPÉRIEUR à
    # FEEDS veut dire que le fichier compte une source qui n'existe plus,
    # et celui-là ne se corrige pas tout seul. C'est exactement le défaut
    # que ce test entier a été écrit pour attraper, et les contrôles de
    # fantômes ci-dessus le nomment déjà source par source — cette ligne
    # n'est que le filet.
    compteur = d.get("sources_count")
    # `ids` compte en plus les sources retirées pas encore purgées par le robot.
    check(isinstance(compteur, int) and compteur <= len(ids),
          "%s : le compteur du bandeau annonce %s sources, FEEDS en déclare "
          "%d — un retard est normal (le robot n'a pas encore tourné), une "
          "avance signalerait une source fantôme"
          % (nom, compteur, len(fetch_feeds.FEEDS)))
    # `total_articles` compte le flux ENTIER dans les deux fichiers : dans
    # l'extrait il dépasse donc volontairement le nombre de lignes présentes,
    # c'est lui qu'affiche le bandeau « 2 572 articles ». On le compare au
    # fichier complet, jamais à len(items) de l'extrait.
    complet = json.load(open("docs/feed.json", encoding="utf-8"))
    attendu = len(complet["items"])
    check(d.get("total_articles") == attendu,
          "%s : le total annoncé (%s) vaut le nombre d'articles réellement "
          "présents dans le flux complet (%d)"
          % (nom, d.get("total_articles"), attendu))
    check(len(d["items"]) <= attendu,
          "%s : l'extrait (%d) ne dépasse pas le flux complet (%d)"
          % (nom, len(d["items"]), attendu))


def test_identifiants_de_sources_uniques():
    print("\n== Identifiants des vraies sources ==")
    import fetch_feeds
    ids = [f["id"] for f in fetch_feeds.FEEDS]
    doublons = sorted({i for i in ids if ids.count(i) > 1})
    # Les résultats de la récupération parallèle sont rangés par identifiant :
    # deux sources partageant le même id verraient l'une écraser l'autre, et
    # la seconde serait traitée deux fois. En séquentiel c'était sans effet,
    # d'où ce garde-fou explicite.
    check(not doublons, f"les {len(ids)} identifiants de sources sont uniques"
                        + (f" — DOUBLONS : {doublons}" if doublons else ""))
    check(all(f.get("id") for f in fetch_feeds.FEEDS), "aucune source sans identifiant")


def test_chaines_par_hote():
    print("\n== Découpage en files par domaine ==")
    import fetch_feeds

    sources = _fausses_sources()
    chaines = fetch_feeds.chaines_par_hote(sources, par_hote=3)

    plat = [f["id"] for c in chaines for f in c]
    check(sorted(plat) == sorted(f["id"] for f in sources),
          "chaque source apparaît une fois et une seule")

    from urllib.parse import urlparse
    par_domaine = {}
    for chaine in chaines:
        domaines = {urlparse(f["url"]).netloc for f in chaine}
        check(len(domaines) == 1, f"une file ne mélange jamais deux domaines ({domaines})")
        par_domaine.setdefault(domaines.pop(), []).append(chaine)

    check(len(par_domaine["rss.app"]) == 3, "les 10 flux rss.app tiennent en 3 files, pas 10")
    check(len(par_domaine["news.google.com"]) == 3, "les 6 flux Google News tiennent en 3 files")
    check(len(par_domaine["site0.example"]) == 1, "un domaine à flux unique n'a qu'une file")

    check(fetch_feeds.chaines_par_hote(sources, 3) == chaines,
          "le découpage est déterministe : mêmes sources, mêmes files")


def test_plafond_par_domaine():
    print("\n== Politesse : plafond de requêtes simultanées par domaine ==")
    import fetch_feeds
    import threading
    from urllib.parse import urlparse

    verrou = threading.Lock()
    en_cours = {}
    maxi = {}

    def collecte_observee(feed, decoded_cache=None, http_state=None):
        hote = urlparse(feed["url"]).netloc
        with verrou:
            en_cours[hote] = en_cours.get(hote, 0) + 1
            maxi[hote] = max(maxi.get(hote, 0), en_cours[hote])
        time.sleep(0.05)  # laisse le temps aux autres fils de se chevaucher
        with verrou:
            en_cours[hote] -= 1
        return [], {"raw_count": 0, "not_modified": False}, []

    fetch_feeds.fetch_all_feeds(_fausses_sources(), {}, {}, collecte=collecte_observee)

    check(maxi.get("rss.app", 0) <= fetch_feeds.PER_HOST_LIMIT,
          f"rss.app n'a jamais reçu plus de {fetch_feeds.PER_HOST_LIMIT} requêtes à la fois "
          f"(observé : {maxi.get('rss.app')})")
    check(maxi.get("news.google.com", 0) <= fetch_feeds.PER_HOST_LIMIT,
          f"news.google.com non plus (observé : {maxi.get('news.google.com')})")
    check(max(maxi.values()) > 1, "mais plusieurs sources tournent bien en parallèle")


def test_source_qui_plante():
    print("\n== Une source qui casse n'emporte pas les autres ==")
    import fetch_feeds

    sources = _fausses_sources()
    cassee = sources[4]["id"]

    def collecte_capricieuse(feed, decoded_cache=None, http_state=None):
        if feed["id"] == cassee:
            raise RuntimeError("le serveur a renvoyé n'importe quoi")
        return _fausse_collecte(feed)

    resultats = fetch_feeds.fetch_all_feeds(sources, {}, {}, collecte=collecte_capricieuse)

    check(len(resultats) == len(sources), "toutes les sources ont une entrée, y compris celle qui a cassé")
    items, info, journal = resultats[cassee]
    check(items == [], "la source cassée ne renvoie aucun article")
    check(info["not_modified"] is False, "elle n'est pas comptée comme « inchangée »")
    check(any("échec inattendu" in l for l in journal), "l'échec est tracé dans le journal")
    check(resultats[sources[5]["id"]][0] != [], "les autres sources ont bien été récupérées")


def test_reprise_apres_echec_passager():
    print("\n== Une source qui échoue une fois est réessayée, une seule fois ==")
    import fetch_feeds

    sources = _fausses_sources()
    capricieuse = sources[3]["id"]
    appels = collections.Counter()
    etats_vus = {}

    def collecte(feed, decoded_cache=None, http_state=None):
        appels[feed["id"]] += 1
        etats_vus.setdefault(feed["id"], []).append(http_state)
        if feed["id"] == capricieuse and appels[feed["id"]] == 1:
            # Exactement le symptôme du 30/08/2026 : YouTube renvoie 500,
            # puis répond normalement un instant plus tard.
            return [], {"raw_count": 0, "not_modified": False,
                        "http_status": 500, "not_a_feed": True}, [
                f"[{feed['name']}] récupération...", "  PAS UN FLUX — HTTP 500"]
        return _fausse_collecte(feed)

    pause = fetch_feeds.REPRISE_PAUSE
    fetch_feeds.REPRISE_PAUSE = 0
    try:
        resultats = fetch_feeds.fetch_all_feeds(
            sources, {}, {"peu importe": {}}, collecte=collecte)
    finally:
        fetch_feeds.REPRISE_PAUSE = pause

    items, info, journal = resultats[capricieuse]
    check(appels[capricieuse] == 2, "la source en échec a été interrogée deux fois")
    check(all(appels[f["id"]] == 1 for f in sources if f["id"] != capricieuse),
          "aucune des sources saines n'a été redemandée")
    check(items != [], "le second essai a rattrapé les articles")
    check(info.get("raw_count") == 2, "c'est le résultat du second essai qui fait foi")
    check(any("HTTP 500" in l for l in journal),
          "le journal garde la trace du premier échec, sinon la panne rattrapée "
          "disparaîtrait des logs")
    check(any("seconde tentative" in l for l in journal),
          "et dit explicitement qu'il y a eu une reprise")
    check(etats_vus[capricieuse][1] is None,
          "la reprise part sans validateurs : on veut une réponse complète, "
          "pas un « rien n'a changé » portant sur un contenu qu'on n'a pas")

    # Une source qui échoue TOUJOURS ne doit pas déclencher de troisième essai.
    def toujours_cassee(feed, decoded_cache=None, http_state=None):
        appels[feed["id"]] += 1
        return [], {"raw_count": 0, "not_modified": False,
                    "http_status": 404, "not_a_feed": True}, [f"[{feed['name']}] ko"]

    appels.clear()
    fetch_feeds.REPRISE_PAUSE = 0
    try:
        fetch_feeds.fetch_all_feeds(sources[:2], {}, {}, collecte=toujours_cassee)
    finally:
        fetch_feeds.REPRISE_PAUSE = pause
    check(all(n == 2 for n in appels.values()),
          "une source durablement cassée est réessayée une fois, pas en boucle")


def test_reprise_choix_des_cas():
    print("\n== Ce qui mérite une reprise, et ce qui n'en mérite pas ==")
    import fetch_feeds

    merite = fetch_feeds.merite_reprise
    check(merite({"raw_count": 0, "http_status": 500}) is True,
          "500 : erreur du serveur, réessayable")
    check(merite({"raw_count": 0, "http_status": 404, "not_a_feed": True}) is True,
          "404 : réessayé quand même — les deux chaînes YouTube de Rockstar en ont "
          "renvoyé un le 30/08 entre 61 passages normaux et un retour à 200")
    check(merite({"raw_count": 0, "http_status": 403, "not_a_feed": True}) is True,
          "403 : blocage anti-robot, souvent intermittent")
    check(merite({"raw_count": 0, "injoignable": True}) is True,
          "panne réseau sans code HTTP : réessayable")
    check(merite({"raw_count": 0, "http_status": 200, "not_a_feed": True}) is True,
          "200 mais ce n'est pas un flux : page de blocage déguisée, réessayable")

    check(merite({"raw_count": 0, "not_modified": True}) is False,
          "304 : le serveur a répondu, rien à rattraper")
    check(merite({"raw_count": 12, "http_status": 200}) is False,
          "une source qui a rapporté des entrées n'est pas réessayée")
    check(merite({"raw_count": 0, "http_status": 301,
                  "redirect": "https://ailleurs.example/feed"}) is False,
          "une redirection obtenue sans validateurs renverra la même au second "
          "essai — c'est l'URL dans FEEDS qu'il faut corriger, et la réessayer "
          "masquerait le déménagement")

    # Le cas IGN. Une redirection obtenue AVEC validateurs n'est pas la même
    # mesure : la reprise part sans eux, donc ce n'est pas la même requête.
    # Sans cette nuance, IGN resterait cassée un passage sur deux — la règle
    # « une redirection ne se réessaie pas » l'aurait écartée pile dans le
    # cas où la reprise la répare.
    check(merite({"raw_count": 0, "http_status": 302, "conditionnelle": True,
                  "not_a_feed": True,
                  "redirect": "https://www.ign.com/rss/articles/feed"}) is True,
          "une redirection obtenue AVEC validateurs se réessaie : la reprise "
          "est inconditionnelle, ce n'est pas la même requête")
    check(merite({"raw_count": 0, "http_status": 200}) is False,
          "un flux valide mais vide n'est pas une panne : ne pas le redemander "
          "à chaque passage")
    check(merite({"raw_count": 0, "http_status": 302, "conditionnelle": True,
                  "redirect": "https://ailleurs.example/feed"}) is False,
          "et une redirection qui aboutit à un flux valide mais vide reste "
          "hors reprise, conditionnelle ou non")


def test_validateurs_lies_a_leur_url():
    print("\n== Les validateurs HTTP appartiennent à une URL, pas à une source ==")
    import fetch_feeds

    # Le piège : feed_http_state est indexé par identifiant de source. Quand
    # l'URL change (Kotaku /rss -> /feed le 30/08/2026), l'etag de l'ancienne
    # adresse serait envoyé à la nouvelle. Deux chemins d'un même site
    # partagent souvent le même backend : le serveur peut répondre 304, et le
    # robot noterait « inchangé » pour un flux qu'il n'a jamais lu.
    feed = {"id": "kotaku", "name": "Kotaku", "url": "https://kotaku.com/feed",
            "official": False}
    vus = {}

    def faux_parse(url, agent=None, etag=None, modified=None):
        vus["etag"] = etag
        vus["modified"] = modified
        return types.SimpleNamespace(status=200, bozo=False, entries=[],
                                     version="rss20", href=url,
                                     etag="neuf", modified="demain")

    vrai = fetch_feeds.feedparser.parse
    fetch_feeds.feedparser.parse = faux_parse
    try:
        perime = {"kotaku": {"url": "https://kotaku.com/rss",
                             "etag": "ancien", "modified": "hier"}}
        _, info, journal = fetch_feeds.collect_feed_items(feed, {}, perime)
        check(vus["etag"] is None and vus["modified"] is None,
              "un validateur obtenu pour une autre adresse n'est pas renvoyé")
        check(any("autre adresse" in l for l in journal),
              "et le journal dit pourquoi le flux est redemandé en entier")
        check(info.get("url") == feed["url"],
              "l'état enregistré retient l'adresse à laquelle il se rapporte")

        check(info.get("conditionnelle") is False,
              "et note que la requête est partie sans validateurs — c'est ce que "
              "la reprise lit pour décider si une redirection vaut un second essai")

        a_jour = {"kotaku": {"url": "https://kotaku.com/feed",
                             "etag": "bon", "modified": "hier"}}
        _, info, _ = fetch_feeds.collect_feed_items(feed, {}, a_jour)
        check(vus["etag"] == "bon",
              "quand l'adresse correspond, la requête conditionnelle est bien faite")
        check(info.get("conditionnelle") is True,
              "et la réponse est marquée comme obtenue avec validateurs")

        sans_url = {"kotaku": {"etag": "legs", "modified": "hier"}}
        fetch_feeds.collect_feed_items(feed, {}, sans_url)
        check(vus["etag"] is None,
              "un état enregistré avant ce champ est écarté : un téléchargement "
              "complet une fois vaut mieux qu'un 304 sur un contenu inconnu")
    finally:
        fetch_feeds.feedparser.parse = vrai


def test_miniature_youtube():
    print("\n[images] la vignette d'une vidéo YouTube, et pas le lecteur Flash")
    import fetch_feeds

    # Le contenu réel du flux Atom de YouTube, tel qu'il arrivait le
    # 30/08/2026 : media:content EXISTE mais c'est l'ancienne URL du
    # lecteur Flash, pas une image. Comme il était pris en premier sans
    # regarder ce qu'il annonçait, les 17 vidéos du fil enregistraient
    # cette adresse — et l'app, qui masque une image cassée, ne montrait
    # aucune vignette.
    class Entree:
        media_content = [{"url": "https://www.youtube.com/v/0H94XV8aPVY?version=3",
                          "medium": "video",
                          "type": "application/x-shockwave-flash"}]
        media_thumbnail = [{"url": "https://i.ytimg.com/vi/0H94XV8aPVY/hqdefault.jpg",
                            "width": "480", "height": "360"}]

    trouvee = fetch_feeds.image_du_flux(Entree())
    check(trouvee == "https://i.ytimg.com/vi/0H94XV8aPVY/hqdefault.jpg",
          "c'est media:thumbnail qui est retenu, pas le lecteur vidéo")
    check("youtube.com/v/" not in (trouvee or ""),
          "l'URL du lecteur Flash n'est plus jamais enregistrée comme image")

    # La ceinture : même sans media:thumbnail, l'adresse reste calculable.
    class SansVignette:
        media_content = Entree.media_content
        media_thumbnail = []

    check(fetch_feeds.image_du_flux(SansVignette()) is None,
          "sans vignette déclarée, le flux ne fournit rien plutôt qu'un faux")
    check(fetch_feeds.vignette_youtube("https://www.youtube.com/watch?v=0H94XV8aPVY")
          == "https://i.ytimg.com/vi/0H94XV8aPVY/hqdefault.jpg",
          "et la vignette se déduit du lien, sans appel réseau")
    for lien in ("https://youtu.be/0H94XV8aPVY",
                 "https://www.youtube.com/embed/0H94XV8aPVY",
                 "https://www.youtube.com/shorts/0H94XV8aPVY",
                 "https://www.youtube.com/watch?list=PL1&v=0H94XV8aPVY"):
        check(fetch_feeds.vignette_youtube(lien) is not None,
              f"identifiant reconnu dans {lien[:44]}")
    check(fetch_feeds.vignette_youtube("https://kotaku.com/un-article") is None,
          "et rien n'est inventé pour un lien qui n'est pas une vidéo")


def test_reparation_vignettes_stockees():
    print("\n[images] les vidéos déjà publiées récupèrent leur vignette")
    import fetch_feeds

    # Corriger la collecte ne suffit pas : un article déjà connu n'y
    # repasse jamais. Sans cette passe rétroactive, les 17 vidéos du fil
    # garderaient l'URL du lecteur Flash indéfiniment — c'est-à-dire que
    # rien n'aurait changé à l'écran, qui est le seul endroit qui compte.
    items = [
        {"link": "https://www.youtube.com/watch?v=TXsd53UiklU",
         "image": "https://www.youtube.com/v/TXsd53UiklU?version=3"},
        {"link": "https://kotaku.com/article",
         "image": "https://pic.clubic.com/v1/images/2178880/raw"},
        {"link": "https://gta6times.com/news/machin",
         "image": "https://gta6times.com/news/machin/opengraph-image"},
        {"link": "https://exemple.fr/a", "image": None},
    ]
    fetch_feeds.repare_vignettes_stockees(items)

    check(items[0]["image"] == "https://i.ytimg.com/vi/TXsd53UiklU/hqdefault.jpg",
          "la vidéo retrouve sa vraie miniature")
    check(items[1]["image"] == "https://pic.clubic.com/v1/images/2178880/raw",
          "une image de CDN sans extension n'est pas touchée")
    check(items[2]["image"] == "https://gta6times.com/news/machin/opengraph-image",
          "une route qui génère une image Open Graph non plus "
          "(c'est du Next.js, pas un défaut)")
    check(items[3]["image"] is None,
          "un article sans image reste sans image, le scraping s'en charge")

    # Idempotence : la passe tourne à chaque passage, elle ne doit pas
    # dériver au fil des exécutions.
    avant = [i["image"] for i in items]
    fetch_feeds.repare_vignettes_stockees(items)
    check([i["image"] for i in items] == avant,
          "rejouer la réparation ne change plus rien")


def test_media_content_non_declare_reste_accepte():
    print("\n[images] on n'écarte que ce qui s'annonce comme n'étant pas une image")
    import fetch_feeds

    # Le risque de la correction : beaucoup de CDN servent de vraies images
    # depuis des chemins sans extension et sans rien déclarer. Rejeter par
    # défaut ferait perdre des dizaines de vignettes valides — vérifié sur
    # les 1269 images publiées le 30/08/2026 (Clubic, Jerusalem Post,
    # Unsplash). On ne rejette donc que sur une déclaration explicite.
    def entree(media):
        return type("E", (), {"media_content": [media], "media_thumbnail": []})()

    cdn = "https://pic.clubic.com/v1/images/2178880/raw"
    check(fetch_feeds.image_du_flux(entree({"url": cdn})) == cdn,
          "un média sans medium ni type est gardé : c'est le cas des CDN")
    check(fetch_feeds.image_du_flux(entree({"url": cdn, "medium": "image"})) == cdn,
          "un média déclaré image est gardé")
    check(fetch_feeds.image_du_flux(entree({"url": cdn, "type": "image/jpeg"})) == cdn,
          "un type image/* aussi")
    check(fetch_feeds.image_du_flux(entree({"url": cdn, "medium": "video"})) is None,
          "un medium video est écarté")
    check(fetch_feeds.image_du_flux(entree({"url": cdn, "type": "video/mp4"})) is None,
          "un type video/* aussi")
    check(fetch_feeds.image_du_flux(entree({"url": cdn, "type": "audio/mpeg"})) is None,
          "et un podcast n'est pas une vignette")

    # Une entrée sans aucun média ne doit pas casser : c'est le cas le plus
    # fréquent, et le scraping og:image prend le relais plus tard.
    check(fetch_feeds.image_du_flux(type("E", (), {})()) is None,
          "une entrée sans média ne lève pas d'erreur")


def test_sonde_decouvre_les_flux_declares():
    print("\n[sonde] quand ce n'est pas un flux, demander à la page où est le sien")
    import fetch_feeds

    # Essayer des adresses au hasard n'apprend rien sur un site qui répond
    # 500 pour tout chemin inconnu — mesuré le 30/08/2026 sur
    # rockstargames.com, où une adresse inventée de toutes pièces renvoyait
    # 500 comme les six candidates. La page, elle, déclare ses flux.
    html = """<html><head>
      <link rel="alternate" type="application/rss+xml" href="/newswire/feed.rss">
      <link rel="alternate" type="application/atom+xml" href="https://ailleurs.fr/atom">
      <link rel="alternate" type="text/html" href="/version-imprimable">
      <link rel="stylesheet" href="/style.css">
    </head><body>rien</body></html>"""

    class Reponse:
        text = html

    vrai = fetch_feeds.requests.get
    fetch_feeds.requests.get = lambda *a, **k: Reponse()
    try:
        trouves = fetch_feeds.flux_declares("https://exemple.fr/newswire")
    finally:
        fetch_feeds.requests.get = vrai

    check("https://exemple.fr/newswire/feed.rss" in trouves,
          "une adresse relative est résolue contre celle de la page")
    check("https://ailleurs.fr/atom" in trouves,
          "une adresse absolue est gardée telle quelle")
    check(not any("imprimable" in t for t in trouves),
          "un rel=alternate qui n'est pas un flux est ignoré")
    check(not any("style" in t for t in trouves),
          "et une feuille de style n'est pas un flux non plus")

    # Une page illisible ne doit pas faire exploser la sonde : elle est là
    # pour diagnostiquer, pas pour ajouter une panne de plus.
    def boum(*a, **k):
        raise RuntimeError("réseau coupé")
    fetch_feeds.requests.get = boum
    try:
        check(fetch_feeds.flux_declares("https://exemple.fr/x") == [],
              "une page injoignable renvoie une liste vide, sans lever")
    finally:
        fetch_feeds.requests.get = vrai


def test_titres_numerotes_pas_fusionnes():
    print("\n[doublons] « Trailer 1 » et « Trailer 2 » sont deux vidéos")
    import fetch_feeds

    # 0,966 de similarité pour un chiffre d'écart : très au-dessus du seuil
    # de 0,75, alors que ce sont deux vidéos séparées d'un an et demi.
    # Constaté en versant les bandes-annonces dans l'historique — le
    # Trailer 2 disparaissait, absorbé par le Trailer 1, et se retrouvait
    # crédité comme « autre source » de celui-ci. Le Trailer 3 sortira
    # avant novembre.
    t1 = "Grand Theft Auto VI Trailer 1"
    t2 = "Grand Theft Auto VI Trailer 2"
    check(fetch_feeds.title_similarity(t1, t2) >= fetch_feeds.SIMILARITY_THRESHOLD,
          "les deux titres passent le seuil de similarité — d'où le piège")
    check(fetch_feeds.titres_dune_meme_serie(t1, t2),
          "mais ils sont reconnus comme deux numéros d'une même série")

    for a, b in (("Extended Look Part 3", "Extended Look Part 4"),
                 ("GTA 6 sort en 2026", "GTA 6 sort en 2027"),
                 ("GTA 6 repoussé", "GTA 5 repoussé")):
        check(fetch_feeds.titres_dune_meme_serie(a, b),
              f"« {a} » et « {b} » ne sont pas le même sujet")

    # Et l'inverse : le garde-fou ne doit pas empêcher les vraies fusions.
    for a, b in (("GTA 6 Trailer 2", "GTA 6 Trailer 2"),
                 ("GTA 6 : la map dévoilée", "GTA 6 : la map devoilee"),
                 ("GTA 6 arrive", "GTA 6 arrive enfin")):
        check(not fetch_feeds.titres_dune_meme_serie(a, b),
              f"« {a} » et « {b} » restent fusionnables")

    # Le garde-fou agit bien DANS find_duplicate, pas seulement en théorie.
    existant = [{"title": t1, "link": "https://youtu.be/aaaaaaaaaaa"}]
    item = {"title": t2, "link": "https://youtu.be/bbbbbbbbbbb"}
    check(fetch_feeds.find_duplicate(item, existant, {}, existant, {}) is None,
          "le Trailer 2 n'est plus absorbé par le Trailer 1")
    meme = {"title": t1, "link": "https://youtu.be/ccccccccccc"}
    check(fetch_feeds.find_duplicate(meme, existant, {}, existant, {}) is not None,
          "mais deux fois le même titre restent bien un doublon")


def test_description_video_youtube():
    print("\n[archive] lire titre et date d'une vidéo sans clé d'API")
    import fetch_feeds

    class FausseReponse:
        def __init__(self, texte="", data=None, code=200):
            self.text = texte
            self._data = data
            self.status_code = code
            self.ok = code == 200

        def json(self):
            return self._data

    vrai = fetch_feeds.requests.get
    try:
        page = {"html": ""}

        def faux_get(url, **kw):
            if "oembed" in url:
                return FausseReponse(data={"title": "Grand Theft Auto VI Trailer 2"})
            return FausseReponse(texte=page["html"])

        fetch_feeds.requests.get = faux_get

        check(fetch_feeds.decris_video_youtube("pas une url") is None,
              "un lien qui n'est pas une vidéo est refusé")

        # Cinq écritures possibles : la page d'une vidéo ne rend pas le même
        # balisage selon qu'elle sert une fiche complète ou une version
        # allégée. Le premier essai n'avait trouvé la date que sur 1 vidéo
        # sur 5 — chercher une seule forme ne suffit pas.
        for balise in ('<meta itemprop="datePublished" content="2025-05-06">',
                       '<meta itemprop="uploadDate" content="2025-05-06">',
                       '"datePublished":"2025-05-06"',
                       '"uploadDate":"2025-05-06"',
                       '"publishDate":"2025-05-06"'):
            page["html"] = balise
            infos = fetch_feeds.decris_video_youtube(
                "https://youtu.be/VQRLujxTm3c")
            check(infos["date"] == "2025-05-06",
                  f"date lue dans {balise[:34]}…")

        check(infos["id"] == "VQRLujxTm3c", "l'identifiant est extrait du lien")
        check(infos["title"] == "Grand Theft Auto VI Trailer 2",
              "le titre vient d'oEmbed")
        # image attend une URL, pas l'identifiant nu : lui passer `vid`
        # renvoyait None sans broncher.
        check(infos["image"] and "VQRLujxTm3c" in infos["image"],
              "la miniature est déduite du lien complet")

        # LE piège : `publishedTimeText` porte un texte relatif, et peut
        # appartenir à une vidéo recommandée dans la marge. Le 30/08/2026 il
        # a rendu « 2 days ago » pour le Trailer 2, sorti en 2025. Une date
        # fausse est PIRE que pas de date : elle range la vidéo au mauvais
        # endroit du fil et plus rien ne vient la corriger.
        page["html"] = '"publishedTimeText":{"simpleText":"2 days ago"}'
        infos = fetch_feeds.decris_video_youtube("https://youtu.be/VQRLujxTm3c")
        check(infos["date"] is None,
              "une date relative est refusée, jamais repêchée")

        # Réseau en panne : on rend ce qu'on a, on ne lève pas.
        def get_qui_explose(url, **kw):
            raise RuntimeError("réseau coupé")

        fetch_feeds.requests.get = get_qui_explose
        infos = fetch_feeds.decris_video_youtube("https://youtu.be/VQRLujxTm3c")
        check(infos and infos["id"] == "VQRLujxTm3c" and infos["date"] is None,
              "réseau coupé : la fonction rend l'identifiant sans planter")
    finally:
        fetch_feeds.requests.get = vrai


def test_miniatures_seulement_sur_les_nouveaux():
    print("\n[miniatures] la recherche ne porte que sur les articles du passage")
    html = open("fetch_feeds.py", encoding="utf-8").read()

    # LE fait que j'avais supposé au lieu de le lire. Voyant 76 articles sans
    # miniature dans le fil, j'ai déduit qu'ils étaient redemandés à chaque
    # passage — 3 648 requêtes par jour — et livré un garde-fou contre une
    # répétition qui n'existait pas. Le journal disait « 1 article(s) ».
    #
    # La fonction ne reçoit que newly_added : un article n'y passe qu'une
    # fois dans sa vie. Verrouillé ici pour que la même erreur ne se refasse
    # pas, dans un sens ou dans l'autre.
    #
    # Une seule exception depuis le 06/10/2026, et elle est NOMMÉE :
    # `vignettes_perdues`, les articles d'historique dont la réparation
    # rétroactive vient d'effacer la vignette grise de Google News. Ils
    # n'ont plus d'image du tout ; sans cette ligne, personne n'irait leur
    # en chercher une. Ce n'est pas un balayage de l'historique — la liste
    # ne contient que ce que le passage a lui-même modifié.
    check("fetch_missing_images(newly_added + vignettes_perdues)" in html,
          "la recherche de miniatures porte sur les nouveaux articles, "
          "plus les seuls articles que la réparation vient de priver d'image")
    check("existing_items, _redecodes, vignettes_perdues = redecode_liens_stockes" in html,
          "et cette liste vient bien de la passe de réparation, pas d'un "
          "filtre sur tout l'historique")
    check(html.count("fetch_missing_images(") == 2,
          "elle n'est appelée qu'à cet endroit — définition comprise")
    # redecode_archives cherche les miniatures des articles SORTIS du fil,
    # et par une fonction injectable : c'est ce qui la rend testable sans
    # réseau. Elle ne doit pas appeler fetch_missing_images en dur.
    corps_archives = html[html.index("def redecode_archives"):html.index("def recheck_official_status")]
    check("cherche_miniatures(" in corps_archives
          and "fetch_missing_images(" not in corps_archives,
          "l'archive passe par la fonction injectée, jamais en dur")

    # Le garde-fou retiré ne doit pas revenir sans preuve : son abandon après
    # 7 jours privait de miniature les archives, qui arrivent justement avec
    # une date ancienne.
    for mort in ("og_absente", "OG_ABANDON_JOURS", "merite_une_miniature"):
        check(mort not in html, f"le garde-fou inutile n'est pas revenu ({mort})")


def test_recuperation_des_miniatures():
    print("\n[miniatures] la récupération en parallèle")
    import fetch_feeds

    vrai = fetch_feeds.fetch_og_image
    try:
        appels = []

        def faux(url, timeout=8):
            appels.append(url)
            return None if "muet" in url else f"{url}/og.jpg"

        fetch_feeds.fetch_og_image = faux

        # On ne va chercher que ce qui manque : re-télécharger une image
        # déjà connue coûterait une requête par article à chaque passage.
        items = [
            {"title": "A", "link": "https://a.tld/1", "image": "deja.jpg"},
            {"title": "B", "link": "https://b.tld/2", "image": None},
            {"title": "C", "link": "https://muet.tld/3", "image": ""},
            {"title": "D", "link": None, "image": None},
        ]
        fetch_feeds.fetch_missing_images(items)
        check(sorted(appels) == ["https://b.tld/2", "https://muet.tld/3"],
              "on n'interroge que les articles sans image ET avec un lien")
        check(items[0]["image"] == "deja.jpg", "une image déjà là n'est pas touchée")
        check(items[1]["image"] == "https://b.tld/2/og.jpg", "celle trouvée est posée")
        check(not items[2].get("image"),
              "une page sans og:image laisse l'article sans image, sans planter")
        check(items[3].get("image") is None, "un article sans lien est ignoré")

        appels.clear()
        fetch_feeds.fetch_missing_images([{"title": "E", "link": "x", "image": "y"}])
        check(appels == [], "rien à chercher → aucune requête")

        # Une page qui explose ne doit pas emporter le passage entier : les
        # autres miniatures doivent quand même arriver.
        def explose(url, timeout=8):
            if "boom" in url:
                raise RuntimeError("page cassée")
            return f"{url}/og.jpg"

        fetch_feeds.fetch_og_image = explose
        mixte = [{"title": "F", "link": "https://boom.tld/1", "image": None},
                 {"title": "G", "link": "https://ok.tld/2", "image": None}]
        fetch_feeds.fetch_missing_images(mixte)
        check(mixte[1]["image"] == "https://ok.tld/2/og.jpg",
              "une page qui plante n'empêche pas les autres d'aboutir")
    finally:
        fetch_feeds.fetch_og_image = vrai


def test_fenetre_en_heures():
    print("\n[doublons] la fenêtre se compte en heures, pas en articles")
    import fetch_feeds
    from datetime import datetime, timedelta, timezone

    base = datetime(2026, 8, 27, 12, 0, tzinfo=timezone.utc)

    def art(heures, n):
        return {"title": f"Article {n}", "link": f"https://ex.tld/{n}",
                "date": (base - timedelta(hours=heures)).isoformat()}

    # Comptée en articles, la fenêtre se refermait exactement quand il aurait
    # fallu qu'elle s'ouvre : 200 articles valaient 50 h en régime normal
    # mais 16 h le 27/08/2026, jour à 293 articles. Le robot voyait donc le
    # moins loin quand il se passait quelque chose.
    dense = [art(h * 0.05, n) for n, h in enumerate(range(600))]  # 30 h serrées
    fen = fetch_feeds.fenetre_recente(dense, heures=24)
    check(all(f in dense for f in fen), "la fenêtre ne contient que des articles du fil")
    plus_vieux = min(fetch_feeds.feed_store.parse_date_key(f["date"]) for f in fen)
    check((base - plus_vieux).total_seconds() / 3600 <= 24.01,
          "aucun article plus vieux que la durée demandée")

    # Plancher : trois jours creux ne doivent pas réduire la fenêtre à rien.
    # Sans lui, une accalmie rendrait la déduplication myope.
    creux = [art(h * 12, n) for n, h in enumerate(range(400))]
    fen = fetch_feeds.fenetre_recente(creux, heures=24)
    check(len(fen) == fetch_feeds.TITLE_SIMILARITY_WINDOW,
          f"sur un fil calme, on compare quand même aux "
          f"{fetch_feeds.TITLE_SIMILARITY_WINDOW} derniers")

    # Plafond : rien n'interdit à un événement futur de produire des
    # milliers d'articles en trois jours ; le coût doit rester borné.
    # Le déluge doit dépasser le plafond, sinon le test ne vérifie rien —
    # il est donc dimensionné SUR le plafond plutôt que sur une constante
    # recopiée, qui devenait fausse à la première remontée du plafond.
    deluge = [art(h * 0.001, n)
              for n, h in enumerate(range(fetch_feeds.FENETRE_MAX * 2))]
    check(len(fetch_feeds.fenetre_recente(deluge, heures=72))
          == fetch_feeds.FENETRE_MAX,
          f"et jamais plus de {fetch_feeds.FENETRE_MAX}, quel que soit le pic")

    check(fetch_feeds.fenetre_recente([]) == [], "un fil vide ne casse rien")

    # Le tri est refait dans la fonction : lui passer une liste en désordre
    # ne doit pas lui faire prendre les mauvais articles.
    desordre = [art(200, 0), art(1, 1), art(100, 2), art(2, 3)]
    fen = fetch_feeds.fenetre_recente(desordre, heures=24)
    check(fen[0]["link"].endswith("/1"),
          "la fenêtre trie elle-même, elle ne suppose pas l'ordre")


def test_source_renommee():
    print("\n[données] une source débaptisée retrouve son nom")
    import fetch_feeds

    # Neuf articles portaient « RockstarMag.fr » au 30/08/2026, un nom
    # absent de FEEDS : ils ne comptaient plus pour la santé de leur source
    # et l'audit les signalait sans fin.
    ancien, (nouveau, domaine) = next(iter(fetch_feeds.SOURCES_RENOMMEES.items()))
    items = [{"title": "A", "source": ancien,
              "link": f"https://www.{domaine}/gta6-article"}]
    fetch_feeds.repare_noms_de_sources(items)
    check(items[0]["source"] == nouveau,
          f"« {ancien} » devient « {nouveau} »")

    # Le domaine doit confirmer : ce qui compte est QUI PUBLIE. Un article
    # d'ailleurs qui porterait ce nom par accident n'est pas rebranché.
    ailleurs = [{"title": "B", "source": ancien, "link": "https://autre.tld/x"}]
    fetch_feeds.repare_noms_de_sources(ailleurs)
    check(ailleurs[0]["source"] == ancien,
          "un lien sur un autre domaine n'est pas rebranché")

    intact = [{"title": "C", "source": "IGN", "link": "https://ign.com/x"}]
    fetch_feeds.repare_noms_de_sources(intact)
    check(intact[0]["source"] == "IGN", "les autres sources ne bougent pas")

    # Idempotente, comme toutes les réparations rétroactives.
    fetch_feeds.repare_noms_de_sources(items)
    check(items[0]["source"] == nouveau, "un second passage ne change rien")


def test_titre_trop_court_n_attire_personne():
    print("\n[doublons] un titre réduit à deux mots ne fusionne plus")
    import fetch_feeds

    avant = fetch_feeds._SUFFIXES_MEDIAS
    try:
        fetch_feeds.memorise_suffixes_medias([])
        # Une fois le nom du jeu retiré, « extended look gta 6 - GamerGen »
        # ne pèse plus que « extended look » — soit exactement la page
        # officielle de Rockstar nettoyée. 1,00 de similarité pour deux
        # pages différentes : l'aimant sous une autre forme.
        court = [
            {"title": "Grand Theft Auto VI: An Extended Look",
             "source": "Rockstar Games (officiel EN)", "date": "2026-08-06T10:00:00+00:00",
             "link": "https://www.rockstargames.com/newswire/extended-look"},
            {"title": "extended look gta 6", "source": "Gamergen",
             "date": "2026-08-23T10:00:00+00:00", "link": "https://gamergen.tld/a"},
        ]
        check(len(fetch_feeds.fusionne_ressemblances_de_titre(list(court))) == 2,
              "deux mots génériques ne suffisent pas à confondre deux pages")

        # Mesuré : le minimum de 3 mots écarte ce cas-là et AUCUN autre. La
        # plus courte des fusions légitimes de l'historique en compte 3.
        trois = [
            {"title": "New Grand Theft Auto 6 Screenshots Revealed",
             "source": "VGTimes", "date": "2026-08-27T10:00:00+00:00",
             "link": "https://vgtimes.tld/a"},
            {"title": "20+ New GTA 6 Screenshots Released",
             "source": "RockstarINTEL", "date": "2026-08-27T12:00:00+00:00",
             "link": "https://rockstarintel.tld/b"},
        ]
        check(len(fetch_feeds.fusionne_ressemblances_de_titre(list(trois))) == 1,
              "trois mots suffisent, eux — la fusion légitime survit")
    finally:
        fetch_feeds._SUFFIXES_MEDIAS = avant


def test_audit_signale_la_croissance():
    print("\n[audit] l'échéance du plafond est visible, pas à découvrir")
    import audit_donnees
    from datetime import datetime, timedelta, timezone

    base = datetime.now(timezone.utc)
    items = [{"title": f"T{n}", "link": f"https://ex.tld/{n}",
              "date": (base - timedelta(days=n // 40)).isoformat()}
             for n in range(400)]
    codes = {a["code"]: a for a in audit_donnees.audite({"items": items})}
    check("croissance" in codes, "l'audit rend compte de la croissance")
    croissance = codes["croissance"]
    check(croissance["gravite"] == "info",
          "en info : c'est une échéance à voir venir, pas une anomalie")
    texte = " ".join(croissance["exemples"])
    check("o/article" in texte, "il donne le poids par article")
    check("plafond" in texte, "et la date d'échéance du plafond")

    # Un fil vide ne doit pas produire de division par zéro.
    check(all(a["code"] != "croissance" for a in audit_donnees.audite({"items": []})),
          "un fil vide ne déclenche aucun calcul de croissance")


def test_filtre_par_mots_cles():
    print("\n[filtre] la règle qui décide ce qui entre au fil")
    import fetch_feeds

    # C'est LA règle métier du robot : elle décide, article par article, de
    # ce qui atterrit sur le téléphone. Elle n'avait aucun test direct.

    check(fetch_feeds.matches_keywords("Le GTA 6 arrive", ["gta 6"]),
          "un mot-clé présent est reconnu")
    check(fetch_feeds.matches_keywords("LE GTA 6 ARRIVE", ["gta 6"]),
          "la casse n'a pas d'importance")
    check(not fetch_feeds.matches_keywords("Le nouveau Zelda", ["gta 6"]),
          "un texte hors sujet est refusé")
    check(not fetch_feeds.matches_keywords("GTA 6", []),
          "une liste vide ne laisse rien passer — jamais de tout-venant")
    # La recherche est une sous-chaîne, pas un mot entier : c'est voulu,
    # « gta6news » doit matcher « gta6 ». Le noter pour que personne ne
    # « corrige » ça un jour en croyant à un oubli.
    check(fetch_feeds.matches_keywords("voir gta6news.com", ["gta6"]),
          "la recherche porte sur la sous-chaîne, volontairement")

    # Les trois chemins de passe_le_filtre, un par type de source.
    normale = {"id": "x", "name": "X"}
    officielle = {"id": "o", "name": "O", "official": True}
    rockstarmag = {"id": "r", "name": "R", "no_filter_at_all": True}

    check(fetch_feeds.passe_le_filtre(rockstarmag, "Un tuto FiveM", ""),
          "RockstarMag passe tout — seule source sans filtre, choix explicite")

    check(fetch_feeds.passe_le_filtre(officielle, "Grand Theft Auto VI Trailer 2", ""),
          "une source officielle retient un titre qui nomme le jeu")
    check(not fetch_feeds.passe_le_filtre(officielle, "Red Dead Online update", ""),
          "et refuse un titre qui parle d'un autre jeu")
    # Le filtre officiel ne lit QUE le titre : un flux officiel est une
    # recherche Google News, sa description charrie n'importe quoi.
    check(not fetch_feeds.passe_le_filtre(officielle, "Nouveautés du mois",
                                          "on y parle aussi de GTA 6"),
          "le filtre officiel ignore la description, volontairement")

    # Une source normale lit titre ET description : beaucoup de flux
    # résument dans la description ce que le titre laisse deviner.
    check(fetch_feeds.passe_le_filtre(normale, "Le jeu le plus attendu",
                                      "Rockstar prépare GTA 6 pour novembre"),
          "une source normale accepte un mot-clé trouvé dans la description")
    check(not fetch_feeds.passe_le_filtre(normale, "Test du dernier Mario",
                                          "un excellent jeu de plateforme"),
          "et refuse ce qui ne parle pas du jeu")

    # Un supplément déclaré par la source s'AJOUTE aux six mots de base,
    # il ne les remplace pas.
    avec_extra = {"id": "o2", "name": "O2", "official": True,
                  "official_keywords_extra": ["leonida"]}
    check(fetch_feeds.passe_le_filtre(avec_extra, "Bienvenue en Leonida", ""),
          "le supplément de mots-clés d'une source est pris en compte")
    check(fetch_feeds.passe_le_filtre(avec_extra, "Grand Theft Auto 6", ""),
          "sans faire perdre les mots-clés de base")

    # Les mots-clés doivent rester exploitables : aucun vide, aucune
    # majuscule (la comparaison se fait en minuscules), aucun doublon.
    mots = fetch_feeds.KEYWORDS
    check(all(m and m == m.lower().strip() for m in mots),
          f"les {len(mots)} mots-clés sont en minuscules, sans espace superflu")
    check(len(set(mots)) == len(mots), "et aucun n'est en double")
    check(all(m in mots for m in fetch_feeds.OFFICIAL_KEYWORDS),
          "les mots-clés officiels sont tous dans la liste générale")


def test_jours_depuis():
    print("\n[dates] l'âge d'un article")
    import fetch_feeds
    from datetime import datetime, timedelta, timezone

    check(fetch_feeds.jours_depuis(None) is None, "pas de date → pas d'âge")
    check(fetch_feeds.jours_depuis("") is None, "date vide → pas d'âge")
    # Une date illisible tombe sur DATE_FLOOR ; la rendre « vieille de
    # 700 000 jours » ferait passer la source pour morte.
    check(fetch_feeds.jours_depuis("pas une date") is None,
          "date illisible → pas d'âge, surtout pas un âge géant")
    hier = (datetime.now(timezone.utc) - timedelta(days=1, hours=1)).isoformat()
    check(fetch_feeds.jours_depuis(hier) == 1, "hier vaut 1 jour")


def test_depots_pour_les_notifications():
    print("\n[notifications] les fichiers déposés pour l'étape suivante")
    import fetch_feeds, json, os, tempfile

    dossier = tempfile.mkdtemp()
    alertes_src = fetch_feeds.SOURCE_ALERTS_FILE
    promus_src = fetch_feeds.PROMOTED_ITEMS_FILE
    try:
        # Rien à dire = aucun fichier. C'est l'étape suivante du workflow qui
        # décide de notifier ou non selon la présence du fichier : en écrire
        # un vide enverrait une notification pour rien.
        fetch_feeds.SOURCE_ALERTS_FILE = os.path.join(dossier, "a.json")
        fetch_feeds.PROMOTED_ITEMS_FILE = os.path.join(dossier, "p.json")
        fetch_feeds.write_source_alerts_file([])
        fetch_feeds.write_promoted_items_file([])
        check(not os.path.exists(fetch_feeds.SOURCE_ALERTS_FILE),
              "aucune alerte → aucun fichier déposé")
        check(not os.path.exists(fetch_feeds.PROMOTED_ITEMS_FILE),
              "aucune promotion → aucun fichier déposé")

        fetch_feeds.write_source_alerts_file([{"source": "X", "raison": "muette"}])
        with open(fetch_feeds.SOURCE_ALERTS_FILE, encoding="utf-8") as f:
            check(json.load(f)[0]["source"] == "X", "l'alerte déposée est relisible")

        fetch_feeds.write_promoted_items_file([{"title": "Ç a chauffe", "link": "u"}])
        with open(fetch_feeds.PROMOTED_ITEMS_FILE, encoding="utf-8") as f:
            check(json.load(f)[0]["title"] == "Ç a chauffe",
                  "les accents survivent au dépôt (ensure_ascii=False)")

        # Sans chemin configuré — le cas d'un lancement à la main — on
        # n'écrit nulle part et surtout on ne plante pas.
        fetch_feeds.SOURCE_ALERTS_FILE = None
        fetch_feeds.PROMOTED_ITEMS_FILE = None
        fetch_feeds.write_source_alerts_file([{"source": "X"}])
        fetch_feeds.write_promoted_items_file([{"title": "T"}])
        check(True, "sans chemin configuré, aucun dépôt et aucune erreur")
    finally:
        fetch_feeds.SOURCE_ALERTS_FILE = alertes_src
        fetch_feeds.PROMOTED_ITEMS_FILE = promus_src


def test_index_compte_les_sources_supplementaires():
    print("\n[doublons] un article fusionné ne peut pas rentrer une 2e fois")
    import fetch_feeds

    # Un article fusionné ne figure plus au fil sous son propre lien : il
    # n'y survit que comme source supplémentaire. Sans lui dans l'index, son
    # flux le rapporte au passage suivant et il RENTRE une seconde fois —
    # la fusion défaite, et une notification pour un article déjà lu.
    #
    # Constaté le 30/08/2026, juste après le premier rejeu de l'historique :
    # 5 des 21 articles fusionnés étaient revenus dans le même passage. La
    # 3e passe de find_duplicate ne rattrape pas le cas : elle ne compare
    # qu'aux 200 articles les plus récents, et le gardien peut être plus
    # vieux que ça.
    gardien = {"title": "Le gardien", "link": "https://a.tld/1",
               "source": "A",
               "extraSources": [{"source": "B", "link": "https://b.tld/2"}]}
    index = fetch_feeds.index_des_liens([gardien])
    check(index.get("https://b.tld/2") is gardien,
          "le lien d'une source supplémentaire mène à l'article qui la porte")

    revenant = {"title": "Un titre sans rapport", "link": "https://b.tld/2"}
    check(fetch_feeds.find_duplicate(revenant, [gardien], index, [], {}) is gardien,
          "le revenant est reconnu, même si son titre ne ressemble à rien")

    # Le lien principal l'emporte : un article présent en propre reste son
    # propre représentant, jamais celui d'un autre.
    propre = {"title": "B chez lui", "link": "https://b.tld/2", "source": "B"}
    index = fetch_feeds.index_des_liens([gardien, propre])
    check(index["https://b.tld/2"] is propre,
          "un article présent en propre reste son propre représentant")


def test_fusion_retroactive_des_ressemblances():
    print("\n[doublons] rejeu de la ressemblance sur l'historique")
    import fetch_feeds

    avant = fetch_feeds._SUFFIXES_MEDIAS
    try:
        fetch_feeds.memorise_suffixes_medias([])

        def art(titre, source, date, lien=None):
            return {"title": titre, "source": source, "date": date,
                    "link": lien or f"https://ex.com/{abs(hash(titre)) % 10**8}"}

        # Le cas que la fenêtre glissante laissait passer : deux rédactions
        # qui titrent la même actu, séparées dans l'historique.
        base = [art("GTA 6 Map Is 3X Bigger Than Red Dead Redemption 2's",
                    "GameSpot", "2026-08-27T10:00:00+00:00"),
                art("GTA 6 Map Is Three Times Bigger Than Red Dead Redemption 2",
                    "VGC", "2026-08-28T10:00:00+00:00")]
        sortie = fetch_feeds.fusionne_ressemblances_de_titre(list(base))
        check(len(sortie) == 1, "les deux reprises ne font plus qu'une carte")
        check(sortie[0]["source"] == "GameSpot",
              "le plus ancien est gardé — c'est lui qui situe l'actualité")
        check([a["source"] for a in sortie[0]["extraSources"]] == ["VGC"],
              "et l'autre est créditée en source supplémentaire, rien n'est perdu")

        # Idempotence : le passage suivant ne doit RIEN refaire, sinon le
        # robot grignote l'historique 48 fois par jour.
        check(len(fetch_feeds.fusionne_ressemblances_de_titre(list(sortie))) == 1,
              "un second passage ne fusionne rien de plus")

        # Jamais deux fois la même source : une rédaction ne republie pas le
        # même article, elle publie une suite. Cas réel de RockstarMag.
        suite = [art("GTA 6 : UN LARGE APERÇU - ON DÉCOUVRE CELA ENSEMBLE !",
                     "RockstarMag (YouTube)", "2026-08-27T10:00:00+00:00"),
                 art("GTA 6 : UN LARGE APERÇU - ON DÉCOUVRE CELA ENSEMBLE ! (SUITE)",
                     "RockstarMag (YouTube)", "2026-08-27T12:00:00+00:00")]
        check(len(fetch_feeds.fusionne_ressemblances_de_titre(list(suite))) == 2,
              "« (SUITE) » de la même chaîne reste une carte à part")

        # Le contre-exemple qui servait d'argument pour ne rien faire.
        gtaboom = [art("Our GTA 6 Extended Look Predictions",
                       "GTA BOOM", "2026-08-27T08:00:00+00:00"),
                   art("How Our GTA 6 Extended Look Predictions Held Up",
                       "GTA BOOM", "2026-08-27T20:00:00+00:00")]
        check(len(fetch_feeds.fusionne_ressemblances_de_titre(list(gtaboom))) == 2,
              "« Predictions » et « Predictions Held Up » restent séparés")

        # Une vidéo et un article ne sont pas le même contenu : l'un se
        # regarde, l'autre se lit. Sans cette règle, l'annonce du 6 août
        # avalait la vidéo du 27 et la carte perdait sa miniature.
        video = [art("Grand Theft Auto VI: An Extended Look",
                     "Rockstar Games (officiel EN)", "2026-08-06T10:00:00+00:00",
                     "https://www.rockstargames.com/newswire/extended-look"),
                 art("Grand Theft Auto VI: An Extended Look",
                     "Rockstar Games (YouTube)", "2026-08-27T10:00:00+00:00",
                     "https://www.youtube.com/watch?v=tJbzMqJGH4k")]
        check(len(fetch_feeds.fusionne_ressemblances_de_titre(list(video))) == 2,
              "la vidéo ne disparaît pas derrière la page qui l'annonce")

        # Pas de chaînage : chaque membre doit ressembler au GARDIEN, pas
        # seulement à celui qui l'a attiré. Sans ça, la transitivité
        # ressoudait le Trailer 1 et le Trailer 2 par le milieu.
        chaine = [art("Grand Theft Auto VI Trailer 1", "A", "2023-12-05T10:00:00+00:00"),
                  art("Grand Theft Auto VI Trailer 1 en ligne", "B", "2023-12-06T10:00:00+00:00"),
                  art("Grand Theft Auto VI Trailer 2", "C", "2025-05-06T10:00:00+00:00")]
        sortie = fetch_feeds.fusionne_ressemblances_de_titre(list(chaine))
        restants = {i["title"] for i in sortie}
        check("Grand Theft Auto VI Trailer 2" in restants,
              "le Trailer 2 n'est pas absorbé par ricochet")
    finally:
        fetch_feeds._SUFFIXES_MEDIAS = avant


def test_suffixe_du_media_appris():
    print("\n[doublons] le « - Nom du média » final ne sépare plus")
    import fetch_feeds

    S = fetch_feeds.SIMILARITY_THRESHOLD
    avant = fetch_feeds._SUFFIXES_MEDIAS
    try:
        # 60 % des titres du fil finissent par le nom de leur média. On ne
        # coupe pas à l'aveugle : couper TOUT suffixe court avait fait
        # PERDRE 2 fusions justes sur les 500 derniers titres, en mangeant
        # la vraie fin d'un titre. On n'apprend donc que ce qui REVIENT.
        historique = (
            [{"title": f"Sujet {n} - Kotaku"} for n in range(3)]
            + [{"title": f"Autre {n} - Rockstar Games"} for n in range(3)]
            + [{"title": "GTA 6 : UN LARGE APERÇU - ON DÉCOUVRE CELA ENSEMBLE !"}]
            + [{"title": "Une exclu - British GQ"}]
        )
        appris = fetch_feeds.memorise_suffixes_medias(historique)
        check("kotaku" in appris, "un suffixe vu 3 fois est un nom de média")
        check("rockstar games" in appris, "celui du studio aussi")
        check("british gq" not in appris,
              "un suffixe vu une seule fois n'est pas retenu")
        check("on découvre cela ensemble" not in appris
              and "on decouvre cela ensemble" not in appris,
              "la vraie fin d'un titre unique n'est pas prise pour un média")

        # Ce qu'on gagne : quatre reprises du même article étaient affichées
        # séparément le 30/08/2026 alors que seul le suffixe les distinguait.
        check(fetch_feeds.sans_suffixe_media("Sujet 9 - Kotaku") == "Sujet 9",
              "le suffixe connu est retiré avant comparaison")
        check(fetch_feeds.sans_suffixe_media(
                  "GTA 6 : UN LARGE APERÇU - ON DÉCOUVRE CELA ENSEMBLE !")
              == "GTA 6 : UN LARGE APERÇU - ON DÉCOUVRE CELA ENSEMBLE !",
              "un suffixe inconnu laisse le titre entier")

        fetch_feeds.memorise_suffixes_medias(
            [{"title": f"Sujet {n} - Push Square"} for n in range(3)]
            + [{"title": f"Divers {n} - GamesRadar"} for n in range(3)])
        check(fetch_feeds.title_similarity(
                  "GTA 6 Contains No Microtransactions or Generative AI, "
                  "Rockstar Says - Push Square",
                  "GTA 6 Contains No Microtransactions or Generative AI, "
                  "Rockstar Says - GamesRadar") == 1.0,
              "le même titre chez deux médias se rejoint enfin")

        # Vice est un média (vice.com), mais Vice City est la ville du jeu :
        # un titre qui finit par la ville doit rester entier.
        protege = fetch_feeds.apprend_suffixes_medias(
            [{"title": f"Balade {n} - Vice City"} for n in range(6)])
        check("vice city" not in protege,
              "« Vice City » n'est jamais pris pour un nom de média")

        # Sans historique appris, rien n'est coupé : le comportement d'avant.
        fetch_feeds.memorise_suffixes_medias([])
        check(fetch_feeds.sans_suffixe_media("Sujet 9 - Kotaku")
              == "Sujet 9 - Kotaku",
              "sans liste apprise on ne coupe rien")

        # Le garde-fou des numéros doit lire le titre NETTOYÉ, comme la
        # similarité. Sinon « Trailer 1 » et « Trailer 2 - Rockstar Games »
        # ne sont pas vus comme une même série — leurs formes sans chiffres
        # diffèrent par le suffixe — et se retrouvent à 0,889 sans filet.
        # Le Trailer 3 sort avant novembre : il serait absorbé.
        fetch_feeds.memorise_suffixes_medias(
            [{"title": f"X {n} - Rockstar Games"} for n in range(3)])
        for a, b in (("Grand Theft Auto VI Trailer 1 - Rockstar Games",
                      "Grand Theft Auto VI Trailer 2 - Rockstar Games"),
                     ("Grand Theft Auto VI Trailer 1",
                      "Grand Theft Auto VI Trailer 2 - Rockstar Games"),
                     ("Grand Theft Auto VI Trailer 2",
                      "Grand Theft Auto VI Trailer 3 - Rockstar Games")):
            check(fetch_feeds.titres_dune_meme_serie(a, b),
                  f"« {a[:34]} » et « {b[:34]} » restent séparés")
        check(not fetch_feeds.titres_dune_meme_serie(
                  "Grand Theft Auto VI Trailer 1 - Rockstar Games",
                  "Grand Theft Auto VI Trailer 1"),
              "mais la MÊME vidéo avec et sans suffixe reste fusionnable")
        _ = S
    finally:
        fetch_feeds._SUFFIXES_MEDIAS = avant


def test_similarite_ignore_le_nom_du_jeu():
    print("\n[doublons] le nom du jeu ne compte plus dans la comparaison")
    import fetch_feeds

    S = fetch_feeds.SIMILARITY_THRESHOLD

    # Il est dans TOUS les titres : le compter brouille la mesure dans les
    # deux sens, mesuré sur les 500 articles les plus récents.
    #
    # Sens 1 — l'aimant. « Grand Theft Auto VI - Rockstar Games » n'est que
    # le nom du jeu et celui du studio. Il atteignait 0,750, pile le seuil.
    # Le 30/08/2026 il a absorbé le Trailer 1 en production, et fait PERDRE
    # le Trailer 2 derrière lui — record_coverage refuse une seconde source
    # du même nom. Nettoyé, il ne reste rien de ce titre.
    aimant = "Grand Theft Auto VI - Rockstar Games"
    check(fetch_feeds.titre_comparable(aimant) == "",
          "un titre réduit au nom du jeu et du studio ne laisse rien")
    for autre in ("Grand Theft Auto VI Trailer 1",
                  "Grand Theft Auto VI Trailer 2",
                  "Grand Theft Auto VI: An Extended Look"):
        check(fetch_feeds.title_similarity(aimant, autre) == 0.0,
              f"il ne ressemble plus à « {autre[:38]} »")

    # Sens 2 — les vrais doublons que le nom du jeu séparait. Deux
    # graphies différentes comptaient comme une différence, alors que c'est
    # le même article montré deux fois dans le fil.
    for a, b in (("20+ New GTA 6 Screenshots Released",
                  "New Grand Theft Auto 6 Screenshots Revealed"),
                 ("Grand Theft Auto 6 Playthroughs Can Last 80 Hours",
                  "GTA 6 Playthrough Can Last Roughly 80 Hours")):
        check(fetch_feeds.title_similarity(a, b) >= S,
              f"« {a[:40]} » et « {b[:40]} » se rejoignent enfin")

    # Le suffixe de marque ne doit pas séparer non plus.
    check(fetch_feeds.title_similarity(
              "Grand Theft Auto VI - An Extended Look - Rockstar Games",
              "Grand Theft Auto VI: An Extended Look") == 1.0,
          "le même article avec et sans le suffixe du studio se rejoint")

    # Et deux sujets distincts restent distincts.
    check(fetch_feeds.title_similarity(
              "Grand Theft Auto VI - An Extended Look - Rockstar Games",
              "Grand Theft Auto VI Trailer 1 - Rockstar Games") < S,
          "« An Extended Look » et « Trailer 1 » ne se confondent pas")

    existant = [{"title": aimant, "link": "https://www.rockstargames.com/VI"}]
    item = {"title": "Grand Theft Auto VI Trailer 1",
            "link": "https://www.youtube.com/watch?v=QdBZY2fkU-0"}
    check(fetch_feeds.find_duplicate(item, existant, {}, existant, {}) is None,
          "le Trailer 1 n'est plus absorbé par la page générique")

    # Le garde-fou des numéros reste indispensable : nettoyés, « trailer 1 »
    # et « trailer 2 » se ressemblent encore à 0,89.
    check(fetch_feeds.title_similarity("Grand Theft Auto VI Trailer 1",
                                       "Grand Theft Auto VI Trailer 2") >= S,
          "le nettoyage seul ne sépare pas les numéros — d'où l'autre garde-fou")


def test_reparation_attributions_croisees():
    print("\n[données] une « autre source » ne renvoie pas vers un autre article")
    import fetch_feeds

    # Le lecteur qui clique sur « autre source » doit atterrir sur le même
    # sujet. Quand le lien est le lien PRINCIPAL d'un autre article du fil,
    # c'est un rapprochement erroné — audit_donnees.py les signalait sans
    # que rien ne vienne les corriger.
    items = [
        {"title": "A", "link": "https://a.fr/1",
         "extraSources": [{"source": "X", "link": "https://b.fr/2"},
                          {"source": "Y", "link": "https://legitime.fr/9"}]},
        {"title": "B", "link": "https://b.fr/2"},
        {"title": "C", "link": "https://c.fr/3",
         "extraSources": [{"source": "Z", "link": "https://b.fr/2"}]},
    ]
    fetch_feeds.repare_attributions_croisees(items)

    liens = [s["link"] for s in items[0].get("extraSources", [])]
    check(liens == ["https://legitime.fr/9"],
          "le renvoi vers l'article B est retiré, la source légitime reste")
    check("extraSources" not in items[2],
          "un article dont toutes les sources étaient fausses n'en garde aucune")
    check("extraSources" not in items[1],
          "un article sans source supplémentaire n'en gagne pas")

    # Idempotence : la passe tourne à chaque passage.
    avant = json.dumps(items, sort_keys=True)
    fetch_feeds.repare_attributions_croisees(items)
    check(json.dumps(items, sort_keys=True) == avant,
          "rejouer la réparation ne change plus rien")


def test_videos_archivees():
    print("\n[Rockstar] les vidéos trop anciennes pour le flux")
    import fetch_feeds

    par_id = {f["id"]: f for f in fetch_feeds.FEEDS}
    check(bool(fetch_feeds.VIDEOS_ARCHIVEES), "l'archive n'est pas vide")

    for v in fetch_feeds.VIDEOS_ARCHIVEES:
        check(v["source"] in par_id,
              f"{v['video']} est rattachée à une source qui existe encore")
        check(len(v["video"]) == 11,
              f"{v['video']} a la forme d'un identifiant YouTube")
        # Une date approximative rangerait la vidéo au mauvais endroit du
        # fil, et plus rien ne viendrait la corriger. Elles ont donc toutes
        # été relevées sur les fiches YouTube, pas devinées.
        quand = feed_store.parse_date_key(v["date"])
        check(quand != feed_store.DATE_FLOOR,
              f"{v['video']} porte une date lisible ({v['date'][:10]})")
        check(quand <= datetime.now(timezone.utc),
              f"{v['video']} n'est pas datée dans le futur")

    liens = [v["video"] for v in fetch_feeds.VIDEOS_ARCHIVEES]
    check(len(liens) == len(set(liens)), "aucune vidéo listée deux fois")

    # L'article produit doit être identique en forme à ceux du flux, sinon
    # il traverserait le pipeline différemment.
    v = fetch_feeds.VIDEOS_ARCHIVEES[0]
    item = fetch_feeds.item_video_archivee(v, par_id[v["source"]])
    for champ in ("title", "link", "date", "source", "official", "rockstarmag",
                  "specialist", "lang", "image", "description"):
        check(champ in item, f"l'article porte le champ « {champ} »")
    check(item["official"] is True,
          "une vidéo de la chaîne de Rockstar est marquée officielle")
    check(item["image"] == f"https://i.ytimg.com/vi/{v['video']}/hqdefault.jpg",
          "sa vignette se déduit de l'identifiant, sans appel réseau")
    check(item.get("archive") is True,
          "et elle est marquée archive : une bande-annonce de 2023 ne "
          "s'annonce pas comme une nouveauté")

    # Versées dans le résultat de leur source, pas importées à part : c'est
    # ce qui leur fait emprunter le même chemin que tout le reste.
    resultats = {v["source"]: ([], {"raw_count": 0}, [])}
    n = fetch_feeds.ajoute_videos_archivees(resultats)
    attendu = sum(1 for x in fetch_feeds.VIDEOS_ARCHIVEES
                  if x["source"] == v["source"])
    check(n == attendu and len(resultats[v["source"]][0]) == attendu,
          f"les {attendu} vidéos rejoignent la liste de leur source")

    # Une source absente du résultat (retirée de FEEDS, ou muette ce
    # passage) ne doit pas faire fabriquer un résultat de toutes pièces.
    check(fetch_feeds.ajoute_videos_archivees({}) == 0,
          "sans résultat pour la source, rien n'est ajouté")

    # Rejouées à chaque passage : la déduplication doit les absorber sans
    # gonfler les « sources supplémentaires » de l'article existant.
    deja = fetch_feeds.item_video_archivee(v, par_id[v["source"]])
    check(fetch_feeds.record_coverage(deja, dict(deja)) is False,
          "revoir la même vidéo n'ajoute pas une source supplémentaire")


def test_archives_ecartees_avant_le_decodage():
    print("\n[Google News] on ne décode pas ce qu'on jette")
    import fetch_feeds, types
    from datetime import timedelta

    vieux = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()
    recent = datetime.now(timezone.utc).isoformat()

    # 3 récents, 7 archives — tous passent le filtre par mots-clés.
    entrees = [{"title": f"GTA 6 sujet {i}", "summary": "",
                "link": f"https://news.google.com/rss/articles/{i}",
                "published": recent if i < 3 else vieux} for i in range(10)]
    flux = types.SimpleNamespace(status=200, bozo=False, entries=entrees,
                                 version="rss20", href=None,
                                 etag=None, modified=None)

    def collecte(feed):
        """Renvoie (résultat, liens réellement envoyés au décodeur)."""
        vus = []
        vrai_parse = fetch_feeds.feedparser.parse
        vrai_pre = fetch_feeds.predecode_links
        fetch_feeds.feedparser.parse = lambda *a, **k: flux
        fetch_feeds.predecode_links = lambda liens, cache=None, journal=None: (
            vus.extend(liens) or {})
        try:
            return fetch_feeds.collect_feed_items(feed, {}, {}), vus
        finally:
            fetch_feeds.feedparser.parse = vrai_parse
            fetch_feeds.predecode_links = vrai_pre

    base = {"id": "g", "name": "Une recherche", "official": False,
            "url": "https://news.google.com/rss/search?q=gta6", "lang": "en"}

    # Le décodage coûte une seconde par lien. Le payer pour un article jeté
    # la ligne suivante, c'est du temps pur perdu : mesuré le 01/09/2026 sur
    # un vrai passage, 91 des 199 décodages étaient dans ce cas — 46 %.
    (items, _, _), decodes = collecte(dict(base))
    check(len(decodes) == 3,
          f"seuls les 3 articles gardés sont décodés, pas les 10 ({len(decodes)})")
    check(len(items) == 3, "et 3 articles ressortent")

    # Une source qui garde ses archives les décode toutes : c'est voulu, ce
    # sont justement les articles qu'on cherche.
    (items, _, _), decodes = collecte(dict(base, garder_les_archives=True))
    check(len(decodes) == 10,
          "une source en garder_les_archives décode tout, archives comprises")
    check(sum(1 for i in items if i.get("archive")) == 7,
          "et les 7 archives ressortent, marquées comme telles")

    # L'ordre lui-même : le commentaire du code disait déjà « écarté AVANT le
    # décodage », mais le décodage groupé avait été posé avant le filtre
    # d'âge. Verrouillé ici pour que la dérive ne se refasse pas.
    src = open("fetch_feeds.py", encoding="utf-8").read()
    corps = src[src.index("def collect_feed_items("):]
    corps = corps[:corps.index("\ndef ")]
    check(corps.index("trop_vieux(date)") < corps.index("predecode_links("),
          "le filtre d'âge est bien AVANT l'appel au décodage groupé")


def test_couverture_rockstar():
    print("\n[Rockstar] tout ce que publie Rockstar, archives comprises")
    import fetch_feeds
    from datetime import timedelta

    vieux = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()
    recent = datetime.now(timezone.utc).isoformat()

    def faux_flux(nb):
        """nb entrées, toutes anciennes sauf la première."""
        entrees = [{"title": f"GTA 6 nouvelle {i}", "summary": "",
                    "link": f"https://www.rockstargames.com/n{i}",
                    "published": recent if i == 0 else vieux} for i in range(nb)]
        return types.SimpleNamespace(status=200, bozo=False, entries=entrees,
                                     version="rss20", href=None,
                                     etag=None, modified=None)

    def collecte(feed, entrees):
        vrai = fetch_feeds.feedparser.parse
        fetch_feeds.feedparser.parse = lambda *a, **k: faux_flux(entrees)
        try:
            return fetch_feeds.collect_feed_items(feed, {}, {})
        finally:
            fetch_feeds.feedparser.parse = vrai

    base = {"id": "x", "name": "Rockstar Games (officiel EN)",
            "url": "https://news.google.com/rss/search?q=site:rockstargames.com",
            "official": True}

    # Plafond de lecture : par défaut 30, même quand le flux en offre 100.
    items, _, _ = collecte({**base, "garder_les_archives": True}, 100)
    check(len(items) == fetch_feeds.MAX_ENTREES,
          f"sans réglage, seules {fetch_feeds.MAX_ENTREES} entrées sont lues "
          f"sur 100 (obtenu {len(items)})")

    items, _, _ = collecte({**base, "garder_les_archives": True,
                            "max_entrees": 100}, 100)
    check(len(items) == 100,
          f"avec max_entrees=100, les 100 sont lues (obtenu {len(items)}) — "
          f"c'est 70 pages de Rockstar qui n'entraient nulle part")

    # Le garde-fou d'âge, et son exemption.
    items, _, _ = collecte({**base, "max_entrees": 100}, 100)
    check(len(items) == 1,
          "sans exemption, tout ce qui dépasse 45 jours est écarté : "
          f"il ne reste que l'article récent (obtenu {len(items)})")

    items, _, _ = collecte({**base, "garder_les_archives": True,
                            "max_entrees": 100}, 100)
    archives = [i for i in items if i.get("archive")]
    check(len(archives) == 99,
          f"avec exemption, les anciennes reviennent (obtenu {len(archives)})")
    check(not items[0].get("archive"),
          "et l'article récent n'est PAS marqué archive")

    # Le drapeau se pose source par source, jamais déduit de `official` :
    # « Rockstar Games (annonces) » est officiel ET une recherche web
    # généraliste. L'exempter rouvrirait le déversement d'archives tierces
    # qui a motivé le garde-fou le 29/08/2026.
    par_id = {f["id"]: f for f in fetch_feeds.FEEDS}
    for fid in ("rockstar-en", "rockstar-fr", "rockstar-youtube", "take2-ir"):
        check(par_id[fid].get("garder_les_archives") is True,
              f"{fid} garde ses archives")
    check(not par_id["rockstar-announce"].get("garder_les_archives"),
          "mais PAS rockstar-announce, qui cherche sur tout le web")
    exemptees = [f["id"] for f in fetch_feeds.FEEDS if f.get("garder_les_archives")]
    check(all(f["id"].startswith(("rockstar", "take2")) for f in fetch_feeds.FEEDS
              if f.get("garder_les_archives")),
          f"l'exemption reste cantonnée aux canaux de Rockstar : {exemptees}")


def test_archives_ne_notifient_pas():
    print("\n[Rockstar] une archive rapatriée ne fait vibrer aucun téléphone")

    # Chaque notification fait sortir le téléphone. Cinquante publications
    # de 2025 annoncées d'un bloc, ce sont cinquante dérangements pour du
    # vieux — le contraire de ce qu'on cherche en rapatriant l'historique.
    import fetch_feeds
    from datetime import datetime, timedelta, timezone
    maintenant = datetime(2026, 9, 22, 13, 0, tzinfo=timezone.utc)

    def art(nom, jours, **extra):
        item = {"title": nom, "link": "https://a.fr/" + nom,
                "date": (maintenant - timedelta(days=jours)).isoformat()}
        item.update(extra)
        return item

    # Ce contrôle interrogeait le TEXTE de fetch_feeds — il cherchait la
    # ligne du filtre mot pour mot. Il a viré au rouge le 22/09/2026 alors
    # que le filtre avait été RENFORCÉ, parce que la ligne avait changé de
    # forme. Un test qui décrit une ligne de code plutôt qu'une propriété se
    # met en travers de sa propre amélioration : il interroge maintenant le
    # prédicat lui-même.
    nouveaux = [art("neuf", 0), art("vieux", 0, archive=True)]
    a_notifier = [i for i in nouveaux if fetch_feeds.merite_notification(i, maintenant)]
    check([i["title"] for i in a_notifier] == ["neuf"],
          "seul l'article réellement nouveau part en notification")

    # Le cas général, trouvé après coup : un article peut arriver tard sans
    # porter le drapeau `archive` — un flux qui ressert son fond, une
    # fenêtre qui s'élargit, une source ajoutée aujourd'hui. Le 22/09, 268
    # articles sont entrés d'un coup et le téléphone a annoncé « 268
    # nouveaux articles GTA 6 ».
    check(not fetch_feeds.merite_notification(art("tardif", 30), maintenant),
          "un article de 30 jours entre sans faire vibrer le téléphone")
    check(fetch_feeds.merite_notification(art("frais", 2), maintenant),
          "un article de 2 jours reste une nouvelle : un flux lent n'est pas puni")
    check(not fetch_feeds.merite_notification(
              {"title": "sans date", "link": "https://a.fr/x"}, maintenant),
          "sans date exploitable on se tait : le doute ne fait sonner personne")

    src = open("fetch_feeds.py", encoding="utf-8").read()
    check("write_new_items_file(a_notifier)" in src,
          "et c'est la liste filtrée qui est déposée, pas newly_added")

    # Les DEUX canaux, pas un seul. Le 22/09 la liste du push était filtrée
    # et le COMPTE annoncé sur Discord ne l'était pas : le récapitulatif a
    # dit « 268 nouveaux » là où le push n'en listait aucun.
    check('"articles": attente["articles"] + len(a_notifier)' in src,
          "le compte du récapitulatif Discord lit la même liste que le push")
    check("feed_store.articles_officiels(a_notifier)" in src,
          "et le compte d'officiels aussi, sinon les deux divergeraient")

    # Le piège indirect : rapatrier des archives fait gagner une reprise à
    # des sujets déjà connus. Sans garde, une vague de « sujet devenu
    # majeur » partirait par la bande alors que les archives elles-mêmes
    # sont silencieuses.
    check('not item.get("archive")' in src
          and "avant < HOT_SOURCE_THRESHOLD <= apres" in src,
          "une archive ne peut pas promouvoir un sujet en actu majeure")

    # Et le compte reste honnête : l'archive EST un nouvel article de
    # l'historique, elle doit être comptée comme tel.
    check("len(newly_added)" in src,
          "« N nouveaux » continue de compter les archives : elles entrent "
          "bien dans l'historique, c'est la notification qu'on retient")


def test_predecode_google_news():
    print("\n== Pré-décodage des liens Google News ==")
    import fetch_feeds

    appels = []

    def faux_decodeur(url):
        appels.append(url)
        return url.replace("news.google.com/rss/articles/", "vrai-site.fr/")

    vrai = fetch_feeds.decode_google_news_link
    fetch_feeds.decode_google_news_link = faux_decodeur
    try:
        cache = {}
        liens = [f"https://news.google.com/rss/articles/{i}" for i in range(5)]
        # Un lien en double dans la même fournée : il ne doit être décodé qu'une fois.
        resolus = fetch_feeds.predecode_links(liens + [liens[0]], cache)
        check(len(appels) == 5, f"5 liens distincts -> 5 décodages, pas 6 (obtenu : {len(appels)})")
        check(resolus[liens[0]] == "https://vrai-site.fr/0", "le lien est bien résolu")
        check(cache[liens[0]] == "https://vrai-site.fr/0", "le cache partagé est alimenté")

        # Deuxième fournée : tout est déjà en cache, plus aucun décodage.
        appels.clear()
        fetch_feeds.predecode_links(liens, cache)
        check(appels == [], "un lien déjà connu du cache n'est pas redécodé")

        # Un décodage qui échoue renvoie le lien inchangé : il ne doit PAS
        # entrer en cache, sinon un autre flux portant le même article ne
        # retenterait jamais, alors qu'en séquentiel il retentait.
        appels.clear()
        cache2 = {}
        rate = "https://news.google.com/rss/articles/casse"
        fetch_feeds.decode_google_news_link = lambda u: u
        fetch_feeds.predecode_links([rate], cache2)
        check(rate not in cache2, "un décodage raté n'est pas mis en cache")
    finally:
        fetch_feeds.decode_google_news_link = vrai


def test_onglets_par_domaine():
    print("\n[onglets] le classement suit l'éditeur, pas la source qui a trouvé")
    import fetch_feeds

    gnews_fr = next(f for f in fetch_feeds.FEEDS if f["id"] == "gnews-fr")
    gnews_en = next(f for f in fetch_feeds.FEEDS if f["id"] == "gnews-en")
    rmag = next(f for f in fetch_feeds.FEEDS if f["id"] == "rockstarmag")
    yt = next(f for f in fetch_feeds.FEEDS if f["id"] == "rockstar-youtube")

    # Le défaut d'origine : Google News trouve un article du Newswire, et il
    # atterrit dans « Non Rockstar » parce que la SOURCE n'est pas officielle.
    newswire = "https://www.rockstargames.com/newswire/article/517oa1/gta-vi-pre-orders"
    check(fetch_feeds.statut_officiel(newswire, gnews_en),
          "un lien Newswire trouvé par Google News est officiel")
    check(fetch_feeds.statut_officiel(newswire, None),
          "il l'est même sans source connue : le domaine suffit")
    check(fetch_feeds.statut_officiel("https://ir.take2games.com/news/x", gnews_en),
          "Take-Two aussi")

    # Symétrique pour Rockstar Mag.
    art_rmag = "https://www.rockstarmag.fr/gta-6-decouvrez-la-nouvelle-preview-du-jeu/"
    check(fetch_feeds.statut_rockstarmag(art_rmag, gnews_fr),
          "un article rockstarmag.fr trouvé par Google News va dans son onglet")
    check(fetch_feeds.statut_rockstarmag(art_rmag, None),
          "le domaine suffit là aussi")
    check(fetch_feeds.statut_rockstarmag("https://www.jeuxvideo.com/news/x", rmag),
          "la déclaration de source reste honorée si le lien sort du domaine")

    # Et surtout : aucune contamination.
    check(not fetch_feeds.statut_officiel("https://www.ign.com/articles/gta-6", gnews_en),
          "un article IGN ne devient pas officiel")
    check(not fetch_feeds.statut_rockstarmag("https://www.ign.com/articles/gta-6", gnews_en),
          "ni RockstarMag")
    check(not fetch_feeds.statut_officiel("https://www.youtube.com/watch?v=abc", gnews_en),
          "une vidéo YouTube trouvée par Google News n'est PAS officielle")
    check(fetch_feeds.statut_officiel("https://www.youtube.com/watch?v=abc", yt),
          "mais elle l'est venant de la chaîne de Rockstar, qui déclare ce domaine")
    check(not fetch_feeds.statut_officiel("", gnews_en),
          "un lien vide ne fait rien passer")

    # La repasse rétroactive corrige DANS LES DEUX SENS. Ne rétrograder que
    # les faux officiels laissait les vrais non détectés à l'abandon :
    # l'historique n'est jamais rejoué dans le pipeline de collecte.
    historique = [
        # à promouvoir : publiés par Rockstar / Rockstar Mag, trouvés ailleurs
        {"source": "Google News (EN)", "link": newswire, "official": False, "rockstarmag": False},
        {"source": "Google News (FR)", "link": art_rmag, "official": False, "rockstarmag": False},
        # à rétrograder : marqué officiel alors que le lien ne l'est pas
        {"source": "Rockstar Games (officiel EN)", "link": "https://www.ign.com/a",
         "official": True, "rockstarmag": False},
        # à laisser tel quel
        {"source": "Rockstar Games (YouTube)", "link": "https://www.youtube.com/watch?v=abc",
         "official": True, "rockstarmag": False},
        {"source": "PC Gamer", "link": "https://www.pcgamer.com/gta6",
         "official": False, "rockstarmag": False},
        # source disparue de FEEDS (ancien nom) : jugée sur son seul domaine
        {"source": "RockstarMag.fr", "link": art_rmag, "official": False, "rockstarmag": True},
    ]
    fetch_feeds.recheck_official_status(historique)
    check(historique[0]["official"] is True, "le Newswire est promu officiel rétroactivement")
    check(historique[1]["rockstarmag"] is True, "l'article Rockstar Mag est promu rétroactivement")
    check(historique[2]["official"] is False, "le faux officiel est toujours rétrogradé")
    check(historique[3]["official"] is True, "la vidéo de la chaîne garde son statut")
    check(historique[4]["official"] is False and historique[4]["rockstarmag"] is False,
          "un article tiers reste dans « Non Rockstar »")
    check(historique[5]["rockstarmag"] is True,
          "une source renommée garde son onglet grâce au domaine")

    # Un article ne doit jamais tomber dans deux onglets : les trois filtres
    # de l'app (official / rockstarmag / ni l'un ni l'autre) se partagent le
    # fil, et un doublon fausserait les compteurs.
    for item in historique:
        check(not (item["official"] and item["rockstarmag"]),
              f"pas de double appartenance : {item['source']}")



def test_couverture_par_lien():
    print("\n[couverture] « N sources » compte des rédactions, pas des flux")
    import fetch_feeds

    LIEN = "https://www.rockstargames.com/newswire/article/9k2k/extended-look"
    base = {"source": "Rockstar Games (officiel EN)", "link": LIEN, "title": "Extended Look"}

    # Le cas réel qui a produit le premier faux 🔥 : quatre requêtes Google
    # News différentes remontent la MÊME page du Newswire.
    for flux in ("Rockstar Games (annonces)", "Google News (EN)", "GTA 6 x Netflix"):
        fetch_feeds.record_coverage(base, {"source": flux, "link": LIEN})
    check(len(base.get("extraSources") or []) == 0,
          "le même lien trouvé par trois autres flux n'ajoute aucune source")
    check(not fetch_feeds.is_hot(base), "il ne devient donc pas une actu majeure")

    # Une vraie rédaction, avec sa propre URL, compte.
    fetch_feeds.record_coverage(base, {"source": "IGN", "link": "https://www.ign.com/a"})
    fetch_feeds.record_coverage(base, {"source": "Kotaku", "link": "https://kotaku.com/b"})
    check(len(base["extraSources"]) == 2, "deux rédactions distinctes sont comptées")

    # Deux flux différents rapportant la même URL tierce : un seul compte.
    fetch_feeds.record_coverage(base, {"source": "Google News (FR)", "link": "https://www.ign.com/a"})
    check(len(base["extraSources"]) == 2,
          "un autre flux sur une URL déjà connue n'ajoute rien")

    # La règle historique tient toujours : même nom de source, on ignore.
    fetch_feeds.record_coverage(base, {"source": "IGN", "link": "https://www.ign.com/autre"})
    check(len(base["extraSources"]) == 2, "la même source deux fois reste ignorée")

    check(1 + len(base["extraSources"]) == 3, "le compte affiché vaut 3, pas 6")

    # Un article sans lien ne doit pas faire exploser la fonction.
    vide = {"source": "A", "link": ""}
    fetch_feeds.record_coverage(vide, {"source": "B", "link": ""})
    check(len(vide.get("extraSources") or []) == 1,
          "des liens vides n'empêchent pas de compter deux sources nommées")

    # --- Reprise de l'historique déjà gonflé ---
    # Sans elle, les articles enregistrés avant le correctif garderaient leur
    # compte faux : l'historique n'est jamais rejoué dans la collecte.
    historique = [
        {"link": LIEN, "extraSources": [
            {"source": "Rockstar Games (annonces)", "link": LIEN},
            {"source": "Google News (EN)", "link": LIEN},
            {"source": "GTA 6 x Netflix", "link": LIEN},
        ]},
        {"link": "https://a.fr/1", "extraSources": [
            {"source": "IGN", "link": "https://www.ign.com/a"},
            {"source": "Google News (FR)", "link": "https://www.ign.com/a"},
            {"source": "Kotaku", "link": "https://kotaku.com/b"},
        ]},
        {"link": "https://b.fr/2", "extraSources": [{"source": "IGN", "link": "https://www.ign.com/c"}]},
        {"link": "https://c.fr/3"},
    ]
    fetch_feeds.deduplique_couverture(historique)
    check("extraSources" not in historique[0],
          "un article gonflé par un seul lien perd entièrement ses sources en trop")
    check(not fetch_feeds.is_hot(historique[0]), "et perd son badge d'actu majeure")
    check(len(historique[1]["extraSources"]) == 2,
          "un doublon est retiré, les deux vraies rédactions restent")
    check([a["source"] for a in historique[1]["extraSources"]] == ["IGN", "Kotaku"],
          "c'est la première occurrence qui est gardée, dans l'ordre")
    check(len(historique[2]["extraSources"]) == 1, "un article déjà sain n'est pas touché")
    check("extraSources" not in historique[3], "un article sans sources reste sans sources")

    # Idempotence : rejouer la passe ne doit plus rien changer.
    avant = [len(i.get("extraSources") or []) for i in historique]
    fetch_feeds.deduplique_couverture(historique)
    check([len(i.get("extraSources") or []) for i in historique] == avant,
          "rejouer la passe est sans effet")



def test_doublons_de_titre():
    print("\n[doublons] même titre exact, quelle que soit l'ancienneté")
    import fetch_feeds

    # Le cas réel : le même article sous deux URL, découvert par deux flux à
    # des heures différentes. La fenêtre floue se compte en ARTICLES, pas en
    # heures : lors d'un pic à 288 articles/jour elle ne couvre plus que
    # douze heures, et ces paires lui échappaient.
    a = {"title": "We've Seen GTA 6 Gameplay IRL", "link": "https://ign.com/a",
         "source": "IGN", "date": "2026-08-28T01:07:00+00:00"}
    b = {"title": "We’ve Seen GTA 6 Gameplay IRL", "link": "https://fr.ign.com/b",
         "source": "IGN France", "date": "2026-08-28T01:07:00+00:00"}
    index = {fetch_feeds.normalize_title(a["title"]): a}
    # Fenêtre VIDE : c'est tout l'intérêt, l'index n'a pas d'horizon.
    check(fetch_feeds.find_duplicate(b, [a], {a["link"]: a}, [], index) is a,
          "reconnu alors que la fenetre floue ne le voyait plus")
    check(fetch_feeds.find_duplicate(b, [a], {a["link"]: a}, []) is None,
          "sans l'index, il passait entre les mailles — le défaut d'origine")

    # Un titre vide ne prouve rien : deux articles sans titre ne sont pas le
    # même article, et les fusionner ferait disparaître le second.
    v1 = {"title": "", "link": "https://x.fr/1", "source": "A"}
    v2 = {"title": "", "link": "https://x.fr/2", "source": "B"}
    check(fetch_feeds.find_duplicate(v2, [v1], {v1["link"]: v1}, [], {"": v1}) is None,
          "deux titres vides ne fusionnent pas")

    # --- Reprise de l'historique ---
    hist = [
        {"title": "Même titre", "link": "https://a.fr/1", "source": "A", "date": "2026-08-02T00:00:00+00:00"},
        {"title": "MÊME TITRE !", "link": "https://b.fr/2", "source": "B", "date": "2026-08-01T00:00:00+00:00"},
        {"title": "Autre sujet", "link": "https://c.fr/3", "source": "C", "date": "2026-08-03T00:00:00+00:00"},
        {"title": "", "link": "https://d.fr/4", "source": "D", "date": "2026-08-04T00:00:00+00:00"},
        {"title": "", "link": "https://e.fr/5", "source": "E", "date": "2026-08-05T00:00:00+00:00"},
    ]
    r = fetch_feeds.fusionne_doublons_de_titre(list(hist))
    check(len(r) == 4, "une seule fusion sur cinq articles")
    garde = next(i for i in r if i["link"] == "https://b.fr/2")
    check(garde is not None, "c'est le PLUS ANCIEN qui est conservé")
    check([e["source"] for e in garde.get("extraSources") or []] == ["A"],
          "le plus récent devient une source supplémentaire")
    check(sum(1 for i in r if i["title"] == "") == 2,
          "les deux titres vides survivent tous les deux")

    # Idempotence : rejouer la passe ne doit plus rien changer.
    r2 = fetch_feeds.fusionne_doublons_de_titre(list(r))
    check(len(r2) == len(r), "rejouer la passe est sans effet")

    # Jamais de fusion floue rétroactive : deux titres proches mais distincts
    # doivent rester séparés, même au-dessus du seuil de similarité.
    proches = [
        {"title": "Our GTA 6 Extended Look Predictions", "link": "https://g.fr/1",
         "source": "GTA BOOM", "date": "2026-08-01T00:00:00+00:00"},
        {"title": "How Our GTA 6 Extended Look Predictions Held Up", "link": "https://g.fr/2",
         "source": "GTA BOOM", "date": "2026-08-02T00:00:00+00:00"},
    ]
    check(fetch_feeds.title_similarity(proches[0]["title"], proches[1]["title"])
          >= fetch_feeds.SIMILARITY_THRESHOLD,
          "ces deux titres passent pourtant le seuil de similarité")
    check(len(fetch_feeds.fusionne_doublons_de_titre(list(proches))) == 2,
          "et restent malgré tout séparés : le doute profite à la séparation")



def test_chaine_youtube_rockstarmag():
    print("\n[sources] la chaîne YouTube de RockstarMag dans l'onglet RockstarMag")
    import fetch_feeds

    yt = next(f for f in fetch_feeds.FEEDS if f["id"] == "rockstarmag-youtube")
    lien = "https://www.youtube.com/watch?v=abc"

    # Le classement par domaine ne peut RIEN pour elle : le lien pointe vers
    # youtube.com, pas rockstarmag.fr. C'est la déclaration de la source qui
    # doit prendre le relais — sans quoi les vidéos tomberaient dans
    # « Non Rockstar ».
    check(not fetch_feeds.statut_rockstarmag(lien, None),
          "un lien YouTube seul ne suffit pas à désigner RockstarMag")
    check(fetch_feeds.statut_rockstarmag(lien, yt),
          "mais la chaîne déclarée y range bien ses vidéos")
    check(not fetch_feeds.statut_officiel(lien, yt),
          "et elle n'est surtout pas officielle : ce n'est pas Rockstar")

    # Aucune contamination : une autre source sur YouTube reste où elle est.
    gnews = next(f for f in fetch_feeds.FEEDS if f["id"] == "gnews-fr")
    check(not fetch_feeds.statut_rockstarmag(lien, gnews),
          "une vidéo trouvée par Google News ne devient pas RockstarMag")

    # Pas de no_filter_at_all, contrairement au flux d'articles du même
    # média : la chaîne couvre toute la production Rockstar.
    check(not yt.get("no_filter_at_all"),
          "le filtre reste actif sur la chaîne")
    articles = next(f for f in fetch_feeds.FEEDS if f["id"] == "rockstarmag")
    check(articles.get("no_filter_at_all") is True,
          "alors que le flux d'articles garde son exception, elle est inchangée")
    check(sum(1 for f in fetch_feeds.FEEDS if f.get("no_filter_at_all")) == 1,
          "une seule source sans filtre dans tout FEEDS")

    # Le filtre porte sur le titre ET la description : une vidéo au titre
    # elliptique passe si sa description parle du sujet.
    check(fetch_feeds.passe_le_filtre(yt, "GTA 6 | Tout sur la bande-annonce", ""),
          "un titre explicite passe")
    check(fetch_feeds.passe_le_filtre(yt, "On En Parle #12",
                                      "Un point complet sur GTA 6 et Vice City"),
          "un titre elliptique passe grâce à sa description")
    check(not fetch_feeds.passe_le_filtre(yt, "Red Dead Redemption 2 : les secrets",
                                          "Notre documentaire sur RDR2"),
          "le contenu Red Dead reste écarté")

    # Un onglet, un seul : official et rockstarmag ne peuvent pas coexister.
    check(not (fetch_feeds.statut_officiel(lien, yt)
               and not fetch_feeds.statut_rockstarmag(lien, yt)),
          "pas de double appartenance possible")


def test_timeout_reseau():
    print("\n[réseau] un délai maximal existe et vaut ce qui est documenté")
    import socket
    import fetch_feeds

    # feedparser n'accepte aucun paramètre de timeout : il passe par urllib,
    # qui suit le défaut des sockets. Sans ce défaut, une source qui accepte
    # la connexion puis se tait bloque son fil indéfiniment et le passage ne
    # se termine jamais. Ce test garde le garde-fou en place.
    check(socket.getdefaulttimeout() == fetch_feeds.FETCH_TIMEOUT,
          f"importer fetch_feeds pose un timeout global de {fetch_feeds.FETCH_TIMEOUT} s")
    check(socket.getdefaulttimeout() is not None,
          "le timeout n'est pas None (attente infinie)")
    check(0 < fetch_feeds.FETCH_TIMEOUT <= 60,
          "le timeout est dans une plage raisonnable")


def test_source_cassee_vs_muette():
    print("\n[sources] une page HTML ne se confond plus avec un flux vide")
    import fetch_feeds

    # Cas réel du 30/08/2026 : IGN et Kotaku renvoyaient « 0 entrée » sans
    # qu'on puisse savoir si le flux était vide ou si la réponse n'était pas
    # un flux du tout. Les deux appellent des gestes différents.
    infos = {
        "bloquee": {"raw_count": 0, "not_modified": False,
                    "http_status": 403, "not_a_feed": True},
        "vide":    {"raw_count": 0, "not_modified": False, "http_status": 200},
        "trois_zero": {"raw_count": 0, "not_modified": True, "http_status": 304},
    }
    feeds_avant = fetch_feeds.FEEDS
    fetch_feeds.FEEDS = [{"id": k, "name": k, "url": "", "official": False}
                         for k in infos]
    try:
        sante = {s["id"]: s for s in fetch_feeds.build_sources_health([], infos, {})}
    finally:
        fetch_feeds.FEEDS = feeds_avant

    check(sante["bloquee"]["status"] == "cassee",
          "une réponse qui n'est pas un flux donne le statut « cassee »")
    check(sante["bloquee"]["http_status"] == 403,
          "le code HTTP est conservé pour le diagnostic")
    check(sante["vide"]["status"] == "muette",
          "un flux valide mais vide reste « muette »")
    check(sante["trois_zero"]["status"] != "muette",
          "une réponse 304 n'est jamais prise pour une panne")

    # Le point qui casse en silence si on l'oublie : « cassee » doit compter
    # comme « ne rapporte rien », sinon le compteur de passages muets repart
    # à zéro et une fausse alerte de rétablissement part sur Discord.
    check(fetch_feeds.ne_rapporte_rien(sante["bloquee"]),
          "une source cassée compte comme ne rapportant rien")
    check(fetch_feeds.ne_rapporte_rien(sante["vide"]),
          "une source muette aussi")
    check(not fetch_feeds.ne_rapporte_rien({"status": "ok"}),
          "une source qui répond, non")

    # « muette » et « cassée » décrivent la même conséquence. Une source qui
    # passe de l'une à l'autre ne doit PAS voir son chronomètre repartir de
    # zéro : ça retarderait l'alerte de 24 h et, au retour, déclencherait un
    # faux « source rétablie » pour une panne jamais signalée.
    from datetime import timedelta
    t0 = datetime(2026, 8, 30, 8, 0, tzinfo=timezone.utc)
    depart = (t0 - timedelta(hours=fetch_feeds.DEAD_SOURCE_HOURS)).isoformat()
    liste = [dict(sante["bloquee"])]
    suivi, alertes = fetch_feeds.suivre_sources_muettes(
        liste, {"bloquee": {"depuis": depart, "succes": 0, "alertee": False}},
        maintenant=t0)
    check(suivi["bloquee"]["depuis"] == depart,
          "le chronomètre continue de tourner quand une muette devient cassée")
    check(any(a["type"] == "tombee" for a in alertes),
          "et l'alerte part bien au franchissement des 24 h")


def test_compteur_echecs_decodage():
    print("\n[Google News] les décodages ratés sont comptés, pas seulement tracés")
    import fetch_feeds

    fetch_feeds.reinitialise_echecs_decodage()
    check(fetch_feeds.echecs_decodage() == 0, "compteur remis à zéro au début du passage")

    # decode_google_news_link renvoie le lien inchangé quand il échoue :
    # c'est ce que predecode_links compte, sans jamais perdre l'article.
    liens = ["https://news.google.com/rss/articles/AAA",
             "https://news.google.com/rss/articles/BBB"]
    reel = fetch_feeds.decode_google_news_link
    fetch_feeds.decode_google_news_link = lambda u: u  # échec pour les deux
    try:
        journal = []
        resolus = fetch_feeds.predecode_links(liens, {}, journal)
    finally:
        fetch_feeds.decode_google_news_link = reel

    check(fetch_feeds.echecs_decodage() == 2, "deux échecs comptés")
    check(all(resolus[l] == l for l in liens),
          "le lien d'origine est conservé : aucun article perdu")
    check(any("échec" in l for l in journal), "l'échec apparaît dans le journal")

    fetch_feeds.reinitialise_echecs_decodage()
    check(fetch_feeds.echecs_decodage() == 0, "et le compteur se réinitialise")


def test_reparation_retroactive_du_decodage():
    print("\n[Google News] réparer ce qui est entré pendant la panne du 03/10")
    import fetch_feeds, feed_store, os, shutil, tempfile

    VIGNETTE = "https://lh3.googleusercontent.com/proxy/abc=-w280-h168"

    def kiosque(n, image=VIGNETTE, date="2026-10-04T10:0%d:00+00:00"):
        return {"link": "https://news.google.com/rss/articles/CBMi%d" % n,
                "title": "article %d" % n, "source": "Google News",
                "date": date % (n % 10), "image": image}

    table = {"https://news.google.com/rss/articles/CBMi1": "https://ign.com/a1",
             "https://news.google.com/rss/articles/CBMi2": "https://gamespot.com/a2",
             "https://news.google.com/rss/articles/CBMi3": "https://ign.com/a3"}

    reel = fetch_feeds.predecode_links
    fetch_feeds.predecode_links = lambda liens, cache=None, journal=None: {
        l: table.get(l, l) for l in liens}
    try:
        # --- le fil ---------------------------------------------------
        propre = {"link": "https://pcgamer.com/deja-bon", "title": "déjà bon",
                  "date": "2026-10-04T09:00:00+00:00", "image": "https://pcgamer.com/i.jpg"}
        vraie_image = kiosque(2, image="https://gamespot.com/vraie.jpg")
        items = [kiosque(1), vraie_image, propre]
        items, repares, sans_vignette = fetch_feeds.redecode_liens_stockes(items)

        check(repares == 2, "les deux liens de kiosque sont re-décodés, le bon lien est laissé")
        check(items[0]["link"] == "https://ign.com/a1", "le vrai lien remplace celui du kiosque")
        check(items[0]["source_link"] == "https://news.google.com/rss/articles/CBMi1",
              "l'ancien lien est gardé dans source_link : c'est lui qui retrouve les articles lus")
        check(items[0]["image"] is None,
              "la vignette grise de Google est effacée pour qu'on en cherche une vraie")
        check(vraie_image["image"] == "https://gamespot.com/vraie.jpg",
              "une VRAIE miniature déjà trouvée n'est pas effacée au passage")
        check([i["link"] for i in sans_vignette] == ["https://ign.com/a1"],
              "et seuls les articles réellement privés d'image sont rendus à fetch_missing_images")
        check(propre == {"link": "https://pcgamer.com/deja-bon", "title": "déjà bon",
                         "date": "2026-10-04T09:00:00+00:00",
                         "image": "https://pcgamer.com/i.jpg"},
              "un article qui n'est pas passé par Google News n'est pas touché")

        # Idempotence : plus un seul lien news.google.com, donc plus rien à faire.
        check(fetch_feeds.redecode_liens_stockes(items)[1] == 0,
              "rejouée, la passe ne refait rien")

        # Le budget coupe ENTRE deux paquets, et ce qui reste repart au
        # passage suivant plutôt que d'être perdu.
        gros = [kiosque(1) for _ in range(200)]
        for n, i in enumerate(gros):
            i["link"] = "https://news.google.com/rss/articles/G%d" % n
            table[i["link"]] = "https://media.test/%d" % n
        tictac = iter([0] + [0] * 2 + [999] * 50)
        _, coupes, _ = fetch_feeds.redecode_liens_stockes(
            gros, budget_s=10, horloge=lambda: next(tictac))
        restants = sum(1 for i in gros if "news.google.com" in i["link"])
        check(0 < coupes < 200, "le budget coupe la passe au lieu de risquer le job (%d réparés)" % coupes)
        check(coupes + restants == 200, "et rien n'est perdu : le reste repart au passage suivant")

        # --- l'archive ------------------------------------------------
        rep = tempfile.mkdtemp(prefix="archive-decodage-")
        try:
            sorti_du_fil = kiosque(3)
            feed_store.archiver([kiosque(1), sorti_du_fil], rep)
            check(len(feed_store.lire_mois("2026-10", rep)) == 2, "deux articles archivés")

            vues = []
            total, mois = fetch_feeds.redecode_archives(
                decoded_cache={"https://news.google.com/rss/articles/CBMi1":
                               "https://ign.com/a1"},
                liens_du_fil={"https://ign.com/a1"},
                repertoire=rep,
                cherche_miniatures=lambda items: vues.extend(items))

            archive = {i["link"]: i for i in feed_store.lire_mois("2026-10", rep)}
            check(total == 2 and mois == ["2026-10"],
                  "l'archive est réparée elle aussi — sinon les 55 articles sortis "
                  "de la fenêtre garderaient le lien du kiosque pour toujours")
            check(set(archive) == {"https://ign.com/a1", "https://ign.com/a3"},
                  "y compris l'article que le fil ne connaît plus, décodé par le réseau")
            check(archive["https://ign.com/a1"]["source_link"].startswith("https://news.google.com"),
                  "l'archive garde elle aussi l'ancien lien")
            check([i["link"] for i in vues] == ["https://ign.com/a3"],
                  "seul l'article sorti du fil fait chercher une miniature ici : "
                  "la copie d'archive de l'autre sera écrasée par celle du fil")

            # LE point de la passe : `archiver` fusionne par lien. Sans
            # réparation en place, l'article corrigé entrerait une SECONDE
            # fois à côté de sa copie restée sous le lien du kiosque.
            du_fil = dict(kiosque(1))
            du_fil["link"] = "https://ign.com/a1"
            du_fil["source_link"] = "https://news.google.com/rss/articles/CBMi1"
            du_fil["image"] = "https://ign.com/vraie.jpg"
            feed_store.archiver([du_fil], rep)
            apres = feed_store.lire_mois("2026-10", rep)
            check(len(apres) == 2,
                  "le fil réparé se fond dans l'archive réparée sans créer de doublon")

            check(fetch_feeds.redecode_archives(repertoire=rep,
                                                cherche_miniatures=lambda i: None) == (0, []),
                  "rejouée, la passe d'archive ne réécrit aucun mois")
        finally:
            shutil.rmtree(rep, ignore_errors=True)
    finally:
        fetch_feeds.predecode_links = reel


def test_cache_de_decodage_hors_du_fil():
    print("\n[réseau] le cache de décodage quitte ce que le téléphone télécharge")
    import feed_store, json, os, shutil, tempfile
    from datetime import datetime, timedelta, timezone

    maintenant = datetime(2026, 10, 6, 12, tzinfo=timezone.utc)

    def art(n, jours, kiosque=True):
        i = {"link": "https://media.test/a%d" % n, "title": "titre %d" % n,
             "date": (maintenant - timedelta(days=jours)).isoformat()}
        if kiosque:
            i["source_link"] = "https://news.google.com/rss/articles/CBMi%d" % n
        return i

    rep = tempfile.mkdtemp(prefix="cache-")
    chemin = os.path.join(rep, "decode-cache.json")
    try:
        # --- le fichier ------------------------------------------------
        check(feed_store.lire_cache_decodage(chemin) == {},
              "un cache absent rend {} — il se reconstruit, il ne fait pas échouer le passage")
        open(chemin, "w").write("ceci n'est pas du JSON")
        check(feed_store.lire_cache_decodage(chemin) == {},
              "un cache illisible non plus")

        cache = {"https://news.google.com/rss/articles/CBMi2": "https://media.test/a2",
                 "https://news.google.com/rss/articles/CBMi1": "https://media.test/a1"}
        feed_store.ecrire_cache_decodage(cache, chemin, maintenant)
        check(feed_store.lire_cache_decodage(chemin) == cache,
              "ce qu'on écrit est ce qu'on relit")
        ecrit = json.load(open(chemin, encoding="utf-8"))
        check(list(ecrit["liens"]) == sorted(cache),
              "les liens sont TRIÉS : réécrit 28 fois par jour, un ordre instable "
              "empêcherait Git d'en faire un petit delta")

        # Une entrée mal formée est ignorée plutôt que de tout faire tomber.
        json.dump({"liens": {"bon": "https://x.test/1", "mauvais": None, "": "vide"}},
                  open(chemin, "w"))
        check(feed_store.lire_cache_decodage(chemin) == {"bon": "https://x.test/1"},
              "les entrées abîmées sont écartées une par une")

        # --- l'élagage du cache ----------------------------------------
        items = [art(1, 1), art(2, 20)]
        items[1]["extraSources"] = [{"source": "ailleurs", "link": "https://autre.test/b"}]
        cache = {"k1": "https://media.test/a1",      # article du fil
                 "k2": "https://autre.test/b",       # autre source d'un article du fil
                 "k3": "https://parti.test/vieux"}   # plus nulle part
        reste = feed_store.elague_cache_decodage(cache, items)
        check(set(reste) == {"k1", "k2"},
              "le cache garde ce qui peut encore servir, et jette le reste (%s)" % sorted(reste))
        check("k2" in reste,
              "y compris les « autres sources » : c'est sous ce lien-là qu'un "
              "article dédupliqué reparaîtra dans son flux")
        check(feed_store.elague_cache_decodage(reste, items) == reste,
              "rejoué, l'élagage ne retire plus rien")

        # --- l'élagage de source_link ----------------------------------
        items = [art(1, 1), art(2, 3), art(3, 10), art(4, 60), art(5, 2, kiosque=False)]
        n = feed_store.elague_source_link(items, maintenant, jours=7)
        gardent = [i["link"] for i in items if i.get("source_link")]
        check(n == 2, "les deux articles de plus de 7 jours perdent leur source_link")
        check(gardent == ["https://media.test/a1", "https://media.test/a2"],
              "les récents le gardent : c'est eux que l'app doit pouvoir suivre")
        check(feed_store.elague_source_link(items, maintenant, jours=7) == 0,
              "rejoué, il n'y a plus rien à retirer")

        # LE point de tout le lot : ce qu'on retire est bien ce qui pesait.
        # Mesuré le 06/10/2026 sur le fil réel, 994 Ko gzip dont 533 de
        # source_link. Ici on vérifie la mécanique, pas le chiffre.
        avec = len(json.dumps([art(n, 30) for n in range(50)], ensure_ascii=False))
        sans_items = [art(n, 30) for n in range(50)]
        feed_store.elague_source_link(sans_items, maintenant, jours=7)
        sans = len(json.dumps(sans_items, ensure_ascii=False))
        check(sans < avec * 0.75,
              "retirer le champ allège réellement le fichier publié (%d -> %d o)" % (avec, sans))
    finally:
        shutil.rmtree(rep, ignore_errors=True)

    # --- l'archive, que `archiver` seul n'aurait jamais allégée --------
    rep = tempfile.mkdtemp(prefix="arch-alleger-")
    try:
        vieux = art(9, 400)          # un mois que la fenêtre ne touche plus
        recent = art(10, 1)
        feed_store.archiver([vieux, recent], rep, maintenant)
        n, mois = feed_store.elague_source_link_archives(rep, maintenant, jours=7)
        reste = {i["link"]: i.get("source_link")
                 for m in feed_store.mois_archives(rep)
                 for i in feed_store.lire_mois(m, rep)}
        check(n == 1 and reste[vieux["link"]] is None,
              "un mois ancien est allégé lui aussi — sinon il garderait le champ "
              "pour toujours, `archiver` ne le relisant jamais")
        check(reste[recent["link"]] is not None,
              "et l'article récent garde le sien, dans l'archive comme dans le fil")
        check(feed_store.elague_source_link_archives(rep, maintenant, jours=7) == (0, []),
              "rejouée, la passe ne réécrit aucun mois")
    finally:
        shutil.rmtree(rep, ignore_errors=True)

    # --- et le robot s'en sert bien dans cet ordre ----------------------
    src = open("fetch_feeds.py", encoding="utf-8").read()
    corps = src[src.index("def main("):]
    pos_ecrit = corps.index("feed_store.ecrire_cache_decodage(")
    # LA FENÊTRE PAR DÉFAUT, verrouillée : tous les contrôles ci-dessus passent « jours=7 » en dur et ne
    # voyaient donc pas un changement de la constante. Trois jours depuis le 10/11/2026 (choix d'Antoni).
    check(feed_store.JOURS_SOURCE_LINK_PUBLIE == 3,
          "source_link se garde TROIS jours dans le fil publié (trouvé : %s)" % feed_store.JOURS_SOURCE_LINK_PUBLIE)
    ref = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    jeunes_vieux = [
        {"link": "a", "source_link": "k", "date": (ref - timedelta(days=2, hours=23)).isoformat()},
        {"link": "b", "source_link": "k", "date": (ref - timedelta(days=3, hours=1)).isoformat()},
    ]
    feed_store.elague_source_link(jeunes_vieux, ref)
    check("source_link" in jeunes_vieux[0] and "source_link" not in jeunes_vieux[1],
          "par défaut, un article de 2 j 23 h garde son source_link et un article de 3 j 1 h le perd")
    pos_elague = corps.index("feed_store.elague_source_link(")
    pos_garde = corps.index("feed_store.valide_avant_ecriture(")
    pos_publie = corps.index("feed_store.write_feed_pair(")
    check(pos_garde < pos_ecrit,
          "le cache n'est écrit qu'APRÈS le garde-fou : un passage refusé ne laisse rien")
    check(pos_ecrit < pos_elague,
          "le cache est sur le disque AVANT qu'on retire le champ des articles — "
          "sinon la correspondance serait perdue pour de bon")
    check(pos_elague < pos_publie,
          "et l'élagage précède la publication, sinon il ne servirait à rien")
    check("feed_store.lire_cache_decodage()" in corps,
          "le cache est relu depuis son fichier au début du passage")
    check(corps.index("feed_store.elague_source_link_archives(") < pos_publie,
          "l'archive est allégée au même passage que le fil")


def test_journal_des_incidents():
    print("\n[sources] se souvenir d'une panne qui s'est réparée toute seule")
    import fetch_feeds, feed_store
    from datetime import datetime, timedelta, timezone

    # Le scénario est celui du 02/10/2026, rejoué : reddit-leaks muette un
    # passage, revenue au suivant, jamais alertée. Pour le savoir, il avait
    # fallu rejouer 120 versions de feed.json — c'est ce que ce journal
    # remplace.
    t0 = datetime(2026, 10, 2, 0, 2, tzinfo=timezone.utc)

    def sante(statut, sid="reddit-leaks", nom="Reddit — fuites et rumeurs"):
        return [{"id": sid, "name": nom, "status": statut}]

    suivi, alertes = fetch_feeds.suivre_sources_muettes(sante("muette"), {}, t0)
    check(not alertes and suivi["reddit-leaks"]["succes"] == 0,
          "la panne commence sans alerte : il faut 24 h pour en déclencher une")
    check(fetch_feeds.incidents_termines(sante("muette"), {}, suivi, t0) == [],
          "et rien n'est inscrit tant qu'elle dure — le journal est une "
          "mémoire, pas un état")

    # Deux passages réussis d'affilée : REPRISE_CONFIRMEE est atteint, la
    # source quitte le suivi, et c'est là que tout se perdait.
    t1 = t0 + timedelta(hours=1)
    suivi1, _ = fetch_feeds.suivre_sources_muettes(sante("ok"), suivi, t1)
    check(fetch_feeds.incidents_termines(sante("ok"), suivi, suivi1, t1) == [],
          "une seule réussite ne clôt rien : la reprise doit être confirmée")
    t2 = t0 + timedelta(hours=2)
    suivi2, alertes2 = fetch_feeds.suivre_sources_muettes(sante("ok"), suivi1, t2)
    finis = fetch_feeds.incidents_termines(sante("ok"), suivi1, suivi2, t2)
    check(suivi2 == {} and not alertes2,
          "la source est rétablie, et sans alerte puisqu'il n'y en avait pas eu")
    check(len(finis) == 1 and finis[0]["source"] == "reddit-leaks",
          "l'incident est inscrit au moment exact où le suivi l'oublie")
    check(finis[0]["debut"] == t0.isoformat() and finis[0]["heures"] == 2.0,
          "avec sa durée réelle (%s h)" % finis[0].get("heures"))
    check(finis[0]["alertee"] is False,
          "et marqué « résolu seul » — c'est CE détail que je n'avais pas su dire")
    check(finis[0]["nom"] == "Reddit — fuites et rumeurs",
          "le nom lisible est gardé : un identifiant ne se lit pas")

    # Une panne longue, elle, a bien été annoncée.
    longue = {"reddit-leaks": {"depuis": t0.isoformat(), "succes": 1, "alertee": True}}
    t3 = t0 + timedelta(hours=30)
    s3, _ = fetch_feeds.suivre_sources_muettes(sante("ok"), longue, t3)
    f3 = fetch_feeds.incidents_termines(sante("ok"), longue, s3, t3)
    check(f3 and f3[0]["alertee"] is True and f3[0]["heures"] == 30.0,
          "une panne de 30 h est inscrite comme ayant été alertée")

    # LES DEUX FAUX RÉTABLISSEMENTS, qui écriraient des incidents imaginaires.
    repos = [{"id": "reddit-leaks", "name": "R", "status": "en_attente"}]
    s4, _ = fetch_feeds.suivre_sources_muettes(repos, longue, t3)
    check(fetch_feeds.incidents_termines(repos, longue, s4, t3) == [],
          "une source au repos (tour de rôle) ne s'est PAS rétablie : on ne "
          "l'a pas interrogée, on ne sait rien d'elle")
    check(fetch_feeds.incidents_termines([], longue, {}, t3) == [],
          "une source RETIRÉE de FEEDS non plus — elle sort du suivi sans "
          "être revenue de quoi que ce soit")

    # --- le décodage, compté comme une source à part entière -------------
    casse = {"casse": True, "raison": "No module named 'selectolax.parser'",
             "depuis": "2026-10-03T17:23:00+00:00"}
    fin = datetime(2026, 10, 6, 7, 33, tzinfo=timezone.utc)
    inc = fetch_feeds.incident_de_decodage(casse, {}, fin)
    check(len(inc) == 1 and inc[0]["source"] == fetch_feeds.ID_DECODAGE,
          "le décodage Google News entre au journal comme une source")
    check(inc[0]["heures"] == 62.2,
          "la panne du 03/10 y figure avec ses %s heures — l'incident le plus "
          "grave du projet, que le journal aurait sinon oublié" % inc[0]["heures"])
    check(fetch_feeds.incident_de_decodage(casse, casse, fin) == [],
          "tant qu'il est cassé, rien n'est inscrit")
    check(fetch_feeds.incident_de_decodage({}, {}, fin) == [],
          "et un décodage qui va bien n'inscrit rien non plus")
    check(fetch_feeds.ID_DECODAGE.startswith("__"),
          "son identifiant est hors d'atteinte d'un vrai identifiant de source")

    # --- la rétention ----------------------------------------------------
    def inc_a(jours, n=0, heures=4.0):
        # 4 h et non 1 h : en dessous de INCIDENTS_DUREE_MIN_H un incident
        # n'entre plus au journal du tout, et ce bloc-ci teste la rétention,
        # pas le filtre. Celui-ci a son propre test, juste en dessous.
        q = fin - timedelta(days=jours)
        return {"source": "s%d" % n, "nom": "S", "debut": q.isoformat(),
                "fin": q.isoformat(), "heures": heures, "alertee": False}

    j = feed_store.ajoute_incidents([inc_a(40), inc_a(29, 1)], [inc_a(0, 2)], fin)
    check([i["source"] for i in j] == ["s2", "s1"],
          "au-delà de 30 jours, un incident sort du journal (%s)"
          % [i["source"] for i in j])
    check(j == sorted(j, key=lambda i: i["fin"], reverse=True),
          "le plus récent d'abord : c'est celui qu'on vient lire")
    gros = [inc_a(1, n) for n in range(150)]
    check(len(feed_store.ajoute_incidents(gros, [], fin)) == feed_store.INCIDENTS_MAX,
          "et le plafond de %d tient, au cas où une source clignoterait"
          % feed_store.INCIDENTS_MAX)
    check(feed_store.ajoute_incidents(None, [], fin) == [],
          "un journal absent n'est pas une erreur : il se remplit tout seul")

    # --- et le robot le publie ------------------------------------------
    src = open("fetch_feeds.py", encoding="utf-8").read()
    corps = src[src.index("def main("):]
    check(corps.index("incidents_termines(") < corps.index("feed_store.ajoute_incidents("),
          "les incidents sont relevés avant d'être versés au journal")
    check('"sources_incidents": journal_incidents' in corps,
          "le journal est publié dans feed.json")
    check(corps.index("feed_store.compte_incidents(") > corps.index("incidents_termines("),
          "le compteur est nourri des mêmes incidents, sans filtre")
    check('"sources_incidents_compte": compteur_incidents' in corps,
          "et il est publié à côté du journal")


def test_le_journal_ne_liste_que_les_incidents_notables():
    print("\n[incidents] la liste filtre, le compteur prend tout")
    import feed_store, fetch_feeds

    # POURQUOI CE FILTRE EXISTE, mesuré le 07/10/2026 en rejouant les 630
    # versions de docs/feed.json : 319 pannes terminées en 21 jours, soit
    # 449 par mois pour un plafond de 100. Le journal livré la veille se
    # serait rempli en une semaine, à quinze lignes par jour, et « aucun
    # incident depuis 30 jours » — la ligne qui justifiait de l'écrire — ne
    # se serait plus jamais affichée.
    def inc(heures, routine=False, sid="vg247", nom="VG247",
            fin="2026-10-05T12:00:00+00:00"):
        i = {"source": sid, "nom": nom, "debut": "2026-10-05T06:00:00+00:00",
             "fin": fin, "heures": heures, "alertee": False}
        if routine:
            i["routine"] = True
        return i

    seuil = feed_store.INCIDENTS_DUREE_MIN_H
    check(feed_store.incident_notable(inc(seuil)),
          "une panne de %s h est listée" % seuil)
    check(not feed_store.incident_notable(inc(seuil - 0.1)),
          "un hoquet plus court ne l'est pas — il y en a 380 par mois")
    check(not feed_store.incident_notable(inc(99.0, routine=True)),
          "et une source déclarée nocturne ne l'est JAMAIS, si longue "
          "soit-elle : c'est un horaire, pas une panne")

    maintenant = datetime(2026, 10, 5, 13, 0, tzinfo=timezone.utc)
    tout = [inc(5.0), inc(0.5, sid="jvc", nom="JV"),
            inc(4.0, routine=True, sid="rockstar-youtube", nom="YT")]
    journal = feed_store.ajoute_incidents([], tout, maintenant)
    check([i["source"] for i in journal] == ["vg247"],
          "sur trois incidents clos, un seul est listé (%s)"
          % [i["source"] for i in journal])

    # MAIS RIEN N'EST PERDU. C'est la contrepartie du filtre, et elle compte
    # autant que lui : une source qui hoquette onze fois par jour sans
    # jamais dépasser trois heures deviendrait invisible sans ce compteur.
    compteur = feed_store.compte_incidents({}, tout, maintenant)
    check(sorted(compteur["2026-10"]) == ["jvc", "rockstar-youtube", "vg247"],
          "les trois sont au compteur, nocturne et hoquet compris (%s)"
          % sorted(compteur.get("2026-10", {})))
    check(compteur["2026-10"]["vg247"]["n"] == 1
          and compteur["2026-10"]["vg247"]["heures"] == 5.0,
          "avec leur nombre et leur durée cumulée")

    # Le cumul est la raison d'être du compteur : il doit survivre au
    # passage suivant, sinon il ne dit rien de plus que la liste.
    compteur = feed_store.compte_incidents(compteur, [inc(1.0)], maintenant)
    check(compteur["2026-10"]["vg247"]["n"] == 2
          and compteur["2026-10"]["vg247"]["heures"] == 6.0,
          "un second hoquet s'ajoute au précédent (%s fois, %s h)"
          % (compteur["2026-10"]["vg247"]["n"],
             compteur["2026-10"]["vg247"]["heures"]))

    ancien = {"2026-07": {"a": {"nom": "A", "n": 1, "heures": 1.0}},
              "2026-08": {"a": {"nom": "A", "n": 1, "heures": 1.0}},
              "2026-09": {"a": {"nom": "A", "n": 1, "heures": 1.0}}}
    garde = feed_store.compte_incidents(ancien, [], maintenant)
    check(sorted(garde) == ["2026-08", "2026-09"],
          "seuls les %d derniers mois sont gardés (%s)"
          % (feed_store.INCIDENTS_MOIS_GARDES, sorted(garde)))

    # L'entrée du compteur est la MÊME que celle du passage précédent, pas
    # une copie partagée : muter le résultat ne doit pas réécrire l'état
    # stocké, sinon un contrôle de publication comparerait une valeur à
    # elle-même.
    stocke = {"2026-10": {"a": {"nom": "A", "n": 1, "heures": 1.0}}}
    feed_store.compte_incidents(stocke, [inc(2.0, sid="a", nom="A")], maintenant)
    check(stocke["2026-10"]["a"]["n"] == 1,
          "et l'état d'entrée n'est pas modifié au passage")

    # --- les flux nocturnes sont DÉCLARÉS, pas devinés -------------------
    nocturnes = [f["id"] for f in fetch_feeds.FEEDS if f.get("tombe_la_nuit")]
    check(sorted(nocturnes) == ["rockstar-youtube", "rockstarmag-youtube"],
          "deux flux sont déclarés nocturnes, les deux YouTube (%s)" % nocturnes)
    check(fetch_feeds.source_nocturne("rockstar-youtube")
          and not fetch_feeds.source_nocturne("vg247"),
          "et la déclaration se lit dans FEEDS, pas dans une liste à part")

    # Le marquage se fait à la CLÔTURE, là où l'incident est fabriqué : si
    # incidents_termines ne le posait pas, le filtre ne verrait rien.
    t0 = datetime(2026, 10, 5, 4, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 10, 5, 8, 0, tzinfo=timezone.utc)
    sante = [{"id": "rockstar-youtube", "name": "Rockstar Games (YouTube)"},
             {"id": "vg247", "name": "VG247"}]
    avant = {"rockstar-youtube": {"depuis": t0.isoformat(), "succes": 0,
                                  "alertee": False},
             "vg247": {"depuis": t0.isoformat(), "succes": 0, "alertee": False}}
    clos = {i["source"]: i for i in
            fetch_feeds.incidents_termines(sante, avant, {}, t1)}
    check(clos["rockstar-youtube"].get("routine") is True,
          "la nuit YouTube est marquée routine à sa clôture")
    check("routine" not in clos["vg247"],
          "et la panne de VG247, à la même heure et de la même durée, ne "
          "l'est pas — c'est la source qui décide, pas l'horaire")


def test_les_incidents_passes_sont_dans_le_fil():
    print("\n[incidents] les pannes d'avant le journal ont été semées")
    import json

    # Le journal a été écrit le 06/10/2026 au soir et il est CHRONOLOGIQUE :
    # il n'enregistre un incident qu'au moment où celui-ci se referme. La
    # panne du décodeur Google News s'était rétablie à 07h36 le matin même,
    # quinze heures plus tôt — elle n'y était donc pas, et l'incident le
    # plus grave du projet manquait au journal des incidents.
    #
    # Les sept notables des trois semaines précédentes ont été reconstruits
    # en rejouant les 630 versions de docs/feed.json à travers
    # incidents_termines, puis semés dans le fil. Ce contrôle existe pour
    # que personne ne les efface par mégarde en régénérant le fichier.
    fil = json.load(open("docs/feed.json", encoding="utf-8"))
    journal = fil.get("sources_incidents") or []
    decodeur = [i for i in journal if i.get("source") == "__decodage__"]
    # LE JOURNAL EST GLISSANT : il ne garde que INCIDENTS_JOURS jours après la
    # clôture d'un incident. Celui du décodeur s'est refermé le 06/10/2026 : à
    # partir du 05/11 il en sort PAR CONSTRUCTION, et ce contrôle, écrit le
    # 06/10, est tombé en échec le 06/11 sans que rien ne soit cassé (mesuré le
    # 07/11/2026 : les 55 incidents du fil commencent tous au 10/10). On exige
    # donc sa présence TANT QU'IL DOIT Y ÊTRE — une marge d'un jour avant la
    # sortie de la fenêtre —, et plus rien après : le seuil de 48 heures, lui,
    # n'a pas bougé.
    import feed_store
    from datetime import datetime, timedelta, timezone
    fin_au_plus_tot = datetime(2026, 10, 6, 0, 0, tzinfo=timezone.utc)
    doit_y_etre = (datetime.now(timezone.utc)
                   < fin_au_plus_tot + timedelta(days=feed_store.INCIDENTS_JOURS - 1))
    # Toujours DEUX contrôles, quelle que soit la date : le nombre annoncé au
    # README est celui de la suite, et un nombre qui change avec l'horloge le
    # ferait mentir le jour où l'incident sort de la fenêtre.
    check(len(decodeur) == 1 if doit_y_etre else len(decodeur) <= 1,
          "la panne du décodeur est au journal tant qu'il doit y être, et "
          "jamais en double (%d entrée(s), fenêtre glissante de %d jours)"
          % (len(decodeur), feed_store.INCIDENTS_JOURS))
    check(not decodeur or decodeur[0]["heures"] > 48,
          "avec ses %s heures, mesurées sur decode_failures : 0 échec au "
          "passage de 15h02 le 03/10, 126 à celui de 16h01, et retour à 0 "
          "le 06/10 à 05h36" % (decodeur[0]["heures"] if decodeur else "(sortie de la fenêtre)"))

    compte = fil.get("sources_incidents_compte") or {}
    check(len(compte) <= 2, "le compteur ne garde que deux mois (%s)"
          % sorted(compte))
    total = sum(e["n"] for m in compte.values() for e in m.values())
    check(total > 300,
          "et il porte les %d coupures reconstruites, pas seulement les "
          "notables" % total)

    recent = json.load(open("docs/feed-recent.json", encoding="utf-8"))
    check(recent.get("sources_incidents") == journal
          and recent.get("sources_incidents_compte") == compte,
          "le fichier allégé porte les mêmes — c'est lui que l'app lit "
          "d'abord, et un écart ferait clignoter le panneau")


def test_plafond_des_mots_rares():
    print("\n[fusion] un mot courant ne doit attirer personne, à toute échelle")
    import fetch_feeds

    # LE DÉFAUT, mesuré le 06/10/2026 : « 15 % des titres » se desserre à
    # mesure que le fil grandit. À 3 000 titres, un mot présent dans 450
    # comptait encore comme rare, et produisait cent mille paires à
    # comparer — 18 s sur un passage qui en dure 34, pour deux fusions.
    #
    # Ce contrôle-ci est le SEUL qui exerce vraiment le plafond absolu : il
    # faut plus de 533 titres pour qu'il morde (en dessous, le relatif est
    # plus serré), et un corpus de cette taille se fabrique ici en trois
    # lignes plutôt que de peser 200 Ko dans le dépôt.
    N = 1000
    assert N * fetch_feeds.FUSION_RETRO_MOT_COMMUN > fetch_feeds.FUSION_RETRO_MOT_RARE_MAX

    courant = fetch_feeds.FUSION_RETRO_MOT_RARE_MAX + 20   # au-dessus du plafond
    rare = fetch_feeds.FUSION_RETRO_MOT_RARE_MAX - 20      # en dessous

    titres = ["remplissage unique%d quelconque%d" % (k, k) for k in range(N)]
    # Deux mots partagés par trop de titres : ensemble ils ne désignent rien.
    for k in range(courant):
        titres[k] += " aimantalpha aimantbeta"
    # Deux mots partagés par peu de titres : ensemble ils désignent un sujet.
    for k in range(courant, courant + rare):
        titres[k] += " subpoena microtransactions"

    paires = set(fetch_feeds._paires_candidates(titres))
    check((0, 1) not in paires,
          "deux titres qui ne partagent que des mots COURANTS ne sont pas "
          "comparés — c'est ce qui coûtait 18 s par passage")
    check((courant, courant + 1) in paires,
          "deux titres qui partagent des mots RARES le sont toujours")
    check(len(paires) < courant * courant / 2,
          "et la masse de paires inutiles a bien disparu (%d paires)" % len(paires))

    # LE RELATIF REPREND LA MAIN SUR UN PETIT CORPUS, et rien n'y change.
    #
    # Premier jet de ce contrôle : 60 titres partageant tous les mêmes deux
    # mots, en attendant qu'ils soient appariés. Faux — à 60 titres le seuil
    # relatif vaut 9, donc un mot présent 60 fois était DÉJÀ écarté, bien
    # avant qu'on parle de plafond absolu. Le contrôle vérifiait l'inverse
    # de ce qu'il annonçait.
    #
    # Ce qui se vérifie vraiment : sous 533 titres le plafond effectif est
    # le relatif, donc la frontière tombe là où elle tombait avant.
    PETIT = 60
    relatif = int(fetch_feeds.FUSION_RETRO_MOT_COMMUN * PETIT)      # 9
    petit = ["remplissage unique%d quelconque%d" % (k, k) for k in range(PETIT)]
    for k in range(relatif - 2):                 # sous le seuil : apparié
        petit[k] += " subpoena microtransactions"
    for k in range(relatif + 5, PETIT):          # au-dessus : écarté
        petit[k] += " aimantalpha aimantbeta"
    paires_petit = set(fetch_feeds._paires_candidates(petit))
    check((0, 1) in paires_petit,
          "sous 533 titres, deux mots partagés par moins de 15 % des titres "
          "apparient toujours — le plafond absolu ne mord pas")
    check((relatif + 5, relatif + 6) not in paires_petit,
          "et le seuil relatif écarte toujours ce qu'il écartait avant")


def test_fusions_du_corpus_fige():
    print("\n[fusion] les rapprochements connus tiennent, sur un corpus qui ne bouge pas")
    import fetch_feeds, json, copy

    # 700 articles réels, pris dans l'archive du 06/10/2026 : les 17 qui
    # participent aux huit fusions connues, plus du remplissage pour que les
    # fréquences de mots ressemblent à celles d'un vrai fil.
    #
    # CE QU'IL NE COUVRE PAS, et c'est important : à 700 articles les
    # fréquences sont cinq fois plus basses que sur l'archive entière, si
    # bien que même un plafond de 15 y conserve les huit fusions. Ce corpus
    # garde la LOGIQUE de rapprochement — la règle des sources, l'interdit
    # de chaînage, les séries, le minimum de mots — pas le réglage du
    # plafond. Celui-ci est tenu par test_plafond_des_mots_rares.
    corpus = json.load(open("corpus_fusion.json", encoding="utf-8"))
    check(len(corpus) == 700, "le corpus figé est bien là (%d articles)" % len(corpus))

    avant = copy.deepcopy(corpus)
    restants = fetch_feeds.fusionne_ressemblances_de_titre(avant)
    absorbes = {i["link"] for i in avant} - {i["link"] for i in restants}
    # NEUF, et pas huit depuis le 06/10/2026. Le corpus en rendait huit
    # tant que SIMILARITY_THRESHOLD valait 0,75 ; l'abaisser à 0,72 en
    # révèle un neuvième — le coffret à 400 $ chez IGN Nordic et chez
    # consequence.net, publiés le même jour. C'est le test qui a signalé
    # le changement, et c'est ce qu'on lui demande : le nombre est écrit en
    # dur pour qu'un réglage ne puisse pas bouger ces fusions en silence.
    check(len(absorbes) == 9,
          "les neuf rapprochements connus sont retrouvés (%d)" % len(absorbes))

    # Nommément, pour qu'un échec dise LEQUEL a disparu.
    attendus = {
        "la même annonce Rockstar en deux langues",
        "le même article IGN par deux requêtes Google News",
        "la déclaration Rockstar reprise par OpenCritic et Game Rant",
        "le prochain jeu de Rockstar, ScreenRant et GameRant",
    }
    titres = {i["title"] for i in avant if i["link"] in absorbes}
    check(any("Vice City Collection" in t for t in titres), "dont l'annonce Vice City")
    check(any("ScreenRant" in t for t in titres),
          "dont le rapprochement ScreenRant/GameRant — celui que le plafond "
          "le plus serré faisait disparaître")
    check(any("Lucia" in t for t in titres),
          "dont la reprise française d'un article anglais")
    check(any("IGN Nordic" in t for t in titres),
          "dont le coffret à 400 $ chez IGN Nordic et consequence.net — "
          "celui que le seuil de 0,75 laissait passer")

    # Idempotence : le gardien ne disparaît jamais du fil, donc le passage
    # suivant reprend exactement la même décision.
    check(fetch_feeds.fusionne_ressemblances_de_titre(list(restants)) is not None
          and len(fetch_feeds.fusionne_ressemblances_de_titre(list(restants))) == len(restants),
          "rejouée sur son propre résultat, la passe ne fusionne plus rien")


def test_plafond_des_annonces_officielles():
    print("\n[notifications] une rafale d'annonces ne fait pas une rafale de réveils")
    import feed_store, discord_notify

    # La boucle d'envoi n'avait pas de borne : un officiel, une notification.
    # Mesuré sur tout l'historique, le maximum est de 3 par heure et 4 par jour.
    # Depuis le 29/10/2026 Discord les range dans UNE section de cinq liens, et
    # les notifications push (dix détaillées plus une groupée) ont été retirées
    # le 03/11/2026 : seul reste le plafond des alertes de report.
    N = feed_store.NOTIFS_OFFICIELLES_MAX
    check(N >= 4, "le plafond est au-dessus du maximum jamais observé (4/jour)")

    officiels = [{"title": "Annonce %d" % k, "link": "https://rockstargames.com/%d" % k,
                  "source": "Rockstar Games", "official": True,
                  "date": "2026-11-19T0%d:00:00+00:00" % (k % 10)} for k in range(N + 4)]

    # --- Discord : une SECTION de cinq liens (« + N autres »), pas dix cartes ---
    messages = []
    vrai_envoi = discord_notify.send_discord_with_retry
    vrai_url = discord_notify.DISCORD_WEBHOOK_URL
    discord_notify.send_discord_with_retry = lambda charge, quoi="", repli=None: (messages.append(charge), True)[1]
    discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/hook"
    try:
        discord_notify.send_message(officiels, [], None, 0, feed_store.libelle_officiels(len(officiels)))
    finally:
        discord_notify.send_discord_with_retry = vrai_envoi
        discord_notify.DISCORD_WEBHOOK_URL = vrai_url

    check(len(messages) == 1 and len(messages[0]["embeds"]) == 1,
          "Discord : %d annonces tiennent dans UN message d'UNE carte" % len(officiels))
    carte = messages[0]["embeds"][0]
    check(carte["description"].count("](<") == discord_notify.LIGNES_PAR_SECTION == 5,
          "cinq liens au plus dans la section (%d)" % carte["description"].count("](<"))
    check("+ %d autres dans l'app" % (len(officiels) - 5) in carte["description"],
          "et le compte exact du reste (« + %d autres »)" % (len(officiels) - 5))
    check(carte["title"].endswith("· %d" % len(officiels)),
          "le titre de la carte donne le total, pas le nombre de lignes (« %s »)" % carte["title"])


def test_suffixe_domaine_coupe_sans_apprentissage():
    print("\n[fusion] le nom du média part même quand on ne l'a vu qu'une fois")
    import fetch_feeds
    from difflib import SequenceMatcher

    # LE CAS DES DÉPÊCHES D'AGENCE. Une dépêche reprise par des dizaines de
    # petits journaux locaux : chacun n'apparaît qu'une fois, donc aucun
    # n'atteint SUFFIXE_MEDIA_MINIMUM, donc son nom restait dans le titre
    # comparé. Mesuré le 06/10/2026 sur le fil réel, trois reprises du même
    # article rataient la fusion à 0,747 contre un seuil de 0,75.
    fetch_feeds.memorise_suffixes_medias([])        # rien d'appris, exprès

    a = "Could GTA VI bring back casinos? - suncommercial.com"
    b = "Could GTA VI bring back casinos? - newscentermaine.com"
    ca, cb = fetch_feeds.titre_comparable(a), fetch_feeds.titre_comparable(b)
    check(ca == cb == "could bring back casinos",
          "deux reprises de la même dépêche donnent le MÊME titre comparé "
          "(« %s » / « %s »)" % (ca, cb))
    check(SequenceMatcher(None, ca, cb).ratio() >= fetch_feeds.SIMILARITY_THRESHOLD,
          "donc elles franchissent le seuil, ce qu'elles ne faisaient pas")

    # Et ce qui N'EST PAS un domaine reste en place tant qu'on ne l'a pas appris.
    check(fetch_feeds.titre_comparable("GTA 6 cars - all 89 confirmed vehicles")
          == "cars all 89 confirmed vehicles",
          "un segment final qui est du CONTENU n'est pas coupé — sans ce "
          "garde-fou, « GTA 6 cars » perdrait tout son sujet")
    check(fetch_feeds.titre_comparable("GTA 6 : UN LARGE APERÇU - ON DÉCOUVRE CELA ENSEMBLE !")
          .endswith("on découvre cela ensemble"),
          "la série de RockstarMag garde sa fin : c'est elle qui distingue "
          "ses épisodes, et titres_dune_meme_serie en dépend")

    # Le garde-fou des suffixes protégés tient toujours.
    fetch_feeds.memorise_suffixes_medias(
        [{"title": "Un titre quelconque ici - Vice City"}] * 5)
    check("vice city" in fetch_feeds.titre_comparable("Les radios - Vice City"),
          "« Vice City » reste protégé : c'est la ville, pas un média")

    # Un faux domaine ne doit pas passer pour un domaine.
    fetch_feeds.memorise_suffixes_medias([])
    check(fetch_feeds.titre_comparable("Le prix monte - 80 euros et 5.99 de plus")
          != "le prix monte",
          "une fin qui contient un point sans être un domaine n'est pas coupée")


def test_pages_de_cotation_ecartees():
    print("\n[filtre] une bourse de crypto n'est pas une source d'actualité")
    import fetch_feeds

    liens = [
        "https://www.coinbase.com/price/rich-off-gta-6-solana-eitkygvu3gcyhkgf",
        "https://www.okx.com/fr-fr/price/rich-off-gta-6-rich",
        "https://www.binance.com/en/price/rich-off-gta-6",
    ]
    for lien in liens:
        check(fetch_feeds.page_de_cotation_crypto(lien),
              "écartée : %s" % lien.split("/")[2])
    for lien in ("https://www.ign.com/articles/gta-6-price-explained",
                 "https://www.gamespot.com/gta-6-collector-edition-400-price"):
        check(not fetch_feeds.page_de_cotation_crypto(lien),
              "gardé : %s" % lien.split("/")[2])

    # CE QUE LA MESURE A FAIT ABANDONNER. Premier réflexe : écarter les
    # titres contenant « price », « charts », « marketcap ». Sur le fil
    # réel, 43 titres les contiennent et 41 sont légitimes — le prix de
    # GTA 6 à 80 $, le coffret à 400 $, les audiences Netflix. Le filtre par
    # mots-clés aurait supprimé l'un des sujets les plus chauds du moment.
    # Le domaine, lui, ne se trompe pas.
    src = open("fetch_feeds.py", encoding="utf-8").read()
    bloc = src[src.index("BOURSES_CRYPTO = "):src.index("def page_rockstar_hors_langue")]
    for mot in ("price", "charts", "marketcap", "cours"):
        check(('"%s"' % mot) not in bloc,
              "le filtre ne juge pas sur le mot « %s »" % mot.strip())

    # La passe rétroactive retire les quatre déjà entrés, et les « autres
    # sources » qui pointeraient là aussi.
    items = [
        {"link": "https://www.ign.com/a", "title": "Vrai article",
         "extraSources": [{"source": "OKX", "link": "https://www.okx.com/price/x"},
                          {"source": "VGC", "link": "https://www.vgc.net/b"}]},
        {"link": "https://www.coinbase.com/price/rich-off-gta-6", "title": "Cotation"},
    ]
    restants = fetch_feeds.retire_pages_hors_langue(items)
    check(len(restants) == 1 and restants[0]["link"] == "https://www.ign.com/a",
          "la page de cotation est retirée du fil")
    check([x["source"] for x in restants[0]["extraSources"]] == ["VGC"],
          "et elle ne reste pas non plus comme « autre source »")
    check(fetch_feeds.retire_pages_hors_langue(restants) == restants,
          "rejouée, la passe ne retire plus rien")


def test_historique_entrees():
    print("\n[sources] repérer une source qui se dégrade sans mourir")
    import fetch_feeds

    # Une réponse 304 ne dit rien du volume du flux : l'empiler comme un
    # zéro ferait chuter la référence de toutes les sources bien élevées.
    s = fetch_feeds.maj_historique_entrees(
        {"b": {"raw_count": 0, "not_modified": True}}, {"b": "30,30,30"})
    check(s["b"] == "30,30,30", "une réponse 304 n'ajoute pas de faux zéro")

    s = fetch_feeds.maj_historique_entrees(
        {"a": {"raw_count": 19, "not_modified": False}}, {"a": "20,20,18"})
    check(s["a"] == "20,20,18,19", "un passage normal est empilé")

    long = ",".join(["30"] * 30)
    s = fetch_feeds.maj_historique_entrees(
        {"a": {"raw_count": 30, "not_modified": False}}, {"a": long})
    check(len(fetch_feeds._serie(s["a"])) == fetch_feeds.HISTORIQUE_PASSAGES,
          f"la série est plafonnée à {fetch_feeds.HISTORIQUE_PASSAGES} passages")

    def baisse(serie):
        return "x" in fetch_feeds.sources_en_baisse({"x": serie})

    # Le cas qu'on cherche : la source répond toujours, mais amputée.
    check(baisse("30,28,31,29,30,32,30,2,1,2"),
          "un effondrement de 30 à 2 est signalé")
    # Et tout ce qui ne doit PAS déclencher, sous peine de crier au loup.
    check(not baisse("30,28,31,29,30,32,30,30,30,2"),
          "un creux d'un seul passage ne suffit pas")
    check(not baisse("3,2,4,1,3,2,0,0,0"),
          "une petite source qui varie n'est pas signalée")
    check(not baisse("30,28,31,29,30,32,30,29,31,30"),
          "un régime stable ne déclenche rien")
    check(not baisse("30,30"),
          "une série trop courte ne conclut pas")


def test_diagnostic_redirection():
    print("\n[sources] une redirection dit vers OÙ le flux a déménagé")
    import fetch_feeds

    # Le cas réel du 30/08/2026 : IGN répondait 302 et Kotaku 301, avec
    # « 0 entrée » pour tout diagnostic. On savait que ça avait bougé, pas
    # vers où — il a fallu un passage de plus pour l'apprendre.
    class FauxParse:
        bozo = False
        entries = []
        version = ""
        status = 301
        href = "https://exemple.com/nouveau-flux"

    info = {"http_status": 301, "redirect": FauxParse.href, "not_a_feed": True,
            "raw_count": 0, "not_modified": False}
    feeds_avant = fetch_feeds.FEEDS
    fetch_feeds.FEEDS = [{"id": "x", "name": "X", "url": "", "official": False}]
    try:
        sante = fetch_feeds.build_sources_health([], {"x": info}, {})[0]
    finally:
        fetch_feeds.FEEDS = feeds_avant

    check(sante["status"] == "cassee", "une redirection vers une page donne « cassee »")
    check(sante["http_status"] == 301, "le code de redirection est conservé")
    check(sante["redirect"] == FauxParse.href,
          "et surtout l'adresse d'arrivée, qui est la correction à appliquer")

    # Une redirection vers un vrai flux ne doit RIEN signaler : beaucoup de
    # sites redirigent http vers https ou ajoutent une barre oblique.
    sain = {"http_status": 301, "redirect": FauxParse.href, "raw_count": 20,
            "not_modified": False}
    fetch_feeds.FEEDS = [{"id": "x", "name": "X", "url": "", "official": False}]
    try:
        s2 = fetch_feeds.build_sources_health([], {"x": sain}, {})[0]
    finally:
        fetch_feeds.FEEDS = feeds_avant
    check(s2["status"] != "cassee",
          "une redirection qui aboutit sur un vrai flux n'est pas une panne")


def test_validation_avant_ecriture():
    print("\n[écriture] un flux abîmé n'est jamais publié")
    import feed_store

    bon = {"items": [{"link": "https://a/1", "title": "un"},
                     {"link": "https://a/2", "title": "deux"}]}
    check(feed_store.valide_avant_ecriture(bon) == 2, "un flux sain passe")

    def refuse(data, precedent=None):
        try:
            feed_store.valide_avant_ecriture(data, precedent)
            return False
        except feed_store.FeedInvalide:
            return True

    check(refuse({"items": [{"title": "sans lien"}]}), "un article sans lien est refusé")
    check(refuse({"items": [{"link": "https://a/1"}]}), "un article sans titre est refusé")
    check(refuse({"items": [{"link": "https://a/1", "title": "x"},
                            {"link": "https://a/1", "title": "y"}]}),
          "deux fois le même lien est refusé")
    check(refuse({"items": "pas une liste"}), "un « items » qui n'est pas une liste est refusé")

    # Une purge rétroactive retire légitimement quelques articles ; en perdre
    # un dixième d'un coup est un bug, pas un nettoyage.
    gros = {"items": [{"link": f"https://a/{i}", "title": str(i)} for i in range(1000)]}
    presque = {"items": gros["items"][:980]}
    maigre = {"items": gros["items"][:800]}
    check(not refuse(presque, gros), "perdre 2 % des articles reste toléré")
    check(refuse(maigre, gros), "en perdre 20 % arrête la publication")



def test_filtre_officiel_du_mode_de_secours():
    """4.1 de l'audit : le mode de secours sait étendre les mots-clés.

    Le garde-fou de synchronisation compare les DONNÉES des deux côtés,
    source par source. Il ne voit pas le MÉCANISME : si la fonction de
    filtre reprenait sa propre liste en dur, le supplément déclaré par la
    source resterait là sans que rien ne l'applique, et les deux contrôles
    resteraient verts. C'est ce contrôle-là qui l'interdit.
    """
    print("\n[app] le filtre officiel du mode de secours sait étendre ses mots-clés")
    html = open("docs/index.html", encoding="utf-8").read()
    fn = html[html.index("function filterFeedItems("):]
    fn = fn[:fn.index("\n}")]

    check("motsClesOfficiels(" in fn,
          "le filtre passe par la fonction qui assemble les mots-clés")
    check("gta vi" not in fn.lower(),
          "et ne recopie pas sa propre liste de mots-clés chez lui")

    aide = html[html.index("function motsClesOfficiels("):]
    aide = aide[:aide.index("\n}")]
    check("officialKeywordsExtra" in aide,
          "la source peut déclarer un supplément de mots-clés")
    check("concat" in aide,
          "qui s'AJOUTE à la liste de base au lieu de la remplacer")

    # La liste de référence doit rester le PREMIER « const officialKeywords »
    # du fichier : check_sources_sync.py la retrouve par cette chaîne et
    # attend un tableau juste derrière. Une variable locale du même nom,
    # déclarée plus haut, lui ferait lire autre chose — et le garde-fou qui
    # empêche la divergence tomberait sans bruit, en premier.
    debut = html.index("const officialKeywords =")
    suite = html[debut:debut + 120]
    check(suite.split("=", 1)[1].lstrip().startswith("["),
          "la première déclaration lue par le contrôle de synchronisation "
          "est bien la liste, pas un appel de fonction")


def couleurs_en_dur(css, decalage=0):
    """Couleurs écrites dans une déclaration CSS hors définition de jeton.

    On lit les déclarations (« propriété: valeur ») des blocs les plus profonds, pas le texte brut : un sélecteur comme
    « #feed » n'est pas une couleur. Exceptions, avec leur raison :
      - `--…` : une définition de jeton, l'endroit où une couleur doit vivre ;
      - `initial-value` de `@property` : CSS l'exige littérale, une var() y est refusée ;
      - `-webkit-mask` / `mask` : le #000 n'y est qu'une opacité, jamais affiché.
    """
    sans = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), css, flags=re.S)
    trouvees = []
    for bloc in re.finditer(r"\{([^{}]*)\}", sans):
        debut = bloc.start(1)
        for decl in re.finditer(r"([\w-]+)\s*:([^;]*)", bloc.group(1)):
            prop = decl.group(1)
            if prop.startswith("--") or prop in ("initial-value", "-webkit-mask", "mask"):
                continue
            for c in re.finditer(r"(?<![&\w])#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?)\(", decl.group(2)):
                ligne = decalage + sans.count("\n", 0, debut + decl.start(2) + c.start()) + 1
                trouvees.append("docs/index.html:%d %s %s" % (ligne, prop, c.group(0)))
    return trouvees


def test_aucune_couleur_en_dur_dans_la_page():
    """Règle commune « Design » (21/11/2026) : couleurs par jetons, jamais en dur.

    À l'audit du 24/11/2026, une cinquantaine de couleurs étaient écrites dans les règles elles-mêmes (étiquettes de
    catégorie, badge officiel, ombres, pulsation du compte à rebours, jauges, écran final). Elles vivent maintenant en
    jetons, mêmes valeurs ; ce contrôle refuse d'en réécrire une hors jeton.
    """
    print("\n[app] aucune couleur écrite en dur dans le CSS de la page")
    html = open("docs/index.html", encoding="utf-8").read()
    d, f = html.index("<style"), html.index("</style>")
    trouvees = couleurs_en_dur(html[d:f], html[:d].count("\n"))
    check(trouvees == [], "aucune couleur hors jeton (%d trouvée(s) : %s)" % (len(trouvees), ", ".join(trouvees[:6])))
    # Le contrôle du contrôle : une expression cassée donnerait du vert partout.
    check(len(couleurs_en_dur(".a{color:#fff; box-shadow:0 0 2px rgba(0,0,0,.5);}")) == 2,
          "le détecteur voit une couleur hexadécimale et un rgba()")
    check(couleurs_en_dur(":root{--x:#fff;} #feed .a:hover{color:var(--x);} @property --y{initial-value:#000;}") == [],
          "il ignore les jetons, un sélecteur #feed et la valeur initiale d'un @property")


def test_les_messages_derreur_disent_quoi_faire():
    """Règle commune « Design » : un message d'erreur dit ce qui s'est passé ET comment corriger (revue du 24/11/2026).

    Les raisons d'un import refusé, les deux toasts « le stockage a refusé l'écriture » et l'échec d'enregistrement du jeton
    constataient sans dire quoi faire. Forme retenue : « constat : action ». Le contrôle vérifie la forme, pas le sens.
    """
    print("\n[app] les messages d'erreur à l'écran disent quoi faire")
    html = open("docs/index.html", encoding="utf-8").read()
    lecture = html[html.index("function valideSauvegarde("):]
    lecture = lecture[:lecture.index("\n}")]
    raisons = re.findall(r'raison: "([^"]+)"', lecture)
    check(len(raisons) >= 7, "les raisons d'un import refusé sont trouvées (%d)" % len(raisons))
    sans = [r for r in raisons if not re.search(r"\S : \S", r)]
    check(sans == [], "chaque raison d'un import refusé dit quoi faire (sans action : %s)" % sans)
    toasts = re.findall(r'montreToast\("([^"]*refusé l\'écriture[^"]*)"\)', html)
    jeton = re.findall(r'setTokenStatus\("([^"]*stockage[^"]*)", "warn"\)', html)
    # 25/11/2026 : les deux toasts n'en font plus qu'un, dans sauveReglages(), seule écriture des réglages.
    check(len(toasts) == 1 and len(jeton) == 1, "le toast de stockage et le message du jeton sont trouvés")
    check(html.count('storageSet("settings-v1"') == 1 and "function sauveReglages(){\n  if(storageSet(\"settings-v1\"" in html,
          "les réglages ne s'écrivent que par sauveReglages(), qui teste le retour de storageSet (il ne lève jamais d'erreur)")
    check(all(re.search(r"\S : \S.*(libère|réessaie)", m) for m in toasts + jeton),
          "un enregistrement refusé par le stockage dit quoi faire (%s)" % (toasts + jeton))


def test_ligne_etat_sans_double_compte():
    print("\n[app] la ligne d'état ne compte pas deux fois la même source")
    html = open("docs/index.html", encoding="utf-8").read()
    fn = html[html.index("function majLigneRun("):]
    fn = fn[:fn.index("\n}")]

    # La garantie : « muettes » et « cassées » ne peuvent pas se recouvrir.
    # Elle tenait par soustraction d'ensembles, elle tient désormais par
    # construction — les deux comptes viennent de sources_health, où une
    # source porte exactement un statut. Le symptôme qu'on empêche reste le
    # même : « 3 sources muettes · 3 cassées » pour trois sources en tout.
    check('filter(s => s.status === "cassee")' in fn,
          "les cassées se comptent depuis sources_health")
    check('filter(s => s.status === "muette")' in fn,
          "les muettes aussi — donc les deux ensembles sont disjoints")

    # Et surtout PAS depuis sources_silence : ce dictionnaire ne liste plus
    # les sources muettes mais les chronomètres de panne en cours. Une
    # source qui vient de répondre y reste tant que sa reprise n'est pas
    # confirmée sur deux passages ; la compter ici l'afficherait muette
    # alors qu'elle rapporte.
    # L'accès à la propriété, pas le mot : les commentaires ci-dessus
    # expliquent justement pourquoi on ne s'en sert plus, et les chercher
    # littéralement ferait échouer le test sur sa propre documentation.
    check("data.sources_silence" not in fn,
          "la ligne d'état ne lit plus sources_silence, qui a changé de sens")

    # Le bilan des sources tient maintenant dans un compteur « 46/50 », et il
    # se calcule par SOUSTRACTION des deux mêmes ensembles disjoints. Une
    # source ne peut donc être comptée en échec qu'une fois, quel que soit
    # son statut.
    check("sante.length - muettes - cassees.length" in fn,
          "le compteur retire muettes et cassées, une source ne compte qu'une fois")

    # Et une source « tarie » n'est pas un échec : elle répond parfaitement,
    # elle n'a simplement rien publié depuis longtemps. Rockstar publie par
    # à-coups ; la compter en panne afficherait « 46/50 » en permanence pour
    # un état parfaitement sain. Le compteur ne doit donc jamais la voir.
    check('"tarie"' not in fn,
          "les sources taries ne sont pas comptées en échec")

    # La ligne se place sous les deux boutons : au-dessus, elle séparait le
    # nombre d'articles des actions qui le modifient.
    carte = html[html.index('<header class="console">'):]
    carte = carte[:carte.index("</header>")]
    check(carte.index('id="runLine"') > carte.index('class="tuile-compteur"'),
          "la ligne d'état est placée après le bloc des boutons")


def _luminance(hexa):
    """Luminance relative WCAG d'une couleur #rrggbb."""
    c = hexa.lstrip("#")
    if len(c) == 3:
        c = "".join(x * 2 for x in c)
    def canal(v):
        v = int(v, 16) / 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * canal(c[0:2]) + 0.7152 * canal(c[2:4]) + 0.0722 * canal(c[4:6])


def _contraste(a, b):
    la, lb = _luminance(a), _luminance(b)
    haut, bas = max(la, lb), min(la, lb)
    return (haut + 0.05) / (bas + 0.05)


def test_ergonomie_tactile():
    print("\n[app] les cibles tactiles et la saisie tiennent les règles mobiles")
    import re
    html = resoudre_polices(open("docs/index.html", encoding="utf-8").read())

    # 16 px minimum sur un champ de saisie. En dessous, Safari sur iOS zoome
    # la page tout seul à l'entrée du doigt dans le champ, et l'utilisateur
    # doit dézoomer à la main après chaque recherche.
    bloc = re.search(r"\.search-row input\s*\{([^}]*)\}", html).group(1)
    taille = int(re.search(r"font-size:\s*(\d+)px", bloc).group(1))
    check(taille >= 16,
          "le champ de recherche est à %d px (16 minimum, sinon zoom iOS)" % taille)

    # La « separation rule » : 8 px entre deux cibles tactiles voisines. Sans
    # elle, quatre boutons de 30 px de haut collés à 4 px se prennent à deux
    # sous le pouce.
    for regle, minimum in ((r"\.card-actions\{([^}]*)\}", 8),
                           (r"\.feed\.dense \.card-actions\{([^}]*)\}", 6)):
        bloc = re.search(regle, html).group(1)
        ecart = int(re.search(r"gap:\s*(\d+)px", bloc).group(1))
        check(ecart >= minimum,
              "écart entre cibles : %d px (minimum %d)" % (ecart, minimum))

    # Les zones de clic étendues par pseudo-élément. Le bouton reste petit à
    # l'œil — c'est la surface réactive qui grandit, sans déplacer le texte.
    #
    # La cible visée est 44 px : le minimum d'Apple HIG et de WCAG 2.5.5,
    # atteignable ici sans voler les clics du voisin. Material 3 demande 48,
    # que l'app ne suit délibérément pas — sa densité est un choix, et
    # aligner ses 132 éléments interactifs sur 48 px la détruirait.
    # Le seuil était écrit « >= 43 » alors que le message annonçait « 44 visé » :
    # .card-extra a valait exactement 43 et passait donc en se faisant passer
    # pour conforme. Chaque élément porte maintenant son vrai minimum, et le
    # calcul lit les QUATRE côtés de l'inset au lieu de supposer qu'il est
    # symétrique — c'est cette supposition qui masquait le défaut.
    def _inset(selecteur):
        """Les quatre débordements d'un ::after, en pixels et comptés vers
        l'extérieur : inset:-8px 0 0 donne haut=8, droite=0, bas=0, gauche=0.

        Écrit à la main plutôt qu'avec une expression unique parce que la
        première version cherchait « -?(\\d+)px » et perdait donc tous les
        zéros sans unité : sur « -8px 0 0 » elle ne voyait qu'une valeur,
        la recopiait sur les quatre côtés et annonçait 33 px de zone au lieu
        de 25, et 8 px de descente au lieu de 0. Un analyseur faux est pire
        qu'une valeur écrite en dur : il donne des chiffres crédibles.
        """
        m = re.search(re.escape(selecteur) + r"::after\{[^}]*inset:([^;}]*)", html)
        if not m:
            return None
        n = []
        for mot in m.group(1).split():
            t = re.fullmatch(r"(-?\d+)(?:px)?", mot)
            if t is None:
                return None          # unité inattendue : on refuse de deviner
            n.append(int(t.group(1)))
        if len(n) == 1: n = n * 4
        elif len(n) == 2: n = [n[0], n[1], n[0], n[1]]
        elif len(n) == 3: n = [n[0], n[1], n[2], n[1]]
        elif len(n) != 4: return None
        return {"haut": -n[0], "droite": -n[1], "bas": -n[2], "gauche": -n[3]}

    # L'analyseur lui-même est vérifié, sinon il peut mentir en silence.
    for texte, attendu in (("-7px -3px", (7, 3, 7, 3)),
                           ("-8px 0 0", (8, 0, 0, 0)),
                           ("-10px -2px", (10, 2, 10, 2)),
                           ("-13px 0", (13, 0, 13, 0))):
        html_essai, vrai_html = html, html
        html = ".essai::after{content:\"\"; inset:%s;}" % texte
        r = _inset(".essai")
        html = vrai_html
        check(r is not None and (r["haut"], r["droite"], r["bas"], r["gauche"]) == attendu,
              "inset:%s se lit haut=%d droite=%d bas=%d gauche=%d"
              % ((texte,) + attendu))

    for selecteur, hauteurVisuelle, minimum, norme in (
            (".card-mark", 30, 44, "WCAG 2.5.5"),
            (".card-extra a", 17, 24, "WCAG 2.5.8")):
        ins = _inset(selecteur)
        check(ins is not None,
              "%s étend sa zone de clic par un pseudo-élément" % selecteur)
        if ins:
            atteinte = hauteurVisuelle + ins["haut"] + ins["bas"]
            check(atteinte >= minimum,
                  "%s : zone de %d px de haut (%d minimum, %s)"
                  % (selecteur, atteinte, minimum, norme))

    # L'invariant qui manquait, et le seul qui aurait attrapé le défaut : deux
    # éléments de types DIFFÉRENTS qui se font face verticalement. Le lien
    # « + autre source » descendait de 13 px, la coche sous lui remonte de 7,
    # et il n'y a que 8 px entre les deux : un appui dans la bande commune
    # partait sur le mauvais élément. Les tests d'avant ne comparaient que
    # des voisins de même type, d'où l'angle mort.
    ecart = int(re.search(r"\.card-actions\{[^}]*margin-top:\s*(\d+)px", html,
                          re.S).group(1))
    bas_lien = _inset(".card-extra a")["bas"]
    haut_coche = _inset(".card-mark")["haut"]
    check(bas_lien + haut_coche < ecart,
          "le lien « autre source » descend de %d px, la coche remonte de %d, "
          "et il y a %d px entre eux — pas de recouvrement"
          % (bas_lien, haut_coche, ecart))

    # L'invariant qui a coûté une correction en trois temps. À 320 px sur une
    # carte À VIGNETTE, quatre boutons tombent à 39 px de large : la hauteur
    # est bonne, pas la largeur. J'ai d'abord autorisé l'enroulement — la
    # première version fabriquait 27 zones de clic superposées, la seconde
    # était simplement laide (le drapeau seul sur une deuxième rangée étirée,
    # sur 8 cartes sur 30, et seulement à 320 px : dès 340 px l'enroulement
    # ne se déclenche jamais). La rangée reste donc sur une ligne et c'est le
    # ::after qui déborde latéralement, sans rien changer au dessin.
    # Contrainte : deux boutons voisins sont séparés de l'écart de la rangée,
    # et chacun déborde de N — il faut écart > 2N, sinon les zones se
    # recouvrent et un appui dans la bande commune part sur le mauvais
    # bouton. C'est la même inégalité que pour les boutons d'entête.
    bloc = re.search(r"\.card-actions\{([^}]*)\}", html, re.S).group(1)
    check("flex-wrap:nowrap" in bloc,
          "la rangée de commandes d'une carte tient sur une seule ligne")
    lateral = re.search(r"\.card-mark::after\{[^}]*inset:-\d+px\s+-(\d+)px", html)
    check(lateral is not None,
          "et la zone de clic de la coche déborde AUSSI latéralement")
    if lateral:
        marge = int(lateral.group(1))
        # 39 px est la largeur mesurée dans le cas le plus serré : carte à
        # vignette, quatre boutons, 320 px de large.
        check(39 + 2 * marge >= 44,
              "cas le plus serré : 39 + 2×%d = %d px de zone (44 visé)"
              % (marge, 39 + 2 * marge))
        ecart = int(re.search(r"gap:\s*(\d+)px", bloc).group(1))
        check(ecart > 2 * marge,
              "écart de %d px entre deux coches pour %d px d'extension de "
              "chaque côté — les zones ne se recouvrent pas" % (ecart, marge))

    # La vignette est un BANDEAU pleine largeur au-dessus du texte, en mode
    # normal. Les carrés posés à côté du titre ont été essayés d'abord et
    # plafonnaient à 68 px à 320 px, trop petit pour qu'on distingue l'image ;
    # un carré à la hauteur de la carte, lui, ne converge pas — la hauteur
    # dépend de la largeur de la colonne, qui dépend de la vignette.
    haut = re.search(r"\n  \.card-top\{([^}]*)\}", html).group(1)
    check("flex-direction:column" in haut,
          "en mode normal la carte s'empile : la vignette passe au-dessus du texte")
    base = re.search(r"\n  \.card-thumb\{([^}]*)\}", html, re.S).group(1)
    # 21:9 depuis le 14/11/2026 (piste C2 choisie par Antoni, en connaissance du rognage) : 16/9 avant, « rien n'est rogné ».
    # À 390 px la carte avec photo passe de 380 / 399 px à 333 / 351 ; la photo est rognée en haut et en bas.
    check("aspect-ratio:21/9" in base.replace(" ", ""),
          "le bandeau est en 21:9 (choix d'Antoni du 14/11/2026 : 47 px de moins par carte, photo rognée en haut et en bas)")

    # Le débordement du bandeau doit valoir EXACTEMENT le rembourrage de la
    # carte, sinon il s'arrête avant le bord ou dépasse. Les deux valeurs
    # vivent dans deux règles différentes : rien ne les relie, sauf ce test.
    rembourrage = re.search(r"\n  \.card\{[^}]*padding:\s*(\d+)px\s+(\d+)px", html, re.S)
    marge = re.search(r"margin:\s*-(\d+)px\s+-(\d+)px\s+0", base)
    check(rembourrage is not None and marge is not None,
          "le bandeau déborde le rembourrage de la carte par des marges négatives")
    if rembourrage and marge:
        check((marge.group(1), marge.group(2)) == (rembourrage.group(1), rembourrage.group(2)),
              "le débordement (-%s/-%s) vaut le rembourrage de la carte (%s/%s) — "
              "le bandeau va bien d'un bord à l'autre"
              % (marge.group(1), marge.group(2),
                 rembourrage.group(1), rembourrage.group(2)))

    # Le compact garde la vignette à côté du texte : c'est la raison d'être du
    # mode. Il doit défaire CHACUNE des propriétés du bandeau — en oublier une
    # suffit, et un aspect-ratio resté en 16:9 sur un carré de 80 px redonne
    # une bande.
    hautD = re.search(r"\.feed\.dense \.card-top\{([^}]*)\}", html).group(1)
    check("flex-direction:row" in hautD,
          "le mode compact remet la vignette à CÔTÉ du texte")
    dense = re.search(r"\.feed\.dense \.card-thumb\{([^}]*)\}", html, re.S).group(1)
    for propriete, attendu, pourquoi in (
            ("aspect-ratio", "auto", "sinon le carré de 80 px redevient une bande 16:9"),
            ("margin", "0", "sinon la vignette déborde encore la carte"),
            ("align-self", "auto", "sinon elle s'étire sur la hauteur"),
            ("border-radius", "var(--r-sm)", "sinon elle garde les angles vifs du bandeau")):
        trouve = re.search(propriete + r":\s*([^;}]+)", dense)
        check(trouve is not None and trouve.group(1).strip() == attendu,
              "le compact remet %s à %s — %s" % (propriete, attendu, pourquoi))

    cote = re.search(r"width:\s*(\d+)px", dense)
    hauteur = re.search(r"height:\s*(\d+)px", dense)
    check(cote is not None and hauteur is not None and cote.group(1) == hauteur.group(1),
          "vignette compacte carrée : %s×%s"
          % (cote.group(1) if cote else "?", hauteur.group(1) if hauteur else "?"))
    if cote:
        # Mesuré à 320 px : 80 px laisse les boutons à 40 (44 avec les 2 px
        # d'extension latérale), 88 en fait tomber 80 sous le seuil.
        check(int(cote.group(1)) <= 80,
              "vignette compacte de %s px (80 maximum à 320 px)" % cote.group(1))

    bloc = re.search(r"\.history-line button\{([^}]*)\}", html).group(1)
    mh = re.search(r"min-height:\s*(\d+)px", bloc)
    check(mh is not None and int(mh.group(1)) >= 44,
          "« Tout charger » fait au moins 44 px de haut")

    # Les commandes de l'application elle-même, pas seulement celles des
    # cartes. La passe précédente n'avait traité que l'intérieur des cartes :
    # « Actualiser », l'action principale, mesurait encore 34 px de haut, et
    # « Charger N de plus » 27, le plus petit élément de toute l'interface.
    for regle, nom in ((r"\n  \.tab\{\n([^}]*)\}", "les onglets"),
                       (r"\.barre-bas button\{([^}]*)\}", "les boutons de la barre du bas"),
                       (r"\.icon-btn-grand\{([^}]*)\}", "le bouton ↻ d'actualisation"),
                       (r"\.filters-trigger\{([^}]*)\}", "le bouton « Filtres »"),
                       (r"\.search-row input\{([^}]*)\}", "le champ de recherche"),
                       (r"button\.small\{([^}]*)\}", "« Charger N de plus »"),
                       (r"\.info-btn\{([^}]*)\}", "le bouton d'information")):
        bloc = re.search(regle, html).group(1)
        mh = re.search(r"min-height:\s*(\d+)px", bloc)
        check(mh is not None and int(mh.group(1)) >= 44,
              "%s fait au moins 44 px de haut" % nom)

    # Les quatre boutons d'entête gardent 34 px à l'œil et gagnent leurs
    # 44 px en ::after : les agrandir vraiment poussait la rangée à 194 px,
    # soit plus que les 172 px disponibles à côté du logo sur un écran de
    # 320 px. L'écart doit valoir au moins le double de l'extension, sinon
    # les zones de deux icônes voisines se chevauchent et un appui entre les
    # deux part sur la mauvaise.
    inset = re.search(r"\.icon-btn::after\s*\{[^}]*inset:\s*-(\d+)px", html)
    check(inset is not None, ".icon-btn étend sa zone de clic par un pseudo-élément")
    bloc = re.search(r"\.icon-btn\{([^}]*)\}", html).group(1)
    cote = int(re.search(r"width:\s*(\d+)px", bloc).group(1))
    check("position:relative" in bloc,
          ".icon-btn ancre son pseudo-élément (position:relative)")
    if inset:
        marge = int(inset.group(1))
        check(cote + 2 * marge >= 44,
              "boutons d'entête : zone de %d px de côté (44 visé)" % (cote + 2 * marge))

    # Entête refait le 07/11/2026 : plus de rangée de trois icônes, donc plus
    # d'écart à tenir entre elles. Restent un bouton ↻ de 44 px et une icône ▶
    # de 40 px étendue à 44 par son ::after.
    bloc = re.search(r"\.relance\{([^}]*)\}", html).group(1)
    ext = re.search(r"\.relance::after\{[^}]*inset:\s*-(\d+)px", html)
    check(ext is not None and 40 + 2 * int(ext.group(1)) >= 44,
          "l'icône « Relancer le robot » atteint 44 px de zone de clic")
    bloc = re.search(r"\.header-haut\{([^}]*)\}", html).group(1)
    check("flex-wrap:wrap" in bloc,
          "l'entête passe à la ligne au lieu de déborder sur écran étroit")
    bloc = re.search(r"\.barre-bas\{([^}]*)\}", html).group(1)
    check("position:fixed" in bloc and "env(safe-area-inset-bottom" in bloc,
          "la barre du bas est fixe et respecte la zone sûre des téléphones")

    # Anti-patterns qui se lisent dans le balisage.
    viewport = re.search(r'<meta name="viewport"[^>]*>', html).group(0)
    check("user-scalable=no" not in viewport and "maximum-scale" not in viewport,
          "le zoom pincé reste autorisé (WCAG 1.4.4)")
    check("loadMoreBtn" in html,
          "la pagination est un bouton explicite, pas un défilement infini")

    # Plus rien sous 10 px : le plus petit rôle typographique défini par
    # Material 3 est 11sp, en dessous il n'y a plus de barème du tout.
    petits = re.findall(r"font-size:\s*([0-9]+)px", html)
    trop = sorted({int(x) for x in petits if int(x) < 10})
    check(not trop, "aucun texte sous 10 px" + (" (trouvé : %s)" % trop if trop else ""))


def test_structure_et_annonces():
    print("\n[app] la page a un plan de titres et annonce ce qu'elle fait")
    import re
    html = open("docs/index.html", encoding="utf-8").read()
    # Les commentaires sont retirés AVANT de compter : celui qui explique le
    # repère <main> cite « <h2> » et « <h3> » en toutes lettres, et sans ce
    # nettoyage le comptage des paires les prenait pour du balisage. Un test
    # de structure doit lire la structure, pas la prose qui la commente.
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)

    # Un plan de titres, pour pouvoir naviguer autrement qu'en défilant. La
    # page n'avait AUCUN h1 : la marque, les jours et les titres d'articles
    # étaient tous des <div>, et les deux seuls <h3> du fichier étaient
    # enfermés dans des boîtes de dialogue.
    check('<h1 class="brand">' in html,
          "la marque est le titre de niveau 1 de la page")
    check('<h2 class="day-label">' in html,
          "chaque jour est un titre de niveau 2")
    check('<h3 class="card-title">' in html,
          "chaque article est un titre de niveau 3")
    check(html.count("<h1") == 1,
          "un seul h1 dans toute la page (%d trouvé(s))" % html.count("<h1"))

    # Les balises ouvrantes et fermantes vont par paires : une <h3 class=…>
    # laissée fermée par </div> passerait inaperçue à l'œil et casserait le
    # plan pour un lecteur d'écran.
    for niveau in ("h1", "h2", "h3"):
        ouvre = len(re.findall(r"<%s[ >]" % niveau, html))
        ferme = html.count("</%s>" % niveau)
        check(ouvre == ferme,
              "%s : %d ouvertures pour %d fermetures" % (niveau, ouvre, ferme))

    # Le repère de contenu principal, cible du « sauter au contenu ».
    # « <main id="contenu" tabindex="-1"> » depuis le 03/12/2026 (cible du lien d'évitement) : on cherche l'ouverture avec ou sans attributs.
    ouvertures_main = list(re.finditer(r"<main[ >]", html))
    check(len(ouvertures_main) == 1 and html.count("</main>") == 1,
          "un repère <main> encadre le contenu")
    # Il doit contenir le fil, sinon il ne sert à rien.
    corps = html[ouvertures_main[0].start():html.index("</main>")]
    check('<div class="feed" id="feed">' in corps,
          "et le fil d'articles est bien dedans")
    check('<div class="search-row">' in corps,
          "avec la recherche et les filtres qui le pilotent")

    # La région live. Sans elle, quatre lignes d'état se réécrivaient après
    # chaque actualisation sans que rien ne soit annoncé : visuellement la
    # réponse arrive en 83 ms, à l'oreille elle n'arrivait jamais.
    region = re.search(r'<div id="annonce"[^>]*>', html)
    check(region is not None, "une région live existe")
    if region:
        balise = region.group(0)
        check('role="status"' in balise, "elle porte role=\"status\"")
        check('aria-live="polite"' in balise, "et aria-live=\"polite\"")
        check('class="sr-only"' in balise, "et la classe qui la sort de l'écran")

    # sr-only doit masquer SANS retirer de l'arbre d'accessibilité :
    # display:none et visibility:hidden rendraient la région muette.
    bloc = re.search(r"\.sr-only\{([^}]*)\}", html, re.S).group(1)
    check("display:none" not in bloc and "visibility:hidden" not in bloc,
          "sr-only masque sans retirer de l'arbre d'accessibilité")
    check("position:absolute" in bloc and "1px" in bloc,
          "sr-only sort bien l'élément du flux")

    # Et elle doit être alimentée aux DEUX fins de parcours : le mode backend
    # et le mode direct. N'en brancher qu'une laisserait l'autre silencieuse.
    check(html.count("annonceRafraichissement();") == 2,
          "l'annonce est déclenchée par les deux modes, backend et direct "
          "(%d point(s) d'appel)" % html.count("annonceRafraichissement();"))
    check("function annonceRafraichissement()" in html,
          "et la fonction qui la compose existe")


def test_derniers_reports_tactiles_et_courbes():
    print("\n[app] les trois points laissés de côté sont réglés")
    import re
    html = resoudre_polices(open("docs/index.html", encoding="utf-8").read())

    # 1. Le lien de titre d'article. Il était en TEXTE EN LIGNE — 36 px sur
    # deux lignes, ~18 sur une — et c'était le cas excepté par WCAG 2.5.5
    # et 2.5.8. L'exception vaut pour un lien AU MILIEU d'une phrase, dont on
    # ne peut pas grossir la zone sans casser l'interligne du texte autour.
    # Le titre est seul sur ses lignes : elle ne s'applique pas vraiment.
    bloc = re.search(r"\.card-title a\{([^}]*)\}", html, re.S).group(1)
    check("display:block" in bloc,
          "le lien de titre est un bloc, plus du texte en ligne")
    mh = re.search(r"min-height:\s*(\d+)px", bloc)
    # 48 depuis le 16/11/2026 (règle commune des dépôts), 44 avant.
    check(mh is not None and int(mh.group(1)) >= 48,
          "et sa zone de clic fait au moins 48 px")
    hauteur = int(mh.group(1)) if mh else 0

    # L'INVARIANT qui a coûté une passe. En mode dense le titre est coupé à
    # deux lignes ; si la hauteur imposée ne tombe pas juste sur ces deux
    # lignes, la boîte laisse apparaître un bout de troisième ligne tranché
    # en son milieu. Constaté sur 13 titres sur 30 avec l'interligne
    # d'origine : 44 px valaient 2,42 lignes de 18,2.
    bloc = re.search(r"\.feed\.dense \.card-title a\{([^}]*)\}", html, re.S).group(1)
    check("-webkit-line-clamp" in bloc,
          "la coupure à deux lignes porte sur le LIEN (le bloc casse celle du parent)")
    lignes = int(re.search(r"-webkit-line-clamp:\s*(\d+)", bloc).group(1))
    inter = int(re.search(r"line-height:\s*(\d+)px", bloc).group(1))
    check(lignes * inter == hauteur,
          "%d lignes × %d px d'interligne = %d px, soit exactement la hauteur "
          "imposée (%d) — sinon une ligne apparaît tranchée"
          % (lignes, inter, lignes * inter, hauteur))

    # 2. La coche des cartes en mode dense. Elle tombe à 24 px, il faut donc
    # 10 px de chaque côté et non 7. Écarté d'abord par crainte d'empiéter
    # sur la carte voisine — mesure faite, il reste 42 px sous la coche
    # jusqu'au premier élément CLIQUABLE de la carte suivante, et 20 px
    # au-dessus jusqu'au lien de titre. Les 5 px qu'on croyait bloquants
    # étaient ceux de la date, qui n'est pas une cible.
    cote = int(re.search(r"\.feed\.dense \.card-mark\{[^}]*height:\s*(\d+)px", html).group(1))
    marge = int(re.search(r"\.feed\.dense \.card-mark::after\{inset:-(\d+)px", html).group(1))
    check(cote + 2 * marge >= 44,
          "coche en mode dense : %d px visibles + 2×%d = %d px cliquables"
          % (cote, marge, cote + 2 * marge))

    # 3. Les courbes. Elles étaient toutes en `ease`, la valeur par défaut du
    # navigateur, là où le reste de l'échelle vient des jetons Material 3.
    for jeton, valeur in (("--courbe", "cubic-bezier(0.2, 0, 0, 1)"),
                          ("--courbe-entree", "cubic-bezier(0, 0, 0, 1)")):
        check("%s: %s;" % (jeton, valeur) in html,
              "%s vaut la courbe Material 3 %s" % (jeton, valeur))

    # Plus aucune transition ne doit utiliser un mot-clé du navigateur. Les
    # animations décoratives infinies gardent leur ease-in-out : une
    # respiration doit être symétrique, ces courbes-ci ne le sont pas.
    restes = re.findall(r"transition:[^;]*\b(?:ease-out|ease-in|ease)\b[^;]*", html)
    check(not restes,
          "aucune transition ne reste sur une courbe par défaut du navigateur"
          + (" (trouvé : %s)" % restes[:2] if restes else ""))
    # LES ANIMATIONS DU CYCLE DE COULEURS sont PAR PAS, exprès (mesure du 10/11/2026) : une
    # courbe continue fait recalculer le style à chaque image, et le cycle sur l'accent coûtait
    # alors 75 % du processeur. Elles passent par --cycle-pas (steps(12)) et sont verrouillées à part.
    toutes = re.findall(r"animation:[^;]*infinite", html)
    # Le cadre du jour J tourne en 24 pas (un quart de tour par seconde) : un cycle continu sur une
    # couche plein écran redessinerait tout l'écran à chaque image. Verrouillé à part, plus bas.
    # Même règle pour les bordures en dégradé (cartes, tuiles) : elles tournent aussi en 24 pas.
    cadre = [x for x in toutes if "cycle-cadre" in x or "cycle-bord" in x]
    # L'ANNEAU D'ATTENTE DU ↻ (17/11/2026) est une exception NOMMÉE : il tourne en continu (« linear »), parce qu'une courbe symétrique le ferait osciller au lieu de
    # tourner ; ce n'est pas une respiration décorative. Il ne porte que sur un bouton de 44 px (aucune couche plein écran) et s'arrête quand la vérification finit.
    anneau = [x for x in toutes if "ref-tourne" in x]
    check(len(anneau) == 1 and "linear" in anneau[0], "l'anneau d'attente du ↻ est la seule animation infinie linéaire : rotation continue, sur un bouton de 44 px")
    pulsations = [x for x in toutes if "var(--cycle-pas)" not in x and x not in cadre and x not in anneau]
    cycle = [x for x in toutes if "var(--cycle-pas)" in x]
    check(all("ease-in-out" in x for x in pulsations),
          "les %d pulsations infinies gardent leur courbe symétrique" % len(pulsations))
    pas = re.search(r"--cycle-pas:\s*([^;]+);", html)
    check(len(cycle) >= 3 and pas is not None and pas.group(1).strip() == "steps(12)",
          "les %d animations du cycle de couleurs passent toutes par --cycle-pas, qui vaut steps(12) "
          "(trouvé : %s) — une courbe continue refait calculer le style à chaque image"
          % (len(cycle), pas.group(1).strip() if pas else "absent"))
    # 17/11/2026 : le BADGE « OFFICIEL » est un aplat orange du logo Rockstar (#FFAB00) FIXE sous un texte presque noir (#100800) : il
    # doit le tenir 4,5:1. La bordure tourne (orange, orange foncé ou noir, blanc) et ne porte pas de texte.
    def lum(h):
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    rap = lambda a, b: (max(lum(a), lum(b)) + 0.05) / (min(lum(a), lum(b)) + 0.05)
    sombre = re.search(r"html\{--orange-a:(#\w+); --orange-b:(#\w+); --orange-c:(#\w+);", html)
    clair = re.search(r'html\[data-theme="light"\]\{--orange-a:(#\w+); --orange-b:(#\w+); --orange-c:(#\w+);', html)
    check(sombre and clair, "les trois teintes de la bordure des officielles existent dans les deux thèmes")
    if sombre and clair:
        check(sombre.group(1).lower() == clair.group(1).lower() == "#ffab00" and "--orange: #FFAB00" in html,
              "la bordure part de l'orange du logo Rockstar, #FFAB00 (mesuré sur l'image d'Antoni)")
        check(clair.group(2).lower() == "#000000" and sombre.group(2).lower() != "#000000",
              "le noir du logo n'est que dans le thème clair : en sombre il ferait disparaître la bordure (%s)" % sombre.group(2))
    # 24/11/2026 : les deux couleurs du badge passent en jetons (fixes, hors cycle et hors thème) ; on lit la règle ET les valeurs.
    check(re.search(r"\.official-badge\{[^}]*background:var\(--badge-officiel\); color:var\(--sur-badge-officiel\)", html) is not None
          and "--badge-officiel:#FFAB00; --sur-badge-officiel:#100800;" in html, "le badge « OFFICIEL » est orange #FFAB00 fixe")
    # RockstarMag : badge violet FIXE (texte sur les trois fonds de chaque thème, 4,5:1) ; « Actu majeure » : rouge FIXE, sans --hot.
    violets = re.search(r":root\{--rouge-majeur:(#\w+); --violet-rm:(#\w+);[^}]*\}\s*html\[data-theme=\"light\"\]\{--rouge-majeur:(#\w+); --violet-rm:(#\w+);", html)
    check(violets is not None and "--hot" not in html, "« Actu majeure » (rouge) et RockstarMag (violet) ont des jetons fixes, et le jeton --hot n'existe plus")
    if violets:
        rs, vs, rc, vc = violets.groups()
        for theme, v, fonds in (("sombre", vs, ("#0a0d0f", "#10151a", "#161c22")), ("clair", vc, ("#f4f7fa", "#ffffff", "#eef3f8"))):
            for f in fonds:
                check(rap(v, f) >= 4.5, "badge ROCKSTARMAG %s : %s sur %s tient %.2f:1 (seuil 4,5)" % (theme, v, f, rap(v, f)))
    check("class=\"specialist-badge${item.rockstarmag ? ' badge-rm' : ''}\"" in html and "card-rm" in html and "--cycle-b:#8488e7" in html,
          "la carte et le badge RockstarMag portent leurs classes, et la bordure tourne bleu, violet, rose")
    check(".card.card-majeur{" in html and "estMajeur(item) && !item.official ? ' card-majeur'" in html
          and html.count(":not(.official):not(.card-majeur)") == 3 and ".card.card-rm{\n    border-color:var(--violet-rm)" in html,
          "les cartes « Actu majeure » (rouge) et RockstarMag (violet) ont leur bordure, et la première est exclue du dégradé du jour J")
    check("--rouge-a:#e04f5f; --rouge-b:#f87db7; --rouge-c:#ffffff" in html and "--rouge-a:#b3202e; --rouge-b:#c01f6e; --rouge-c:#7f1d1d" in html
          and "border-color:var(--c-rouge)" in html and html.count("--c-rouge:var(--rouge-a)") == 4,
          "la bordure d'Actu majeure tourne rouge, rose, blanc (rouge, rose, rouge foncé en clair) et se fige en coupant les badges")
    check("color-mix(in srgb, var(--violet-rm) 8%, var(--bg-panel))" in html and ".card.card-rm:not(.official):not(.card-majeur){" in html,
          "la carte RockstarMag a son voile violet, y compris sous le dégradé du jour J")
    check("#tabMajeur:not(.active) .tab-badge{background:var(--c-fond-2); color:var(--c-on-2);}" in html and "#tabRockstarmag:not(.active) .tab-badge" not in html
          and "--rouge-fond" not in html, "les pastilles des onglets NON sélectionnés gardent leur couleur de base (Antoni, 17/11/2026)")
    check('html[data-onglet="majeur"]{' in html and 'document.documentElement.setAttribute("data-onglet", t)' in html and "@keyframes cycle-onglet{" in html
          and "@keyframes cycle-onglet-texte{" in html and ":is(#tabMajeur, #tabRockstar, #tabRockstarmag, #tabNonRockstar).active{background:var(--of)" in html,
          "l'onglet sélectionné et le bouton R / RM prennent la couleur des cartes de l'onglet, fixe puis en cycle (Actu majeure, Rockstar, RockstarMag)")
    check('html[data-onglet="non-rockstar"]{--tt:#9aa7b4; --of:#9aa7b4; --oe:#0b0b14; --oa:#9aa7b4; --ob:#c9d2db; --oc:#ffffff;' in html
          and "--oa:#566b7e; --ob:#627689; --oc:#2f3b47;" in html and ":is(#tabMajeur, #tabRockstar, #tabRockstarmag, #tabNonRockstar).active{background:var(--of)" in html
          and "html.cycle-couleur :is(#tabMajeur, #tabRockstar, #tabRockstarmag, #tabNonRockstar).active{" in html,
          "le bouton « Autres » sélectionné est gris hors cycle, et tourne gris, gris clair, blanc au jour J (gris ardoise, moyen, foncé en clair)")
    for theme, fond, encre in (("Autres clair cran 2", "#627689", "#ffffff"), ("Autres clair cran 3", "#2f3b47", "#ffffff"), ("Autres sombre cran 2", "#c9d2db", "#0b0b14"), ("Autres sombre cran 3", "#ffffff", "#0b0b14")):
        check(rap(fond, encre) >= 4.5, "onglet sélectionné %s : %s sur %s tient %.2f:1 (seuil 4,5)" % (theme, encre, fond, rap(fond, encre)))
    for theme, fond, encre in (("Actu majeure sombre", "#e04f5f", "#1a0612"), ("Actu majeure clair", "#b3202e", "#ffffff"), ("Rockstar", "#ffab00", "#100800"),
                               ("RockstarMag sombre", "#8488e7", "#0b0b14"), ("RockstarMag clair", "#5258c4", "#ffffff")):
        check(rap(fond, encre) >= 4.5, "onglet sélectionné %s : %s sur %s tient %.2f:1 (seuil 4,5)" % (theme, encre, fond, rap(fond, encre)))
    # 24/11/2026 : orange et gris passent en jetons, redéfinis par le thème clair (plus foncés : graphique, 3:1).
    check(".stats-jauge-ligne.src-rockstar .stats-jauge i{background:var(--jauge-rockstar);}" in html and ".stats-jauge-ligne.src-rockstarmag .stats-jauge i{background:var(--violet-rm);}" in html
          and ".stats-jauge-ligne.src-autres .stats-jauge i{background:var(--jauge-autres);}" in html
          and "--jauge-rockstar:#FFAB00; --jauge-autres:#9aa7b4;" in html and "--jauge-rockstar:#b36b00; --jauge-autres:#566b7e;" in html and all(('"%s")' % c) in html for c in ("src-rockstar", "src-rockstarmag", "src-autres")),
          "les jauges « lus par source » des statistiques prennent la couleur de leur onglet (orange, violet, gris)")
    for theme, fond in (("Rockstar clair", "#b36b00"), ("Autres clair", "#566b7e"), ("RockstarMag clair", "#5258c4"), ("Autres sombre", "#9aa7b4"), ("Rockstar sombre", "#ffab00"), ("RockstarMag sombre", "#8488e7")):
        fond_page = "#ffffff" if "clair" in theme else "#10151a"
        check(rap(fond, fond_page) >= 3, "jauge %s : %s sur %s tient %.2f:1 (graphique : 3:1)" % (theme, fond, fond_page, rap(fond, fond_page)))
    check('"non-rockstar": "A"' in html, "l'abréviation du bouton de source « Autres » est « A »")
    check(".card.official .card-src{color:var(--t-off);}" in html and ".card.card-majeur .card-src{color:var(--rouge-majeur);}" in html
          and ".card.card-rm .card-src{color:var(--violet-rm);}" in html and 'html:not(.cycle-couleur) .card:not(.official):not(.card-rm):not(.card-majeur) .card-src{color:var(--t-aut);}' in html,
          "le nom de source de chaque carte est à la couleur de son type (orange, rouge, violet, gris hors cycle)")
    check(".chrono-point.chrono-off::before{background:var(--pt-off);}" in html and ".chrono-point.chrono-maj::before{background:var(--rouge-majeur);}" in html
          and 'item.official ? " chrono-off" : ""' in html and 'estMajeur(item) ? " chrono-maj" : ""' in html, "les points de la frise ont la couleur de leur type (orange officiel, rouge actu majeure)")
    check("const COULEURS_ONGLET = {" in html and "melangeHex(fond, teinteOnglet, PART_TEINTE_BARRE)" in html and "majBarreEtatJ();     // la barre d'état suit l'onglet" in html,
          "la barre d'état prend 16 % de la couleur de l'onglet sélectionné, et suit l'onglet à chaque changement")
    check(":is(.day-label, .feed-count, .icon-btn-grand, .bh-jour){" in html and "::selection{background:var(--of); color:var(--oe);}" in html and "caret-color:var(--tt)" in html,
          "le titre de jour, la ligne de comptage, le ↻, la sélection de texte et le curseur suivent la couleur de l'onglet")
    for theme, fond, fond_page in (("sombre", "#f06f7d", "#0a0d0f"), ("clair", "#b3202e", "#f4f7fa"), ("Rockstar sombre", "#ffab00", "#0a0d0f"), ("Rockstar clair", "#8f4407", "#f4f7fa"),
                                   ("RockstarMag sombre", "#8488e7", "#0a0d0f"), ("RockstarMag clair", "#5258c4", "#f4f7fa"), ("Autres sombre", "#9aa7b4", "#0a0d0f"), ("Autres clair", "#566b7e", "#f4f7fa")):
        check(rap(fond, fond_page) >= 4.5, "texte d'onglet (titre de jour, comptage) %s : %s sur %s tient %.2f:1 (seuil 4,5)" % (theme, fond, fond_page, rap(fond, fond_page)))
    # LA PHOTO DE FOND (PR G, 17/11/2026) : deux JPEG de 1 080 x 2 340 px (une par thème), éteinte par défaut, voile de 30 à 85 %, départ 55 %.
    import struct
    for nom_photo in ("fond-sombre.jpg", "fond-clair.jpg"):
        with open("docs/" + nom_photo, "rb") as f_photo:
            octets = f_photo.read()
        i_photo, dims = 2, None
        while i_photo + 9 < len(octets) and dims is None:
            if octets[i_photo] != 0xFF:
                break
            marque, longueur = octets[i_photo + 1], struct.unpack(">H", octets[i_photo + 2:i_photo + 4])[0]
            if marque in (0xC0, 0xC1, 0xC2):
                dims = struct.unpack(">HH", octets[i_photo + 5:i_photo + 9])[::-1]
            i_photo += 2 + longueur
        check(octets[:2] == b"\xff\xd8" and dims is not None and dims[0] == 1080 and 2340 <= dims[1] <= 2341 and 50000 < len(octets) < 250000,   # 2 341 pour la photo claire : le rapport de la source (2 352 x 5 098)
              "%s : un vrai JPEG de 1 080 px de large et 2 340 ou 2 341 de haut, de taille raisonnable (trouvé : %s, %d octets)" % (nom_photo, dims, len(octets)))
    check("photoFond: false," in html and "photoVoile: 55," in html and "const PHOTO_VOILE_MIN = 30, PHOTO_VOILE_MAX = 85, PHOTO_VOILE_DEFAUT = 55;" in html,
          "la photo de fond est éteinte par défaut, voile de 30 à 85 %, départ 55 %")
    check("html.photo-fond::before{" in html and 'url("fond-sombre.jpg")' in html and 'url("fond-clair.jpg")' in html and 'id="photoFondCase"' in html and 'id="photoVoile" min="30" max="85"' in html,
          "la photo de fond a sa couche fixe, ses deux photos et ses deux réglages (case et curseur)")
    check("\n  :is(.day-label, .feed-count, .resume-marker, .repere-nouveaux, .chrono-annee, .chrono-point, .empty){\n    background:var(--bg-panel); border:1px solid var(--line); border-radius:var(--r-md);" in html,
          "le titre de jour, la ligne « n affichés », les repères et la chronologie ont la forme d'une carte, avec ou sans photo (fond, filet, angles)")
    check("const e = [...document.querySelectorAll(sel)].find(x => !m.contains(x));" in html and "html.photo-fond .apercu-couleurs .maq-ecran{background-image:" in html,
          "l'aperçu des Réglages cherche la vraie barre du bas HORS de lui (sa copie la masquait) et montre la photo de fond quand elle est allumée")
    # Mouvement réduit : la règle plus précise `.tuile-compteur .countdown.final` (pulsation) battait la coupure générale ; mesuré le 17/11/2026 après minuit, étiquettes à 2,5:1 en plein creux.
    check(re.search(r"prefers-reduced-motion: reduce\)\{[^@]*\.tuile-compteur \.countdown\.final\{animation:none;\}", html) is not None,
          "mouvement réduit : la tuile du compteur ne pulse plus (palier final)")
    check(re.search(r"\.barre-bas button\{[^}]*border-radius:var\(--r-md\)", html) is not None,
          "bandeau du bas : le bouton actif a les angles des cartes, plus de pilule dans un cadre rectangulaire")
    # 18/11/2026 : barres collées aux bords et opaques (choix d'Antoni sur planche) : plus de flou, plus de calque du haut ; le fondu du bas reste, translucide avec la photo.
    check(re.search(r"\.barre-bas\{[^}]*left:0; right:0; bottom:0[^}]*background:var\(--bg-panel-plein\)", html) is not None
          and re.search(r"\.barre-haut\{[^}]*top:0; left:0; right:0[^}]*background:var\(--bg-panel-plein\)", html) is not None
          and "backdrop-filter:blur(10px)" not in html and "body.bh-visible::before" not in html and "html.photo-fond body::after{" in html,
          "les deux barres sont collées aux bords et opaques (--bg-panel-plein), sans flou ni calque du haut ; le fondu du bas reste, translucide avec la photo")
    check('<span class="logo-vi bh-logo" aria-hidden="true"></span>GTA6<span>_WATCH</span>' in html and re.search(r"\.barre-haut\{[^}]*border-radius:0 0 var\(--r-md\) var\(--r-md\)[^}]*box-shadow", html) is not None,
          "la ligne réduite du haut est collée au bord, angles de carte en bas, avec le logo VI rose à côté du titre")
    check("html.cycle-couleur .card:is(.official, .card-majeur, .card-rm).dans-ecran .card-src{" in html
          and "html.cycle-couleur .chrono-point:not(.lu):is(.chrono-off, .chrono-maj)::before{" in html and "const CYCLES_ONGLET = {" in html
          and "(CYCLES_ONGLET[currentTab] || {})[clair ? \"light\" : \"dark\"] || (clair ? CYCLE_CLAIR : CYCLE_SOMBRE)" in html and 'item.rockstarmag && !item.official ? " chrono-rm"' in html,
          "au jour J, le nom de source par type, les points de la frise et la barre d'état tournent dans la famille de leur type ou de leur onglet")
    check(re.search(r"\.barre-bas\{[^}]*border-radius:var\(--r-md\)", html) is not None and ".card-title{font-size:16px; font-weight:700; line-height:1.2;" in html
          and ".card-date{font-family:'JetBrains Mono',monospace; font-size:12px; line-height:1.25;" in html, "le bandeau du bas a les angles des cartes, et les interlignes sont resserrés (titre 1,2 ; date et autres sources 1,25)")
    check(".tab-badge{color:var(--oe); background:color-mix(in srgb, var(--oe) 20%, transparent);}" in html, "la pastille de l'onglet sélectionné prend l'encre de l'onglet (1,9:1 en blanc sur l'orange de Rockstar)")
    check('class="card card-majeur dans-ecran"' in html and 'class="card card-rm dans-ecran"' in html, "l'aperçu des couleurs montre une carte Actu majeure et une carte RockstarMag")
    check(rap("#100800", "#ffab00") >= 4.5, "badge « OFFICIEL » : #100800 sur #FFAB00 tient %.1f:1 (seuil 4,5)" % rap("#100800", "#ffab00"))
    # Les commentaires peuvent citer l'ancienne valeur (« avant : #58b9ff ») : c'est leur rôle, on ne contrôle que le code.
    sans_commentaires = lambda t: re.sub(r"(?<!:)//[^\n]*", "", re.sub(r"/\*.*?\*/", "", t, flags=re.S))
    ancien = re.compile(r"#58b9ff|#19e6ff|#ff5cae|#f7ff00|rgba\(88, ?185, ?255", re.I)
    for nom in ("liste-jour-j.html", "repetition.html", "essai-confettis.html"):
        page_annexe = open("docs/" + nom, encoding="utf-8").read()
        code = sans_commentaires(page_annexe)
        check(not ancien.search(code) and "#3380ff" in code,
              "%s : le bleu du logo #3380ff et plus aucune ancienne teinte (%s)" % (nom, sorted(set(ancien.findall(code)))))
    code = sans_commentaires(html)
    check(not ancien.search(code), "index.html : la grille de fond et le reste n'ont plus d'ancienne teinte, commentaires exceptés (%s)" % sorted(set(ancien.findall(code))))
    check(len(cadre) >= 3 and all("steps(24)" in x for x in cadre),
          "le cadre du jour J et les bordures en dégradé tournent en 24 pas, jamais en courbe continue (%d déclarations : %s)"
          % (len(cadre), cadre[:2]))


def test_echelle_m3_verrouillee():
    print("\n[app] l'échelle Material 3 ne peut pas déraper en silence")
    import re
    html = open("docs/index.html", encoding="utf-8").read()

    # Les deux courbes étaient verrouillées depuis le report tactile, mais
    # PAS les rayons ni les durées : on pouvait passer --r-md de 12 à 10 px,
    # ou --t-moyen de 250 à 300 ms, et la suite restait verte. Un audit l'a
    # relevé le 10/09/2026 sans que ce soit corrigé sur le moment. Ces six
    # valeurs sont des crans M3 réels, relevés dans les fichiers de jetons de
    # Google (md-sys-shape et md-sys-motion, v0.192) — pas des chiffres ronds
    # choisis au jugé. Les changer doit être un acte délibéré, pas un
    # glissement.
    JETONS = (("--r-xs", "4px", "corner-extra-small"),
              ("--r-sm", "8px", "corner-small"),
              ("--r-md", "12px", "corner-medium"),
              ("--r-full", "9999px", "corner-full"),
              ("--t-court", ".15s", "duration-short3, 150 ms"),
              ("--t-moyen", ".25s", "duration-medium1, 250 ms"))
    for jeton, valeur, cran in JETONS:
        declare = re.search(r"%s:\s*([^;]+);" % re.escape(jeton), html)
        trouve = declare.group(1).strip() if declare else "absent"
        check(trouve == valeur,
              "%s vaut %s — le cran M3 %s (trouvé : %s)"
              % (jeton, valeur, cran, trouve))

    # Verrouiller les six valeurs ne sert à rien si une nouvelle règle écrit
    # son rayon en dur à côté de l'échelle : on aurait six jetons corrects et
    # un cinquième rayon sauvage dans la feuille. C'est CE contrôle qui a du
    # mordant, les six ci-dessus ne font que nommer la référence.
    #
    # Deux exceptions, et seulement deux : 50 % pour ce qui est réellement un
    # disque (une pastille ronde n'est pas un cran de l'échelle), et 0 pour
    # une remise à plat explicite — la vignette en bandeau annule le sien.
    # Une troisième depuis le 11/11/2026, et une seule : le cadre du jour J (et son halo) suit les coins de
    # l'ÉCRAN du téléphone, pas ceux d'une carte. Son rayon dépend de l'appareil, il se règle au curseur
    # (--rayon-cadre) et ne peut donc pas être un cran de l'échelle.
    # Seuls les coins du BAS sont arrondis (« en haut laisse 90 degrés »).
    BAS_ECRAN = "0 0 var(--rayon-cadre) var(--rayon-cadre)"
    rayons = [v.strip() for v in re.findall(r"border-radius:\s*([^;}]+)", html)]
    hors = [v for v in rayons
            if "var(--r-" not in v and v not in ("50%", "0", BAS_ECRAN)]
    check(sum(1 for v in rayons if v == BAS_ECRAN) == 2,
          "--rayon-cadre n'arrondit que le cadre et le halo du jour J (%d usages)"
          % sum(1 for v in rayons if v == BAS_ECRAN))
    check(not hors,
          "les %d rayons de la feuille passent tous par l'échelle "
          "(exceptions admises : 50%% pour un disque, 0 pour une remise à "
          "plat)%s" % (len(rayons),
                       " — en dur : %s" % hors[:3] if hors else ""))

    # Même raisonnement pour les durées. Les animations décoratives infinies
    # ne sont pas concernées : ce n'est pas du retour d'interaction, elles
    # gardent leur rythme propre, c'est écrit dans la feuille elle-même.
    durees = re.findall(r"transition:\s*([^;}]+)", html)
    en_dur = [d.strip() for d in durees if re.search(r"[\d.]+m?s", d)]
    check(not en_dur,
          "les %d transitions prennent leur durée dans l'échelle%s"
          % (len(durees),
             " — en dur : %s" % en_dur[:3] if en_dur else ""))

    # Un jeton déclaré et jamais employé est un jeton mort : il donne
    # l'illusion d'une échelle tenue alors que la feuille s'en passe.
    for jeton, _, _ in JETONS:
        emplois = len(re.findall(r"var\(%s\)" % re.escape(jeton), html))
        check(emplois > 0, "%s sert quelque part (%d emploi(s))"
              % (jeton, emplois))

    # Enfin le commentaire qui surplombe l'échelle, et qui cite les valeurs
    # en toutes lettres. Un commentaire qui dérive de son code est pire que
    # pas de commentaire : celui-ci sert de référence quand on se demande
    # d'où sort un 12. On vérifie donc qu'il dit bien ce que le code fait.
    cite = re.search(r"extra-small (\d+), small (\d+), medium (\d+), "
                     r"full (\d+)", html)
    check(cite is not None and [int(x) for x in cite.groups()] == [4, 8, 12, 9999],
          "le commentaire cite la même échelle de rayons que les jetons")
    # Le commentaire passe à la ligne entre les deux : \s+ et pas un espace.
    cite = re.search(r"short3 = (\d+) ms,\s+medium1 = (\d+) ms", html)
    check(cite is not None and [int(x) for x in cite.groups()] == [150, 250],
          "le commentaire cite les mêmes durées que les jetons")


def test_panneaux_sont_de_vrais_dialogues():
    print("\n[app] les cinq panneaux sont de vrais dialogues")
    import re
    html = open("docs/index.html", encoding="utf-8").read()
    sans_com = re.sub(r"<!--.*?-->", "", html, flags=re.S)

    # Lot A — rôle, modalité, nom. Avant, SEUL le panneau de confirmation les
    # avait ; on ouvrait les paramètres et un lecteur d'écran n'annonçait rien.
    panneaux = {
        "confirm-panel":  "alertdialog",
        "sheet-panel":    "dialog",
        "settings-panel": "dialog",
        "previewPanel":   "dialog",
    }
    for classe, role in panneaux.items():
        motif = r'(?:class|id)="[^"]*' + re.escape(classe) + r'[^"]*"[^>]*'
        balises = [m.group(0) for m in re.finditer(motif, sans_com)
                   if "role=" in m.group(0)]
        check(balises, "le panneau %s déclare un rôle" % classe)
        for b in balises:
            check('role="%s"' % role in b,
                  "%s a le rôle %s" % (classe, role))
            check('aria-modal="true"' in b, "%s est modal" % classe)
            check("aria-labelledby=" in b, "%s porte un nom" % classe)

    # Chaque aria-labelledby doit pointer sur un élément QUI EXISTE : un
    # renvoi vers un id absent laisse le dialogue sans nom, en silence.
    for m in re.finditer(r'aria-labelledby="([^"]+)"', sans_com):
        cible = m.group(1)
        check(('id="%s"' % cible) in sans_com,
              "le nom du dialogue renvoie à un élément réel (%s)" % cible)

    # Lot D — les titres de panneau sont des titres.
    for tid, libelle in (("titreParametres", "Paramètres"), ("titreInfos", "Informations"),
                         ("titreFiltres", "Filtres"), ("previewSource", "Aperçu")):
        check(re.search(r'<h2 id="%s"' % tid, sans_com) is not None,
              "le titre du panneau %s est un h2" % libelle)
    check(".settings-title h2{font:inherit" in html,
          "et il hérite de la typographie du panneau — rien ne bouge à l'œil")

    # Lots A et B — la mécanique commune, écrite UNE fois pour les cinq.
    for nom in ("debutDialogue", "finDialogue", "figeLeFond",
                "libereLeFond", "_toucheDialogue", "focusablesDe"):
        check("function %s(" % nom in html, "la mécanique commune fournit %s" % nom)

    # Les Réglages ne sont plus un dialogue (07/11/2026) : une page, sans piège du focus.
    corps = html[html.index("function openSettings("):]
    corps = corps[:corps.index("\n}")]
    check('debutDialogue("settingsOverlay"' not in corps and 'classList.add("vue-reglages")' in corps,
          "openSettings ouvre une page : plus de dialogue, le fil se masque")
    corps = html[html.index("function closeSettings("):]
    corps = corps[:corps.index("\n}")]
    check('finDialogue(' not in corps and 'classList.remove("vue-reglages")' in corps,
          "closeSettings la referme sans toucher à la mécanique des dialogues")
    for ouvre, ferme, idFond in (("openInfo", "closeInfo", "infoOverlay"),
                                 ("openFiltersSheet", "closeFiltersSheet", "filtersOverlay"),
                                 ("openPreview", "closePreview", "previewOverlay")):
        corps = html[html.index("function %s(" % ouvre):]
        corps = corps[:corps.index("\n}")]
        check('debutDialogue("%s"' % idFond in corps,
              "%s branche le dialogue" % ouvre)
        corps = html[html.index("function %s(" % ferme):]
        corps = corps[:corps.index("\n}")]
        check('finDialogue("%s")' % idFond in corps,
              "%s le débranche" % ferme)
    check('debutDialogue("confirmOverlay"' in html and 'finDialogue("confirmOverlay")' in html,
          "la confirmation utilise la MÊME mécanique que les quatre autres")

    # Le piégeage du focus. Il manquait aux CINQ, celui de confirmation
    # compris : passé le dernier élément, la tabulation repartait dans le fil
    # d'articles caché sous le voile.
    #
    # LIMITE ASSUMÉE de ce qui suit : ces quatre vérifications lisent le code,
    # elles ne l'exécutent pas. Un `return` glissé au début du piège les
    # laisserait toutes passer — essayé, elles passent. Elles constatent donc
    # que le piège est ÉCRIT, pas qu'il fonctionne. Son COMPORTEMENT est
    # mesuré dans un vrai navigateur : un tour complet de tabulation sur
    # chacun des cinq panneaux, zéro sortie. Ça, cette suite en Python sans
    # navigateur ne sait pas le faire, et prétendre le contraire serait pire
    # que de l'écrire ici.
    piege = html[html.index("function _toucheDialogue("):html.index("function debutDialogue(")]
    check('e.key !== "Tab"' in piege, "le piège intercepte la tabulation")
    check("e.shiftKey" in piege, "et la tabulation arrière")
    check("dernier.focus()" in piege and "premier.focus()" in piege,
          "il boucle du dernier au premier et inversement")
    check("!haut.panneau.contains(actif)" in piege,
          "et rattrape un focus qui se serait échappé du panneau")

    # Lot B — le fond ne défile plus, et la position est RENDUE.
    fige = html[html.index("function figeLeFond("):html.index("function libereLeFond(")]
    check("_defilementFige = window.scrollY" in fige,
          "la position de défilement est mémorisée avant de figer")
    check('position = "fixed"' in fige,
          "le fond est figé en position:fixed (overflow:hidden ne tient pas sur Safari iOS)")
    libere = html[html.index("function libereLeFond("):html.index("function _toucheDialogue(")]
    check("window.scrollTo(0, y)" in libere, "et elle est restituée à la fermeture")

    # LE piège qui a coûté une passe : rendre le focus à un bouton hors écran
    # fait défiler la page jusqu'à lui, ce qui DÉFAIT la restitution qu'on
    # vient de faire. Mesuré : 1500 px redevenaient 0.
    fin = html[html.index("function finDialogue("):]
    fin = fin[:fin.index("\nfunction ")]
    check("preventScroll: true" in fin,
          "le focus rendu ne fait pas défiler la page (preventScroll) — "
          "sans quoi la position restituée est aussitôt perdue")

    # Une pile et non une variable : une confirmation peut s'ouvrir par-dessus
    # les paramètres, et la fermer doit rendre le focus au panneau du dessous.
    check("_pileDialogues" in html and "_pileDialogues.push" in html,
          "les dialogues s'empilent (confirmation par-dessus paramètres)")
    check("_pileDialogues.length === 0" in html,
          "et le fond n'est libéré qu'au dernier fermé")


def test_recap_du_matin_couvre_la_nuit():
    print("\n[notif] le récapitulatif du matin annonce toute la nuit")
    import io, json as _json, contextlib, tempfile, os as _os, shutil
    import discord_notify

    # Le libellé doit être LE MÊME par les deux chemins, sinon le
    # récapitulatif du matin ne ressemblerait pas à celui de la journée.
    a = {"title": "A", "official": True, "extraSources": [1, 2, 3]}
    b = {"title": "B"}
    check(feed_store.libelle_recap([a, b])
          == feed_store.libelle_recap_depuis_comptes(2, 1, 4),
          "compter les articles ou lire trois entiers donne le même texte")
    check("12 nouveaux" in feed_store.libelle_recap_depuis_comptes(12, 0, 1),
          "et le texte sait annoncer un nombre venu de l'arriéré")

    # L'arriéré lu depuis feed.json doit résister à n'importe quoi : une
    # version antérieure n'a pas le champ, et une valeur aberrante ne doit
    # pas faire annoncer n'importe quel nombre.
    import fetch_feeds
    vide = {"articles": 0, "officiels": 0, "sommet": 0, "majeurs": 0, "apercus": []}
    check(fetch_feeds.attente_lue({}) == vide, "un feed sans le champ repart de zéro")
    check(fetch_feeds.attente_lue({"attente_recap": "n_importe_quoi"}) == vide,
          "un champ qui n'est pas un objet aussi")
    check(fetch_feeds.attente_lue(
              {"attente_recap": {"articles": -3, "officiels": "x", "sommet": True}}) == vide,
          "et toute valeur aberrante retombe à zéro")
    check(fetch_feeds.attente_lue(
              {"attente_recap": {"articles": 7, "officiels": 1, "sommet": 4}})
          == {"articles": 7, "officiels": 1, "sommet": 4, "majeurs": 0, "apercus": []},
          "un arriéré sain est lu tel quel")

    # La fusion après conflit de push : un MAXIMUM, jamais une somme — les
    # deux côtés partent du même arriéré, les additionner le compterait deux
    # fois.
    import merge_feed
    fusion, _, _ = merge_feed.merge_feeds(
        {"items": [], "attente_recap": {"articles": 9, "officiels": 1, "sommet": 4, "majeurs": 2}},
        {"items": [], "attente_recap": {"articles": 5, "officiels": 0, "sommet": 2, "majeurs": 3}})
    check(fusion["attente_recap"] == {"articles": 9, "officiels": 1, "sommet": 4,
                                      "majeurs": 3, "apercus": []},
          "à la fusion, l'arriéré le plus élevé l'emporte (jamais la somme)")

    # ---- La nuit entière, bout en bout ----
    envoyes = []
    vrais = (discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL)
    discord_notify.send_discord_with_retry = lambda e, t, **k: envoyes.append(("discord", e)) or True
    discord_notify.DISCORD_WEBHOOK_URL = "https://exemple.test/webhook"

    tmp = tempfile.mkdtemp()
    try:
        def passage(nouveaux, totaux, nuit):
            """Rejoue un passage : le robot a déposé ses fichiers, Discord notifie."""
            envoyes.clear()
            chemin = _os.path.join(tmp, "new.json")
            with open(chemin, "w", encoding="utf-8") as f:
                _json.dump(nouveaux, f)
            ctot = _os.path.join(tmp, "totaux.json")
            if totaux is None:
                if _os.path.exists(ctot):
                    _os.remove(ctot)
            else:
                with open(ctot, "w", encoding="utf-8") as f:
                    _json.dump(totaux, f)
            env = dict(NEW_ITEMS_FILE=chemin, RECAP_TOTALS_FILE=ctot,
                       SEULEMENT_OFFICIELS="1" if nuit else "0")
            anciens = {k: _os.environ.get(k) for k in env}
            _os.environ.update(env)
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    discord_notify.main()
            finally:
                for k, v in anciens.items():
                    if v is None: _os.environ.pop(k, None)
                    else: _os.environ[k] = v
            return list(envoyes)

        banal = {"title": "Une rumeur", "link": "https://ex.test/1", "official": False}

        # 4 passages nocturnes, 3 articles chacun, aucun Rockstar : silence
        # total, et le robot empile 12 dans attente_recap.
        muets = sum(len(passage([banal] * 3, None, nuit=True)) for _ in range(4))
        check(muets == 0, "quatre passages nocturnes sans Rockstar : aucun envoi (%d)" % muets)

        # 5h : le passage ne trouve QUE 2 articles neufs, mais le robot lui a
        # déposé le total 14 — les 12 de la nuit plus ces 2.
        matin = passage([banal] * 2, {"articles": 14, "officiels": 1, "sommet": 2}, nuit=False)
        textes = [str(e.get("content") or e.get("title", "")) for _, e in matin]
        check(len(matin) == 1, "le matin, UN message (%d)" % len(matin))
        check(all("14 nouveaux" in t for t in textes),
              "et il annonce les 14 de la nuit, pas les 2 de ce passage : %s" % textes)
        check(all("officiel" in t for t in textes),
              "l'officiel mis de côté est mentionné lui aussi")

        # Le cas qui justifie tout : à 5h, le passage ne trouve RIEN de neuf,
        # mais douze articles attendent d'être annoncés.
        rien = passage([], {"articles": 12, "officiels": 0, "sommet": 1}, nuit=False)
        check(len(rien) == 1,
              "un passage sans rien de neuf annonce quand même l'arriéré (%d envoi(s))"
              % len(rien))
        check(all("12 nouveaux" in str(e.get("content") or e.get("title", "")) for _, e in rien),
              "et il annonce bien les 12")

        # LE cas que la première version jetait à la poubelle. La nuit
        # n'apporte AUCUN article neuf, mais un sujet déjà connu est repris
        # par une quatrième rédaction : il devient majeur. Le robot dépose
        # {articles:0, sommet:4} et l'alerte doit partir — c'est exactement
        # ce pour quoi le mécanisme `promus` avait été écrit.
        majeure = passage([], {"articles": 0, "officiels": 0, "sommet": 4}, nuit=False)
        check(len(majeure) == 1,
              "une actu devenue majeure la nuit SANS article neuf est quand même "
              "annoncée le matin (%d envoi(s))" % len(majeure))
        check(all("majeure" in str(e.get("content") or e.get("title", "")) for _, e in majeure),
              "et elle est annoncée COMME majeure")

        # La règle « y a-t-il quelque chose à annoncer » vit à UN SEUL
        # endroit : le robot, qui ne dépose le fichier que dans ce cas. Discord
        # ne la rejoue pas — la rejouer à moitié est exactement ce qui avait
        # fait disparaître l'alerte ci-dessus.
        src = open("discord_notify.py", encoding="utf-8").read()
        check("totaux[0]" not in src, "discord_notify.py ne réinterprète pas le contenu des totaux")

        # Sans fichier de totaux du tout, et sans rien de neuf : on se tait.
        check(len(passage([], None, nuit=False)) == 0,
              "rien de neuf et aucun total déposé : aucun envoi")

        # Sans le fichier de totaux (lancement local), on retombe sur le
        # comptage direct de la liste.
        local = passage([banal] * 3, None, nuit=False)
        check(all("3 nouveaux" in str(e.get("content") or e.get("title", "")) for _, e in local),
              "sans fichier de totaux, le comptage direct prend le relais")
    finally:
        (discord_notify.send_discord_with_retry,
         discord_notify.DISCORD_WEBHOOK_URL) = vrais
        shutil.rmtree(tmp, ignore_errors=True)





def test_langue_et_couverture_publiees():
    print("\n[format] chaque article a sa langue, et le fil dit depuis quand il est complet")
    import io, contextlib, json as _json, tempfile, os as _os, shutil as _shutil
    import fetch_feeds, merge_feed, audit_donnees

    # ---- 1. Toutes les sources ont une langue ----
    #
    # 39 sur 63 n'en avaient pas au 23/09/2026, toutes anglophones. Leurs
    # articles partaient sans langue : l'onglet « News EN » de l'app ne
    # montrait qu'une minorité des articles anglais.
    sans = [f["id"] for f in fetch_feeds.FEEDS if f.get("lang") not in ("fr", "en")]
    check(sans == [], "chaque source déclare « fr » ou « en » (%s)" % sans)

    # ---- 2. La réparation rétroactive ----
    items = [
        {"title": "a", "link": "1", "source": "Google News (EN)"},
        {"title": "b", "link": "2", "source": "Google News (FR)"},
        {"title": "c", "link": "3", "source": "Google News (EN)", "lang": "fr"},
        {"title": "d", "link": "4", "source": "Une source disparue"},
    ]
    with contextlib.redirect_stdout(io.StringIO()):
        fetch_feeds.repare_langues(items)
    check(items[0].get("lang") == "en", "un article anglais sans langue reçoit « en »")
    check(items[1].get("lang") == "fr", "un article français sans langue reçoit « fr »")
    check(items[2].get("lang") == "fr",
          "une langue DÉJÀ posée n'est jamais réécrite, même si la source dit autre chose")
    check(items[3].get("lang") is None,
          "une source inconnue laisse l'article sans langue plutôt que d'en supposer une")
    avant = _json.dumps(items, sort_keys=True)
    with contextlib.redirect_stdout(io.StringIO()):
        fetch_feeds.repare_langues(items)
    check(_json.dumps(items, sort_keys=True) == avant, "la réparation est idempotente")

    # L'ordre compte : la langue se retrouve par le nom ACTUEL de la source,
    # donc après le renommage. Lu dans la table des noms du code compilé de
    # main(), dans l'ordre de leur première apparition — pas dans le texte.
    noms = list(fetch_feeds.main.__code__.co_names)
    check("repare_langues" in noms, "main() appelle la réparation des langues")
    check("repare_noms_de_sources" in noms
          and noms.index("repare_noms_de_sources") < noms.index("repare_langues"),
          "et après le renommage des sources, sans quoi une source renommée "
          "ne retrouverait pas sa langue")

    # ---- 3. La date de couverture ----
    c = feed_store.COUVERTURE_COMPLETE_DEPUIS
    import re as _re
    check(bool(_re.fullmatch(r"\d{4}-\d{2}-\d{2}", c)), "la couverture est une date AAAA-MM-JJ (%s)" % c)
    check(c == "2026-09-08",
          "et c'est le 08/09 : premier jour COMPLET après la limite de "
          "l'ancienne fenêtre de 15 jours (le 07/09 est partiel)")
    check("COUVERTURE_COMPLETE_DEPUIS" in noms,
          "main() la publie dans feed.json")
    fusion, _, _ = merge_feed.merge_feeds(
        {"items": [], "couverture_depuis": c}, {"items": [], "couverture_depuis": c})
    check(fusion.get("couverture_depuis") == c,
          "une fusion après conflit de push la conserve")

    # ---- 4. L'audit repère un trou dans l'archive depuis la couverture ----
    tmp = tempfile.mkdtemp()
    try:
        def archive(mois):
            index = {"mois": [{"mois": m, "articles": 0, "fichiers": []} for m in mois]}
            with open(_os.path.join(tmp, "index.json"), "w", encoding="utf-8") as f:
                _json.dump(index, f)

        data = {"items": [], "generated_at": "2026-11-15T10:00:00+00:00",
                "couverture_depuis": "2026-09-08"}
        archive(["2026-09", "2026-10", "2026-11"])
        codes = [a["code"] for a in audit_donnees.audite_archive(data, tmp)]
        check("archive-trou-couverture" not in codes,
              "trois mois présents depuis la couverture : pas d'alerte")

        archive(["2026-09", "2026-11"])
        anomalies = audit_donnees.audite_archive(data, tmp)
        trou = [a for a in anomalies if a["code"] == "archive-trou-couverture"]
        check(len(trou) == 1 and trou[0]["gravite"] == "grave",
              "octobre manque : l'audit le signale en GRAVE")
        check(trou and "2026-10" in trou[0]["exemples"],
              "et il nomme le mois manquant")

        # Un mois antérieur à la couverture qui manque n'est pas un trou :
        # l'archive n'a jamais prétendu le garder en entier.
        archive(["2026-09", "2026-10", "2026-11"])
        data_ancien = dict(data, couverture_depuis="2026-09-08")
        codes = [a["code"] for a in audit_donnees.audite_archive(data_ancien, tmp)]
        check("archive-trou-couverture" not in codes,
              "août absent n'est pas une anomalie : il précède la couverture")
    finally:
        _shutil.rmtree(tmp, ignore_errors=True)

def test_rotation_reddit():
    print("\n[reddit] on arrête de mentir sur le navigateur, et on se relaie")
    import io, contextlib
    import fetch_feeds
    from datetime import datetime, timedelta, timezone

    # ---- 1. Le User-Agent, par domaine ----
    #
    # Règle de Reddit, mot pour mot : « NEVER lie about your user-agent. This
    # includes spoofing popular browsers […] We will ban liars with extreme
    # prejudice. » Le robot envoyait un Chrome falsifié depuis une IP de
    # runner GitHub, ce qui est le profil exact qu'ils étranglent.
    honnete = fetch_feeds.USER_AGENT_REDDIT
    check("Mozilla" not in honnete and "Chrome" not in honnete
          and "Safari" not in honnete,
          "l'agent Reddit ne se fait passer pour aucun navigateur : %r" % honnete)
    check(honnete.count(":") >= 2,
          "il suit la forme <plateforme>:<identifiant>:<version> que Reddit documente")
    check("/u/" not in honnete,
          "et il ne publie aucun pseudo dans un dépôt public (choix d'Antoni)")

    for url in ("https://www.reddit.com/r/GTA6/search.rss?q=x",
                "https://reddit.com/r/GTA6/new.rss",
                "https://old.reddit.com/r/GTA6/.rss"):
        check(fetch_feeds.agent_pour(url) == honnete,
              "reddit reçoit l'agent honnête : %s" % url[:40])
    for url in ("https://www.gamesradar.com/a", "https://news.google.com/rss",
                "https://www.youtube.com/feeds/x", ""):
        check(fetch_feeds.agent_pour(url) == fetch_feeds.USER_AGENT,
              "les autres gardent l'agent d'avant : %r" % url[:40])

    # Un domaine qui CONTIENT « reddit.com » sans en être ne doit pas hériter
    # de l'agent Reddit — sinon n'importe qui obtiendrait qu'on s'annonce
    # autrement en enregistrant reddit.com.exemple.test.
    for piege in ("https://reddit.com.exemple.test/x",
                  "https://notreddit.com/x", "https://fauxreddit.com/x"):
        check(fetch_feeds.agent_pour(piege) == fetch_feeds.USER_AGENT,
              "un sosie de domaine n'obtient pas l'agent Reddit : %s" % piege[:45])

    # ---- 2. Ce qui part VRAIMENT sur le réseau ----
    #
    # Le contrôle qui compte. Cinq endroits envoient un User-Agent ; vérifier
    # la fonction ne dit rien de ce que les appelants en font. On intercepte
    # feedparser pour lire l'agent réellement passé.
    vus = {}
    vrai_parse = fetch_feeds.feedparser.parse

    def faux_parse(url, agent=None, **kw):
        vus[url] = agent
        class Vide:
            entries = []
            status = 200
            href = url
            headers = {}
            bozo = 0
        return Vide()

    fetch_feeds.feedparser.parse = faux_parse
    try:
        for url in ("https://www.reddit.com/r/GTA6/search.rss?q=x",
                    "https://www.gamesradar.com/rss"):
            with contextlib.redirect_stdout(io.StringIO()):
                fetch_feeds.collect_feed_items(
                    {"id": "t", "name": "T", "url": url, "official": False})
    finally:
        fetch_feeds.feedparser.parse = vrai_parse

    check(vus.get("https://www.reddit.com/r/GTA6/search.rss?q=x") == honnete,
          "la requête réellement émise vers Reddit porte l'agent honnête")
    check(vus.get("https://www.gamesradar.com/rss") == fetch_feeds.USER_AGENT,
          "et celle vers une autre source porte toujours l'ancien")

    # ---- 3. Le tour de rôle ----
    def a_minuit(h):
        return datetime(2026, 9, 22, h, 0, tzinfo=timezone.utc)

    feeds = [{"id": "autre", "name": "Autre"},
             {"id": "reddit-leaks", "name": "Reddit — fuites"},
             {"id": "reddit-gta6-suivi", "name": "Reddit — suivi"}]

    tirages = []
    for h in range(24):
        pris, repos = fetch_feeds.feeds_a_interroger(feeds, a_minuit(h))
        ids = [f["id"] for f in pris]
        check("autre" in ids, "une source hors rotation part à tous les coups (h=%d)" % h)
        check(len(repos) == 1, "exactement une source Reddit au repos (h=%d)" % h)
        tirages.append(sorted(set(fetch_feeds.ROTATION_REDDIT) - repos)[0])

    check(set(tirages) == set(fetch_feeds.ROTATION_REDDIT),
          "sur 24 h, les deux sources Reddit passent")
    check(tirages.count("reddit-leaks") == tirages.count("reddit-gta6-suivi") == 12,
          "et à parts égales : %d / %d"
          % (tirages.count("reddit-leaks"), tirages.count("reddit-gta6-suivi")))
    check(all(a != b for a, b in zip(tirages, tirages[1:])),
          "jamais deux heures de suite la même : chacune revient dans l'heure")
    check(fetch_feeds.feeds_a_interroger(feeds, a_minuit(7))[1]
          == fetch_feeds.feeds_a_interroger(feeds, a_minuit(7))[1],
          "deux exécutions de la même heure font le même choix")

    # Le garde-fou : retirer une des deux ne doit pas faire taire l'autre une
    # heure sur deux. C'est le défaut qu'une rotation écrite naïvement
    # produit, et il serait silencieux — la source survivante disparaîtrait
    # sans qu'aucune alerte ne parte, puisque justement on n'alerte plus.
    seule = [{"id": "autre", "name": "Autre"},
             {"id": "reddit-leaks", "name": "Reddit — fuites"}]
    for h in range(4):
        pris, repos = fetch_feeds.feeds_a_interroger(seule, a_minuit(h))
        check(repos == set() and len(pris) == 2,
              "une seule source Reddit présente : aucune rotation (h=%d)" % h)

    # ---- 4. Un repos n'est NI une panne NI un retour ----
    repos_info = fetch_feeds.resultat_en_attente({"id": "x", "name": "Reddit — suivi"})[1]
    check(repos_info.get("non_interrogee") is True,
          "le résultat d'une source au repos est marqué comme tel")

    au_repos = {"id": "reddit-gta6-suivi", "name": "Reddit — suivi",
                "status": "en_attente"}
    check(not fetch_feeds.ne_rapporte_rien(au_repos),
          "« en attente » n'est pas comptée parmi les sources sans article")
    check("en_attente" not in fetch_feeds.STATUTS_SANS_ARTICLE,
          "et le statut est volontairement hors de STATUTS_SANS_ARTICLE")

    # L'historique des volumes : surtout pas de zéro. Un zéro empilé un
    # passage sur deux ferait voir la source « en forte baisse ».
    serie = fetch_feeds.maj_historique_entrees(
        {"reddit-gta6-suivi": {"raw_count": 0, "non_interrogee": True}},
        {"reddit-gta6-suivi": "25,25,25"})
    check(serie["reddit-gta6-suivi"] == "25,25,25",
          "un repos n'empile aucun zéro dans l'historique : %s"
          % serie["reddit-gta6-suivi"])
    apres = fetch_feeds.maj_historique_entrees(
        {"reddit-gta6-suivi": {"raw_count": 25}}, serie)
    check(apres["reddit-gta6-suivi"] == "25,25,25,25",
          "et le passage suivant empile normalement")

    # ---- 5. LE contrôle : rejouer deux jours de rotation ----
    #
    # C'est ici que la rotation casse si elle casse. Une source qu'on
    # n'interroge plus qu'une fois sur deux serait déclarée tombée au bout de
    # DEAD_SOURCE_HOURS ; pire, ses tours de repos seraient comptés comme des
    # réussites et annonceraient le RETOUR d'une source jamais rappelée. La
    # fausse bonne nouvelle est celle qui coûte le plus cher : elle clôt le
    # dossier.
    def rejoue(jours, vivante=True):
        """Deux passages par heure, comme en production."""
        silence, toutes = {}, []
        debut = datetime(2026, 9, 22, 0, 0, tzinfo=timezone.utc)
        for pas in range(jours * 24 * 2):
            quand = debut + timedelta(minutes=30 * pas)
            _, repos = fetch_feeds.feeds_a_interroger(feeds, quand)
            sante = []
            for f in feeds:
                if f["id"] in repos:
                    sante.append(dict(f, status="en_attente"))
                elif f["id"] == "reddit-gta6-suivi" and not vivante:
                    sante.append(dict(f, status="muette"))
                else:
                    sante.append(dict(f, status="ok"))
            silence, alertes = fetch_feeds.suivre_sources_muettes(
                sante, silence, quand)
            toutes.extend(alertes)
        return toutes

    calme = rejoue(2)
    check(calme == [],
          "deux jours de rotation sur des sources SAINES : aucune alerte (%s)"
          % [a.get("type") for a in calme])

    # Et la panne réelle reste détectée, malgré les tours de repos qui la
    # traversent.
    morte = rejoue(2, vivante=False)
    tombees = [a for a in morte if a["type"] == "tombee"]
    retours = [a for a in morte if a["type"] == "retour"]
    check(len(tombees) == 1,
          "une source vraiment muette est signalée une fois, malgré la rotation "
          "(%d alerte(s))" % len(tombees))
    check(tombees and tombees[0]["heures"] >= fetch_feeds.DEAD_SOURCE_HOURS,
          "et pas avant DEAD_SOURCE_HOURS : %s h"
          % (tombees[0]["heures"] if tombees else "—"))
    check(retours == [],
          "et AUCUN faux retour : un tour de repos n'est pas une réussite (%d)"
          % len(retours))

    # Le chronomètre d'une source au repos est reconduit à l'identique.
    t0 = datetime(2026, 9, 22, 12, 0, tzinfo=timezone.utc)
    avant = {"reddit-gta6-suivi": {"depuis": t0.isoformat(), "succes": 1,
                                   "alertee": False}}
    apres_repos, _ = fetch_feeds.suivre_sources_muettes(
        [{"id": "reddit-gta6-suivi", "name": "R", "status": "en_attente"}],
        avant, t0 + timedelta(hours=1))
    check(apres_repos["reddit-gta6-suivi"] == avant["reddit-gta6-suivi"],
          "le chronomètre d'une source au repos ne bouge pas d'un iota : %s"
          % apres_repos["reddit-gta6-suivi"])

def test_la_fenetre_ne_bouge_pas_dans_la_journee():
    """À corpus figé, l'heure du passage ne doit pas changer la fenêtre visée.

    LE DÉFAUT QUE CE CONTRÔLE VERROUILLE. L'ancienne mesure du débit
    rangeait les articles par âge en jours ENTIERS depuis l'instant du
    passage. L'heure avançant, les articles basculaient de seau en seau, la
    médiane sautait, et la fenêtre — débit × 30 — sautait avec elle. Relevé
    sur les 29 vrais passages du 14/10/2026, en recalculant la cible sur le
    contenu réel de l'historique à chaque commit :

        mesure par âge          3 390 → 4 830, 14 descentes, la pire de 180
        mesure par jour civil   4 170 à chaque passage, 0 descente

    Chaque descente retirait des articles ET relevait le plancher d'entrée
    — les deux viennent du même calcul — donc elle refusait aussi ce que
    les flux servaient encore. D'où les 113 revenants de la journée.

    CE CONTRÔLE SAIT ÉCHOUER : vérifié en remettant la mesure par âge, il
    rend une amplitude de 1 320 au lieu de 0.
    """
    print("\n[fenêtre] l'heure du passage ne fait pas bouger la cible")
    import feed_store
    from datetime import datetime, timedelta, timezone

    # Un corpus FIGÉ, et IRRÉGULIER d'un jour à l'autre : avec un rythme
    # parfaitement plat la médiane ne bougerait jamais et le contrôle
    # serait vert sans rien prouver — y compris avec l'ancienne mesure.
    depart = datetime(2026, 11, 10, tzinfo=feed_store.FUSEAU_MESURE)
    corpus = []
    for jour in range(1, 10):
        for n in range(100 + 10 * jour):
            quand = (depart - timedelta(days=jour)
                     + timedelta(minutes=7 * n)).astimezone(timezone.utc)
            corpus.append({"link": "https://x.test/%d-%d" % (jour, n),
                           "title": "a", "date": quand.isoformat()})

    cibles = [feed_store.taille_historique_visee(
                  corpus, (depart + timedelta(hours=h)).astimezone(timezone.utc))
              for h in range(24)]
    amplitude = max(cibles) - min(cibles)
    check(amplitude == 0,
          "à corpus figé, la cible ne bouge pas de la journée "
          "(%d → %d, amplitude %d)" % (min(cibles), max(cibles), amplitude))
    check(all(b >= a for a, b in zip(cibles, cibles[1:])),
          "et elle ne descend jamais en cours de journée — une descente "
          "élague ET relève le plancher d'entrée")

    # Le pas de minuit existe, lui, et c'est voulu : un jour révolu de plus
    # entre dans la mesure. Ce qu'on refuse, c'est qu'il tombe n'importe
    # quand dans la journée.
    veille = feed_store.taille_historique_visee(
        corpus, (depart - timedelta(hours=1)).astimezone(timezone.utc))
    check(veille != cibles[0],
          "le pas se produit bien à minuit, pas ailleurs (%d la veille au "
          "soir, %d ensuite)" % (veille, cibles[0]))

    # Et le fuseau est celui de Paris, comme la pause nocturne du robot :
    # une journée doit vouloir dire la même chose partout dans le dépôt.
    check(str(feed_store.FUSEAU_MESURE) in ("Europe/Paris", "UTC"),
          "la mesure se fait sur le fuseau de Paris, avec repli sur UTC "
          "(%s)" % feed_store.FUSEAU_MESURE)


def test_memoire_des_elagues():
    """Un article élagué puis resservi n'est pas une nouveauté.

    Mesuré le 14/10/2026 en relisant les 29 versions successives de
    docs/feed.json dans Git : 337 articles sortis de l'historique dans la
    journée, 113 revenus aux passages suivants, recomptés neufs à chaque
    retour. La cause de fond est corrigée ailleurs (le débit se mesure en
    journées civiles) ; cette mémoire tient même si la fenêtre bouge pour
    une vraie raison — une semaine creuse, une grosse source qui tombe.
    """
    print("\n[élagués] la mémoire des articles repris par leur source")
    import feed_store, os, tempfile, json as _json
    from datetime import datetime, timedelta, timezone

    t = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
    memoire = feed_store.note_elagues({}, ["https://a.test/1",
                                           "https://a.test/2"], t)
    check(set(memoire) == {"https://a.test/1", "https://a.test/2"},
          "les liens élagués sont retenus avec leur date")

    # L'oubli : au-delà du délai, l'entrée part. Sans quoi le fichier
    # enflerait à chaque passage.
    memoire["https://vieux.test/x"] = (
        t - timedelta(days=feed_store.JOURS_MEMOIRE_ELAGUES + 1)).isoformat()
    reste = feed_store.elague_memoire_elagues(memoire, t)
    check("https://vieux.test/x" not in reste and len(reste) == 2,
          "ce qui dépasse le délai est oublié (%d gardés)" % len(reste))

    # Une date illisible ne rend pas l'entrée immortelle.
    memoire["https://bancal.test/x"] = "pas une date"
    check("https://bancal.test/x" not in feed_store.elague_memoire_elagues(memoire, t),
          "une date illisible ne fait pas vivre une entrée pour toujours")

    # Le plafond, et il garde les PLUS RÉCENTS : ce sont eux qui peuvent
    # encore revenir.
    gros = {}
    for n in range(feed_store.MEMOIRE_ELAGUES_MAX + 50):
        gros["https://m.test/%d" % n] = (t - timedelta(minutes=n)).isoformat()
    coupe = feed_store.elague_memoire_elagues(gros, t)
    check(len(coupe) == feed_store.MEMOIRE_ELAGUES_MAX,
          "le plafond tient (%d)" % len(coupe))
    check("https://m.test/0" in coupe
          and "https://m.test/%d" % (feed_store.MEMOIRE_ELAGUES_MAX + 49) not in coupe,
          "et il garde les plus récemment élagués, pas les plus anciens")

    # Aller-retour sur disque, fichier abîmé compris.
    rep = tempfile.mkdtemp(prefix="elagues-")
    try:
        chemin = os.path.join(rep, "m.json")
        feed_store.ecrire_elagues_recents({"https://a.test/1": t.isoformat()},
                                          chemin, t)
        check(feed_store.lire_elagues_recents(chemin) ==
              {"https://a.test/1": t.isoformat()},
              "la mémoire se relit telle qu'elle a été écrite")
        with open(chemin, "w", encoding="utf-8") as f:
            f.write("{pas du json")
        check(feed_store.lire_elagues_recents(chemin) == {},
              "un fichier abîmé rend une mémoire vide, jamais une erreur")
        check(feed_store.lire_elagues_recents(os.path.join(rep, "absent.json")) == {},
              "un fichier absent non plus")
        # Le tri, pour que Git n'ait qu'un petit diff à chaque passage.
        feed_store.ecrire_elagues_recents({"https://z.test/": t.isoformat(),
                                           "https://a.test/": t.isoformat()},
                                          chemin, t)
        with open(chemin, encoding="utf-8") as f:
            ecrit = list(_json.load(f)["liens"])
        check(ecrit == sorted(ecrit),
              "le fichier est trié — sinon chaque passage réécrit tout dans Git")
    finally:
        import shutil; shutil.rmtree(rep, ignore_errors=True)

    # ELLE NE VIT PAS DANS docs/. Le fichier publié est lu par l'app, et
    # cette mémoire ne la regarde pas.
    check(not feed_store.MEMOIRE_ELAGUES_PATH.startswith("docs/"),
          "la mémoire n'est pas servie à l'app (%s)"
          % feed_store.MEMOIRE_ELAGUES_PATH)

    # Et le robot s'en sert. Éprouvé sur le COMPORTEMENT, plus sur le texte
    # de main() : la mécanique est sortie dans reprend_les_revenants, donc
    # elle s'appelle. Deux assertions sur le source en moins (point 4.6).
    import fetch_feeds
    neuf = {"link": "https://neuf.test/a", "source": "Rockstar Games (officiel EN)"}
    revenu = {"link": "https://revenu.test/b", "source": "Rockstar Games (officiel EN)"}
    nouveautes = [neuf, revenu]
    # L'identifiant vient de FEEDS_PAR_NOM, pas d'un nom inventé ici :
    # c'est lui que la fonction consulte.
    fid = fetch_feeds.FEEDS_PAR_NOM["Rockstar Games (officiel EN)"]
    comptes = {fid: 2}
    combien = fetch_feeds.reprend_les_revenants(
        nouveautes, {"https://revenu.test/b": "2026-10-02T08:00:00+00:00"}, comptes)
    check(combien == 1 and nouveautes == [neuf],
          "un revenant perd son statut de nouveauté, pas sa place dans "
          "l'historique")
    check(comptes[fid] == 1,
          "et le compte par source suit, sinon la somme contredirait le total")
    # Le compte d'une source ne descend jamais sous zéro.
    zero = {fid: 0}
    fetch_feeds.reprend_les_revenants(
        [dict(revenu)], {"https://revenu.test/b": "2026-10-02T08:00:00+00:00"}, zero)
    check(zero[fid] == 0, "un compte déjà à zéro ne passe pas en négatif")

    # Le fichier doit survivre au workflow : commité, et remis après un
    # reset de conflit — même traitement que le cache de décodage.
    wf = open(".github/workflows/update-feeds.yml", encoding="utf-8").read()
    check(wf.count(feed_store.MEMOIRE_ELAGUES_PATH) >= 4,
          "le workflow le commite et le préserve après un conflit (%d mentions)"
          % wf.count(feed_store.MEMOIRE_ELAGUES_PATH))


def test_les_constantes_citees_sont_les_bonnes():
    """Une constante écrite « NOM = valeur » dans la doc dit la vraie valeur.

    Deuxième visage de la dérive documentaire, trouvé le 14/10/2026 :
    `RESTE-A-FAIRE.md` annonçait encore un plafond de notifications de 5,
    au présent, dans la phrase qui décrit le risque de novembre — alors
    que la première répétition l'avait porté à 10. Le contrôle de la
    fenêtre d'historique, écrit le matin même, ne regardait que le README
    et que deux grandeurs.

    Celui-ci est général : partout où la documentation écrit une constante
    AVEC sa valeur, la valeur doit être celle du code. Les mentions sans
    valeur (« `NOTIFS_OFFICIELLES_MAX` plafonne les notifications ») ne
    sont pas concernées — elles ne peuvent pas mentir.
    """
    print("\n[doc] les constantes citées avec leur valeur disent la vraie")
    import re, importlib

    valeurs = {}
    for module in ("feed_store", "fetch_feeds", "discord_notify"):
        mod = importlib.import_module(module)
        for nom in dir(mod):
            if re.fullmatch(r"[A-Z][A-Z0-9_]{3,}", nom):
                v = getattr(mod, nom)
                if isinstance(v, int) and not isinstance(v, bool):
                    valeurs.setdefault(nom, v)

    ecarts = []
    for fichier in ("README.md", "JOURNAL.md", "RESTE-A-FAIRE.md"):
        texte = open(fichier, encoding="utf-8").read()
        for m in re.finditer(r"`([A-Z][A-Z0-9_]{3,})\s*=\s*([\d\u202f ]+)`", texte):
            nom, dit = m.group(1), m.group(2).replace("\u202f", "").replace(" ", "")
            if nom in valeurs and dit.isdigit() and int(dit) != valeurs[nom]:
                ecarts.append("%s : %s dit %s, le code dit %s"
                              % (fichier, nom, dit, valeurs[nom]))
    check(not ecarts,
          "aucune constante citée avec une valeur périmée (%s)"
          % (ecarts or "aucune"))

    # Le contrôle doit avoir de quoi mordre : s'il ne trouve aucune
    # constante citée avec sa valeur, il passerait au vert sans rien lire.
    citees = sum(len(re.findall(r"`[A-Z][A-Z0-9_]{3,}\s*=\s*[\d\u202f ]+`",
                                open(f, encoding="utf-8").read()))
                 for f in ("README.md", "JOURNAL.md", "RESTE-A-FAIRE.md"))
    check(citees >= 5,
          "et il en lit vraiment (%d constantes citées avec leur valeur)" % citees)


def test_readme_dit_la_vraie_fenetre():
    """La fenêtre annoncée dans le README est celle du code.

    Le 14/10/2026, trois chiffres de la rubrique « Limites connues et
    assumées » dataient d'un réglage abandonné : une profondeur de quinze
    jours quand le code en garde trente, un plafond de quatre mille quand
    il vaut douze mille, et un poids de fichier d'avant l'été. C'est la
    rubrique qu'un lecteur croit le plus, et rien ne la vérifiait.

    Le point 4.8 de l'audit avait déjà nommé la dérive documentaire. La
    nommer ne suffit pas : il faut une mesure qui échoue.
    """
    print("\n[doc] le README annonce la vraie fenêtre d'historique")
    import re, feed_store
    readme = open("README.md", encoding="utf-8").read()
    # Les nombres français s'écrivent avec une espace (fine ou normale).
    def nombres(motif):
        return [int(m.group(1).replace("\u202f", "").replace(" ", ""))
                for m in re.finditer(motif, readme)]

    jours = nombres(r"profondeur de ([\d\u202f ]+) jours")
    check(jours, "le README annonce une profondeur d'historique")
    faux = [j for j in jours if j != feed_store.MAX_HISTORY_DAYS]
    check(not faux,
          "et c'est celle du code (%d jours ; le README dit aussi %s)"
          % (feed_store.MAX_HISTORY_DAYS, faux or "rien d'autre"))

    bornes = [(int(a.replace("\u202f", "").replace(" ", "")),
               int(b.replace("\u202f", "").replace(" ", "")))
              for a, b in re.findall(
                  r"bornée entre ([\d\u202f ]+) et ([\d\u202f ]+)\s*\n?\s*articles",
                  readme)]
    check(bornes, "le README annonce les bornes de l'historique")
    mauvaises = [b for b in bornes
                 if b != (feed_store.MIN_HISTORY_SIZE, feed_store.MAX_HISTORY_SIZE)]
    check(not mauvaises,
          "et ce sont celles du code (%d et %d ; le README dit aussi %s)"
          % (feed_store.MIN_HISTORY_SIZE, feed_store.MAX_HISTORY_SIZE,
             mauvaises or "rien d'autre"))


def test_discord_ne_fait_jamais_echouer_le_passage():
    """Le canal Discord ne doit pas emporter le canal push avec lui.

    Les deux canaux sont réputés indépendants — c'est la raison d'être du
    second, puisque taper une notification Discord ouvre Discord et jamais
    l'article. Mais l'étape push est conditionnée à la réussite de l'étape
    Discord dans le workflow : un plantage de la première emportait
    silencieusement la seconde, le jour où elle sert le plus.
    """
    print("\n[discord] un plantage n'emporte pas la notification push")
    import discord_notify, io, contextlib, os

    vrai_lire = discord_notify.lire_liste
    vrai_url = discord_notify.DISCORD_WEBHOOK_URL
    vieux_env = os.environ.get("NEW_ITEMS_FILE")
    secret = "https://discord.test/webhook/ultra-secret"
    try:
        os.environ["NEW_ITEMS_FILE"] = "/tmp/fichier-qui-nexiste-pas.json"
        discord_notify.DISCORD_WEBHOOK_URL = secret

        def explose(*a, **k):
            raise RuntimeError("illisible, et au passage " + secret)
        discord_notify.lire_liste = explose

        sortie = io.StringIO()
        with contextlib.redirect_stdout(sortie):
            code = discord_notify.main()
        texte = sortie.getvalue()
    finally:
        discord_notify.lire_liste = vrai_lire
        discord_notify.DISCORD_WEBHOOK_URL = vrai_url
        if vieux_env is None:
            os.environ.pop("NEW_ITEMS_FILE", None)
        else:
            os.environ["NEW_ITEMS_FILE"] = vieux_env

    check(code == 0,
          "une exception imprévue ne fait pas échouer l'étape (code %s)" % code)
    check("ÉCHEC NON PRÉVU" in texte,
          "mais elle est annoncée dans le journal, pas avalée en silence")
    check(secret not in texte,
          "et l'URL du webhook n'apparaît pas dans le message d'erreur")

    # Le workflow conditionne bien les étapes suivantes à la réussite de la
    # précédente : c'est ce qui rend l'enveloppe nécessaire.
    wf = open(".github/workflows/update-feeds.yml", encoding="utf-8").read()
    bloc_suivant = wf[wf.index("- name: Tableau du jour Discord"):]
    bloc_suivant = bloc_suivant[:bloc_suivant.index("run:")]
    check("if: success()" in bloc_suivant,
          "l'étape du tableau du jour dépend toujours de la réussite de l'étape "
          "d'avant — c'est la raison de l'enveloppe")


def test_recap_discord_detaille():
    print("\n[notif] le récapitulatif Discord montre les derniers articles")
    import io, json as _json, contextlib, tempfile, os as _os, shutil as _shutil
    import discord_notify, fetch_feeds, merge_feed

    # ---- 1. Séparer le titre du média ----
    #
    # Mesuré sur les 1 811 articles du fil le 22/09/2026 : 1 437 titres
    # contiennent « - », dont 1 411 dont la queue est bien un média. Les cas
    # ci-dessous sont pris tels quels dans ce corpus.
    sep = feed_store.separe_titre_et_media
    check(sep("Why isn't GTA 6 in the Golden Joystick Awards? - GamesRadar+", "Google News")
          == ("Why isn't GTA 6 in the Golden Joystick Awards?", "GamesRadar+"),
          "le nom du média en fin de titre devient le libellé de source")
    check(sep("GTA 6 delayed - ixbt.games", "Google News")[1] == "ixbt.games",
          "un domaine en minuscules est un média comme un autre")
    check(sep("Un truc - La Crème Du Gaming", "Google News")[1] == "La Crème Du Gaming",
          "un média de quatre mots passe encore")
    # Les trois garde-fous, sur de VRAIS titres du fil que la règle doit
    # laisser intacts.
    trop_long = ("GTA 6 arrive - Fiery opening statements reveal Rockstar's "
                 "culture of secrecy as tribunal")
    check(sep(trop_long, "IGN") == (trop_long, "IGN"),
          "une queue trop longue n'est pas un média : le titre reste entier")
    bavard = "Le jeu sort - and it's finally time to book that holiday"
    check(sep(bavard, "IGN") == (bavard, "IGN"),
          "une queue de plus de quatre mots non plus")
    ponctue = "GTA 6 - AN EXTENDED LOOK (UN LARGE APERÇU, NETFLIX)"
    check(sep(ponctue, "IGN") == (ponctue, "IGN"),
          "et une queue ponctuée non plus")
    check(sep("Un titre sans tiret", "VGTimes") == ("Un titre sans tiret", "VGTimes"),
          "sans tiret, la source de l'article sert de libellé")
    check(sep("", "IGN") == ("", "IGN"), "un titre vide ne casse rien")

    # ---- 2. Le choix des cinq ----
    def art(t, jour, off=False, extra=0, lien=None):
        i = {"title": t, "link": lien or ("https://ex.test/" + t.replace(" ", "-")),
             "source": "Google News (EN)", "official": off,
             "date": "2026-09-%02dT12:00:00+00:00" % jour}
        if extra:
            i["extraSources"] = [{"source": "s%d" % n} for n in range(extra)]
        return i

    lot = [art("A", 10), art("B", 14), art("C", 12), art("D", 15),
           art("E", 11), art("F", 13), art("Officiel", 9, off=True)]
    rendu = feed_store.apercus_recap(lot)
    check(feed_store.APERCU_RECAP_MAX == 5 and len(rendu) == 1 + feed_store.APERCU_RECAP_MAX,
          "on cite cinq articles au plus PAR SECTION : un officiel et cinq autres (%d)" % len(rendu))
    check(len(feed_store.apercus_recap([art("O%d" % n, n % 28 + 1, off=True) for n in range(1, 60)])) == 5
          and len([a for a in feed_store.apercus_recap(
              [art("M%d" % n, n % 28 + 1, extra=3) for n in range(1, 60)] + lot) if a["sources"] >= 4]) == 5,
          "soixante officiels : cinq cités ; soixante majeurs : cinq cités, sans chasser les autres sections")
    cinq = rendu[:5]
    check(cinq[0]["title"] == "Officiel",
          "l'officiel Rockstar passe en tête même s'il est le plus vieux")
    check([a["title"] for a in cinq[1:]] == ["D", "B", "F", "C"],
          "les autres sont les plus RÉCENTS, du plus récent au plus ancien : %s"
          % [a["title"] for a in cinq[1:]])

    # Le même article vu deux fois — une fois dans l'arriéré stocké, une fois
    # redétecté par le passage en cours — ne prend pas deux lignes.
    double = feed_store.apercus_recap([art("A", 10), art("A", 10), art("B", 14)])
    check(len(double) == 2, "un article vu deux fois ne prend qu'une ligne")

    check(feed_store.apercus_recap([]) == [], "un lot vide ne cite rien")
    check(feed_store.apercus_recap(None) == [], "un lot absent non plus")
    check(feed_store.apercus_recap([{"title": "x"}, {"link": "https://y.test"}]) == [],
          "un article sans titre ou sans lien n'est pas citable")

    # ---- 3. L'aller-retour par feed.json ----
    #
    # Un aperçu relu la nuit d'après doit être IDENTIQUE à ce qu'il était.
    # Première version : apercu_de ne lisait que extraSources, donc tout
    # aperçu stocké retombait à « 1 source » et perdait son 🔥 — précisément
    # sur le récapitulatif du matin, le seul qui lise des aperçus stockés.
    chaud = art("Sujet repris partout", 20, extra=3)
    avant = feed_store.apercu_de(chaud)
    check(avant["sources"] == 4, "un article compte sa source plus ses reprises")
    apres = feed_store.apercus_assainis(_json.loads(_json.dumps([avant])))[0]
    check(apres == avant,
          "un aperçu relu depuis feed.json est identique à ce qu'il était : %s" % apres)

    check(feed_store.apercus_assainis("pas une liste") == [],
          "un champ d'aperçus abîmé ne fait pas planter le récapitulatif")
    check(feed_store.apercus_assainis([None, 3, "x"]) == [],
          "et ses entrées aberrantes disparaissent")

    # ---- 4. La ligne affichée ----
    ligne = discord_notify.ligne_apercu(feed_store.apercu_de(
        art("Une info banale - IGN", 20)))
    check(ligne.startswith("• ") and "](<https://" in ligne and "*IGN*" in ligne,
          "une ligne ordinaire : puce, titre cliquable, média — %s" % ligne)
    check(discord_notify.ligne_apercu(apres).startswith("🔥")
          and "4 sources" in discord_notify.ligne_apercu(apres),
          "un sujet au-dessus du seuil est marqué 🔥 et dit combien de rédactions")
    check(discord_notify.ligne_apercu(feed_store.apercu_de(
        art("Annonce", 20, off=True))).startswith("⭐"),
          "une publication de Rockstar est marquée ⭐")
    check("sources" not in discord_notify.ligne_apercu(feed_store.apercu_de(art("Banal", 20))),
          "une ligne ordinaire ne dit pas « 1 sources »")

    # Le Markdown du titre est neutralisé : « *checks notes* » et « [GTA6] »
    # existent tous les deux dans le fil, et passeraient en italique ou
    # casseraient le lien qui les entoure.
    piege = discord_notify.ligne_apercu(feed_store.apercu_de(
        art("[GTA6] des *notes* et du |markdown|", 20)))
    check("\\[GTA6\\]" in piege and "\\*notes\\*" in piege,
          "crochets et astérisques sont échappés : %s" % piege)

    # Un lien qui contient une parenthèse terminerait le lien Markdown au
    # milieu et ferait déborder l'URL sur le reste de la ligne. Aucun des
    # 1 811 liens du fil n'en contient — la ligne tombe quand même en mode
    # texte plutôt que de sortir cassée.
    casse = discord_notify.ligne_apercu(feed_store.apercu_de(
        art("Titre", 20, lien="https://ex.test/a(b)")))
    check("](" not in casse and "Titre" in casse,
          "un lien impossible à écrire en Markdown donne une ligne sans lien")

    # Coupe des titres : le fil en contient déjà un de 137 caractères.
    long = discord_notify.coupe("mot " * 60)
    check(len(long) <= discord_notify.TITRE_MAX_CARACTERES + 1 and long.endswith("…"),
          "un titre trop long est coupé avec une ellipse (%d)" % len(long))
    check(discord_notify.coupe("court") == "court", "un titre court n'est pas touché")
    check(discord_notify.coupe("X" * 300).endswith("…"),
          "et un titre sans le moindre espace est coupé quand même")

    # ---- 5. Le corps du message ----
    corps = discord_notify.description_recap(cinq, total=12)
    check(corps.count("\n") >= 5, "cinq lignes plus le pied de message")
    check("+ 7 autres dans l'app" in corps,
          "et le reste du lot est annoncé : %s" % corps.splitlines()[-3:])
    check(corps.rstrip().endswith("[Ouvrir GTA6_WATCH](%s)" % discord_notify.SITE_URL),
          "le lien vers l'app reste, en dernier")
    check(discord_notify.description_recap([], 0)
          == "[Ouvrir GTA6_WATCH](%s)" % discord_notify.SITE_URL,
          "sans rien à citer, le corps redevient exactement celui d'avant")
    check("autres dans l'app" not in discord_notify.description_recap(cinq, total=5),
          "cinq articles sur cinq : pas de « + 0 autres »")

    # Discord REFUSE l'embed entier (400) au-delà de 4096 caractères, et
    # send_discord_with_retry ne retente pas une erreur définitive. Une ligne
    # en moins vaut mieux qu'un récapitulatif perdu.
    enormes = [feed_store.apercu_de(art("T%d" % n, 20, lien="https://ex.test/" + "y" * 1200))
               for n in range(5)]
    borne = discord_notify.description_recap(enormes, total=5)
    check(len(borne) <= discord_notify.DESCRIPTION_MAX_CARACTERES + 200,
          "un lot de liens démesurés reste sous la limite Discord (%d)" % len(borne))
    check("Ouvrir GTA6_WATCH" in borne, "et le lien vers l'app survit à l'élagage")

    # ---- 6. LE résultat : l'embed réellement envoyé porte les liens ----
    envoyes = []
    vrais = (discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL)
    discord_notify.send_discord_with_retry = lambda e, t, **k: envoyes.append(e) or True
    discord_notify.DISCORD_WEBHOOK_URL = "https://exemple.test/webhook"
    tmp = tempfile.mkdtemp()
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            un = art("Un vrai titre - IGN", 21)
            discord_notify.send_message([], feed_store.apercus_recap([un]), (1, 0, 1), 0,
                                        feed_store.libelle_recap([un]))
        check(len(envoyes) == 1, "toujours UN SEUL message, pas un par article")
        message = envoyes[0]
        check(message["content"] == feed_store.libelle_recap([art("Un vrai titre - IGN", 21)]),
              "la ligne d'aperçu reste MOT POUR MOT celle partagée avec le push")
        check("Un vrai titre" in message["embeds"][0]["description"]
              and "ex.test/Un-vrai-titre---IGN" in message["embeds"][0]["description"],
              "et le corps porte le titre ET son lien : %s" % message["embeds"][0]["description"])

        # ---- 7. La nuit, bout en bout : le récapitulatif de 5h cite ----
        #
        # C'est le passage qui porte le plus gros lot, et le seul dont les
        # articles ne sont plus « nouveaux » au moment où il parle. Sans les
        # aperçus stockés, c'était le seul récapitulatif sans aucun lien.
        ctot = _os.path.join(tmp, "totaux.json")
        cnew = _os.path.join(tmp, "new.json")
        with open(cnew, "w", encoding="utf-8") as f:
            _json.dump([], f)
        with open(ctot, "w", encoding="utf-8") as f:
            _json.dump({"articles": 12, "officiels": 0, "sommet": 1,
                        "apercus": [feed_store.apercu_de(art("Article de 2h du matin", 22))]}, f)
        anciens = {k: _os.environ.get(k) for k in ("NEW_ITEMS_FILE", "RECAP_TOTALS_FILE")}
        _os.environ.update(NEW_ITEMS_FILE=cnew, RECAP_TOTALS_FILE=ctot)
        try:
            envoyes.clear()
            with contextlib.redirect_stdout(io.StringIO()):
                discord_notify.main()
        finally:
            for k, v in anciens.items():
                if v is None: _os.environ.pop(k, None)
                else: _os.environ[k] = v
        check(len(envoyes) == 1, "le récapitulatif du matin part (%d)" % len(envoyes))
        check("12 nouveaux" in envoyes[0]["content"],
              "il annonce toujours les 12 de la nuit")
        check("Article de 2h du matin" in envoyes[0]["embeds"][0]["description"],
              "et il CITE un article de la nuit, qui n'est pourtant plus « nouveau » : %s"
              % envoyes[0]["embeds"][0]["description"])
    finally:
        (discord_notify.send_discord_with_retry,
         discord_notify.DISCORD_WEBHOOK_URL) = vrais
        _shutil.rmtree(tmp, ignore_errors=True)

    # ---- 8. L'empilement nocturne ----
    attente = fetch_feeds.attente_lue({})
    check(attente["apercus"] == [], "un feed sans le champ repart sans aperçu")
    check(fetch_feeds.attente_vide()["apercus"] is not fetch_feeds.attente_vide()["apercus"],
          "deux ardoises propres ne partagent PAS la même liste")
    stocke = {"attente_recap": {"articles": 3, "officiels": 0, "sommet": 1,
                                "apercus": [feed_store.apercu_de(art("Nuit 1", 20))]}}
    relu = fetch_feeds.attente_lue(stocke)
    check([a["title"] for a in relu["apercus"]] == ["Nuit 1"],
          "un arriéré sain rend ses aperçus")
    check(fetch_feeds.attente_lue({"attente_recap": {"apercus": "cassé"}})["apercus"] == [],
          "un champ d'aperçus abîmé ne fait pas échouer le passage")
    # Quatre passages nocturnes de trois articles : on n'en garde que cinq.
    empile = relu["apercus"]
    for n in range(4):
        empile = feed_store.apercus_recap(
            list(empile) + [art("N%d-%d" % (n, k), 21 + n) for k in range(3)])
    check(len(empile) == 5, "quatre passages nocturnes n'empilent jamais plus de cinq aperçus")

    # ---- 8 bis. Le report lui-même, joué pour de vrai ----
    #
    # Cette arithmétique vivait dans main(), que RIEN dans cette suite ne
    # lance : elle était donc non vérifiable, exactement comme l'était le
    # calcul de profondeur le jour où il est resté inerte sans que personne
    # ne le voie. Elle a été extraite pour être jouée ici.
    deposes = []
    def depose(t): deposes.append(t)

    def report(attente, nouveaux, nuit, promus=(), sommet=1, officiels=0):
        del deposes[:]
        with contextlib.redirect_stdout(io.StringIO()):
            suite = fetch_feeds.reporte_ou_annonce(
                attente, nouveaux, promus, officiels, sommet, nuit, depose=depose)
        return suite, list(deposes)

    # La nuit : rien n'est déposé, tout s'empile.
    nuit1, envoi = report(fetch_feeds.attente_vide(), [art("Nuit A", 20)], nuit=True)
    check(envoi == [], "un passage nocturne ne dépose rien à annoncer")
    check(nuit1["articles"] == 1 and [a["title"] for a in nuit1["apercus"]] == ["Nuit A"],
          "il met de côté le compte ET l'article à citer")
    nuit2, _ = report(nuit1, [art("Nuit B", 21)], nuit=True)
    check(nuit2["articles"] == 2
          and [a["title"] for a in nuit2["apercus"]] == ["Nuit B", "Nuit A"],
          "le passage suivant empile par-dessus, le plus récent devant : %s"
          % [a["title"] for a in nuit2["apercus"]])

    # Le matin : tout part, l'ardoise est effacée.
    matin, envoi = report(nuit2, [art("Matin", 22)], nuit=False)
    check(len(envoi) == 1, "le matin, les totaux sont déposés")
    check(envoi[0]["articles"] == 3, "ils portent la nuit ET ce passage")
    check([a["title"] for a in envoi[0]["apercus"]] == ["Matin", "Nuit B", "Nuit A"],
          "et les trois articles à citer, du plus récent au plus ancien : %s"
          % [a["title"] for a in envoi[0]["apercus"]])
    check(matin == fetch_feeds.attente_vide(),
          "après quoi l'ardoise est propre — l'arriéré n'est pas annoncé deux fois")

    # Rien de neuf, rien en attente : on se tait.
    _, envoi = report(fetch_feeds.attente_vide(), [], nuit=False)
    check(envoi == [], "un passage sans rien de neuf ne dépose rien")

    # Zéro article mais un sujet devenu majeur : le message part quand même,
    # et il peut enfin dire DE QUOI il parle.
    promu = art("Le sujet qui explose", 22, extra=3)
    _, envoi = report(fetch_feeds.attente_vide(), [], nuit=False,
                      promus=[promu], sommet=4)
    check(len(envoi) == 1 and envoi[0]["articles"] == 0,
          "une actu devenue majeure sans article neuf est quand même annoncée")
    check([a["title"] for a in envoi[0]["apercus"]] == ["Le sujet qui explose"],
          "et l'article promu est cité : c'était le seul message du robot à ne "
          "montrer aucun lien")

    # Le contrôle qui rend l'extraction honnête : main() appelle bien cette
    # fonction, plutôt que d'en garder une copie. Lu dans la table des noms du
    # code compilé, pas dans le texte source — un test qui lit du texte source
    # est déjà passé au rouge dans ce dépôt pendant qu'on RENFORÇAIT le code
    # qu'il surveillait.
    check("reporte_ou_annonce" in fetch_feeds.main.__code__.co_names,
          "main() appelle réellement le report, il n'en existe pas deux versions")

    # ---- 9. Les aperçus ne partent PAS dans le fichier que l'app télécharge ----
    tmp2 = tempfile.mkdtemp()
    try:
        chemin = _os.path.join(tmp2, "feed.json")
        data = {"items": [art("Publié", 20)],
                "attente_recap": {"articles": 1, "officiels": 0, "sommet": 1,
                                  "apercus": [feed_store.apercu_de(art("Nuit", 20))]}}
        feed_store.write_feed_pair(data, chemin)
        complet = _json.load(open(chemin, encoding="utf-8"))
        allege = _json.load(open(feed_store.recent_path_for(chemin), encoding="utf-8"))
        check(complet["attente_recap"].get("apercus"),
              "le fichier COMPLET garde les aperçus — c'est lui que le robot relit")
        check("apercus" not in allege["attente_recap"],
              "le fichier ALLÉGÉ ne les porte pas : l'app le retélécharge à chaque ouverture")
        check(allege["attente_recap"]["articles"] == 1,
              "mais il garde les compteurs, qui ne coûtent rien")
        check(data["attente_recap"].get("apercus"),
              "et l'objet d'origine n'est pas mutilé au passage — sinon l'arriéré "
              "qu'on est en train de reporter serait effacé")
    finally:
        _shutil.rmtree(tmp2, ignore_errors=True)

    # ---- 10. La fusion après conflit de push ----
    #
    # Les compteurs prennent le maximum ; les aperçus, eux, se RÉUNISSENT.
    # Prendre « le plus long des deux » ferait perdre au récapitulatif du
    # matin les articles que l'autre côté avait vus.
    fusion, _, _ = merge_feed.merge_feeds(
        {"items": [], "attente_recap": {"articles": 2, "officiels": 0, "sommet": 1,
                                        "apercus": [feed_store.apercu_de(art("Chez nous", 20))]}},
        {"items": [], "attente_recap": {"articles": 3, "officiels": 0, "sommet": 1,
                                        "apercus": [feed_store.apercu_de(art("Chez eux", 21))]}})
    titres = [a["title"] for a in fusion["attente_recap"]["apercus"]]
    check(titres == ["Chez eux", "Chez nous"],
          "la fusion réunit les aperçus des deux côtés, reclassés : %s" % titres)
    check(fusion["attente_recap"]["articles"] == 3,
          "et les compteurs prennent toujours le maximum")

def test_alerte_officielle_rockstar():
    print("\n[notif] une annonce de Rockstar a sa section à elle")
    import re, io, json as _json, contextlib, tempfile, os as _os
    import discord_notify

    officiel = {"title": "Grand Theft Auto VI: An Extended Look",
                "link": "https://www.rockstargames.com/newswire/extended-look",
                "source": "Rockstar Games (officiel EN)", "official": True}
    banal = {"title": "Une rumeur de plus", "link": "https://exemple.test/1",
             "source": "Google News (EN)", "official": False}

    # Le tri repose sur le drapeau posé par la SOURCE dans FEEDS, pas sur une
    # heuristique de contenu : c'est l'émetteur qui fait l'officialité.
    tries = feed_store.articles_officiels([banal, officiel, banal])
    check(tries == [officiel], "seuls les articles des sources officielles sont retenus")
    check(feed_store.articles_officiels([]) == [], "un lot vide ne retient rien")
    check(feed_store.articles_officiels(None) == [], "et un lot absent non plus")

    # Le récapitulatif continue de les COMPTER : il annonce un volume, la
    # section annonce un contenu. L'amputer le ferait mentir.
    libelle = feed_store.libelle_recap([officiel, banal])
    check("officiel" in libelle,
          "le récapitulatif mentionne toujours les officiels (%s)" % libelle)

    # Le mode nuit, bout en bout : on capture ce que Discord DÉCIDE d'envoyer,
    # sans réseau — la fonction d'envoi est remplacée le temps du test.
    envoyes = []
    vrai_discord = discord_notify.send_discord_with_retry
    discord_notify.send_discord_with_retry = lambda e, t, **k: envoyes.append(("discord", e)) or True
    discord_notify.DISCORD_WEBHOOK_URL = "https://exemple.test/webhook"

    tmp = tempfile.mkdtemp()
    chemin = _os.path.join(tmp, "new.json")
    with open(chemin, "w", encoding="utf-8") as f:
        _json.dump([officiel, banal], f)

    def rejoue(nuit):
        envoyes.clear()
        env = dict(NEW_ITEMS_FILE=chemin, SEULEMENT_OFFICIELS="1" if nuit else "0")
        anciens = {k: _os.environ.get(k) for k in env}
        _os.environ.update(env)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                discord_notify.main()
        finally:
            for k, v in anciens.items():
                if v is None: _os.environ.pop(k, None)
                else: _os.environ[k] = v
        return list(envoyes)

    try:
        nuit = rejoue(True)
        jour = rejoue(False)
    finally:
        discord_notify.send_discord_with_retry = vrai_discord
        import shutil; shutil.rmtree(tmp, ignore_errors=True)

    def textes(lot):
        # Un message Discord porte son texte dans `content` et ses cartes.
        return [(e.get("title", "") + " " + str(e.get("content", "")) + " "
                 + " ".join(c2.get("description", "") for c2 in e.get("embeds", ()))
                 + str(e.get("description", "")))
                for c, e in lot]

    check(len(nuit) == 1,
          "la nuit, exactement 1 envoi — l'annonce — et rien d'autre (obtenu : %d)" % len(nuit))
    check(all("Extended Look" in t for t in textes(nuit)), "et il porte le titre de l'annonce Rockstar")
    check(not any("rumeur" in t.lower() for t in textes(nuit)),
          "l'article ordinaire du même lot reste muet la nuit")

    check(len(jour) == 1,
          "le jour, UN message Discord : l'annonce et le récapitulatif dans ses "
          "sections (obtenu : %d)" % len(jour))
    check(any("nouv" in t for t in textes(jour)), "le récapitulatif part bien en journée")
    check(all("Extended Look" in t for t in textes(jour)), "et l'annonce y figure aussi")


def test_pause_nocturne():
    print("\n[workflow] le robot ne tourne pas la nuit, heure de Paris")
    import re, subprocess, tempfile, os, shutil
    brut = open(".github/workflows/update-feeds.yml", encoding="utf-8").read()

    # Lecture en TEXTE et non avec PyYAML : la CI n'installe que
    # requirements.txt, qui ne le contient pas. Un `import yaml` passerait
    # ici et ferait rougir la CI — c'est exactement ce qui a failli arriver.
    corps = brut[brut.index("    steps:"):]
    blocs = re.split(r"\n      - name: ", corps)[1:]
    etapes = []
    for b in blocs:
        nom = b.split("\n", 1)[0].strip()
        cond = re.search(r"^        if: (.+)$", b, re.M)
        etapes.append((nom, cond.group(1).strip() if cond else ""))
    parNom = dict(etapes)
    # Bloc complet indexé par NOM. Par POSITION jusqu'au 15/09/2026, et
    # c'était un piège : insérer une étape au milieu faisait échouer une
    # assertion qui n'avait rien à voir avec elle, en annonçant un défaut
    # inexistant sur « Notifier Discord ». Un test doit désigner ce qu'il
    # vérifie, pas l'endroit où il se trouvait ce jour-là.
    blocParNom = {b.split("\n", 1)[0].strip(): b for b in blocs}

    check(etapes[0][0] == "Fenêtre de veille",
          "la décision est prise AVANT tout le reste (première étape)")

    # Le passage TOURNE la nuit : depuis que les annonces officielles de
    # Rockstar doivent réveiller, on ne peut plus sauter la récupération —
    # il faut bien récupérer pour savoir s'il y en a une. C'est la
    # notification, et elle seule, qui se tait.
    for nom in ("Récupérer le dépôt", "Installer Python", "Installer les dépendances",
                "Récupérer et traiter les flux", "Publier le résultat"):
        check(parNom.get(nom, "") == "",
              "« %s » tourne aussi la nuit" % nom)

    check(parNom.get("Signaler que le robot est vivant") == "always()",
          "le signal de vie part quoi qu'il arrive")

    # Discord tourne toujours, et reçoit le drapeau qui le fait taire — sauf
    # pour Rockstar. (Les notifications push ont été retirées le 03/11/2026.)
    for nom in ("Notifier Discord",):
        check(parNom.get(nom, "") == "success()",
              "« %s » ne notifie qu'après une publication réussie" % nom)
    check("Notifier par push" not in parNom, "plus aucune étape push dans le workflow")
    for nom in ("Notifier Discord",):
        bloc = blocParNom.get(nom, "")
        check("SEULEMENT_OFFICIELS" in bloc and "steps.veille.outputs.silence" in bloc,
              "« %s » reçoit le drapeau de silence nocturne" % nom)

    # L'attente de mise en ligne s'intercale entre la publication et la
    # notification. L'ordre est tout : après le push, sinon on attend une
    # version qu'on n'a pas encore poussée ; avant la notification, sinon
    # elle ne sert à rien.
    noms = [n for n, _ in etapes]
    attente = "Attendre que la page soit réellement en ligne"
    check(attente in noms, "l'attente de mise en ligne existe")
    if attente in noms:
        check(noms.index("Publier le résultat") < noms.index(attente) < noms.index("Notifier Discord"),
              "elle s'intercale entre la publication et la notification")
        bloc = blocParNom[attente]
        check("feed-recent.json" in bloc,
              "elle interroge l'extrait que l'app charge en premier")
        check("generated_at" in bloc,
              "elle compare la VERSION servie, pas seulement que le fichier réponde")
        # Le plafond existe et l'étape sort en 0 : une mise en ligne lente
        # ne doit jamais faire perdre la notification.
        check("ATTENTE_MAX" in bloc and "exit 0" in bloc,
              "un plafond existe, et l'étape n'échoue jamais le passage")

    bloc_veille = blocs[0]
    check("TZ=Europe/Paris" in bloc_veille,
          "l'heure est calculée en Europe/Paris et non à un décalage fixe "
          "(sinon la fenêtre glisserait au changement d'heure)")
    apres_panne = bloc_veille.split("indéterminable")[1].split("exit 0")[0] \
        if "indéterminable" in bloc_veille else ""
    check("silence=false" in apres_panne,
          "un garde en panne laisse PASSER — il doit rater une pause, "
          "jamais bloquer le robot pour toujours")

    # La date de sortie est écrite à deux endroits. Elle ne doit pas diverger.
    debut_exc = re.search(r'EXCEPTION_DEBUT: "(\d{4}-\d{2}-\d{2})"', bloc_veille).group(1)
    fin_exc = re.search(r'EXCEPTION_FIN: "(\d{4}-\d{2}-\d{2})"', bloc_veille).group(1)
    app = open("docs/index.html", encoding="utf-8").read()
    sortie = re.search(r'GTA6_RELEASE = new Date\("(\d{4}-\d{2}-\d{2})', app).group(1)
    check(debut_exc <= sortie <= fin_exc,
          "la fenêtre d'exception (%s → %s) encadre la sortie annoncée par "
          "l'app (%s)" % (debut_exc, fin_exc, sortie))

    # Le bandeau « robot en retard » doit tolérer la pause, sinon il
    # s'allumerait chaque nuit pour annoncer une panne qui n'existe pas.
    # Le robot publiant désormais TOUTE la nuit, generated_at avance chaque
    # heure sans interruption : il n'y a plus d'écart nocturne à tolérer, et
    # laisser le seuil haut retarderait la détection d'une vraie panne pour
    # rien. Il était monté à 7h le temps que la pause saute les passages.
    seuil = int(re.search(r"const STALE_THRESHOLD_MS = (\d+) \* 60 \* 60 \* 1000", app).group(1))
    check(seuil <= 4,
          "le bandeau « robot en retard » est revenu à un seuil serré : %dh "
          "(la pause ne saute plus aucun passage)" % seuil)

    # Et on EXÉCUTE le garde, à des instants choisis, avec un faux `date`. Un
    # test qui lit le script sans le lancer ne prouve rien sur des
    # comparaisons de chaînes en shell.
    script_src = bloc_veille.split("        run: |\n", 1)[1]
    script = "\n".join(l[10:] if l.startswith(" " * 10) else l
                       for l in script_src.split("\n"))
    tmp = tempfile.mkdtemp()
    try:
        chemin = os.path.join(tmp, "garde.sh")
        open(chemin, "w", encoding="utf-8").write(script)
        faux = os.path.join(tmp, "bin")
        os.makedirs(faux)
        d = os.path.join(faux, "date")
        open(d, "w").write('#!/bin/bash\nexec /bin/date -d "$FAUX_INSTANT UTC" "$@"\n')
        os.chmod(d, 0o755)

        def verdict(instant, declencheur):
            sortieFic = os.path.join(tmp, "out")
            open(sortieFic, "w").close()
            env = dict(os.environ,
                       PATH=faux + os.pathsep + os.environ["PATH"],
                       FAUX_INSTANT=instant, GITHUB_OUTPUT=sortieFic,
                       DECLENCHEUR=declencheur,
                       EXCEPTION_DEBUT=debut_exc, EXCEPTION_FIN=fin_exc)
            subprocess.run(["bash", chemin], env=env, capture_output=True)
            return open(sortieFic, encoding="utf-8").read().strip()

        # Déclencheurs AUTOMATIQUES : cron-job.org (repository_dispatch) et le
        # filet de GitHub (schedule). Ce sont eux, et eux seuls, que la pause
        # concerne.
        cas = [
            ("2026-09-07 21:30", "false", "23h30 en été"),
            ("2026-09-07 22:00", "true",  "minuit pile en été"),
            ("2026-09-08 02:59", "true",  "4h59 en été"),
            ("2026-09-08 03:00", "false", "5h00 en été"),
            ("2026-11-14 23:30", "true",  "00h30 en HIVER — le décalage a changé"),
            ("2026-11-15 04:00", "false", "5h00 en hiver"),
            ("2026-11-19 02:00", "false", "nuit de la sortie : pause levée"),
            ("2026-11-21 01:00", "true",  "lendemain de la fenêtre : pause revenue"),
        ]
        for instant, attendu, libelle in cas:
            for declencheur in ("repository_dispatch", "schedule"):
                obtenu = verdict(instant, declencheur)
                check(obtenu == "silence=" + attendu,
                      "%s (%s) → %s%s" % (libelle, declencheur, "silence=" + attendu,
                                          "" if obtenu == "silence=" + attendu
                                          else "  OBTENU : " + (obtenu or "rien")))

        # UNE DEMANDE À LA MAIN PASSE TOUJOURS. Le bouton « Relancer le robot »
        # de l'app poste sur /actions/workflows/…/dispatches, donc
        # workflow_dispatch, exactement comme le bouton « Run workflow » de
        # GitHub. La pause existe pour que le robot ne réveille personne de
        # lui-même, pas pour refuser un ordre explicite.
        #
        # On balaie les VINGT-QUATRE heures, pas seulement quelques-unes :
        # c'est la garantie demandée, elle doit être vérifiée partout.
        rates = []
        for h in range(24):
            for jour, saison in (("2026-09-08", "été"), ("2026-12-08", "hiver")):
                instant = "%s %02d:30" % (jour, h)
                if verdict(instant, "workflow_dispatch") != "silence=false":
                    rates.append("%s %s" % (instant, saison))
        check(not rates,
              "un déclenchement manuel passe aux 24 heures, été comme hiver"
              + (" (bloqué à : %s)" % ", ".join(rates[:4]) if rates else ""))

        # Et le contrôle inverse : aux mêmes instants, un déclencheur
        # automatique DOIT être bloqué la nuit. Sans ça, le test ci-dessus
        # passerait tout aussi bien si la pause ne marchait plus du tout.
        bloques = sum(1 for h in range(5)
                      if verdict("2026-09-08 %02d:30" % ((h - 2) % 24), "schedule") == "silence=true")
        check(bloques == 5,
              "aux mêmes heures, l'automatique est bien mis en pause "
              "(%d/5 — sinon le test du manuel ne prouverait rien)" % bloques)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_filtres_persistants():
    print("\n[app] les filtres survivent à la fermeture de l'app")
    import re
    html = open("docs/index.html", encoding="utf-8").read()

    check('const CLE_FILTRES = "filtres-v1";' in html,
          "les filtres ont leur propre clé de stockage")

    # LE point de sécurité. saveSettings() lit les champs du panneau de
    # paramètres dans le DOM ; l'appeler depuis un clic sur un onglet
    # écraserait l'URL du backend et les mots-clés avec des champs
    # éventuellement vides. Les trois setters ne doivent JAMAIS y toucher.
    for nom in ("setTab", "setLang", "setFilter"):
        corps = re.search(r"function %s\([^)]*\)\{(.*?)\n\}" % nom, html, re.S).group(1)
        check("sauvegardeFiltres()" in corps,
              "%s sauvegarde les filtres" % nom)
        check("saveSettings" not in corps,
              "%s ne touche PAS à saveSettings (il écraserait l'URL du backend)" % nom)
        check("silencieux" in corps,
              "%s sait poser l'état sans redessiner (restauration en un seul rendu)" % nom)

    corps = re.search(r"async function loadState\(\)\{(.*?)\n\}", html, re.S).group(1)
    check("restaureFiltres()" in corps, "loadState restaure les filtres")
    check(corps.index("restaureFiltres()") < corps.index("applyFilters()"),
          "et il les restaure AVANT de dessiner le fil")

    # Les deux exclusions volontaires.
    etats = re.search(r"const ETATS_MEMORISES = \[([^\]]*)\]", html).group(1)
    check('"new"' not in etats,
          "« Nouveaux » n'est pas restauré : il s'appuie sur lastNewLinks, "
          "vidé à chaque ouverture, donc il rouvrirait sur un fil vide")
    onglets = re.search(r"const ONGLETS_MEMORISES = \[([^\]]*)\]", html).group(1)
    check('"logs"' not in onglets,
          "l'onglet du journal n'est pas restauré")
    check('"all"' in etats and '"unread"' in etats,
          "mais « Tout » et « Non lus » le sont")
    for t in ('"all"', '"majeur"', '"non-rockstar"', '"rockstar"', '"rockstarmag"'):
        check(t in onglets, "onglet mémorisé : %s" % t)

    # Un détour par un état non mémorisable ne doit pas effacer le choix
    # d'avant : ouvrir le journal puis fermer l'app faisait sinon rouvrir sur
    # « Tous les articles » alors qu'on était sur « Rockstar ».
    corps = re.search(r"function sauvegardeFiltres\(\)\{(.*?)\n\}", html, re.S).group(1)
    check("ongletMemorise" in corps and "etatMemorise" in corps,
          "un détour par le journal ou par « Nouveaux » n'efface pas le choix précédent")
    check("restaurationFiltres" in corps,
          "et la restauration elle-même ne réécrit pas un état à moitié posé")

    # Rien ne doit être restauré qui ne soit pas dans les listes : une clé
    # corrompue ou écrite par une version antérieure retombe sur le défaut.
    corps = re.search(r"function restaureFiltres\(\)\{(.*?)\n\}", html, re.S).group(1)
    for liste in ("ONGLETS_MEMORISES", "LANGUES_MEMORISEES", "ETATS_MEMORISES"):
        check("%s.includes" % liste in corps,
              "restaureFiltres valide la valeur lue contre %s" % liste)
    check("try{" in corps and "catch" in corps,
          "et une clé illisible ne fait pas planter l'ouverture")

    # La recherche, elle, n'est PAS mémorisée : un mot-clé oublié dans la
    # barre filtre le fil sans qu'on s'en rende compte, bien moins
    # visiblement qu'une pastille d'onglet allumée.
    corps = re.search(r"function sauvegardeFiltres\(\)\{(.*?)\n\}", html, re.S).group(1)
    check("searchQuery" not in corps and "searchInput" not in corps,
          "le texte de recherche n'est pas mémorisé")


def test_un_passage_complet_du_robot():
    print("\n[bout en bout] main() tourne EN ENTIER, sur un faux réseau")
    import contextlib, io, json, os, tempfile
    import fetch_feeds as ff

    # POURQUOI CE CONTRÔLE EXISTE.
    #
    # main() fait 493 lignes et une complexité de 82 — trois fois la
    # fonction suivante. C'est elle qui décide de tout ce qui est publié.
    # Jusqu'au 09/10/2026, AUCUN test ne l'exécutait : deux d'entre eux
    # découpaient son texte source à partir de « def main( » et vérifiaient
    # que des chaînes s'y trouvaient. Tout ce qu'elle orchestre est bien
    # testé isolément ; l'orchestration, non.
    #
    # Un test qui lit du texte ne peut attraper ni un ordre d'opérations
    # inversé, ni une mauvaise variable passée, ni un chemin d'exception.
    # Et il casse sur un renommage anodin : le 07/10, renommer une variable
    # locale a fait tomber un contrôle alors que le comportement était
    # rigoureusement identique.
    #
    # CE QU'ON NEUTRALISE, ET RIEN D'AUTRE :
    #   - collect_feed_items : la feuille réseau. Tout le reste de
    #     fetch_all_feeds tourne pour de vrai — les files par domaine, les
    #     fils, la reprise.
    #   - fetch_missing_images : va chercher les og:image sur le web.
    #   - HOST_PAUSE : une politesse d'une seconde entre deux requêtes vers
    #     le même domaine. Il n'y a pas de serveur à ménager ici, et la
    #     garder coûtait 8,5 s par passage pour ne rien vérifier.
    #
    # Le reste — lecture du fil, réparations rétroactives, déduplication,
    # plafond, santé des sources, incidents, garde-fou de publication,
    # écriture du fil, de l'allégé, de l'archive et du cache — s'exécute.

    QUAND = "2026-10-09T10:00:00+00:00"
    INCIDENT_DEBUT = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=2)
    MOIS_INCIDENT = (INCIDENT_DEBUT + timedelta(hours=6)).strftime("%Y-%m")
    GARDE = "https://www.videogameschronicle.com/news/gta-6-bout-en-bout"
    REPRISE = "https://www.ign.com/articles/gta-6-bout-en-bout-repris"
    HORS_LANGUE = "https://www.rockstargames.com/es/newswire/article/zz/essai"
    CRYPTO = "https://www.coinbase.com/price/rich-off-gta-6"
    HIER = "https://www.kotaku.com/article-dhier"

    servi = {
        "vgc": [("GTA 6 : le grand essai de bout en bout", GARDE),
                ("Une page Rockstar en espagnol", HORS_LANGUE),
                ("RICH OFF GTA 6 price today", CRYPTO)],
        "ign": [("GTA 6 : le grand essai de bout en bout, repris", REPRISE)],
    }

    def collecte(feed, decoded_cache=None, http_state=None):
        """Ce que collect_feed_items rendrait, filtres d'entrée compris."""
        items = []
        for titre, lien in servi.get(feed["id"], []):
            if ff.page_rockstar_hors_langue(lien) or ff.page_de_cotation_crypto(lien):
                continue
            items.append({"title": titre, "link": lien, "source_link": None,
                          "date": QUAND, "source": feed["name"],
                          "official": ff.statut_officiel(lien, feed),
                          "rockstarmag": ff.statut_rockstarmag(lien, feed),
                          "specialist": feed.get("specialist_source", False),
                          "lang": feed.get("lang"), "image": None,
                          "description": ""})
        return items, {"raw_count": len(items), "not_modified": False}, []

    depart = {
        "items": [{"title": "Un article d'hier", "link": HIER,
                   "date": "2026-10-08T10:00:00+00:00", "source": "Kotaku",
                   "official": False, "rockstarmag": False, "specialist": False,
                   "lang": "en", "image": None, "description": ""}],
        # Daté d'APRÈS l'horloge réelle : le robot élague le journal à 30 jours
        # (INCIDENTS_JOURS) avec datetime.now. L'incident figé au 01/10 a
        # disparu du fil le 03/11/2026, et ce contrôle est tombé sans que rien
        # n'ait changé dans le code (constaté à la reprise du 03/11).
        "sources_incidents": [{"source": "vgc", "nom": "VGC",
                               "debut": INCIDENT_DEBUT.isoformat(),
                               "fin": (INCIDENT_DEBUT + timedelta(hours=6)).isoformat(),
                               "heures": 6.0, "alertee": True}],
        "sources_incidents_compte": {MOIS_INCIDENT: {"vgc": {"nom": "VGC", "n": 1,
                                                             "heures": 6.0}}},
    }

    def passage(rep, etat_initial=None):
        os.makedirs(os.path.join(rep, "docs"), exist_ok=True)
        if etat_initial is not None:
            with open(os.path.join(rep, "docs/feed.json"), "w", encoding="utf-8") as f:
                json.dump(etat_initial, f, ensure_ascii=False)
        cwd, c, i, p = (os.getcwd(), ff.collect_feed_items,
                        ff.fetch_missing_images, ff.HOST_PAUSE)
        os.chdir(rep)
        ff.collect_feed_items = collecte
        ff.fetch_missing_images = lambda items: None
        ff.HOST_PAUSE = 0
        try:
            with contextlib.redirect_stdout(io.StringIO()) as journal:
                ff.main()
            with open("docs/feed.json", encoding="utf-8") as f:
                return json.load(f), journal.getvalue()
        finally:
            os.chdir(cwd)
            ff.collect_feed_items, ff.fetch_missing_images, ff.HOST_PAUSE = c, i, p

    with tempfile.TemporaryDirectory() as rep:
        fil, journal = passage(rep, depart)
        liens = {i["link"] for i in fil["items"]}

        # ---- 1. le fil publié dit ce qu'il faut --------------------------
        check(HIER in liens,
              "l'article d'hier est toujours là : un passage AJOUTE, il ne "
              "republie pas ce qu'il vient de lire")
        check(HORS_LANGUE not in liens,
              "la page Rockstar en espagnol n'entre pas")
        check(CRYPTO not in liens, "ni la page de cotation crypto")

        # ---- 2. la déduplication a tourné, de bout en bout ---------------
        #
        # Les deux reprises du même sujet sont entrées par DEUX sources et
        # ressortent EN UNE. C'est ce que seul un passage complet montre :
        # merge_results parcourt FEEDS dans l'ordre, et c'est cet ordre qui
        # décide laquelle possède l'article.
        survivants = [i for i in fil["items"] if i["link"] in (GARDE, REPRISE)]
        check(len(survivants) == 1,
              "les deux reprises du même sujet n'en font qu'une (%d)" % len(survivants))
        extra = [e.get("link") for e in (survivants[0].get("extraSources") or [])]
        check(extra == [GARDE] and survivants[0]["link"] == REPRISE,
              "et la perdante survit en source supplémentaire, sans perdre son "
              "lien (%s)" % extra)

        # ---- 3. l'état cumulatif fait l'aller-retour ---------------------
        check(len(fil["sources_incidents"]) == 1
              and fil["sources_incidents"][0]["source"] == "vgc",
              "le journal des incidents lu dans `stored` est republié")
        check(fil["sources_incidents_compte"][MOIS_INCIDENT]["vgc"]["n"] == 1,
              "le compteur par source aussi — il est cumulatif, le perdre le "
              "remettrait à zéro à chaque passage")

        # ---- 4. le compteur annoncé est le vrai --------------------------
        entres = len(fil["items"]) - len(depart["items"])
        check(fil["new_this_run"] == entres,
              "new_this_run annonce exactement ce qui est entré (%d annoncés, "
              "%d entrés)" % (fil["new_this_run"], entres))
        check("compteur incohérent" not in journal,
              "et main() ne signale aucun écart de compteur")

        # ---- 5. les quatre fichiers sont écrits ENSEMBLE -----------------
        with open(os.path.join(rep, "docs/feed-recent.json"), encoding="utf-8") as f:
            allege = json.load(f)
        # Le piège documenté au README : dans l'allégé, total_articles décrit
        # le flux ENTIER, pas les lignes présentes. Le recalculer depuis
        # l'extrait donnerait une valeur fausse.
        check(allege["total_articles"] == fil["total_articles"],
              "le fichier allégé annonce le total du fichier COMPLET (%s vs %s)"
              % (allege["total_articles"], fil["total_articles"]))
        # hot_count aussi, et pas par symétrie : le README affirme depuis le
        # départ que « le test les compare donc au fichier complet » en
        # nommant les DEUX champs, alors que seul total_articles était
        # vérifié. La documentation décrivait une protection à moitié
        # existante — c'est le défaut 4.7 de l'audit, et le combler coûte
        # une ligne.
        check(allege.get("hot_count") == fil.get("hot_count"),
              "et son hot_count aussi, comme le README l'annonce (%s vs %s)"
              % (allege.get("hot_count"), fil.get("hot_count")))
        archives = os.path.join(rep, "docs/archives")
        check(os.path.exists(os.path.join(archives, "index.json")),
              "l'index de l'archive est écrit dans le même passage")
        mois = [n for n in os.listdir(archives) if n != "index.json"]
        check("2026-10.json" in mois, "et le mois courant est archivé (%s)" % sorted(mois))
        with open(os.path.join(archives, "2026-10.json"), encoding="utf-8") as f:
            arch = {i["link"] for i in json.load(f)["items"]}
        check(HORS_LANGUE not in arch and CRYPTO not in arch,
              "ce que le fil écarte n'entre pas davantage dans l'archive — "
              "elle garde par construction, c'est `exclure=` qui l'en empêche")
        check(os.path.exists(os.path.join(rep, "decode-cache.json")),
              "le cache de décodage est écrit hors de docs/")

        # ---- 6. un second passage identique n'ajoute RIEN ----------------
        #
        # L'idempotence ne se démontre qu'ici : chaque étape prise à part
        # peut être idempotente sans que leur enchaînement le soit.
        fil2, _ = passage(rep)
        check(fil2["new_this_run"] == 0,
              "un second passage sur les mêmes données n'ajoute aucun article "
              "(%d)" % fil2["new_this_run"])
        check(len(fil2["items"]) == len(fil["items"]),
              "et n'en perd aucun (%d -> %d)" % (len(fil["items"]), len(fil2["items"])))

    check(os.path.basename(os.getcwd()) == "gta6-backend",
          "le test a bien rendu le répertoire de travail d'origine")


def test_un_seul_juge_de_lactu_majeure():
    print("\n[app] « majeur » se décide à UN seul endroit")
    import re
    html = open("docs/index.html", encoding="utf-8").read()

    # POURQUOI CE CONTRÔLE EXISTE. L'onglet « Actu majeure » (09/10/2026),
    # sa pastille de non-lus et le badge 🔥 de la carte répondent à la même
    # question. Recalculés séparément — et le badge l'était, en ligne dans
    # renderCard — ils pouvaient diverger : un article avec le badge mais
    # absent de l'onglet, ou l'inverse. Les trois calculs auraient été
    # « justes » isolément, et aucun contrôle n'aurait vu l'incohérence.
    check(len(re.findall(r"function estMajeur\(", html)) == 1,
          "estMajeur est défini une seule fois")

    # Le seuil vient du backend, pas d'une constante recopiée : le jour où
    # il bougera, l'onglet, la pastille et le badge bougeront ensemble.
    corps = re.search(r"function estMajeur\(item\)\{(.*?)\n\}", html, re.S).group(1)
    check("hotThreshold" in corps,
          "et il lit hotThreshold, que le backend publie (hot_threshold)")

    for quoi, extrait in (
            ("le filtre de l'onglet",
             re.search(r"function articlesAffiches\(\)\{(.*?)\n\}", html, re.S).group(1)),
            ("la pastille",
             re.search(r"function updateTabBadges\(\)\{(.*?)\n\}", html, re.S).group(1)),
            ("le badge de la carte",
             re.search(r"function renderCard\(.*?\n\}", html, re.S).group(0))):
        # L'identifiant, pas « estMajeur( » : le filtre le passe par
        # RÉFÉRENCE (`items.filter(estMajeur)`), ce qui est la bonne
        # écriture et n'a pas de parenthèse. Première version du contrôle
        # trop stricte, elle refusait le code correct.
        import re as _re
        check(_re.search(r"\bestMajeur\b", extrait),
              "%s passe par estMajeur" % quoi)
        check(">= hotThreshold" not in extrait,
              "%s ne refait pas le calcul dans son coin" % quoi)

    # Le vocabulaire est aligné : l'onglet et le badge disent la même chose,
    # pour qu'on voie en lisant une carte pourquoi elle est dans cet onglet.
    check("ACTU MAJEURE" in html and "Actu majeure" in html,
          "le badge de la carte et l'onglet portent le même nom")


def test_icones_material():
    """Les icônes sont des Material Symbols arrondies en SVG, plus aucun emoji.

    Demandé par Antoni le 07/11/2026 (« supprime-moi les émoticônes et mets-moi
    les icônes Material Design de Google »), ce qui renverse le choix d'emojis
    du 14/09/2026. Ce contrôle remplace celui qui EXIGEAIT les emojis : il lit
    la page et vérifie qu'aucun pictogramme n'est resté, que chaque icône
    référencée existe dans le sprite, et que la coche de copie se teinte.
    """
    print("\n[app] les icônes sont des Material Symbols arrondies en SVG, sans emoji")
    import re, os
    html = open("docs/index.html", encoding="utf-8").read()

    # Sans les commentaires : ils racontent l'histoire, et citent des emojis.
    code = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    code = re.sub(r"/\*.*?\*/", "", code, flags=re.S)
    code = "\n".join(re.sub(r"(^|(?<=\s))//.*$", "", ligne) for ligne in code.split("\n"))

    pictos = re.findall(
        "[\U0001F300-\U0001FAFF\u2699\u2139\u26A0\u2705\u21A9\u2605\u2606\u2715\u2713\u25B8\u25BE\u2193\u2B50]\ufe0f?",
        code)
    check(not pictos,
          "plus aucun emoji ni pictogramme dans la page, hors commentaires (%s)"
          % (sorted(set(pictos)) or "aucun"))

    symboles = set(re.findall(r'<symbol id="i-([a-z_]+)"', html))
    utilises = set(re.findall(r'href="#i-([a-z_]+)"', code)) | set(re.findall(r'\bic\("([a-z_]+)"\)', code))
    check(symboles and not (utilises - symboles),
          "chaque icône utilisée existe dans le sprite (%d symboles ; manquantes : %s)"
          % (len(symboles), sorted(utilises - symboles) or "aucune"))
    check(not (symboles - utilises),
          "et le sprite ne porte aucune icône inutilisée (%s)" % (sorted(symboles - utilises) or "aucune"))

    # Les Material Symbols se dessinent dans « 0 -960 960 960 », les anciennes Material Icons dans « 0 0 24 24 » : ce cadre
    # dit d'un coup d'œil si une icône de l'ancien jeu est revenue au milieu des autres (règle commune « Design »).
    cadres = dict(re.findall(r'<symbol id="i-([a-z_]+)" viewBox="([^"]+)"', html))
    anciens = sorted(n for n, c in cadres.items() if c != "0 -960 960 960")
    check(cadres and not anciens, "toutes viennent des Material Symbols (de l'ancien jeu : %s)" % (anciens or "aucune"))

    roles = {"settings": "réglages", "bar_chart": "statistiques", "local_fire_department": "actu majeure", "info": "informations",
             "visibility": "aperçu", "visibility_off": "spoiler", "link": "copier le lien",
             "translate": "traduire", "check_circle": "marquer lu", "undo": "marquer non lu",
             "star": "mis de côté", "star_border": "mis de côté (vide)", "close": "fermer",
             "check": "copié", "arrow_downward": "reprendre la lecture", "warning": "alerte",
             "bedtime": "dodos", "article": "fil", "refresh": "actualiser",
             "play_circle": "relancer le robot"}
    absents = [r for n, r in roles.items() if n not in utilises]
    check(not absents, "chaque rôle a son icône Material (absents : %s)" % (absents or "aucun"))

    check(re.search(r"\.ic\{[^}]*fill:currentColor", html) is not None
          and re.search(r"\.chevron[^{]*\{[^}]*mask:", html, re.S) is not None,
          "les icônes et la flèche des repliables prennent la couleur du texte")

    bloc = re.search(r"function copyLink\([^)]*\)\{(.*?)\n\}", html, re.S).group(1)
    check('ic("check")' in bloc and 'classList.add("done")' in bloc,
          "la confirmation de copie est la coche Material, teintée par la classe done")
    regle = re.search(r"\.card-mark\.done\{([^}]*)\}", html).group(1)
    check("color:" in regle,
          "et la règle .card-mark.done la teinte en vert, ce qu'un emoji ne permettait pas")

    check(os.path.exists("LICENSE-material-icons") and "Apache-2.0" in html,
          "la licence Apache-2.0 des icônes est dans le dépôt et citée dans la page")

    # Ce qui n'a rien à voir avec les emojis et reste vrai : le thème.
    entete = html[html.index('<header class="console">'):html.index("</header>")]
    check("toggleTheme" not in entete and 'id="themeBtn"' not in entete,
          "l'entête ne porte pas de bouton de thème — choix du 23/09/2026")
    check('id="themeSystemBtn"' in html and 'id="themeLightBtn"' in html
          and 'id="themeDarkBtn"' in html,
          "et le thème reste réglable : son sélecteur à trois modes est dans ⚙️")


def test_barre_du_bas_et_entete():
    """Barre du bas (choix C) et entête à tuile de compteur (choix H2), 07/11/2026."""
    print("\n[app] barre du bas, tuile du compteur, Journal dans Statistiques")
    import re
    html = resoudre_polices(open("docs/index.html", encoding="utf-8").read())
    code = re.sub(r"<!--.*?-->", "", html, flags=re.S)

    barre = re.search(r'<nav class="barre-bas"[^>]*>(.*?)</nav>', code, re.S)
    check(barre is not None, "une barre de navigation du bas existe")
    ids = re.findall(r'<button[^>]*id="([a-zA-Z]+)"', barre.group(1))
    check(ids == ["navFil", "statsBtn", "navReglages"],
          "elle a trois entrées dans l'ordre Fil, Stats, Réglages (%s)" % ids)
    check("navCompteur" not in code and "i-timer" not in barre.group(1),
          "le compteur n'est plus dans la barre : on l'ouvre en touchant la tuile de l'entête")
    check('id="countdown"' in code and 'onclick="ouvreCompteur()"' in code,
          "et cette tuile ouvre toujours le détail du compteur")
    entete = code[code.index('<header class="console">'):code.index("</header>")]
    check("openSettings()" not in entete and "setTab('stats')" not in entete
          and "setTab('logs')" not in entete,
          "l'entête ne porte plus ni Paramètres, ni Statistiques, ni Journal")
    check('id="refreshBtn"' in entete and 'onclick="checkNow(true)"' in entete
          and ">Actualiser</button>" not in entete,
          "« Actualiser » est l'icône ↻ de l'entête, plus un grand bouton")
    haut = entete[entete.index('class="header-haut"'):entete.index('class="tuile-compteur"')]
    tuile = entete[entete.index('class="tuile-compteur"'):]
    check('id="modeIndicator"' in haut and 'id="triggerRunBtn"' in haut and 'id="refreshBtn"' in haut,
          "la rangée du haut porte la pastille « Backend », « Relancer le robot » et le ↻")
    check('id="countdown"' in tuile and 'class="compteur-sous"' in tuile and 'class="cd-t"' not in tuile,
          "la tuile de l'en-tête porte le bouton des tuiles et son libellé (les cases viennent de la fonction commune)")
    check("compteurGros" not in code and "compteur-gros" not in code,
          "le gros chiffre unique de la version précédente a disparu")
    check("Relancer le robot</button>" not in haut and 'aria-label="Relancer le robot"' in haut,
          "« Relancer le robot » est une icône nommée, pas un bouton à libellé")
    # La pastille perd son mot sur petit écran, et reste un point.
    check('.header-haut .mode-indicator .mi-mot{display:none;}' in html
          and 'min-width:360px' in html and 'body:not(.a-jeton)' in html and 'min-width:430px' in html,
          "la pastille « Backend » est un point seul sur petit écran (mot dès 360 px sans jeton, 430 px avec)")
    check('classList.toggle("a-jeton"' in html, "et la présence d'un jeton est lue par la mise en page")

    # La fenêtre du compteur (07/11/2026) : centrée, quatre coins arrondis, barre rectangulaire.
    regle = re.search(r"#compteurOverlay\{([^}]*)\}", html).group(1)
    check("align-items:center" in regle, "la fenêtre du compteur est centrée en hauteur")
    regle = re.search(r"#compteurOverlay \.sheet-panel\{([^}]*)\}", html).group(1)
    check("border-radius:var(--r-md)" in regle and "border:1px solid" in regle,
          "et arrondie sur ses quatre coins, avec un bord en bas")
    regle = re.search(r"\.compteur-barre\{([^}]*)\}", html).group(1)
    check("border-radius:0" in regle and "border:1px solid" in regle,
          "la barre de progression est rectangulaire, avec un contour qui montre la part restante")

    # Les quatre équivalences du bas de la fenêtre : cartes à icônes Material (choix d'Antoni, sur cinq maquettes).
    ie = html[html.index("const ICONES_EQUIV = {"):]
    ie = ie[:ie.index("};")]
    check(all('ic("%s")' % n in ie for n in ("calendar_today", "schedule", "hourglass_top", "timer")),
          "les équivalences ont leurs quatre icônes Material : jours, heures, minutes, secondes")
    regle = re.search(r"\.compteur-tuiles\.equiv > div\{([^}]*)\}", html).group(1)
    check("border-left:3px solid var(--c-bord)" in regle and "border-radius:var(--r-sm)" in regle,
          "chaque équivalence est une carte à filet d'accent")
    check(re.search(r"\.compteur-tuiles\.equiv b\.long\{font-size:15px;\}", html) is not None,
          "et un total de neuf signes ou plus passe en corps réduit")

    # La LIGNE RÉDUITE (choix d'Antoni, 07/11/2026).
    bh = re.search(r'<div class="barre-haut" id="barreHaut">(.*?)\n</div>', code, re.S)
    check(bh is not None and 'id="cbCompteur"' in bh.group(1) and "bh-point" in bh.group(1),
          "une ligne réduite porte le titre, un point et le compteur")
    regle = re.search(r"\.barre-haut\{([^}]*)\}", html).group(1)
    # 18/11/2026 : collée au bord (la carte flottante de la PR H laissait une marge où le contenu passait), haute de 52 px + la zone système, cachée tant que l'entête est en vue.
    check("position:fixed" in regle and "top:0; left:0; right:0" in regle and "grid-template-rows:52px auto" in regle and "padding:env(safe-area-inset-top, 0px)" in regle
          and "visibility:hidden" in regle,
          "elle est fixe en haut, collée au bord, première ligne de 52 px plus la zone système, et cachée (visibility) tant que l'entête est en vue")
    check("body:has(#modeIndicator.backend) .bh-point{display:inline-block;}" in html,
          "son point vert n'apparaît qu'en mode backend GitHub")
    check("body.bh-visible .panneau-tabs{top:calc(52px + env(safe-area-inset-top, 0px));}" in html
          and re.search(r"\.bh-jour\{[^}]*grid-column:1 / -1[^}]*height:32px[^}]*border-top:1px solid var\(--c-bord\)", html) is not None
          and 'id="bhJour"' in html and "function majBhJour()" in html and "position:relative;   /* plus collant" in html,
          "le jour en cours est la deuxième ligne de la barre (32 px, trait à la couleur de l'onglet), les titres de jour ne sont plus collants, les rubriques des Réglages se collent sous la ligne")
    corps = html[html.index("function brancheBarreHaute("):]
    corps = corps[:corps.index("\n}")]
    check("IntersectionObserver" in corps and '"-52px 0px 0px 0px"' in corps,
          "elle apparaît par un observateur : dès que l'entête passe sous les 52 px")

    # Les pastilles d'erreur ont suivi leurs boutons.
    check(barre.group(1).count("badgeLogs") == 1 and barre.group(1).count("settingsErrorBadge") == 1,
          "les pastilles d'erreur sont sur Statistiques et sur Réglages")

    # Le Journal n'a plus de bouton d'entête : il est dans Statistiques › Robot.
    corps = html[html.index("function renderStatsRobot("):]
    corps = corps[:corps.index("\n}")]
    check('onclick="setTab(\'logs\')"' in corps,
          "Statistiques › Robot ouvre le Journal des passages")
    # Dans Statistiques et le Journal, plus d'onglets du fil ni de ligne de comptage.
    regle = re.search(r"body\.vue-detail \.tab-row, body\.vue-detail \.feed-count\{([^}]*)\}", html)
    corps_tab = html[html.index("function setTab("):]
    corps_tab = corps_tab[:corps_tab.index("\n}")]
    check(regle is not None and "display:none" in regle.group(1)
          and 'classList.toggle("vue-detail", estVue)' in corps_tab,
          "dans Statistiques et le Journal, les onglets du fil et la ligne de comptage sont masqués")
    fn = html[html.index("function retourFil("):]
    fn = fn[:fn.index("\n}")]
    check("setTab(dernierOngletFil" in fn, "« Fil » revient au dernier onglet de filtre choisi")

    # QUATRE TUILES (07/11/2026), et une ligne réduite à précision croissante.
    fn = html[html.index("function updateCountdown("):]
    fn = fn[:fn.index("\n// Une durée en millisecondes")]
    sans_commentaires = re.sub(r"^\s*//.*$", "", fn, flags=re.M)
    check("Sortie dans" not in sans_commentaires and "C'EST BIENT" not in sans_commentaires,
          "l'ancien texte « Sortie dans … » et la phrase « C'EST BIENTÔT » ont disparu")
    check('palier === "final") compact = `${p2(t.h)}:${p2(t.m)}:${p2(t.s)}`' in fn
          and '`${t.j}j ${p2(t.h)}h ${p2(t.m)}m`' in fn and '`${t.j}j ${p2(t.h)}h`' in fn,
          "la ligne réduite compte en HH:MM:SS le dernier jour, en j-h-min sous sept jours, en j-h au-delà")
    ca = html[html.index("function compactApres("):]
    ca = ca[:ca.index("\n}")]
    check('"SORTI !"' in ca and '"+" + d.j + " j"' in ca and '" mois"' in ca and '" ans"' in ca
          and '"avant la sortie"' in fn and '"depuis la sortie"' in fn and "decoupeApres(GTA6_RELEASE, now)" in fn,
          "après la sortie : « +3 j », « +1 mois 3 j », « +1 an 2 mois », et le libellé sous les tuiles change avec")
    da = html[html.index("function decoupeApres("):]
    da = da[:da.index("\n}")]
    check('["a", "M", "j", "h", "m", "s"]' in da and '["M", "j", "h", "m", "s"]' in da and '["j", "h", "m", "s"]' in da,
          "les mois puis les années s'ajoutent aux tuiles seulement quand il y en a besoin")
    check("function ajouteUnMois(" in html and "Math.min(quantieme, dernier)" in html,
          "les mois sont civils, et le 31 janvier + 1 mois ne déborde pas sur mars")
    check('(avant ? htmlAgenda(maintenant) : "")' in html,
          "l'agenda est caché après la sortie : son code reste, il n'est plus affiché")
    check('Barre remplie depuis l\'annonce du jeu, le 4/02/22</p>' in html and "Sortie ${avant" not in html
          and 'Temps écoulé depuis la sortie du jeu, le 19/11/26</p>' in html,
          "la note du panneau est courte : d'où part la barre avant la sortie, ce que compte le compteur après")
    pc = html[html.index("function majPanneauCompteur("):]
    check("const barre = avant" in pc and "+ barre" in pc and ": \"\";" in pc,
          "après la sortie, il n'y a plus de barre de progression dans la fenêtre")
    ec = html[html.index("function ecritCompteur("):]
    ec = ec[:ec.index("\n}")]
    check('for(const u of cles)' in ec and 'htmlTuilesCompteur(cles)' in ec
          and 'tuile.classList.toggle("zero", t[u] === 0)' in ec,
          "les tuiles sont écrites depuis le jeu choisi, celle des jours (et des mois) est grisée à 00")

    # LES JUMEAUX (Antoni, 07/11/2026) : le compteur de l'en-tête et celui de la fenêtre ne
    # peuvent pas diverger, parce qu'ils partagent TOUT : balisage, écriture, instant, style.
    check("function htmlTuilesCompteur(" in html and "function htmlBlocCompteur(" in html,
          "une seule fonction de balisage fournit les tuiles")
    check(html.count('<span class="cd-t"') == 1,
          "et le balisage d'une tuile n'est écrit qu'à UN endroit")
    hb = html[html.index("function htmlBlocCompteur("):]
    hb = hb[:hb.index("\n}")]
    check("htmlTuilesCompteur()" in hb and 'class="countdown"' in hb,
          "la fenêtre du compteur reprend ce balisage et la classe « countdown » de l'en-tête")
    check('document.getElementById("countdown").innerHTML = htmlTuilesCompteur();' in html,
          "l'en-tête reçoit ses tuiles de la même fonction")
    check('document.querySelectorAll(".tuile-compteur .countdown")' in ec,
          "l'écriture vise TOUS les compteurs d'un coup, avec le même instant")
    pc = html[html.index("function majPanneauCompteur("):]
    pc = pc[:pc.index("\n}\n")]
    check("htmlBlocCompteur()" in pc and pc.rstrip().endswith("updateCountdown();"),
          "le panneau pose ses tuiles vides puis les remplit par le MÊME appel que l'en-tête")
    check("UNITES_COMPTEUR" not in html and "function tuilesDecoupe(" not in html and "function phraseDecoupe(" not in html,
          "plus de seconde implémentation du découpage en tuiles")
    # Plus de surligneur en thème clair (07/11/2026) : le texte reste fluo, cerné d'un trait sombre.
    for pal in ("soon", "urgent", "final"):
        regle = re.search(r'html\[data-theme="light"\] \.countdown\.%s\{([^}]*)\}' % pal, html).group(1)
        check("background" not in regle and "outline" not in regle and "var(--compte-%s)" % pal in regle,
              "en clair, le palier « %s » est le texte fluo, sans fond ni contour" % pal)
    trait = re.search(r'html\[data-theme="light"\] \.countdown\.soon, [^{]*\{([^}]*)\}', html).group(1)
    check("-webkit-text-stroke:" in trait and "var(--compte-encre)" in trait and "paint-order:stroke fill" in trait,
          "le trait sombre (--compte-encre) cerne le fluo, derrière le remplissage")
    check('g.setAttribute("aria-label", n)' in ec,
          "le bouton, dont le contenu est fait de chiffres nus, a un nom accessible qui dit ce qu'il compte")


def test_contraste_des_deux_themes():
    print("\n[app] les deux thèmes tiennent le contraste WCAG AA")
    import re
    html = open("docs/index.html", encoding="utf-8").read()

    def jetons(motif):
        bloc = re.search(motif + r"\s*\{([^}]*)\}", html, re.S)
        return dict(re.findall(r"--([\w-]+)\s*:\s*(#[0-9a-fA-F]{3,8})\s*;", bloc.group(1)))

    sombre = jetons(r"\n  :root")
    clair = jetons(r'html\[data-theme="light"\]')
    check(len(sombre) >= 8 and len(clair) >= 8,
          "les deux jeux de jetons sont lus (%d sombre, %d clair)" % (len(sombre), len(clair)))

    # Le seuil de WCAG AA pour du texte courant. Ces couleurs ne décorent pas :
    # --warn dit qu'une source est tombée, --ok que le backend répond, --accent
    # porte le compte à rebours et les libellés de jour.
    SEUIL = 4.5
    for nom, jeu in (("sombre", sombre), ("clair", clair)):
        for jeton in ("text", "text-dim", "accent", "ok", "warn", "danger"):
            if jeton not in jeu:
                continue
            # Contre les trois fonds où ces jetons servent réellement. Ne
            # mesurer que --bg laissait passer les pastilles d'onglet, à
            # 4,47 sur --bg-elevated alors qu'elles tenaient 4,64 sur --bg.
            for fond in ("bg", "bg-panel", "bg-elevated"):
                if fond not in jeu:
                    continue
                r = _contraste(jeu[jeton], jeu[fond])
                check(r >= SEUIL,
                      "%s : --%s sur --%s = %.2f:1" % (nom, jeton, fond, r))

    # Le piège qui a coûté le plus cher : un aplat --accent portant du texte
    # écrit en dur. Le blanc tombait à 2,14:1 sur le bleu clair du thème
    # sombre — sur le bouton le plus utilisé de l'app.
    for nom, jeu in (("sombre", sombre), ("clair", clair)):
        r = _contraste(jeu["accent-contrast"], jeu["accent"])
        check(r >= SEUIL,
              "%s : --accent-contrast sur --accent = %.2f:1" % (nom, r))

    # Et la garde qui empêche le retour du problème : aucune couleur de texte
    # écrite en dur SUR UN JETON. Un jeton se corrige par thème, pas un #fff.
    #
    # La première version de ce test cherchait la chaîne « color:#ffffff ».
    # Elle serait passée à côté de .tag-leak et .tag-video, qui écrivent
    # « color:#fff » — trois caractères de moins, même défaut. Une garde qui
    # ne connaît qu'une orthographe du blanc n'en est pas une.
    for forme in ("#ffffff", "#fff;", "#FFFFFF", "#FFF;", "white;"):
        for regle in re.findall(r"\{[^}]*\}", html):
            if "color:" + forme in regle.replace(" ", "") and "var(--accent)" in regle:
                check(False, "couleur de texte en dur sur un aplat --accent : %s"
                      % regle.replace("\n", " ")[:70])
    check(True, "aucune couleur de texte en dur sur un aplat de jeton")

    # Les couleurs volontairement fixes (un badge « LEAK » est rouge dans les
    # deux thèmes) échappent aux jetons, donc au contrôle par jeton ci-dessus.
    # On les mesure directement : fixe ne veut pas dire dispensé.
    # Depuis le 24/11/2026 elles sont en jetons (--tag-*, --badge-officiel) : on lit la valeur de chaque jeton pour mesurer.
    valeur = lambda nom: (re.search(r"--%s:\s*(#[0-9a-fA-F]{3,6})\b" % re.escape(nom), html) or [None, None])[1]
    fixes = [(valeur(f), valeur(t)) for f, t in
             re.findall(r"background:\s*var\(--((?:tag-[\w-]+)|badge-officiel)\)\s*;\s*color:\s*var\(--([\w-]+)\)", html)]
    check(len(fixes) >= 10 and all(f and t for f, t in fixes),
          "les paires de couleurs fixes sont trouvées, et chaque jeton a sa valeur (%d)" % len(fixes))
    fixes = [(f, t) for f, t in fixes if f and t]
    for fond, texte in fixes:
        r = _contraste(texte, fond)
        check(r >= SEUIL, "couleur fixe %s sur %s = %.2f:1" % (texte, fond, r))


def test_les_echecs_de_decodage_disent_pourquoi():
    """Le robot note la RAISON de chaque échec de décodage Google News (02/12/2026, demande d'Antoni).

    Mesuré sur 12 passages : 22 à 53 échecs pour 95 à 187 liens, et le décodeur rend le même message (« Failed to fetch data attributes »)
    pour un 429, un 5xx et une page sans signature. Sans la cause, impossible de choisir entre ralentir et ne rien faire. Le contrôle
    n'ouvre aucune connexion : un faux décodeur rejoue chaque cas, avec ses codes HTTP, et on lit les compteurs et le lien rendu.
    """
    print("\n[décodage] la raison des échecs est notée")
    import fetch_feeds
    ECHEC = {"success": False, "message": "Failed to fetch data attributes from Google News."}
    cas = (
        ("429", ECHEC, [429], "429"),
        ("5xx", ECHEC, [503], "http_5xx"),
        ("4xx", ECHEC, [403], "http_4xx"),
        ("page sans signature", ECHEC, [200], "sans_signature"),
        ("réseau", {"success": False, "message": "Request error fetching params: timeout"}, [], "reseau"),
        ("exception", None, [], "reseau"),
        ("lien invalide", {"success": False, "message": "Invalid Google News URL format."}, [], "lien_invalide"),
        ("inconnu", {"success": False, "message": "autre chose"}, [200], "autre"),
    )
    for nom, resultat, statuts, attendu in cas:
        check(fetch_feeds.cause_echec_decodage(resultat, statuts) == attendu, "%s : classé « %s »" % (nom, attendu))

    class FauxClient:
        event_hooks = {"response": []}

    class FauxDecodeur:
        scenario = None
        def __init__(self, **kw): self.client = FauxClient(); self.client.event_hooks = {"response": []}
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def decode_google_news_url(self, url, interval=None):
            resultat, statuts = FauxDecodeur.scenario
            for c in statuts:
                class R: status_code = c
                for h in self.client.event_hooks["response"]: h(R())
            if resultat is None: raise RuntimeError("boum")
            return resultat

    vrai = fetch_feeds.GoogleDecoder
    pause = fetch_feeds.DECODE_PAUSE_429
    lien = "https://news.google.com/rss/articles/CBMiXXXX?oc=5"
    fetch_feeds.GoogleDecoder = FauxDecodeur
    fetch_feeds.DECODE_PAUSE_429 = 0   # un 429 est retenté après une pause : pas de vraie attente dans la suite
    try:
        fetch_feeds.reinitialise_echecs_decodage()
        rendus = []
        for scenario in ((ECHEC, [429]), (ECHEC, [429]), (ECHEC, [200]), (None, []),
                         ({"success": True, "decoded_url": "https://exemple.fr/a"}, [200])):
            FauxDecodeur.scenario = scenario
            rendus.append(fetch_feeds.decode_google_news_link(lien))
        causes = fetch_feeds.causes_decodage()
        check(causes == {"429": 2, "reseau": 1, "sans_signature": 1},
              "quatre échecs comptés par raison, le succès n'en compte pas (%s)" % causes)
        check(rendus[:4] == [lien] * 4 and rendus[4] == "https://exemple.fr/a",
              "un échec rend toujours le lien d'origine, un succès le lien décodé")
        fetch_feeds.reinitialise_echecs_decodage()
        check(fetch_feeds.causes_decodage() == {}, "la remise à zéro du passage vide aussi les raisons")
    finally:
        fetch_feeds.GoogleDecoder = vrai
        fetch_feeds.DECODE_PAUSE_429 = pause


def test_un_429_est_retente_une_fois_et_le_debit_est_reduit():
    """Un 429 est retenté UNE fois après une pause, le reste non ; le débit vers Google est divisé par deux (03/12/2026).

    Mesuré sur les passages de 15 h, 16 h et 17 h du 02/12 : 33, 36 et 37 échecs, tous des 429, avec 4 décodages en parallèle. Le remède
    voulu par Antoni : 2 fils au lieu de 4, et une seconde tentative après pause pour les seuls 429. Sans réseau : un faux décodeur
    rejoue une suite de réponses, on compte les tentatives, les pauses demandées et les raisons notées.
    """
    print("\n[décodage] un 429 est retenté une fois, pas les autres causes")
    import fetch_feeds
    check(fetch_feeds.DECODE_WORKERS == 2, "deux décodages en parallèle au plus (il y en avait quatre : %d)" % fetch_feeds.DECODE_WORKERS)
    check(fetch_feeds.DECODE_PAUSE_429 > 0, "une pause est prévue avant la seconde tentative (%s s)" % fetch_feeds.DECODE_PAUSE_429)
    ECHEC = {"success": False, "message": "Failed to fetch data attributes from Google News."}
    OK = {"success": True, "decoded_url": "https://exemple.fr/a"}

    class FauxClient:
        pass

    class FauxDecodeur:
        suite = []
        appels = 0
        def __init__(self, **kw): self.client = FauxClient(); self.client.event_hooks = {"response": []}
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def decode_google_news_url(self, url, interval=None):
            resultat, statuts = FauxDecodeur.suite[FauxDecodeur.appels]
            FauxDecodeur.appels += 1
            for c in statuts:
                class R: status_code = c
                for h in self.client.event_hooks["response"]: h(R())
            return resultat

    vrai, pause_vraie, dormir_vrai = fetch_feeds.GoogleDecoder, fetch_feeds.DECODE_PAUSE_429, fetch_feeds.time.sleep
    pauses = []
    fetch_feeds.GoogleDecoder = FauxDecodeur
    fetch_feeds.DECODE_PAUSE_429 = 7.0
    fetch_feeds.time.sleep = lambda secondes: pauses.append(secondes)
    lien = "https://news.google.com/rss/articles/CBMiXXXX?oc=5"
    try:
        def joue(suite):
            FauxDecodeur.suite, FauxDecodeur.appels = suite, 0
            pauses.clear(); fetch_feeds.reinitialise_echecs_decodage()
            rendu = fetch_feeds.decode_google_news_link(lien)
            return rendu, FauxDecodeur.appels, list(pauses), fetch_feeds.causes_decodage()
        rendu, appels, p, causes = joue([(ECHEC, [429]), (OK, [200])])
        check(rendu == "https://exemple.fr/a" and appels == 2 and p == [7.0] and causes == {},
              "un 429 puis un succès : lien décodé, deux tentatives, une pause de 7 s, aucun échec noté (%s, %d, %s, %s)" % (rendu, appels, p, causes))
        rendu, appels, p, causes = joue([(ECHEC, [429]), (ECHEC, [429])])
        check(rendu == lien and appels == 2 and p == [7.0] and causes == {"429": 1},
              "deux 429 de suite : lien d'origine, deux tentatives seulement, UN échec noté (%s, %d, %s)" % (appels, appels, causes))
        for nom, reponse in (("page sans signature", (ECHEC, [200])), ("5xx", (ECHEC, [503])), ("lien invalide", ({"success": False, "message": "Invalid Google News URL format."}, []))):
            rendu, appels, p, causes = joue([reponse, (OK, [200])])
            check(rendu == lien and appels == 1 and p == [], "%s : pas de seconde tentative ni de pause (%d tentative(s), pauses %s)" % (nom, appels, p))
        rendu, appels, p, causes = joue([(OK, [200])])
        check(rendu == "https://exemple.fr/a" and appels == 1 and p == [], "un succès du premier coup : une tentative, aucune pause")
    finally:
        fetch_feeds.GoogleDecoder, fetch_feeds.DECODE_PAUSE_429, fetch_feeds.time.sleep = vrai, pause_vraie, dormir_vrai
        fetch_feeds.reinitialise_echecs_decodage()


def test_des_429_en_serie_arretent_le_decodage_du_passage():
    """Après une série de 429, plus aucune requête de décodage jusqu'au passage suivant (29/12/2026).

    Au passage de 23 h, 74 liens sur 74 en 429, seconde tentative comprise. Sans réseau : un faux décodeur répond selon une liste, on compte les requêtes.
    """
    print("\n[décodage] coupe-circuit après des 429 en série")
    import fetch_feeds
    seuil = getattr(fetch_feeds, "SEUIL_429_DE_SUITE", None)
    check(seuil is not None and seuil >= fetch_feeds.DECODAGE_MIN_POUR_JUGER,
          "le seuil existe et laisse assez de tentatives pour que l'alerte parte (%s)" % seuil)
    seuil = seuil or 10
    ECHEC = {"success": False, "message": "Failed to fetch data attributes from Google News."}
    OK = {"success": True, "decoded_url": "https://exemple.fr/a"}
    reponses, appels = {}, []

    class FauxClient:
        def __init__(self): self.event_hooks = {"response": []}

    class FauxDecodeur:
        def __init__(self, **kw): self.client = FauxClient()
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def decode_google_news_url(self, url, interval=None):
            appels.append(url)
            resultat, code = reponses.get(url, (ECHEC, 429))
            for h in self.client.event_hooks["response"]:
                h(type("R", (), {"status_code": code})())
            return resultat

    vrai, dormir = fetch_feeds.GoogleDecoder, fetch_feeds.time.sleep
    fetch_feeds.GoogleDecoder = FauxDecodeur
    fetch_feeds.time.sleep = lambda s: None
    lien = lambda n: "https://news.google.com/rss/articles/%s" % n
    try:
        fetch_feeds.reinitialise_echecs_decodage()
        journal = []
        fetch_feeds.predecode_links([lien(n) for n in range(74)], {}, journal)
        # Deux fils : au plus un lien déjà parti quand le seuil est atteint.
        check(len(appels) <= (seuil + 1) * 2, "74 liens en 429 : %d requêtes au lieu de 148" % len(appels))
        essayes = len(set(appels))
        check(fetch_feeds.tentatives_decodage() == essayes and fetch_feeds.echecs_decodage() == essayes,
              "seuls les liens réellement demandés sont comptés (%d tentatives, %d échecs, %d essayés)"
              % (fetch_feeds.tentatives_decodage(), fetch_feeds.echecs_decodage(), essayes))
        check(any("laissé(s) pour le passage suivant" in l for l in journal), "le journal dit combien sont sautés (%s)" % journal)

        fetch_feeds.reinitialise_echecs_decodage()
        appels.clear()
        reponses[lien("bon")] = (OK, 200)
        for n in range(seuil - 1):
            fetch_feeds.decode_google_news_link(lien(n))
        fetch_feeds.decode_google_news_link(lien("bon"))
        for n in range(seuil - 1):
            fetch_feeds.decode_google_news_link(lien(100 + n))
        check(len(set(appels)) == 2 * seuil - 1, "un succès remet la série à zéro : tous les liens sont demandés (%d)" % len(set(appels)))
        appels.clear()
        fetch_feeds.reinitialise_echecs_decodage()
        fetch_feeds.decode_google_news_link(lien("apres"))
        check(len(appels) == 2, "au passage suivant, le circuit est refermé (%d requêtes)" % len(appels))
    finally:
        fetch_feeds.GoogleDecoder, fetch_feeds.time.sleep = vrai, dormir
        fetch_feeds.reinitialise_echecs_decodage()


def test_un_seul_passage_coupe_n_alerte_pas():
    """Le coupe-circuit : pas d'alerte pour un passage, alerte au second de suite (choix d'Antoni, 29/12/2026)."""
    print("\n[décodage] un passage coupé n'alerte pas, deux de suite oui")
    import fetch_feeds as ff
    try:
        etat, alertes = ff.suit_le_decodage(10, 10, {}, coupe=True)
        check(alertes == [] and etat == {"coupe": True}, "premier passage coupé : aucune alerte, c'est noté (%s, %s)" % (etat, alertes))
        check(ff.incident_de_decodage({}, etat) == [], "et aucun incident n'est ouvert")
        e2, a2 = ff.suit_le_decodage(10, 10, etat, coupe=True)
        check(e2.get("casse") is True and [a["type"] for a in a2] == ["decodage-casse"], "second de suite : l'alerte part (%s)" % a2)
        e3, a3 = ff.suit_le_decodage(50, 1, etat)
        check(e3 == {} and a3 == [], "un passage qui décode efface la note sans rien annoncer (%s, %s)" % (e3, a3))
        e4, a4 = ff.suit_le_decodage(0, 0, etat)
        check(e4 == etat and a4 == [], "un passage sans lien neuf ne juge de rien")
        _, a5 = ff.suit_le_decodage(20, 20, {})
        check([a["type"] for a in a5] == ["decodage-casse"], "une panne sans coupe-circuit reste signalée tout de suite")
        ff.reinitialise_echecs_decodage()
        check(ff.liens_mis_en_pause() == 0, "circuit fermé : rien n'est annoncé en pause")
        ff._DECODE_429_DE_SUITE = ff.SEUIL_429_DE_SUITE
        ff._DECODE_CAUSES["429"] = 10
        ff._DECODE_SAUTES.update(str(n) for n in range(64))
        check(ff.liens_mis_en_pause() == 74, "circuit ouvert : les refusés et les repoussés (%d)" % ff.liens_mis_en_pause())
    except (TypeError, AttributeError) as e:
        check(False, "le coupe-circuit est distingué d'une panne (%s)" % e)
    finally:
        ff.reinitialise_echecs_decodage()


def test_tailles_de_texte_en_rem():
    """Plus aucune taille de texte écrite en px dans la page : des jetons en rem (03/12/2026, audit UI/UX d'Antoni).

    Avant : 135 `font-size` en px (12 valeurs distinctes) et 6 raccourcis `font:` en px. Rien ne suivait la taille de base du navigateur ni le zoom du texte. Maintenant un jeton par taille
    (`--fs-xs: .75rem`…), 1 rem = 16 px donc un rendu identique à la taille par défaut (643 textes comparés avant/après à 320, 390 et 1280 px : mêmes tailles). Le contrôle lit la page : aucun px
    de police ne reste, chaque jeton utilisé existe, et chaque jeton vaut un nombre entier de px (sinon le rendu par défaut aurait bougé).
    """
    print("\n[typographie] tailles de texte en rem, par jetons")
    import re
    html = open("docs/index.html", encoding="utf-8").read()
    restes = re.findall(r"font-size:\s*\d+(?:\.\d+)?px", html) + re.findall(r"font:\s*\d{3}\s+\d+(?:\.\d+)?px", html)
    check(not restes, "aucune taille de police en px (%d restantes : %s)" % (len(restes), restes[:3]))
    definis = {m.group(1): float(m.group(2)) for m in re.finditer(r"--fs-([a-z0-9]+):\s*([\d.]+)rem", html)}
    check(len(definis) >= 10, "les jetons de taille sont définis (%d)" % len(definis))
    utilises = set(re.findall(r"var\(--fs-([a-z0-9]+)\)", html))
    check(utilises and utilises <= set(definis), "chaque jeton utilisé existe (manquants : %s)" % sorted(utilises - set(definis)))
    check(all(abs(v * 16 - round(v * 16)) < 1e-9 for v in definis.values()), "chaque jeton vaut un nombre entier de px à 1 rem = 16 px")
    check(len({round(v * 16) for v in definis.values()}) == len(definis), "deux jetons ne valent jamais la même taille")


def test_le_decodeur_google_news_est_vraiment_la():
    """L'import du décodeur doit RÉUSSIR, pas seulement être tenté.

    LA PANNE DU 03/10/2026, ET POURQUOI CE CONTRÔLE MANQUAIT. selectolax
    1.0.0 retire son ancien moteur (« Modest ») ; googlenewsdecoder importe
    `selectolax.parser`, qui en fait partie, et déclare `selectolax>=0.4.12`
    sans borne haute. L'import a donc levé ImportError, fetch_feeds l'a
    attrapée, HAS_DECODER est passé à False, et le décodage Google News
    s'est arrêté EN SILENCE. Trois jours, 394 articles pointant vers
    news.google.com, et plus aucun article reconnu comme officiel — le
    statut officiel se décide sur le domaine du lien DÉCODÉ.

    Le repli est volontaire : sans décodeur le robot doit continuer de
    tourner. C'est pour ça que rien ne plantait. Mais aucun contrôle ne
    vérifiait que l'import PASSE, et les deux seules assertions existantes
    portent sur le TEXTE de fetch_feeds.py, pas sur le comportement.

    CE QUE ÇA A COÛTÉ, ET CE QUI L'A RÉVÉLÉ : la PR Dependabot qui remonte
    selectolax à 1.0.0 (#150) est passée VERTE sur les quatre suites, le
    décodeur cassé. Un clic de plus et la panne revenait à l'identique.
    Avec ce contrôle, elle vire au rouge toute seule.
    """
    print("\n[décodeur] googlenewsdecoder s'importe vraiment")
    import fetch_feeds

    # LE CONTRÔLE QUI COMPTE. Tout le reste de ce test est du détail à côté.
    check(fetch_feeds.HAS_DECODER is True,
          "le décodeur Google News est importable — sinon le décodage "
          "s'arrête en silence (%s)" % (fetch_feeds.DECODEUR_ABSENT or "ok"))

    # Le moteur que le décodeur utilise depuis la 0.2.2 (11/11/2026) : selectolax.lexbor.
    # L'ancien, selectolax.parser (« Modest »), est celui que la 1.0 a retiré le 03/10/2026 ;
    # on ne le teste plus, puisque plus rien ne l'importe. Le nom exact reste ici pour le
    # prochain lecteur, au lieu d'un ImportError anonyme remonté de trois niveaux.
    try:
        from selectolax.lexbor import LexborHTMLParser
        moteur = LexborHTMLParser("<b>x</b>").css_first("b") is not None
    except Exception as e:  # pragma: no cover - c'est précisément l'échec visé
        moteur = False
        print("     (%s)" % e)
    check(moteur,
          "selectolax.lexbor répond — c'est le moteur que googlenewsdecoder "
          "importe depuis la 0.2.2")

    # Et le chemin d'analyse du décodeur, exercé sans réseau : parse_signature
    # est une fonction pure qui passe par selectolax. La suite n'ouvre
    # aucune connexion, c'est sa propriété de fond, donc on ne décode pas un
    # vrai lien — on exerce l'étage qui casse.
    #
    # Import PROTÉGÉ : quand le décodeur est cassé, c'est exactement ici
    # qu'un `from googlenewsdecoder import _parse` sec lèverait et
    # emporterait les mille contrôles suivants. Un diagnostic qui plante
    # vaut moins qu'un diagnostic qui parle.
    try:
        from googlenewsdecoder import _parse
    except Exception as e:
        _parse = None
        print("     (%s)" % e)
    html = ('<c-wiz><div jscontroller="abc" data-n-a-sg="SIG123" '
            'data-n-a-ts="1760000000"></div></c-wiz>')
    check(_parse is not None
          and _parse.parse_signature(html) == ("SIG123", "1760000000"),
          "il lit la signature d'une page d'article (hors ligne, HTML en dur)")
    check(_parse is not None and _parse.article_id(
              "https://news.google.com/rss/articles/CBMiXmh0dHBz?oc=5") == "CBMiXmh0dHBz",
          "et il sait extraire l'identifiant d'un lien Google News")

    # La borne qui manque en amont, écrite ici pour qu'on la retrouve.
    # googlenewsdecoder demande selectolax>=0.4.12 SANS borne haute : c'est
    # requirements.txt qui tient la laisse, et lui seul.
    req = open("requirements.txt", encoding="utf-8").read()
    check("selectolax==" in req,
          "selectolax est épinglée à l'exact dans requirements.txt — le "
          "décodeur, lui, ne pose aucune borne haute")


def test_alerte_panne_discord():
    print("\n[alerte] une panne du robot arrive dans Discord, une fois par panne, et son retour aussi")
    import json as _json
    import alerte_panne
    import discord_notify
    from datetime import datetime, timezone

    def run(i, conclusion, cree, statut="completed"):
        return {"id": i, "status": statut, "conclusion": conclusion, "created_at": cree}
    histoire = [run(5, None, "2026-11-11T16:08:00Z", "in_progress"), run(4, "failure", "2026-11-11T16:00:00Z"),
                run(3, "success", "2026-11-11T15:00:00Z")]
    check(alerte_panne.passage_precedent(histoire, 5)["id"] == 4,
          "[alerte] le passage d'avant est le plus récent TERMINÉ (le courant, encore en cours, est exclu)")
    check(alerte_panne.passage_precedent(histoire, 4)["id"] == 3,
          "[alerte] et le passage courant lui-même n'est jamais son propre précédent")
    check(alerte_panne.passage_precedent([], 1) is None and alerte_panne.passage_precedent(None, 1) is None,
          "[alerte] pas d'historique : pas de précédent")
    ok, ko = {"conclusion": "success"}, {"conclusion": "failure"}
    check(alerte_panne.decide("echec", ok) == "echec" and alerte_panne.decide("echec", None) == "echec"
          and alerte_panne.decide("echec", {"conclusion": "cancelled"}) == "echec",
          "[alerte] premier passage rouge après un vert (ou sans historique, par prudence) : on alerte")
    check(alerte_panne.decide("echec", ko) is None,
          "[alerte] passage rouge après un rouge : silence, une seule alerte par panne")
    check(alerte_panne.decide("succes", ko) == "retour" and alerte_panne.decide("succes", ok) is None
          and alerte_panne.decide("succes", None) is None,
          "[alerte] « reparti » seulement après un vrai rouge, jamais sans preuve")

    url = "https://github.com/o/r/actions/runs/5"
    hiver = alerte_panne.message("echec", datetime(2026, 11, 11, 16, 1, tzinfo=timezone.utc), url)
    ete = alerte_panne.message("retour", datetime(2026, 7, 1, 16, 1, tzinfo=timezone.utc), url)
    essai = alerte_panne.message("essai", datetime(2026, 11, 11, 16, 1, tzinfo=timezone.utc), url)
    check("17:01" in hiver["description"] and "18:01" in ete["description"],
          "[alerte] l'heure est celle de Paris, hiver (UTC+1) et été (UTC+2)")
    check(url in hiver["description"] and url in ete["description"] and hiver["description"].count("http") == 1,
          "[alerte] chaque message porte le lien du passage, et rien d'autre")
    check("TEST" in essai["title"] and url not in essai["description"] and len({hiver["color"], ete["color"], essai["color"]}) == 3,
          "[alerte] l'essai est marqué TEST ; rouge, vert et gris sont distincts")

    # De bout en bout, sans réseau : on remplace l'envoi et la lecture de l'historique.
    envoyes = []
    secret = "https://discord.test/api/webhooks/123/SECRET-TOKEN"
    origines = (discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL, alerte_panne.lis_historique, alerte_panne.requests.get)
    env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "5", "GITHUB_TOKEN": "jeton"}
    maintenant = datetime(2026, 11, 11, 16, 1, tzinfo=timezone.utc)
    try:
        discord_notify.DISCORD_WEBHOOK_URL = secret
        discord_notify.send_discord_with_retry = lambda embed, titre, *a, **k: envoyes.append(embed) or True

        tous = []   # tout ce qui est parti pendant ce contrôle, pour chercher une fuite sur l'ensemble

        def joue(mode, hist):
            envoyes.clear()
            alerte_panne.lis_historique = lambda repo, token: hist
            code = alerte_panne.main([mode], env=env, maintenant=maintenant)
            tous.extend(envoyes)
            return code, list(envoyes)
        code, e = joue("echec", [run(4, "success", "2026-11-11T15:00:00Z")])
        check(code == 0 and len(e) == 1 and "échoué" in e[0]["title"], "[alerte] passage rouge après un vert : UN message « a échoué »")
        code, e = joue("echec", [run(4, "failure", "2026-11-11T15:00:00Z")])
        check(code == 0 and e == [], "[alerte] passage rouge après un rouge : aucun message")
        code, e = joue("succes", [run(4, "failure", "2026-11-11T15:00:00Z")])
        check(code == 0 and len(e) == 1 and "reparti" in e[0]["title"], "[alerte] passage vert après un rouge : UN message « est reparti »")
        code, e = joue("succes", [run(4, "success", "2026-11-11T15:00:00Z")])
        check(code == 0 and e == [], "[alerte] passage vert après un vert : aucun message (le cas de 99 % des passages)")
        code, e = joue("echec", None)
        check(code == 0 and len(e) == 1, "[alerte] historique illisible : un échec alerte quand même, par prudence")
        code, e = joue("succes", None)
        check(code == 0 and e == [], "[alerte] historique illisible : « reparti » n'est jamais envoyé sans preuve")
        check(len(tous) >= 3 and "SECRET-TOKEN" not in _json.dumps(tous, ensure_ascii=False) and "discord.test" not in _json.dumps(tous),
              "[alerte] l'adresse du webhook n'apparaît dans aucun des %d messages envoyés" % len(tous))
        discord_notify.DISCORD_WEBHOOK_URL = ""
        code, e = joue("echec", [run(4, "success", "2026-11-11T15:00:00Z")])
        check(code == 0 and e == [], "[alerte] sans webhook configuré : rien n'est envoyé, le programme sort sans erreur")
        discord_notify.DISCORD_WEBHOOK_URL = secret

        def plante(*a, **k):
            raise RuntimeError("réseau")
        discord_notify.send_discord_with_retry = plante
        alerte_panne.lis_historique = lambda repo, token: [run(4, "success", "2026-11-11T15:00:00Z")]
        check(alerte_panne.main(["echec"], env=env, maintenant=maintenant) == 0,
              "[alerte] un envoi qui plante ne fait jamais échouer le job")
        # La lecture de l'historique : HTTP 500 et exception réseau rendent None, un 200 rend la liste.
        alerte_panne.lis_historique = origines[2]

        class Reponse:
            def __init__(self, code, corps): self.status_code, self._c = code, corps
            def json(self): return self._c
        alerte_panne.requests.get = lambda *a, **k: Reponse(500, {})
        r500 = alerte_panne.lis_historique("o/r", "t")

        def coupe(*a, **k):
            raise OSError("réseau")
        alerte_panne.requests.get = coupe
        rexc = alerte_panne.lis_historique("o/r", "t")
        alerte_panne.requests.get = lambda *a, **k: Reponse(200, {"workflow_runs": [run(1, "success", "x")]})
        r200 = alerte_panne.lis_historique("o/r", "t")
        check(r500 is None and rexc is None and r200 == [run(1, "success", "x")],
              "[alerte] lecture de l'historique : HTTP 500 et panne réseau rendent « inconnu », 200 rend la liste")
    finally:
        (discord_notify.send_discord_with_retry, discord_notify.DISCORD_WEBHOOK_URL,
         alerte_panne.lis_historique, alerte_panne.requests.get) = origines

    wf = open(".github/workflows/update-feeds.yml", encoding="utf-8").read()
    morceaux = {}
    for bloc in wf.split("\n      - name: ")[1:]:
        morceaux[bloc.split("\n", 1)[0]] = bloc
    echec = morceaux.get("Alerter Discord (passage en échec)", "")
    retour = morceaux.get("Alerter Discord (retour à la normale)", "")
    check("if: failure()" in echec and "continue-on-error: true" in echec and "python alerte_panne.py echec" in echec,
          "[alerte] le workflow lance l'alerte de panne sur un échec, sans jamais la rendre bloquante")
    check("if: success()" in retour and "continue-on-error: true" in retour and "python alerte_panne.py succes" in retour,
          "[alerte] et l'alerte de retour sur un succès, de la même façon")
    check("secrets.DISCORD_WEBHOOK_URL" in echec and "secrets.DISCORD_WEBHOOK_URL" in retour
          and "github.token" in echec and "github.token" in retour and "\n  actions: read\n" in wf.split("jobs:")[0],
          "[alerte] le secret vient des secrets GitHub, et la lecture des passages est déclarée (actions: read)")
    tw = open(".github/workflows/test-discord.yml", encoding="utf-8").read()
    check("python alerte_panne.py --essai" in tw, "[alerte] le workflow d'essai peut envoyer l'alerte en message de TEST")


def test_readme_ne_cite_que_des_constantes_reelles():
    print("\n[doc] le README ne décrit que des constantes qui existent")
    import re, glob

    # Ce test existe à cause d'un cas réel : le README a documenté pendant
    # dix jours un DEAD_SOURCE_RUNS valant 6 « passages » alors que le code
    # compte DEAD_SOURCE_HOURS = 24 heures. Personne ne l'a vu, parce que
    # rien ne reliait les deux fichiers. Maintenant si.
    #
    # Lu à l'ANALYSEUR et non à l'expression régulière : celle-ci exigeait la
    # colonne 0, donc elle ne voyait pas les constantes posées dans un
    # `try:` de module — HAS_DECODER et DECODEUR_ABSENT, précisément celles
    # que le README doit citer pour raconter la panne du 03/10/2026. Une
    # constante invisible au test est une constante que le README ne peut
    # pas nommer, ce qui pousse à mal documenter pour faire passer un test.
    import ast

    def constantes_du_module(arbre, source):
        """Les affectations MAJUSCULES de premier niveau, `try`/`if` compris."""
        trouvees = {}
        def parcours(corps):
            for noeud in corps:
                if isinstance(noeud, ast.Assign):
                    for cible in noeud.targets:
                        if isinstance(cible, ast.Name) and re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", cible.id):
                            trouvees.setdefault(cible.id,
                                                (ast.get_source_segment(source, noeud.value) or "").strip())
                elif isinstance(noeud, (ast.Try, ast.If)):
                    # Le corps d'un `try` ou d'un `if` de module reste du
                    # niveau module. Pas les fonctions ni les classes :
                    # leurs variables locales ne sont pas des constantes.
                    for bloc in (noeud.body, noeud.orelse,
                                 getattr(noeud, "finalbody", []),
                                 *[h.body for h in getattr(noeud, "handlers", [])]):
                        parcours(bloc)
        parcours(arbre.body)
        return trouvees

    code = {}
    for fichier in glob.glob("*.py"):
        if fichier.startswith("test_"):
            continue
        source = open(fichier, encoding="utf-8").read()
        for nom, valeur in constantes_du_module(ast.parse(source), source).items():
            code.setdefault(nom, valeur)

    # L'app est un fichier unique en JavaScript ; ses constantes sont aussi
    # citables que celles du Python. Elles étaient jusqu'ici EXEMPTÉES une par
    # une, ce qui laissait passer une constante JS inventée aussi facilement
    # qu'un nom au hasard. On les lit pour de vrai.
    js = open("docs/index.html", encoding="utf-8").read()
    for m in re.finditer(r"^\s*(?:const|let|var)\s+([A-Z][A-Z0-9_]{2,})\s*=\s*(.*)$",
                         js, re.M):
        # La valeur ne sert qu'aux constantes tenant sur une ligne ; celles
        # qui ouvrent un tableau ou un objet (DEFAULT_FEEDS, DEFAULT_SETTINGS)
        # sont enregistrées sans valeur — leur nom suffit à prouver qu'elles
        # existent, et le README ne cite pas leur contenu.
        valeur = m.group(2).strip()
        code.setdefault(m.group(1),
                        valeur[:-1].strip() if valeur.endswith(";") else None)

    # Ne restent en dehors que ce qui n'est une constante de code NULLE PART :
    # variables d'environnement et secrets GitHub.
    hors_sujet = {
        "HEALTHCHECK_URL", "DISCORD_WEBHOOK_URL", "VAPID_PRIVATE_KEY",
        "VAPID_PUBLIC_KEY", "VAPID_SUBJECT", "PUSH_SUBSCRIPTIONS",
        "NEW_ITEMS_FILE", "SOURCE_ALERTS_FILE", "PROMOTED_ITEMS_FILE",
        "GITHUB_TOKEN", "RUNNER_TEMP",
    }

    # Le README décrit l'état, JOURNAL.md garde l'histoire (déplacé le
    # 04/11/2026) : les deux citent des constantes, les deux sont lus.
    readme = open("README.md", encoding="utf-8").read()
    journal = open("JOURNAL.md", encoding="utf-8").read()
    cites = set(re.findall(r"`([A-Z][A-Z0-9_]{2,})(?:\s*=\s*([^`]+))?`", readme + "\n" + journal))
    cites_readme = set(re.findall(r"`([A-Z][A-Z0-9_]{2,})(?:\s*=\s*([^`]+))?`", readme))

    inconnues = sorted(n for n, _ in cites if n not in code and n not in hors_sujet)
    check(not inconnues,
          "aucune constante citée entre `dos d'âne` n'est inventée"
          + (" (fautives : %s)" % ", ".join(inconnues) if inconnues else ""))

    # Et quand le README annonce une VALEUR, elle doit être la bonne : une
    # constante qui existe mais dont le README ment sur le chiffre est
    # exactement aussi trompeuse qu'une constante inventée.
    faux = []
    for nom, valeur in cites:
        valeur = (valeur or "").strip()
        if not valeur or nom not in code or code[nom] is None:
            continue
        if valeur.rstrip(".") != code[nom].rstrip("."):
            faux.append("%s : README dit %s, code dit %s" % (nom, valeur, code[nom]))
    check(not faux, "les valeurs annoncées sont les vraies"
          + (" (fautives : %s)" % " ; ".join(faux) if faux else ""))

    # Contrôle du contrôle : le test doit vraiment voir les constantes,
    # sinon il passerait tout aussi bien sur un README vide.
    check("DEAD_SOURCE_HOURS" in code and "SIMILARITY_THRESHOLD" in code,
          "le test lit bien les constantes du code Python")
    check("HAS_DECODER" in code and "DECODEUR_ABSENT" in code,
          "y compris celles posées dans un `try:` de module, que la lecture "
          "à l'expression régulière manquait")
    check("PAQUET" not in code,
          "et pas les variables locales d'une fonction, qui ne sont pas des constantes")
    check("GTA6_RELEASE" in code and "STORAGE_PREFIX" in code,
          "et celles du JavaScript de l'app")
    check(len([n for n, _ in cites_readme if n in code]) >= 10,
          "et il en trouve au moins dix citées dans le README")
    check(len(journal) > len(readme) and len([n for n, _ in cites if n in code]) > len([n for n, _ in cites_readme if n in code]),
          "et il lit aussi JOURNAL.md, où vit l'histoire (%d constantes de plus que le README)"
          % (len([n for n, _ in cites if n in code]) - len([n for n, _ in cites_readme if n in code])))


def test_panne_serveur_nest_pas_une_source_cassee():
    print("\n[sources] une panne serveur n'accuse pas l'URL")
    import fetch_feeds

    # La distinction qui compte : « cassée » veut dire « va voir », « muette »
    # veut dire « ça repassera ». Un 503 repasse tout seul — mesuré quatre
    # fois sur 400 passages, résorbé au passage suivant à chaque fois.
    for statut in (500, 502, 503, 504, 429):
        check(fetch_feeds.panne_de_serveur(statut),
              "HTTP %d est une panne passagère" % statut)
    # Ceux-là désignent l'adresse, pas le serveur : ils ne se répareront
    # jamais seuls, et doivent continuer d'appeler quelqu'un.
    for statut in (200, 301, 401, 403, 404, 410):
        check(not fetch_feeds.panne_de_serveur(statut),
              "HTTP %d n'est PAS une panne passagère" % statut)
    check(not fetch_feeds.panne_de_serveur(None),
          "aucune réponse n'est pas une panne serveur — c'est injoignable")

    # Et le bout par lequel ça se voit : le statut publié dans feed.json,
    # que l'app lit pour sa ligne d'état.
    def sante(infos):
        feeds = [{"id": i, "name": "S%d" % n, "url": "https://ex.tld/%d" % n,
                  "official": False}
                 for n, i in enumerate(infos)]
        vrais = fetch_feeds.FEEDS
        fetch_feeds.FEEDS = feeds
        try:
            return {h["name"]: h["status"]
                    for h in fetch_feeds.build_sources_health([], infos, {})}
        finally:
            fetch_feeds.FEEDS = vrais

    etats = sante({
        "a": {"raw_count": 0, "http_status": 503, "panne_serveur": True},
        "b": {"raw_count": 0, "http_status": 404, "not_a_feed": True},
        "c": {"raw_count": 0, "http_status": 200},
    })
    check(etats["S0"] == "muette", "un 503 est publié « muette », pas « cassee »")
    check(etats["S1"] == "cassee", "un 404 reste « cassee » — il faut aller voir")
    check(etats["S2"] == "muette", "un flux vide reste « muette »")


def test_les_workflows_epinglent_leurs_dependances():
    print("\n[workflows] chaque workflow installe depuis requirements.txt")
    import glob

    # Ce test s'appelait test_recap_hebdo_epingle_sa_dependance : il était né
    # d'un défaut du récapitulatif hebdomadaire, qui faisait `pip install
    # requests` tout court et tournait donc sur une version que rien n'avait
    # testée, pendant que les trois autres workflows tenaient celle de
    # requirements.txt.
    #
    # Le récapitulatif a été supprimé le 15/09/2026. La règle qu'il avait fait
    # naître, elle, vaut pour tous les workflows — d'où le renommage : elle ne
    # dépend plus du cas qui l'a révélée. C'est la seule partie du test qui
    # comptait vraiment, les trois vérifications propres au hebdo ne faisaient
    # que décrire son fichier.
    req = open("requirements.txt", encoding="utf-8").read()
    check("requests==" in req, "requirements.txt épingle bien requests")

    # Tout workflow qui installe quelque chose doit passer par
    # requirements.txt, sinon la prochaine divergence se réinstallera sans
    # bruit. Trié : sans ça l'ordre des messages dépend du système de
    # fichiers, et un échec ne se relit pas deux fois pareil.
    for chemin in sorted(glob.glob(".github/workflows/*.yml")):
        contenu = open(chemin, encoding="utf-8").read()
        if "pip install" in contenu:
            check("requirements.txt" in contenu,
                  "%s installe depuis requirements.txt" % chemin.split("/")[-1])
            # La règle vaut pour TOUT ce qu'un workflow installe, pas
            # seulement pour le premier fichier cité. Un `pip install truc`
            # glissé à côté réinstallerait la divergence que cette règle a
            # justement été écrite pour empêcher.
            import re as _re
            libres = [c for c in _re.findall(r"pip install ([^\n]+)", contenu)
                      if not c.strip().startswith("-r ")]
            check(not libres,
                  "%s n'installe rien hors d'un fichier de dépendances%s"
                  % (chemin.split("/")[-1],
                     "" if not libres else " — " + ", ".join(libres)))

    # Les dépendances des contrôles vivent à part : requirements.txt est
    # installé par le robot à chaque passage, vingt-quatre à quarante-huit
    # fois par jour, et un navigateur de test n'y a rien à faire.
    dev = open("requirements-dev.txt", encoding="utf-8").read()
    check("playwright==" in dev, "requirements-dev.txt épingle playwright")
    check("playwright" not in req,
          "et le robot ne se traîne pas un navigateur à chaque passage")
    controles = open(".github/workflows/checks.yml", encoding="utf-8").read()
    check("requirements-dev.txt" in controles,
          "les contrôles installent bien leurs propres dépendances")
    for autre in ("update-feeds.yml", "sonde.yml", "test-discord.yml"):
        contenu = open(".github/workflows/" + autre, encoding="utf-8").read()
        check("requirements-dev.txt" not in contenu,
              "%s ne les installe pas, lui" % autre)

    # Le contrôle rendu doit être LANCÉ, pas seulement présent dans le dépôt.
    # Un fichier de tests que rien n'exécute est un fichier mort, et c'est
    # exactement le sort qui l'attendait avant d'être versé ici.
    check("python test_navigateur.py" in controles,
          "les contrôles rendus sont réellement exécutés par la CI")
    check("playwright install" in controles,
          "et le navigateur qu'ils pilotent est installé avant")

    # Le job doit tenir DEUX FOIS l'installation la plus lente mesurée
    # (8 min 27 s, le 27/10/2026) : à 10 minutes, deux jobs sur trois ce
    # jour-là ont été annulés avant d'avoir lancé un seul test.
    # Depuis le 16/11/2026, la suite navigateur a son propre job (`navigateur`, sauté sur une PR de documentation) :
    # c'est lui qui installe le navigateur, donc c'est SON délai qui doit tenir.
    import re as _re
    job_nav = _re.search(r"\n  navigateur:\n(.*?)(?=\n  [a-z][\w-]*:\n|\Z)", controles, _re.S)
    corps = job_nav.group(1) if job_nav else ""
    delai = [int(m) for m in _re.findall(r"timeout-minutes:\s*(\d+)", corps)]
    check("playwright install" in corps and len(delai) == 1 and delai[0] >= 17,
          "le job qui installe le navigateur tolère une installation deux fois plus lente "
          "que la pire mesurée (%s minute(s))" % delai)


def test_aucun_mot_cle_nen_contient_un_autre():
    print("\n[mots-clés] aucun mot-clé n'est rendu inatteignable par un autre")
    import fetch_feeds

    # matches_keywords fait `k in texte` : une SOUS-CHAÎNE, pas un mot. Donc
    # dès que « gta 6 » correspond, « gta 6 news », « gta 6 trailer »,
    # « rockstar gta 6 »… ne peuvent rien attraper de plus. Ils sont
    # inatteignables par construction, quel que soit l'article.
    #
    # La liste fournie en comptait 139, dont 97 dans ce cas. Retirés le
    # 15/09/2026 après avoir REJOUÉ les deux listes sur les 2 657 articles
    # du fil : zéro verdict différent. Ce n'était pas un pari sur l'avenir,
    # c'était une propriété démontrable.
    #
    # Ce test existe pour que la liste ne regonfle pas : ajouter « gta 6
    # quelque-chose » alors que « gta 6 » est déjà là donne l'illusion
    # d'élargir la veille sans rien changer du tout.
    K = fetch_feeds.KEYWORDS
    check(len(K) == len(set(K)), "les %d mots-clés sont tous distincts" % len(K))

    for k in sorted(K):
        couvreurs = sorted(j for j in K if j != k and j in k)
        check(not couvreurs,
              "« %s » est atteignable%s" % (k,
                  "" if not couvreurs
                  else " — inatteignable, déjà couvert par « %s »" % couvreurs[0]))

    # Même règle pour les mots-clés officiels, qui forment une liste à part
    # appliquée au seul titre des sources officielles.
    for k in sorted(fetch_feeds.OFFICIAL_KEYWORDS):
        couvreurs = sorted(j for j in fetch_feeds.OFFICIAL_KEYWORDS
                           if j != k and j in k)
        check(not couvreurs,
              "officiel « %s » est atteignable%s" % (k,
                  "" if not couvreurs
                  else " — déjà couvert par « %s »" % couvreurs[0]))


def test_variantes_du_nom_dans_les_requetes_google_news():
    print("\n[requêtes] chaque recherche Google News couvre les six écritures")
    import fetch_feeds
    from urllib.parse import unquote

    # Les six écritures du nom, décision d'Antoni du 15/09/2026.
    #
    # Chacune a d'abord été sondée À L'EXCLUSION des autres, pour mesurer ce
    # qu'elle ajoute et non ce qu'elle recoupe :
    #
    #   "GTA VI"               EN 28 · FR 30  =  58 articles
    #   "Grand Theft Auto VI"  EN 26 · FR 26  =  52
    #   "Grand Theft Auto 6"   EN 19 · FR  7  =  26
    #   "GTA6"  attaché        EN 10 · FR  1  =  11
    #   "GTAVI" attaché        EN  0 · FR  0  =   0
    #
    # Les deux dernières avaient été écartées sur ces chiffres, puis remises
    # sur décision explicite. La mesure reste ici parce qu'elle dit ce qu'on
    # a accepté en les remettant, et ce qu'il faudra regarder si le fil se
    # salit : « GTA6 » attaché fait entrer le cours d'une CRYPTOMONNAIE qui
    # porte le nom du jeu (« GTA6 $0.0002399 | Live GTA6 Price Chart Today,
    # Swap on USDT — MEXC ») et des pages de tag vides ; « GTAVI » attaché
    # n'avait rien rapporté du tout.
    #
    # Le filtre par mots-clés ne rattrapera pas la crypto : la liste des 139
    # contient déjà « gta6 », donc ces articles passent. Si le bruit devient
    # visible, c'est ici qu'il faudra revenir.
    SIX = ["GTA 6", "GTA6", "GTA VI", "GTAVI",
           "Grand Theft Auto 6", "Grand Theft Auto VI"]

    # Les deux sources sans filtre de jeu, et pourquoi elles n'en prennent
    # pas : elles interrogent `site:rockstargames.com`, donc tout ce qu'elles
    # rendent vient déjà de Rockstar. Y ajouter les écritures ne les
    # élargirait pas, ça les rétrécirait — on perdrait les articles du
    # Newswire qui ne nomment pas le jeu dans leur titre.
    #
    # rockstar-support a rejoint les deux le 20/10/2026 : sa REQUÊTE Google
    # News n'a pas de filtre de jeu (tout ce que rend
    # `site:support.rockstargames.com` vient de Rockstar). ERREUR À MOI,
    # corrigée le 03/11/2026 : j'avais écrit que « Title Update 1.02 »
    # passerait. Faux : le filtre de TITRE des sources officielles, lui,
    # exige un nom de jeu, et ce test ne regardait que la requête. Mesuré
    # avec la vraie `passe_le_filtre` : « Title Update 1.02 Notes » et
    # « GTAV Title Update 1.73 Notes » sont jetés, « GTAVI Title Update
    # 1.01 Notes » passe. C'est voulu pour GTA V (un titre officiel part en
    # notification) ; test_lassistance_rockstar_est_une_source le fixe.
    SANS_FILTRE = {"rockstar-en", "rockstar-fr", "rockstar-support"}

    gnews = [f for f in fetch_feeds.FEEDS if "news.google.com" in f["url"]]
    check(len(gnews) >= 19,
          "%d sources passent par Google News" % len(gnews))

    couvertes = 0
    for feed in gnews:
        if feed["id"] in SANS_FILTRE:
            # Sur le DOMAINE et non sur la chaîne exacte : le contrôle
            # exigeait « site:rockstargames.com » mot pour mot, et refusait
            # donc un sous-domaine de Rockstar — qui est pourtant
            # exactement ce que la dérogation couvre.
            import re as _re
            check(_re.search(r"site:(?:[a-z0-9-]+\.)*rockstargames\.com",
                            feed["url"]),
                  "%s reste sans filtre de jeu, sur un domaine de Rockstar"
                  % feed["id"])
            continue
        requete = unquote(feed["url"].split("q=")[1].split("&")[0]).replace("+", " ")
        manquantes = [v for v in SIX if '"%s"' % v not in requete]
        check(not manquantes,
              "%s : la requête couvre les six écritures%s"
              % (feed["id"],
                 "" if not manquantes else " — il manque %s" % ", ".join(manquantes)))
        couvertes += 1

    check(couvertes >= 17,
          "%d requêtes portent les six écritures (17 attendues au minimum)"
          % couvertes)

    # Google News n'est pas la seule source qui porte une requête, et c'est
    # exactement ce qui a été oublié le 15/09/2026 : les dix-sept requêtes
    # Google News avaient été élargies, Reddit était resté à `q=GTA+6` tout
    # court. Personne ne l'a vu parce que le test ne regardait que Google
    # News — il décrivait le geste accompli, pas la règle.
    #
    # Mesuré avant correction : 25 entrées, 12 retenues. Après : 25 entrées,
    # 23 retenues. Le subreddit de fuites écrit « GTA VI », pas « GTA 6 »
    # (« 5th GTA VI clip has been leaked », « 11th GTA VI leak is out »).
    # Près de la moitié de cette source nous échappait.
    #
    # La règle est donc : TOUTE source dont l'URL porte un paramètre de
    # recherche couvre les six écritures, quel que soit le service.
    #
    # UNE exception, et de la même nature que rockstar-en / rockstar-fr plus
    # haut : quand la PORTÉE de la recherche garantit déjà le sujet, ajouter
    # les écritures ne l'élargit pas, ça la rétrécit.
    #
    # reddit-gta6-suivi cherche `update OR patch OR DLC OR online` À
    # L'INTÉRIEUR de r/GTA6. Sur ce subreddit, nommer le jeu va de soi et
    # beaucoup de fils ne le font pas ; exiger une des six écritures en plus
    # ne garderait que les fils qui le nomment explicitement — soit
    # exactement l'inverse du but, qui est d'attraper l'angle correctifs /
    # DLC / GTA Online que le reste de la liste ne couvre pas.
    #
    # L'exception n'est pas accordée sur parole : le test VÉRIFIE que la
    # portée est bien ce qui la justifie. Si un jour cette source cessait
    # d'être restreinte à son subreddit, elle retomberait sous la règle
    # commune au lieu de garder une dérogation devenue fausse.
    PORTEE_VAUT_FILTRE = {"reddit-gta6-suivi"}

    for feed in fetch_feeds.FEEDS:
        if "news.google.com" in feed["url"] or "q=" not in feed["url"]:
            continue
        if feed["id"] in PORTEE_VAUT_FILTRE:
            check("/r/GTA6/" in feed["url"] and "restrict_sr=on" in feed["url"],
                  "%s : la portée (r/GTA6, restrict_sr) tient lieu de filtre de jeu"
                  % feed["id"])
            continue
        requete = unquote(feed["url"].split("q=")[1].split("&")[0]).replace("+", " ")
        manquantes = [v for v in SIX if '"%s"' % v not in requete]
        check(not manquantes,
              "%s (hors Google News) : la requête couvre les six écritures%s"
              % (feed["id"],
                 "" if not manquantes else " — il manque %s" % ", ".join(manquantes)))


def test_prefiltre_de_ressemblance():
    print("\n[doublons] le préfiltre ne peut pas écarter un vrai doublon")
    import fetch_feeds
    from difflib import SequenceMatcher

    S = fetch_feeds.SIMILARITY_THRESHOLD

    # La propriété qu'on verrouille, et la seule qui compte : le préfiltre
    # ne répond « non » que si le score est HORS D'ATTEINTE. Il ne peut donc
    # jamais faire rater un doublon — il ne fait qu'éviter de calculer.
    #
    # Vérifié en force brute sur toutes les paires d'un jeu de titres
    # réalistes, en comparant la décision AVEC et SANS préfiltre. Un seul
    # écart et la déduplication aurait changé de comportement.
    titres = [
        "GTA 6 : Rockstar dévoile enfin la date de sortie",
        "GTA 6 : Rockstar dévoile enfin la date de sortie officielle",
        "Rockstar dévoile la date de sortie de GTA 6",
        "GTA VI Trailer 2 est en ligne",
        "GTA VI Trailer 3 est en ligne",
        "Grand Theft Auto VI - Trailer 1",
        "20+ New GTA 6 Screenshots Released",
        "New Grand Theft Auto 6 Screenshots Revealed",
        "Take-Two confirme le report de GTA 6 à novembre 2026",
        "Take-Two confirms GTA 6 delay to November 2026",
        "Un fan recrée Vice City dans Minecraft",
        "Les actions de Take-Two grimpent après l'annonce",
        "a",
        "",
        "Grand Theft Auto VI - Rockstar Games",
        "GTA 6",
    ]

    ecarts = 0
    prefiltres = 0
    for a in titres:
        ta = fetch_feeds.titre_comparable(a)
        for b in titres:
            tb = fetch_feeds.titre_comparable(b)
            possible = fetch_feeds.peut_atteindre_le_seuil(ta, tb)
            reel = fetch_feeds.ressemblance_comparables(ta, tb)
            if not possible:
                prefiltres += 1
                if reel >= S:
                    ecarts += 1
    check(ecarts == 0,
          "aucune paire écartée par le préfiltre n'atteignait le seuil")
    check(prefiltres > 0,
          "et le préfiltre écarte bien quelque chose, sinon il ne sert à rien")

    # Le préfiltre est une BORNE SUPÉRIEURE, pas une décision : il doit
    # laisser passer des paires que le vrai calcul refuse ensuite. Un
    # préfiltre qui trancherait juste à tous les coups serait en train de
    # décider à la place de SequenceMatcher, et le seuil ne voudrait plus
    # rien dire.
    #
    # Le cas est construit plutôt que cherché dans un corpus : deux chaînes
    # faites des MÊMES caractères dans l'ordre inverse. Les deux bornes
    # valent 1,0 — mêmes longueurs, mêmes lettres — alors que l'alignement
    # réel ne trouve presque rien. Sur des titres réels la situation est la
    # règle, pas l'exception : 8 216 paires sur 89 700 passent le préfiltre,
    # dont 2 seulement sont de vrais doublons.
    endroit, envers = "abcdefghij", "jihgfedcba"
    check(fetch_feeds.peut_atteindre_le_seuil(endroit, envers),
          "deux chaînes aux mêmes lettres passent les deux bornes")
    check(fetch_feeds.ressemblance_comparables(endroit, envers) < S,
          "et le vrai calcul les refuse — le préfiltre ne décide pas à sa place")

    # Un titre vide n'est un doublon de rien, pas même d'un autre titre vide.
    check(not fetch_feeds.peut_atteindre_le_seuil("", ""),
          "deux titres vides ne se ressemblent pas")
    check(not fetch_feeds.peut_atteindre_le_seuil("", "gta 6 date de sortie"),
          "un titre vide ne ressemble à rien")

    # Les deux bornes prises séparément, sur des cas construits pour ça.
    check(not fetch_feeds.peut_atteindre_le_seuil("court", "x" * 200),
          "la borne des longueurs écarte deux titres de tailles incomparables")
    check(not fetch_feeds.peut_atteindre_le_seuil("abcdefghij", "klmnopqrst"),
          "la borne des caractères écarte deux titres sans lettre commune")
    check(fetch_feeds.peut_atteindre_le_seuil("abcdefghij", "abcdefghij"),
          "deux titres identiques passent le préfiltre")

    # Et le résultat de bout en bout : find_duplicate doit toujours trouver
    # le doublon évident, préfiltre ou pas.
    fenetre = [{"title": "GTA 6 : Rockstar dévoile enfin la date de sortie",
                "link": "https://a.tld/1"}]
    trouve = fetch_feeds.find_duplicate(
        {"title": "GTA 6 : Rockstar dévoile enfin la date de sortie officielle",
         "link": "https://b.tld/2"},
        fenetre, links_index={}, fenetre_titres=fenetre)
    check(trouve is not None and trouve["link"] == "https://a.tld/1",
          "find_duplicate reconnaît toujours une reprise du même titre")

    # Le garde-fou des numéros passe APRÈS le préfiltre maintenant. Deux
    # titres d'une même série se ressemblent beaucoup, donc le préfiltre les
    # laisse passer : c'est bien le garde-fou qui doit les séparer, sinon
    # « Trailer 2 » et « Trailer 3 » fusionneraient.
    serie = [{"title": "GTA VI Trailer 2 est en ligne", "link": "https://a.tld/t2"}]
    check(fetch_feeds.find_duplicate(
              {"title": "GTA VI Trailer 3 est en ligne", "link": "https://b.tld/t3"},
              serie, links_index={}, fenetre_titres=serie) is None,
          "le garde-fou des numéros agit toujours après le préfiltre")


def test_ligne_run_tient_sur_une_ligne():
    print("\n[app] le bilan du robot tient sur une ligne, sauf s'il y a des soucis")
    html = open("docs/index.html", encoding="utf-8").read()
    fn = html[html.index("function majLigneRun("):]
    fn = fn[:fn.index("\n}")]

    # Le partage est le cœur du changement : la ligne du haut a une forme
    # FIXE (durée · nouveaux · compteur), la ligne du bas une forme variable.
    # Tout ce qui peut s'allonger sans limite — le nom d'une source cassée
    # fait trente caractères — doit atterrir en bas, sinon la ligne du haut
    # repasse sur deux lignes et on revient au point de départ.
    # On lit les arguments réellement passés à chaque push, pas le texte du
    # fichier : « muette » apparaît aussi dans les commentaires qui expliquent
    # justement pourquoi le compte est disjoint, et chercher le mot ferait
    # passer le test sur sa propre documentation.
    def arguments_de(appel):
        rendus, depart = [], 0
        while True:
            i = fn.find(appel, depart)
            if i < 0:
                return rendus
            j, profondeur = i + len(appel), 1
            while profondeur:
                profondeur += {"(": 1, ")": -1}.get(fn[j], 0)
                j += 1
            rendus.append(fn[i + len(appel):j - 1])
            depart = j

    haut = arguments_de("etat.push(")
    bas = arguments_de("soucis.push(")
    check(haut, "la ligne du haut se construit dans son propre groupe")
    check(bas, "les soucis se construisent dans un groupe à part")

    for morceau in ("muette", "cassée", "en forte baisse", "Google News en échec"):
        check(any(morceau in a for a in bas) and not any(morceau in a for a in haut),
              "« %s » va sur la deuxième ligne, pas la première" % morceau)

    # Et la ligne du haut ne contient QUE les trois morceaux courts : durée,
    # nouveaux, compteur de sources. Un quatrième, et la garantie tombe.
    check(len(haut) == 3,
          "la ligne du haut n'a que trois morceaux, tous de longueur bornée")

    # L'accordéon. Deux sources cassées pour de bon — les flux RSS de YouTube,
    # que YouTube ne sert plus — donnaient deux lignes orange PERMANENTES sous
    # la console. Un signal qui ne s'éteint jamais cesse d'être un signal.
    check("bascule-soucis" in fn,
          "le compteur de sources porte l'accordéon quand il y a des soucis")
    check('aria-controls="runSoucis"' in fn and 'aria-expanded="' in fn,
          "il s'annonce comme un accordéon, pas comme du texte décoratif")
    # Bouton SEULEMENT s'il y a quelque chose à déplier : un chevron qui
    # n'ouvre rien est une promesse vide.
    compteur = fn[fn.index("const compteur ="):]
    compteur = compteur[:compteur.index("etat.push(") + 400]
    check("soucis.length" in compteur.split("etat.push(")[1][:60],
          "quand tout répond, le compteur reste du texte")

    # Replié par défaut MAIS rouvert dès que la liste change : c'est ce qui
    # évite de devenir aveugle à une nouvelle panne en se débarrassant du
    # bruit permanent. Une seule valeur stockée — la signature acquittée —
    # plutôt qu'un booléen à tenir en cohérence avec elle.
    corps = html[html.index("function signatureSoucis("):]
    corps = corps[:corps.index("\n}")]
    for ingredient in ("cassees.map", "muettes", "baisse", "decode_failures"):
        check(ingredient in corps,
              "la signature des soucis tient compte de %s" % ingredient)

    corps = html[html.index("function soucisOuverts("):]
    corps = corps[:corps.index("\n}")]
    # storageGet renvoie { value } ou null, jamais la chaîne nue. Un
    # `storageGet(...) || ""` rendait un OBJET, jamais égal à une signature :
    # l'accordéon se rouvrait à chaque rechargement. Invisible à la lecture,
    # attrapé par le contrôle navigateur.
    #
    # Les commentaires sont retirés AVANT de chercher : celui de la fonction
    # cite justement le piège qu'on interdit, et le test échouait sur sa
    # propre documentation. Même travers que « muette » sur la ligne du haut.
    code = "\n".join(l for l in corps.split("\n")
                     if not l.strip().startswith("//"))
    check(".value" in code,
          "soucisOuverts déballe storageGet au lieu de comparer un objet")
    check("storageGet(" in code and '|| ""' not in code,
          "et ne retombe pas dans le piège du repli sur un objet")

    # Le plus long des trois est le compteur, et il est borné par construction :
    # deux nombres et le mot « sources ». C'est ce qui remplace l'ancien
    # « toutes les sources répondent », vingt-huit caractères à lui seul.
    check(not any("répondent" in a for a in haut),
          "l'ancienne phrase longue a bien laissé la place au compteur")

    # La deuxième ligne n'existe que s'il y a quelque chose à dire. Une div
    # vide mais affichée occuperait quand même sa hauteur de ligne, ce qui
    # ferait exactement le décalage qu'on cherche à supprimer.
    # La condition s'est renforcée : la ligne se cache AUSSI quand l'accordéon
    # est replié. On vérifie les deux, pas une chaîne figée — sinon le test
    # interdit l'amélioration au lieu d'interdire la régression.
    import re
    cond = re.search(r"const ouvert = (soucis\.length[\s\S]{0,120}?);", fn)
    check(cond is not None, "l'affichage de la deuxième ligne a une condition lisible")
    check(cond is not None and "soucis.length" in cond.group(1),
          "la deuxième ligne disparaît quand il n'y a aucun souci")
    check(cond is not None and "soucisOuverts" in cond.group(1),
          "et quand l'accordéon est replié")
    check('elSoucis.style.display = ouvert ? "" : "none"' in fn,
          "c'est bien cette condition qui pilote son affichage")

    # Le nowrap est la ceinture : si un jour un morceau du haut s'allonge, il
    # débordera visiblement au lieu de repasser sournoisement sur deux lignes.
    css = html[html.index(".run-line{"):]
    css = css[:css.index(".history-line")]
    check("white-space:nowrap" in css, "la ligne du haut ne revient jamais à la ligne")
    check(".run-soucis{" in css, "la deuxième ligne a son propre style")

    # Le mode direct n'a pas de robot : les DEUX lignes doivent se taire.
    # Oublier la seconde y laisserait un bilan périmé affiché.
    check('getElementById("runSoucis")' in html[html.index('const ligneRun ='):
                                                html.index('const ligneRun =') + 400],
          "le mode direct masque aussi la deuxième ligne")


def test_confirmation_des_actions_sans_retour():
    print("\n[app] les actions sans retour demandent confirmation")
    html = open("docs/index.html", encoding="utf-8").read()

    # Aucune de ces actions n'avait de garde-fou, et « Oublier ce token »
    # est collé à « Enregistrer » et « Tester ».
    check('id="confirmOverlay"' in html, "le panneau de confirmation existe")
    check('role="alertdialog"' in html and 'aria-modal="true"' in html,
          "il s'annonce comme une alerte modale")

    # Au-dessus du panneau Paramètres (z-index 100), sinon la confirmation
    # se cacherait derrière son propre déclencheur.
    bloc = html[html.index(".overlay.confirm-overlay"):]
    bloc = bloc[:bloc.index("}")]
    check("z-index:200" in bloc,
          "il passe au-dessus du panneau Paramètres, d'où partent ces actions")

    # Chaque action IRRÉVERSIBLE passe par la confirmation, et AUCUNE ne
    # s'exécute avant la réponse.
    #
    # markAllRead a quitté cette liste le 22/09/2026. Le garde-fou suit
    # désormais la réversibilité du geste : marquer des articles comme lus
    # est un état local qui se rétablit à l'identique, donc il part sans
    # question et se reprend au toast. Celles qui restent touchent des
    # valeurs qui n'existent nulle part ailleurs — un jeton que GitHub ne
    # réaffiche pas, une paire de clés, une sélection de sources, des
    # réglages. Voir le contrôle du toast juste en dessous. (Les deux autres,
    # la paire de clés VAPID et la désactivation du push, sont parties avec le
    # push, le 03/11/2026.)
    for nom in ("forgetGithubToken", "resetSettings"):
        debut = html.index(f"function {nom}(")
        corps = html[debut:html.index("\n}", debut)]
        check("demandeConfirmation(" in corps,
              f"{nom} demande confirmation")
        check("if(!ok) return;" in corps,
              f"{nom} ne fait rien tant que ce n'est pas validé")
        check(corps.index("demandeConfirmation(") < corps.index("if(!ok) return;"),
              f"{nom} demande AVANT d'agir")

    # Le bouton ✓ des cartes en est volontairement exempté : on le clique des
    # dizaines de fois par jour, et un second clic l'annule déjà. Verrouillé
    # ici pour que personne ne l'y ajoute « par cohérence ».
    debut = html.index("function toggleRead(")
    check("demandeConfirmation" not in html[debut:html.index("\n}", debut)],
          "le ✓ d'une carte reste sans confirmation, c'est délibéré")

    # Même chose pour « tout marquer comme lu », et pour la même raison
    # inverse : il ne doit PAS reprendre de confirmation, il doit offrir un
    # retour. Les deux moitiés sont vérifiées, parce qu'une seule ne dit
    # rien : sans confirmation NI toast, l'action serait simplement devenue
    # silencieuse et sans recours.
    debut = html.index("async function markAllRead(")
    corps = html[debut:html.index("\n}", debut)]
    check("demandeConfirmation(" not in corps,
          "« tout marquer comme lu » ne demande plus confirmation : c'est réversible")
    check("montreToast(" in corps,
          "mais il propose le retour, sinon il serait juste devenu silencieux")
    check("il n'y a pas de retour en arrière" not in corps.lower(),
          "et la phrase qui disait le contraire est partie avec la contrainte")

    # L'annulation doit défaire CE QUE LE GESTE A FAIT, pas rejouer
    # l'inverse sur tout l'affichage — sinon elle marquerait non lus des
    # articles qui l'étaient déjà avant. Le comportement est vérifié dans le
    # navigateur ; ici on verrouille le fait que la liste des liens touchés
    # est bien celle qui sert à revenir en arrière.
    check("const touches = vise.map(i => i.link);" in corps,
          "l'annulation s'appuie sur les articles réellement modifiés")

    # Les deux issues sûres : le focus part sur Annuler, Échap et le clic
    # à côté refusent. Une validation par mégarde doit être inoffensive.
    bloc = html[html.index("function demandeConfirmation("):
                html.index("function repondConfirmation(")]
    # La confirmation passe désormais par la mécanique commune des dialogues,
    # à qui elle DÉCLARE son focus initial. On vérifie l'intention déclarée —
    # « confirmAnnuler » — et non plus un appel .focus() écrit à la main, qui
    # n'existe plus. Le comportement, lui, est vérifié dans le navigateur.
    check('focusInitial: "confirmAnnuler"' in bloc,
          "le focus arrive sur Annuler, pas sur l'action destructive")
    check('fermer: function(){ repondConfirmation(false); }' in bloc,
          "et Échap passe par le REFUS, donc la promesse se résout")
    # _toucheConfirmation n'existe plus : Échap est géré une seule fois, pour
    # les cinq dialogues, par la mécanique commune. On vérifie donc là-bas
    # qu'Échap appelle bien la fermeture DÉCLARÉE par le dialogue du dessus —
    # laquelle, pour la confirmation, est le refus (vérifié juste au-dessus).
    bloc = html[html.index("function _toucheDialogue("):
                html.index("function debutDialogue(")]
    check('e.key === "Escape"' in bloc and "haut.fermer()" in bloc,
          "Échap appelle la fermeture déclarée par le dialogue du dessus")
    check("_pileDialogues[_pileDialogues.length - 1]" in bloc,
          "et c'est bien celui du DESSUS, pas un autre de la pile")
    bloc = html[html.index("function confirmationSurFond("):]
    bloc = bloc[:bloc.index("\n}")]
    check("repondConfirmation(false)" in bloc and "true" not in bloc,
          "un clic à côté refuse, jamais ne valide")

    # Le nombre annoncé doit être celui des articles qui vont VRAIMENT
    # changer d'état. Compter aussi les articles déjà lus annonçait « 247 »
    # sur un onglet où 29 seulement étaient non lus.
    #
    # La propriété n'a pas bougé le 22/09/2026, elle a changé d'endroit :
    # c'est le toast qui l'annonce désormais, et non plus la confirmation.
    debut = html.index("async function markAllRead(")
    corps = html[debut:html.index("\n}", debut)]
    check("articlesAffiches()" in corps,
          "le marquage en masse part de la MÊME liste que l'affichage")
    check("readSet.has(i.link)" in corps.split("montreToast(")[0],
          "et ne retient que les articles dont l'état va changer")
    check("touches.length" in corps.split("montreToast(")[1][:220],
          "c'est ce nombre-là que le toast annonce")
    check(corps.index("vise.length === 0") < corps.index("montreToast("),
          "et rien n'est annoncé quand aucun article ne changerait")

    # Le total affiché en regard — « 29 parmi les 247 affichés » — a disparu
    # avec la confirmation, et c'est voulu. Il servait à repérer AVANT de
    # valider qu'on était sur le mauvais onglet ; pouvoir défaire APRÈS
    # couvre le même besoin sans faire lire deux nombres en cinq secondes.
    check("affiches.length" not in corps.split("montreToast(")[1],
          "le toast annonce un seul nombre : l'annulation remplace la relecture")

    # La cause du défaut : markAllRead recopiait trois des six règles de
    # filtrage d'applyFilters, et les deux avaient dérivé. Une seule
    # définition, désormais — verrouillée ici.
    corps_af = html[html.index("function applyFilters("):
                    html.index("function applyFilters(") + 900]
    check("articlesAffiches()" in corps_af,
          "l'affichage passe par la même fonction, pas par une copie")
    filtre = html[html.index("function articlesAffiches("):]
    filtre = filtre[:filtre.index("\n}")]
    for regle, quoi in (("currentTab", "l'onglet"), ("currentLang", "la langue"),
                        ("currentFilter", "le filtre Non lus / Nouveaux"),
                        ("searchInput", "la recherche"),
                        ("settings.maxDisplay", "le plafond d'affichage")):
        check(regle in filtre, f"la liste affichée tient compte de {quoi}")


def test_haut_de_page_une_seule_carte():
    print("\n[app] une seule carte en haut, et le compteur sous les onglets")
    html = open("docs/index.html", encoding="utf-8").read()
    corps = html[html.index("<body>"):html.index('<div class="pull-zone"')]

    # Une seule carte : l'en-tête PORTE la classe .console au lieu d'être un
    # bloc distinct suivi d'un second. Deux cartes coûtaient une bordure, un
    # fond et deux rembourrages pour une frontière qui ne correspondait à
    # rien — les boutons agissent sur ce que le titre annonce.
    check('<header class="console">' in corps,
          "l'en-tête et la console ne forment plus qu'une carte")
    check(corps.count('class="console"') == 1,
          "et il n'y a bien qu'une seule carte en haut de page")
    for quoi in ('class="brand"', 'id="countdown"', 'id="modeIndicator"',
                 'class="tuile-compteur"', 'id="runLine"', 'id="progressBar"'):
        check(corps.index(quoi) < corps.index("</header>"),
              f"{quoi} est dans la carte fusionnée")

    # Le compteur décrit la liste : il descend entre les onglets et elle.
    pos_onglets = corps.rindex('id="tabRockstarmag"')
    check(corps.index('id="countLine"') > pos_onglets,
          "le compteur est placé APRÈS la rangée d'onglets")
    check(corps.index('id="historyLine"') > pos_onglets,
          "« historique partiel » et son bouton le suivent — une seule phrase")
    check('id="countLine"' not in corps[:corps.index("</header>")],
          "et il ne reste rien de lui dans la carte du haut")

    # La pastille de « Tous les articles » est absorbée par la ligne, qui
    # dit explicitement ce que chaque nombre compte.
    check('id="badgeAll"' not in corps,
          "la pastille de « Tous les articles » a disparu du balisage")
    check("poseBadge(" in html and "if(el) el.textContent" in html,
          "et l'écriture des pastilles tolère son absence, sinon la première "
          "ligne aurait planté en emportant toutes les suivantes")
    check('" non lu"' in html or "non lu${" in html,
          "la ligne distingue les affichés des non-lus")

    # Piège CSS : la barre de progression est collée au bord de la carte par
    # des marges négatives calées sur son rembourrage. Désaccordées, elle
    # déborde ou laisse un liseré.
    import re
    pad = re.search(r"\.console\{[^}]*padding:(\d+)px", html)
    marge = re.search(r"\.console \.progress-bar\{margin:0 -(\d+)px -(\d+)px", html)
    check(pad and marge and pad.group(1) == marge.group(1) == marge.group(2),
          f"les marges de la barre de progression suivent le rembourrage de "
          f"la carte ({pad.group(1) if pad else '?'}px)")

    # Les deux bandeaux d'alerte étaient ENTRE les deux cartes. Ils ne
    # doivent pas se retrouver coincés dans l'en-tête fusionné.
    for banniere in ('id="staleBanner"', 'id="updateBanner"'):
        check(corps.index(banniere) > corps.index("</header>"),
              f"{banniere} est sorti de la carte, sous elle")


def test_panneau_parametres_intact():
    print("\n[app] réorganiser le panneau n'a perdu aucun élément piloté par le JS")
    import re
    html = open("docs/index.html", encoding="utf-8").read()
    deb = html.index("<!-- ---------- Panneau Paramètres ---------- -->")
    fin = html.index("<!-- ---------- Modale Aperçu article ---------- -->")
    panneau = html[deb:fin]
    js = html[html.index("<script>"):]

    # Les éléments du panneau sont adressés par getElementById depuis le
    # JS. Déplacer les blocs entre onglets est exactement le geste qui en fait
    # disparaître un en silence : l'app continue de se charger, et le réglage
    # concerné ne répond simplement plus.
    ATTENDUS = [
        "settingsOverlay", "themeSystemBtn", "themeLightBtn", "themeDarkBtn",
        "backendUrlInput", "githubTokenInput", "tokenStatusLine",
        "keywordsInput", "excludeKeywordsInput", "sourceList", "maxDisplay",
        "simRange", "simValue",
    ]
    presents = set(re.findall(r'id="([^"]+)"', panneau))
    manquants = [i for i in ATTENDUS if i not in presents]
    check(not manquants, f"les {len(ATTENDUS)} identifiants du panneau sont toujours là"
                         + (f" — manquants : {manquants}" if manquants else ""))

    # Et qu'aucun ne soit référencé par le JS sans exister dans le balisage.
    orphelins = [i for i in re.findall(r'getElementById\("([^"]+)"\)', js)
                 if i in ATTENDUS and i not in presents]
    check(not orphelins, "aucun getElementById ne vise un élément disparu")

    # Chaque élément doit vivre dans exactement un onglet, sinon il serait
    # masqué en permanence ou affiché dans deux onglets à la fois.
    onglets = re.findall(r'data-onglet="([a-z]+)"', panneau)
    check(len(onglets) == 4, f"quatre rubriques déclarées (obtenu {len(onglets)})")
    check(len(set(onglets)) == 4, "leurs clés sont distinctes")
    cibles = set(re.findall(r'data-cible="([a-z]+)"', panneau))
    check(cibles == set(onglets),
          "chaque bouton d'onglet pointe vers un panneau existant, et réciproquement")

    # Un seul onglet visible au chargement, sinon deux se superposent.
    caches = len(re.findall(r'data-onglet="[a-z]+" hidden', panneau))
    check(caches == 3, f"trois rubriques masquées au départ, une visible (obtenu {caches})")

    # La barre réutilise .tab : c'est ce qui garantit l'harmonie avec les
    # onglets d'articles. Une classe propre au panneau dériverait avec le temps.
    barre = re.search(r'<div class="panneau-tabs">(.*?)</div>', panneau, re.S).group(1)
    check(barre.count('class="tab') == 4,
          "les quatre boutons utilisent la classe .tab du site")
    # Sur les boutons eux-mêmes, et non sur le conteneur .panneau-tabs qui,
    # lui, ne porte que la mise en page.
    boutons = re.findall(r'<button[^>]*>', barre)
    check(len(boutons) == 4, f"quatre boutons dans la barre (obtenu {len(boutons)})")
    reinventes = [b for b in boutons
                  if not re.search(r'class="tab(?: active)?"', b)]
    check(not reinventes,
          "aucun bouton n'a de classe propre au panneau" +
          (f" — {reinventes}" if reinventes else ""))

    # Le balisage du panneau ne doit plus porter de style= long : il en avait
    # dix, plus que tout le reste du corps du document réuni.
    longs = [s for s in re.findall(r'style="([^"]*)"', panneau) if len(s) > 24]
    check(not longs, f"plus aucun style en ligne long dans le panneau (reste {len(longs)})")


def test_panneau_parametres_applique_vraiment():
    print("\n[app] le panneau applique ce qu'il enregistre")
    import re
    html = open("docs/index.html", encoding="utf-8").read()

    # LE défaut : saveSettings() écrivait dans localStorage et s'arrêtait là.
    # Le plafond d'affichage, les mots-clés d'exclusion et les sources actives
    # décident pourtant de ce que montre applyFilters(), qui n'était jamais
    # rappelé. Couper une source puis presser « Appliquer » ne changeait rien
    # à l'écran — le bouton portait un nom qu'il ne tenait pas.
    corps = html[html.index("function appliqueReglages("):]
    corps = corps[:corps.index("\n}")]
    check("saveSettings()" in corps and "applyFilters()" in corps,
          "appliqueReglages enregistre PUIS redessine")
    check(corps.index("saveSettings()") < corps.index("applyFilters()"),
          "et dans cet ordre : on redessine à partir de ce qui vient d'être écrit")

    # Chaque commande qui change ce qui s'affiche doit passer par là. Une qui
    # appellerait encore saveSettings() seule rejouerait le défaut.
    for quoi in ('id="maxDisplay"', 'id="simRange"',
                 'id="keywordsInput"', 'id="excludeKeywordsInput"'):
        deb = html.index(quoi)
        balise = html[html.rindex("<", 0, deb):html.index(">", deb) + 1]
        check("appliqueReglages()" in balise,
              "%s redessine le fil quand il change" % quoi)
    deb = html.index('id="src-${f.id}"')
    check("appliqueReglages()" in html[deb:deb + 200],
          "basculer une source redessine le fil")
    corps = html[html.index("async function resetSettings("):]
    corps = corps[:corps.index("\n}")]
    check("applyFilters()" in corps,
          "« Réinitialiser » aussi : sinon l'écran garde les anciens filtres")

    # Le curseur anti-doublon n'était commité par RIEN : oninput ne mettait à
    # jour que son étiquette. « Fermer » le perdait, basculer une source
    # l'enregistrait sans qu'on l'ait demandé. Un seul modèle pour tous.
    balise = html[html.rindex("<", 0, html.index('id="simRange"')):]
    balise = balise[:balise.index(">") + 1]
    check("oninput=" in balise and "onchange=" in balise,
          "le curseur met à jour son étiquette EN GLISSANT et s'enregistre au relâché")

    # Plus de bouton « Appliquer », donc plus de fonction pour le servir.
    deb = html.index("<!-- ---------- Panneau Paramètres")
    panneau = html[deb:html.index("<!-- ---------- Modale Aperçu article")]
    check(">Appliquer<" not in panneau,
          "le bouton « Appliquer » a disparu — tout s'applique à la frappe")
    check("saveSettingsAndClose" not in html,
          "et sa fonction avec lui, plutôt que de rester en code mort")
    check("s'appliquent immédiatement" in panneau,
          "le panneau DIT que les changements sont immédiats")


def test_plafond_daffichage_a_de_vraies_bornes():
    print("\n[app] le plafond d'affichage respecte les bornes qu'il annonce")
    import re
    html = open("docs/index.html", encoding="utf-8").read()

    # max="1000" sur un <input type=number> hors formulaire ne bloque rien :
    # 20000 y tenait sans un mot. Et parseInt(...) || 500 corrigeait « 0 » et
    # « abc » en silence, puisque zéro et NaN sont tous deux faux.
    check("|| 500" not in html,
          "plus de repli muet sur 500 par la fausseté de zéro")
    for nom in ("MIN_DISPLAY", "MAX_DISPLAY"):
        m = re.search(r"const %s = (\d+);" % nom, html)
        check(m is not None, "%s est déclarée" % nom)
    mini = int(re.search(r"const MIN_DISPLAY = (\d+);", html).group(1))
    maxi = int(re.search(r"const MAX_DISPLAY = (\d+);", html).group(1))

    corps = html[html.index("function litMaxDisplay("):]
    corps = corps[:corps.index("\nfunction ")]
    check("MIN_DISPLAY" in corps and "MAX_DISPLAY" in corps,
          "la lecture du champ s'appuie sur ces deux constantes")
    check("Number.isFinite" in corps,
          "une saisie illisible est reconnue comme telle, pas confondue avec zéro")
    check(corps.count("message =") >= 3,
          "les trois corrections possibles ont chacune leur message")
    check('note.textContent' in corps,
          "et ce message est affiché, pas seulement calculé")
    check("settings.maxDisplay = litMaxDisplay();" in html,
          "saveSettings passe par cette lecture bornée")

    # Le balisage doit annoncer EXACTEMENT les bornes que le code applique :
    # c'est la divergence entre les deux qui a produit le défaut.
    balise = html[html.rindex("<", 0, html.index('id="maxDisplay"')):]
    balise = balise[:balise.index(">") + 1]
    check('min="%d"' % mini in balise and 'max="%d"' % maxi in balise,
          "le champ annonce les bornes réellement appliquées (%d–%d)" % (mini, maxi))
    check('id="maxDisplayNote"' in html,
          "il a un endroit où dire qu'il a corrigé quelque chose")


def test_cibles_tactiles_du_panneau():
    print("\n[app] tout ce qui se touche dans le panneau fait 44 px")
    import re
    html = open("docs/index.html", encoding="utf-8").read()

    # L'interrupteur de source mesurait 32x19 px — sous le minimum de 24 px
    # de WCAG 2.5.8 — et seul l'interrupteur répondait, pas le nom à côté.
    # Cinquante-neuf exemplaires, tous oubliés par la passe qui avait porté
    # le reste de l'app à 44 px.
    bloc = re.search(r"\n  \.switch\{([^}]*)\}", html).group(1)
    for axe in ("width", "height"):
        v = int(re.search(r"%s:(\d+)px" % axe, bloc).group(1))
        check(v >= 24, "l'interrupteur fait au moins 24 px de %s (%d)" % (axe, v))

    bloc = re.search(r"\n  \.source-row\{([^}]*)\}", html).group(1)
    h = re.search(r"min-height:(\d+)px", bloc)
    check(h is not None and int(h.group(1)) >= 44,
          "la ligne de source fait au moins 44 px de haut")
    check("cursor:pointer" in bloc, "et se donne pour cliquable")

    # C'est la LIGNE qui est le <label>, donc tout le rectangle bascule. Un
    # <label> dans un <label> étant invalide, l'interrupteur doit être un
    # <span> : c'est l'inverse exact de l'ancien balisage.
    # Ancré sur le gabarit d'une LIGNE, pas sur la boucle qui l'appelle : la
    # liste est passée d'un map direct à un rendu par familles, et le test
    # visait la boucle. Ce qu'il vérifie — la ligne est un label, la bascule
    # un span — ne dépend pas de la façon dont les lignes sont assemblées.
    gabarit = html[html.index("const ligne = f => `"):]
    gabarit = gabarit[:gabarit.index("</label>`;")]
    check('<label class="source-row">' in gabarit,
          "la ligne entière est le label de la case")
    check('<span class="switch">' in gabarit and '<label class="switch">' not in gabarit,
          "et l'interrupteur n'est plus un label imbriqué")

    # Les soixante bascules ne font plus un mur : elles sont rangées en cinq
    # familles repliées. Chaque source doit tomber dans UNE famille et une
    # seule — d'où un ordre de priorité, RockstarMag étant à la fois
    # spécialisée et francophone.
    corps = html[html.index("function familleSource("):]
    corps = corps[:corps.index("\n}")]
    for critere in ("f.official", "f.specialist", "news.google.com", 'f.lang === "fr"'):
        check(critere in corps, "la famille se décide aussi sur %s" % critere)
    familles = re.search(r"const FAMILLES_SOURCES = \[([^\]]*)\]", html).group(1)
    check(familles.count('"') // 2 == 5, "cinq familles déclarées")

    # LE piège, et il ne se voit pas dans le HTML : l'attribut `hidden` ne
    # vaut qu'un display:none de la feuille du NAVIGATEUR, que toute règle
    # d'auteur bat. Avec display:grid sur le corps de famille et sans cette
    # règle, les familles se rendaient DÉPLIÉES malgré leur hidden — la
    # liste faisait 3244 px, soit pire qu'avant le regroupement.
    check(".src-famille-corps[hidden]{display:none;}" in html,
          "un corps de famille masqué l'est vraiment, malgré son display:grid")

    # Le filtre commande les familles : chercher dans des sections repliées
    # sans les ouvrir ne montrerait rien, et le filtre aurait l'air cassé.
    corps = html[html.index("function filtreSources("):]
    corps = corps[:corps.index("\n}")]
    check("basculeFamille(" in corps, "le filtre ouvre les familles où il trouve")
    check("fam.hidden" in corps, "et masque celles où il ne trouve rien")
    check("Boolean(q)" in corps,
          "vider le filtre referme tout, sinon l'onglet redevient un mur")

    # Le « ? » faisait 18 px, exempté du minimum par un commentaire qui lui
    # attribuait un pseudo-élément qu'il n'avait pas. On vérifie désormais le
    # mécanisme, pas la phrase.
    bloc = re.search(r"\n  \.aide\{([^}]*)\}", html).group(1)
    cote = int(re.search(r"width:(\d+)px", bloc).group(1))
    check(cote >= 24, "le « ? » fait au moins 24 px de côté (%d)" % cote)
    check("position:relative" in bloc, "et ancre son pseudo-élément")
    apres = re.search(r"\.aide::after\{([^}]*)\}", html)
    check(apres is not None, ".aide étend sa zone de clic par un pseudo-élément")
    debord = re.search(r"inset:-(\d+)px", apres.group(1))
    check(debord is not None and cote + 2 * int(debord.group(1)) >= 44,
          "sa zone de clic atteint 44 px (%d + 2x%s)"
          % (cote, debord.group(1) if debord else "?"))

    # Un display posé en style inline l'emporte sur la feuille de style et
    # fait du bouton un CONTENEUR FLEX : son libellé cesse d'être centré et
    # remonte en haut de la boîte, de 8,5 px sur un bouton .small. Le défaut
    # avait déjà été rencontré et corrigé sur triggerRunBtn — et jamais
    # reporté sur les deux boutons du groupe push, qui l'ont gardé.
    check('style.display = "inline-flex"' not in html,
          "aucun JS ne pose un display de type flex pour montrer un bouton")
    check(html.count('style.display = token ? "" : "none"') >= 1
          or '.style.display = "";' in html,
          "montrer un bouton rend la main à la feuille de style (chaîne vide)")

    # Le filet, pour que le piège ne puisse plus se refermer : même devenu
    # conteneur flex, le bouton centre son contenu.
    bloc = re.search(r"\n  button\{([^}]*)\}", html).group(1)
    check("align-items:center" in bloc and "justify-content:center" in bloc,
          "le bouton centre son libellé même s'il devient un conteneur flex")

    # « Les textes sont trop collés au bouton » : .small n'avait que 10 px de
    # rembourrage latéral, le plus étroit du panneau, là où le bouton
    # ordinaire en a 14. Le bouton « Fermer » en avait 8.
    ordinaire = int(re.search(r"padding:\d+px (\d+)px", bloc).group(1))
    for sel in ("button.small", r"\.settings-title button"):
        regle = re.search(r"%s\{([^}]*)\}" % sel, html).group(1)
        lat = int(re.search(r"padding:\d+px (\d+)px", regle).group(1))
        check(lat >= ordinaire,
              "%s laisse au moins autant d'air que le bouton ordinaire "
              "(%d px contre %d)" % (sel.replace("\\", ""), lat, ordinaire))

    # Un groupe d'actions tient sur UNE rangée, à largeurs égales. Avec des
    # boutons dimensionnés par leur texte, le dernier partait à la ligne, et
    # pas le même selon le groupe : « Désactiver » seul ici, « Oublier » seul
    # là. Deux mises en page pour deux groupes de trois boutons.
    bloc = re.search(r"\n  \.setting-buttons\{([^}]*)\}", html).group(1)
    check("flex-wrap:nowrap" in bloc, "un groupe d'actions ne se scinde pas")
    bloc = re.search(r"\.setting-buttons button\{([^}]*)\}", html).group(1)
    check("flex:1 1 0" in bloc, "ses boutons ont tous la même largeur")
    check("white-space:nowrap" in bloc, "et aucun libellé ne se coupe en deux")

    # Sous 380 px, trois boutons ne tiennent plus sans qu'un libellé déborde
    # de sa boîte. Le repli est explicite, et son seuil est calculé.
    media = re.search(r"@media \(max-width:(\d+)px\)\{\s*\.setting-buttons\{flex-wrap:wrap;\}", html)
    check(media is not None,
          "sous une largeur donnée, le retour à la ligne reprend ses droits")
    check(media is not None and 340 <= int(media.group(1)) <= 400,
          "et ce seuil est celui d'un téléphone étroit (%s px)"
          % (media.group(1) if media else "?"))

    # « Il n'y a pas d'espace entre les boutons et les textes » : la ligne de
    # bilan était collée au bas des boutons, et comme elle suit souvent un
    # bouton rouge, elle semblait en faire partie.
    bloc = re.search(r"\n  \.token-status\{([^}]*)\}", html).group(1)
    marge = re.search(r"margin-top:(\d+)px", bloc)
    check(marge is not None and int(marge.group(1)) >= 8,
          "le bilan respire sous les boutons (%s)"
          % (marge.group(1) + " px" if marge else "aucune marge"))

    # La dérogation elle-même : chaque sélecteur qui y figure doit tenir son
    # engagement, sinon c'est une porte ouverte à la prochaine régression.
    ligne = re.search(r"([^\n]*)\{min-height:0;\}", html).group(1)
    for sel in [s.strip() for s in ligne.split(",")]:
        nom = sel.lstrip(".")
        etendu = re.search(r"\%s::(?:after|before)\{[^}]*inset:" % sel, html) is not None
        absolu = re.search(r"\%s\{[^}]*position:absolute" % sel, html) is not None
        check(etendu or absolu,
              "%s déroge aux 44 px en tenant sa promesse (pseudo-élément ou position absolue)"
              % sel)


def test_panneau_parametres_accessible():
    print("\n[app] le panneau ne dit plus ses états par la seule couleur")
    import re
    html = open("docs/index.html", encoding="utf-8").read()
    deb = html.index("<!-- ---------- Panneau Paramètres")
    panneau = html[deb:html.index("<!-- ---------- Modale Aperçu article")]

    # La sélection ne vivait que dans une classe CSS : un lecteur d'écran
    # annonçait trois boutons identiques, pour les onglets comme pour le thème.
    for barre, combien in (("panneau-tabs", 4), ("theme-toggle", 3)):
        bloc = panneau[panneau.index(barre):]
        bloc = bloc[:bloc.index("</div>")]
        check(bloc.count('aria-pressed=') == combien,
              "les %d boutons de .%s annoncent leur état" % (combien, barre))
        check(bloc.count('aria-pressed="true"') <= 1,
              ".%s n'en déclare jamais deux enfoncés à la fois" % barre)

    # Et le JS doit les tenir à jour, sinon l'attribut ment dès le premier clic.
    for fn in ("updateThemeButtons", "ongletParam"):
        corps = html[html.index("function %s(" % fn):]
        corps = corps[:corps.index("\n}")]
        check('setAttribute("aria-pressed"' in corps,
              "%s met l'attribut à jour, il ne fait pas que poser une classe" % fn)

    # Les onglets d'ARTICLES avaient le même défaut que ceux du panneau, et
    # n'avaient pas été corrigés avec eux : ils annonçaient quatre boutons
    # identiques à un lecteur d'écran.
    corps = html[html.index("function marqueActif("):]
    corps = corps[:corps.index("\n}")]
    check('setAttribute("aria-pressed"' in corps and 'classList.toggle("active"' in corps,
          "une bascule dit son état par la couleur ET par aria-pressed")
    for fn in ("setTab", "setLang", "setFilter"):
        bloc = html[html.index("function %s(" % fn):]
        bloc = bloc[:bloc.index("\n}")]
        check('classList.toggle("active"' not in bloc,
              "%s passe par marqueActif au lieu de poser la classe seule" % fn)
        check("marqueActif(" in bloc, "%s marque bien ses boutons" % fn)
    for ident in ("tabAll", "tabRockstar", "filterAll", "tabLangAll"):
        bloc = html[html.rindex("<", 0, html.index('id="%s"' % ident)):]
        bloc = bloc[:bloc.index(">") + 1]
        check("aria-pressed=" in bloc,
              "%s déclare son état initial dans le balisage" % ident)

    # Aucun champ du panneau ne doit tenir son nom d'un seul placeholder :
    # il disparaît à la première frappe, et n'en est pas un pour les outils
    # d'assistance. Il n'y avait aucun label for= dans tout le fichier.
    for champ in re.finditer(r"<(input|textarea)\b[^>]*>", panneau):
        balise = champ.group(0)
        m = re.search(r'id="([^"]+)"', balise)
        if not m or balise.startswith("<input type=\"checkbox"):
            continue
        ident = m.group(1)
        nomme = ('aria-label=' in balise
                 or 'aria-labelledby=' in balise
                 or ('<label for="%s"' % ident) in panneau)
        check(nomme, "le champ %s porte un nom lisible par un lecteur d'écran" % ident)

    # Le « ? » se greffe sur la PREMIÈRE explication repliée du groupe. Si
    # celle-ci vit dans un bloc lui-même masqué, le bouton ne révèle rien :
    # c'était le cas du groupe des notifications (retiré le 03/11/2026), dont le
    # « ? » ouvrait un texte enfermé dans .bloc-replie.
    def dans_un_bloc_replie(fragment, pos):
        """Vrai si pos tombe À L'INTÉRIEUR d'un <div class="bloc-replie">.
        L'ordre d'apparition ne suffit pas : une explication peut très bien
        suivre le bloc replié sans être dedans."""
        profondeur, replie = 0, None
        for m in re.finditer(r"<div\b[^>]*>|</div>", fragment):
            if m.start() >= pos:
                break
            if m.group(0).startswith("</"):
                profondeur -= 1
                if replie is not None and profondeur <= replie:
                    replie = None
            else:
                if replie is None and "bloc-replie" in m.group(0):
                    replie = profondeur
                profondeur += 1
        return replie is not None

    # La cause de fond, prise à la racine plutôt qu'au cas par cas : le « ? »
    # ne vise qu'un enfant DIRECT du groupe. Sans cela il se greffait sur
    # n'importe quelle explication repliée, bloc annexe compris.
    corps = html[html.index("function greffeAides("):]
    corps = corps[:corps.index("\n}")]
    check(':scope > .setting-desc[hidden]' in corps,
          "le « ? » ne vise qu'une explication enfant direct du groupe")

    # Et réciproquement : une explication repliée à l'intérieur d'un bloc
    # annexe n'aurait plus aucun bouton pour l'ouvrir. Elle serait morte.
    for m in re.finditer(r'class="setting-desc" hidden', panneau):
        check(not dans_un_bloc_replie(panneau, m.start()),
              "aucune explication repliée n'est enfermée dans un bloc annexe, "
              "où plus rien ne pourrait l'ouvrir")


def test_panneau_parametres_structure():
    print("\n[app] la structure du panneau ne piège plus le doigt")
    import re
    html = open("docs/index.html", encoding="utf-8").read()
    deb = html.index("<!-- ---------- Panneau Paramètres")
    panneau = html[deb:html.index("<!-- ---------- Modale Aperçu article")]

    # Les Réglages sont une PAGE (07/11/2026), plus un pop-up : une section sous
    # l'entête de l'app, sans rôle de dialogue, sans fond figé. Les rubriques
    # restent collées EN HAUT pour rester atteignables tout en défilant.
    check('class="panneau-entete"' in panneau and '<section class="page-reglages" id="settingsOverlay"' in panneau,
          "le titre est dans une page (section), pas dans un pop-up")
    check('role="dialog"' not in panneau.split('<div class="panneau-onglet"')[0]
          and 'aria-modal' not in panneau.split('<div class="panneau-onglet"')[0],
          "elle ne déclare plus de rôle de dialogue ni de modalité")
    bloc = re.search(r"\n  \.panneau-tabs\{([^}]*)\}", html).group(1)
    check("position:sticky" in bloc and "top:0" in bloc,
          "et les rubriques restent collées en haut de l'écran")
    check(re.search(r"#settingsOverlay \.settings-panel\{[^}]*padding:\s*0", html) is not None
          and "body.vue-reglages main" in html,
          "la page n'a plus de cadre de pop-up, et masque le fil tant qu'elle est ouverte")
    check(panneau.index('<div class="panneau-tabs">') < panneau.index('data-onglet="aff"'),
          "les rubriques sont AU-DESSUS des cartes")

    # Deux zones de défilement imbriquées : on ne sait jamais laquelle on
    # pousse. La liste défilait chez elle pour garder les boutons du bas
    # atteignables — l'entête collante a rendu ce prétexte caduc.
    bloc = re.search(r"\.panneau-onglet #sourceList\{([^}]*)\}", html).group(1)
    check("overflow-y" not in bloc and "max-height" not in bloc,
          "la liste des sources ne défile plus dans son coin")

    # Les mots-clés ont leur rubrique (07/11/2026) : cinquante-neuf bascules
    # les enterraient dans la même page que les sources.
    flt = panneau[panneau.index('data-onglet="flt"'):panneau.index('data-onglet="src"')]
    src = panneau[panneau.index('data-onglet="src"'):panneau.index('data-onglet="adv"')]
    check('id="keywordsInput"' in flt and 'id="spoilerMode"' in flt
          and 'id="keywordsInput"' not in src and 'id="sourceList"' in src,
          "les mots-clés et le mode sans spoiler sont dans Filtres, la liste dans Sources")

    # Les quatre rubriques de la barre du bas, avec leur icône Material.
    barre = panneau[panneau.index('<div class="panneau-tabs">'):panneau.index('data-onglet="aff"')]
    check([x for x in re.findall(r'data-cible="([a-z]+)"', barre)] == ["aff", "flt", "src", "adv"]
          and all(("#i-" + n) in barre for n in ("palette", "filter_alt", "rss_feed", "save")),
          "la barre des rubriques porte Apparence, Filtres, Sources et Données, chacune avec son icône")
    bloc = re.search(r"\n  \.panneau-tabs\{([^}]*)\}", html).group(1)
    check("position:sticky" in bloc and "top:0" in bloc,
          "et cette barre reste collée en haut de la page")

    # Plus d'intertitres : un seul style de titre (l'étiquette de carte), et
    # « Réinitialiser » seul dans sa carte « Zone sensible », en bas des Données.
    onglet = panneau[panneau.index('data-onglet="adv"'):panneau.index('</section>')]
    check('class="panneau-section"' not in panneau and 'Notifications</h3>' not in onglet,
          "plus d'intertitre h3 : un seul style de titre dans tout le panneau")
    check('class="setting-group zone-sensible"' in onglet
          and onglet.rindex("resetSettings()") > onglet.index("zone-sensible")
          and panneau.count("resetSettings()") == 1,
          "« Réinitialiser » est seul, dans la carte « Zone sensible »")
    check("settings-actions" not in html, "l'ancienne barre d'actions du bas a disparu")

    # Un onglet « Affichage » qui contenait un groupe « Affichage » : le même
    # mot à deux niveaux de hiérarchie ne dit plus rien.
    onglet = panneau[panneau.index('data-onglet="aff"'):]
    onglet = onglet[:onglet.index('data-onglet="src"')]
    check('<span class="setting-label">Affichage</span>' not in onglet,
          "aucun groupe ne reprend le nom de l'onglet qui le contient")

    # Les actions destructives ne ressemblent plus à leurs voisines.
    # « Oublier » et non « Oublier ce jeton » : à trois boutons par rangée,
    # le libellé long ne tenait pas dans son tiers. Le groupe s'intitule
    # « Déclenchement à distance » et la ligne d'état juste en dessous parle
    # du jeton — le mot n'avait pas besoin d'être redit sur le bouton.
    for libelle in ("Réinitialiser", "Tout désactiver", "Oublier"):
        motif = r'<button[^>]*class="[^"]*danger[^"]*"[^>]*>%s<' % re.escape(libelle)
        check(re.search(motif, panneau) is not None,
              "« %s » est cerné de rouge, pas déguisé en bouton ordinaire" % libelle)
    check("Oublier ce token" not in panneau,
          "« token » et « jeton » ne cohabitent plus dans le même groupe")

    # Éteindre cinquante-neuf sources d'un geste efface une sélection que
    # « Tout activer » ne rend pas.
    corps = html[html.index("async function toutesSources("):]
    corps = corps[:corps.index("\n}")]
    check("demandeConfirmation(" in corps and "if(!ok) return;" in corps,
          "« Tout désactiver » demande confirmation")
    check(corps.index("if(!actif)") < corps.index("demandeConfirmation("),
          "mais « Tout activer » n'en demande pas : il se défait tout seul")

    # Un pluriel français ne se fabrique pas en collant un « s » : le premier
    # compteur affichait « 42 mot-clés » et « aucun exclusion ».
    corps = html[html.index("function majCompteurMots("):]
    corps = corps[:corps.index("\n}")]
    check('(uniques.size > 1 ? plusieurs : un)' in corps,
          "le compteur reçoit ses formes en toutes lettres")
    check('"aucun mot-clé"' in html and '"aucune exclusion"' in html,
          "singulier, pluriel et négation sont donnés par l'appelant")


def _pixels_png(chemin):
    """Décode un PNG en lignes de pixels. Écrit à la main : le dépôt n'a pas
    Pillow, et l'ajouter pour vérifier quatre icônes serait disproportionné."""
    import struct, zlib
    d = open(chemin, "rb").read()
    largeur, hauteur, profondeur, couleur = struct.unpack(">IIBB", d[16:26])
    canaux = {0: 1, 2: 3, 4: 2, 6: 4}[couleur]
    bpp = canaux * profondeur // 8
    pas = largeur * bpp
    idat = b""
    i = 8
    while i < len(d):
        taille = struct.unpack(">I", d[i:i + 4])[0]
        if d[i + 4:i + 8] == b"IDAT":
            idat += d[i + 8:i + 8 + taille]
        i += 12 + taille
    brut = zlib.decompress(idat)
    lignes = []
    precedente = bytearray(pas)
    position = 0
    for _ in range(hauteur):
        filtre = brut[position]; position += 1
        ligne = bytearray(brut[position:position + pas]); position += pas
        if filtre:
            for x in range(pas):
                a = ligne[x - bpp] if x >= bpp else 0
                b = precedente[x]
                c = precedente[x - bpp] if x >= bpp else 0
                if filtre == 1: ligne[x] = (ligne[x] + a) & 255
                elif filtre == 2: ligne[x] = (ligne[x] + b) & 255
                elif filtre == 3: ligne[x] = (ligne[x] + (a + b) // 2) & 255
                else:
                    pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                    pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                    ligne[x] = (ligne[x] + pr) & 255
        lignes.append(bytes(ligne))
        precedente = ligne
    return largeur, hauteur, bpp, lignes



def test_archive_mensuelle():
    print("\n[archive] ce qui sort de la fenêtre ne sort pas du projet")
    import feed_store, json, os, shutil, tempfile
    from datetime import datetime, timedelta, timezone

    rep = tempfile.mkdtemp(prefix="archive-")
    try:
        base = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)

        def art(n, quand=None, titre=None):
            return {"link": "https://x.test/%d" % n,
                    "title": titre or "titre %d" % n,
                    "date": (quand or base - timedelta(minutes=n)).isoformat()}

        # Trois mois, pour vérifier que le rangement suit la DATE de
        # l'article et pas l'ordre dans lequel on les donne.
        melange = [art(1), art(2, base - timedelta(days=40)),
                   art(3), art(4, base - timedelta(days=80))]
        feed_store.archiver(melange, rep)
        check(sorted(n for n in os.listdir(rep)) == ["2026-08.json", "2026-10.json",
                                                     "2026-11.json"],
              "un fichier par mois, nommé d'après la date des articles")
        check(len(feed_store.lire_mois("2026-11", rep)) == 2,
              "et chaque article tombe dans le bon (2 en novembre)")

        # LE point de toute l'affaire : la fenêtre élague, l'archive garde.
        # Sans cette vérification, tout le reste ne serait que du rangement.
        fenetre = [art(1)]
        feed_store.archiver(fenetre, rep)
        garde = {i["link"] for i in feed_store.lire_mois("2026-11", rep)}
        check("https://x.test/3" in garde,
              "un article disparu de la fenêtre reste dans son mois")

        # Idempotence : rejouer le même passage ne doit produire AUCUNE
        # écriture. Sinon le robot signerait vingt-quatre commits par jour
        # sur des fichiers dont pas un octet n'a bougé.
        feed_store.archiver(melange, rep)
        check(feed_store.archiver(melange, rep) == {},
              "rejouer un passage identique ne réécrit rien")

        # Un article mis à jour (source supplémentaire, miniature trouvée)
        # DOIT être réécrit : c'est la version de la fenêtre qui fait foi.
        enrichi = dict(art(1))
        enrichi["extraSources"] = [{"source": "ailleurs"}]
        check(feed_store.archiver([enrichi], rep) != {},
              "un article enrichi depuis est bien réécrit")
        relu = {i["link"]: i for i in feed_store.lire_mois("2026-11", rep)}
        check(relu["https://x.test/1"].get("extraSources"),
              "et c'est la version enrichie qui est gardée")

        # Le mois de la sortie. 2500 est un plafond par FICHIER, pas par
        # mois : au-delà le mois est tranché, sinon novembre 2026 ferait un
        # seul fichier de plusieurs dizaines de Mo.
        gros = [art(n) for n in range(feed_store.ARCHIVE_MAX_PAR_FICHIER * 2 + 7)]
        feed_store.archiver(gros, rep)
        tranches = feed_store.tranches_du_mois("2026-11", rep)
        check(len(tranches) == 3,
              "un mois de sortie est coupé en tranches (%d ici)" % len(tranches))
        check(os.path.basename(tranches[0]) == "2026-11.json",
              "la première tranche garde le nom nu, celui qu'on tape à la main")
        check(len(feed_store.lire_mois("2026-11", rep)) == len(gros),
              "et la relecture les recolle sans en perdre un (%d)" % len(gros))

        # Un mois qui rétrécit ne doit pas laisser de tranche orpheline : le
        # site la servirait encore alors que l'index ne la cite plus.
        for nom in os.listdir(rep):
            os.remove(os.path.join(rep, nom))
        feed_store.archiver(gros, rep)
        feed_store.archiver([art(1)], rep)
        # rejouer depuis un sous-ensemble ne rétrécit RIEN (c'est voulu),
        # donc on force le cas en repartant d'un répertoire propre.
        petit = tempfile.mkdtemp(prefix="archive-petit-")
        try:
            feed_store.archiver(gros, petit)
            avant = len(feed_store.tranches_du_mois("2026-11", petit))
            for nom in os.listdir(petit):
                os.remove(os.path.join(petit, nom))
            feed_store.archiver([art(1)], petit)
            check(avant == 3 and len(feed_store.tranches_du_mois("2026-11", petit)) == 1,
                  "un mois qui rétrécit ne laisse pas de tranche orpheline")
        finally:
            shutil.rmtree(petit, ignore_errors=True)

        # L'index : c'est le seul fichier que l'app lit pour savoir quoi
        # demander. Il porte le POIDS autant que le nombre, sans quoi l'app
        # ne peut pas prévenir avant un téléchargement de plusieurs Mo.
        index = feed_store.ecrire_index_archives(rep)
        check(os.path.exists(os.path.join(rep, "index.json")),
              "l'index est écrit dans le répertoire des archives")
        check([e["mois"] for e in index["mois"]] ==
              sorted([e["mois"] for e in index["mois"]], reverse=True),
              "les mois y sont du plus récent au plus ancien")
        nov = next(e for e in index["mois"] if e["mois"] == "2026-11")
        check(nov["articles"] == len(gros),
              "l'index annonce le vrai nombre d'articles du mois")
        check(all(f["octets"] > 0 for f in nov["fichiers"]),
              "et le poids de chaque tranche, pour prévenir avant de télécharger")
        check(index["articles"] == sum(e["articles"] for e in index["mois"]),
              "le total de l'index est la somme de ses mois")
        check("index.json" not in [f["fichier"] for e in index["mois"]
                                   for f in e["fichiers"]],
              "l'index ne se liste pas lui-même comme un mois")

        # Un article sans lien n'est pas archivable : il n'a pas d'identité,
        # donc la fusion par lien le dupliquerait à chaque passage.
        avant = len(feed_store.lire_mois("2026-11", rep))
        feed_store.archiver([{"title": "sans lien", "date": base.isoformat()}], rep)
        check(len(feed_store.lire_mois("2026-11", rep)) == avant,
              "un article sans lien est ignoré plutôt que dupliqué sans fin")

        # LE cas qui a failli coûter cher. Une tranche illisible n'est pas
        # une tranche vide : réécrire le mois à partir de ce qu'on a pu lire
        # remplacerait son contenu par un sous-ensemble, et l'archive étant
        # le dernier endroit où vivent les articles sortis de la fenêtre,
        # ils disparaîtraient pour de bon.
        #
        # Mesuré avant le correctif : un mois de 6000 articles en trois
        # tranches, une seule tronquée, et le passage suivant en emportait
        # 2500 définitivement, sans un mot.
        avant_corruption = len(feed_store.lire_mois("2026-11", rep))
        tranches_avant = len(feed_store.tranches_du_mois("2026-11", rep))
        with open(os.path.join(rep, "2026-11.2.json"), "w", encoding="utf-8") as f:
            f.write("{ceci n'est pas du JSON")
        lisible = len(feed_store.lire_mois("2026-11", rep))
        check(0 < lisible < avant_corruption,
              "une tranche corrompue ne fait pas disparaître tout le mois "
              "en LECTURE (%d articles encore lisibles)" % lisible)

        # Et surtout : le passage suivant ne doit RIEN réécrire de ce mois.
        check(feed_store.archiver([art(1)], rep) == {},
              "un mois dont une tranche est illisible n'est pas réécrit")
        check(len(feed_store.tranches_du_mois("2026-11", rep)) == tranches_avant,
              "ses tranches saines sont toutes encore là")
        check(len(feed_store.lire_mois("2026-11", rep)) == lisible,
              "et rien n'a été effacé : perdre un passage vaut mieux "
              "qu'effacer une tranche")

        # Le lecteur, lui, reste au mieux : l'app et l'audit préfèrent la
        # moitié d'un mois à rien du tout. C'est `_lire_tranches` qui porte
        # la distinction, et elle doit rester explicite.
        _, casses = feed_store._lire_tranches("2026-11", rep)
        check(casses == ["2026-11.2.json"],
              "la tranche fautive est nommée, pas juste sautée en silence")
    finally:
        shutil.rmtree(rep, ignore_errors=True)




def test_un_lien_nest_range_que_dans_un_mois():
    print("\n[archive] un article republié ne reste pas dans deux mois")
    import feed_store, fetch_feeds as ff
    import json, os, shutil, tempfile
    from datetime import datetime, timezone

    rep = tempfile.mkdtemp(prefix="dedoublon-")
    try:
        lien = "https://media.test/gta-6-questions"

        def art(quand, titre):
            return {"link": lien, "title": titre, "date": quand.isoformat()}

        # LE CAS RÉEL, et pas une construction. Mesuré sur l'archive le
        # 13/10/2026 : 6 articles rangés dans deux mois à la fois, tous le
        # même motif — un média republie sous la MÊME URL avec une date
        # fraîche, parfois un nouveau titre (« 7 Major GTA 6 Questions »
        # devenu « 12 Biggest GTA 6 Questions »). archiver range la copie
        # neuve dans le nouveau mois et ne relit jamais l'ancien.
        septembre = datetime(2026, 9, 15, 21, 35, tzinfo=timezone.utc)
        octobre = datetime(2026, 10, 6, 21, 35, tzinfo=timezone.utc)
        feed_store.archiver([art(septembre, "7 Major GTA 6 Questions")], rep)
        feed_store.archiver([art(octobre, "12 Biggest GTA 6 Questions")], rep)

        deux = [m for m in ("2026-09", "2026-10")
                if any(i["link"] == lien for i in feed_store.lire_mois(m, rep))]
        check(deux == ["2026-09", "2026-10"],
              "sans dédoublonnage, l'article existe bien dans les DEUX mois "
              "— c'est la panne qu'on corrige, pas une hypothèse")

        n, mois = feed_store.dedoublonne_archives(rep)
        check(n == 1 and mois == ["2026-09"],
              "le dédoublonnage en retire un, et ne réécrit que le mois "
              "qui perd quelque chose (%d, %s)" % (n, mois))
        check(not feed_store.lire_mois("2026-09", rep),
              "la copie orpheline de septembre est partie")
        reste = feed_store.lire_mois("2026-10", rep)
        check(len(reste) == 1 and reste[0]["title"] == "12 Biggest GTA 6 Questions",
              "et c'est la version la PLUS RÉCENTE qui survit, pas la première "
              "archivée — c'est elle que le média a mise à jour")

        check(feed_store.dedoublonne_archives(rep) == (0, []),
              "rejouer ne retire rien et ne réécrit rien : sinon le robot "
              "signerait un commit par passage sur des mois révolus")

        # Le sens inverse : une date CORRIGÉE vers le passé. Le gagnant
        # reste le plus récent, donc c'est la copie d'octobre — mais il ne
        # doit rester qu'une copie dans tous les cas.
        feed_store.archiver([art(datetime(2026, 8, 2, tzinfo=timezone.utc),
                                 "titre d'août")], rep)
        n, _ = feed_store.dedoublonne_archives(rep)
        total = sum(len(feed_store.lire_mois(m, rep))
                    for m in feed_store.mois_archives(rep))
        check(n == 1 and total == 1,
              "une date corrigée vers le passé laisse elle aussi une seule "
              "copie (%d retiré, %d au total)" % (n, total))

        # LE PIÈGE QUE J'AI ÉCRIT PUIS CORRIGÉ. Deux copies du même lien
        # dans le MÊME mois (deux tranches d'un gros mois) : retirer « le
        # lien » du mois emporterait aussi le gagnant, et le doublon
        # deviendrait une disparition. On reconstruit donc le mois à partir
        # des gagnants, jamais en filtrant par lien.
        jumeau = tempfile.mkdtemp(prefix="dedoublon-jumeau-")
        try:
            a = art(octobre, "ancien")
            b = art(datetime(2026, 10, 9, tzinfo=timezone.utc), "récent")
            feed_store.ecrire_mois("2026-10", [a], jumeau)
            with open(os.path.join(jumeau, "2026-10.2.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"mois": "2026-10", "tranche": 2, "tranches": 2,
                           "items": [b]}, f)
            n, _ = feed_store.dedoublonne_archives(jumeau)
            restant = feed_store.lire_mois("2026-10", jumeau)
            check(n == 1 and len(restant) == 1 and restant[0]["title"] == "récent",
                  "deux copies dans le même mois : il en reste UNE, la "
                  "récente — pas zéro (%d retiré, %d restant)"
                  % (n, len(restant)))
        finally:
            shutil.rmtree(jumeau, ignore_errors=True)

        # Le garde-fou habituel. Une tranche illisible veut dire « je ne
        # sais pas ce qu'il y avait dedans ». On ne retire aucune copie en
        # se fiant à un mois qu'on ne sait pas lire, et on ne le réécrit pas.
        casse = tempfile.mkdtemp(prefix="dedoublon-casse-")
        try:
            feed_store.archiver([art(septembre, "septembre")], casse)
            feed_store.archiver([art(octobre, "octobre")], casse)
            with open(os.path.join(casse, "2026-09.2.json"), "w",
                      encoding="utf-8") as f:
                f.write("{pas du JSON")
            n, mois = feed_store.dedoublonne_archives(casse)
            check(n == 0 and mois == [],
                  "un mois dont une tranche est illisible n'est ni lu ni "
                  "réécrit par le dédoublonnage")
            check(any(i["link"] == lien
                      for i in feed_store.lire_mois("2026-09", casse)),
                  "et sa copie reste en place plutôt que d'être retirée "
                  "sur une lecture partielle")
        finally:
            shutil.rmtree(casse, ignore_errors=True)
    finally:
        shutil.rmtree(rep, ignore_errors=True)

    # Le dédoublonnage ne sert à rien s'il n'est pas appelé, et il doit
    # l'être APRÈS archiver — qui vient peut-être d'écrire la copie neuve —
    # et AVANT l'index, qui compte.
    src = open("fetch_feeds.py", encoding="utf-8").read()
    check(src.index("feed_store.archiver(")
          < src.index("feed_store.dedoublonne_archives(")
          < src.index("feed_store.ecrire_index_archives()"),
          "main() dédoublonne entre l'archivage et l'écriture de l'index")


def test_laudit_surveille_larchive():
    print("\n[archive] l'audit voit les pannes de l'archive, pas seulement sa taille")
    import audit_donnees, feed_store
    import os, shutil, tempfile

    # L'archive est écrite à chaque passage et relue par personne. Un
    # fichier tronqué, un index périmé, un mois qui se vide : rien ne le
    # signalerait, et on s'en apercevrait le jour où l'on chercherait
    # quelque chose d'ancien — c'est-à-dire trop tard, la fenêtre l'ayant
    # depuis longtemps oublié. D'où cet audit, et d'où ce contrôle : un
    # audit qu'on ne met jamais en échec exprès ne prouve rien.
    rep = tempfile.mkdtemp(prefix="t-audit-arch-")
    autres = []
    try:
        fenetre = {"items": [
            {"link": "https://a.fr/%d" % n, "title": "t",
             "date": "2026-09-%02dT10:00:00+00:00" % (n % 9 + 1)}
            for n in range(20)]}

        def prepare():
            r = tempfile.mkdtemp(prefix="t-audit-arch-")
            autres.append(r)
            feed_store.archiver(fenetre["items"], r)
            feed_store.ecrire_index_archives(r)
            return r

        def codes(data=fenetre, r=None):
            return {a["code"] for a in audit_donnees.audite_archive(data, r or rep)}

        feed_store.archiver(fenetre["items"], rep)
        feed_store.ecrire_index_archives(rep)

        check(codes() == {"archive"},
              "une archive saine ne signale rien d'autre que son bilan")

        # LA panne qui compte : un article de la fenêtre absent de
        # l'archive. C'est l'invariant que l'archive existe pour tenir ;
        # s'il tombe, des articles disparaissent pour de bon.
        gonfle = {"items": fenetre["items"] + [
            {"link": "https://a.fr/perdu", "title": "t",
             "date": "2026-09-01T10:00:00+00:00"}]}
        check("archive-incomplete" in codes(gonfle),
              "un article de la fenêtre absent de l'archive est signalé GRAVE")
        check(all(a["gravite"] == "grave"
                  for a in audit_donnees.audite_archive(gonfle, rep)
                  if a["code"] == "archive-incomplete"),
              "et c'est bien la gravité maximale, pas un simple avertissement")

        # L'index est la seule chose que l'app lit. Un index qui annonce un
        # fichier absent l'envoie chercher dans le vide.
        r = prepare()
        nom = [n for n in os.listdir(r) if n != "index.json"][0]
        os.remove(os.path.join(r, nom))
        check("archive-fichier-manquant" in codes(r=r),
              "un fichier annoncé par l'index et absent du disque est signalé")

        # L'inverse : un fichier que l'index ne cite pas ne sera jamais
        # demandé. Ses articles existent et personne ne les verra.
        r = prepare()
        shutil.copy(os.path.join(r, nom if os.path.exists(os.path.join(r, nom))
                                 else [n for n in os.listdir(r) if n != "index.json"][0]),
                    os.path.join(r, "2025-01.json"))
        check("archive-fichier-orphelin" in codes(r=r),
              "un fichier présent mais absent de l'index est signalé")

        r = prepare()
        with open(os.path.join(r, "index.json"), "w", encoding="utf-8") as f:
            f.write("{ceci n'est pas du JSON")
        check("archive-index-illisible" in codes(r=r),
              "un index illisible est signalé plutôt que de faire planter l'audit")

        # Une tranche illisible gèle son mois : le robot refuse de le
        # réécrire, donc il n'accueillera plus rien tant que ce n'est pas
        # réparé. Un gel silencieux serait pire que la panne.
        r = prepare()
        casse = [n for n in os.listdir(r) if n != "index.json"][0]
        with open(os.path.join(r, casse), "w", encoding="utf-8") as f:
            f.write("{tronqué")
        trouve = audit_donnees.audite_archive(fenetre, r)
        check("archive-tranche-illisible" in {a["code"] for a in trouve},
              "une tranche illisible est signalée par l'audit")
        check(all(a["gravite"] == "grave" for a in trouve
                  if a["code"] == "archive-tranche-illisible"),
              "et en GRAVE : c'est un mois gelé, pas un détail")

        # Absence d'archive : anomalie SEULEMENT si la fenêtre a du contenu.
        # Un dépôt tout neuf n'a rien à se reprocher.
        vide = tempfile.mkdtemp(prefix="t-audit-vide-")
        autres.append(vide)
        check("archive-absente" in codes(r=vide),
              "pas d'archive alors que la fenêtre a des articles : signalé")
        check(codes({"items": []}, r=vide) == set(),
              "pas d'archive et pas d'articles : rien à signaler, c'est un début")
    finally:
        shutil.rmtree(rep, ignore_errors=True)
        for r in autres:
            shutil.rmtree(r, ignore_errors=True)


def test_rafale_officielle_du_jour_j():
    print("\n[rafale] une rafale d'annonces officielles ne ment pas sur ce qu'elle cache")
    import discord_notify as dn, feed_store
    import contextlib, io, json
    from datetime import datetime, timedelta, timezone

    envois = []
    url, envoi = dn.DISCORD_WEBHOOK_URL, dn.send_discord_with_retry
    dn.DISCORD_WEBHOOK_URL = "https://discord.test/webhook"
    dn.send_discord_with_retry = lambda e, t, max_attempts=3, repli=None: (envois.append((t, e)) or True)
    base = datetime.now(timezone.utc)

    def officiels(n):
        return [{"title": "Rockstar publie une annonce officielle numero %d sur "
                          "Grand Theft Auto VI" % k,
                 "link": "https://www.rockstargames.com/newswire/article/a%d" % k,
                 "source": "Rockstar Games (officiel EN)", "official": True,
                 "date": (base - timedelta(minutes=k)).isoformat()} for k in range(n)]

    def rafale(n):
        envois.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            dn.send_message(officiels(n), [], None, 0, feed_store.libelle_officiels(n))
        return list(envois)

    try:
        # Depuis le 29/10/2026 une rafale n'est plus une suite de cartes mais
        # UNE section de cinq liens qui dit combien elle en cache. Mesuré le
        # 08/10 sur le fil réel : 16 officiels en une heure, 27 dans la
        # journée — la rafale n'est pas théorique.
        for n in (16, 40, 150):
            e = rafale(n)
            check(len(e) == 1 and len(e[0][1]["embeds"]) == 1,
                  "[rafale] %d officiels d'un coup font UN message d'une carte, pas %d"
                  % (n, len(e)))

        # LE DÉFAUT TROUVÉ PAR LA RÉPÉTITION DU 13/10/2026 : un compte juste
        # dans le titre et un corps qui en listait moins sans le dire. Ce qui
        # doit tenir, c'est l'ARITHMÉTIQUE : lignes listées + « + N » = le
        # total du titre. Le nombre est lu, jamais écrit en dur.
        import re as _re
        for n in (6, 16, 150):
            carte = rafale(n)[0][1]["embeds"][0]
            desc = carte["description"]
            check(len(desc) <= 4096,
                  "[rafale] %d officiels : la description reste sous la limite Discord (%d)" % (n, len(desc)))
            listees = desc.count("](<")
            cache = _re.search(r"\+ (\d+) autres? dans l'app", desc)
            total = int(_re.search(r"· (\d+)$", carte["title"]).group(1))
            check(cache is not None and listees + int(cache.group(1)) == total == n,
                  "[rafale] %d officiels : listées + annoncées non listées = le total du titre "
                  "(%d + %s = %d)" % (n, listees, cache.group(1) if cache else "?", total))
        # Une petite rafale n'est pas amputée pour autant.
        carte = rafale(5)[0][1]["embeds"][0]
        check(carte["description"].count("](<") == 5 and "autres" not in carte["description"],
              "[rafale] cinq officiels sont listés tous les cinq, sans « + 0 autres »")
    finally:
        dn.DISCORD_WEBHOOK_URL, dn.send_discord_with_retry = url, envoi

    # Le message ordinaire ne grossit pas avec le volume : une seule
    # notification, même le jour où neuf cents articles tombent.
    envois.clear()
    url, envoi = dn.DISCORD_WEBHOOK_URL, dn.send_discord_with_retry
    dn.DISCORD_WEBHOOK_URL = "https://discord.test/webhook"
    dn.send_discord_with_retry = lambda e, t, max_attempts=3, repli=None: (envois.append((t, e)) or True)
    try:
        ordinaires = [{"title": "Dépêche %d" % k, "link": "https://m.test/%d" % k,
                       "source": "Média %d" % (k % 30), "official": False,
                       "date": (base - timedelta(minutes=k)).isoformat()}
                      for k in range(900)]
        with contextlib.redirect_stdout(io.StringIO()):
            dn.send_message([], feed_store.apercus_recap(ordinaires), (900, 0, 1), 0,
                            feed_store.libelle_recap(ordinaires))
        check(len(envois) == 1,
              "[rafale] 900 articles ordinaires font UN message, pas 900 "
              "(%d)" % len(envois))
    finally:
        dn.DISCORD_WEBHOOK_URL, dn.send_discord_with_retry = url, envoi


def test_menage_de_laudit():
    print("\n[audit] les neuf points de ménage, et les garde-fous qui les tiennent")
    import merge_feed, feed_store, fetch_feeds as ff
    import re, glob

    # ---- 4.3 : les quatre clés cumulatives ajoutées APRÈS merge_feed.py.
    # `merged = dict(ours)` les perdait toutes les quatre, exactement comme
    # il perdait attente_recap avant qu'on le remarque.
    art = lambda l, d: {"link": l, "title": "t", "date": d}
    maintenant = "2026-10-13T08:00:00+00:00"
    distant = {
        "items": [art("https://d.test/1", maintenant)],
        "sources_incidents": [{"source": "a", "nom": "A", "debut": "2026-10-01T00:00:00+00:00"},
                              {"source": "b", "nom": "B", "debut": "2026-10-02T00:00:00+00:00"}],
        "sources_incidents_compte": {"2026-10": {"a": {"nom": "A", "n": 7, "heures": 9.0}}},
        "sources_entries_history": {"a": "1,2,3,4,5"},
        "sources_silence": {"a": {"depuis": "2026-10-01T00:00:00+00:00", "succes": 0, "alertee": True}},
    }
    local = {
        "items": [art("https://l.test/1", maintenant)],
        "sources_incidents": [{"source": "a", "nom": "A", "debut": "2026-10-01T00:00:00+00:00"}],
        "sources_incidents_compte": {"2026-10": {"a": {"nom": "A", "n": 5, "heures": 11.0}}},
        "sources_entries_history": {"a": "4,5"},
        "sources_silence": {"a": {"depuis": "2026-10-03T00:00:00+00:00", "succes": 0, "alertee": False}},
    }
    f, _, _ = merge_feed.merge_feeds(distant, local)

    check(len(f["sources_incidents"]) == 2,
          "[audit] 4.3 l'incident que seul le distant avait vu survit à la "
          "fusion (%d)" % len(f["sources_incidents"]))
    e = f["sources_incidents_compte"]["2026-10"]["a"]
    check(e["n"] == 7 and e["heures"] == 11.0,
          "[audit] 4.3 le compteur prend le maximum entrée par entrée, "
          "jamais la somme (n=%s, heures=%s)" % (e["n"], e["heures"]))
    check(f["sources_entries_history"]["a"] == "1,2,3,4,5",
          "[audit] 4.3 l'historique garde la chaîne la plus longue (%s)"
          % f["sources_entries_history"]["a"])
    sil = f["sources_silence"]["a"]
    check(sil["depuis"] == "2026-10-01T00:00:00+00:00",
          "[audit] 4.3 le chronomètre garde le début le PLUS ANCIEN — sinon "
          "une panne de six heures repart à zéro (%s)" % sil["depuis"])
    check(sil["alertee"] is True,
          "[audit] 4.3 et `alertee` est un OU : le perdre renverrait "
          "l'alerte Discord à chaque passage")

    # ---- 4.4 : le cache de décodage survit au `git reset --hard`.
    wf = open(".github/workflows/update-feeds.yml", encoding="utf-8").read()
    avant = wf.index("git reset --hard origin/main")
    sauve = wf.index('cp decode-cache.json "$RUNNER_TEMP/decode-cache.json"')
    rendu = wf.index('cp "$RUNNER_TEMP/decode-cache.json" decode-cache.json')
    check(sauve < avant < rendu,
          "[audit] 4.4 le cache de décodage est mis à l'abri AVANT le reset "
          "et remis après — sinon le `git add` porte sur la version distante")

    mf = open("merge_feed.py", encoding="utf-8").read()
    check("exclure=" in mf and "page_rockstar_hors_langue" in mf,
          "[audit] 4.4 la fusion archive avec les MÊMES exclusions que le "
          "passage normal")
    check("elague_source_link_archives" in mf,
          "[audit] 4.4 et allège l'archive qu'elle vient de réécrire")

    # ---- 4.7 : hot_count. Le README affirme que le test compare les DEUX
    # champs au fichier complet ; il n'en couvrait qu'un.
    readme = (open("README.md", encoding="utf-8").read()
              + open("JOURNAL.md", encoding="utf-8").read())
    if "`total_articles` et `hot_count`" in readme:
        corps = s_source = open("test_pipeline.py", encoding="utf-8").read()
        check('allege.get("hot_count") == fil.get("hot_count")' in corps,
              "[audit] 4.7 le test compare bien hot_count au fichier complet, "
              "comme le README l'annonce")

    # ---- 4.8 : plus aucun nombre de sources en dur dans la docstring.
    tete = open("fetch_feeds.py", encoding="utf-8").read().split('"""')[1]
    faux = re.findall(r"\b(3[0-9]|4[0-9]|5[0-9])\b", tete)
    check(not faux,
          "[audit] 4.8 la docstring n'annonce plus de compte de sources en "
          "dur — elle a dit « 35 » et « 34 » pendant que le robot en "
          "interrogeait 63 (trouvé : %s)" % faux)
    dep = open(".github/dependabot.yml", encoding="utf-8").read()
    check("130" not in dep,
          "[audit] 4.8 et dependabot.yml n'annonce plus « les 130 "
          "vérifications » pour une suite qui en compte plus de 1700")

    # ---- 4.9 : les vignettes en http sont du contenu mixte, donc bloquées.
    items = [{"link": "a", "image": "http://x.test/i.jpg"},
             {"link": "b", "image": "https://y.test/i.jpg"},
             {"link": "c"}]
    n = feed_store.https_les_vignettes(items)
    check(n == 1 and items[0]["image"] == "https://x.test/i.jpg",
          "[audit] 4.9 une vignette en http repasse en https (%d corrigée)" % n)
    check(items[1]["image"] == "https://y.test/i.jpg" and "image" not in items[2],
          "[audit] 4.9 et rien d'autre n'est touché")
    check(feed_store.https_les_vignettes(items) == 0,
          "[audit] 4.9 l'opération est idempotente")
    check("https_les_vignettes" in open("fetch_feeds.py", encoding="utf-8").read(),
          "[audit] 4.9 et main() la rejoue sur l'historique, qui ne repasse "
          "jamais par la collecte")

    # ---- 4.10 : un .env local ne peut pas partir dans un dépôt PUBLIC.
    gi = open(".gitignore", encoding="utf-8").read()
    check(".env" in gi.split(),
          "[audit] 4.10 .gitignore couvre .env (la protection la moins chère "
          "du dépôt, et elle manquait)")

    # ---- 4.11 : les Actions épinglées au SHA, comme PyPI l'est à l'exact.
    # Dependabot signale une nouvelle VERSION, jamais un retag de v7.
    mobiles = []
    for chemin in sorted(glob.glob(".github/workflows/*.yml")):
        for ref in re.findall(r"uses:\s*([^\s]+)", open(chemin, encoding="utf-8").read()):
            apres = ref.split("@", 1)[1] if "@" in ref else ""
            if not re.fullmatch(r"[0-9a-f]{40}", apres):
                mobiles.append("%s → %s" % (chemin.split("/")[-1], ref))
    check(not mobiles,
          "[audit] 4.11 toutes les Actions sont épinglées à un SHA de commit, "
          "pas à un tag mobile (%s)" % mobiles)

    # ---- 4.12 : le garde-fou de publication ne regardait que les articles.
    precedent = {"items": [art("https://x.test/%d" % k, maintenant) for k in range(20)],
                 "sources_incidents": [{"source": "a", "debut": str(k)} for k in range(20)]}
    bon = dict(precedent)
    try:
        feed_store.valide_avant_ecriture({"items": precedent["items"]}, precedent)
        disparu = False
    except feed_store.FeedInvalide:
        disparu = True
    check(disparu,
          "[audit] 4.12 un fichier où « sources_incidents » a disparu est "
          "refusé, au lieu de publier en silence")
    try:
        feed_store.valide_avant_ecriture(
            {"items": precedent["items"], "sources_incidents": [{"source": "a", "debut": "0"}]},
            precedent)
        recule = False
    except feed_store.FeedInvalide:
        recule = True
    check(recule,
          "[audit] 4.12 et un journal qui tombe de 20 entrées à 1 aussi")
    feed_store.valide_avant_ecriture(bon, precedent)
    check(True, "[audit] 4.12 tandis qu'un fichier intact passe sans broncher")

    # 11/11/2026 : vingt-deux incidents du MÊME jour (la panne du 12/10) sortent ensemble de la
    # fenêtre de 30 jours ; le garde-fou y voyait une perte de 33 à 11 et bloquait le robot à
    # chaque passage (deux passages rouges, 16:00 et 16:08 UTC). Il compare désormais à ce qui survit.
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    ce_jour = _dt(2026, 11, 11, 16, 1, tzinfo=_tz.utc)

    def incident(age_j, k):
        fin = ce_jour - _td(days=age_j, minutes=k)
        return {"source": "s%d" % k, "debut": (fin - _td(hours=3)).isoformat(), "fin": fin.isoformat(), "heures": 3.0}
    anciens = [incident(30.2, k) for k in range(22)]          # tous nés le même jour, juste hors fenêtre
    recents = [incident(2 + k, 100 + k) for k in range(11)]
    avant_rafale = {"items": precedent["items"], "sources_incidents": anciens + recents}
    try:
        feed_store.valide_avant_ecriture({"items": precedent["items"], "sources_incidents": recents},
                                         avant_rafale, maintenant=ce_jour)
        passe = True
    except feed_store.FeedInvalide as e:
        passe = False
        print("     (%s)" % e)
    check(passe, "[audit] 4.12 vingt-deux incidents du même jour qui sortent de la fenêtre de rétention ne bloquent pas la publication")
    try:
        feed_store.valide_avant_ecriture({"items": precedent["items"], "sources_incidents": recents[:3]},
                                         avant_rafale, maintenant=ce_jour)
        perte = False
    except feed_store.FeedInvalide:
        perte = True
    check(perte, "[audit] 4.12 mais perdre en plus des incidents RÉCENTS (11 attendus, 3 reçus) est toujours refusé")


def test_ce_que_le_robot_publie_est_bien_commite():
    print("\n[workflow] tout ce que le robot écrit est commité, et ignoré par la CI")
    import re

    # Deux oublis du même genre ont déjà eu lieu : feed-recent.json absent du
    # paths-ignore (réparé le 16/09), et docs/archives/ qui aurait été écrit
    # à chaque passage puis jeté avec le runner, sans la moindre erreur.
    #
    # Le point commun : `git add` prend des CHEMINS, pas « ce qui a changé ».
    # Ajouter un fichier publié sans toucher au workflow ne casse rien, ne
    # fait rien, et ne dit rien. Ce test est le seul endroit où ça se voit.
    PUBLIES = ["docs/feed.json", "docs/feed-recent.json", "docs/archives",
               "decode-cache.json"]

    wf = open(".github/workflows/update-feeds.yml", encoding="utf-8").read()
    # Les lignes de COMMENTAIRE sont écartées. Sans ça, une explication qui
    # cite « le `git add decode-cache.json` plus bas » était comptée comme
    # une commande : le test trouvait trois `git add` au lieu de deux et
    # annonçait le mauvais bloc sous le mauvais nom. Un test qui compte des
    # commandes ne doit pas compter des phrases.
    # Seule l'étape « Publier le résultat » est visée : l'étape « Retenir le
    # tableau du jour » (03/11/2026) commite à part son propre fichier, et son
    # `git add` n'a rien à faire dans cette liste.
    adds = re.findall(r"^\s*git add ([^\n]+)", wf.split("- name: Attendre que la page")[0], re.M)
    check(len(adds) >= 2,
          "le workflow du robot a bien ses deux `git add` (%d trouvés)" % len(adds))
    # enumerate, et pas adds.index(ligne) : les deux lignes sont le MÊME
    # texte, donc index() rendrait 0 pour les deux et le second bloc
    # s'annoncerait sous le nom du premier. Un test qui ment sur ce qu'il
    # vérifie est pire qu'un test absent.
    for rang, ligne in enumerate(adds):
        ou = "publication" if rang == 0 else "après fusion"
        for chemin in PUBLIES:
            check(chemin in ligne,
                  "`git add` (%s) : %s est commité" % (ou, chemin))

    # Et l'autre moitié : ce que le robot pousse doit être ignoré par la CI,
    # SINON le filtre entier devient inopérant — GitHub ne saute un push que
    # si TOUS les chemins modifiés y figurent.
    checks = open(".github/workflows/checks.yml", encoding="utf-8").read()
    bloc = checks.split("paths-ignore:")[1].split("permissions:")[0]
    for chemin in PUBLIES:
        check(chemin in bloc,
              "paths-ignore couvre %s, sinon le filtre entier ne sert à rien"
              % chemin)

    # merge_feed.py réécrit l'archive après un conflit de push, parce que le
    # `git reset --hard` du workflow vient d'effacer celle du passage.
    mf = open("merge_feed.py", encoding="utf-8").read()
    check("archiver(" in mf and "ecrire_index_archives(" in mf,
          "merge_feed réarchive après fusion, le reset --hard ayant tout effacé")


def test_icones_de_lapp():
    print("\n[pwa] les icônes déclarées existent et tiennent dans la zone sûre")
    import json, math, struct
    manifeste = json.load(open("docs/manifest.json", encoding="utf-8"))

    for entree in manifeste["icons"]:
        chemin = "docs/" + entree["src"]
        check(os.path.exists(chemin), "%s existe" % entree["src"])
        if not os.path.exists(chemin):
            continue
        d = open(chemin, "rb").read()
        largeur, hauteur = struct.unpack(">II", d[16:24])
        attendu = int(entree["sizes"].split("x")[0])
        check((largeur, hauteur) == (attendu, attendu),
              "%s fait bien %dx%d" % (entree["src"], attendu, attendu))

    # Les icônes maskable et la zone sûre d'Android.
    #
    # Android recadre ces icônes en cercle, squircle ou carré arrondi selon
    # le lanceur. Il ne garantit que le disque central de 80 % du côté
    # (rayon 40 %) ; tout ce qui déborde peut être rogné.
    #
    # La version précédente de l'icône avait un bandeau à bord perdu, donc
    # incompatible par construction avec cette garantie — le test devait
    # alors se rabattre sur le masque circulaire réel (rayon 50 %), plus
    # large que la garantie. Vu sur un vrai écran d'accueil à 56 px, le
    # bandeau n'était qu'une barre bleue illisible tronquée par l'arrondi.
    #
    # Le dessin actuel — « VI » dominant, « WATCH » dessous — n'a plus
    # aucun élément à bord perdu. Le compromis n'a donc plus lieu d'être :
    # on exige que TOUT le contenu tienne dans la zone sûre conservatrice.
    # Si un futur dessin recommence à déborder, ce test le dira.
    for entree in manifeste["icons"]:
        if entree.get("purpose") != "maskable":
            continue
        chemin = "docs/" + entree["src"]
        if not os.path.exists(chemin):
            continue
        largeur, hauteur, bpp, lignes = _pixels_png(chemin)
        fond = lignes[0][0:3]
        BLEU = (88, 185, 255)    # --accent, la couleur du « VI »
        CLAIR = (228, 236, 232)  # --text, la couleur de « WATCH »

        def proche(p, q, tolerance=20):
            return max(abs(p[0] - q[0]), abs(p[1] - q[1]),
                       abs(p[2] - q[2])) <= tolerance

        centre = largeur / 2
        rayon = 0.0
        bleus = clairs = 0
        for y in range(hauteur):
            ligne = lignes[y]
            for x in range(largeur):
                p = ligne[x * bpp:x * bpp + 3]
                if proche(p, fond, 12):
                    continue
                rayon = max(rayon, math.hypot(x - centre, y - centre))
                if proche(p, BLEU, 30):
                    bleus += 1
                elif proche(p, CLAIR, 30):
                    clairs += 1

        sure = largeur * 0.40    # la garantie d'Android, rien de moins
        check(rayon <= sure + 1.5,
              "%s : tout le contenu tient dans la zone sûre (%.1f px pour %.1f)"
              % (entree["src"], rayon, sure))
        # Une icône qui tiendrait dans la zone sûre parce qu'elle est vide
        # passerait le test ci-dessus. On vérifie donc que les deux encres
        # sont bien là, en quantité crédible.
        check(bleus > largeur * hauteur * 0.02 and clairs > largeur * hauteur * 0.004,
              "%s : le VI et le WATCH sont tous les deux dessinés "
              "(%d px d'accent, %d px de texte)"
              % (entree["src"], bleus, clairs))

    # Les icônes « any », elles, ne sont pas recadrées : elles doivent au
    # contraire occuper la tuile, sinon l'app a l'air perdue au milieu de
    # son fond dans le sélecteur d'applis.
    for entree in manifeste["icons"]:
        if entree.get("purpose") == "maskable":
            continue
        chemin = "docs/" + entree["src"]
        if not os.path.exists(chemin):
            continue
        largeur, hauteur, bpp, lignes = _pixels_png(chemin)
        fond = lignes[0][0:3]
        centre = largeur / 2
        rayon = 0.0
        for y in range(hauteur):
            ligne = lignes[y]
            for x in range(largeur):
                p = ligne[x * bpp:x * bpp + 3]
                if max(abs(p[0] - fond[0]), abs(p[1] - fond[1]),
                       abs(p[2] - fond[2])) <= 12:
                    continue
                rayon = max(rayon, math.hypot(x - centre, y - centre))
        check(rayon >= largeur * 0.35,
              "%s : le dessin occupe la tuile (%.1f px, minimum %.1f)"
              % (entree["src"], rayon, largeur * 0.35))

    # Les icônes d'app doivent rester OPAQUES : une maskable transparente
    # laisserait voir le fond du lanceur à travers. C'est l'inverse exact de
    # la contrainte du badge de notification, qui lui exige de la
    # transparence — les confondre est facile.
    for entree in manifeste["icons"]:
        chemin = "docs/" + entree["src"]
        if not os.path.exists(chemin):
            continue
        couleur = struct.unpack(">B", open(chemin, "rb").read()[25:26])[0]
        check(couleur in (0, 2),
              "%s est opaque (type PNG %d) — une icône d'app n'est pas un badge"
              % (entree["src"], couleur))



def test_lecture_backend_ne_gonfle_pas_sur_une_coupure():
    print("\n[app] une coupure réseau ne doit pas faire réclamer le gros fichier")
    import re
    page = open("docs/index.html", encoding="utf-8").read()

    corps = page[page.index("async function checkFromBackend"):]
    corps = corps[:corps.index("\nasync function applyBackendData")]
    # Sans cette ligne, le test échouerait sur sa propre documentation : le
    # commentaire qui EXPLIQUE l'ancien défaut cite forcément la phrase
    # interdite. Déjà rencontré le 16/09 avec `|| ""`.
    sans_commentaires = re.sub(r"//.*", "", corps)

    # Le défaut du 17/09/2026 tenait dans un commentaire trop confiant :
    # « pas de fichier allégé » sur un catch qui attrapait AUSSI les pannes
    # réseau. L'app demandait alors feed.json (2,8 Mo) sur la connexion qui
    # venait de flancher. Ce test interdit le retour de cette confusion.
    check("pas de fichier allégé" not in sans_commentaires,
          "le catch ne prétend plus que le seul échec possible est un fichier absent")
    check("panneReseau" in corps,
          "checkFromBackend distingue une panne réseau d'une réponse négative")
    check(corps.count("throw panneReseau") == 1,
          "une panne réseau remonte, au lieu de basculer sur le fichier complet")

    # Un délai maximal, et un VRAI : une course de promesses rendrait la main
    # sans annuler le téléchargement, qui continuerait à consommer la
    # connexion qu'on cherche à ménager.
    check("AbortController" in page and "ctrl.abort()" in page,
          "les lectures du backend sont annulables (AbortController)")
    m = re.search(r"const BACKEND_TIMEOUT_MS\s*=\s*(\d+)", page)
    check(m is not None, "un délai maximal de lecture est défini")
    if m:
        ms = int(m.group(1))
        check(5000 <= ms <= 30000,
              "ce délai vaut %d ms — assez pour une 3G lente, assez court "
              "pour ne pas figer l'app" % ms)

    # Les DEUX lectures doivent l'utiliser : n'en protéger qu'une laisserait
    # exactement le chemin le plus lourd sans garde-fou.
    check(corps.count("fetchAvecDelai(avecAntiCache(") == 2,
          "le fichier allégé ET le fichier complet passent par le délai maximal")
    check("await fetch(avecAntiCache(" not in corps,
          "plus aucune lecture du backend ne part sans délai")

    # Une seule seconde chance : insister ferait patienter devant un mode
    # direct qui, lui, fonctionne.
    m = re.search(r"tentative < (\d+)", corps)
    check(m is not None and int(m.group(1)) == 2,
          "le fichier allégé est retenté exactement une fois")



def test_un_article_elague_nest_pas_annonce():
    print("\n[feed] un article qui ne survit pas au passage n'est pas une nouveauté")
    import re, feed_store

    # La régression, trouvée le 22/09/2026 sur une capture Discord : une
    # notification par heure annonçant « 301 nouveaux articles GTA 6 »,
    # « 298 », « 296 »… pour un rythme réel de 74 par JOUR. Et 1887 au
    # récapitulatif du matin.
    #
    # Cause : le plafond ramené à 1500 le 18/09 couvre environ dix-sept
    # jours, alors que MAX_ARTICLE_AGE_DAYS en accepte quarante-cinq à
    # l'entrée. Chaque passage réabsorbait les articles de 17 à 45 jours que
    # les flux resservent — absents de l'historique élagué, donc pris pour
    # neufs — puis cap_items les rejetait aussitôt. Mesuré sur deux passages
    # consécutifs : 2 articles réellement entrés, 293 annoncés.
    #
    # Le fichier n'a jamais été faux : c'est le COMPTE qui l'était, parce
    # qu'il était arrêté avant le plafond.
    src = open("fetch_feeds.py", encoding="utf-8").read()
    corps = src[src.index("def fetch_and_update"):] if "def fetch_and_update" in src else src

    pos_cap = corps.index("all_items, dropped = feed_store.cap_items(all_items)")
    pos_reconcile = corps.index("ephemeres = [i for i in newly_added")
    pos_images = corps.index("fetch_missing_images(newly_added + vignettes_perdues)")
    pos_chaudes = corps.index("chaudes_neuves = [i for i in newly_added")
    pos_publie = corps.index('"new_this_run": len(newly_added)')

    check(pos_cap < pos_reconcile,
          "le plafond passe avant la réconciliation des nouveautés")
    for nom, pos in (("les miniatures ne voient", pos_images),
                     ("les actus majeures ne voient", pos_chaudes),
                     ("le compte publié ne voit", pos_publie)):
        check(pos_reconcile < pos,
              "%s que les articles qui ont survécu" % nom)

    # La réconciliation elle-même, rejouée : un article trop vieux entre,
    # le plafond le retire, il ne doit ni être annoncé ni compté.
    def art(lien, jour, **kw):
        i = {"link": lien, "title": lien, "source": "Test",
             "date": "2026-%02d-%02dT00:00:00+00:00" % (1 + jour // 28, 1 + jour % 28)}
        i.update(kw)
        return i

    recents = [art("recent-%d" % n, 20 + n % 8) for n in range(4)]
    vieux = art("vieux-resservi", 0)
    protege = art("officiel-vieux", 0, official=True)
    all_items = feed_store.sort_items(recents + [vieux, protege])
    newly_added = [vieux, protege, recents[0]]

    all_items, _ = feed_store.cap_items(all_items, max_size=5)
    survivants = {i["link"] for i in all_items}
    restants = [i for i in newly_added if i["link"] in survivants]

    check("vieux-resservi" not in survivants,
          "l'article trop ancien est bien élagué")
    check([i["link"] for i in restants] == ["officiel-vieux", "recent-%d" % 0],
          "il disparaît des nouveautés ; l'officiel vieux et le récent restent")

    # L'invariant qui résume tout : on n'annonce jamais ce qu'on n'a pas gardé.
    check(all(i["link"] in survivants for i in restants),
          "aucune nouveauté annoncée n'est absente du fil publié")

    # Et le compteur par source doit suivre, sinon la somme par source
    # contredirait le total affiché dans l'app.
    check("new_counts[fid] -= 1" in corps,
          "les compteurs par source sont décrémentés eux aussi")



def test_plafond_suit_le_volume():
    print("\n[tri] le plafond vise une profondeur, pas un nombre d'articles")
    import feed_store
    from datetime import datetime, timedelta, timezone

    # Pourquoi une profondeur plutôt qu'un nombre : 1500 valait dix-sept jours
    # à 74 articles/jour — le régime ordinaire — mais seulement six à 249/jour,
    # celui d'une journée d'annonce comme le 17/09/2026. Le jour de la sortie
    # du jeu, un nombre fixe ne tiendrait plus qu'un jour ou deux.
    #
    # Ce qui compte n'est pas le nombre gardé : c'est que la RECHERCHE (seule
    # à télécharger l'historique complet) remonte toujours aussi loin.
    maintenant = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)

    def fil(par_jour, jours=45, depuis=None):
        items = []
        for j in range(jours):
            quand = ((depuis or maintenant) - timedelta(days=j)).isoformat()
            items.extend({"link": "j%d-n%d" % (j, n), "title": "t", "date": quand}
                         for n in range(par_jour))
        return feed_store.sort_items(items)

    def profondeur(gardes):
        dates = [feed_store.parse_date_key(i["date"]) for i in gardes]
        return (dates[0] - dates[-1]).days

    # Les trois régimes, parce que le calcul a trois branches et qu'un test
    # qui n'en visite qu'une laisse les deux autres libres de casser. Les
    # débits sont choisis pour encadrer les bornes à la profondeur du jour :
    # ils sont RECALCULÉS à partir de MAX_HISTORY_DAYS, pour que le test
    # continue de dire la vérité si la profondeur rebouge.
    j = feed_store.MAX_HISTORY_DAYS

    # 1. Semaine creuse : la fenêtre voudrait moins que le plancher, donc le
    # plancher s'applique — et la profondeur obtenue DÉPASSE la cible. C'est
    # voulu : on ne jette pas ce qu'on a de la place à garder.
    maigre = max(1, (feed_store.MIN_HISTORY_SIZE // j) - 10)
    vise = feed_store.taille_historique_visee(fil(maigre), maintenant)
    check(vise == feed_store.MIN_HISTORY_SIZE,
          "semaine creuse (%d/jour) : le plancher de %d s'applique"
          % (maigre, feed_store.MIN_HISTORY_SIZE))

    # 2. Régime ordinaire : la fenêtre commande, entre les deux bornes. C'est
    # la seule branche où la profondeur gardée vaut vraiment celle qu'on vise.
    ordinaire = (feed_store.MIN_HISTORY_SIZE + feed_store.MAX_HISTORY_SIZE) // (2 * j)
    charge = fil(ordinaire)
    vise = feed_store.taille_historique_visee(charge, maintenant)
    attendu = ordinaire * j
    check(feed_store.MIN_HISTORY_SIZE < vise < feed_store.MAX_HISTORY_SIZE,
          "régime ordinaire (%d/jour) : la fenêtre commande (%d articles)"
          % (ordinaire, vise))
    check(abs(vise - attendu) <= ordinaire,
          "et elle vise bien %d jours (%d visés pour ~%d attendus)"
          % (j, vise, attendu))

    # 3. Jour de sortie : le plafond dur protège le fichier. C'est LE cas qui
    # justifie la borne haute — quinze jours à ce rythme feraient 15 000
    # articles et une douzaine de Mo, soit le problème qu'on vient de régler.
    sortie = fil(1000)
    vise = feed_store.taille_historique_visee(sortie, maintenant)
    check(vise == feed_store.MAX_HISTORY_SIZE,
          "jour de sortie (1000/jour) : le plafond dur de %d tient"
          % feed_store.MAX_HISTORY_SIZE)

    # Les protégés ne comptent pas dans la fenêtre : les inclure la ferait
    # rétrécir à mesure qu'ils s'accumulent, et l'historique se réduirait
    # tout seul au fil des mois.
    avec_proteges = charge + [
        {"link": "off-%d" % n, "title": "t", "official": True,
         "date": (maintenant - timedelta(days=2)).isoformat()}
        for n in range(300)]
    check(feed_store.taille_historique_visee(feed_store.sort_items(avec_proteges),
                                             maintenant)
          == feed_store.taille_historique_visee(charge, maintenant),
          "300 articles protégés de plus ne rétrécissent pas la fenêtre")

    # Une date illisible est plus vieille que tout par construction : la
    # laisser peser réduirait la profondeur à cause d'un article mal daté.
    avec_illisible = charge + [{"link": "bancal-%d" % n, "title": "t",
                                "date": "pas une date"} for n in range(50)]
    check(feed_store.taille_historique_visee(feed_store.sort_items(avec_illisible),
                                             maintenant)
          == feed_store.taille_historique_visee(charge, maintenant),
          "un article mal daté ne compte pas dans la fenêtre")

    # Et le bout du bout : cap_items sans max_size explicite doit utiliser
    # cette visée, sinon tout ce qui précède ne décrirait qu'une fonction
    # que personne n'appelle.
    #
    # DATE : cap_items sans max_size lit l'HEURE RÉELLE (taille_historique_visee sans « maintenant »). Ce contrôle utilisait le fil daté du 19/11/2026 : il est tombé en
    # rouge dès que la date du jour a dépassé de MAX_HISTORY_DAYS ce 19/11 (vu le 10/12/2026 : 9 000 gardés attendus, plancher rendu), alors que le code était juste. Le fil de ce seul
    # contrôle est donc daté d'AUJOURD'HUI, et le contrôle ne dépend plus de la date à laquelle on le lance.
    sortie_du_jour = fil(1000, depuis=datetime.now(timezone.utc))
    gardes, retires = feed_store.cap_items(sortie_du_jour)
    check(len(gardes) == feed_store.MAX_HISTORY_SIZE,
          "cap_items sans argument applique bien la visée (%d gardés)" % len(gardes))
    check(profondeur(gardes) <= feed_store.MAX_HISTORY_DAYS,
          "la profondeur obtenue ne dépasse pas la cible quand le plafond mord")




def test_la_profondeur_est_reellement_atteinte():
    print("\n[tri] la profondeur annoncée est celle qu'on obtient vraiment")
    import feed_store
    from datetime import datetime, timedelta, timezone

    # Ce contrôle existe parce qu'un réglage a été changé le 22/09/2026 —
    # MAX_HISTORY_DAYS de 15 à 30 — sans que RIEN ne bouge dans le fichier
    # publié, et sans qu'aucun test ne le dise. La suite vérifiait la
    # fonction de calcul ; personne ne vérifiait que le robot, en la
    # rejouant passage après passage, arrivait quelque part.
    #
    # La cause était circulaire : la visée se lisait sur les articles DÉJÀ
    # stockés tombant dans la fenêtre, or cette liste est elle-même
    # plafonnée par la visée. En dessous d'un certain débit, le système
    # était gelé au plancher et la profondeur ne montait jamais.
    #
    # Un test de la fonction seule ne pouvait pas le voir. Celui-ci REJOUE
    # le cap, jour après jour, et regarde ce qu'on obtient au bout.
    maintenant = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)

    def rejoue(par_jour, jours=45, proteges=140):
        items = [{"link": "prot-%d" % n, "title": "t", "official": True,
                  "date": (maintenant - timedelta(days=200 + n)).isoformat()}
                 for n in range(proteges)]
        n = 0
        for j in range(jours):
            quand = maintenant + timedelta(days=j + 1)
            for k in range(par_jour):
                n += 1
                items.append({"link": "a-%d" % n, "title": "t",
                              "date": (quand - timedelta(minutes=2 * k)).isoformat()})
            items = feed_store.sort_items(items)
            items, _ = feed_store.cap_items(
                items, feed_store.taille_historique_visee(items, quand))
        ordinaires = [i for i in items if not feed_store.item_protege(i)]
        dates = sorted(feed_store.parse_date_key(i["date"]) for i in ordinaires)
        return len(items), (dates[-1] - dates[0]).days

    vise = feed_store.MAX_HISTORY_DAYS

    # Régime réel du fil (94 articles/jour au 22/09). C'est LE cas qui
    # échouait : 14 jours obtenus pour 30 demandés.
    gardes, profondeur = rejoue(94)
    check(abs(profondeur - vise) <= 3,
          "à 94 articles/jour : %d jours obtenus pour %d demandés"
          % (profondeur, vise))
    check(gardes > feed_store.MIN_HISTORY_SIZE,
          "et la fenêtre a bien dépassé le plancher (%d articles)" % gardes)

    # Juste au-dessus du seuil de bascule de l'ancien calcul (le nombre de
    # protégés). L'ancien y donnait 9 jours, le pire de tous.
    gardes, profondeur = rejoue(142)
    check(abs(profondeur - vise) <= 4,
          "à 142 articles/jour : %d jours obtenus pour %d demandés"
          % (profondeur, vise))

    # Semaine creuse : le plancher commande, et la profondeur DÉPASSE la
    # cible. C'est voulu — on ne jette pas ce qu'on a la place de garder.
    gardes, profondeur = rejoue(40)
    check(gardes == feed_store.MIN_HISTORY_SIZE and profondeur >= vise,
          "semaine creuse : le plancher tient (%d articles, %d jours)"
          % (gardes, profondeur))

    # Jour de sortie : le plafond dur reprend la main et la fenêtre
    # rétrécit. C'est ce qui protège le fichier le 19/11.
    gardes, profondeur = rejoue(500)
    check(gardes == feed_store.MAX_HISTORY_SIZE and profondeur < vise,
          "gros débit : le plafond dur tranche (%d articles, %d jours)"
          % (gardes, profondeur))

    # Le débit se mesure sur les jours RÉVOLUS. Le jour en cours est
    # incomplet par construction : à midi il ne porte que la moitié de ses
    # articles, et le compter tirerait la mesure vers le bas à chaque
    # passage de la matinée.
    fil = [{"link": "j-%d-%d" % (j, k), "title": "t",
            "date": (maintenant - timedelta(days=j, minutes=k)).isoformat()}
           for j in range(1, 9) for k in range(100)]
    fil += [{"link": "aujourdhui-%d" % k, "title": "t",
             "date": (maintenant - timedelta(minutes=k)).isoformat()}
            for k in range(3)]
    check(feed_store.debit_quotidien(fil, maintenant) == 100,
          "le jour en cours, incomplet, ne tire pas le débit vers le bas "
          "(%g au lieu de 100)" % feed_store.debit_quotidien(fil, maintenant))

    # La MÉDIANE et non la moyenne : un seul jour d'annonce ne doit pas
    # élargir la fenêtre d'un tiers pour une semaine.
    calme = [{"link": "c-%d-%d" % (j, k), "title": "t",
              "date": (maintenant - timedelta(days=j, minutes=k)).isoformat()}
             for j in range(1, 8) for k in range(80)]
    pic = calme + [{"link": "pic-%d" % k, "title": "t",
                    "date": (maintenant - timedelta(days=3, minutes=k)).isoformat()}
                   for k in range(80, 700)]
    check(feed_store.debit_quotidien(pic, maintenant) == 80,
          "un jour à 700 articles ne bouge pas la médiane (%g)"
          % feed_store.debit_quotidien(pic, maintenant))

    # Et le garde-fou inverse : le débit ne doit JAMAIS faire jeter ce qui
    # tient déjà dans la fenêtre. Un afflux massif sur un historique jeune
    # n'a aucun jour révolu à mesurer.
    afflux = [{"link": "neuf-%d" % n, "title": "t", "date": maintenant.isoformat()}
              for n in range(feed_store.MAX_HISTORY_SIZE + 50)]
    check(feed_store.taille_historique_visee(afflux, maintenant)
          == feed_store.MAX_HISTORY_SIZE,
          "un afflux sans jour révolu n'est pas coupé au plancher")


def test_plancher_refuse_ce_qui_serait_elague():
    print("\n[feed] un article condamné d'avance n'entre plus du tout")
    import feed_store, datetime

    # Pourquoi ce filtre. Le plafond garde une profondeur ; le filtre
    # d'entrée accepte MAX_ARTICLE_AGE_DAYS (45 jours). Les flux resservent
    # donc en permanence des articles situés entre les deux : absents de
    # l'historique élagué, ils passaient pour neufs, étaient décodés,
    # dédupliqués, comptés — puis élagués à la fin du même passage. C'est
    # cette valse qui a produit le faux compteur du 22/09.
    maintenant = datetime.datetime(2026, 9, 22, 12, 0, tzinfo=datetime.timezone.utc)

    def art(lien, jours, **kw):
        i = {"link": lien, "title": lien, "source": "Test",
             "date": (maintenant - datetime.timedelta(days=jours)).isoformat()}
        i.update(kw)
        return i

    # --- Le plancher ne se déclenche que sur un historique PLEIN ---
    petit = feed_store.sort_items([art("a%d" % n, n % 10) for n in range(50)])
    check(feed_store.plancher_de_retention(petit) is None,
          "historique pas plein : aucun plancher, tout entre")

    # Le piège rencontré en écrivant ceci : interroger cap_items pour savoir
    # ce qui serait élagué ne marche pas. L'historique stocké sort DÉJÀ
    # plafonné du passage précédent, donc cap_items n'a plus rien à retirer
    # et le plancher serait toujours None — le filtre ne servirait jamais.
    plein = feed_store.sort_items(
        [art("vieux%d" % n, 30 + n % 20) for n in range(feed_store.MIN_HISTORY_SIZE)])
    _, retires = feed_store.cap_items(plein)
    check(retires == 0, "un historique déjà plafonné n'a plus rien à élaguer")
    check(feed_store.plancher_de_retention(plein) is not None,
          "et pourtant le plancher existe : il se lit sur le REMPLISSAGE, "
          "pas sur ce que cap_items retirerait")

    # --- Le plancher est bien le plus ancien ordinaire conservé ---
    plancher = feed_store.plancher_de_retention(plein)
    ordinaires = [feed_store.parse_date_key(i["date"]) for i in plein
                  if not feed_store.item_protege(i)]
    check(plancher == min(ordinaires),
          "le plancher est la date du plus ancien article ordinaire gardé")

    # --- Une date illisible ne doit pas écraser le plancher à 1970 ---
    avec_bancal = plein + [{"link": "bancal", "title": "t", "date": "pas une date"}]
    check(feed_store.plancher_de_retention(feed_store.sort_items(avec_bancal))
          == plancher,
          "un article mal daté ne tire pas le plancher jusqu'en 1970")

    # --- LE contrat : refuser à l'entrée ne change pas le fichier publié ---
    #
    # Ce n'est pas « on espère ne rien perdre » : le plancher vient du même
    # calcul que le plafond, donc tout article refusé aurait été retiré à la
    # fin du même passage. Les deux chemins doivent donner le MÊME résultat.
    entrants = ([art("recent%d" % n, n % 3) for n in range(20)]
                + [art("tresvieux%d" % n, 60 + n) for n in range(40)]
                + [art("officiel-vieux", 80, official=True)]
                + [art("rmag-vieux", 70, rockstarmag=True)])

    def publie(avec_filtre):
        fil = list(plein)
        refuses = 0
        for it in entrants:
            if (avec_filtre and plancher is not None
                    and not feed_store.item_protege(it)
                    and feed_store.parse_date_key(it["date"]) < plancher):
                refuses += 1
                continue
            fil.append(it)
        garde, _ = feed_store.cap_items(feed_store.sort_items(fil))
        return [i["link"] for i in garde], refuses

    sans, _ = publie(False)
    avec, refuses = publie(True)
    check(sans == avec,
          "le fichier publié est IDENTIQUE avec et sans le filtre")
    check(refuses == 40,
          "les 40 articles condamnés d'avance sont refusés à l'entrée (%d)" % refuses)
    check("officiel-vieux" in avec and "rmag-vieux" in avec,
          "un protégé vieux passe toujours — c'est tout l'intérêt de le protéger")
    check(sum(1 for l in avec if l.startswith("recent")) == 20,
          "et les articles récents entrent tous")

    # --- Le pipeline passe bien le plancher, et rend le compte des refus ---
    src = open("fetch_feeds.py", encoding="utf-8").read()
    check("plancher = feed_store.plancher_de_retention(existing_items)" in src,
          "le passage calcule le plancher sur l'état d'avant")
    check("plancher=plancher" in src,
          "et le transmet à merge_results")
    check("refuses_trop_vieux[0] += 1" in src,
          "les refus sont comptés, pas silencieux")
    check("item_protege(item)" in src,
          "les protégés sont exemptés dans la boucle de fusion")



def test_lecteurs_de_liaison_mutualises():
    print("\n[notif] Discord lit exactement ce que le robot dépose")
    import feed_store, discord_notify, json as _json, os as _os, tempfile

    # Ces deux lecteurs vivaient en double, à l'identique, dans
    # discord_notify et l'ancien push_notify — et c'était la zone la moins testée du
    # dépôt (audit du 22/09). La duplication exacte est précisément ce qui
    # avait dérivé en silence sur la liste des sources fin août : trois
    # sources marquées « sans filtre » d'un côté et filtrées de l'autre.
    #
    # Ici l'enjeu est direct : deux copies qui divergeraient feraient
    # annoncer deux nombres DIFFÉRENTS pour le même passage, l'un sur
    # Discord et l'autre en notification push.
    check(discord_notify.lire_liste is feed_store.lire_liste,
          "Discord utilise la lire_liste de feed_store, pas une copie")
    check(discord_notify.lire_totaux_recap is feed_store.lire_totaux_recap,
          "et sa lire_totaux_recap")

    # --- lire_liste : tolérante par construction ---
    #
    # Un fichier absent est le cas NORMAL : le robot ne l'écrit que s'il a
    # quelque chose à dire. Un fichier abîmé ne doit pas empêcher la
    # notification de partir — mieux vaut annoncer sans détail que se taire.
    check(feed_store.lire_liste("") == [], "chemin vide -> liste vide")
    check(feed_store.lire_liste("/rien/du/tout.json") == [],
          "fichier absent -> liste vide, pas une exception")

    tmp = tempfile.mkdtemp()
    def fichier(nom, contenu):
        c = _os.path.join(tmp, nom)
        with open(c, "w", encoding="utf-8") as f:
            f.write(contenu)
        return c

    check(feed_store.lire_liste(fichier("bon.json", '[{"t": 1}]')) == [{"t": 1}],
          "une vraie liste est rendue telle quelle")
    check(feed_store.lire_liste(fichier("casse.json", "{pas du json")) == [],
          "un JSON abîmé -> liste vide")
    check(feed_store.lire_liste(fichier("objet.json", '{"a": 1}')) == [],
          "un objet au lieu d'une liste -> liste vide")

    # --- lire_totaux_recap : None plutôt qu'un compte à moitié lu ---
    #
    # Renvoyer un tuple partiel ferait annoncer un nombre FAUX, ce qui est
    # pire que de retomber sur le comptage direct de la liste.
    vrai = _os.environ.get("RECAP_TOTALS_FILE")
    try:
        _os.environ.pop("RECAP_TOTALS_FILE", None)
        check(feed_store.lire_totaux_recap() is None,
              "variable absente -> None, on retombe sur le comptage direct")

        _os.environ["RECAP_TOTALS_FILE"] = fichier(
            "t.json", _json.dumps({"articles": 14, "officiels": 1, "sommet": 4}))
        check(feed_store.lire_totaux_recap() == (14, 1, 4),
              "des totaux sains sont lus dans l'ordre attendu")

        for nom, contenu, cas in (
                ("vide.json", "", "fichier vide"),
                ("liste.json", "[1, 2]", "une liste au lieu d'un objet"),
                ("texte.json", '{"articles": "beaucoup"}', "un compte non numérique")):
            _os.environ["RECAP_TOTALS_FILE"] = fichier(nom, contenu)
            check(feed_store.lire_totaux_recap() is None,
                  "%s -> None plutôt qu'un compte faux" % cas)

        _os.environ["RECAP_TOTALS_FILE"] = "/rien/du/tout.json"
        check(feed_store.lire_totaux_recap() is None,
              "fichier absent -> None")
    finally:
        if vrai is None:
            _os.environ.pop("RECAP_TOTALS_FILE", None)
        else:
            _os.environ["RECAP_TOTALS_FILE"] = vrai
        import shutil; shutil.rmtree(tmp, ignore_errors=True)

    # Les copies ne doivent pas revenir : c'est le seul moyen d'empêcher la
    # divergence de se réinstaller au prochain ajustement.
    src = open("discord_notify.py", encoding="utf-8").read()
    check("def lire_liste(" not in src and "def lire_totaux_recap(" not in src,
          "discord_notify.py ne redéfinit aucun des deux lecteurs")



def test_epoque_unix_nest_pas_une_date():
    print("\n[dates] l'époque Unix est une absence de date, pas une date")
    import fetch_feeds, feed_store, datetime

    # Repéré par l'audit du 22/09 : la page de support de Rockstar arrivait
    # datée du 01/01/1970 et se rangeait pour toujours en fin de liste.
    # Comme elle est officielle, elle est protégée de l'élagage : elle y
    # serait restée indéfiniment, avec une date qui ne veut rien dire.
    t = datetime.datetime(2026, 9, 22, 10, 0, tzinfo=datetime.timezone.utc)

    # On ne réécrit JAMAIS une date lisible. Inventer une date est
    # exactement ce que normalize_date refuse de faire ; on comble une
    # absence, on ne corrige pas une information.
    check(fetch_feeds.date_ou_premiere_vue("2026-09-01T10:00:00+00:00", t)
          == "2026-09-01T10:00:00+00:00",
          "une date lisible est laissée intacte")
    for cas, valeur in (("l'époque Unix", "1970-01-01T00:00:00+00:00"),
                        ("une date vide", ""),
                        ("une date illisible", "pas une date")):
        check(fetch_feeds.date_ou_premiere_vue(valeur, t) == t.isoformat(),
              "%s est remplacée par la première vue" % cas)

    # normalize_date ne doit plus LAISSER PASSER l'époque en amont, sinon le
    # repli ne servirait qu'à rattraper ce qu'on vient de produire.
    import time
    epoque = time.struct_time((1970, 1, 1, 0, 0, 0, 3, 1, 0))
    check(fetch_feeds.normalize_date({"published_parsed": epoque}) == "",
          "normalize_date ne rend plus la date d'époque, mais du vide")
    vraie = time.struct_time((2026, 9, 1, 12, 0, 0, 1, 244, 0))
    check(fetch_feeds.normalize_date({"published_parsed": vraie})
          == "2026-09-01T12:00:00+00:00",
          "et une vraie date structurée passe toujours")

    # --- La reprise rétroactive ---
    #
    # L'historique n'est jamais rejoué dans le pipeline de collecte : sans
    # elle, les articles déjà engrangés garderaient leur 1970 pour toujours.
    fil = [{"link": "a", "title": "t", "date": "1970-01-01T00:00:00+00:00"},
           {"link": "b", "title": "t", "date": "2026-09-10T00:00:00+00:00"},
           {"link": "c", "title": "t", "date": ""}]
    fetch_feeds.repare_dates_epoque(fil, t)
    check(fil[0]["date"] == t.isoformat() and fil[2]["date"] == t.isoformat(),
          "les articles sans date exploitable sont repositionnés")
    check(fil[1]["date"] == "2026-09-10T00:00:00+00:00",
          "et celui qui avait une vraie date n'a pas bougé")

    # Idempotente : un second passage ne doit rien re-déplacer, sinon la
    # date avancerait d'une heure à chaque exécution du robot.
    plus_tard = t + datetime.timedelta(hours=3)
    fetch_feeds.repare_dates_epoque(fil, plus_tard)
    check(fil[0]["date"] == t.isoformat(),
          "et un second passage ne la fait pas glisser (idempotente)")

    # Branchée dans le pipeline, sinon tout ce qui précède décrit une
    # fonction que personne n'appelle.
    src = open("fetch_feeds.py", encoding="utf-8").read()
    check("existing_items = repare_dates_epoque(existing_items)" in src,
          "la reprise est appelée avec les autres corrections rétroactives")
    check("date_ou_premiere_vue(date)" in src,
          "et le repli s'applique à la construction de chaque article")


def test_le_message_ne_se_tait_pas_apres_la_sortie():
    """Après le 19 novembre, Discord continue de dire les articles ordinaires.

    Le silence d'après-sortie (demandé le 20/10/2026 : seuls l'annonce officielle
    et l'actu majeure passent) valait pour les notifications push, retirées le
    03/11/2026. Pour Discord, Antoni a dit le même jour : « Je veux pas perdre les
    messages ordinaires du discord ». Ce contrôle tient les deux : l'instant de
    la sortie est la bonne constante, et rien ne dépend plus de la date pour
    décider d'envoyer.
    """
    print("\n[recap] après la sortie, Discord continue de parler")
    from datetime import timedelta
    import feed_store as fs

    S = fs.SORTIE_GTA6
    check(S.isoformat() == "2026-11-18T23:00:00+00:00",
          "la sortie est à minuit heure de Paris, soit 23:00 UTC la veille "
          "(%s)" % S.isoformat())

    # La règle ne lit AUCUNE horloge : trois nombres, un verdict, avant comme après.
    check(fs.recap_a_dire(180, 0, 1), "180 articles ordinaires valent un message")
    check(fs.recap_a_dire(1, 0, 1), "un seul aussi")
    check(not fs.recap_a_dire(0, 0, 0), "mais pas zéro")
    check(fs.recap_a_dire(0, 1, 1), "une annonce officielle seule, si")
    check(fs.recap_a_dire(0, 0, fs.HOT_SOURCE_THRESHOLD)
          and not fs.recap_a_dire(0, 0, fs.HOT_SOURCE_THRESHOLD - 1),
          "et le seuil de l'actu majeure est CELUI de l'app, pas un second écrit ici (%d)"
          % fs.HOT_SOURCE_THRESHOLD)
    import inspect
    check("SORTIE_GTA6" not in inspect.getsource(fs.recap_a_dire) and "now(" not in inspect.getsource(fs.recap_a_dire),
          "recap_a_dire ne lit ni la date de sortie ni l'horloge")
    check(not hasattr(fs, "recap_merite_notification"),
          "le juge à date des notifications push n'existe plus")

    # LES TROIS NOMBRES VIENNENT D'UN SEUL ENDROIT. Sans comptes_du_recap,
    # la décision d'envoyer aurait reparti d'un calcul à elle, à côté de
    # celui du libellé — deux comptes du même lot qui peuvent diverger.
    lot = [{"official": True}, {"extraSources": [1, 2]}, {}]
    check(fs.comptes_du_recap(lot, None) == (3, 1, 3),
          "[comptes] recomptés sur le lot : articles, officiels, sommet (%s)"
          % (fs.comptes_du_recap(lot, None),))
    check(fs.comptes_du_recap(lot, None, (12, 2, 5)) == (12, 2, 5),
          "[comptes] mais les totaux reportés font foi quand ils existent — "
          "le récapitulatif du matin n'a plus ses articles")
    check(fs.comptes_du_recap([], None) == (0, 0, 0),
          "[comptes] et un lot vide ne plante pas")

    texte = open("discord_notify.py", encoding="utf-8").read()
    check("comptes_du_recap" in texte and "recap_a_dire" in texte and "recap_merite_notification" not in texte,
          "discord_notify.py prend ses trois nombres au même endroit et n'applique aucun silence d'après-sortie")


def test_les_sources_de_lapres_sortie():
    """Six sources ajoutées le 20/10/2026, muettes jusqu'au 19 novembre.

    Choix d'Antoni entre « maintenant, elles dormiront » et « le
    20 novembre » : ajoutées aujourd'hui, elles se remplissent seules sans
    qu'il y ait de session ce soir-là.
    """
    print("\n[sources] les six sources de l'après-sortie")
    import fetch_feeds

    attendues = {"gta6-tests-fr", "gta6-tests-en", "gta6-guides-fr",
                 "gta6-guides-en", "gta6-patch-fr", "gta6-online-en"}
    par_id = {f["id"]: f for f in fetch_feeds.FEEDS}
    manquantes = sorted(attendues - set(par_id))
    check(not manquantes, "les six sont dans FEEDS (%s)" % manquantes)

    # AUCUN DOMAINE NOUVEAU, et c'est ce qui rend l'ajout sans risque :
    # pas de sonde à faire, pas de 429 à craindre. Les six sont des
    # requêtes Google News, comme les quinze déjà en place.
    from urllib.parse import urlparse
    hors = [i for i in attendues
            if urlparse(par_id[i]["url"]).netloc != "news.google.com"]
    check(not hors,
          "toutes passent par news.google.com, aucun domaine nouveau (%s)" % hors)

    # Elles cherchent bien GTA 6 : une requête qui perdrait le bloc de
    # mots-clés ramènerait tous les tests de tous les jeux.
    sans_cle = [i for i in attendues if "%22GTA+6%22" not in par_id[i]["url"]]
    check(not sans_cle,
          "et chacune garde le bloc de mots-clés GTA 6 (%s)" % sans_cle)

    # Aucune n'est marquée officielle : une requête Google News n'est pas
    # une source primaire, et `official` durcit le filtre de titres.
    officielles = [i for i in attendues if par_id[i].get("official")]
    check(not officielles,
          "aucune n'est marquée officielle (%s)" % officielles)

    # Des identifiants uniques : un doublon ferait silencieusement
    # disparaître la seconde à la lecture de feed.json.
    ids = [f["id"] for f in fetch_feeds.FEEDS]
    check(len(ids) == len(set(ids)),
          "et les %d identifiants de FEEDS restent uniques" % len(ids))


def test_les_requetes_patchs_serveurs_streamers():
    """Quatre requêtes Google News ajoutées le 03/11/2026, sur choix d'Antoni.

    Mesurées avant l'ajout (14 jours, titres comparés au fil) : patchs EN
    10 articles dont 4 sans équivalent, serveurs EN 1, serveurs FR 1,
    streamers 3 dont 1. Peu, et surtout du bruit : elles sont un filet pour
    le jour J, pas un gain d'aujourd'hui.
    """
    print("\n[sources] patchs EN, serveurs EN et FR, streamers")
    import fetch_feeds
    from urllib.parse import urlparse, unquote

    voulues = {
        "gta6-patch-en": ("patch", "en"),
        "gta6-serveurs-en": ("outage", "en"),
        "gta6-serveurs-fr": ("panne", "fr"),
        "gta6-streamers-en": ("Twitch", "en"),
    }
    par_id = {f["id"]: f for f in fetch_feeds.FEEDS}
    manquantes = sorted(set(voulues) - set(par_id))
    check(not manquantes, "les quatre sont dans FEEDS (%s)" % manquantes)
    for ident, (mot, langue) in voulues.items():
        src = par_id.get(ident)
        if not src:
            continue
        requete = unquote(src["url"].split("q=")[1].split("&")[0]).replace("+", " ")
        check(urlparse(src["url"]).netloc == "news.google.com",
              "%s passe par news.google.com, aucun domaine nouveau" % ident)
        check(all('"%s"' % v in requete for v in
                  ("GTA 6", "GTA6", "GTA VI", "GTAVI",
                   "Grand Theft Auto 6", "Grand Theft Auto VI")),
              "%s porte les six écritures du jeu" % ident)
        check(mot in requete, "%s cherche bien son sujet (« %s »)" % (ident, mot))
        check(src.get("official") is False and src.get("lang") == langue,
              "%s : non officielle, langue %s (%s, %s)"
              % (ident, langue, src.get("official"), src.get("lang")))
    ids = [f["id"] for f in fetch_feeds.FEEDS]
    check(len(ids) == len(set(ids)), "les identifiants de FEEDS restent uniques")


def test_le_resume_est_nettoye_et_vide_sil_ne_dit_rien():
    """« Ya des bugs dans les descriptions » — Antoni, 20/10/2026.

    Deux défauts, mesurés sur les 4 235 articles du fil : 87,4 % des
    résumés portaient une entité HTML affichée telle quelle, et 85,6 % ne
    faisaient que répéter le titre suivi du nom du média.
    """
    print("\n[résumé] nettoyé, et vidé quand il ne dit rien")
    import feed_store as fs

    # 1. LES ENTITÉS. Le cas réel du fil, celui de la capture d'écran.
    vrai = fs.nettoie_resume(
        "Daft Punk aurait refus\u00e9 une offre colossale de Rockstar pour la "
        "bande-son de GTA 6&nbsp;&nbsp;Dexerto.fr",
        "Daft Punk aurait refus\u00e9 une offre colossale de Rockstar pour la "
        "bande-son de GTA 6 - Dexerto.fr")
    check(vrai == "",
          "l'article de la capture : le résumé répétait le titre, il est "
          "vidé (« %s »)" % vrai)

    propre = fs.nettoie_resume("Un r&eacute;sum&eacute;&nbsp;r&eacute;el&#8201;et long, "
                               "qui apporte vraiment du texte",
                               "Un titre tout autre")
    check("&" not in propre and "\u00a0" not in propre,
          "les entités sont décodées et les espaces insécables normalisés "
          "(« %s »)" % propre)
    check(propre.startswith("Un résumé réel et long"),
          "et le texte reste lisible (« %s »)" % propre[:40])

    # LE DOUBLE ÉCHAPPEMENT. Un flux qui échappe son HTML deux fois donne
    # « &amp;nbsp; » : une seule passe le rendrait « &nbsp; », visible à
    # l'écran. Deux passes au plus, pour ne pas boucler sur une
    # esperluette littérale.
    check(fs.nettoie_resume("A&amp;nbsp;B", "T") == "A B",
          "le double échappement est défait (« %s »)"
          % fs.nettoie_resume("A&amp;nbsp;B", "T"))
    check("&" in fs.nettoie_resume("Rock &amp;amp; Roll, et bien d'autres choses", "T"),
          "mais une vraie esperluette survit sans boucle infinie")

    # 2. LE RÉSUMÉ QUI NE DIT RIEN. Trois formes, toutes vues dans le fil.
    for desc, titre, pourquoi in (
            ("Le titre exact", "Le titre exact", "identique au titre"),
            ("Le titre exact\u00a0\u00a0Dexerto.fr", "Le titre exact - Dexerto.fr",
             "titre + nom du média collé"),
            ("Le titre exact  Times of India", "Le titre exact",
             "titre + un nom de média long"),
    ):
        check(fs.nettoie_resume(desc, titre) == "",
              "vidé : %s (« %s »)" % (pourquoi, fs.nettoie_resume(desc, titre)))

    # ET CE QU'IL NE FAUT PAS VIDER. Le seuil des 25 caractères est mesuré :
    # le plus long nom de média collé du fil en fait exactement 25. Un
    # résumé qui commence par le titre mais ajoute une vraie phrase reste.
    garde = fs.nettoie_resume(
        "Le titre exact, et puis une suite qui apporte vraiment quelque chose",
        "Le titre exact")
    check(garde.startswith("Le titre exact, et puis"),
          "gardé : un résumé qui prolonge le titre de plus de 25 caractères "
          "(« %s »)" % garde[:50])
    check(fs.nettoie_resume("Tout autre chose", "Le titre exact") == "Tout autre chose",
          "gardé : un résumé sans rapport avec le titre")
    check(fs.nettoie_resume("", "Le titre") == "" and fs.nettoie_resume(None, None) == "",
          "un résumé absent ne plante pas")

    # UNE URL EN GUISE DE NOM DE MÉDIA (24/10/2026). Le résumé, ici, est le
    # titre SANS la queue : s'il gardait l'URL dans la comparaison, il ne
    # commencerait plus par elle et serait pris pour un vrai résumé.
    check(fs.nettoie_resume("GTA VI Survey: 10% Plan to Skip Work Launch Day [2026]",
                            "GTA VI Survey: 10% Plan to Skip Work Launch Day [2026] - https://tech-insider.org/") == "",
          "un titre qui se termine par une URL de média est retiré avant la "
          "comparaison avec le résumé")

    # LES BALISES, qui étaient déjà retirées avant — on ne régresse pas.
    check(fs.nettoie_resume("<p>Du <b>texte</b> mis en forme et bien assez long</p>",
                            "T") == "Du texte mis en forme et bien assez long",
          "les balises sont toujours retirées")

    # IDEMPOTENTE. La repasse tourne à CHAQUE exécution du robot : si elle
    # n'était pas stable, elle rognerait un peu plus le même résumé tous
    # les jours.
    une = fs.nettoie_resume("Un r&eacute;sum&eacute; r&eacute;el et suffisamment long", "T")
    deux = fs.nettoie_resume(une, "T")
    check(une == deux, "repasser un résumé déjà nettoyé ne le change plus "
          "(« %s » / « %s »)" % (une[:30], deux[:30]))

    # 3. LA REPASSE RÉTROACTIVE. L'historique ne repasse jamais par la
    # collecte : sans elle, les 3 700 résumés déjà stockés gardent leurs
    # entités pour toujours.
    items = [
        {"title": "Un titre - Dexerto.fr",
         "description": "Un titre\u00a0\u00a0Dexerto.fr"},
        {"title": "Autre titre",
         "description": "Un vrai r&eacute;sum&eacute; qui apporte du texte"},
        {"title": "Sans résumé", "description": ""},
        {"title": "Déjà propre", "description": "Un résumé déjà propre et long"},
    ]
    nettoyes, vides = fs.normalize_stored_descriptions(items)
    check((nettoyes, vides) == (1, 1),
          "la repasse compte ce qu'elle a fait : %d nettoyé(s), %d vidé(s)"
          % (nettoyes, vides))
    check(items[0]["description"] == "",
          "le doublon du titre est vidé (« %s »)" % items[0]["description"])
    check(items[1]["description"] == "Un vrai résumé qui apporte du texte",
          "le vrai résumé est décodé (« %s »)" % items[1]["description"])
    check(items[3]["description"] == "Un résumé déjà propre et long",
          "et celui qui était déjà propre n'est pas touché")
    check(fs.normalize_stored_descriptions(items) == (0, 0),
          "une seconde repasse ne corrige plus rien — idempotente")

    # LE MÊME JUGE DES DEUX CÔTÉS. La collecte et la repasse doivent
    # définir « résumé » de la même façon, sinon un article neuf et un
    # article ancien n'obéissent pas aux mêmes règles.
    collecte = open("fetch_feeds.py", encoding="utf-8").read()
    check("feed_store.nettoie_resume(description, title)" in collecte,
          "la collecte passe par le juge partagé")
    check('re.sub("<[^<]+?>", "", description)' not in collecte,
          "et ne garde pas son ancien nettoyage à elle")
    check("normalize_stored_descriptions" in collecte,
          "la repasse rétroactive est bien appelée par le robot")

    # ET LE MODE DE SECOURS AUSSI. Il doit se passer du backend
    # précisément quand le backend manque.
    html_app = open("docs/index.html", encoding="utf-8").read()
    check("function nettoieResume(" in html_app,
          "le mode de secours a son miroir de nettoie_resume")
    check("stripHtml(item.description" not in html_app,
          "et plus aucun appel direct à stripHtml sur une description")
    check("RESTE_NOM_DE_MEDIA = %d" % fs.RESTE_NOM_DE_MEDIA in html_app,
          "les deux côtés partagent le seuil mesuré (%d)" % fs.RESTE_NOM_DE_MEDIA)


def test_lassistance_rockstar_est_une_source():
    """Ajoutée le 20/10/2026 — et c'est la correction d'une erreur à moi.

    Je l'avais écartée le matin même en écrivant « Google News n'indexe
    pas les pages d'assistance ». C'était faux : cinq articles de ce
    domaine étaient déjà dans le fil.
    """
    print("\n[assistance] support.rockstargames.com est une source")
    import fetch_feeds

    par_id = {f["id"]: f for f in fetch_feeds.FEEDS}
    check("rockstar-support" in par_id, "la source existe")
    if "rockstar-support" not in par_id:
        return
    src = par_id["rockstar-support"]
    check("site:support.rockstargames.com" in src["url"],
          "elle interroge le bon domaine (%s)" % src["url"][:70])
    check(src.get("official") is True,
          "elle est officielle : tout ce que rend ce domaine vient de "
          "Rockstar (%s)" % src.get("official"))

    # LA PREUVE QUE LA REQUÊTE N'EST PAS VIDE, et c'est ce qui me manquait
    # le matin : le fil CONTIENT déjà des articles de ce domaine, entrés
    # par site:rockstargames.com, qui couvre les sous-domaines.
    import json
    with open("docs/feed.json", encoding="utf-8") as fh:
        donnees = json.load(fh)
    items = donnees["items"] if isinstance(donnees, dict) else donnees
    assistance = [i for i in items
                  if "support.rockstargames.com" in (i.get("link") or "")]
    check(len(assistance) >= 1,
          "le fil contient déjà %d article(s) de ce domaine — la requête ne "
          "sera pas vide" % len(assistance))
    check(all(i.get("official") for i in assistance),
          "et ils sont tous marqués officiels, le domaine suffit à le dire")

    # LE FILTRE DE TITRE, rejoué avec la vraie fonction (03/11/2026). Un
    # titre officiel déclenche une notification : « service status » passe,
    # les notes de patch de GTA V ne doivent PAS passer.
    attendus = [
        ("Rockstar Games Service Status", True),
        ("Grand Theft Auto VI Title Update 1.01 Notes", True),
        ("GTAVI Title Update 1.01 Notes", True),
        ("GTAV Title Update 1.73 Notes", False),
        ("Title Update 1.02 Notes", False),
        ("Red Dead Online Update Notes", False),
    ]
    ecarts = ["%s -> %s" % (t_, fetch_feeds.passe_le_filtre(src, t_, ""))
              for t_, voulu in attendus
              if fetch_feeds.passe_le_filtre(src, t_, "") != voulu]
    check(not ecarts,
          "le filtre de titre : « service status » passe, GTA V reste refusé%s"
          % ("" if not ecarts else " — " + " | ".join(ecarts)))


def _valide_agenda(data, aujourdhui=None):
    """Les erreurs d'un docs/agenda.json, dans une liste (vide = valide).

    Une fonction et pas des assertions en ligne : c'est ce qui permet de
    l'éprouver sur des fichiers FAUX. Un contrôle qui n'a jamais refusé
    quoi que ce soit n'a jamais prouvé qu'il le pouvait.
    """
    import re as _re
    from datetime import date, timedelta
    import fetch_feeds

    aujourdhui = aujourdhui or date.today()

    def jour(s):
        if not isinstance(s, str) or not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return None
        try:
            return date.fromisoformat(s)
        except ValueError:
            return None

    erreurs = []
    if not isinstance(data, dict) or not isinstance(data.get("entrees"), list):
        return ["le fichier n'a pas de liste « entrees »"]
    entrees = data["entrees"]
    if len(entrees) > 8:
        erreurs.append("plus de 8 entrées (%d)" % len(entrees))
    vues, precedente = set(), None
    for k, e in enumerate(entrees):
        nom = "entrée %d" % (k + 1)
        if not isinstance(e, dict):
            erreurs.append("%s n'est pas un objet" % nom)
            continue
        d = jour(e.get("date"))
        if d is None:
            erreurs.append("%s : date illisible (%r)" % (nom, e.get("date")))
        else:
            if precedente is not None and d < precedente:
                erreurs.append("%s : pas dans l'ordre des dates" % nom)
            precedente = d
        libelle = e.get("libelle")
        if not isinstance(libelle, str) or not libelle.strip() or len(libelle) > 80:
            erreurs.append("%s : libellé absent ou de plus de 80 caractères" % nom)
        if (e.get("date"), libelle) in vues:
            erreurs.append("%s : doublon" % nom)
        vues.add((e.get("date"), libelle))
        statut = e.get("statut")
        if statut not in ("annonce", "presse"):
            erreurs.append("%s : statut inconnu (%r)" % (nom, statut))
        src = e.get("source")
        if not isinstance(src, dict):
            erreurs.append("%s : pas de source" % nom)
        else:
            for champ in ("media", "titre", "lien"):
                if not isinstance(src.get(champ), str) or not src[champ].strip():
                    erreurs.append("%s : source sans %s" % (nom, champ))
            lien = src.get("lien")
            if isinstance(lien, str) and not lien.startswith("https://"):
                erreurs.append("%s : le lien de la source n'est pas en https" % nom)
            # LA LIMITE « jamais annonce sans source officielle », rendue
            # mécanique : ce n'est plus une promesse, c'est un refus.
            if statut == "annonce" and not (isinstance(lien, str) and
                    fetch_feeds.lien_officiel(lien, fetch_feeds.OFFICIAL_DOMAINS)):
                erreurs.append("%s : « annonce » sans source sur un domaine officiel" % nom)
        v = jour(e.get("verifie_le"))
        if v is None:
            erreurs.append("%s : date de vérification illisible" % nom)
        elif v > aujourdhui + timedelta(days=1):
            erreurs.append("%s : vérifiée dans le futur" % nom)
        nb = e.get("nb_titres")
        if nb is not None and (not isinstance(nb, int) or isinstance(nb, bool) or nb < 1):
            erreurs.append("%s : nb_titres doit être un entier positif" % nom)
    return erreurs


def test_vecteurs_du_resume():
    """`nettoie_resume` rend ce que dit vecteurs_resume.json.

    Le même fichier est lu par test_navigateur.py contre `nettoieResume`
    (JavaScript) : les deux implémentations ne peuvent plus diverger sans
    qu'une des deux suites le dise. Avant, seule leur PRÉSENCE était vérifiée.
    """
    print("\n[résumé] les vecteurs partagés avec le mode de secours")
    with open("vecteurs_resume.json", encoding="utf-8") as f:
        cas = json.load(f)["cas"]
    check(len(cas) >= 10, "le fichier de vecteurs n'est pas vide (%d cas)" % len(cas))
    check(any("tech-insider" in c["titre"] for c in cas),
          "il garde le cas du titre qui finit par une URL")
    check(any(c["attendu"] == "" for c in cas) and any(c["attendu"] for c in cas),
          "et il contient des résumés vidés comme des résumés conservés")
    ecarts = []
    for c in cas:
        obtenu = feed_store.nettoie_resume(c["description"], c["titre"])
        if obtenu != c["attendu"]:
            ecarts.append("%s : %r au lieu de %r" % (c["nom"], obtenu, c["attendu"]))
    check(not ecarts, "nettoie_resume rend la sortie attendue pour chaque vecteur%s"
          % ("" if not ecarts else " — " + " | ".join(ecarts)))


def test_agenda_est_valide():
    """L'agenda est écrit à la main : rien ne garantit qu'il reste juste.

    Demandé par Antoni le 27/10/2026, trois entrées validées une à une. Une
    date fausse affichée dans le compteur se verrait : ce contrôle refuse
    mécaniquement ce qu'une relecture pourrait laisser passer.
    """
    print("\n[agenda] docs/agenda.json est valide, et le contrôle sait refuser")
    import json
    from datetime import date

    avec_fichier = _valide_agenda(
        json.load(open("docs/agenda.json", encoding="utf-8")))
    check(not avec_fichier,
          "le vrai fichier est valide (%s)" % (avec_fichier[:2] or "aucune erreur"))

    bonne = {"entrees": [{
        "date": "2026-11-12", "libelle": "Précharge", "statut": "presse",
        "source": {"media": "M", "titre": "T", "lien": "https://x.test/a"},
        "verifie_le": "2026-10-27", "nb_titres": 3}]}
    ref = date(2026, 10, 27)
    check(not _valide_agenda(bonne, ref),
          "le modèle de référence que les cas faux déforment est valide")

    def casse(modif):
        d = json.loads(json.dumps(bonne))
        modif(d)
        return _valide_agenda(d, ref)

    # LES CAS FAUX. Chacun doit être refusé, et pour la bonne raison.
    cas = [
        ("pas de lien", lambda d: d["entrees"][0]["source"].pop("lien"), "sans lien"),
        ("lien en http", lambda d: d["entrees"][0]["source"].update(lien="http://x.test/a"), "https"),
        ("pas de statut", lambda d: d["entrees"][0].pop("statut"), "statut"),
        ("statut inventé", lambda d: d["entrees"][0].update(statut="officiel"), "statut"),
        ("pas de date de vérification", lambda d: d["entrees"][0].pop("verifie_le"), "vérification"),
        ("vérifiée dans le futur", lambda d: d["entrees"][0].update(verifie_le="2026-12-01"), "futur"),
        ("date impossible", lambda d: d["entrees"][0].update(date="2026-13-45"), "date"),
        ("libellé vide", lambda d: d["entrees"][0].update(libelle="  "), "libellé"),
        ("nb_titres nul", lambda d: d["entrees"][0].update(nb_titres=0), "nb_titres"),
        ("source absente", lambda d: d["entrees"][0].pop("source"), "source"),
        ("pas de liste", lambda d: d.update(entrees="x"), "liste"),
    ]
    for nom, modif, mot in cas:
        err = casse(modif)
        check(any(mot in e for e in err),
              "refusé : %s (%s)" % (nom, err[:1] or "ACCEPTÉ À TORT"))

    # « annonce » : la limite qui compte le plus. Sur un site de presse,
    # refusé ; sur le domaine de Rockstar, accepté.
    err = casse(lambda d: d["entrees"][0].update(statut="annonce"))
    check(any("annonce" in e and "officiel" in e for e in err),
          "refusé : « annonce » sur un site de presse (%s)" % (err[:1] or "ACCEPTÉ À TORT"))
    ok = casse(lambda d: (d["entrees"][0].update(statut="annonce"),
                          d["entrees"][0]["source"].update(
                              lien="https://www.rockstargames.com/newswire/article/abc")))
    check(not ok,
          "accepté : « annonce » sur le domaine de Rockstar (%s)" % (ok[:1] or "ok"))

    # Les règles d'ensemble : l'ordre, le doublon, la taille.
    def deux(d):
        d["entrees"].append(dict(d["entrees"][0], date="2026-11-05"))
    check(any("ordre" in e for e in casse(deux)),
          "refusé : des entrées pas dans l'ordre des dates")
    def doublon(d):
        d["entrees"].append(dict(d["entrees"][0]))
    check(any("doublon" in e for e in casse(doublon)),
          "refusé : un doublon")
    def trop(d):
        d["entrees"] = [dict(bonne["entrees"][0], date="2026-11-%02d" % (k + 1))
                        for k in range(9)]
    check(any("plus de 8" in e for e in casse(trop)),
          "refusé : plus de 8 entrées")


def test_meta_description():
    """La page a une meta description (10/12/2026, audit Lighthouse : SEO 90 → « le document n'a pas de meta description »).

    Invisible à l'écran : c'est la phrase que les moteurs de recherche affichent sous le titre du site (sans elle ils choisissent un extrait au hasard). Le contrôle exige la balise,
    non vide, d'une longueur lisible dans les résultats (50 à 160 caractères : au-delà Google coupe), une seule fois, et la même langue que la page (français).
    """
    print("\n[SEO] la page a une meta description")
    import re
    html = open("docs/index.html", encoding="utf-8").read()
    trouvees = re.findall(r'<meta\s+name="description"\s+content="([^"]*)"\s*>', html)
    check(len(trouvees) == 1, "une seule balise meta description (%d)" % len(trouvees))
    texte = trouvees[0] if trouvees else ""
    check(50 <= len(texte) <= 160, "longueur lisible dans les résultats de recherche : %d caractères (50 à 160)" % len(texte))
    check("GTA" in texte and "<" not in texte and "{" not in texte, "elle parle du site et ne contient ni balise ni gabarit non rempli")


def test_la_publication_du_robot_reconnait_un_envoi_arrive():
    """L'étape « Publier le résultat » reconnaît un envoi arrivé malgré une coupure réseau (18/12/2026).

    Le 18/12 à 20 h 06 UTC, github.com a refusé les connexions pendant une trentaine de secondes. Un `git push` du robot a ABOUTI côté GitHub mais le robot n'en a vu que l'erreur ; la récupération de
    l'état distant échouait aussi, et la boucle est repartie d'une copie périmée pour finir en « Échec de publication » (passage rouge, alerte Discord) alors que le fil était en ligne.

    Ce contrôle extrait l'étape du workflow telle qu'elle est écrite et la FAIT TOURNER (bash -e) dans un dépôt de test, avec un faux `git` qui rejoue les coupures : un envoi qui arrive mais dont la
    réponse se perd, une récupération qui tombe en panne, un réseau coupé de bout en bout. Les pauses sont mises à zéro (PAUSE_PUBLICATION). Le chemin « fusion avec un distant qui a avancé » (merge_feed.py)
    n'est PAS rejoué ici : il est inchangé.
    """
    print("\n[robot] la publication reconnaît un envoi arrivé malgré une coupure réseau")
    import re, shutil, subprocess, tempfile, textwrap
    yml = open(".github/workflows/update-feeds.yml", encoding="utf-8").read()
    debut = yml.index("      - name: Publier le résultat")
    reste = yml[debut:].split("\n")
    corps, dedans = [], False
    for ligne in reste[1:]:
        if not dedans:
            if ligne.strip() == "run: |":
                dedans = True
            continue
        if ligne.strip() and not ligne.startswith(" " * 10):
            break
        corps.append(ligne[10:] if ligne.startswith(" " * 10) else "")
    script = "\n".join(corps) + "\n"
    git_reel = shutil.which("git")
    base = tempfile.mkdtemp(prefix="publication-")
    chemin_script = os.path.join(base, "etape.sh")
    open(chemin_script, "w", encoding="utf-8").write(script)
    syntaxe = subprocess.run(["bash", "-n", chemin_script], capture_output=True, text=True)
    check(syntaxe.returncode == 0, "l'étape extraite est une syntaxe bash valide (%s)" % (syntaxe.stderr.strip()[:80] or "ok"))
    faux_git = textwrap.dedent('''\
        #!/bin/bash
        # Faux git de test : laisse tout passer sauf push et fetch, qu'il fait échouer comme le réseau le fait.
        cpt() { n=$(cat "$ETAT/$1" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$ETAT/$1"; echo $n; }
        case "$1" in
          push) n=$(cpt push)
                # « perdu » : l'envoi ARRIVE chez GitHub mais le client ne voit qu'une erreur, donc il ne met PAS à jour sa référence locale origin/main (comme le 18/12/2026).
                if [ "$SCEN_PUSH" = "perdu" ] && [ "$n" -le "${SCEN_PUSH_N:-1}" ]; then ancien=$("$GIT_REEL" rev-parse refs/remotes/origin/main); "$GIT_REEL" "$@"; "$GIT_REEL" update-ref refs/remotes/origin/main "$ancien"; echo "error: RPC failed; curl 56 (simulé)" >&2; exit 1; fi
                if [ "$SCEN_PUSH" = "coupe" ]; then echo "fatal: unable to access (simulé)" >&2; exit 128; fi ;;
          fetch) n=$(cpt fetch)
                if [ "$n" -le "${SCEN_FETCH_PANNE:-0}" ]; then echo "fatal: unable to access (simulé)" >&2; exit 128; fi ;;
        esac
        exec "$GIT_REEL" "$@"
    ''')

    def execute(scenario, push=None, push_n=1, fetch_panne=0):
        rep = tempfile.mkdtemp(prefix="scenario-", dir=base)
        distant, travail, bin_, etat, temp = (os.path.join(rep, x) for x in ("distant.git", "travail", "bin", "etat", "runner"))
        for d in (bin_, etat, temp):
            os.makedirs(d)
        env = {**os.environ, "HOME": rep, "GIT_REEL": git_reel, "ETAT": etat, "RUNNER_TEMP": temp, "PAUSE_PUBLICATION": "0",
               "PATH": bin_ + os.pathsep + os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1"}
        def g(*a, cwd=None, **k):
            return subprocess.run([git_reel, *a], cwd=cwd, env=env, capture_output=True, text=True, **k)
        g("init", "--bare", "-b", "main", distant)
        g("clone", distant, travail)
        g("config", "user.name", "t", cwd=travail); g("config", "user.email", "t@t", cwd=travail)
        for chemin in ("docs/feed.json", "docs/feed-recent.json", "docs/archives/2026-12.json", "decode-cache.json", "elagues-recents.json"):
            os.makedirs(os.path.dirname(os.path.join(travail, chemin)) or travail, exist_ok=True)
            open(os.path.join(travail, chemin), "w").write('{"items": []}\n')
        g("add", "-A", cwd=travail); g("commit", "-m", "initial", cwd=travail); g("push", "origin", "HEAD:main", cwd=travail)
        depart = g("rev-parse", "HEAD", cwd=travail).stdout.strip()
        open(os.path.join(travail, "docs/feed.json"), "w").write('{"items": [{"link": "a"}]}\n')   # le travail du passage
        open(os.path.join(bin_, "git"), "w").write(faux_git); os.chmod(os.path.join(bin_, "git"), 0o755)
        env.update({"SCEN_PUSH": push or "", "SCEN_PUSH_N": str(push_n), "SCEN_FETCH_PANNE": str(fetch_panne)})
        r = subprocess.run(["bash", "-e", chemin_script], cwd=travail, env=env, capture_output=True, text=True, timeout=120)
        tete = g("rev-parse", "HEAD", cwd=travail).stdout.strip()
        sur_distant = g("--git-dir", distant, "log", "--format=%s", "main").stdout.split("\n")
        return {"rc": r.returncode, "sortie": r.stdout + r.stderr, "commit_garde": tete != depart, "nb_distant": len([x for x in sur_distant if x])}

    a1 = execute("a1", push="perdu", push_n=1, fetch_panne=2)
    check(a1["rc"] == 0 and "déjà arrivée" in a1["sortie"] and a1["nb_distant"] == 2,
          "envoi arrivé mais réponse perdue, récupération en panne deux fois : le robot le reconnaît et termine au vert (code %d)" % a1["rc"])
    a2 = execute("a2", push="perdu", push_n=1, fetch_panne=3)
    check(a2["rc"] == 0 and a2["nb_distant"] == 2,
          "même cas, récupération en panne sur toute la première tentative : il réessaie sans toucher au dépôt et termine au vert (code %d)" % a2["rc"])
    d = execute("d", push="perdu", push_n=99, fetch_panne=9999)
    check(d["rc"] == 1 and d["commit_garde"],
          "envoi arrivé mais récupération en panne jusqu'au bout : impossible de le savoir, échec honnête, et le commit du passage n'est PAS écrasé par un état périmé (code %d)" % d["rc"])
    b = execute("b", push="coupe", fetch_panne=9999)
    check(b["rc"] == 1 and b["commit_garde"] and b["nb_distant"] == 1,
          "réseau coupé de bout en bout, rien d'arrivé : échec, commit local gardé, distant intact (code %d, %d commit(s) distant)" % (b["rc"], b["nb_distant"]))
    c = execute("c")
    check(c["rc"] == 0 and "Publication réussie (tentative 1)" in c["sortie"] and c["nb_distant"] == 2,
          "cas normal : publication réussie dès la première tentative (code %d)" % c["rc"])
    shutil.rmtree(base, ignore_errors=True)


def test_le_bilan_des_decodages_dit_ce_que_l_elagage_retire():
    """Le journal du robot sépare les liens décodés qui restent de ceux que l'élagage retire aussitôt (18/12/2026).

    Constat du 18/12/2026 sur 13 passages : depuis 11 h, 500 à 650 liens Google décodés par passage et presque autant d'entrées de cache « périmé(s) retiré(s) » ; si ce sont les mêmes, ils sont re-décodés
    au passage suivant, en boucle. Rien ne le montrait. Le contrôle exerce la fonction pure sur des caches fabriqués : ce qui est décodé ce passage (absent du cache de départ), ce qui est retiré à
    l'élagage, les domaines et exemples des retirés, aucune ligne quand rien n'est décodé ; et vérifie que main() prend l'instantané du départ AVANT l'élagage et imprime ces lignes.
    """
    print("\n[robot] le bilan des décodages dit ce que l'élagage retire")
    import ast
    import fetch_feeds
    depart = {"https://news.google.com/rss/articles/a"}
    avant = {"https://news.google.com/rss/articles/a": "https://x.fr/ancien",
             "https://news.google.com/rss/articles/b": "https://y.com/garde",
             "https://news.google.com/rss/articles/c": "https://y.com/perdu1",
             "https://news.google.com/rss/articles/d": "https://z.org/perdu2"}
    final = {k: v for k, v in avant.items() if "perdu" not in v}
    b = fetch_feeds.bilan_decodages(depart, avant, final)
    check(b["decodes"] == 3 and b["ecartes"] == 2, "trois liens décodés ce passage (le cache de départ n'en fait pas partie), dont deux retirés (%d, %d)" % (b["decodes"], b["ecartes"]))
    check(dict(b["domaines"]) == {"y.com": 1, "z.org": 1} and sorted(b["exemples"]) == ["https://y.com/perdu1", "https://z.org/perdu2"],
          "les domaines et exemples sont ceux des SEULS liens retirés (%s)" % (b["domaines"],))
    lignes = fetch_feeds.lignes_bilan_decodages(b)
    check(lignes and "3 lien(s) résolu(s), dont 2 écarté(s)" in lignes[0] and "y.com 1" in lignes[0] and len(lignes) == 3,
          "la ligne de journal donne les deux nombres et les domaines, puis un exemple par lien retiré")
    rien = fetch_feeds.bilan_decodages(depart, dict(avant), dict(avant))
    check(rien["ecartes"] == 0 and "domaines" not in fetch_feeds.lignes_bilan_decodages(rien)[0],
          "rien de retiré : la ligne donne le compte sans domaines")
    check(fetch_feeds.lignes_bilan_decodages(fetch_feeds.bilan_decodages(depart, depart, depart)) == [],
          "rien de décodé : aucune ligne de journal")
    src = open("fetch_feeds.py", encoding="utf-8").read()
    arbre = ast.parse(src)
    main = next(n for n in ast.walk(arbre) if isinstance(n, ast.FunctionDef) and n.name == "main")
    corps = ast.get_source_segment(src, main)
    check("lignes_bilan_decodages(bilan_decodages(" in corps and corps.index("cles_depart = set(") < corps.index("elague_cache_decodage("),
          "main() prend l'instantané du cache AVANT l'élagage et imprime le bilan")


def test_la_ligne_d_echec_dit_ce_que_le_serveur_a_repondu():
    """19/12/2026 : « not well-formed » 17 fois par passage sans dire ce que le serveur avait répondu (code HTTP, type et taille du contenu)."""
    print("\n[journal] la ligne « échec : » d'un flux malformé porte le code HTTP et les en-têtes")
    import types
    import fetch_feeds as ff
    d = ff.detail_reponse(types.SimpleNamespace(status=429, headers={"content-type": "text/html; charset=utf-8", "content-length": "312"}))
    check(d == " (HTTP 429, text/html; charset=utf-8, 312 octets)", "code, type et taille de la réponse (%r)" % d)
    check(ff.detail_reponse(types.SimpleNamespace(status=200, headers={})) == " (HTTP 200)", "sans en-têtes : seulement le code")
    check(ff.detail_reponse(types.SimpleNamespace()) == "" and ff.detail_reponse(types.SimpleNamespace(status="x", headers=[1])) == "",
          "entrée inutilisable (rien, code non entier, en-têtes qui ne sont pas un dictionnaire) : chaîne vide, aucune exception")
    check(len(ff.detail_reponse(types.SimpleNamespace(status=200, headers={"content-type": "x" * 500}))) < 120, "une valeur d'en-tête démesurée est coupée")
    flux = types.SimpleNamespace(status=429, bozo=True, bozo_exception=Exception("not well-formed (invalid token)"), entries=[], version="",
                                 href=None, etag=None, modified=None, headers={"content-type": "text/html"})
    vrai = ff.feedparser.parse
    ff.feedparser.parse = lambda *a, **k: flux
    try:
        _, info, journal = ff.collect_feed_items({"id": "t", "name": "Flux de test", "url": "https://example.org/rss", "lang": "en"}, {}, {})
    finally:
        ff.feedparser.parse = vrai
    ligne = next((l for l in journal if "échec :" in l), "")
    check("not well-formed (invalid token) (HTTP 429, text/html)" in ligne and journal[0] == "[Flux de test] récupération...",
          "la ligne d'échec du journal porte le code HTTP et le type, sous l'en-tête du flux (%r)" % ligne)
    check(info.get("panne_serveur") is True and info.get("raw_count") == 0, "le comportement du robot ne change pas : un 429 reste une panne de serveur (%s)" % {k: info.get(k) for k in ("panne_serveur", "raw_count")})


def test_le_cache_de_decodage_garde_les_vieux_liens_que_google_resert():
    """Le cache de décodage garde un lien refusé pour son âge tant que Google le resert (19/12/2026).

    Mesuré le 19/12/2026 sur cinq passages (journal du robot, #369) : 534 à 650 liens décodés par passage, 530 à 647 retirés aussitôt du cache, et « 604 article(s)
    refusé(s) à l'entrée : plus anciens que le plancher » dans le même journal. Le plancher refuse l'article APRÈS le décodage (le statut officiel, qui protège du plancher,
    dépend du lien décodé) ; l'élagage ne gardait que les articles du fil ; le lendemain d'heure, le même lien était redécodé. Le contrôle rejoue la boucle avec un faux
    décodeur : un vieux lien vu ce passage doit rester en cache, un lien que plus aucun flux ne montre doit partir.
    """
    import ast
    import fetch_feeds
    print("\n[cache de décodage] les vieux liens que Google resert restent en cache")
    appels = []
    vrai_decodeur = fetch_feeds.decode_google_news_link
    fetch_feeds.decode_google_news_link = lambda lien: (appels.append(lien), "https://media.test/" + lien[-3:])[1]
    try:
        fetch_feeds.reinitialise_liens_vus()
        cache = {"https://news.google.com/rss/articles/CBMdisparu": "https://media.test/disparu"}
        fetch_feeds.predecode_links(["https://news.google.com/rss/articles/CBMvieux", "https://news.google.com/rss/articles/CBMfil"], cache)
        fil = [{"link": "https://media.test/fil", "date": "2026-12-18T10:00:00+00:00"}]   # le vieux article a été refusé : il n'est pas dans le fil
        check(len(appels) == 2, "premier passage : les deux liens neufs sont décodés (%s)" % len(appels))
        reste = feed_store.elague_cache_decodage(dict(cache), fil, fetch_feeds._LIENS_VUS)
        check("https://news.google.com/rss/articles/CBMvieux" in reste,
              "le vieux lien, refusé après son décodage mais encore servi par le flux, reste en cache")
        check("https://news.google.com/rss/articles/CBMdisparu" not in reste,
              "un lien que plus aucun flux ne montre et dont l'article n'est plus au fil part, lui : le cache reste borné")
        # Le passage suivant : le robot repart du cache gardé, le flux resert le même lien.
        appels.clear(); fetch_feeds.reinitialise_liens_vus()
        fetch_feeds.predecode_links(["https://news.google.com/rss/articles/CBMvieux"], dict(reste))
        check(appels == [], "passage suivant : le vieux lien n'est plus redécodé (%s appel(s))" % len(appels))
        check(set(feed_store.elague_cache_decodage(dict(cache), fil)) == {"https://news.google.com/rss/articles/CBMfil"},
              "sans la liste des liens vus, l'ancien comportement subsiste (compatibilité des appels à deux arguments)")
    finally:
        fetch_feeds.decode_google_news_link = vrai_decodeur
        fetch_feeds.reinitialise_liens_vus()
    src = open("fetch_feeds.py", encoding="utf-8").read()
    main = next(n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef) and n.name == "main")
    corps = ast.get_source_segment(src, main)
    check("elague_cache_decodage(decoded_cache, all_items, _LIENS_VUS)" in corps and "reinitialise_liens_vus()" in corps,
          "main() remet la liste à zéro au départ et la donne à l'élagage")


def test_manifeste_identite_et_metadonnees():
    """L'identifiant du manifeste est celui que l'app installée a déjà (03/12/2026, audit UI/UX d'Antoni).

    web.dev et MDN recommandent un `id`. Piège relevé dans la doc MDN : un `id` relatif se résout par rapport à l'ORIGINE de `start_url`, pas à son dossier. Le premier plan
    (`"./index.html"`) aurait donné https://antoniman31.github.io/index.html au lieu de .../gta6-backend/index.html : un autre identifiant, donc une autre appli aux yeux du navigateur,
    et l'app déjà installée sur le S26 aurait été traitée comme une inconnue. Sans `id`, l'identifiant est l'adresse de `start_url` : l'`id` écrit doit donc la redonner EXACTEMENT.
    Le contrôle fait la résolution du navigateur sur l'adresse publique du site (celle du robot Discord), et montre aussi que la valeur piégée donnerait autre chose.
    """
    print("\n[manifeste] identifiant inchangé, langue et catégories")
    from urllib.parse import urljoin, urlsplit
    import discord_notify
    m = json.load(open("docs/manifest.json", encoding="utf-8"))
    site = discord_notify.SITE_URL
    demarrage = urljoin(site + "manifest.json", m["start_url"])
    origine = "{0.scheme}://{0.netloc}/".format(urlsplit(demarrage))
    check(isinstance(m.get("id"), str) and m["id"].strip() != "", "le manifeste déclare un id")
    identifiant = urljoin(origine, m.get("id", "")).split("#")[0]
    check(identifiant == demarrage,
          "l'id se résout sur l'adresse de start_url, l'identité de l'app installée ne change pas (%s contre %s)" % (identifiant, demarrage))
    piege = urljoin(origine, "./index.html")
    check(piege != demarrage, "la valeur « ./index.html » donnerait un autre identifiant (%s) : le contrôle sait dire non" % piege)
    check(m.get("lang") == "fr", "le manifeste déclare la langue française (%s)" % m.get("lang"))
    check(isinstance(m.get("categories"), list) and m["categories"] and all(isinstance(c, str) and c for c in m["categories"]),
          "le manifeste déclare au moins une catégorie (%s)" % m.get("categories"))


def test_ecran_de_chargement_et_manifeste():
    """Le manifeste et l'écran de chargement disent les mêmes couleurs et le même logo.

    L'écran de lancement d'Android vient du manifeste : `background_color` valait
    #0a0e14 et `theme_color` le bleu d'accent #5493ff, alors que le fond sombre de
    l'app est #0a0d0f (mesuré le 07/11/2026). Le logo de l'écran de chargement est
    embarqué dans la page en base64 : un test compare ses octets au fichier.
    """
    print("\n[chargement] manifeste et logo embarqué")
    import re, base64, json

    html = open("docs/index.html", encoding="utf-8").read()
    manifeste = json.load(open("docs/manifest.json", encoding="utf-8"))
    # LE PAYSAGE (24/11/2026). Le manifeste disait « orientation: portrait » : une fois installée, l'app restait couchée sur le côté
    # pour Android, et la disposition PC dès 800 px en paysage (PR #329) n'arrivait jamais jusqu'à la page sur le téléphone d'Antoni.
    # Aucun test du navigateur ne peut le voir (il simule une taille d'écran, pas le verrou d'Android) : on lit le manifeste.
    check(manifeste.get("orientation", "any") not in ("portrait", "portrait-primary", "portrait-secondary"),
          "le manifeste ne verrouille pas l'orientation en portrait (valeur : %r)" % manifeste.get("orientation"))
    check("(min-width:800px) and (orientation:landscape)" in html,
          "la page a bien la règle du paysage que le manifeste doit laisser passer")
    racine = re.search(r":root\{[^}]*?--bg:\s*(#[0-9a-fA-F]{6})", html, re.S)
    check(racine is not None, "le fond sombre se lit dans la feuille de style")
    fond = racine.group(1).lower() if racine else "?"
    check(manifeste.get("background_color", "").lower() == fond,
          "background_color du manifeste (%s) est le fond sombre de l'app (%s)"
          % (manifeste.get("background_color"), fond))
    check(manifeste.get("theme_color", "").lower() == fond,
          "theme_color du manifeste (%s) aussi : le bleu d'accent n'était le fond d'aucun thème"
          % manifeste.get("theme_color"))

    # Le logo n'est plus une image <img> (17/11/2026) : c'est un masque embarqué dans la feuille de style, dont la couleur vient du CSS.
    m = re.search(r'--logo-vi:url\("data:image/png;base64,([A-Za-z0-9+/=]+)"\)', html)
    check(m is not None, "la page embarque le masque du logo (--logo-vi)")
    if m:
        check(base64.b64decode(m.group(1)) == open("docs/logo-vi.png", "rb").read(),
              "et ce sont exactement les octets de logo-vi.png")
    check(re.search(r'<div id="splash".*?class="logo-vi splash-logo".*?GTA6<span>_WATCH</span>', html, re.S) is not None,
          "l'écran de chargement porte le logo puis « GTA6_WATCH » dessous")
    check('class="logo-vi brand-logo"' in html and 'class="logo-vi ff-logo"' in html,
          "l'en-tête et l'écran final de minuit portent le même logo")
    check('id="splash"' in html and "SPLASH_DUREE_MIN_MS" in html,
          "la page porte l'écran et sa durée minimale")


def test_le_vi_sur_chaque_message_discord():
    print("\n[discord] le VI sur chaque message : avatar, pied de message, couleurs du logo")
    import copy, io, math, os as _os, struct
    import discord_notify, feed_store, tableau_discord

    # Les couleurs : du bleu au rose, et le rose de l'après-sortie est celui du logo.
    check((feed_store.COULEUR_COMPTEUR_NEUTRE, feed_store.COULEUR_COMPTEUR_SOON, feed_store.COULEUR_COMPTEUR_URGENT, feed_store.COULEUR_COMPTEUR_FINAL,
           feed_store.COULEUR_COMPTEUR_APRES) == (0x3380FF, 0x8488E7, 0xBE82CF, 0xF87DB7, 0xF87DB7)
          and discord_notify.COULEUR_BILAN == 0xF87DB7,
          "paliers du bleu au rose, rose du logo pour l'après-sortie et le bilan")
    # Le dégradé : chaque palier se rapproche du rose (le canal rouge monte, le bleu descend).
    paliers = [feed_store.COULEUR_COMPTEUR_NEUTRE, feed_store.COULEUR_COMPTEUR_SOON, feed_store.COULEUR_COMPTEUR_URGENT, feed_store.COULEUR_COMPTEUR_FINAL]
    check(all((a >> 16) < (b >> 16) for a, b in zip(paliers, paliers[1:])), "les paliers montent en rouge, du bleu au rose : c'est un dégradé")

    # avec_le_vi : une copie, l'avatar, le pied sur le DERNIER embed seulement.
    message = {"username": "x", "embeds": [{"title": "a", "description": "b"}, {"title": "c", "description": "d"}]}
    avant = copy.deepcopy(message)
    out = discord_notify.avec_le_vi(message)
    check(message == avant, "le message de l'appelant n'est pas modifié (copie)")
    check(out["avatar_url"] == feed_store.AVATAR_DISCORD_URL and out["username"] == "x", "l'avatar du robot est le VI, l'expéditeur est gardé")
    check("footer" not in out["embeds"][0] and out["embeds"][1]["footer"] == {"text": "GTA6_WATCH · heure de Paris", "icon_url": feed_store.AVATAR_DISCORD_URL},
          "le pied « GTA6_WATCH · heure de Paris » et son icône sont sur le dernier embed seulement")
    deja = {"avatar_url": "https://autre/x.png", "embeds": [{"title": "a", "footer": {"text": "mien"}}]}
    out2 = discord_notify.avec_le_vi(deja)
    check(out2["avatar_url"] == "https://autre/x.png" and out2["embeds"][0]["footer"] == {"text": "mien"}, "un avatar ou un pied déjà posé n'est jamais écrasé")
    gros = {"embeds": [{"title": "t", "description": "x" * (discord_notify.EMBEDS_TOTAL_MAX - 5)}]}
    check("footer" not in discord_notify.avec_le_vi(gros)["embeds"][0], "le pied ne fait JAMAIS dépasser les 6 000 caractères de Discord : il saute")
    check("embeds" not in discord_notify.avec_le_vi({"content": "seul"}) and discord_notify.avec_le_vi({"content": "seul"})["avatar_url"],
          "un message sans embed reçoit l'avatar, pas de pied")

    # Le vrai chemin d'envoi : ce que reçoit Discord.
    recu = []

    class Rep:
        status_code = 204
        text = ""

    vrai_post = discord_notify.requests.post
    vrai_url = discord_notify.DISCORD_WEBHOOK_URL
    try:
        discord_notify.DISCORD_WEBHOOK_URL = "https://discord.test/webhook/secret"
        discord_notify.requests.post = lambda url, json=None, **k: recu.append(json) or Rep()
        discord_notify.send_discord_with_retry({"title": "t", "description": "d", "color": 1}, "essai")
    finally:
        discord_notify.requests.post = vrai_post
        discord_notify.DISCORD_WEBHOOK_URL = vrai_url
    check(len(recu) == 1 and recu[0]["avatar_url"] == feed_store.AVATAR_DISCORD_URL and recu[0]["embeds"][0]["footer"]["icon_url"] == feed_store.AVATAR_DISCORD_URL,
          "à l'envoi réel, l'avatar et le pied du VI partent avec le message")

    # Le tableau du jour (son propre chemin d'envoi) porte l'avatar aussi.
    src = open("tableau_discord.py", encoding="utf-8").read()
    check("avatar_url=feed_store.AVATAR_DISCORD_URL" in src, "le tableau du jour est créé avec l'avatar du VI")

    # L'image d'avatar : un PNG carré, assez grand, sur le fond sombre, avec une marge pour le cercle.
    chemin = "docs/avatar-discord.png"
    check(_os.path.exists(chemin), "docs/avatar-discord.png existe (c'est l'adresse publiée par GitHub Pages)")
    if _os.path.exists(chemin):
        d = open(chemin, "rb").read()
        l, h = struct.unpack(">II", d[16:24])
        largeur, hauteur, bpp, lignes = _pixels_png(chemin)
        fond = lignes[0][0:3]
        rayon = 0.0
        for y in range(hauteur):
            for x in range(largeur):
                p = lignes[y][x * bpp:x * bpp + 3]
                if max(abs(p[0] - fond[0]), abs(p[1] - fond[1]), abs(p[2] - fond[2])) > 12:
                    rayon = max(rayon, math.hypot(x - largeur / 2, y - hauteur / 2))
        check(l == h == 512 and max(abs(a - b) for a, b in zip(fond, (10, 13, 15))) <= 2 and rayon <= largeur * 0.5 - 8,
              "l'avatar fait 512 x 512, sur le fond du manifeste, et le VI tient dans le cercle (rayon du dessin %.0f px sur 256)" % rayon)


def test_apercu_de_lien_et_couverture():
    print("\n[PR C] aperçu de lien (og:image) et couverture du dépôt")
    import os as _os, re, struct
    html = open("docs/index.html", encoding="utf-8").read()
    tete = html[:html.index("</head>")]
    meta = dict(re.findall(r'<meta (?:property|name)="((?:og|twitter):[a-z_:]+)" content="([^"]*)"', tete))
    for cle in ("og:type", "og:title", "og:description", "og:url", "og:image", "og:image:width", "og:image:height", "og:image:alt", "twitter:card"):
        check(cle in meta and meta[cle].strip(), "la balise %s est dans l'en-tête de la page" % cle)
    site = "https://antoniman31.github.io/gta6-backend/"
    check(meta.get("og:url") == site and meta.get("og:image", "").startswith(site) and meta.get("twitter:card") == "summary_large_image",
          "les adresses de l'aperçu sont absolues et celles du site publié")
    fichier = "docs/" + meta.get("og:image", "")[len(site):]
    check(_os.path.exists(fichier), "l'image de l'aperçu existe dans docs/ (%s)" % fichier)
    if _os.path.exists(fichier):
        d = open(fichier, "rb").read()
        l, h = struct.unpack(">II", d[16:24])
        check(d[:8] == b"\x89PNG\r\n\x1a\n" and (l, h) == (int(meta["og:image:width"]), int(meta["og:image:height"])) == (1200, 630) and len(d) < 300000,
              "c'est un PNG de 1200 x 630 qui annonce sa vraie taille, et il reste léger (%d x %d, %d octets)" % (l, h, len(d)))
    check(len(meta.get("og:description", "")) <= 200 and len(meta.get("og:title", "")) <= 70, "titre et description tiennent dans une carte d'aperçu")
    readme = open("README.md", encoding="utf-8").read()
    m = re.match(r"!\[[^\]]+\]\((docs/[A-Za-z0-9_.-]+\.png)\)\n", readme)
    check(m is not None and _os.path.exists(m.group(1)), "le README s'ouvre sur son image de couverture, qui existe (%s)" % (m.group(1) if m else "absente"))
    if m and _os.path.exists(m.group(1)):
        l, h = struct.unpack(">II", open(m.group(1), "rb").read()[16:24])
        check((l, h) == (1280, 320), "la couverture fait 1280 x 320 (%d x %d)" % (l, h))


def test_le_suivi_des_sources_muettes_reste_un_dictionnaire():
    """Panne du 21/11/2026 : la PR M avait écrasé `silence` (le suivi des sources muettes) par un booléen, et feed.json a porté `true`.

    Du 18/11 au 21/11, `sources_silence` valait `false` (lu comme `{}`, donc des chronomètres remis à zéro sans bruit), puis `true` quand la pause de nuit est revenue :
    le passage de 02h00 (Paris) a planté sur `.get` d'un booléen et plus rien n'a été publié. Aucun contrôle ne regardait ce que main() écrit dans cette clé.
    """
    print("\n[panne 21/11] le suivi des sources muettes reste un dictionnaire")
    import ast
    import fetch_feeds as ff
    src = open("fetch_feeds.py", encoding="utf-8").read()
    principal = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "main")
    affectations = []
    for n in ast.walk(principal):
        cibles = n.targets if isinstance(n, ast.Assign) else ([n.target] if isinstance(n, (ast.AugAssign, ast.AnnAssign)) else [])
        for c in cibles:
            if any(isinstance(m, ast.Name) and m.id == "silence" for m in ast.walk(c)):
                affectations.append(n.lineno)
    check(len(affectations) == 1,
          "main() n'affecte `silence` qu'UNE fois (le suivi rendu par suivre_sources_muettes), jamais un booléen par-dessus (lignes : %s)" % affectations)
    check('"sources_silence": silence,' in src, "et c'est bien ce suivi qui est publié sous `sources_silence`")
    sain = {"a": {"depuis": "2026-11-01T00:00:00+00:00", "succes": 0, "alertee": True}}
    check(ff.lis_silence_precedent({"sources_silence": sain}) == sain, "un vrai suivi est relu tel quel")
    douteux = (True, False, None, 0, 1, "oui", ["a"])
    check(all(ff.lis_silence_precedent({"sources_silence": v}) == {} for v in douteux),
          "une valeur qui n'est pas un dictionnaire (true, false, null, 0, 1, texte, liste) repart d'un suivi vide au lieu de planter")
    check(ff.lis_silence_precedent({}) == {} and ff.lis_silence_precedent(None) == {}, "une clé absente ou un fichier vide aussi")
    try:
        suivi, alertes = ff.suivre_sources_muettes([{"id": "a", "status": "ok", "name": "A"}], ff.lis_silence_precedent({"sources_silence": True}))
        plante = None
    except Exception as e:                         # le contrôle doit dire ce qui casse, pas casser lui-même
        suivi, alertes, plante = None, None, repr(e)
    check(plante is None and isinstance(suivi, dict), "avec `true` dans feed.json, le suivi des sources ne plante plus (%s)" % plante)


def test_les_cles_publiees_ont_le_bon_type():
    """Chaque clé que le robot publie (docs/feed.json et feed-recent.json) a le bon TYPE, et main() n'en écrit aucune sans que son type soit déclaré ici.

    Panne du 21/11/2026 : la PR M a publié `"sources_silence": false` dès le 18/11, puis `true`. Le contrôle de données d'alors lisait `d.get(cle) or []` : `false` passait pour
    une liste vide, et personne ne l'a vu pendant trois jours, jusqu'au planter du passage suivant. Le robot relit ce qu'il a publié (le suivi des sources, le mémoire des alertes,
    les jalons envoyés) : un type faux dans le fichier est une panne différée. Ce contrôle l'attrape dès la première CI qui lit le fichier.

    `bool` est un `int` en Python : `true` passerait pour un nombre. Les types numériques excluent donc explicitement les booléens.
    """
    print("\n[types publiés] chaque clé de feed.json et feed-recent.json a le bon type")
    import ast
    nombre = (int, float)
    SCHEMA = {
        "generated_at": (str,), "attente_recap": (dict,), "jalons_envoyes": (list,), "rockstarmag_envoyes": (list,),
        "bilan_envoye_le": (str, type(None)), "couverture_depuis": (str, type(None)), "duration_seconds": nombre, "decode_failures": (int,), "decode_causes": (dict,), "decode_paused": (int,),
        "total_articles": (int,), "new_this_run": (int,), "hot_count": (int,), "hot_threshold": (int,), "sources_count": (int,),
        "sources": (list,), "sources_health": (list,), "sources_silence": (dict,), "decodage_etat": (dict,), "sources_entries_history": (dict,),
        "sources_declining": (dict,), "feed_http_state": (dict,), "sources_incidents": (list,), "sources_incidents_compte": (dict,), "items": (list,),
    }
    # Les seules clés en plus du fichier allégé : l'indication « partiel » et l'adresse du fichier complet.
    SUPPLEMENT_ALLEGE = {"partial": (bool,), "full_url": (str,)}

    def type_ok(valeur, attendus):
        if isinstance(valeur, bool):
            return bool in attendus
        return isinstance(valeur, attendus)

    # (1) Ce que main() écrit : exactement les clés du schéma. Une clé ajoutée sans type déclaré, ou retirée, fait échouer ce contrôle.
    src = open("fetch_feeds.py", encoding="utf-8").read()
    principal = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "main")
    cles_ecrites = set()
    for n in ast.walk(principal):
        if isinstance(n, ast.Assign) and any(isinstance(c, ast.Name) and c.id == "output" for c in n.targets) and isinstance(n.value, ast.Dict):
            cles_ecrites |= {k.value for k in n.value.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
    check(cles_ecrites == set(SCHEMA),
          "main() écrit exactement les clés dont le type est déclaré (en trop : %s ; déclarées en trop : %s)"
          % (sorted(cles_ecrites - set(SCHEMA)) or "aucune", sorted(set(SCHEMA) - cles_ecrites) or "aucune"))

    # (2) Ce qui est publié.
    for nom, supplement in (("feed.json", {}), ("feed-recent.json", SUPPLEMENT_ALLEGE)):
        d = json.load(open("docs/" + nom, encoding="utf-8"))
        attendu = {**SCHEMA, **supplement}
        mauvais = {k: type(d[k]).__name__ for k in d if k in attendu and not type_ok(d[k], attendu[k])}
        inconnues = sorted(k for k in d if k not in attendu)
        # Clés neuves que le robot n'a pas encore écrites au moment de la PR qui les ajoute
        # (les fichiers publiés ne s'éditent pas à la main). À vider dès qu'il a tourné.
        PAS_ENCORE_PUBLIEES = {"decode_paused"}
        manquantes = sorted(k for k in attendu if k not in d and k not in PAS_ENCORE_PUBLIEES)
        check(not mauvais, "%s : chaque clé a le bon type%s" % (nom, "" if not mauvais else " — faux : %s" % mauvais))
        check(not inconnues and not manquantes,
              "%s : aucune clé inconnue ni manquante%s" % (nom, "" if not (inconnues or manquantes) else " — inconnues %s, manquantes %s" % (inconnues, manquantes)))
    # Le contrôle sait dire non : un booléen n'est pas un nombre, `false` n'est pas un dictionnaire.
    check(not type_ok(True, nombre) and not type_ok(False, (dict,)) and type_ok({}, (dict,)) and type_ok(None, (str, type(None))) and type_ok(1.5, nombre),
          "le contrôle distingue un booléen d'un nombre et d'un dictionnaire (true, false rejetés ; {} accepté)")



def test_aucune_ressource_tierce_ni_police_distante():
    """Rien n'est chargé depuis un autre site à l'ouverture de l'app (règle « rien qui piste », 21/11/2026).

    Jusqu'au 21/11/2026, la page importait JetBrains Mono et Inter depuis fonts.googleapis.com : chaque visite donnait
    l'adresse IP d'Antoni à Google, et hors ligne les polices manquaient. Elles sont désormais servies par le site
    (docs/fonts/), précachées par le service worker, et la police du compteur est préchargée.
    """
    print("\n[tiers] aucune ressource chargée d'un autre site, polices servies par le site")
    import glob as _glob
    page = open("docs/index.html", encoding="utf-8").read()
    sw = open("docs/sw.js", encoding="utf-8").read()
    for chemin in sorted(_glob.glob("docs/*.html")):
        src = open(chemin, encoding="utf-8").read()
        distants = re.findall(r"@import\s+url\(\s*['\"]?https?:", src) \
            + re.findall(r"<script[^>]+src\s*=\s*['\"]https?:", src, re.I) \
            + re.findall(r"<link[^>]+href\s*=\s*['\"]https?:[^>]*>", src, re.I) \
            + re.findall(r"url\(\s*['\"]?https?://[^)]*\)\s*format", src)
        # Un <link> distant n'est fautif que s'il CHARGE quelque chose (feuille, police, préchargement), pas un lien canonique.
        distants = [d for d in distants if not d.lower().startswith("<link") or re.search(r"rel\s*=\s*['\"](stylesheet|preload|preconnect|modulepreload)", d, re.I)]
        check(not distants, "%s ne charge rien depuis un autre site (%s)" % (chemin, distants[:2]))
    familles = dict(re.findall(r"@font-face\s*\{[^}]*font-family:\s*'([^']+)'[^}]*src:\s*url\(['\"]?(fonts/[^'\")]+)", page))
    for famille in ("Inter", "JetBrains Mono"):
        fichier = familles.get(famille)
        check(bool(fichier) and os.path.isfile(os.path.join("docs", fichier or "")),
              "la police %s est déclarée par @font-face et son fichier existe dans docs/ (%s)" % (famille, fichier))
        check(bool(fichier) and fichier in sw, "le service worker précache la police %s (%s)" % (famille, fichier))
    check(os.path.isfile("docs/fonts/OFL.txt"), "la licence OFL des polices accompagne les fichiers (docs/fonts/OFL.txt)")
    check(re.search(r"<link[^>]+rel=\"preload\"[^>]+href=\"" + re.escape(familles.get("JetBrains Mono", "?")) + r"\"[^>]+crossorigin", page) is not None,
          "la police du compteur est préchargée, avec crossorigin (sans lui le préchargement est jeté et refait)")

def test_version_remplie_a_la_publication():
    """La version affichée dans À propos vient de docs/version.json, rempli par Jekyll quand GitHub Pages publie docs/ (21/12/2026).

    Sans en-tête vide (---), Jekyll recopie le fichier tel quel ; avec un .nojekyll, il ne passe plus du tout : dans les
    deux cas la page dirait « version inconnue » pour toujours, sans que rien d'autre ne casse."""
    print("\n[version] docs/version.json est rempli par Jekyll à la publication")
    texte = Path("docs/version.json").read_text(encoding="utf-8") if Path("docs/version.json").exists() else ""
    check(texte.startswith("---\n---\n") and "site.github.build_revision" in texte and "site.time" in texte,
          "version.json a l'en-tête vide et les deux valeurs que Jekyll remplit")
    check(not Path("docs/.nojekyll").exists(), "pas de .nojekyll : la publication passe bien par Jekyll")
    check("/commits?path=" not in Path("docs/index.html").read_text(encoding="utf-8"),
          "la page ne demande plus sa version à l'API de GitHub")


def test_readme_annonce_le_bon_nombre():
    print("\n[doc] le README annonce le vrai nombre de vérifications")
    import re
    # DOIT rester la dernière fonction de la liste : elle lit le compteur
    # global, donc tout le reste doit avoir déjà tourné.
    #
    # Ce nombre est resté bloqué à 728 pendant que la suite en atteignait 892,
    # sans que rien ne le signale : le test des constantes ne surveille que ce
    # qui est écrit entre dos d'âne, pas les chiffres en toute lettre. Un
    # nombre faux dans un README est pire que pas de nombre du tout — il a
    # l'air vérifié.
    readme = open("README.md", encoding="utf-8").read()
    m = re.search(r"\*\*(\d+)\s+vérifications\*\*", readme)
    check(m is not None, "le README annonce un nombre de vérifications")
    if not m:
        return
    annonce = int(m.group(1))
    # +1 : la vérification ci-dessous. Celle de l'existence du nombre, juste
    # au-dessus, a DÉJÀ incrémenté le compteur — la compter une seconde fois
    # donnait un total de trop.
    reel = CHECKS + 1
    check(annonce == reel,
          "le README annonce %d vérifications, la suite en compte %d%s"
          % (annonce, reel,
             "" if annonce == reel else "  →  corrige le README avec %d" % reel))


for fn in (test_parse_date_key, test_sort_and_cap, test_normalize_stored_dates,
           test_merge_no_loss, test_merge_keeps_our_version, test_merge_normalizes_and_caps,
           test_merge_refuses_empty_local, test_feed_store_io,
           test_canonical_link, test_canonicalize_stored_links,
           test_mesure_retard_officiel,
           test_mesure_actu_majeure,
           test_jalons_du_compte_a_rebours,
           test_couleur_du_compteur,
           test_le_vi_sur_chaque_message_discord,
           test_apercu_de_lien_et_couverture,
           test_alerte_report_officielle,
           test_message_a_sections,
           test_detail_des_officiels,
           test_section_rockstarmag,
           test_envoi_discord_de_test,
           test_le_push_est_retire,
           test_le_push_est_retire_de_lapp,
           test_tableau_du_jour,
           test_bilan_du_soir,
           test_real_history,
           test_fetch_parallele_identique, test_chaine_youtube_rockstar,
           test_officiel_strict_et_langues_rockstar,
           test_onglets_par_domaine, test_couverture_par_lien,
           test_chaine_youtube_rockstarmag,
           test_doublons_de_titre,
           test_garde_fou_archives,
           test_dedup_meme_passage,
           test_libelle_actu_majeure, test_promotion_entre_passages,
           test_suivi_sources_muettes,
           test_les_flux_directs_journal_du_geek_sont_rebranches,
           test_retirer_une_source_ne_laisse_pas_ses_articles,
           test_identifiants_de_sources_uniques,
           test_chaines_par_hote,
           test_plafond_par_domaine, test_source_qui_plante,
           test_predecode_google_news,
           test_miniature_youtube, test_media_content_non_declare_reste_accepte,
           test_reparation_vignettes_stockees,
           test_sonde_decouvre_les_flux_declares,
           test_titres_numerotes_pas_fusionnes, test_similarite_ignore_le_nom_du_jeu,
           test_suffixe_du_media_appris, test_fusion_retroactive_des_ressemblances,
           test_index_compte_les_sources_supplementaires,
           test_miniatures_seulement_sur_les_nouveaux,
           test_recuperation_des_miniatures, test_description_video_youtube,
           test_fenetre_en_heures, test_source_renommee,
           test_titre_trop_court_n_attire_personne,
           test_audit_signale_la_croissance,
           test_filtre_par_mots_cles, test_jours_depuis,
           test_depots_pour_les_notifications,
           test_reparation_attributions_croisees, test_videos_archivees,
           test_archives_ecartees_avant_le_decodage,
           test_couverture_rockstar, test_archives_ne_notifient_pas,
           test_reprise_apres_echec_passager, test_reprise_choix_des_cas,
           test_validateurs_lies_a_leur_url,
           test_timeout_reseau, test_source_cassee_vs_muette,
           test_compteur_echecs_decodage,
           test_reparation_retroactive_du_decodage,
           test_cache_de_decodage_hors_du_fil,
           test_journal_des_incidents,
           test_le_journal_ne_liste_que_les_incidents_notables,
           test_les_incidents_passes_sont_dans_le_fil,
           test_plafond_des_mots_rares,
           test_fusions_du_corpus_fige,
           test_plafond_des_annonces_officielles,
           test_suffixe_domaine_coupe_sans_apprentissage,
           test_pages_de_cotation_ecartees,
           test_historique_entrees, test_diagnostic_redirection,
           test_plafond_epargne_rockstar, test_prefiltre_de_ressemblance,
           test_ergonomie_tactile,
           test_structure_et_annonces,
           test_derniers_reports_tactiles_et_courbes,
           test_echelle_m3_verrouillee,
           test_panneaux_sont_de_vrais_dialogues,
           test_recap_du_matin_couvre_la_nuit,
           test_langue_et_couverture_publiees,
           test_rotation_reddit,
           test_la_fenetre_ne_bouge_pas_dans_la_journee,
           test_memoire_des_elagues,
           test_les_constantes_citees_sont_les_bonnes,
           test_readme_dit_la_vraie_fenetre,
           test_discord_ne_fait_jamais_echouer_le_passage,
           test_recap_discord_detaille,
           test_alerte_officielle_rockstar,
           test_pause_nocturne,
           test_filtres_persistants,
           test_un_passage_complet_du_robot,
           test_un_seul_juge_de_lactu_majeure,
           test_icones_material,
           test_barre_du_bas_et_entete,
           test_contraste_des_deux_themes,
           test_le_decodeur_google_news_est_vraiment_la,
           test_les_echecs_de_decodage_disent_pourquoi,
           test_un_429_est_retente_une_fois_et_le_debit_est_reduit,
           test_des_429_en_serie_arretent_le_decodage_du_passage,
           test_un_seul_passage_coupe_n_alerte_pas,
           test_readme_ne_cite_que_des_constantes_reelles,
           test_panne_serveur_nest_pas_une_source_cassee,
           test_les_workflows_epinglent_leurs_dependances,
           test_aucun_mot_cle_nen_contient_un_autre,
           test_variantes_du_nom_dans_les_requetes_google_news,
           test_panneau_parametres_intact,
           test_panneau_parametres_applique_vraiment,
           test_plafond_daffichage_a_de_vraies_bornes,
           test_cibles_tactiles_du_panneau,
           test_panneau_parametres_accessible,
           test_panneau_parametres_structure,
           test_filtre_officiel_du_mode_de_secours,
           test_ligne_etat_sans_double_compte,
           test_ligne_run_tient_sur_une_ligne,
           test_confirmation_des_actions_sans_retour,
           test_haut_de_page_une_seule_carte,
           test_validation_avant_ecriture,
           test_lecture_backend_ne_gonfle_pas_sur_une_coupure,
           test_elagage_declare_au_garde_fou,
           test_un_article_elague_nest_pas_annonce,
           test_plafond_suit_le_volume,
           test_la_profondeur_est_reellement_atteinte,
           test_plancher_refuse_ce_qui_serait_elague,
           test_lecteurs_de_liaison_mutualises,
           test_epoque_unix_nest_pas_une_date,
           test_le_message_ne_se_tait_pas_apres_la_sortie,
           test_les_sources_de_lapres_sortie,
           test_le_resume_est_nettoye_et_vide_sil_ne_dit_rien,
           test_lassistance_rockstar_est_une_source,
           test_agenda_est_valide,
           test_meta_description,
           test_le_bilan_des_decodages_dit_ce_que_l_elagage_retire,
           test_la_ligne_d_echec_dit_ce_que_le_serveur_a_repondu,
           test_le_cache_de_decodage_garde_les_vieux_liens_que_google_resert,
           test_la_publication_du_robot_reconnait_un_envoi_arrive,
           test_manifeste_identite_et_metadonnees,
           test_tailles_de_texte_en_rem,
           test_ecran_de_chargement_et_manifeste,
           test_les_requetes_patchs_serveurs_streamers,
           test_vecteurs_du_resume,
           test_duree_par_source,
           test_mesure_og_description,
           test_archive_mensuelle,
           test_un_lien_nest_range_que_dans_un_mois,
           test_laudit_surveille_larchive,
           test_menage_de_laudit,
           test_rafale_officielle_du_jour_j,
           test_ce_que_le_robot_publie_est_bien_commite,
           test_icones_de_lapp,
           test_alerte_panne_discord,
           test_le_suivi_des_sources_muettes_reste_un_dictionnaire,
           test_les_cles_publiees_ont_le_bon_type,
           test_aucune_ressource_tierce_ni_police_distante,
           test_aucune_couleur_en_dur_dans_la_page,
           test_les_messages_derreur_disent_quoi_faire,
           test_version_remplie_a_la_publication,
           test_readme_annonce_le_bon_nombre):
    fn()

print(f"\n{CHECKS - len(FAILURES)}/{CHECKS} vérifications passées")
if FAILURES:
    print("ÉCHECS :")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("Tout est vert.")
