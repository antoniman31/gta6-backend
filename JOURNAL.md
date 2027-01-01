# GTA6_WATCH — journal

Historique daté de tout ce qui a été décidé, mesuré, corrigé et raté depuis août 2026, dans l'ordre où ça s'est passé. **Pour l'état actuel du projet,
lire `README.md`** ; ce fichier sert à retrouver le *pourquoi* d'un choix. Chaque lot s'y ajoute en fin de fichier, sous un titre
`### Titre — jj/mm/aaaa`. Le contenu a été déplacé du README tel quel le 04/11/2026 : certaines sections décrivent un état dépassé (le journal ne se réécrit
pas), le README fait foi.

## Architecture

Trois briques, aucun serveur à gérer :

```
cron-job.org (toutes les heures)          ← horloge principale
        │  POST /dispatches
        ▼
GitHub Actions  ◄── cron GitHub "37 */3"  ← filet de secours, best-effort
        │
        ├─ 00h-05h (Paris) ? ─→ tourne et publie, mais ne notifie QUE
        │                       pour une annonce officielle Rockstar
        │                       (une demande manuelle notifie tout)
        │
        ▼
  fetch_feeds.py  ──►  docs/feed.json          ──►  GitHub Pages  ──►  docs/index.html (PWA)
        │          └─►  docs/feed-recent.json  ──►
        │                    ▲
        │                    │ merge_feed.py (fusion si push concurrent)
        ▼
  discord_notify.py + tableau_discord.py (APRÈS publication réussie)
        │
        ▼
  healthchecks.io (signal de vie ; l'absence de signal déclenche l'alerte)
```

Le robot Python tourne côté GitHub, écrit un fichier JSON statique, et
GitHub Pages le sert directement — aucune base de données, aucun serveur à
maintenir, hébergement gratuit et illimité pour ce volume.

## Le robot — `fetch_feeds.py`

Tourne toutes les heures, déclenché par un planificateur **externe**
(cron-job.org) — voir la section dédiée. Entre minuit et 5h il tourne et
publie mais ne notifie que pour une annonce officielle de Rockstar : voir
*Pause nocturne*. Le `cron` de GitHub
reste déclaré comme filet de secours, et le déclenchement manuel reste
possible via l'onglet Actions → "Mise à jour des flux GTA 6" → Run workflow,
ou depuis l'app — **une demande manuelle passe à toute heure**, pause
comprise.

**La cadence est passée de 30 min à 1 h le 02/09/2026**, pour réduire le
nombre de notifications. Une notification part par passage AYANT trouvé du
neuf, jamais par article : espacer les passages ne fait donc pas rater
d'articles, il les regroupe. Le filet GitHub est passé au même moment de
toutes les heures à toutes les 3 heures — best-effort, il tombait à des
moments quelconques ENTRE deux passages de cron-job.org, et chaque
intercalaire envoyait sa propre notification.

Pourquoi un planificateur externe : le déclencheur `schedule` de GitHub est
*best-effort*. Les runs partent avec 10 à 35 minutes de retard et sont
purement abandonnés en période de charge. Fin août 2026 la cadence réelle
était tombée à un run toutes les 3 à 9 heures ; décaler le cron à `7,37`
n'a rien changé — sur les 12 heures suivant ce changement, **zéro**
exécution planifiée n'est partie. C'est un contournement qui ne marche pas,
d'où le planificateur externe.

**Ce qu'il fait, dans l'ordre :**

1. **Charge l'historique existant** depuis `docs/feed.json` — le robot ne
   repart jamais de zéro, il ajoute au fil du temps.
2. **Récupère les 60 sources** (liste `FEEDS`) **en parallèle**, avec
   gestion d'erreur par source : si une source échoue, les 49 autres
   continuent normalement. Le détail du parallélisme est décrit plus bas
   (« Récupération en parallèle ») ; en séquentiel cette étape prenait
   3 min 04, elle prend maintenant ~35 s.
   La requête est **conditionnelle** : le robot renvoie l'`ETag` et le
   `Last-Modified` reçus au passage précédent, et le serveur répond `304`
   (quelques octets, sans corps) si rien n'a changé. Sans ça il
   retéléchargerait 50 flux entiers 24 fois par jour ; la documentation de
   feedparser prévient qu'un client qui ignore ces en-têtes peut se faire
   bannir par l'éditeur. Les validateurs sont conservés dans
   `feed_http_state` de `feed.json`, faute d'autre stockage persistant.

   **Délai maximal : 20 s par opération réseau** (`FETCH_TIMEOUT`, posé par
   `socket.setdefaulttimeout`). `feedparser.parse()` n'accepte aucun
   paramètre de timeout — il passe par urllib, qui suit le défaut des
   sockets, et ce défaut est `None`, c'est-à-dire une attente infinie. Une
   source qui accepte la connexion puis ne répond jamais bloquait son fil
   sans fin : les autres sources continuaient, mais le passage ne se
   terminait pas et rien n'était publié, jusqu'à ce que le
   `timeout-minutes` du workflow tue le job vingt minutes plus tard. Un
   seul site qui traîne coûtait le run entier.

   Le timeout se manifeste comme une **exception levée**, pas comme un
   `bozo` : `collect_feed_items` l'attrape, trace « échec réseau » et
   abandonne la source proprement.
3. **La chaîne YouTube de Rockstar est la source primaire.** Un trailer sort
   là ; la presse en parle dix à trente minutes plus tard. Sans elle, le
   robot apprend l'événement par ceux qui le commentent. Deux réglages
   propres à cette source, sans lesquels elle serait inutile :
   - `official_domains` — ses liens pointent vers `youtube.com`, pas vers
     `rockstargames.com`. Avec la liste par défaut, la vérification de
     domaine (voir ci-dessous) lui retirerait son statut officiel **à
     chaque passage**, et les vidéos n'apparaîtraient jamais dans l'onglet
     Rockstar de l'app — qui filtre précisément sur ce statut.
   - `official_keywords_extra` — « trailer » s'ajoute aux mots-clés GTA 6.
     Une vidéo intitulée simplement « Trailer 3 » n'en contient aucun et
     serait rejetée : précisément le jour qui compte. Contrepartie assumée,
     quelques bandes-annonces GTA Online passeront aussi. Le filtre reste
     actif malgré tout (contrairement à RockstarMag) : la chaîne publie
     régulièrement du Red Dead et du GTA Online.

   La **chaîne YouTube de RockstarMag** (`rockstarmag-youtube`) suit le même
   principe pour l'autre onglet. Son lien pointe vers youtube.com, donc le
   classement par domaine ne peut pas la reconnaître : c'est le chemin « la
   source le déclare » de `statut_rockstarmag()` qui la range. Elle n'a
   **pas** `no_filter_at_all`, contrairement au flux d'articles du même
   média — la chaîne couvre toute la production Rockstar, et tout accepter y
   noierait GTA 6. Le filtre porte sur le titre **et** la description, que
   le flux Atom de YouTube fournit tous les deux : une vidéo au titre
   elliptique passe donc si sa description parle du sujet.
4. **Ne lit que les 30 premières entrées de chaque flux**
   (`parsed.entries[:30]` dans `fetch_feeds.py`). Les flux ne sont pas de
   la même profondeur : RockstarMag en publie 10, Eurogamer et Rock Paper
   Shotgun 100. Au-delà de 30, ce sont des articles déjà vus aux passages
   précédents — à un passage par heure, jour et nuit, aucun site suivi ne
   publie 30 articles dans l'intervalle (le fil entier tourne autour de 105
   articles par jour, toutes sources confondues).

   **Ce plafond se lit dans les chiffres** et il faut y penser avant de
   comparer un flux à ce qu'il rapporte. Mesuré le 29/08/2026, entrées
   retenues par le filtre GTA 6 sur le flux entier contre les 30 premières
   seulement : GamesRadar+ 13 sur 50 → **6**, Rock Paper Shotgun 16 sur
   100 → **7**, Eurogamer 24 sur 100 → **18**. Les flux courts ne sont pas
   concernés (RockstarMag 10/10, GameSpot 20 sur 30, IGN 6 sur 20).
5. **Filtre par mots-clés** — les sources officielles (Rockstar, Take-Two)
   exigent un mot-clé GTA 6 dans le titre. Les sources "spécialistes"
   (`specialist_source: True` — RockstarMag, RockstarINTEL, GTA6 Times,
   GTA6 x Netflix) appliquent le même filtre que les sources normales :
   ce ne sont pas des flux sans filtre, juste des sites plus ciblés sur la
   série GTA en général (donc encore susceptibles de publier du contenu
   GTA Online/FiveM/RP qu'il faut écarter).
6. **Écarte les archives** — un article jamais vu dont la date dépasse
   `MAX_ARTICLE_AGE_DAYS` (45 jours) n'est pas importé. Un article de
   plusieurs mois découvert aujourd'hui n'est pas une nouvelle, et le robot
   l'annoncerait pourtant comme « nouvel article » sur Discord et sur le
   téléphone. Le cas s'est produit le 29/08/2026 en changeant le flux
   VG247 : une recherche Google News restreinte à un domaine classe par
   **pertinence, pas par date**, et a remonté 8 articles de 2022 à 2024,
   tous annoncés comme neufs. Sans ce garde-fou, ajouter une source revient
   à déverser ses archives.
   Ne s'applique qu'aux dates réellement lisibles : un flux sans date
   exploitable continue de passer, sinon on rejetterait tout son contenu en
   le prenant pour du 1ᵉʳ janvier 1970. Les archives écartées sont comptées
   dans le journal du passage — c'est le signe qu'une source est mal réglée.
7. **Décode les liens Google News** — ces flux renvoient normalement des
   liens de redirection chiffrés (`news.google.com/rss/articles/...`),
   inutilisables pour aller chercher une vraie miniature. Le module
   `googlenewsdecoder` résout le vrai lien de l'article.
8. **Récupère les miniatures manquantes** en parallèle (`IMAGE_WORKERS`,
   8 requêtes simultanées via `ThreadPoolExecutor`) — d'abord depuis le flux RSS
   lui-même si présente, sinon en allant chercher la balise `og:image` ou
   `twitter:image` sur la vraie page de l'article.
9. **Compte les sources et déduplique** — quand plusieurs rédactions
   couvrent la même actualité, les doublons ne sont plus jetés
   purement : la source supplémentaire est enregistrée dans
   `extraSources`. C'est la meilleure information disponible pour repérer
   une actualité majeure — un article isolé est en général une reprise ou
   de la supputation, quatre rédactions dans la foulée signalent un
   trailer, une date ou une annonce. L'app affiche un badge « 🔥 N
   SOURCES » au-delà de `hot_threshold` (4 par défaut).
   Les liens sont d'abord nettoyés de leurs paramètres de
   pistage (`utm_*`, `fbclid`, `gclid`…) et de leur ancre, qui ne changent
   jamais la page servie mais faisaient compter deux fois le même article
   partagé par deux canaux. Puis dédup par lien exact (lookup instantané
   via un `set`), puis par similarité de titre (`SequenceMatcher`, seuil
   75%) sur une **fenêtre** des articles les plus récents — comparer un
   nouvel article à un autre vieux de plusieurs mois n'a jamais de sens en
   pratique, et ça évite que le temps de calcul augmente indéfiniment avec
   l'historique.

   **Composition de la fenêtre** : les articles publiés dans les
   dernières **72 heures** (`FENETRE_HEURES`), **plus ceux ajoutés pendant
   le passage en cours**.

   Elle se comptait en ARTICLES jusqu'au 30/08/2026, et se refermait alors
   exactement quand il aurait fallu qu'elle s'ouvre : 200 articles valaient
   50 h en régime normal, mais 16 h le 27/08 — jour à 293 articles. Le robot
   voyait donc le moins loin les jours où il se passait quelque chose. Un
   plancher de 200 articles garantit qu'on ne compare jamais à moins
   qu'avant, un plafond de **5000** (`FENETRE_MAX`) borne le coût.

   Le second point — les articles du passage en cours — manquait jusqu'au
   29/08/2026 : ils étaient ajoutés à la *fin* de la liste, donc hors des
   200 premiers, et deux rédactions publiant le même sujet dans le même
   passage n'étaient jamais rapprochées. Mesuré
   avant correctif sur le vrai `feed.json` : 13 doublons manifestes dans
   les 400 articles les plus récents (dont des titres strictement
   identiques entre IGN et IGN France), et un compteur de sources plafonné
   à 3 — donc un badge 🔥 alors réglé sur 4 qui n'a jamais pu s'afficher une
   seule fois en 1 211 articles ; c'est ce constat qui a fait descendre le
   seuil à 3 (voir plus bas).

   **Le plafond était à 1500 jusqu'au 02/09/2026.** Il tenait large en
   régime courant — au plus gros jour observé (296 articles le 27/08), les
   72 h ne contenaient que 709 articles, 47 % du plafond — mais il mord
   précisément le jour où la fenêtre sert le plus : à 1500, une journée de
   sortie à 1000 articles ramènerait les 72 h demandées à 36 h effectives.
   5000 couvre 72 h jusqu'à 1600 articles par jour, cinq fois le pic connu.

   **Ce que cette marge a coûté : rien.** `peut_atteindre_le_seuil()`
   écarte une paire AVANT de construire le `SequenceMatcher` — c'est lui la
   partie chère — en calculant deux bornes SUPÉRIEURES du score : les
   longueurs (un titre de 20 caractères et un de 90 plafonnent à 0,36) et
   les caractères en commun. Ce sont exactement les bornes que difflib
   expose sous `real_quick_ratio()` et `quick_ratio()`, mais les appeler
   supposerait d'avoir déjà construit l'objet, donc d'avoir déjà payé.

   Une borne supérieure ne peut répondre que « le seuil est hors
   d'atteinte », jamais « c'est un doublon » : aucun vrai doublon ne peut
   lui échapper. Vérifié en force brute sur 175 980 paires de titres réels
   (0 décision différente), puis par un rejeu de tout l'historique — 1 632
   articles, 27 rapprochements de part et d'autre, 0 écart — qui donne au
   passage la mesure de bout en bout : **270,1 s avant, 52,6 s après**.

   Deux fausses pistes écartées en chemin, mesure à l'appui. Précalculer
   `titre_comparable()` pour toute la fenêtre ne gagne que 10 % : ce n'est
   pas le nettoyage des titres qui coûte, c'est l'alignement. Et réutiliser
   l'index interne de difflib en inversant les deux séquences aurait changé
   les résultats — `ratio()` n'est pas symétrique, 28 052 paires sur 33 670
   donnent un score différent selon l'ordre.
10. **Plafonne l'historique à une PROFONDEUR** de 30 jours
   (`MAX_HISTORY_DAYS`), bornée entre 1 500 et 12 000 articles — au-delà, les
   plus anciens sont retirés. Ce n'est donc pas un historique complet et
   permanent, mais un historique glissant.

   **Une profondeur et non un nombre, depuis le 22/09/2026.** 1 500 valait
   dix-sept jours à 74 articles/jour — le régime ordinaire — mais seulement
   **six** à 249/jour, celui d'une journée d'annonce. Le jour de la sortie du
   jeu, un nombre fixe n'aurait plus tenu qu'un jour ou deux. Ce que le
   fichier sert, c'est la **recherche** : ce qui compte est de remonter
   toujours aussi loin, pas de garder toujours autant d'articles.

   Les deux bornes ne sont pas décoratives. Sans plancher, une semaine creuse
   réduirait l'historique à peau de chagrin ; sans plafond dur, quinze jours à
   1 000 articles/jour feraient 15 000 articles et une douzaine de Mo — le
   problème qu'on venait justement de régler. Le plafond de 4 000 (~3,4 Mo)
   est un arbitrage sur la recherche : une dizaine de secondes de
   téléchargement sur un téléphone, la première fois qu'on cherche.

   | régime | visé | retenu | profondeur |
   |---|---|---|---|
   | 74/jour (ordinaire) | 1 110 | **1 500** (plancher) | ~20 j |
   | 249/jour (journée chargée) | 3 735 | **3 735** | 15 j |
   | 1 000/jour (sortie) | 15 000 | **4 000** (plafond) | ~3 j |

   Les articles protégés ne comptent pas dans la fenêtre : les inclure la
   ferait rétrécir à mesure qu'ils s'accumulent. Une date illisible non plus —
   elle est par construction plus vieille que tout, et la laisser peser
   réduirait la profondeur à cause d'un seul article mal daté.

   **Sauf trois familles, qui ne se retirent jamais** — les publications de
   Rockstar (depuis le 02/09/2026), celles de RockstarMag et les actualités
   majeures (depuis le 18/09/2026). Même raison pour les trois : on ne les
   retrouve pas ailleurs. La reprise d'un site d'actu existe sur dix sites,
   le billet officiel non ; RockstarMag est suivi pour lui-même ; et trois
   rédactions sur un même sujet, c'est un évènement. Les officiels sont
   aussi les plus anciens du fil — l'annonce, le premier trailer — donc
   exactement ceux qu'une troncature par la fin emporte en premier.

   Elles pèsent **128 articles sur 3 202** au 18/09/2026, soit 4 % : la
   protection ne coûte presque rien en place.

   Le plafond reste un vrai plafond : ce qui est épargné à un protégé est
   pris sur un article ordinaire plus ancien. Un seul cas le dépasse — pas
   assez d'articles ordinaires à retirer — et la liste reste alors plus
   longue que 1 500 plutôt que de jeter ce qu'on a promis de garder ; le cas
   est testé.

   **Échéance** (mesurée le 04/09/2026) : au rythme des deux dernières
   semaines — **116 articles/jour**, en hausse continue à l'approche de la
   sortie — le plafond tombe dans **environ 5 mois**, et `feed.json` pèsera
   alors ~15 Mo. `audit_donnees.py` recalcule cette projection à chaque
   passage de CI, pour qu'on la voie venir au lieu de la découvrir. Voir les
   Limites pour la conséquence sur le poids du fichier.

   Le dépôt git, lui, n'est pas un souci : entre deux passages presque rien
   ne change dans le fichier, donc git compresse en conséquence — 186
   versions d'un fichier d'un Mo tenaient dans 2,4 Mo, mesuré après un
   `git gc`.
11. **Dépose les nouveaux articles** dans le fichier désigné par
   `$NEW_ITEMS_FILE` (hors du dépôt), à destination de
   `discord_notify.py`. Le robot n'envoie plus lui-même la notification :
   voir la section Notifications. Rien n'est déposé au tout premier
   lancement (l'historique est vide, donc "tout" serait considéré comme
   nouveau).
12. **Écrit aussi `docs/feed-recent.json`** — les 300 articles les plus
   récents (`RECENT_FEED_SIZE`). Mesuré le 04/09/2026 sur 1 895 articles :
   304 Ko bruts / 92 Ko compressés, contre 1 526 Ko / 410 Ko pour
   l'historique complet.
   C'est ce fichier que l'app charge à l'ouverture ; elle télécharge le
   complet à la demande, et automatiquement dès qu'une recherche est
   lancée pour ne jamais renvoyer de résultats tronqués sans le dire. Les
   deux fichiers sont toujours écrits ensemble, y compris après une
   fusion de conflit.
13. **Distingue une source vide d'une source cassée.** `feedparser` avale
   une page HTML sans protester : `bozo` reste faux et la liste d'entrées
   est vide — **exactement comme un flux valide mais sans article**. Seul le
   champ `version` les sépare (renseigné uniquement quand le document est un
   flux). Sans ce test, une page de blocage anti-robot et un site qui ne
   publie rien produisent la même ligne « 0 entrée » : arrivé le 30/08/2026
   sur IGN et Kotaku, sans qu'on puisse trancher depuis le journal. Le code
   HTTP est tracé pour la même raison — un 403 déguisé en page HTML se lit
   alors d'un coup d'œil.

   D'où un statut `cassee`, distinct de `muette` : une source muette peut
   revenir seule, une URL qui ne renvoie plus de flux demande d'aller voir.

   **Une panne serveur n'est donc PAS une source cassée** (depuis le
   04/09/2026). Un 5xx ou un 429 revient tout seul : `panne_de_serveur()`
   les range en `muette`, et le journal dit « serveur en panne (HTTP 503) —
   repassera seul » au lieu d'accuser l'URL. Seuls les codes qui désignent
   l'adresse — 404, 403, 410 — et les réponses qui ne sont pas un flux
   restent `cassee`.

   Ce que ça corrigeait : le 04/09/2026, Google News a répondu 503 sur ses
   vingt flux d'un coup. Les vingt ont été publiées « cassées », l'app a
   affiché huit lignes de noms en orange, et il n'y avait **rien à
   réparer** — le passage suivant est reparti normalement. Quatre épisodes
   de ce genre sur 400 passages du 25/08 au 04/09, tous résorbés seuls.

   Le comptage, lui, n'a pas bougé : les deux statuts comptent toujours
   comme « ne rapporte rien », et une panne serveur qui dure finit donc
   quand même par déclencher l'alerte au bout de `DEAD_SOURCE_HOURS`.
   **Les deux comptent comme « ne rapporte rien »** (`ne_rapporte_rien()`) —
   les séparer ferait repartir à zéro le compteur de passages muets le jour
   où une muette devient cassée, et enverrait une fausse alerte de
   rétablissement sur Discord.
14. **Dresse l'état de chaque source** (`sources_health` dans `feed.json`) —
   une source « muette » n'a renvoyé aucune entrée brute, signe net d'un
   flux cassé ; une source « tarie » répond mais n'a rien publié depuis
   plus de 30 jours, ce qui peut être parfaitement normal (Rockstar et
   Take-Two communiquent peu).
   **Et alerte sur Discord quand une source tombe** — voir la section
   dédiée plus bas. L'état seul ne dit que « muette maintenant » ; c'est le
   cumul (`sources_silence`) qui distingue une panne d'un hoquet.
15. **Écrit `docs/feed.json`** avec l'historique complet, les métadonnées
   (date de génération, nombre d'articles), et la liste des sources (pour
   que le tracker HTML puisse afficher leurs noms sans maintenir sa
   propre copie séparée — voir la limite ci-dessous sur cette
   synchronisation).

## Récupération en parallèle

Interroger 35 sources l'une après l'autre coûtait **3 min 04** par passage :
35 allers-retours réseau en file indienne, plus une seconde de pause entre
chaque source. C'était la quasi-totalité du temps d'exécution.

Les sources sont désormais réparties en **files d'attente par domaine**, et
ces files tournent en parallèle :

```
news.google    →  file 1 ─┐
(20 flux)         file 2 ─┤   jusqu'à FETCH_WORKERS (8)
                  file 3 ─┤   files en vol simultanément
youtube.com    →  file 4 ─┤
(2 flux)          file 5 ─┤
28 autres      →  1 file ─┘
domaines          chacun
```

- `PER_HOST_LIMIT` (3) — un même domaine n'est jamais interrogé par plus de
  3 files à la fois. La politesse due au serveur est tenue **par
  construction**, sans sémaphore et sans risque de famine.
- `HOST_PAUSE` (1 s) — la pause d'une seconde subsiste, mais uniquement
  entre deux requêtes d'une **même** file. Elle ne bloque plus les 34 autres
  sources.
- Le découpage est **déterministe** : à liste de sources identique, mêmes
  files.

**Ce qui n'a pas changé, et c'est le point important.** Seul le
*téléchargement* est parallélisé. La fusion dans l'historique
(`merge_results`) parcourt toujours `FEEDS` **dans l'ordre déclaré**, jamais
dans l'ordre d'arrivée des réponses. C'est cet ordre qui détermine quelle
source « possède » un article et dans quel ordre les sources supplémentaires
s'empilent derrière lui pour le badge « 🔥 N SOURCES ». Parcourir dans
l'ordre d'arrivée rendrait le fichier produit dépendant de la vitesse des
serveurs — donc différent d'un passage à l'autre. Un test dédié rejoue
l'ancienne boucle séquentielle et la nouvelle sur les mêmes données et
vérifie que le résultat est identique, ordre compris.

Le décodage Google News (`DECODE_WORKERS`, 4) et les miniatures
(`IMAGE_WORKERS`, 8) sont parallélisés selon le même principe.

**Résultat mesuré** (passage n°167, 29/08/2026), la liste comptant alors
35 sources :

| | Avant | Après |
|---|---|---|
| Récupération des 35 sources | 3 min 04 | **35 s** |
| Passage complet | 3 min 10 | **1 min 03** |

Depuis, la liste est passée à 50 sources. Mesuré sur le passage n°207 du
29/08/2026 : **1 min 25** de bout en bout, dont **72 s** de récupération et
de traitement. Le surcoût des 15 sources supplémentaires reste donc très
en deçà du parallélisme gagné.

## Le workflow — `.github/workflows/update-feeds.yml`

- **`concurrency: group: update-feeds, cancel-in-progress: false`** —
  empêche deux exécutions de tourner en même temps (ex: une automatique
  horaire qui démarre pendant qu'une relance manuelle tourne encore) ; la
  seconde attend en file d'attente au lieu de risquer un conflit de push.
- **`timeout-minutes: 20`** — le job dure normalement ~1 minute depuis la
  mise en parallèle ; la marge reste volontairement large si un site traîne
  anormalement, sans risquer qu'une exécution bloquée tourne indéfiniment.
- **`actions/checkout@v7` et `actions/setup-python@v7`** — passer de v4/v5
  à v5/v6 avait d'abord servi à faire taire l'avertissement de dépréciation
  de Node 20 ; les v7 sont arrivées ensuite par Dependabot. Leurs
  changements de rupture ont été lus avant d'accepter, et aucun ne
  s'applique ici : `checkout` v7 bloque la récupération des PR issues de
  forks, mais seulement sur les déclencheurs `pull_request_target` et
  `workflow_run`, dont aucun n'est utilisé ; `setup-python` v7 supprime
  l'option `pip-install`, que les deux workflows n'utilisent pas (ils ne
  passent que `python-version`).
- **`ref: main` au checkout** — un run planifié peut attendre 35 minutes
  en file avant de démarrer ; sans ça il repartirait du SHA figé au moment
  de son déclenchement, donc d'un dépôt périmé.
- **Publication fusionnante** — l'étape de publication retente jusqu'à 5
  fois, et sur rejet elle fusionne les deux versions **au niveau des
  données** via `merge_feed.py` (union des articles par lien) au lieu de
  tenter un `git pull --rebase`. C'est indispensable : `docs/feed.json`
  est entièrement régénéré à chaque run, donc un rebase conflicte
  systématiquement, s'arrête, et — le shell tournant sous `bash -e` —
  tuait tout le job dès la première tentative en emportant son travail
  (runs du 26/08 03:42 et du 28/08 07:17). Aucun article n'est perdu,
  quel que soit le run qui l'a trouvé.
- **Notification après publication** — l'étape Discord ne s'exécute
  qu'une fois le push réellement réussi.
- **Commit systématique** — même quand seul l'horodatage
  (`generated_at`) a changé sans nouvel article, un commit est fait à
  chaque exécution. C'est un choix assumé : Git compresse les diffs
  (delta), donc le coût réel en espace disque reste minime malgré les
  ~8760 commits/an que ça représente ; l'alternative (ignorer
  `generated_at` dans la comparaison pour éviter ces commits) casserait
  l'indicateur de fraîcheur du tracker, qui a justement besoin que ce
  champ avance à chaque passage pour distinguer "le robot tourne mais ne
  trouve rien de neuf" de "le robot est en panne".

## Les modules partagés

- **`feed_store.py`** — le socle : interprétation des dates, tri,
  plafonnement, lecture/écriture de `docs/feed.json`, plus deux règles que
  Discord et le push doivent appliquer à l'identique — `masquer_urls()`
  (ne jamais laisser un secret dans un journal) et `libelle_recap()` (le
  texte de la notification). Aucun accès réseau, aucune dépendance externe. Ces trois règles doivent rester identiques
  entre le robot et l'outil de fusion, sous peine de corrompre
  l'historique — d'où le module commun.
- **`merge_feed.py`** — fusionne deux versions de `docs/feed.json` au
  niveau des données. Appelé par le workflow uniquement en cas de rejet
  de push.
- **`discord_notify.py`** — l'envoi Discord, appelé après publication.
- **`audit_donnees.py`** — audit des **données publiées**, pas du code.
  Cherche les incohérences que `test_pipeline.py` ne peut pas voir parce
  qu'elles ne violent aucun invariant : une source supplémentaire dont le
  lien est celui d'un AUTRE article, un titre en double resté après
  déduplication, un article rattaché à une source disparue de `FEEDS`, une
  date dans le futur, un statut « officiel » hors domaine officiel, le
  fichier allégé désynchronisé du complet. Tourne en CI **sans `--strict`**
  : ces anomalies sont des symptômes, parfois légitimes, et bloquer les PR
  dessus rendrait l'outil insupportable. Il est là pour être lu.

  Il existe parce que chacune de ces vérifications avait déjà été écrite à
  la main un jour de panne, utilisée une fois, puis perdue.
- **`tableau_discord.py`** — le tableau du jour, un message Discord créé à 5 h
  puis modifié à chaque passage. (Les notifications push, `push_notify.py`, ont
  été retirées le 03/11/2026 : voir le journal.)

### Tests et contrôles

```
python test_pipeline.py        # dates, tri, plafond, fusion
python check_sources_sync.py   # backend Python vs mode de secours JS
```

Aucun des deux n'a besoin de réseau ni des dépendances du robot : le
contrôle de synchronisation ne lit que des constantes et neutralise les
imports manquants, pour tourner sur n'importe quelle machine.

**Mises à jour de dépendances.** `.github/dependabot.yml` fait ouvrir une
pull request par GitHub quand une version corrigée sort, côté Python
(`requirements.txt`) comme côté actions de workflow. Rien n'est appliqué
tout seul : la PR passe par la CI comme n'importe quelle autre. C'est le
contrepoids nécessaire à l'épinglage au numéro exact, qui garantit qu'aucun
passage du robot ne change de comportement sans qu'on le décide — mais fige
aussi les correctifs de sécurité. C'est aussi ce qui aurait signalé la
dépréciation de Node 20 sans attendre qu'un avertissement jaune soit
remarqué à l'œil.

Attention en relisant ces PR : **une CI verte ne prouve pas que le robot
tourne encore.** `test_pipeline.py` ne touche jamais au réseau, donc une
rupture dans `feedparser`, `requests` ou `beautifulsoup4` n'y apparaîtrait
pas. Sur le premier lot (29/08/2026), les usages réels ont donc été rejoués
à part avec les nouvelles versions installées — extraction `og:image` et
repli `twitter:image`, lecture d'un flux RSS, `media:content`, conversion
d'une date RFC 822, paramètres `etag`/`modified` — avant d'accepter. Un
passage réel du robot après fusion reste la vérification qui compte.

Les deux tournent en CI (`.github/workflows/checks.yml`) sur chaque pull
request et sur `main`. Les commits du robot ne les déclenchent pas — non pas
grâce au `paths-ignore`, mais parce que GitHub ne déclenche aucun workflow
sur un push signé par le `GITHUB_TOKEN` d'un workflow. Vérifié : 65 commits
du robot le 28/08, zéro exécution de contrôle. Le `paths-ignore` est une
ceinture en plus de ces bretelles, et il liste bien les **deux** fichiers que
le robot pousse (`docs/feed.json` et `docs/feed-recent.json`) : GitHub ne
saute un push que si TOUS les chemins modifiés y figurent, si bien que n'en
lister qu'un rendait le filtre inopérant. C'était le cas jusqu'au 16/09. Ce
paragraphe a lui-même décrit le trou pendant six jours après sa réparation —
un rappel que la documentation d'un défaut doit mourir avec lui.

`test_pipeline.py` n'a besoin ni de réseau ni de dépendance : la
récupération est injectable (paramètre `collecte` de `fetch_all_feeds`), ce
qui permet de tester tout le pipeline sans sortir de la machine. **plus de deux mille vérifications** (le nombre exact est dans le README) couvrant les dates (les trois formats présents dans
l'historique, et le refus de l'époque Unix), le tri, le plafonnement
adaptatif, le plancher de rétention et les familles qu'il épargne,
l'archive mensuelle et ses tranches, le fait que tout ce que le robot
écrit soit bien commité ET ignoré par la CI, la repasse rétroactive, le
nettoyage des liens, le cache de décodage, la validation du champ VAPID
`sub` contre le vrai validateur de `py_vapid`, le masquage des URL dans les
messages d'erreur, l'équivalence entre récupération séquentielle et
parallèle, le plafond de requêtes par domaine, la déduplication à
l'intérieur d'un même passage, la promotion d'un sujet entre deux passages,
le suivi des sources muettes, le suivi du décodage Google News et sa
réparation rétroactive (fil ET archive), le garde-fou contre les archives,
l'unicité des identifiants de source — et surtout la
fusion, c'est elle qui décide si des articles sont perdus quand deux
exécutions se chevauchent. Le dernier bloc rejoue ces règles sur le vrai
`docs/feed.json` du dépôt.

`check_sources_sync.py` compare `FEEDS` et les 35 mots-clés de
`fetch_feeds.py` à leurs copies `DEFAULT_FEEDS` / `keywords` de
`docs/index.html`, et échoue en nommant chaque écart. La duplication reste
(voir Limites), mais elle ne peut plus dériver en silence : fin août 2026,
trois sources étaient marquées « sans filtre » côté JS alors que le backend
leur appliquait le filtre normal, et personne ne l'avait vu.

## L'app — `docs/index.html`

Une PWA autonome (HTML/CSS/JS dans un seul fichier, volontairement — voir
plus bas) qui lit `docs/feed.json` en priorité, avec un mode de secours.

### Échelle de formes et de mouvement

Neuf rayons d'angle cohabitaient dans la feuille de style — 2, 3, 4, 5, 6, 8,
10, 19 et 20 px — et cinq durées d'animation : 150, 180, 200, 250 et 400 ms.
Aucune règle ne disait lequel prendre, donc deux boutons voisins ne
s'arrondissaient pas pareil et deux transitions équivalentes ne duraient pas
pareil.

Six jetons, indépendants du thème, partagés par les deux palettes :

```
--r-xs    4px     pastilles, favicon, surlignage, barres
--r-sm    8px     boutons, champs, onglets, vignettes
--r-md   12px     cartes, bandeaux, panneaux, feuille
--r-full 9999px   interrupteur, compteurs — les formes réellement en gélule

--t-court .15s    changement d'état sur place (survol, focus, bascule)
--t-moyen .25s    un élément entre, sort ou parcourt une distance

--courbe        cubic-bezier(0.2, 0, 0, 1)   changement d'état sur place
--courbe-entree cubic-bezier(0, 0, 0, 1)     un élément entre ou se déplace
```

**Les valeurs viennent des fichiers de jetons que Google génère lui-même**
(`md-sys-shape` et `md-sys-motion` v0.192), pas d'une paraphrase du site :
4/8/12/9999 sont exactement les crans *extra-small*, *small*, *medium* et
*full* de Material 3, et 150/250 ms ses durées *short3* et *medium1*.

**L'affectation, en revanche, diverge volontairement.** Google met ses boutons
et ses pastilles en gélule et ses boîtes de dialogue à 28 px. L'identité de
l'app est monospace et anguleuse ; des boutons entièrement arrondis la
casseraient. On emprunte l'échelle, pas le style — et c'est écrit dans le code
aussi, pour que personne n'y lise plus tard une conformité qui n'existe pas.

**Les courbes ont suivi le 08/09/2026.** Tout était en `ease`, la valeur par
défaut du navigateur, alors que le reste de l'échelle venait des jetons
Material 3 — une incohérence qui ne se voyait pas mais qui était bien là. Ce
sont maintenant `easing-standard` et `easing-standard-decelerate`, des mêmes
fichiers. La différence est subtile et réelle : un élément qui entre arrive
vite puis se pose, au lieu de freiner à mi-course comme le fait le `ease-out`
du navigateur.

Les pulsations décoratives infinies gardent leur rythme **et leur
`ease-in-out`** : ce n'est pas du retour d'interaction, et une respiration
doit être symétrique — les deux courbes ci-dessus ne le sont pas. Un test
vérifie qu'aucune *transition* ne reste sur une courbe par défaut, et que les
cinq *animations* infinies gardent la leur.

**Mouvement réduit.** Trois blocs `prefers-reduced-motion` coupaient déjà les
animations d'*entrée* (carte qui apparaît, retour de glissement, refermeture
du tiroir). Restaient les quatre pulsations **infinies** — compte à rebours
urgent, compte à rebours final, squelettes de chargement, point du run en
cours — c'est-à-dire précisément celles que le réglage vise : un clignotement
qui ne s'arrête jamais, sur une page qu'on garde ouverte. Elles sont
maintenant couvertes, et le mouvement s'arrête sans que le signal se perde :
le rouge, la graisse et les majuscules du palier final restent, et son halo
devient fixe au lieu de disparaître avec l'animation qui le portait.

Mesuré dans Chromium à 390 px sur les deux thèmes : 5 valeurs de rayon
distinctes à l'écran ramenées à 4, 3 durées ramenées à 2, rendu identique à
l'œil.

### Contraste : les deux thèmes tiennent WCAG AA

Toutes les couleurs sont des **jetons CSS** basculés par `data-theme` sur
`<html>`, et aucune couleur de texte n'est écrite en dur — un jeton se
corrige par thème, un `#ffffff` non.

Le piège, et il a coûté cher : **le texte posé SUR un aplat de couleur a une
contrainte opposée à celle du texte posé DEVANT.** Plus le bleu est clair,
mieux il se lit sur un fond noir, moins il peut porter du blanc. D'où
`--accent-contrast`, qui bascule avec le thème — presque noir sur le bleu
clair du sombre (8,74:1), blanc sur le bleu profond du clair (6,70:1).

Ce que ça corrigeait, mesuré le 04/09/2026 dans le navigateur, élément par
élément :

| | avant | après |
|---|---|---|
| « Actualiser », thème sombre | **2,14:1** | 8,74:1 |
| « Actualiser », thème clair | **3,00:1** | 6,70:1 |
| `--accent` (logo, compte à rebours, libellés de jour), clair | **2,79:1** | 6,23:1 |
| `--ok` (badge « backend »), clair | **3,07:1** | 5,76:1 |
| `--danger`, clair | **4,49:1** | 6,02:1 |
| pastille sur `--warn`, sombre | **1,17:1** | 15,4:1 |
| **pire rapport de l'app** | **2,14:1** | **4,95:1** |

Le thème sombre ne change qu'à un endroit visible : le bouton primaire passe
du texte blanc au texte presque noir, sur le même bleu.

### Ergonomie tactile

Mesuré le 04/09/2026 contre les standards mobiles (Material 3 : 48×48 dp,
Apple HIG : 44×44 pt, règle de séparation : 8 px entre deux cibles) :

| | avant | après |
|---|---|---|
| zone de clic de la coche ✓ | 78×**30** | 75×**44** |
| lien « + autre source » | 83×**17** | 83×~~43~~ **25** (voir plus bas : les 43 px étaient faux **et** nuisibles) |
| bouton « Tout charger » | 93×**19** | 97×**44** |
| écart entre les boutons d'une carte | **4 px** | **8 px** |
| champ de recherche | **13 px** | **16 px** |

**Deuxième passe, le 08/09/2026.** La première n'avait traité que l'intérieur
des cartes : toute la barre de commandes de l'application était restée sous le
seuil, y compris son action principale.

| | avant | après |
|---|---|---|
| « Charger N de plus » | **27 px** | **44 px** |
| les 4 boutons d'entête | **34×34** | **44×44** (en `::after`) |
| **« Actualiser »** | **34 px** | **44 px** |
| champ de recherche (hauteur) | **34 px** | **44 px** |
| bouton « Filtres » | **34 px** | **44 px** |
| onglets | **36 px** | **44 px** |
| bouton d'information | **39 px** | **44 px** |

Les boutons d'entête gardent 34 px à l'œil : les agrandir vraiment portait la
rangée à 194 px, soit 22 px de plus que la place disponible à côté du logo sur
un écran de 320 px. Ils gagnent leurs 44 px en `::after`, et leur écart passe
de 6 à 10 px — à 6 px les deux zones élargies se seraient chevauchées de 4 px
et un appui entre deux icônes serait parti sur la mauvaise.

Coût vertical à 390 px : la première carte descend de 523 à 551 px, soit
28 px, **sans changer le nombre de cartes visibles** au premier écran.

Cette passe a aussi mis au jour un débordement qui lui était antérieur : à
320 px, `.header-actions` porte `flex-shrink:0` et refusait de se comprimer,
si bien que le badge de mode se faisait trancher et que le dernier bouton
touchait le bord de la carte. L'entête passe en `flex-wrap` et son bloc de
droite en `margin-left:auto` : sous ~370 px il descend sur sa propre ligne, à
droite, au lieu d'être coupé.

**Troisième passe, le 08/09/2026 : les deux derniers reports sont levés.**
Ils avaient été écartés avec des raisons — l'une bonne mais incomplète,
l'autre carrément fausse.

**Les liens de titre d'article** (36 px sur deux lignes, ~18 sur une) étaient
laissés de côté au motif que c'est du texte en ligne, le cas explicitement
excepté par WCAG 2.5.5 et 2.5.8. L'exception vaut pour un lien *au milieu
d'une phrase*, dont on ne peut pas grossir la zone sans casser l'interligne
du texte autour. Le titre d'article est seul sur ses lignes : elle ne
s'applique pas vraiment. Le lien est devenu un bloc avec `min-height:44px`.

**La coche des cartes en mode dense** (38 px) était écartée parce que
l'élargir « ferait empiéter sa zone sur la carte voisine ». **C'était faux, et
personne ne l'avait mesuré.** Sous la coche il y a 42 px de libre jusqu'au
premier élément *cliquable* de la carte suivante, et 20 px au-dessus jusqu'au
lien de titre. Les 5 px qu'on croyait bloquants sont ceux de la date, qui
n'est pas une cible. Il reste 10 px de marge de chaque côté après
l'élargissement, et un contrôle automatique compare désormais **toutes les
paires** de zones cliquables du fil : 134 zones, aucun chevauchement, dans
les deux densités.

#### L'invariant qui a coûté une passe

En mode dense le titre est coupé à deux lignes. Rendre le lien bloc a cassé
cette coupure — le `-webkit-line-clamp` du titre ne s'applique plus à un
enfant bloc — et la hauteur imposée de 44 px valait alors **2,42 lignes** de
18,2 px : un bout de troisième ligne apparaissait tranché en son milieu, sur
13 titres sur 30.

La coupure a donc été déplacée sur le lien, et son interligne porté à 22 px
pour que **deux lignes fassent exactement les 44 px** de la zone de clic. Une
hauteur imposée et une coupure au nombre de lignes ne cohabitent que si l'une
tombe juste sur l'autre ; un test vérifie cette égalité plutôt que les deux
valeurs séparément.

Ce défaut n'a pas été trouvé par la mesure automatique, qui se contentait de
relire la propriété CSS `-webkit-line-clamp` — toujours à 2, donc toujours
« correcte ». Il a été trouvé **en regardant la capture d'écran**. Le contrôle
compare maintenant la hauteur du texte rendu à celle de sa boîte, ce qui est
le seul symptôme réel.

Coût mesuré à 390 px : la carte moyenne passe de 150 à 153 px en mode normal
et de 111 à 118 px en mode dense, **sans changer le nombre de cartes visibles
au premier écran**.

**Il ne reste plus aucune cible sous 44 px dans le fil**, dans les deux
densités.

Deux principes tiennent tout ça :

- **La zone de clic n'est pas la boîte visuelle.** La coche ✓ et le lien de
  source étendent leur surface réactive par un `::after` en `position:
  absolute` : le bouton garde sa taille à l'œil, la carte garde sa hauteur,
  seul le doigt y gagne. Grossir les boutons aurait cassé la densité
  assumée de l'app.
- **44 px et non 48.** C'est le minimum d'Apple HIG et de WCAG 2.5.5,
  atteignable ici sans voler les clics du voisin — vérifié qu'aucun élément
  interactif ne se trouve dans les bandes ainsi couvertes. Material 3 demande
  48 ; l'app ne le suit délibérément pas, sa densité étant un choix assumé
  jusqu'au mode dense en option.
- **16 px sur un champ de saisie, jamais moins.** En dessous, Safari sur iOS
  ZOOME la page tout seul quand le doigt entre dans le champ, et il faut
  dézoomer à la main après chaque recherche. Le rembourrage vertical
  compense pour que la rangée garde sa hauteur.

Rien ne descend plus sous **10 px** : le plus petit rôle typographique que
Material 3 définisse est 11sp, en dessous il n'y a plus de barème. Cinq
badges y étaient (« SPÉCIALISTE GTA 6 », « VIDÉO », « FR », « OFFICIEL »,
« NOUVEAU ») plus les messages d'erreur de source — c'est-à-dire exactement
le texte qu'il ne faut pas rendre difficile à lire.

*(Les dos d'âne sont réservés aux identifiants du code : le test qui compare
les constantes du README au code a pris « OFFICIEL » pour une constante
inventée, et il avait raison de le faire.)*

**Ce qui a été vérifié et trouvé conforme**, sans rien changer : le zoom
pincé reste autorisé (pas de `user-scalable=no`), la pagination est un
bouton explicite et non un défilement infini, les boutons désactivés le
sont temporairement pendant une action et jamais en permanence, la largeur
de colonne tient **43 caractères** en médiane (la plage visée sur mobile est
35-45), et le seuil de Doherty est tenu largement — 129 ms pour changer
d'onglet, 115 ms pour marquer lu, 48 ms pour une recherche, là où 400 ms
est la limite.

**Trois leçons de méthode**, chacune payée par un cas réel :

- **Mesurer contre les trois fonds**, pas seulement `--bg`. Les pastilles
  d'onglet tenaient 4,64:1 sur la page mais 4,47 sur `--bg-elevated` : seule
  une mesure élément par élément dans le navigateur l'a montré.
- **Le thème clair recopiait les couleurs du sombre.** Son `--accent` était
  exactement le bleu du thème sombre, à 2,79:1. Un thème clair n'est pas un
  thème sombre avec un fond blanc.
- **Un test verrouille les ratios** (`test_contraste_des_deux_themes`) : il
  lit les jetons des deux thèmes, calcule les contrastes contre les trois
  fonds, et refuse tout texte de couleur écrit en dur. Vérifié capable
  d'échouer avant d'être retenu.

**Fonctionnalités :** recherche, filtres par source/lu-non lu/nouveauté,
mode dense, pagination progressive (30 articles à la fois, pas 500 d'un
coup), regroupement par jour, badges cliquables (officiel, spécialiste, fuite, vidéo,
PC, précommande, prix, Lucia / Jason, Take-Two, rumeur, date de sortie,
FR), compte à rebours jusqu'au 19 novembre 2026 avec 4 paliers visuels
d'intensité croissante (normal → teinte orangée dès 30 jours → pulsation
orange dès 7 jours → mode urgence rouge/majuscules dernières 24h),
persistance locale (lu/non-lu, paramètres, thème) via `localStorage`.

**Le bloc de contrôle.** L'état du fil, les deux boutons d'action, le message
de déclenchement et la barre de progression forment une seule carte. Ils
étaient cinq blocs empilés, dont deux annonçaient le même nombre d'articles
(« 300 articles affichés » suivi de « 300 articles récents chargés »).

Les deux boutons sont en **flex et non en grille** : « Relancer le robot »
est masqué tant qu'aucun jeton n'est enregistré, et une grille à deux
colonnes aurait laissé une demi-colonne vide à côté d'« Actualiser ». Leurs
noms disent ce qui les sépare — l'un retélécharge le fichier déjà publié
(instantané), l'autre fait travailler le robot sur les 60 sources
(~1 min 25).

Onglets et boutons d'action partagent **une seule déclaration CSS** plutôt
que deux qui se ressemblent, ce qui garantit qu'ils ne divergeront pas à la
prochaine retouche. Le centrage y passe par flex et non par `text-align` :
`refreshTokenUI()` posait autrefois `display:inline-flex` en style inline
pour révéler le bouton, ce qui en faisait un conteneur flex — et
`text-align:center` n'a aucun effet sur un conteneur flex. Le texte était
décalé de 30 px vers la gauche et aucune règle CSS ne pouvait le rattraper,
un style inline l'emportant sur la feuille de style. Le JS rend maintenant
la main à la CSS.

La **précision du compte à rebours suit l'urgence** : jours et heures au
départ, les minutes à partir de 7 jours, les secondes dans les dernières
24 h. Des secondes qui défilent à 81 jours de la sortie attirent l'œil en
permanence sans rien apprendre.

Les actions d'un article (**marquer lu, copier, aperçu, traduire**) sont
une rangée d'icônes sous le titre. En colonne à droite, elles ramenaient le
titre à 164 px sur un écran de 390 px, soit huit lignes pour un titre long ;
il en fait 250 aujourd'hui. Chaque icône porte un `title` et un
`aria-label`.

**Gestes tactiles.** Balayer une carte vers la gauche ou la droite bascule
lu/non lu ; le seuil est de 64 px, en deçà la carte revient en place. Tirer
vers le bas en haut de page relance une actualisation. La direction du geste
est figée au premier mouvement franc (8 px) et ne change plus : sans ça, un
doigt qui dévie pendant un défilement déclencherait un balayage.

**Reprise de lecture.** L'app mémorise le *lien* de l'article regardé au
moment où on la quitte, jamais une position en pixels — au retour, de
nouveaux articles se sont insérés en haut du fil, donc le même nombre de
pixels ne désigne plus le même endroit. Un trait « lu jusqu'ici » se glisse
avant cet article, et une pastille propose d'y sauter tant qu'il est hors
écran (elle déplie la pagination si besoin).

**Mots-clés à exclure.** Symétrique de la liste des mots-clés qui font entrer
un article. Le masquage a lieu **à l'affichage** et non à la collecte :
`lastItems` garde tout, donc retirer un mot fait réapparaître les articles
aussitôt, sans relancer le robot. Tous les compteurs partent de
`articlesVisibles()`, jamais de `lastItems` — un badge qui compterait les
articles masqués annoncerait des non-lus introuvables.

**La détection de doublons passe d'abord par le titre exact.** Un
dictionnaire titre normalisé -> article, sans limite d'ancienneté, avant la
comparaison floue. Le motif : la fenêtre floue a un horizon, un
dictionnaire non. Quand elle se comptait en **articles** (200), un pic à
288 articles par jour la réduisait à douze heures, et onze paires de
doublons parfaits lui avaient échappé au 29/08 — le même article sous deux
URL (`ign.com` et `fr.ign.com`, `bbc.com` et `bbc.co.uk`). Elle se compte
en heures depuis le 30/08 (voir plus haut), mais l'argument tient toujours :
élargir une fenêtre ne fait que déplacer sa limite, là où un dictionnaire
n'en a aucune.

`fusionne_doublons_de_titre()` reprend l'historique déjà stocké, comme les
deux autres passes rétroactives. Elle s'en tient au **titre exact** : rejouer
le seuil de 0,75 sur tout l'historique fusionnerait des articles réellement
distincts — « Our GTA 6 Extended Look Predictions » et « How Our GTA 6
Extended Look Predictions Held Up » passent le seuil alors que l'un annonce
ce que l'autre conclut. Le doute profite à la séparation.

**« N sources » compte des rédactions, pas des flux.** `record_coverage()`
n'ajoute une source supplémentaire que si elle apporte un **lien différent**.
Le nom du flux ne suffit pas : quatre requêtes Google News distinctes
remontent souvent la même page, et les compter comme quatre sources gonflait
le badge « actu majeure » sans qu'aucune rédaction de plus n'ait rien publié.

Mesuré sur l'historique du 29/08 avant correctif : **136 des 168 articles
dits « croisés » n'étaient qu'un seul lien recompté**, et le premier badge 🔥
était un article du Newswire trouvé par quatre de nos propres requêtes. Après
correctif : 32 articles réellement croisés (2,5 %), maximum 3 sources, aucun
à 4 — 36 (2,8 %) au 29/08 après la bascule des flux rss.app, toujours 3 au
maximum.

**Le seuil est donc passé de 4 à 3** (`HOT_SOURCE_THRESHOLD`, le 29/08/2026).
À 4, il était devenu inatteignable : un badge qu'aucun article ne peut
déclencher n'est pas une garantie de rigueur, c'est une fonction morte. Le
seuil vaut ce que vaut le comptage, et le comptage est désormais juste.

`deduplique_couverture()` reprend l'historique déjà stocké, comme
`recheck_official_status()` : sans elle, les 136 articles gonflés avant le
correctif garderaient leur compte faux indéfiniment.

**Les onglets classent par éditeur, pas par source.** Un article est
« Rockstar » si son lien est sur `rockstargames.com` ou `take2games.com`,
« RockstarMag » s'il est sur `rockstarmag.fr` — quelle que soit la source qui
l'a trouvé. La déclaration de la source reste honorée en complément, ce qui
couvre la chaîne YouTube de Rockstar : ses liens pointent légitimement vers
youtube.com, domaine impossible à mettre dans la liste globale sans rendre
officielle n'importe quelle vidéo.

Avant, le drapeau était recopié depuis le flux : un article du Newswire ou de
Rockstar Mag remonté par Google News atterrissait dans « Non Rockstar ». Comme
la déduplication garde le premier trouvé, **le même article changeait d'onglet
selon le flux qui gagnait la course**. Cinq articles étaient concernés dans
l'historique.

La repasse rétroactive `recheck_official_status()` corrige désormais **dans
les deux sens**. Ne rétrograder que les faux officiels laissait le défaut
inverse à l'abandon : l'historique n'est jamais rejoué dans le pipeline de
collecte, donc rien ne serait jamais venu chercher les articles mal classés.

**Le badge du bouton « Filtres ».** Il dit qu'un filtre est appliqué sans
avoir à ouvrir le panneau. La langue s'y affiche par son **drapeau** plutôt
que comptée — un « 1 » dit qu'il se passe quelque chose, un drapeau dit quoi.
Les autres filtres restent un nombre, faute d'un symbole aussi parlant, et
les deux coexistent (`🇫🇷 1`) : n'afficher que le drapeau masquerait un
« Non lus » posé par-dessus. Le mode dense ne compte pas : c'est un mode
d'affichage, et « Réinitialiser les filtres » ne le touche pas.

**Ce que `localStorage` conserve.** La copie locale des articles est
plafonnée à **300**, la taille du fichier allégé. Elle ne sert qu'à afficher
quelque chose à l'ouverture avant que le réseau réponde ; sans plafond elle
suivait l'historique — 1,25 Mo pour 1 637 articles, donc environ 15 Mo aux
20 000 du backend, très au-delà du quota de 5 Mo. Un drapeau accompagne la
troncature : sans lui, la liste restaurée au démarrage paraîtrait complète
et une recherche renverrait « aucun résultat » pour un article qui existe.
Un quota dépassé est désormais **signalé dans le journal** — il ne faisait
qu'échouer les écritures en silence.

**Badge sur l'icône de l'app.** `navigator.setAppBadge()` affiche le nombre
de non-lus sur l'icône de l'écran d'accueil. L'API n'existe que pour une PWA
installée et pas sur tous les navigateurs : absence, promesse rejetée et
exception synchrone sont toutes trois avalées, le badge étant un confort et
non une fonction de l'app.

**Mode de secours** : si `docs/feed.json` est inaccessible (backend en
panne, GitHub Pages indisponible), l'app bascule automatiquement sur un
ancien système de récupération directe des 50 sources via des proxys CORS
publics (CodeTabs, allorigins, corsproxy.io, whateverorigin, feed2json,
rss2json). C'est redondant avec le backend, mais volontaire : sans ce
filet de sécurité, l'app serait totalement inutilisable si le backend
tombait, ce qui serait une vraie régression de fiabilité pour un gain de
simplicité qui n'en vaut pas la peine.

### La vignette : quatre essais avant le bandeau

Point de départ, le 08/09/2026 : les vignettes de 36 px du mode compact
étaient trop petites pour qu'on distingue l'image.

**Essai 1 — agrandir le carré du compact.** La place était déjà là : la
colonne de texte fait 105 px de haut, la vignette 36, soit **69 px de vide** à
côté d'elle. Passée à 80 px, la hauteur de carte ne bouge pas d'un pixel.
80 est un maximum mesuré : le côté se prend sur la colonne de texte, donc sur
les quatre boutons qui la partagent, et à 88 px ce sont 80 cibles qui
repassent sous leur seuil à 320 px.

**Essai 2 — la même chose en mode normal.** Refusé après capture : étirée sur
la hauteur, la vignette donnait une bande verticale dont la taille changeait
d'une carte à l'autre — 119 à 215 px à 320 px selon la longueur du titre — et
rognait durement des images qui sont presque toutes en 16:9.

**Essai 3 — un carré, plus grand en normal qu'en compact.** Remarque juste au
passage : le mode aéré avait la **plus petite** vignette (64 contre 80), parce
que chaque mode avait été réglé isolément sans jamais les comparer. Mais le
carré plafonne à **68 px à 320 px** — trop petit pour qu'on distingue l'image,
ce qui était toute la demande.

**Le carré à la hauteur de la carte ne converge pas.** La hauteur de la carte
dépend de la largeur de la colonne de texte (titre plus étroit = plus de
lignes = carte plus haute). Si le carré doit faire la hauteur de la carte, il
doit être large ; large, il rétrécit la colonne, donc la carte grandit, donc
le carré doit grandir. La seule sortie serait de **figer** la hauteur des
cartes en coupant les titres à 3 lignes — mesuré comme faisable à partir de
360 px, impossible à 320.

**Essai 4, retenu — le bandeau.** La vignette passe au-dessus du texte, sur
toute la largeur de la carte. Elle ne prend plus rien à la colonne de texte,
donc plus rien aux boutons : le problème disparaît au lieu d'être arbitré.

| | avant | bandeau |
|---|---|---|
| vignette à 390 px | 64×64 | **356×200** |
| plus petit bouton | 57 px | **75 px** |
| hauteur de carte | 167 px | 348 px |
| **articles par écran** | **4,7** | **2,3** |

Le prix est là et il est assumé : **on voit deux fois moins d'articles d'un
coup d'œil**. Les formats plus plats ont été mesurés — 2:1 donne 2,5 articles,
21:9 en donne 2,7, 3:1 en donne 3,0 — et le 16:9 a été gardé parce que c'est
le format natif des images des sources : il ne rogne rien.

**Aucun HTML n'a été déplacé.** Le `<img>` reste le premier enfant de
`.card-top` ; c'est la direction du flex qui passe en colonne. Vérifié
qu'aucun JS ne cible `.card-thumb`, `.card-top` ni `.card-body`, mais ne pas
toucher au balisage supprime la question.

**Le compact garde la vignette à côté du texte**, en carré de 80 px, et c'est
là tout l'intérêt d'avoir deux modes : le normal montre les images, le compact
montre le plus d'articles possible. Un bandeau y doublerait la hauteur des
cartes et supprimerait la raison d'être du mode. Il doit donc défaire *chacune*
des propriétés du bandeau — direction du flex, format, marges négatives,
bordures : un `aspect-ratio` resté en 16:9 sur un carré de 80 px, et la
vignette redevient une bande. Un test verrouille les quatre séparément.

Un autre test verrouille le lien invisible entre deux règles éloignées : le
débordement du bandeau (`margin:-14px -16px 0`) doit valoir exactement le
rembourrage de la carte (`padding:14px 16px`), sinon il s'arrête avant le bord
ou dépasse. Rien d'autre ne relie ces deux valeurs.

Vérifié sur 16 configurations (320/360/390/412 px × sombre/clair ×
normal/compact) : 0 cible hors de son seuil, 0 chevauchement, 0 débordement
horizontal, 0 erreur JavaScript.

### Le défaut que trois audits avaient manqué

En vérifiant les vignettes, le navigateur a signalé une cible sous le seuil et
deux zones qui se recouvraient, en mode **normal**, à toutes les largeurs.
Rien à voir avec le changement en cours : un défaut présent depuis la première
passe tactile du 04/09.

Le commentaire écrit au-dessus du code affirmait deux choses, toutes les deux
fausses :

> `-13 px` : porte la zone à 44 px […] Vérifié qu'aucun élément interactif ne
> se trouve dans la bande ainsi couverte, au-dessus comme en dessous.

1. **17 + 2×13 = 43**, pas 44. Il en manquait un.
2. Il y a **8 px** entre le bas de ce lien et la rangée de boutons, et la coche
   **remonte elle-même de 7 px**. Les 13 px de descente traversaient les deux :
   un appui juste sous « + 1 autre source » partait sur ✅.

**Pourquoi personne ne l'avait vu.** La ligne « + autre source » n'apparaît que
sur les articles repris par plusieurs rédactions. Il n'y en avait aucun à
l'écran lors des audits précédents — le robot venait d'en publier un.

**Pourquoi les tests ne l'avaient pas vu non plus**, et c'est plus grave :

- le seuil était écrit `atteinte >= 43` alors que le message annonçait
  « 44 visé ». 43 passait donc en se faisant passer pour conforme ;
- le calcul lisait `inset:-13px 0` en supposant le débordement **symétrique**,
  et ne vérifiait les recouvrements qu'entre voisins **de même type**. Deux
  éléments différents qui se font face verticalement étaient l'angle mort.

**Corrigé.** La zone ne descend plus du tout (1 px de marge sous elle) et monte
de 8 px : 17 + 8 = **25 px**. Au-dessus des 24 px de WCAG 2.5.8, sous les 44 px
de WCAG 2.5.5, et c'est le maximum atteignable : il n'y a que 21 px au-dessus
jusqu'au titre et 8 en dessous dont 7 sont déjà pris. Entre une cible de 25 px
et une cible de 43 px qui déclenche le mauvais bouton, la première est la
bonne. Agrandir vraiment ce lien demanderait d'écarter la rangée de boutons,
donc de rallonger toutes les cartes pour un lien secondaire.

Trois tests nouveaux ferment l'angle mort : un lecteur d'`inset` qui lit les
quatre côtés, l'inégalité entre le bas du lien et le haut de la coche, et le
vrai minimum par élément au lieu d'un seuil unique rabaissé à 43.

**Et le lecteur d'`inset` était faux à sa première écriture** : il cherchait
`-?(\d+)px` et perdait donc tous les zéros sans unité, si bien que sur
`-8px 0 0` il ne voyait qu'une valeur, la recopiait sur les quatre côtés, et
annonçait 33 px de zone au lieu de 25. Le script d'audit navigateur avait
exactement le même défaut et fabriquait un chevauchement inexistant. Les deux
sont corrigés, et quatre cas de lecture d'`inset` sont maintenant vérifiés par
la suite elle-même — un analyseur faux est pire qu'une valeur écrite en dur,
parce qu'il donne des chiffres crédibles.

**Vérification finale**, 16 configurations (320/360/390/412 px × sombre/clair ×
normal/compact) : 0 cible hors de son seuil, 0 chevauchement, 0 débordement
horizontal, 0 erreur JavaScript. Aucune couleur n'a été touchée, le contraste
est donc inchangé.

### Audit de conformité du 10/09/2026 — et deux fausses alertes

Vérification complète de l'app contre ses références, sans toucher une ligne
de code. **Rien à corriger.**

**L'échelle Material 3, valeur par valeur.** `m3.material.io` est inaccessible
depuis l'environnement de travail, mais les fichiers de jetons de Google sont
publics : `md-sys-shape` et `md-sys-motion`. Les 4 rayons, les 2 durées et les
2 courbes correspondent exactement, `cubic-bezier(0.2, 0, 0, 1)` compris.

Et surtout, l'échelle est **réellement utilisée** : les 12 transitions du
fichier passent toutes par `var(--t-*)` et `var(--courbe*)`, aucune valeur en
dur. Les seules exceptions sont justifiées — `50%` pour des cercles, `0` pour
deux éléments qui débordent volontairement, `ease-in-out` pour les pulsations
infinies.

**Une faiblesse relevée au passage le 10/09, comblée le 15.** Les deux
*courbes* étaient verrouillées par un test, les quatre *rayons* et les deux
*durées* ne l'étaient pas : leur conformité avait été vérifiée à la main, rien
n'empêchait une dérive ensuite. On pouvait passer `--r-md` de 12 à 10 px, ou
`--t-moyen` de 250 à 300 ms, suite verte.

`test_echelle_m3_verrouillee` comble le trou en **seize vérifications**, et
l'essentiel n'est pas là où on l'attend :

- les six jetons valent exactement leur cran M3 (4/8/12/9999 px,
  150/250 ms). Six vérifications qui ne font que **nommer la référence** —
  elles ne coûtent rien et n'attrapent qu'une modification directe ;
- **aucun rayon de la feuille n'échappe à l'échelle** : les 47 `border-radius`
  passent tous par `var(--r-*)`, à deux exceptions près et deux seulement,
  `50%` pour ce qui est réellement un disque et `0` pour une remise à plat
  explicite. C'est **ce** contrôle qui a du mordant : sans lui on aurait six
  jetons parfaitement conformes et un cinquième rayon sauvage écrit en dur
  dans une règle ajoutée trois mois plus tard ;
- même chose pour les 14 transitions, dont aucune ne porte de durée en dur ;
- chaque jeton doit **servir** quelque part. Un jeton déclaré et jamais employé
  donne l'illusion d'une échelle tenue alors que la feuille s'en passe ;
- le long commentaire qui surplombe l'échelle cite les valeurs en toutes
  lettres ; le test vérifie qu'il dit bien ce que le code fait. Un commentaire
  qui dérive de son code est pire que pas de commentaire — celui-là sert de
  référence quand on se demande d'où sort un 12.

Les trois contrôles qui comptent ont été éprouvés en les cassant : rayon dévié
à 10 px, `border-radius:6px` ajouté, `transition:opacity 300ms linear` ajoutée
— chacun fait tomber sa vérification, et elle nomme la valeur fautive.

**Vingt configurations** (320/360/390/412/768 px × clair/sombre ×
normal/compact) : 0 cible sous son seuil, 0 chevauchement, 0 débordement
horizontal, 0 erreur JavaScript, 0 saut de niveau de titre, zoom non bloqué,
focus visible partout. Dialogues **5/5**. En mouvement réduit : 0 animation et
**0 transition produisant un déplacement** — les 9 restantes sont des fondus
de couleur, sans effet vestibulaire.

#### Les deux défauts trouvés étaient dans les instruments, pas dans l'app

C'est la partie qui mérite d'être retenue.

**« 31 échecs de contraste en thème clair ».** Faux. Le détecteur remontait le
DOM jusqu'à un ancêtre opaque et ignorait le fond semi-transparent de
l'élément lui-même. Il a produit **3,39 puis 4,38** — deux chiffres crédibles
et faux, obtenus par deux versions du même script. Tranché en lisant les
**pixels réellement affichés** : **4,98:1** en clair, **7,89:1** en sombre, les
deux au-dessus du seuil de 4,5. Le fond composé mesuré (`rgb(220,234,225)`)
correspond au calcul à la main, ce qui confirme la mesure.

**« Défilement perdu à l'ouverture des Paramètres ».** Faux aussi. Playwright
fait défiler la page pour amener sa cible à l'écran avant de cliquer : le
bouton étant dans l'entête, la page remontait en haut *avant* que le gel de
fond ne s'active. Prouvé en lisant `body.style.top` pendant l'ouverture —
`0px` avec un clic Playwright, `-700px` avec un clic déclenché en JavaScript,
et dans ce second cas le défilement est bien restauré à 700.

Le seul vrai défaut trouvé était dans l'inventaire : 📋 avait été compté comme
un dialogue alors que c'est un onglet (`setTab('logs')`).

**La leçon, la troisième de cette série :** après l'analyseur d'`inset` qui
perdait les zéros et le script d'audit qui supposait l'inset symétrique, c'est
la troisième fois qu'un outil de mesure produit un chiffre faux et plausible.
Un instrument qui se trompe coûte plus cher qu'une absence de mesure, parce
qu'on lui fait confiance. La parade est toujours la même : quand deux méthodes
divergent, descendre d'un cran vers ce qui est le plus proche du réel — ici,
les pixels.

### Les filtres survivent à la fermeture

L'onglet, la langue et l'état (Tout / Non lus) sont retenus d'une ouverture à
l'autre. Trois décisions valent d'être expliquées.

**Une clé séparée, pas un champ de plus dans `settings`.** `saveSettings()`
lit les champs du panneau de paramètres *dans le DOM* — l'appeler depuis un
clic sur un onglet écraserait l'URL du backend et la liste de mots-clés avec
des champs éventuellement jamais remplis, et casserait l'app. Deux besoins,
deux clés : `settings-v1` d'un côté, `filtres-v1` de l'autre. Un test vérifie
que les trois fonctions de filtre ne touchent jamais à `saveSettings`.

**Deux états ne sont volontairement pas restaurés :**

- **« Nouveaux »** s'appuie sur la liste des articles nouveaux du dernier
  passage, reconstruite de zéro à chaque ouverture et **vide** tant qu'aucun
  rafraîchissement n'a eu lieu. Le restaurer ferait rouvrir l'app sur un fil
  vide sans que rien n'explique pourquoi.
- **L'onglet du journal** : rouvrir directement sur les logs du robot plutôt
  que sur les actualités n'est jamais ce qu'on veut.

Dans les deux cas on retombe sur le dernier état mémorisable connu — et non
sur le défaut. Sans cette nuance, un simple coup d'œil au journal effaçait un
« Rockstar » installé depuis des jours, et un aller-retour par « Nouveaux »
effaçait « Non lus ».

**La recherche n'est pas mémorisée.** Un mot-clé oublié dans la barre filtre
le fil sans qu'on s'en aperçoive — c'est bien moins visible qu'une pastille
d'onglet allumée. La barre repart vide à chaque ouverture.

Toute valeur lue est validée contre une liste blanche : une clé corrompue, ou
écrite par une version antérieure, retombe sur le défaut plutôt que de coincer
l'app dans un état qu'aucun bouton ne saurait défaire. Vérifié dans le
navigateur en injectant `{"onglet":"n_importe_quoi","langue":42,"etat":null}` :
ouverture propre, aucune erreur.

La restauration ne dessine qu'une fois. Les trois fonctions acceptent un mode
silencieux qui pose l'état et allume les boutons sans redessiner ; le rendu
unique de `loadState` suit. Sans ça, ouvrir l'app enchaînait trois rendus
successifs de trois cents articles.

### Icônes : des emojis, sauf là où la couleur porte du sens

Les quatre boutons d'entête et les commandes de carte utilisaient des glyphes
Unicode choisis à la main — des demi-cercles pour le thème, un carré hachuré
pour le journal, un i cerclé pour les informations. Remplacés par des emojis,
plus immédiatement reconnaissables :

| | avant | après |
|---|---|---|
| bascule de thème | demi-cercles | 🌙 en clair, ☀️ en sombre |
| paramètres | engrenage texte | ⚙️ |
| journal des passages | carré hachuré | 📋 |
| informations | i cerclé | ℹ️ |
| marquer lu / non lu | coche / flèche | ✅ / ↩️ |
| copier le lien | carrés superposés | 🔗 |
| aperçu | œil | 👁️ |

Deux détails qui ne se voient pas dans un tableau :

- **L'icône de thème annonce désormais l'action, pas l'état.** En thème clair
  elle montre 🌙 — « clique pour passer au sombre ». Les deux demi-cercles
  d'avant décrivaient l'état courant, ce qui laissait deviner dans quel sens
  le clic allait. L'étiquette d'accessibilité, « Changer de thème », était
  déjà une action ; l'icône la rejoint.
- **La confirmation de copie reste un glyphe texte.** C'est la seule des trois
  icônes de carte qui soit teintée par CSS : quand un lien est copié, le
  bouton passe en vert une seconde et demie, et c'est ce vert qui la
  distingue du bouton « marquer lu » juste à côté. La couleur d'un emoji ne
  se pilote pas — en emoji, la confirmation serait devenue le sosie exact de
  son voisin. Un test verrouille ce point précis, parce que c'est exactement
  le genre de détail qu'une passe d'harmonisation ultérieure « corrigerait »
  de bonne foi.

Le sélecteur de variante `U+FE0F` est obligatoire sur ⚙️ et ℹ️ : sans lui,
certains systèmes les rendent en noir et blanc façon glyphe texte, soit
exactement ce qu'on cherchait à quitter. Un test compte les occurrences nues.

Mesuré dans Chromium : les quatre emojis d'entête occupent tous 19×18 px dans
un bouton de 34×34, ceux des cartes 16,5×15 — aucun débordement, aucune
rangée déplacée, la rangée d'entête tient toujours ses 166 px.

### Les panneaux sont de vrais dialogues

Audité le 08/09/2026. Le contraste y était déjà bon — zéro élément sous le
seuil, deux thèmes, tous les panneaux. L'accessibilité, elle, ne l'était pas.

Le panneau de **confirmation** était le seul vrai dialogue. Les quatre autres
n'avaient ni rôle, ni `aria-modal`, ni nom : on ouvrait les paramètres et le
focus restait sur le bouton d'engrenage *derrière* le voile, la tabulation
promenait dans la page cachée, et Échap ne faisait rien. Et **aucun des cinq**,
celui de confirmation compris, ne piégeait le focus.

| | avant | après |
|---|---|---|
| panneaux avec un rôle et un nom | 1 / 5 | **5 / 5** |
| le focus entre dans le panneau | 1 / 5 | **5 / 5** |
| Échap ferme | 1 / 5 | **5 / 5** |
| focus piégé | **0 / 5** | **5 / 5** |
| le fond reste immobile | 0 / 5 | **5 / 5** |
| cibles sous 44 px | 8 | **0** |

**44 px est devenu le défaut**, pas une liste. La passe précédente avait
énuméré les commandes de la page et oublié tout l'intérieur des panneaux, où
« Fermer » tenait encore dans **23 px** — le plus petit élément de l'app. Le
bouton de base porte maintenant `min-height`, et les quatre boutons dont la
petitesse est structurelle y dérogent explicitement : icônes d'entête carrées,
coche des cartes et croix de recherche posées en absolu, bouton d'aide. Un
défaut se périme moins vite qu'une liste.

**Le titre de chaque panneau est un `h2`**, avec `font:inherit` pour que rien
ne bouge à l'œil. Le bouton « Fermer » reste *hors* du titre : dedans, il
serait lu comme faisant partie de son intitulé. La feuille de filtres n'avait
aucun titre — elle reçoit un `h2` invisible, sans quoi un lecteur d'écran
annonce « dialogue » et rien d'autre.

**Le fond est figé en `position:fixed`** et non en `overflow:hidden` : Safari
iOS ignore le second dès que le doigt arrive au bout du panneau et se met à
faire glisser la page derrière.

**Une pile, pas une variable.** Une confirmation peut s'ouvrir par-dessus les
paramètres : fermer celle du dessus rend le focus au panneau du dessous, et le
fond n'est libéré qu'au dernier fermé.

#### Deux bugs trouvés par la mesure, corrigés dans le même lot

**La position de défilement était perdue.** La libération la restituait
correctement — puis le retour du focus la défaisait aussitôt, parce que
focaliser un élément hors écran fait défiler la page jusqu'à lui, et
l'élément d'origine est presque toujours un bouton d'entête. Ouvrir un panneau
depuis le milieu du fil et le refermer renvoyait au sommet : 1500 px
redevenaient 0. Corrigé par `preventScroll`.

J'avais d'abord soupçonné un défaut de recalcul de mise en page et ajouté un
reflow forcé. C'était faux : la mesure pas à pas a montré que la libération
marchait déjà. Le reflow a été retiré. **Deux corrections plausibles, une
seule vraie — c'est la mesure qui a tranché, pas le raisonnement.**

**Un test existant est devenu faux sans devenir rouge.** Il vérifiait le focus
initial de la confirmation en cherchant un appel `.focus()` écrit à la main.
Ce code n'existe plus : le focus initial est désormais *déclaré* à la
mécanique commune. Le test vise maintenant l'intention déclarée.

#### Ce que les tests ne prouvent pas

Les quatre vérifications du piège de focus **lisent le code sans l'exécuter**.
Un `return` glissé au début du piège les laisse toutes passer — essayé, elles
passent. Elles constatent que le piège est *écrit*, pas qu'il fonctionne.

Son comportement est mesuré dans un vrai navigateur : un tour complet de
tabulation sur chacun des cinq panneaux, **zéro sortie**. Cette suite en
Python sans navigateur ne sait pas le faire, et la limite est écrite dans le
test plutôt que passée sous silence.

### Structure de la page et retour non visuel

Audité le 08/09/2026, à la demande, contre Material 3 et les lois d'UX. Deux
défauts qu'aucune mesure de couleur ou de taille ne pouvait révéler :

**La page n'avait aucun plan de titres.** Pas un seul `h1` : la marque, les
séparateurs de jour et les titres d'articles étaient tous des `div`, et les
deux seuls `h3` du fichier étaient enfermés dans des boîtes de dialogue. Au
lecteur d'écran, la page était un mur plat — impossible de sauter d'article
en article ou de jour en jour. Elle a maintenant un plan complet :

```
h1  GTA6_WATCH
  h2  AUJOURD'HUI
    h3  GTA 6 change totalement la gestion des armes
    h3  GTA 6 sortira à minuit dans chaque pays…
```

…plus un repère `main` autour de la recherche, des onglets, du fil et du
journal. L'entête et les bandeaux d'alerte restent en dehors : ce sont des
annonces, pas le contenu qu'on vient lire.

Le changement est purement sémantique. `.wrap` est un bloc simple et non un
conteneur flex, les classes portent déjà toute la typographie, et la remise à
zéro globale des marges neutralise les styles par défaut des titres : mesuré
avant/après, la première carte reste exactement à `y=551`.

**Rien n'était annoncé après une actualisation.** Quatre lignes se
réécrivaient — état du run, soucis, compteur, historique — sans un seul
`aria-live` dans le fichier. Visuellement la réponse arrive en 83 ms sous le
bouton ; sans les yeux, elle n'arrivait jamais.

Une seule région live y remédie, et pas une par ligne : les quatre se
réécrivent au même instant, quatre régions auraient produit quatre annonces
qui se coupent la parole. Elle compose une phrase à partir du texte
**réellement affiché**, ce qui garantit qu'annonce et écran ne divergeront
jamais :

> Actualisé. 300 affichés, 300 non lus. 54 s, 3 nouveaux, 48/50 sources.
> 2 cassées : Rockstar Games (YouTube), RockstarMag (YouTube).

Trois détails qui font la différence entre une région live qui marche et une
qui ne dit rien :

- **`sr-only` masque sans retirer de l'arbre.** `display:none` ou
  `visibility:hidden` rendraient la région définitivement muette ; il faut la
  sortir du flux en `position:absolute` sur 1×1 px.
- **On vide avant de réécrire.** Une région n'annonce que ce qui *change* :
  deux actualisations au résultat identique resteraient silencieuses alors que
  l'utilisateur attend confirmation de son geste.
- **Les deux parcours sont branchés.** Le mode backend et le mode direct
  finissent par des chemins différents ; n'en instrumenter qu'un laisserait
  l'autre muet. Un test compte les deux points d'appel.

**Ce qui a été mesuré et trouvé conforme**, sans rien changer : le seuil de
Doherty (83 ms entre le clic et le premier changement visible, pour une limite
à 400), les trois commandes de carte qui portent toutes `aria-label` et
`title`, `lang="fr"` sur le document, aucune image sans `alt`, et le
tirer-pour-rafraîchir qui rattrape la position haute du bouton principal —
la loi de Fitts pénalise le haut de l'écran, le geste rend l'action
accessible au pouce.

**Sur Material 3, une précision qui compte.** Les valeurs de l'échelle de
formes et de mouvement viennent des fichiers de jetons que Google génère
lui-même, pas du site : 4, 8, 12 et 9999 px sont exactement ses crans
extra-small, small, medium et full, et 150 et 250 ms ses durées short3 et
medium1. **L'affectation, elle, diverge volontairement** — Google met ses
boutons et ses pastilles en gélule et ses dialogues à 28 px, ce qu'une
identité monospace et anguleuse ne supporte pas. On emprunte l'échelle, pas
le style. C'est écrit dans le code aussi, pour que personne n'y lise plus
tard une conformité qui n'existe pas.

### Le panneau Paramètres, relu contre Material 3 et les lois de l'UX — 15/09/2026

Relecture du panneau, ligne à ligne, avec les deux références en main.
Dix-sept remarques, dont **six défauts réels** — le premier étant que le
bouton principal du panneau ne faisait pas ce que son nom promettait.

**« Appliquer » n'appliquait rien.** `saveSettings()` écrivait dans
`localStorage` puis appelait `updateSourcesLine()` et `updateFooterNote()`.
Jamais `applyFilters()`. Or c'est `applyFilters()` qui redessine le fil, et
qui lit le plafond d'affichage, les mots-clés d'exclusion et la liste des
sources actives. Couper une source, presser Appliquer : rien ne bougeait à
l'écran. Le réglage était pourtant bien enregistré — il ne se voyait qu'au
rafraîchissement suivant. Un bouton qui enregistre sans appliquer, sous un
libellé qui dit l'inverse, est plus trompeur qu'un bouton absent.

**Quatre réglages, trois comportements.** Le thème, le plafond et chaque
bascule de source s'enregistraient à la volée. Le curseur anti-doublon, lui,
n'était commité par rien : `oninput` ne mettait à jour que son étiquette. Il
partait donc dans la sauvegarde de l'action *suivante*, quelle qu'elle soit.
Concrètement : bouger le curseur puis « Fermer » le perdait ; bouger le
curseur puis basculer une source l'enregistrait sans qu'on l'ait demandé.
Deux sorties du panneau, deux résultats, aucun indice pour les distinguer.

Le panneau applique désormais **tout, immédiatement**, par une seule
fonction, `appliqueReglages()`, qui enregistre puis redessine. « Appliquer »
a disparu avec sa fonction, et le panneau écrit noir sur blanc que les
changements sont immédiats — il ne reste en bas qu'une action rare et
destructive, « Réinitialiser », cernée de rouge et seule.

**Le champ annonçait `max="1000"` et acceptait 20000.** Sur un
`<input type="number"` hors formulaire, `max` ne bloque rien : il n'est
consulté qu'à la validation d'un `<form>`, et il n'y en a pas. Pire, la
lecture était `parseInt(...) || 500` : « 0 » retombait à 500 parce que zéro
est faux, « abc » aussi parce que `NaN` l'est également. Trois corrections
muettes pour un champ qui prétendait avoir des bornes.

Les bornes sont maintenant deux constantes, `MIN_DISPLAY` et `MAX_DISPLAY`,
**lues par le code et annoncées par le balisage** — un test vérifie que les
deux disent la même chose, puisque c'est leur divergence qui avait produit le
défaut. Le plafond est monté à 20000 plutôt qu'appliqué à 1000 : couper à
1000 aurait retiré des articles réellement présents. Et chaque correction est
dite, avec le nombre d'articles disponibles en regard, pour que « 20000 » ait
un sens.

**Les bascules de source faisaient 19 px de haut.** `.switch` mesurait
32 × 19 px, et le `<label>` n'enveloppait que l'interrupteur : le nom de la
source, juste à côté, ne répondait pas. WCAG 2.5.8 demande 24 px, Material 3
en demande 48. C'était le contrôle **le plus nombreux du panneau** —
cinquante-neuf exemplaires — et le seul que la passe « 44 px par défaut »
avait oublié, alors que son propre commentaire revendiquait d'avoir rattrapé
tout l'intérieur des panneaux.

La ligne entière est devenue le `<label>`, et l'interrupteur un `<span>` —
un `<label>` dans un `<label>` étant invalide, c'est bien l'un ou l'autre.
La cible fait maintenant toute la largeur sur 44 px de haut.

**Le « ? » dérogeait aux 44 px sur un motif inexistant.** La règle
d'exemption expliquait que ces boutons « étendent déjà leur zone de clic par
un pseudo-élément ». Vérification faite, `.aide` n'en avait aucun : dix-huit
pixels de côté, dérogation accordée sur une phrase. Le commentaire s'était
périmé sans que personne le relise. Le bouton fait désormais 24 px visibles
et 44 px cliquables, et **un test lit le CSS pour exiger, de chaque
sélecteur de la liste d'exemption, le mécanisme que la phrase revendique** —
pseudo-élément avec débordement, ou position absolue. Une phrase ne se
vérifie pas ; un sélecteur, si.

**Aucun champ n'avait de nom.** `grep -c 'label for='` sur tout le fichier
renvoyait zéro. `<label>Articles affichés max</label>` n'était lié à rien :
le toucher ne donnait pas le focus au champ, et un lecteur d'écran annonçait
« champ numérique » sans plus. Trois autres champs n'avaient qu'un
`placeholder`, qui n'est pas une étiquette — il disparaît à la première
frappe. Et `aria-selected`, `aria-pressed`, `role="tab"` : zéro occurrence
dans le fichier. Les onglets du panneau et les trois boutons de thème
disaient leur sélection **uniquement par la couleur de fond**.

Les champs portent maintenant un nom, les boutons bascules un `aria-pressed`
tenu à jour par le JS. `aria-pressed` et non `role="tab"` : de vrais onglets
ARIA exigent la navigation aux flèches et le retrait des boutons du parcours
de tabulation. Trois boutons dont un seul est enfoncé disent la même chose et
se comportent comme ce qu'ils sont.

**Deux défilements imbriqués.** La liste des sources défilait chez elle
(`max-height:34vh`) à l'intérieur d'un panneau qui défilait déjà — le piège
classique au doigt. Son motif était de garder les boutons du bas
atteignables. L'entête est devenue collante (titre + onglets), ce qui rend le
prétexte caduc : la liste ne défile plus dans son coin, et elle est passée
**en dernier dans son onglet** pour que les deux zones de mots-clés ne soient
plus enterrées derrière cinquante-neuf lignes.

**L'entête collante a d'abord recouvert le contenu.** Premier jet : un
`margin-top` négatif pour manger le rembourrage du panneau. Un élément
`sticky` ne peut pas remonter au-dessus du bloc qui le contient — il se
faisait repousser vingt pixels plus bas que sa place tandis que le contenu,
lui, restait disposé comme si l'entête était remontée. Résultat : quatre
pixels de chaque onglet passaient sous la barre, et le haut des lettres de
« Notifications » et de « Mots-clés » était coupé. Visible seulement sur
capture d'écran, invisible à la lecture du CSS. Le rembourrage du haut est
maintenant confié à l'entête plutôt que repris deux fois.

**Le reste, plus petit mais réel.** Un onglet « Affichage » qui contenait un
groupe « Affichage » — le même mot à deux niveaux de hiérarchie. « Avancé »
empilait six sujets sans rapport, désormais découpés en trois intertitres
(Notifications, Connexion GitHub, Entretien) plutôt qu'en un quatrième
onglet que la largeur d'un téléphone ne permet pas. « Tout désactiver »
effaçait cinquante-neuf bascules sans confirmation ni retour possible, alors
que « Réinitialiser », juste à côté, en demandait une. « Oublier ce token »
côtoyait « Jeton enregistré » à vingt pixels d'écart. Les actions
destructives se déguisaient en boutons ordinaires. Et le « ? » du groupe des
notifications ouvrait une explication **enfermée dans un bloc lui-même
masqué** : il ne révélait rien.

**Deux défauts trouvés par les captures, pas par les tests.** Le compteur de
mots-clés affichait « 42 mot-clés » et « aucun exclusion » : un pluriel
français ne se fabrique pas en collant un « s » au dernier mot, et « aucun »
a un genre. Les trois formes sont passées en toutes lettres, données par
l'appelant. C'est aussi une capture qui a montré l'entête recouvrant le
contenu. Toute la suite était verte dans les deux cas.

**Verrouillé par 72 nouvelles vérifications** réparties en cinq tests, plus
un contrôle de bout en bout dans un vrai Chromium à 390 px : l'entête reste
en place après 1200 px de défilement, cliquer le nom d'une source la bascule,
un mot-clé d'exclusion retire vraiment des articles du fil, une valeur hors
bornes est ramenée **et annoncée**, la zone de clic du « ? » atteint 44 px,
exactement un onglet est annoncé enfoncé.

**Le libellé remontait en haut du bouton — sur deux boutons seulement.**
Signalé sur capture : « les boutons aussi ça va pas, les textes sont trop
collés au bouton ». Mesure faite sur chaque bouton du panneau, deux défauts
distincts se cachaient derrière la remarque.

Le premier est un vrai bug, et c'est **le même que celui déjà corrigé une
fois dans ce fichier**. `refreshPushUI()` montrait ses boutons par
`style.display = "inline-flex"`. Un `display` posé en style inline l'emporte
sur la feuille de style et fait du bouton un **conteneur flex** : son unique
enfant, le texte, cesse d'être centré et remonte en haut de la boîte. Avec
`min-height:44px`, cela fait 8,5 px de décalage. Le commentaire de
`refreshTokenUI()` décrit exactement ce piège et explique pourquoi il utilise
la chaîne vide — le correctif n'avait simplement jamais été reporté sur les
deux boutons du groupe push. Ils s'affichent désormais par `""`, et la règle
`button` déclare `align-items:center` en filet, sans effet sur un bouton
ordinaire mais salvateur le jour où quelqu'un repose un `display` de ce type.

Le second est de l'esthétique mesurable. `button.small` n'avait que **11 px
de marge latérale** autour de son texte, la plus étroite du panneau, quand un
bouton ordinaire en a 15 et un onglet de 18 à 29. Le bouton « Fermer », lui,
en avait 9. Tous à 15 px désormais.

Élargir les boutons a cassé le retour à la ligne : « Tester un envoi réel »
passait de 159 à 167 px, la rangée débordait de 10 px et le bouton partait à
la ligne avec « Désactiver ». Réglé par le libellé plutôt que par de la
gymnastique CSS — **« Tester l'envoi »**, qui tient en 126 px et qui est de
surcroît parallèle à son voisin « Tester l'affichage », ce que l'ancien
n'était pas. Les deux groupes d'actions du panneau ont maintenant la même
forme : les actions inoffensives sur la première rangée, la destructive seule
en dessous.

**Trois demandes, trois mesures.** « Chaque groupe de boutons doit être sur
la même ligne », « les textes doivent être centrés parfaitement », « il n'y a
pas d'espace entre les boutons et les textes » — avec, en appui, une capture
entourant au feutre bleu les deux endroits fautifs.

Le troisième point était le plus net : `.token-status` n'avait **aucune
marge**. La ligne de bilan se posait au ras du bouton au-dessus, et comme ce
bouton est rouge dans les deux cas — « Désactiver », « Oublier » — elle
paraissait lui appartenir. 10 px désormais, mesurés à 10 px dans les deux
groupes.

Le premier a demandé un arbitrage. Des boutons dimensionnés par leur texte ne
tiennent pas à trois sur 316 px : la rangée débordait, et pas au même endroit
selon le groupe — « Désactiver » seul en dessous ici, « Oublier ce jeton »
seul là. Deux mises en page pour deux groupes de trois boutons.
`flex:1 1 0` les met à largeur égale et remplit la rangée ; l'air autour du
libellé vient alors de l'étirement et non du rembourrage, qui n'est plus
qu'un plancher. Restait que les libellés longs ne rentraient pas dans un
tiers de rangée : « Tester l'affichage » et « Tester un envoi réel »
deviennent **« Aperçu »** et **« Envoi réel »**. Le raccourci dit d'ailleurs
mieux la différence que les anciens, qui commençaient tous deux par
« Tester » — l'un ne fait que MONTRER une notification fabriquée sur place,
l'autre en fait PARTIR une vraie.

**Une limite, assumée et chiffrée.** Sous 380 px, trois boutons ne tiennent
plus côte à côte sans qu'un libellé sorte de sa boîte : « Enregistrer »
mesure 75 px et il lui faut 97 px de boîte, soit 377 px de fenêtre pour
trois. Le retour à la ligne reprend donc ses droits sous ce seuil. Il est
calculé, pas choisi, et un test vérifie qu'il existe — mieux vaut une rangée
de plus qu'un texte qui déborde.

Le deuxième point, enfin, était déjà acquis sans qu'on puisse le voir :
l'écart entre le centre du texte et le centre de la boîte mesure **0,01 px**
horizontalement et **0,00 px** verticalement. Le contrôle navigateur, qui
tolérait 1,5 px, est descendu à 0,1 px.

**Une fausse alerte, dite comme telle.** La même capture laissait croire que
« Tester l'affichage » et « Tester un envoi réel » n'étaient pas alignés.
Mesure : `h=44` pour les trois boutons, même `y` pour les deux premiers.
Artefact de rendu du ×2, pas un défaut — et il valait mieux le mesurer que le
corriger.

**Une réserve de méthode.** `m3.material.io` et `lawsofux.com` sont tous deux
bloqués par le proxy de sortie de l'environnement où cette relecture a été
faite. Les principes ont été appliqués de mémoire et recoupés sur des sources
secondaires, pas relus à la source. Les chiffres cités — 24 px pour WCAG
2.5.8, 48 dp pour Material 3 — méritent d'être revérifiés sur les pages
elles-mêmes. Les défauts, eux, ont tous été constatés dans le code et dans le
navigateur.

## Notifications push natives

Discord fonctionne, mais taper une notification Discord ouvre Discord,
jamais l'article. Une notification push native ouvre directement le site.
Les deux coexistent : chacune s'active par la présence de ses secrets, et
se désactive par leur absence.

**Les deux annoncent mot pour mot la même chose**, et ne peuvent pas
diverger : le texte est écrit une seule fois dans
`feed_store.libelle_recap()`, appelé par les deux canaux.

### L'icône : « VI WATCH », dans la continuité du badge

Une fois le badge corrigé, l'icône de l'app disait encore « GTA 6 » là où la
notification affichait « VI ». Refaite le 12/09/2026 pour reprendre le même
glyphe : un **VI dominant, « WATCH » en capitales grasses dessous**.

**Quatre fichiers, pas un**, et ils ne sont pas identiques : `icon-192`,
`icon-512` et leurs deux variantes `-maskable`. La distinction n'est pas
cosmétique — Android recadre les maskable en cercle, en squircle ou en carré
arrondi selon le lanceur, et ne garantit que le **disque central de 80 % du
côté**. Tout ce qui dépasse peut être rogné. Les deux maskable sont donc les
mêmes que les autres, réduites à **95 %** : le contenu tombe à 75,8 px du
centre pour 76,8 de zone sûre en 192, et 201,8 pour 204,8 en 512.

**L'erreur qui a coûté une version : juger une icône à la mauvaise taille.**
La version précédente mettait « WATCH » dans un bandeau bleu plein allant d'un
bord à l'autre. Sur les planches de comparaison, affichées à 192 px, c'était
franchement la plus belle. Sur l'écran d'accueil d'un vrai téléphone, où la
tuile fait environ **56 px**, le bandeau n'était plus qu'une barre bleue
illisible, tronquée en biais par l'arrondi. Antoni l'a vue avant moi, en
photo : « Ça va pas ». Toutes les propositions suivantes ont été rendues à
56 px d'abord, et à 192 seulement ensuite.

**Ce que le bandeau imposait, et qui a disparu avec lui.** Un élément à bord
perdu est par construction incompatible avec une zone sûre : le bandeau étant
en bas, celle-ci n'y mesurait plus qu'une vingtaine de pixels de large. Le
test devait alors se rabattre sur le masque circulaire réellement appliqué
(rayon 50 %), plus large que la garantie d'Android — un compromis assumé, mais
un compromis. Le dessin actuel n'a plus rien à bord perdu, donc plus rien à
concéder : **tout** le contenu tient dans la zone sûre conservatrice, et le
test l'exige littéralement.

**Dix-huit vérifications.** Chaque icône déclarée existe et a la taille
annoncée. Sur les maskable, tout le contenu tient dans la zone sûre — et
comme une icône vide passerait ce test-là sans effort, un second contrôle
compte les pixels des deux encres pour s'assurer que le VI et le WATCH sont
bien dessinés. Sur les deux autres, qui ne sont jamais recadrées, c'est la
contrainte inverse : le dessin doit **occuper** la tuile (rayon ≥ 35 % du
côté), sinon l'app a l'air perdue au milieu de son fond.

Les quatre sont enfin vérifiées **opaques**. C'est l'exacte réciproque du test
du badge, qui lui exige de la transparence : une icône d'app transparente
laisserait voir le fond du lanceur, un badge opaque redonne un carré blanc.
Les confondre est facile, d'où deux tests qui se contredisent volontairement.

**Android fige l'icône d'une PWA à l'installation.** Remplacer les fichiers ne
change rien à la tuile déjà posée sur l'écran d'accueil : il faut désinstaller
l'app et la réinstaller. Le badge de notification, lui, se met à jour tout
seul au prochain envoi.


### Le carré blanc dans la barre d'état

Signalé le 12/09/2026 : l'icône de la notification push était un carré blanc
sur le téléphone. Défaut présent depuis l'ajout des push, jamais remarqué.

**`icon` et `badge` ne se comportent pas pareil, et c'est tout le piège.**
`icon` est la grande image affichée dans la notification dépliée : elle sort
en couleur, telle quelle. `badge` est la petite icône de la **barre d'état**,
et Android n'en garde que le **canal alpha** — il jette la couleur et repeint
la silhouette en blanc.

`sw.js` déclarait `badge: "icon-192.png"`. Or les quatre icônes de l'app sont
des PNG de **type 2 — RVB, sans aucun canal alpha** : tous les pixels sont
opaques. La silhouette obtenue est donc le carré entier. D'où le carré blanc,
et il ne pouvait pas en être autrement.

**Corrigé** par un fichier dédié, `docs/icon-badge.png` : 96×96 en RGBA, un
« VI » blanc sur fond entièrement transparent — **16 % de pixels opaques,
83 % transparents**. Le chiffre romain plutôt qu'un simple « 6 » parce qu'il
reste identifiable à 24 px, taille réelle d'affichage dans la barre.

**Le nom du cache est passé en `v4`, et ce n'est pas cosmétique.** Sans
remplacement du service worker, l'ancien resterait actif sur les téléphones
déjà installés et continuerait d'envoyer l'ancien badge : la correction ne
serait jamais parvenue à l'appareil. C'est la même raison qui avait fait
passer en `v3` à l'ajout des push.

C'est typiquement le défaut qu'aucun audit du site ne pouvait trouver : il ne
se voit ni dans le navigateur, ni dans le HTML, seulement sur un vrai
téléphone Android qui reçoit une vraie notification.

**Et il a survécu trois jours à son propre correctif.** Signalé de nouveau le
15/09 : toujours un carré blanc. Le service worker était pourtant juste, le
fichier aussi, et les sept vérifications étaient vertes.

Parce qu'il y a **deux** endroits qui affichent une notification, pas un :
`sw.js` pour les vraies, et `testPushDisplay()` dans `index.html` pour le
bouton « tester l'affichage » des réglages. Seul le premier avait été corrigé.
Le second est resté sur `badge: "icon-192.png"` — et c'est exactement celui
qu'on presse pour vérifier que le carré blanc a disparu. Le bouton fait pour
constater la correction était le seul à ne pas l'avoir reçue.

Le test ne lisait que `sw.js`. Une vérification écrite autour du fichier qu'on
venait de corriger, pas autour du défaut : elle ne pouvait pas voir un second
appel ailleurs, et sa ligne verte disait quand même « le badge n'est pas un
carré blanc ».

**Douze vérifications maintenant**, et elles ne regardent plus un fichier mais
tous les appels : chaque `showNotification` de `sw.js` **et** d'`index.html`
doit déclarer un badge, tous doivent déclarer **le même** (sinon le bouton de
test montre autre chose que ce que le robot enverra), et aucun ne peut être
une icône du manifeste — celles-ci sont opaques par obligation, donc carrées
et blanches une fois réduites à leur alpha. C'est l'erreur commise deux fois,
nommée dans le message du test. Le badge lui-même est ensuite contrôlé comme
avant : PNG, canal alpha, carré, fond réellement transparent, cache au-delà
de v4.

```
🎮 3 nouveaux articles GTA 6 (dont 1 officiel Rockstar)
```

**Deux tons.** Quand un sujet est couvert par au moins
`HOT_SOURCE_THRESHOLD` rédactions (3 depuis le 29/08/2026), le libellé
bascule en alerte :

```
🚨 Actu majeure — 5 sources sur le même sujet · 3 nouveaux articles GTA 6
```

C'est la différence entre être notifié d'une rumeur et être prévenu d'un
trailer, et c'est la seule information dont on dispose sans lire les
articles. Côté push, l'alerte reçoit en plus **son propre `tag`** : avec le
tag de routine, le récapitulatif du passage suivant l'effacerait en silence
une demi-heure plus tard — précisément celle qu'on ne veut pas rater.

**Y compris quand la couverture s'étale.** C'était la limite de la première
version : une annonce reprise progressivement par la presse ne déclenchait
rien, puisque chaque reprise est un doublon — donc « rien de neuf » à
annoncer, alors que c'est précisément le moment où le sujet devient
important. Le robot signale désormais les articles **déjà connus** qui
franchissent le seuil grâce à une reprise (`PROMOTED_ITEMS_FILE`), et une
notification part sur ce seul motif :

```
🚨 Actu majeure — 5 sources sur le même sujet
```

Le franchissement est détecté **au basculement uniquement** : un sujet déjà
majeur qui gagne une 6ᵉ puis une 7ᵉ reprise ne réalerte pas.

**Le titre dit combien ; le corps dit quoi.** Pendant longtemps le
récapitulatif n'affichait aucun titre d'article, et l'argument était juste :
reprendre celui du *premier* article ne veut rien dire, « premier » étant
l'ordre de `FEEDS` et pas une importance. Un titre tiré au hasard parmi dix
donne une idée fausse du lot.

L'argument ne visait que le tirage au hasard, pas le fait de citer. Depuis
le 22/09/2026, les deux canaux citent — chacun selon ce qu'il sait afficher,
et jamais en tirant au sort :

- **Notification push** : le titre reste le compte, le corps porte l'article
  le plus notable (`corps_recap`), suivi de « · et N autres ».
- **Discord** : sous le même titre, les **cinq derniers articles**,
  cliquables. Un téléphone ne sait pas afficher cinq liens dans une
  notification ; Discord, si.

Le classement n'est pas inventé pour l'occasion, c'est celui que l'app
utilise déjà : un article **officiel** de Rockstar passe devant tout, puis
viennent les plus **récents**. `article_le_plus_notable()` y ajoute le
nombre de rédactions pour désigner *le* plus notable quand il n'y en a
qu'un à citer.

```
🎮 12 nouveaux articles GTA 6
─────────────────────────────────────────────
⭐ [Grand Theft Auto VI: An Extended Look](…) — Rockstar Games
🔥 [Rockstar resserre les règles de modding](…) — IGN · 5 sources
• [Morgan Wallen dévoile un titre pour la B.O.](…) — Backstage Country
• [Pourquoi GTA 6 n'est pas aux Golden Joystick](…) — GamesRadar+
• [Take-Two confirme la fenêtre de sortie](…) — VGTimes
+ 7 autres dans l'app

[Ouvrir GTA6_WATCH](…)
```

**Le titre de l'embed n'a pas bougé d'un caractère.** C'est le texte partagé
mot pour mot avec le push (`libelle_recap`), et l'invariant « les deux
canaux disent la même chose » tient toujours : seul le corps du message
Discord s'enrichit. La règle « un seul message par passage » tient aussi —
cinq liens dans un même embed, ce ne sont pas cinq messages.

**Le nom du média est extrait du titre.** Les titres venus de Google News
finissent par « - IGN », « - Frandroid », « - ixbt.games », et la source
stockée est « Google News (EN) » : affichés ensemble, ils donnaient des
lignes comme « … - GamesRadar+ — Google News (EN) ».
`separe_titre_et_media()` coupe cette queue et s'en sert comme libellé de
source. Mesuré sur les 1 811 articles du fil le 22/09/2026 : **1 437 titres
contiennent « - », dont 1 411 dont la queue est bien un média ou un
domaine**. Les 26 autres sont de vrais bouts de titre, tous écartés par
trois bornes — 32 caractères, 4 mots, pas de ponctuation finale. Le doute
profite toujours au titre : si la queue ne ressemble pas franchement à un
média, rien n'est coupé. Le nettoyage est **d'affichage seulement** :
`feed.json` et les cartes de l'app gardent le titre brut.

**Le récapitulatif du matin cite lui aussi.** C'est le passage qui porte le
plus gros lot — et le seul dont les articles ne sont plus « nouveaux » au
moment où il parle : à 5h, ceux de la nuit sont publiés depuis des heures.
Seuls leurs *comptes* survivaient dans `attente_recap`, trois entiers.
Depuis le 22/09/2026, `attente_recap` porte en plus **jusqu'à cinq aperçus**
de six champs (~800 octets), et `write_feed_pair()` les **retire du fichier
allégé** : l'app le retélécharge à chaque ouverture, elle ne doit pas payer
pour une donnée qu'aucune ligne d'`index.html` ne lit. Le coût réel est donc
~800 octets dans `feed.json`, et uniquement entre minuit et 5h.

**Un défaut trouvé en écrivant les tests.** `apercu_de()` ne calculait le
nombre de rédactions que depuis `extraSources`. Un aperçu *relu* après la
nuit ne porte plus `extraSources` — il porte le compte déjà fait — et
retombait donc à « 1 source », perdant son 🔥 sur exactement le
récapitulatif qui en a besoin. Un contrôle vérifie désormais que l'aller-
retour par `feed.json` rend un aperçu **identique**.

**Et un trou de couverture refermé au passage.** Toute cette arithmétique
vivait dans `main()`, que rien dans la suite ne lance : elle était donc
invérifiable — le trou exact par lequel était passée la profondeur
d'historique restée inerte. Elle est extraite en `reporte_ou_annonce()`, et
un contrôle lit la table des noms du code compilé de `main()` pour garantir
qu'il l'appelle réellement au lieu d'en garder une copie.

Le protocole Web Push ne demande **pas de serveur permanent** : il faut
une paire de clés VAPID et, par appareil, un abonnement créé par le
navigateur. L'envoi tient en quelques secondes dans une étape de workflow
(`push_notify.py`).

**Mise en place** (une fois pour le dépôt) :

1. Ouvrir l'app → ⚙️ Paramètres. Tant que le dépôt n'a pas de clés, un bloc
   *Configuration initiale* propose de les générer.
2. Cliquer **Générer une paire de clés**. Elles sont créées dans le
   navigateur par Web Crypto et ne partent nulle part — inutile
   d'installer quoi que ce soit.
3. Créer deux secrets GitHub (Settings → Secrets and variables → Actions) :
   **`VAPID_PUBLIC_KEY`** et **`VAPID_PRIVATE_KEY`**.
   Ne pas conserver de capture d'écran de la privée.
4. Facultatif : **`VAPID_SUBJECT`**, une adresse `mailto:` que les services
   de push utilisent pour joindre l'expéditeur en cas d'abus. Jamais
   montrée à l'utilisateur.
5. Relancer le robot. Il recopie la clé **publique** dans `feed.json` — le
   bloc de configuration disparaît et l'abonnement devient possible.

**Puis, par appareil :**

6. ⚙️ Paramètres → *Notifications sur cet appareil* → **Activer les
   notifications**, et accepter la demande du navigateur.
7. Copier le bloc d'abonnement affiché et le coller dans le secret
   **`PUSH_SUBSCRIPTIONS`**. Pour plusieurs appareils, mettre un tableau
   JSON : `[{...}, {...}]`.

C'est le seul geste manuel du dispositif, et il découle directement de
l'absence de backend : l'app ne peut pas écrire dans les secrets du dépôt
toute seule. Le bouton **Tester l'affichage** envoie une notification
locale — utile pour vérifier que l'appareil les affiche (mode silencieux,
Ne pas déranger…) avant de chercher pourquoi le robot n'envoie rien.

**Pourquoi les abonnements sont un secret et pas un fichier du dépôt :** un
abonnement rendu public permettrait à n'importe qui d'envoyer des
notifications sur l'appareil concerné.

**Et pourquoi les messages d'erreur sont nettoyés avant affichage.** Le même
raisonnement s'applique aux journaux d'exécution, publics puisque le dépôt
l'est. Les bibliothèques réseau recopient l'URL appelée dans leurs messages
d'erreur — `Max retries exceeded with url: /fcm/send/cXXXX…` — et GitHub ne
masque que la valeur *exacte* d'un secret, pas un fragment extrait du JSON
qui l'entoure. Une simple panne réseau publiait donc l'endpoint en clair.
`feed_store.masquer_urls()` retire l'URL complète **et son chemin seul**
(urllib3 n'affiche souvent que le chemin) avant tout affichage ; l'hôte est
conservé, il aide au diagnostic et n'identifie personne. Le webhook Discord
est un secret exactement de la même nature — qui le possède peut publier sur
le salon — et passe par le même filtre, d'où la fonction commune dans
`feed_store` plutôt qu'une copie dans chaque module.

**Abonnements expirés.** Quand un navigateur renouvelle son abonnement, le
service de push répond 404 ou 410. Le robot le signale explicitement dans
les logs du run : il faut alors retirer l'ancienne entrée du secret et
refaire l'abonnement depuis l'app.

**Support.** Complet sur Android. Sur iPhone, l'app doit être installée sur
l'écran d'accueil et le support y est plus restreint.

### Rien n'arrivait quand le téléphone était verrouillé

Signalé le 16/09/2026 : les notifications passaient écran allumé, jamais
autrement. Défaut présent depuis l'ajout des push.

**`pywebpush` envoie `TTL: 0` quand on ne lui dit rien.** Ce n'est pas une
déduction, c'est écrit dans sa propre documentation, `pywebpush/__init__.py`
ligne 318 : *« The Time To Live in seconds for this message if the recipient
is not online. Defaults to "0", which discards the message immediately if the
recipient is unavailable. »* Et ligne 353, `headers["ttl"] = str(ttl or 0)`
s'applique à tous les envois.

Ce que `TTL: 0` veut dire dans la norme (RFC 8030 §5.2) : le service de push
tente la livraison **à cet instant précis** et, si l'appareil ne répond pas,
**jette le message**. Pas de file d'attente, pas de seconde tentative.

Un téléphone verrouillé depuis un moment n'est justement pas joignable :
Android suspend la connexion pour économiser la batterie (Doze). Le message
arrivait, ne trouvait personne, et disparaissait. Au déverrouillage il n'y
avait rien à rattraper — il n'existait plus.

**Deux durées, pas une.** Un récapitulatif est périmé au passage suivant :
au-delà d'une heure il annoncerait un compte que le passage d'après a déjà
corrigé, d'où TTL_RECAP = 3600 (constante retirée avec le push le 03/11/2026). Une annonce de Rockstar ne se périme pas de
la même façon et mérite d'arriver en retard plutôt que jamais, d'où
TTL_OFFICIEL = 86400 (idem).

**`Urgency` seulement pour Rockstar.** L'en-tête `Urgency` (RFC 8030 §5.3)
dit au service de push si le message vaut la peine de réveiller un appareil
endormi ; `pywebpush` n'en envoie aucun, donc il vaut `normal` par défaut.
Seules les annonces officielles partent en `high`. Tout marquer urgent est
exactement l'abus que les services de push finissent par sanctionner, et
transformerait le réglage en bruit de fond.

**Pourquoi le bouton « tester » restait vert.** Parce qu'on teste toujours
écran allumé — le seul cas où un `TTL: 0` passe. Le test empruntait un chemin
plus favorable que la vraie notification, donc il ne testait pas la vraie
notification. Il envoie désormais avec exactement les mêmes durée de vie et
urgence que le récapitulatif, et un contrôle l'exige.

**Confirmé sur l'appareil, le 16/09/2026.** Téléphone laissé verrouillé
longtemps : la notification était là au déverrouillage. C'est la seule preuve
qui compte ici, et elle ne pouvait pas venir des tests. Ceux-ci vérifient que
`ttl` et `Urgency` sont bien transmis à `pywebpush` — pas qu'un vrai service
de push, sur un vrai téléphone endormi, en fait ce que la norme annonce. Sans
ce relevé, la section ne dirait que « on a corrigé ce qu'on croyait être la
cause » ; avec lui, elle dit que c'était la bonne.

**Ce que cette correction ne peut pas réparer.** L'optimisation de batterie
appliquée au navigateur, le mode « Ne pas déranger » et les réglages du canal
de notification sont côté téléphone. Le code peut faire en sorte que le
message attende ; il ne peut pas obtenir le droit de s'afficher.

**Et ce qui n'était pas un défaut.** Entre minuit et 5h heure de Paris, seules
les annonces officielles notifient — c'est la pause nocturne, voulue. Un test
nocturne resté silencieux ne prouvait rien.

## Une seconde de coupure devenait « backend inaccessible »

Signalé le 17/09/2026, capture à l'appui : l'app affichait **MODE DIRECT** et
ne voyait plus le backend. L'hypothèse de départ — « `feed.json` est devenu
trop gros pour GitHub Pages » — était fausse, et c'est la façon dont elle a
été écartée qui vaut d'être notée.

### Trois mesures contre une intuition

**La limite de Pages est de 1 Go pour tout le site.** Le site fait 3,4 Mo.
2,8 Mo pour un fichier n'approche rien.

**Le message aurait été différent.** Le code fait
`throw new Error("HTTP " + res.status)` : un refus du serveur s'écrirait
« HTTP 404 ». Le journal disait « Failed to fetch » — une requête qui n'est
jamais partie.

**Le chronomètre a tranché.** Les quatre lignes du journal portaient la même
seconde, **22:26:43**. Un fichier trop lourd aurait mis plusieurs secondes à
échouer. Un échec instantané ne parle pas de taille, il parle de réseau.

Et l'app, rejouée dans un vrai Chromium avec ce `feed.json` de 2,8 Mo :
300 articles lus, 300 affichés, zéro erreur.

### Le vrai défaut, dans un commentaire trop confiant

La lecture tente d'abord `feed-recent.json` (332 Ko) et ne prend
`feed.json` (2,8 Mo) qu'en repli. Le journal montrait le **gros** fichier.

La tentative sur le fichier allégé était enveloppée dans un `try/catch`
annoté « pas de fichier allégé ». Ce commentaire disait la seule cause
d'échec que son auteur avait en tête — le fichier absent, sur un backend
d'une version antérieure. **Une coupure réseau tombe dans le même `catch`**,
et l'app allait alors réclamer huit fois plus de données sur la connexion qui
venait précisément de flancher.

Les deux échecs se ressemblent dans le code et n'ont rien à voir :

| ce qui se passe | bon repli |
|---|---|
| le serveur répond **404** | le fichier complet — il n'y a pas d'allégé |
| la requête **n'arrive pas** | surtout pas le fichier complet |

Désormais les deux sont distingués. Sur une panne réseau, le fichier allégé
est **retenté une fois** après 1,2 s ; si ça échoue encore, l'échec remonte et
le mode direct prend la main — au lieu d'aller chercher 2,8 Mo pour rien.

### Un délai maximal, et un vrai

Aucune des deux lectures n'était bornée : une connexion qui répond au ralenti
laissait l'app suspendue sans fin. Elles passent maintenant par un
`AbortController` à **15 s**.

`AbortController` et pas une course de promesses : lui **annule** la requête.
Une course rendrait la main au bout du délai mais laisserait le téléchargement
se poursuivre en arrière-plan, sur la connexion qu'on cherche justement à
ménager.

### Ce que les contrôles voient maintenant

**Six contrôles rendus**, qui fabriquent la panne avec `page.route()` — donc
sans le moindre accès réseau, et parfaitement déterministes :

| scénario | attendu |
|---|---|
| nominal | seul le fichier allégé est demandé |
| coupure réseau | l'allégé est retenté une fois, le complet **jamais** demandé |
| 404 sur l'allégé | on passe bien au complet, 3145 articles chargés |

L'ancien code a été remis en place pour vérifier qu'ils le prennent : sur la
coupure, il réclamait bien `feed.json`. **Huit contrôles de lecture** s'y
ajoutent dans `test_pipeline.py` — dont un qui interdit le retour de la phrase
« pas de fichier allégé » sur ce `catch`.

Celui-là a d'abord échoué sur sa propre documentation, le commentaire qui
explique le défaut citant forcément la phrase interdite. Même piège que le
16/09 avec `|| ""`, même correctif : retirer les commentaires avant de
chercher.

### Ce qui n'était pas un défaut

**La pointe du 17/09.** Le fil a pris 227 articles en dix heures, contre 67 par
jour d'habitude. Ce n'est pas la déduplication qui a lâché : **222 des 230
nouveaux liens sont datés du 17/09**, de la vraie actualité — Rockstar a
annoncé *GTA 6: The Album*. La moyenne des sept jours pleins est de
**74/jour**, à peine au-dessus de l'estimation de l'audit, et le plafond reste
à environ huit mois. La déduplication a d'ailleurs fusionné 18 articles ce
jour-là, et ne laisse que 7 paires proches sur 26 000 comparaisons.

**Les « 0 source(s) active(s) »** du journal. Elles avaient été désactivées à
la main, pour une capture d'écran plus lisible. Le mode direct fonctionne.

### Le coupable était un DNS privé, et le journal ne le disait pas

Résolu le 18/09/2026. Après deux jours de recherche côté serveur, la cause
était sur le téléphone : un **DNS privé** bloquait `github.io`. Mis en liste
blanche, tout est reparti.

**Trois hypothèses côté serveur, toutes fausses, toutes écartées par le même
détail.** Fichier trop gros pour Pages, quota dépassé, bridage : elles ont un
point commun, le serveur *répond*. Il répond « non », mais il répond — avec un
code. Et l'app écrit ce code, puisqu'elle fait
`throw new Error("HTTP " + res.status)`.

Le journal disait **« Failed to fetch »**. Pas de code : la requête n'a jamais
atteint le serveur. L'échec est en dessous du niveau HTTP. Aucun quota, aucune
limite de taille, aucun bridage ne peut produire ça.

Deux mesures l'ont confirmé avant qu'on regarde ailleurs :

| mesure | résultat |
|---|---|
| Sonde depuis un runner GitHub | **HTTP 200** sur `feed.json`, `feed-recent.json` et `index.html` |
| Bande passante consommée | **2,2 Go/mois** au pire, pour une limite indicative de 100 Go |

**Et un détail rétrospectivement parlant.** Pages avait déployé la correction
de la veille à 08h33min36s ; la capture du symptôme date de 08h34min57s, et
montrait pourtant l'ancien code. Ce n'était pas un hasard : le service worker
sert le squelette **réseau d'abord, cache en secours**. L'app tournait sur la
version en cache *parce que* github.io était injoignable. Elle avait l'air
parfaitement vivante — servie par le téléphone, pas par le serveur.

**Le journal le dit maintenant.** Quand l'échec ne porte pas de code HTTP,
l'app ajoute une ligne : *la requête n'a pas atteint le serveur, regarde du
côté DNS privé, VPN ou bloqueur de pub*. `github.io` figure sur certaines
listes de blocage parce qu'il héberge aussi des pages de phishing. Cette ligne
fait dire à l'app ce qu'il a fallu deux jours pour déduire.

### 300 « nouveaux » par heure pour 2 articles réels

Signalé le 22/09/2026, capture Discord à l'appui : une notification par heure
annonçant *« 301 nouveaux articles GTA 6 »*, *« 298 »*, *« 296 »*… et **1887**
au récapitulatif du matin. Le rythme réel est de 74 par **jour**.

**Régression introduite quatre jours plus tôt, par l'abaissement du plafond.**
Les chiffres la datent à l'heure près :

| | articles | durée | « nouveaux » annoncés |
|---|---|---|---|
| 18/09 06h02, avant le plafond | 3202 | 92 s | **2** |
| 18/09 11h43, après | 1500 | 134 s | **259** |

**Deux fenêtres qui ne se parlaient pas.** Le plafond de 1500 couvre environ
dix-sept jours ; `MAX_ARTICLE_AGE_DAYS` en accepte quarante-cinq à l'entrée.
Chaque passage réabsorbait donc les articles de 17 à 45 jours que les flux
resservent — absents de l'historique élagué, ils passaient pour neufs — puis
`cap_items` les rejetait aussitôt.

Mesuré sur deux passages consécutifs : **2 articles réellement entrés,
293 annoncés**. Le fichier n'a jamais été faux ; c'est le compte qui l'était,
parce qu'il était arrêté avant le plafond.

**Le correctif est un ordre, pas une règle de plus.** Le plafonnement passe
maintenant AVANT tout ce qui exploite `newly_added`, et les articles entrés
puis élagués dans le même passage sont retirés des nouveautés — et des
compteurs par source, sinon la somme par source contredirait le total.

Ce qui se répare en partie du même coup : `fetch_missing_images`
téléchargeait les miniatures des 270 articles déjà condamnés.

**Une estimation corrigée par la mesure.** Cette section annonçait d'abord
« 45 secondes par passage » et « la durée revient à son niveau d'avant ».
Les deux étaient faux, et c'est le premier passage en production qui l'a dit :
**142 s → 116 s, soit 26 secondes**, et non un retour aux 92 s d'avant le
plafond. L'écart s'explique — le correctif retire le TÉLÉCHARGEMENT des
miniatures, pas la réabsorption elle-même : décoder et dédupliquer ces
articles coûte toujours la vingtaine de secondes qui reste.

Ces 24 secondes n'ont volontairement pas été poursuivies. Le dépôt est public
donc les minutes GitHub Actions sont gratuites, et le délai médian qui sépare
d'un article est de 54 minutes dont 47 de cadence : gagner 24 secondes
là-dessus ne se voit pas. Les deux façons de le faire ont chacune un défaut —
un `MAX_ARTICLE_AGE_DAYS` fixe redeviendrait faux au premier changement de
volume, et déduire le plancher de l'historique toucherait le filtre d'entrée,
l'endroit où une erreur ne se voit pas puisqu'on ne remarque pas un article
qui n'est jamais arrivé.

**L'invariant, désormais tenu par un test :** on n'annonce jamais ce qu'on n'a
pas gardé. Quatre contrôles vérifient l'ORDRE des étapes — plafond, puis
réconciliation, puis miniatures, actus majeures et compte publié — parce que
c'est l'ordre, et non la logique, qui était faux.

**Confirmé en production le 22/09/2026.** Premier passage après la fusion :
`new_this_run` annonce 0, et 0 lien est réellement entré — ils coïncident pour
la première fois. Le journal du robot dit `[discord] aucun nouvel article à
annoncer` et `[push] aucun nouvel article à annoncer` : avant, ce même passage
aurait envoyé « ~270 nouveaux articles » sur les deux canaux.

### La vignette ouvre l'article

Demandé le 22/09/2026. C'est la plus grande zone de la carte, et ne rien faire
au clic la faisait passer pour décorative : il fallait viser le titre.

**Le piège n'était pas de poser le lien, mais de ne pas en créer un second.**
L'image est en `alt=""`. Une ancre focalisable autour d'elle serait un lien
**sans intitulé** vers la même page que le titre : un lecteur d'écran
annoncerait « lien » et rien d'autre, et le clavier gagnerait un arrêt inutile
par carte. D'où `aria-hidden="true"` et `tabindex="-1"` — la souris et le
doigt gagnent la cible, le clavier garde le seul lien qui se nomme.

**`display:contents` sur l'enveloppe.** Sans lui, l'ancre deviendrait l'élément
flex de `.card-top` et emporterait `align-self:stretch`, les marges négatives
et toutes les surcharges du mode compact : il aurait fallu recopier
`.card-thumb` sur deux sélecteurs, qui auraient divergé au premier ajustement.
`display:contents` retire la boîte, pas l'élément — le clic fonctionne, la
géométrie ne bouge pas. Un contrôle mesure le ratio 16/9 pour l'exiger.

Sept contrôles rendus : l'image est dans un lien, il mène au même article que
le titre, il est hors de l'arbre d'accessibilité, **la carte garde un seul
lien focalisable**, la géométrie est intacte, le clic ouvre l'onglet, et
l'article est marqué comme lu.

## Récapitulatif hebdomadaire — supprimé le 15/09/2026

Un message Discord partait le dimanche soir avec les sujets les plus repris
des sept derniers jours, classés par nombre de rédactions les ayant couverts.

**Il a été retiré parce qu'il ne servait plus.** Les notifications push
natives annoncent chaque article au moment où il paraît : le dimanche soir,
la semaine avait déjà été lue article par article. Restait un message, sur
Discord — le canal que ce projet considère lui-même comme le plus faible,
puisque c'est précisément pour ça que les push ont été construites (« taper
une notification Discord ouvre Discord, jamais l'article »).

Le seul apport propre du récapitulatif était son classement par nombre de
rédactions. L'app le fait déjà en direct, avec le badge « N SOURCES » et le
marqueur « actu majeure ».

**À ne pas confondre avec le récapitulatif du matin**, qui reste en place et
qui, lui, est indispensable : c'est celui qui rattrape la pause nocturne
(`attente_recap` dans `feed.json`, `libelle_recap()` dans `feed_store.py`).
Les deux portaient le même mot et n'ont jamais partagé une ligne de code —
`weekly_digest.py` n'était importé par rien d'autre que ses propres tests,
ce qui a été vérifié avant de le supprimer.

Sont partis avec lui : `weekly_digest.py`, `.github/workflows/weekly-digest.yml`
et ses 16 vérifications. Le test qui vérifiait qu'il épinglait ses
dépendances, lui, **est resté** — mais renommé
`test_les_workflows_epinglent_leurs_dependances` : la règle qu'il portait
vaut pour les trois workflows restants et ne dépend plus du cas qui l'avait
révélée.

**Un défaut ouvert s'est refermé avec lui.** Le récapitulatif était déclenché
par le `schedule` de GitHub, best-effort : programmé à 20h00, il partait en
réalité à **22h30, 22h10 et 22h46** les trois derniers dimanches. Le remède
était prêt — le workflow acceptait déjà un `repository_dispatch`, il ne
manquait qu'une tâche dans cron-job.org. Supprimer le récapitulatif a réglé
la question autrement, et sans rien à configurer : pas de tâche à ajouter,
pas de tâche à retirer, cron-job.org n'en a jamais eu pour lui.

## Alerte quand une source tombe

`sources_health` savait déjà repérer un flux mort, mais cette information
n'allait nulle part : il fallait ouvrir le site pour la voir. Or une source
morte se manifeste précisément les jours où rien n'arrive — donc où aucun
récapitulatif ne part.

Le robot chronomètre donc **depuis quand** chaque source ne renvoie plus la
moindre entrée brute (`sources_silence` dans `feed.json`, faute d'autre
stockage persistant) et envoie un message Discord **au moment où l'état
bascule** :

```
🔴 VG247 ne renvoie plus rien depuis 12 h.
🟢 VG247 est revenue.
```

- **`DEAD_SOURCE_HOURS = 12`** — en HEURES, pas en passages. Un passage n'est
  pas une unité de temps : l'écart entre deux va d'une heure à près de cinq
  selon que GitHub honore ou abandonne son exécution planifiée, donc
  « depuis 6 passages » ne disait rien d'exploitable.

  **Descendu de 24 à 12 le 07/10/2026.** Les 630 versions de `feed.json` ont
  été rejouées : 319 pannes terminées en 21 jours, et **la plus longue dure
  8 h 30**. Aucune n'a jamais atteint 12 h, et encore moins 24. Le seuil de
  24 h ne pouvait donc pas se déclencher — c'était un réveil débranché. À
  12 h il sonnera la première fois qu'un flux dépassera tout ce qu'on a vu,
  ce qui est exactement sa raison d'être. À revoir après le 19 novembre :
  les serveurs des rédactions ne connaîtront pas la charge de septembre.

  *(Ce README a documenté une constante DEAD_SOURCE_RUNS valant 6 jusqu'au
  04/09/2026 — elle n'a jamais existé dans le code. Repérée en comparant une
  à une toutes les constantes citées ici aux valeurs réelles ; un test le
  fait désormais à chaque commit.)*
- **`REPRISE_CONFIRMEE = 2`** — le chronomètre ne repart à zéro qu'après deux
  passages réussis d'affilée. Une source qui alterne réussite et échec garde
  donc son chronomètre en marche, là où une seule réussite la rendrait
  invisible pour toujours.
- **Une alerte par bascule, jamais par passage.** Sans ça, une panne d'une
  journée produirait 48 messages identiques.
- Un flux qui répond `304` est vivant et n'entre pas dans le comptage ; une
  source « tarie » (elle répond, mais l'actualité est calme) non plus.
- Seules les sources en difficulté sont conservées dans `sources_silence` :
  inutile d'écrire 35 zéros dans `feed.json` à chaque passage.

### Retirer une source, et ce qu'elle laisse derrière elle

**VG247 et Xbox Wire sont parties le 15/09/2026**, après trois mesures
concordantes et non pas sur une impression.

| | entrées par passage | articles retenus, depuis l'ajout | dernier |
|---|---|---|---|
| VG247 | 100 | 8 | 26/07/2024 (781 j) |
| Xbox Wire | 6 | **0** | jamais |

Les deux flux **répondaient**. Ce n'était pas une panne, et c'est ce qui rend
le cas intéressant : ce sont des recherches Google News restreintes à un
domaine, et une recherche `site:` classe par **pertinence, pas par date**.
Elle ressert donc indéfiniment la couverture *historique* du média. Le
garde-fou `MAX_ARTICLE_AGE_DAYS` les écartait à chaque passage, correctement.
Le verdict `tarie` était juste : le flux marche, le site ne publie pas sur le
sujet.

Xbox Wire est le fil d'annonces de Microsoft — s'il parle de GTA 6 un jour,
Pure Xbox, TrueAchievements et les deux Google News l'auront relayé dans
l'heure. La redondance était déjà là.

**Ars Technica a d'abord été gardée, puis retirée le jour même.** Le pari
défendu ici était qu'un site tech généraliste écrirait sur GTA 6 le jour d'un
sujet sécurité ou industrie. Il tenait, mais il restait un pari — contre un
fait mesuré : **zéro article depuis l'ajout**. Entre les deux, Antoni a
tranché pour le fait. Et la couverture « industrie » est de toute façon
tenue : The Verge, Engadget, Tom's Hardware, Take-Two IR et le fil de Jason
Schreier sont là pour ça, avec un historique, eux.

**Le piège : retirer la source n'enlève pas ses articles.** La fusion
conserve tout ce qui est déjà stocké — c'est même son unique travail, et le
garde-fou qui refuse une fusion vide existe pour ça. Les 8 articles VG247,
datés de 2022 à 2024, seraient donc restés dans le flux sous un nom qui
n'existe plus nulle part dans le code.

Ce sont les pires à débusquer : vieux, donc tout en bas du tri par date, donc
invisibles à l'usage. Rien ne les signale. Ils ont d'ailleurs une origine
précise — ce sont exactement les 8 archives remontées le 29/08/2026 par la
recherche `site:` avant que le garde-fou d'âge n'existe. La fuite avait été
bouchée le jour même ; ce qui était déjà entré n'avait jamais été retiré.

**Dix-huit vérifications** verrouillent maintenant l'ensemble, et elles ne
regardent pas la liste des sources mais le flux produit : aucun article ne
peut venir d'une source absente de `FEEDS` ; aucun des cinq journaux de santé
(`sources_health`, `sources_silence`, `sources_entries_history`,
`sources_declining`, `feed_http_state`) ne peut parler d'une source qui
n'existe plus — sinon le bandeau compterait éternellement une ligne tarie
pour une source qu'il n'interroge plus ; et les compteurs annoncés doivent
valoir ce qu'il y a réellement.

**Dix-huit et non neuf, parce qu'il y a deux fichiers.** `feed-recent.json`
est l'extrait de 300 articles que l'app télécharge **en premier** — ne
verrouiller que `feed.json` laissait hors de portée le seul fichier
réellement lu au démarrage. Le trou s'est vu le jour même, en résolvant le
conflit du retrait : l'extrait annonçait encore 50 sources et 2 580 articles
pendant que le fichier complet en annonçait 48 et 2 572.

Un piège dans le piège : dans l'extrait, `total_articles` et `hot_count`
décrivent le **flux entier**, pas les 300 lignes présentes — c'est bien
« 2 572 articles » que doit afficher le bandeau. Les recalculer depuis
l'extrait donne 300 et 0, deux valeurs fausses. Le test les compare donc au
fichier complet, jamais à `len(items)`. J'ai fait l'erreur avant de l'écrire.

Éprouvé sur l'état d'avant la purge, fichier par fichier : quatre
vérifications tombent sur `feed.json` en nommant `{'VG247': 8}` et
`['vg247', 'xboxwire']`, quatre autres sur `feed-recent.json`.

**Le même comptage révélait 32 autres articles** antérieurs au garde-fou et
venant de sources qui n'ont pas le droit de garder leurs archives —
RockstarINTEL de mars 2026, GTA6 Times de juin, des annonces de précommande.
Contrairement aux 8 de VG247, ceux-là étaient du contenu réel et récent au
moment de leur import : les jeter était une décision de fond, pas un
nettoyage. Elle a été prise le soir même — voir ci-dessous.

### Doubler une source au lieu de la remplacer

Troisième liste de candidates soumise le 15/09/2026, 50 adresses, cette fois
avec les URL de flux. Douze sondées, **trois retenues** — et la décision
intéressante n'est pas laquelle, c'est **comment**.

| candidate | entrées | dont GTA 6 | plus récente |
|---|---|---|---|
| Journal du Geek (tag natif) | 30 | **27** | le jour même |
| Frandroid (tag natif) | 15 | **14** | 5 j |
| Reddit — recherche r/GamingLeaksAndRumours | 25 | **12** | 11 j |

**Les deux premières existaient déjà**, mais par une recherche Google News.
Ces flux-ci sont les flux natifs des mêmes médias, restreints au tag
`gta-6`. Bien plus denses. La tentation était de remplacer.

**Elles ont été AJOUTÉES, pas substituées, et c'est le point.** Un flux par
tag dépend du balisage du média : si un journaliste oublie le tag, l'article
n'existe pas pour le robot — et **rien ne le signale**. La source a
simplement l'air calme. C'est le pire type de panne : silencieuse et
indétectable après coup. Le tri via Google News, lui, ne dépend pas de leur
rigueur.

Deux requêtes de plus sur un passage de 50 secondes contre le risque de
perdre un article sans le savoir : pour une veille dont le but est de ne rien
rater, l'asymétrie tranche seule. La déduplication par lien fait le ménage,
et dans une semaine on saura, en comparant, si l'un des deux attrape ce que
l'autre manque.

**La recherche Reddit, et la nuance qui change tout.** Reddit avait été
écarté deux fois dans la journée, à raison : `/r/GTA6/new/.rss` déverse les
mèmes du subreddit à la journée. Mais `search.rss` sur
r/GamingLeaksAndRumours est une **recherche** filtrée sur « GTA 6 », et ce
qu'elle remonte est du suivi de fuites — *« GTA 6 Leaks Could Be Over As
Cyberleek Withdraws $250,000 »*, *« GTA 6 Will Be 30FPS at Launch »*. C'est
le seul angle leak-tracking de toute la liste, et le seul moyen propre
d'atteindre Reddit. Écarter une plateforme entière sur la foi d'une seule de
ses adresses était une erreur de raccourci.

**Le Rockstar Newswire natif, lui, a été écarté — et le README avait prévenu.**
Les deux adresses (`rockstargames.com/newswire.rss` et sa version FR)
répondent **HTTP 500**, pas 404. Or c'est exactement le piège consigné au
30/08 : six adresses candidates sur ce domaine avaient toutes renvoyé 500,
**y compris une inventée de toutes pièces**. Ce serveur répond 500 là où un
autre répondrait 404, donc **un 500 n'y prouve rien**. Les deux sources
officielles restent sur Google News : moins élégant, mais éprouvé depuis
trois semaines.

Écartées aussi, mesures à l'appui : Take-Two press-releases (pas un flux),
Gamergen tag (pas un flux), Neowin (403), Attack of the Fanboy et
GamesIndustry tag `take-two` (404 — tags inventés, les sites ne déclarent que
des flux génériques), Rockstar Universe (10 entrées, 0 retenue, 7 archives),
et PlayStation Blog FR — flux **valide mais totalement vide**, le tag existe
et personne n'a jamais rien publié dessous.

### Cinquante noms proposés, une seule source retenue

Le 15/09/2026 au soir, une liste de « 50 sources spécialisées pour ne rien
rater sur GTA 6 » a été soumise au projet. Elle avait tout d'une liste
exhaustive. Passée au crible, il en est sorti **une** source.

**Vingt-quatre y étaient déjà**, dont les quatre officielles au complet. Et
l'inverse valait aussi : la liste ignorait **26 sources de `FEEDS`** —
GTA BOOM, GTA6 Times, RockstarINTEL, RockstarMag, VGTimes, PCGamesN, les deux
Google News… Ce n'était pas une liste plus complète, c'était une liste
différente et plus courte.

**Onze étaient hors de portée par construction.** Le robot lit du RSS ; X
(Twitter) n'en sert plus depuis 2023, Discord n'en a jamais eu, GTAForums
bloque les robots — c'est déjà documenté ici. Aucune insistance ne changera
ça. Reddit fait exception (`/r/GTA6/.rss` existe), mais c'est un fil de mèmes
et de théories : du bruit à la journée.

**Les dix restantes ont été sondées.** Une seule a tenu.

| candidate | entrées | dont GTA 6 | verdict |
|---|---|---|---|
| **GamesIndustry.biz** | 100 | **2** | retenue, la plus récente du jour |
| MP1st | 20 | 0 | flux vivant, rien sur GTA 6 |
| Digital Foundry | 100 | 0 | c'est la rubrique *tech* d'Eurogamer, déjà présente |
| Tez2 (Google News) | 50 | 0 | voir ci-dessous |
| GTA6Guide, GrandTheftAuto5.fr, Les Numériques, PhonAndroid | — | — | **aucun flux RSS** |
| GTANF | — | — | flux déclaré mais mal formé (`undefined entity`) |
| GTA6France | 10 | 10 | voir ci-dessous |

**Le piège du pseudonyme.** L'idée semblait excellente : ce dépôt suit déjà
**Jason Schreier** par une recherche Google News sur son nom, donc pourquoi
pas **Tez2**, l'insider Rockstar le plus respecté ? Deux requêtes testées,
stricte puis large : 50 entrées chacune, **zéro retenue**, dont 15 à 22
archives de plus de 45 jours. La raison tient à une différence qui ne saute
pas aux yeux — « Jason Schreier » est un nom de journaliste qui figure **dans
les titres**, « Tez2 » est un pseudonyme cité **dans le corps du texte**.
Google News n'en fait pas un sujet. Le pattern ne se transpose pas d'un nom
à l'autre.

**Et le piège inverse : 100 % de pertinence comme signal d'alarme.**
GTA6France affiche le meilleur score de la journée — 10 entrées, 10 retenues,
la plus récente de la veille. Sauf que ses titres sont :

> *Guide : comment semer la police et réduire la heat dans GTA 6*
> *Guide : comment changer entre Jason et Lucia dans GTA 6 ?*

Des guides de jeu pour un jeu qui **n'est pas sorti**. Personne n'y a joué.
Ce ne peut être que du remplissage écrit pour le référencement. Le filtre par
mots-clés ne pouvait pas le voir : il compte les mots, pas la valeur. Un taux
de rétention parfait sur un site inconnu mérite d'être regardé de plus près,
pas célébré.

### Les 33 vieux articles, et pourquoi aucun test ne les remplace

Décision d'Antoni, 15/09/2026 : purger tout article de plus de
`MAX_ARTICLE_AGE_DAYS` (45 j) venant d'une source sans `garder_les_archives`.
**33 partis** (32 le matin, un de plus ayant franchi la ligne dans la
journée), de 46 à 313 jours. 2 586 → 2 553 articles.

**Un seul était marqué `official`** et il a été vérifié avant d'être jeté :
« Grand Theft Auto VI Pre-Orders Begin on June 25 », arrivé par Google News.
C'est un **relais** d'une annonce que Rockstar porte elle-même sur ses fils
archivés — en anglais (*Pre-Order Grand Theft Auto VI on June 25*), en
français (*Précommandez Grand Theft Auto VI le 25 juin*) et chez Take-Two
(*Rockstar Games Announces Pre-Orders*). Les trois sont conservées, elles
appartiennent à des sources à archives. Rien ne s'est perdu. Aucun article
« actu majeure » n'était concerné.

**Et aucun test ne verrouille ce nettoyage, délibérément.** La règle évidente
— « aucun article de plus de 45 jours » — serait un piège : les articles
vieillissent tout seuls. Celui qui entre aujourd'hui à 0 jour en aura 46 dans
un mois et demi, et ferait échouer la suite sans qu'aucun défaut n'existe. Un
test qui tombe au rouge par le seul passage du temps est pire qu'absent : on
finit par le débrancher, et on débranche ce qu'il protégeait avec lui.

La variante « rien d'antérieur au premier passage du robot » a été examinée et
écartée pour la même raison : un article vieux de 45 jours à son import est
légitime, et sa date peut déjà tomber avant cette borne.

**Conséquence assumée : le fil dérivera de nouveau.** C'est un nettoyage
ponctuel, pas un mécanisme. Le seul remède durable serait que le robot élague
à l'écriture, ce qui est un changement de conception — et pas ce qui a été
demandé.

### Trois sources retirées, trois ajoutées — et la sonde entre les deux

Le 15/09/2026, la liste passe de 50 à 47 puis revient à 50, mais ce n'est pas
un aller-retour : ce qui est entré n'a rien à voir avec ce qui est sorti.

**Ce qui est sorti** : VG247, Xbox Wire, Ars Technica — trois recherches
Google News `site:domaine`, zéro ou presque zéro article retenu depuis leur
ajout. **Ce qui est entré** : trois **flux RSS natifs**.

| entrée | flux | entrées | dont GTA 6 | plus récente |
|---|---|---|---|---|
| Rockstar Actu 🇫🇷 | `rockstaractu.com/feed/` | 20 | **9** | 11 j |
| TweakTown 🇬🇧 | `/feeds/news-mf.xml` | 15 | 2 | le jour même |
| Dexerto FR 🇫🇷 | `/feed/` | 50 | 2 | 4 j |

**Natif plutôt que Google News, et c'est tout le sujet.** Une recherche
`site:` classe par PERTINENCE : elle ressert indéfiniment la couverture
historique d'un média, que `MAX_ARTICLE_AGE_DAYS` écarte à chaque passage —
d'où trois sources éternellement « taries ». Un flux natif est
chronologique : quand le site publie, l'article arrive en tête, point. C'est
la leçon de VG247 appliquée à l'endroit, pas seulement constatée.

Neuf sur vingt pour Rockstar Actu, le meilleur ratio de toute la liste. C'est
un média 100 % Rockstar, comme RockstarMag — il n'y en avait qu'un seul en
français, pour un sujet qui est le cœur de cette veille.

**Rien n'a été ajouté sans sonde.** Les neuf candidates ont été passées au
workflow `sonde.yml`, depuis un runner GitHub, avec le même agent utilisateur
et le même filtre que le robot. Trois tours, vingt adresses. Écartées faute
de flux : **Millenium** (404), **GTABase** (404), **Leonidaverse** (aucun flux
déclaré, même en suivant sa redirection) — inexploitables, quelle que soit
leur qualité éditoriale. **Clubic** a un flux valide mais zéro entrée GTA 6
sur ses 50 dernières ; écartée pour l'instant, à revoir, car son flux étant
chronologique un article y arriverait normalement.

La sonde a aussi servi à trouver les adresses elles-mêmes : passer la page
d'accueil suffit, elle lit les `<link rel="alternate">` de la page et
annonce les flux déclarés. C'est ainsi que les adresses de Clubic et de
TweakTown sont sorties — aucune n'a été devinée.

**Ce qu'elles ont réellement produit, trois passages plus tard.** La sonde
annonce ce qu'un flux contient ; elle ne dit pas ce qu'il APPORTE, parce que
la déduplication passe après elle. Mesuré le 15/09/2026 à 15h01 :

| source | entrées reçues | articles en propre | en renfort | liens vers son domaine |
|---|---|---|---|---|
| Rockstar Actu | 20 | **7** | 0 | 8 |
| TweakTown | 15 | 0 | **2** | 21 |
| Dexerto FR | 50 | 0 | 0 | 9 |

Trois résultats, trois lectures différentes, et c'est la troisième colonne
qui les sépare :

- **Rockstar Actu apporte du neuf.** Sept articles sous son propre nom, et
  chacun ne compte qu'UNE source — donc aucun des 49 autres flux ne les
  avait. C'est exactement le trou visé : de la couverture GTA francophone
  que personne d'autre ne portait.
- **TweakTown confirme.** Ses deux articles existaient déjà, apportés par un
  autre média ; ils ont été fusionnés et comptent désormais **deux
  rédactions** au lieu d'une. Ce n'est pas rien — c'est ce compte qui pilote
  le badge « N SOURCES » et le marqueur « actu majeure ».
- **Dexerto FR n'a rien apporté**, et le verdict `tarie` est exact. Mais neuf
  articles du fil pointent déjà vers dexerto.fr : son contenu arrive, sous le
  nom de Google News qui la double systématiquement. À surveiller — si elle
  reste à zéro, elle ne sert qu'à payer une requête par passage.

La dernière colonne est l'indicateur à retenir quand on juge une source : un
grand nombre de liens vers son domaine, apportés par d'AUTRES flux, signifie
que le sujet est déjà couvert et que la source ajoutée fera doublon. TweakTown
à 21 et Dexerto FR à 9 étaient prévisibles ; Rockstar Actu à 8, dont 7 qu'elle
a apportés elle-même, ne l'était pas.

**Et le premier ajout a cassé le test écrit le matin même.** `sources_count`
y était comparé à `len(FEEDS)` par égalité stricte. À l'ajout, les fichiers
annonçaient 47 pendant que `FEEDS` en déclarait 50 : parfaitement normal, le
robot n'avait pas encore tourné. L'égalité est devenue une **inégalité**, et
l'asymétrie est le fond du sujet — un fichier en RETARD sur `FEEDS` se
corrige tout seul au passage suivant, un fichier en AVANCE compte une source
qui n'existe plus et ne se corrige jamais. Seul le second est un défaut. Les
contrôles de fantômes, eux, n'ont pas bougé : ils nomment toujours la source
disparue et le fichier fautif.

### Éprouvé en conditions réelles, soirée du 09/09/2026

Quatre sources sont tombées le même soir, à une heure d'intervalle. Aucune
alerte n'est partie, et c'était le bon comportement.

| heure (Paris) | événement |
|---|---|
| 16h01 | **VGC** répond `403`. Chronomètre lancé. |
| 17h02 | VGC revient (`200`, 10 entrées). Au **même passage**, `Polygon`, `Game Rant` et `DualShockers` échouent. |
| 18h01 | les trois reviennent. |
| 18h51 | chronomètres effacés après 2 passages réussis d'affilée. |

L'erreur des trois, lue dans le journal, n'était pas un refus mais une
**connexion refermée sans réponse** — signature d'un filtre anti-robot, pas
d'une panne. Le robot avait déjà réessayé chacune sans requête conditionnelle,
et les deux tentatives ont échoué ; les 65 s du passage (contre 40 à 48
d'habitude) venaient de ces secondes tentatives, pas d'un réseau lent.

Trois domaines sans rapport — `polygon.com`, `gamerant.com`,
`dualshockers.com` — tombés à la même seconde, sur onze passages parfaits
suivis d'un seul à zéro : `10,10,10,10,10,10,10,10,10,10,10,0`.

**La tentation était de changer les URL.** C'est exactement ce qu'il ne fallait
pas faire : quatre sources qui fonctionnaient auraient été remplacées par des
inconnues, et le vrai problème aurait disparu tout seul entre-temps. La règle
« ne jamais deviner une URL de remplacement, elle doit venir d'une sonde ou
d'une ligne *redirigé vers* » a tenu.

Le seuil de 24 h a fait son travail : il a absorbé deux incidents d'un
passage chacun sans réveiller personne. C'est précisément ce pour quoi il vaut
24 h et non 6 passages.

**Exception assumée à la règle « un seul message Discord par passage ».**
Cette règle existe pour empêcher un message par *article*. Une alerte de
source est d'une autre nature, et surtout elle ne peut pas voyager dans le
récapitulatif, qui n'est pas envoyé quand il n'y a rien de neuf.

### Deux sites voisins, deux chemins opposés

Le 15/09/2026, quatre candidates sont sondées : GTA Base, MGG (Millenium),
Destructoid, Dexerto.com. **Trois entrent, et aucune par le même chemin.**
La liste passe de 54 à 57.

Premier tour, les pages d'accueil : les quatre rendent `PAS UN FLUX`, et la
découverte automatique ne trouve **aucun** `<link rel="alternate">`. Ce n'est
pas une panne, c'est l'époque : ces sites sont en React ou Next.js et ont
laissé tomber la balise d'auto-découverte que les navigateurs lisent depuis
vingt ans. Une page d'accueil muette ne prouve donc plus rien.

Second tour, chemins standards et repli Google News `site:` :

| candidate | flux natif | Google News `site:` | retenu |
|---|---|---|---|
| **Destructoid** | 200 — 30 entrées, **1** (0 j) | 100 entrées, **0** | le flux natif |
| **Dexerto.com** | 200 — 50 entrées, **1** (0 j) | 100 entrées, **6** (0 j) | Google News |
| **MGG (Millenium)** | 404 sur `/rss` et `/feed` | 100 entrées, **3** (4 j) | Google News |
| GTA Base | 404 sur `/feed/` et `/gta-6/news/feed/` | 100 entrées, 3 (2 j) | **écartée** |

**Destructoid et Dexerto se contredisent, et c'est le point.** Les deux sont
des sites de jeu vidéo anglophones de taille comparable, et pourtant le
chemin qui marche pour l'un est précisément celui qui échoue pour l'autre.
Destructoid n'existe que par son flux natif — Google News n'en ressort rien,
zéro sur cent entrées, alors que le flux sort un article GTA 6 du jour.
Dexerto, lui, n'existe que par Google News : son flux natif répond
parfaitement mais ne retient qu'un article sur cinquante, parce que c'est un
flux généraliste esport où GTA 6 se noie. Choisir un chemin par principe —
« le natif est toujours meilleur » — aurait perdu l'un des deux. Il n'y a pas
de règle, il n'y a que la mesure.

**Un 403 sur la page d'accueil ne condamne pas le site.** Destructoid répond
403 à un runner GitHub sur `destructoid.com`, et 200 sur
`destructoid.com/feed/`. Le pare-feu protège les pages, pas le flux. Conclure
« site bloqué » après le premier tour aurait fait perdre la seule source des
trois qu'aucun autre chemin ne peut atteindre.

**GTA Base a été écartée, et c'était la favorite.** Fansite Rockstar
historique, rubrique GTA 6 dédiée, exactement le profil de RockstarINTEL ou
GTA6 Times qui fonctionnent bien ici. Elle sort pourtant 3 résultats retenus,
et ce sont :

> *GTA 6 Cars & Vehicles Database: Full Confirmed List & Stats*
> *GTA 6 Map: Full Leonida Map, Vice City & All Locations*
> *GTA 6 Characters Guide: Main Protagonists & Full List*

Des pages de guide **permanentes**, re-datées à chaque mise à jour. Elles
remonteraient dans le fil comme des nouveautés alors qu'il ne s'est rien
passé. C'est le même piège que GTA6France plus haut, sous un meilleur
déguisement : là-bas des guides pour un jeu non sorti, ici des bases de
données qui vieillissent en restant au présent. Une réputation n'est pas une
mesure.

**L'indicateur de redondance a servi en amont.** Avant de sonder quoi que ce
soit, on compte combien de liens vers le domaine candidat arrivent **déjà**
dans `feed.json`, `extraSources` compris. Sur 2 594 articles : GTA Base 0,
Destructoid 0, Dexerto.com 0, millenium.org 3. Les quatre étaient de vrais
trous. C'est ce même comptage qui a fait écarter une douzaine d'autres noms
sans sonde — Notebookcheck (42 liens, dont 41 sur 30 jours), GamingBible (32),
Forbes (16), TechRadar (15) : ils arrivent déjà en abondance par les Google
News généralistes, les ajouter aurait coûté des requêtes pour rien.

**Et une nuée de faux candidats.** La recherche a fait remonter
`gta6.news`, `gtavice.net`, `gta6og.com`, `leonidaverse.com`, `gta6base.net`,
`wikigta6.com`, `gta6hub.fr`, `igrandtheftauto.com` — toutes annoncées « #1
source, mise à jour quotidienne », aucune avec de rédaction identifiable, et
l'une poussée par un **communiqué de presse payant** sur un site de bourse.
Elles n'ont pas été sondées : le tri s'arrête avant, sur ce que le site dit
de lui-même.

### Compter les articles exclusifs, pas les jours de silence

Le 15/09/2026 au soir, question posée au projet : chaque source a-t-elle un
meilleur chemin que celui qu'elle emprunte ? Les 57 ont été passées au
crible — l'équivalent Google News `site:` sondé pour les 32 sources en flux
natif, le flux natif sondé pour les 13 sources en Google News.

**La réponse est non, partout.** Et le chemin pour y arriver a d'abord été
faux.

#### La mesure trompeuse

Premier verdict, tiré en comparant le compteur `days_since_last_article` du
journal de santé à la fraîcheur rendue par la sonde : cinq sources
(Xboxygen, Numerama, Push Square, Pure Xbox, Gamergen) semblaient avoir un
flux natif **nettement plus frais** que leur Google News — 0 jour contre 8,
0 contre 6, 0 contre 7, 1 contre 11. De quoi conclure que Google News,
classant par pertinence et non par date, enterrait les articles récents
au-delà du centième résultat.

C'était faux, et la vérification tient en une ligne : l'article que la sonde
présentait comme un manque pour Numerama — *« PS5 Slim, FAT ou PS5 Pro :
laquelle acheter en 2026 avant GTA 6 ? »* — **était déjà dans le fil**,
apporté le jour même par Google News (FR).

`days_since_last_article` est indexé **par nom de source**. Quand l'article
d'IGN arrive par le flux large *Google News (EN)*, il est classé sous
« Google News (EN) ». Le compteur d'IGN reste donc vieux de 4 jours alors
qu'un article d'IGN du jour est dans le fichier. Ce compteur ne répond pas à
la question « rate-t-on les articles de ce site ? » ; il répond à « quand ce
flux précis a-t-il été le premier à rapporter quelque chose ? ». Les deux
sont sans rapport dès qu'une source généraliste couvre le même domaine.

Vérifié sur les cinq : le plus récent article déjà présent était à 0 j pour
numerama.com, 1 j pour xboxygen.com et gamergen.com, 5 j pour pushsquare.com
et 7 j pour purexbox.com — presque toujours via un Google News large. Doubler
ces cinq sources n'aurait ajouté que deux choses : la page-guide permanente
*« Carte GTA 6 : map interactive »* d'Xboxygen, et un article Rayman de
Pure Xbox retenu sur une mention de GTA 6 dans son corps de texte. La
proposition a été retirée avant d'écrire la moindre ligne de code.

#### La bonne mesure

Ce qu'il faut compter, c'est **combien d'articles disparaîtraient du fil si
on retirait la source** : les articles dont elle est la seule porteuse.
Sur 2 594 articles :

| source | exclusifs | dont 30 j |
|---|---|---|
| Google News (FR) | 628 | 628 |
| Google News (EN) | 514 | 512 |
| GTA 6 x Netflix | 234 | 231 |
| Rockstar Games (annonces) | 111 | 102 |
| GTA BOOM | 93 | 90 |
| VGTimes | 67 | 67 |
| Game Rant | 57 | 57 |
| IGN | 56 | 56 |
| RockstarINTEL | 54 | 46 |
| … | | |
| Journal du Geek (tag) | 3 | **0** |
| TweakTown · Dexerto FR · Frandroid (tag) | **0** | **0** |

Les deux Google News larges portent **46 % du fil à eux seuls** (1 142
articles sur 2 469 exclusifs). C'est la colonne vertébrale, et c'est
précisément pour ça qu'un `site:` posé par-dessus fait doublon : le
généraliste a déjà pris l'article.

#### Deux exceptions, qui confirment l'existant

- **RockstarINTEL** : sa recherche Google News `site:` ne rend **qu'un**
  article, vieux de 40 jours, là où son flux natif a apporté **54 articles
  exclusifs**. Google News n'indexe quasiment pas ce site.
- **PCGamesN** et **Rockstar Actu** : leur recherche `site:` rend **zéro**
  article retenu sur 100 entrées. Le flux natif est le seul chemin.

Dans les deux cas le transport en place est déjà le bon.

#### Le recouvrement est plus faible qu'il n'y paraît

**Seuls 135 articles sur 2 594 sont arrivés par plus d'une source.** La
déduplication par lien ne se déclenche presque jamais : chaque source
apporte ses propres URLs, et deux sites qui couvrent la même histoire
produisent deux liens différents, donc deux articles. L'argument « doubler
une source pour ne rien rater » en sort affaibli : ce qu'on gagne, ce n'est
pas un article manquant, c'est une deuxième version du même événement.

#### Ce qu'il reste à surveiller

Quatre sources sont à zéro article exclusif. Trois ont été ajoutées la
veille ou l'avant-veille (Dexerto FR, Frandroid (tag), Journal du Geek
(tag)) et TweakTown quelques heures plus tôt : trop tôt pour conclure. Le
calcul est à refaire dans quelques jours — celles toujours à zéro ne servent
à rien.

À l'inverse, quatre sources à faible volume sont **à garder malgré leurs
chiffres** : Take-Two IR (1 exclusif, flux trimestriel), Rockstar officiel
EN et FR (18 et 9), Jason Schreier (13, un seul sur 30 jours). Elles
rapportent peu, mais ce qu'elles rapportent est officiel ou de première
main. Le volume n'est pas la valeur.

### Six écritures du nom, dont deux acceptées les yeux ouverts

Le 15/09/2026 au soir, question posée : les requêtes Google News couvrent-elles
toutes les façons d'écrire le nom du jeu ? Non. Et l'écart était au pire
endroit.

**Les deux flux larges cherchaient `"GTA 6"` et rien d'autre**, alors que les
treize flux `site:` cherchaient déjà `("GTA 6" OR "Grand Theft Auto VI")`.
Or ce sont ces deux flux larges qui portent **46 % du fil**. Un article
intitulé *« Grand Theft Auto VI … »* ou *« GTA VI … »* — les formes que la
presse sérieuse et Rockstar emploient — ne leur parvenait pas. L'incohérence
datait du 29/08 et personne ne l'avait vue.

Distinction qui rend le problème invisible : **les 35 sources en flux natif
n'étaient pas concernées**. Leur flux arrive entier et c'est la liste des mots-clés
qui trie — or elle contient déjà `gta 6`, `gta6`, `gta vi`, `gtavi`,
`grand theft auto 6`, `grand theft auto vi`, `gta-6`, `gta_vi`… Chez Google
News au contraire, le tri se fait **avant nous** : ce que la requête ne demande
pas n'existe pas.

#### Ce que chaque écriture rapporte réellement

Chaque variante a été sondée **à l'exclusion des autres**, seule façon de
savoir ce qu'elle ajoute plutôt que ce qu'elle recoupe :

| écriture | EN | FR | total |
|---|---|---|---|
| `"GTA VI"` | 28 | 30 | **58** |
| `"Grand Theft Auto VI"` | 26 | 26 | **52** |
| `"Grand Theft Auto 6"` | 19 | 7 | **26** |
| `"GTA6"` attaché | 10 | 1 | 11 |
| `"GTAVI"` attaché | 0 | 0 | 0 |

#### Les deux dernières ont d'abord été écartées, puis remises

Sur ces chiffres, `"GTA6"` et `"GTAVI"` attachés avaient été retirés de la
formule. **Décision d'Antoni : les six y sont.** La mesure reste consignée
ici, parce qu'elle ne dit plus ce qu'il faut faire mais ce qu'on a accepté.

`"GTAVI"` attaché ne coûte rien d'autre qu'une requête un peu plus longue :
il n'avait rien rapporté, il ne rapportera probablement rien.

`"GTA6"` attaché, lui, porte un vrai risque, et il est identifié :

> *GTA6 $0.0002399 | Live GTA6 Price Chart Today, Swap on USDT — MEXC*
> *#gta6 — Xboxlive.fr*

**Une cryptomonnaie porte le nom du jeu.** Le fil en a d'ailleurs déjà parlé
(*« GTA 6 Leaker Is Making Millions on a Memecoin »*). Et le filtre par
mots-clés ne la rattrapera pas : la liste contient `gta6`, donc ces
articles passent. Si du cours de crypto apparaît dans le fil, c'est de là
qu'il vient, et c'est la formule qu'il faudra réduire — pas la liste de
mots-clés.

#### La formule retenue

```
("GTA 6" OR "GTA6" OR "GTA VI" OR "GTAVI" OR "Grand Theft Auto 6" OR "Grand Theft Auto VI")
```

Appliquée à **17 requêtes** : les deux flux larges, les douze `site:`,
`gta6-netflix`, `schreier`, et `rockstar-announce` — cette dernière portant
l'ancienne formule **dans l'ordre inverse**, qu'un remplacement global aurait
manquée.

**Et Reddit, oublié au premier passage.** Les dix-sept requêtes Google News
avaient été élargies, `reddit-leaks` était resté à `q=GTA 6` tout court. Le
test ne l'a pas vu parce qu'il ne regardait que Google News : il décrivait le
geste accompli, pas la règle. Mesuré avant correction, **12 articles retenus
sur 25** ; après, **23 sur 25**. Le subreddit de fuites écrit « GTA VI », pas
« GTA 6 » — *« 5th GTA VI clip has been leaked »*, *« 11th GTA VI leak is out
(nudist town) »*. Près de la moitié de cette source nous échappait. Le test
couvre désormais **toute source dont l'URL porte un paramètre de recherche**,
quel que soit le service. Soit **18 requêtes** au total.

**Deux sources restent volontairement sans filtre de jeu.** `rockstar-en` et
`rockstar-fr` interrogent `site:rockstargames.com` : tout ce qu'elles rendent
vient déjà de Rockstar. Y ajouter les écritures ne les élargirait pas, ça les
**rétrécirait** — on perdrait les articles du Newswire qui ne nomment pas le
jeu dans leur titre. C'est le seul endroit où ajouter une variante retire
quelque chose.

Gain attendu : **environ 147 articles** hors de portée jusque-là. Le nombre de
sources ne bouge pas (57), ni le nombre de requêtes, ni la cadence — seule la
question posée à Google change.

**Effet de bord assumé.** Ces flux rendent 100 entrées classées par
pertinence : élargir fait entrer d'un coup plusieurs dizaines d'articles de
l'arrière-catalogue. `MAX_ARTICLE_AGE_DAYS` écarte les archives, le reste
arrive en une salve. Le premier passage est donc à lancer **pendant la pause
nocturne**, où le robot publie sans notifier.

### Cent trente-neuf mots-clés, dont quatre-vingt-dix-sept inatteignables

`matches_keywords` fait `k in texte` : une **sous-chaîne**, pas un mot. Cette
ligne décide du sort de toute la liste.

Dès que `gta 6` correspond, `gta 6 news`, `gta 6 trailer`, `gta 6 leaked map`,
`rockstar gta 6`, `gta 6 discord` ne peuvent **rien** attraper que `gta 6`
n'ait déjà pris. Ils sont inatteignables par construction, quel que soit
l'article. La liste fournie en comptait **139 ; 97 étaient dans ce cas**.

#### Mesuré, pas supposé

Les deux listes ont été rejouées sur les **2 657 articles** du fil, en
comparant le verdict de chacune article par article :

```
articles testés                          2 657
verdict différent entre les deux listes      0
```

Zéro. Ce n'était pas un pari sur l'avenir mais une propriété démontrable :
retirer un mot-clé dont un autre est déjà une sous-chaîne ne peut pas changer
ce qui entre. **139 → 42.**

#### Ce qui travaille vraiment

Parmi les 42 restants, cinq portent l'essentiel — la colonne « seul » compte
les articles retenus par ce mot et aucun autre :

| mot-clé | présent dans | seul à retenir |
|---|---|---|
| `gta 6` | 2 210 | **1 566** |
| `gta vi` | 196 | 121 |
| `grand theft auto vi` | 221 | 80 |
| `grand theft auto 6` | 207 | 57 |
| `rockstar games` | 216 | 18 |

Le reste du travail se répartit sur huit mots qui retiennent entre 1 et 6
articles chacun.

#### Dix-huit mots n'ont jamais rien attrapé, et restent

`gta_vi`, `gtaonline6`, `rockstar next game`, `gta sequel`, `vicecity`,
`taketwo`, `rockstar san diego`… : zéro correspondance sur 2 657 articles.
Ils sont **conservés** — le filtre s'arrête au premier succès, donc ils ne
coûtent rien, et ils couvrent un vocabulaire qui pourrait apparaître (un
report, un spin-off, un nom de studio qui entre dans l'actualité).

Une faute de frappe a été corrigée au passage : `cyber leek` (le légume) est
devenu `cyber leak`. Ce qui a mécaniquement tué `cyber leak gta`, qui le
contient désormais — d'où **97 retirés et non 96**.

#### Trois mots élargissent au-delà de GTA 6, et c'est voulu

`rockstar games`, `new gta` et `take-two` font entrer des articles sur
GTA Online, GTA V et l'industrie — 26 au total. La colonne « seul à retenir »
le montre sans ambiguïté :

> `rockstar games` → *« How To Get $1.5M In GTA Online For Free This GTA RP Week »*
> `new gta` → *« A GTA 5 modder has just transformed Los Santos… »*
> `take-two` → *« How does Epic Games CEO Tim Sweeney reckon we can fight… »*

**Décision d'Antoni : on les garde.** L'écosystème Rockstar fait partie de la
veille. C'est consigné ici pour que le prochain qui trouvera un article
GTA Online dans le fil sache que ce n'est pas un défaut.

#### Un test empêche la liste de regonfler

Ajouter « gta 6 quelque-chose » alors que « gta 6 » est déjà là donne
l'illusion d'élargir la veille sans rien changer du tout. Le test vérifie
qu'aucun mot-clé n'en contient un autre, sur `KEYWORDS` comme sur
`OFFICIAL_KEYWORDS`.

### On jetait soixante-dix pour cent de ce que Google donnait

`MAX_ENTREES = 100` est le plafond par défaut : le robot ne regarde que
`parsed.entries[:30]`. Seules `rockstar-en` et `rockstar-fr` avaient été
relevées à 100, le jour où quelqu'un s'est aperçu que des pages de Rockstar
n'apparaissaient nulle part.

Or une recherche Google News rend **100 entrées**, classées par
**pertinence** et non par date. On gardait donc les 30 « plus pertinentes de
tous les temps » et on jetait les 70 autres — dont les articles récents mal
classés — **avant même de les filtrer**.

#### Ce qui l'a rendu visible

Une sonde sur la même requête bornée à sept jours par l'opérateur `when:7d` :

```
when:7d FR : 100 entrées →  30 retenues sur les 30 examinées
when:7d EN : 100 entrées →  29 retenues sur les 30 examinées
```

**Trente sur trente.** Ce n'était pas le filtre qui limitait, c'était le
plafond. Les 17 recherches Google News sont passées à `max_entrees: 100`.
Aucune requête supplémentaire : c'est la même réponse HTTP, on cesse
simplement de la tronquer.

#### Deux jumeaux `when:7d`, ajoutés à côté et non à la place

Même avec 100 entrées, le classement reste celui de la pertinence. `when:7d`
force les 100 créneaux à être récents. Les deux flux larges ont donc chacun
un jumeau borné à sept jours — **ajouté à côté**, selon la règle établie avec
Journal du Geek. La déduplication par lien fera le ménage ; ce qu'on saura
dans une semaine, en comparant leurs articles exclusifs, c'est lequel attrape
ce que l'autre manque. **57 → 59 sources.**

### Compter ce qu'une source apporte, à chaque passage

`articles_exclusifs` entre dans le journal de santé : le nombre d'articles
dont une source est la **seule porteuse**, ceux qui disparaîtraient si on la
retirait. C'est la seule mesure qui dise si une source mérite sa place, et
elle manquait — d'où l'erreur de méthode documentée plus haut, où
`days_since_last_article` avait été lu comme « on rate les articles de ce
site » alors qu'il ne répond pas à cette question.

### Un compteur faux se dénonce désormais lui-même

Le 15/09/2026, un passage a ajouté **10 articles en n'en annonçant que 3** :
Dexerto (6) et MGG (1) revenaient d'un HTTP 503 et leurs articles sont entrés
sans être comptés par `new_this_run`. Le mécanisme **n'a pas été élucidé** —
la piste est la reprise, qui remplace `resultats[fid]` après coup.

Plutôt que de deviner, l'écart est rendu bruyant : le robot compare ce qui
est réellement entré à ce qu'il annonce, et **nomme les sources en cause**
quand les deux divergent. Un compteur silencieusement faux finit par tromper
un diagnostic — c'est déjà arrivé avec `hot_count`, remis à zéro deux fois
sans que rien ne le signale.

### Quatre sources à fenêtre courte, dont une à surveiller

Certains flux natifs ne servent que dix entrées. Le robot passant toutes les
heures, un site qui publie plus de dix articles par heure, **tous sujets
confondus**, en perdrait avant qu'on les voie.

| source | fenêtre | articles GTA 6 / 30 j |
|---|---|---|
| **Game Rant** | 10 | **77** |
| Polygon | 10 | 41 |
| DualShockers | 10 | 15 |
| ActuGaming | 10 | 15 |

**Game Rant est le cas qui inquiétait** : c'est la 5ᵉ source du classement
des domaines, et sa fenêtre est la plus étroite. On ne peut pas élargir un
flux que l'éditeur sert à dix entrées ; le remède était un jumeau Google
News `site:gamerant.com`, qui rend 100 entrées.

**Fait depuis** — la source `gamerant-gnews` existe, et le relevé du
22/09/2026 la crédite de **17 articles** là où le flux natif en apporte 37.
Un tiers du Game Rant du fil passe donc par le jumeau : sans lui, il
manquerait. Cette ligne a dit « pas encore appliqué » pendant plusieurs
jours après l'avoir été — même défaut que le `paths-ignore` plus haut, et
même leçon : **la documentation d'un manque doit mourir avec le manque.**

### Publier n'est pas servir

Antoni, le 15/09/2026 : *« quand je reçois une notif il faut toujours que
j'attende que ça soit publié par GitHub pour pouvoir les voir »*.

La notification partait pourtant déjà **après** le `git push` — cet ordre-là
était bon, et corrigé depuis longtemps. Le trou était ailleurs : entre le
push et le moment où GitHub Pages sert réellement le fichier.

```
21:02:14  le robot pousse feed.json
21:02:17  ⚡ notification envoyée
21:02:15  GitHub Pages commence à construire
21:03:25  le fichier est enfin servi
```

**Jusqu'à 70 secondes d'avance sur le contenu.** Cinq déploiements mesurés
le même soir : 36, 36, 40, 42 et 70 secondes. Variable, donc un délai fixe
serait soit trop court, soit du temps perdu.

#### Deux fausses pistes, écartées par la mesure

Ce n'était **pas un cache CDN** : l'app ajoute déjà `?_t=Date.now()` à chaque
requête. Ce n'était **pas le service worker** : il n'intercepte que les
navigations, jamais les JSON. Le fichier n'était réellement pas encore servi.

#### Qui était concerné, et qui ne l'était pas

Les notifications ont deux formes, et une seule souffrait du problème :

| forme | lien | concernée |
|---|---|---|
| annonce officielle (Rockstar) | vers **l'article** | non — on lit sans passer par le site |
| récapitulatif (« 12 nouveaux articles ») | vers **l'app** | **oui** |

C'est donc la forme la plus fréquente qui envoyait sur un site périmé.

#### Ce qui a été fait

Une étape s'intercale entre la publication et les notifications : elle
interroge l'**URL publique** jusqu'à ce que `generated_at` corresponde à ce
qui vient d'être poussé.

**L'URL publique et non l'API Pages** : l'API dit « le build est fini »,
l'URL dit « le contenu est servi », et c'est la seconde qui décide de ce que
verra le téléphone. Cela n'exige d'ailleurs aucune permission
supplémentaire — le workflow reste à `contents: write`, là où l'API aurait
demandé `pages: read`.

**`feed-recent.json` et non `feed.json`** : c'est l'extrait que l'app charge
en premier. Les deux sont poussés ensemble, mais c'est celui-là que le
téléphone demande.

**Jamais bloquant.** Au bout de 180 secondes, on notifie quand même. Une
notification en retard vaut infiniment mieux qu'une notification perdue, et
c'est exactement le comportement d'avant : l'étape ne peut qu'améliorer,
jamais régresser.

#### Un test qui désignait une position plutôt qu'une chose

L'insertion a fait échouer une assertion sans rapport — « Notifier Discord
reçoit le drapeau de silence nocturne » — parce qu'elle lisait `blocs[6]` et
`blocs[7]`, des index en dur. Déplacer une étape annonçait donc un défaut
inexistant sur une autre.

Les blocs sont désormais indexés **par nom**. Un test doit désigner ce qu'il
vérifie, pas l'endroit où il se trouvait ce jour-là. Et l'ordre de la
nouvelle étape est lui-même verrouillé : après la publication, avant les deux
notifications — sinon elle attend une version qu'on n'a pas encore poussée,
ou elle ne sert à rien.

### Le push est mort en silence, et rien ne l'a dit

Le 15/09/2026 au soir : *« pourquoi je reçois plus la notif push sur mon
tel »*. Le journal du passage répondait en trois lignes :

```
[push] envoi à 1 appareil(s) : 🎮 3 nouveaux articles GTA 6
[push] abonnement #1 expiré (HTTP 410)
[push] 0/1 notification(s) envoyée(s), 1 abonnement(s) expiré(s)
```

L'abonnement Web Push avait expiré — très probablement lors de la
réinstallation de l'app le soir même, pour la nouvelle icône. Le robot
envoyait correctement ; c'est le destinataire qui n'existait plus.

**Et le job est resté vert.** Le signal de vie ne couvre pas ce cas : il dit
« le robot tourne », pas « les notifications arrivent ». Le défaut est resté
invisible trois heures, jusqu'à ce qu'on le demande.

#### Une alerte sur un canal qui, lui, fonctionne encore

Quand **tous** les abonnements sont expirés, le robot le dit maintenant sur
Discord. Seulement quand tous : avec plusieurs appareils, en perdre un est
banal. Discord marche quand le push est mort — c'est donc le bon endroit
pour annoncer que le push est mort.

#### Tester un VRAI envoi, depuis l'app

Le bouton « Tester l'affichage » n'affiche qu'une notification **locale** :
il montre à quoi ça ressemble, il ne prouve rien sur la chaîne d'envoi. Et
il ne peut pas faire mieux — une vraie push doit être signée avec la **clé
privée VAPID**, qui vit dans un secret et doit y rester. Dans la page,
n'importe qui pourrait notifier l'appareil.

Le seul chemin honnête est donc :

```
app  →  GitHub (test-push.yml)  →  push_notify.py --test
     →  signature VAPID  →  service de push  →  téléphone
```

Un second bouton, **« Tester l'envoi »**, déclenche ce workflow par la
même API que « Relancer le robot ». Il n'apparaît que si un jeton GitHub est
enregistré : proposer un bouton qui ne peut pas marcher, c'est promettre un
test et rendre une erreur.

**Trois choix qui font la différence :**

- **Un workflow séparé, pas une option du robot.** Il tourne en quelques
  secondes au lieu de trois minutes, et il est en `contents: read` — tester
  ne doit rien publier.
- **Le run ÉCHOUE quand aucune notification ne part.** C'est tout l'intérêt :
  un test qui reste vert alors que rien n'arrive ne teste rien. C'est
  exactement le défaut qu'on venait de vivre, et le voilà transformé en
  signal rouge.
- **L'app ne prétend pas savoir si c'est arrivé.** Seul le téléphone le
  sait. Le message dit donc : *« si rien n'arrive d'ici une minute,
  l'abonnement est expiré »* — plutôt que d'annoncer un succès non constaté.

#### Ce que ça ne règle pas

Le secret `PUSH_SUBSCRIPTIONS` doit toujours être **mis à jour à la main**
après chaque réabonnement : l'app ne peut pas écrire un secret GitHub, ça
demande des droits d'administration et un chiffrement côté client. Le bouton
ne supprime pas cette friction — il dit seulement tout de suite quand il faut
s'y coller, au lieu de le laisser découvrir trois jours plus tard.

### Les flux RSS de YouTube ne répondent plus — six sondes pour l'établir — 16/09/2026

Le journal de santé a montré deux sources `cassee` le même matin :
`rockstar-youtube` et `rockstarmag-youtube`, toutes deux en **HTTP 404**,
tombées **à la même seconde** (`02:02:27`) d'après le journal de silence.
Deux flux qui meurent au même passage, ce n'est pas deux identifiants de
chaîne devenus invalides.

**Le diagnostic est différentiel, pas une intuition.** Première sonde : les
deux URL en panne, plus la chaîne YouTube **officielle de YouTube**
(`UCBR8-60-B28hp2BmDPdntcQ`), pour distinguer « ces deux chaînes sont
mortes » de « l'endpoint ne répond plus ». Les trois : 404. Deuxième sonde,
sur la variante documentée `playlist_id=UU…` — l'identifiant de chaîne dont
le préfixe `UC` devient `UU`, qui désigne la playlist des mises en ligne.
Les trois : 404 aussi.

Six sondes, trois chaînes, deux formes d'URL, zéro réponse.
`youtube.com/feeds/videos.xml` est injoignable depuis le runner. Ce n'est
pas notre configuration : les rapports publics de 404 et 500 sur ces flux
s'accumulent depuis des mois. **Aucune URL de remplacement ne sera donc
proposée** — la règle vaut ici plus que jamais : on ne devine pas une
adresse, et il n'y en a aucune à valider.

**Ce que ça coûte réellement, et ce que ça ne coûte pas.** Un trailer GTA 6
ne sera pas manqué : il paraît toujours sur le Newswire de Rockstar, couvert
par `rockstar-en` et `rockstar-fr` dont les liens sont sur un domaine
officiel, et toute la presse le reprend dans la minute. Ce qui est perdu,
c'est le lien YouTube *lui-même* — cinq des trente-huit articles officiels
du fil. Les deux sources restent en place, marquées `cassee` : elles ont
alerté une fois sur Discord et ne le répéteront pas, `alertee` empêchant la
répétition.

### Le rendement réel des sources, mesuré plutôt que supposé

Relevé du 16/09/2026, 2786 articles :

```
2638 articles exclusifs
├─ 1771 (67 %) via Google News   ← 21 sources sur 59
│   └─ 1191 (45 %) par gnews-fr + gnews-en SEULES
└─  867 (33 %) via les 38 sources natives
```

Les trente-huit flux natifs ressemblent à l'ossature du projet ; ils en
portent un tiers. Deux URL Google News en portent presque la moitié. Ce
n'est pas un défaut à corriger — c'est le rapport de force à connaître, et
il justifie de garder les natives même peu productives : elles sont
l'assurance contre le jour où Google News étrangle le robot, ce qui est
déjà arrivé.

**Le doublage a rendu son verdict.** Deux sites sont interrogés deux fois,
en natif et par une recherche Google News : `jdg` apporte 14 articles
exclusifs contre 3 pour `jdg-natif`, `frandroid` 16 contre **0** pour
`frandroid-natif`. Le jumeau Google News gagne les deux fois. Trois sources
n'apportent aucun article exclusif — `dexerto-fr`, `frandroid-natif`,
`tweaktown` — et une quatrième, `take2-ir`, se tait depuis 83 jours, ce qui
est normal : ce sont des communiqués d'investisseurs, un par trimestre.
Rien n'est retiré : les chiffres sont posés, la décision appartient au
propriétaire du fil.

### Deux requêtes qui s'annonçaient ciblées et ne l'étaient pas

`Rockstar Games (annonces)` et `GTA 6 x Netflix` portaient des noms
promettant un flux précis. Ce n'en étaient pas : Google News ne traite ni
`Netflix` ni `(announce OR reveals OR confirms)` comme un filtre, seulement
comme un poids de pertinence. Au relevé, elles apportaient **261 et 127**
articles exclusifs — la 3ᵉ et la 5ᵉ source du fil, ce qu'aucune requête
réellement ciblée ne pourrait faire. Elles s'appellent désormais
`Google News (Netflix)` et `Google News (annonces Rockstar)`, comme les
quatre autres recherches.

**Une crainte vérifiée, et écartée.** `rockstar-announce` porte
`official: True`, et l'on pouvait redouter que 127 articles quelconques
entrent marqués « officiels » — de quoi lever la pause nocturne pour rien.
C'est faux : `statut_officiel()` exige que **le lien** soit sur un domaine
Rockstar ou Take-Two, la déclaration de source ne suffit jamais. Au
comptage : 38 articles officiels dans le fil, tous sur `rockstargames.com`,
`support.`, `store.`, `youtube.com` ou `ir.take2games.com`, et **aucun**
venu de cette source. Le drapeau ne fait là que durcir son filtre de titres.

**Renommer une source casse ses archives — le test l'a dit avant le
lecteur.** Les 421 articles déjà stockés portaient l'ancien nom et
devenaient orphelins : plus reliés à leur source, ni pour l'onglet, ni pour
le journal de santé. La mécanique existait (`SOURCES_RENOMMEES`) mais
exigeait un **domaine de preuve**, ce qui identifie une source-éditeur comme
RockstarMag et ne peut rien identifier pour une recherche d'agrégateur, qui
renvoie vers cinquante domaines. Le domaine accepte maintenant `None`, avec
sa justification : ce qui fait preuve alors, c'est que l'ancien nom
n'appartenait qu'à cette source et n'existe plus nulle part.

Et la fonction avait un angle mort : elle corrigeait `source` mais pas les
`extraSources`, qui portent le même nom. Vingt-cinq reprises seraient
restées étiquetées à l'ancien, sous un article dont le nom, lui, aurait été
corrigé. Deux tests verrouillent désormais les deux sens, plus un troisième
qui exige que chaque renommage déclaré vise une source existante — une table
pointant vers un nom absent de `FEEDS` ne rebrancherait rien, en silence,
tout en faisant passer le contrôle d'orphelins.

### Deux trous dans les workflows

`sonde.yml` était le seul des quatre sans `timeout-minutes`. Sans, GitHub
applique son défaut de **360 minutes** : une sonde qui pend sur un site qui
accepte la connexion et ne répond jamais brûle six heures de quota pour
rien. `FETCH_TIMEOUT` valant 20 s par adresse, dix minutes tiennent très
large.

`checks.yml` n'avait pas de `concurrency`. Deux pushes rapprochés lançaient
deux suites complètes en parallèle, la première portant déjà sur du code
remplacé. Elle est maintenant annulée — l'inverse exact du choix fait pour
`update-feeds`, et pour la raison inverse : là-bas une exécution abandonnée
perdrait des articles, ici elle ne perd qu'un verdict périmé.

**Ce qui a été vérifié et tient.** Les quatre workflows installent depuis
`requirements.txt`, qui épingle les versions à l'exact. Les permissions sont
déclarées explicitement et au minimum — `contents: read` sur trois, `write`
seulement sur `update-feeds`. `sonde.yml` passe la saisie utilisateur par
l'environnement et jamais interpolée dans le `run:`, donc pas d'injection
shell. Le signal de vie est en `if: always()` et ne peut pas faire échouer
le job. La fenêtre nocturne est calculée en heure de Paris et **laisse
passer** si elle échoue. Les actions restent épinglées au tag majeur et non
au SHA : ce sont des actions GitHub first-party, le compromis est assumé et
noté ici pour qu'il soit un choix et non un oubli.

### Un plafond qui ne protégeait plus rien — 16/09/2026

`MAX_ENTREES` valait 30. Le commentaire qui l'accompagnait disait pourquoi :
le plafond existait « pour le coût, pas pour la pertinence », le coût étant
le décodage des liens Google News — 51 s sur un passage de 74 s.

Sauf que `decode_google_news_link()` rend la main immédiatement quand l'URL
ne contient pas `news.google.com` :

```python
if not HAS_DECODER or "news.google.com" not in url:
    return url
```

**Ce coût ne concerne donc que les flux Google News** — lesquels déclarent
tous `max_entrees` explicitement et ne dépendaient déjà plus de ce défaut.
Sur les 38 sources natives, le plafond ne faisait économiser *rien* : leurs
entrées sont déjà téléchargées et analysées dans la même réponse HTTP, et
leurs liens n'ont aucun décodage à subir. On jetait du contenu déjà payé.

Relevé sur les douze derniers passages, douze fois sur douze, **18 sources
étaient tronquées** :

| Source | Exclusifs | Offertes | Examinées | Perdues/passage |
|---|---|---|---|---|
| `eurogamer` | 33 | 100 | 30 | **70** |
| `rps` | 14 | 100 | 30 | **70** |
| `pcgamesn` | 4 | 75 | 30 | 45 |
| `pcgamer`, `gamesradar`, `ginjfo`, `gamekult`, `tomshw`, `gameinformer`, `dexerto-fr` | — | 50 | 30 | 20 |
| `vgtimes` | 68 | 40 | 30 | 10 |
| `ignfr` | 33 | 40 | 30 | 10 |
| `gta6times` | 21 | 39 | 30 | 9 |

**Le gain n'est pas quotidien, et il faut le dire.** À un passage par heure,
aucune de ces sources ne publie trente articles entre deux passages : la
troncature ne coûtait presque rien en régime normal. Le gain est en cas de
PANNE — si le planificateur externe tombe et que le filet de 3 h prend le
relais, une source active peut avoir dépassé trente, et ces articles-là sont
perdus pour de bon puisqu'un flux n'expose qu'une fenêtre récente.

L'autre justification — « les entrées 30 à 100 sont du bruit » — vaut pour un
flux d'actualité générale et tombe pour `gta6times` et `gtaboom`, qui ne
parlent que de GTA 6 : chez eux, l'entrée 35 vaut l'entrée 3.

Le plafond garde son utilité de garde-fou — un flux malformé annonçant cent
mille entrées ne fera pas exploser le passage — mais son défaut vaut
désormais 100, comme les flux Google News.

**Mesuré au premier passage, et la prédiction était fausse.** On annonçait un
rattrapage massif : jusqu'à 219 entrées de plus examinées d'un coup, donc une
notification anormalement grosse. **Elle n'est jamais venue.** Le premier
passage avec le plafond relevé a rapporté **+6 articles**, au milieu d'une
nuit qui allait de +1 à +7. Au passage suivant, les dix sources natives
concernées ont examiné **119 entrées de plus** et en ont tiré **zéro** article.

Le raisonnement était faux sur un point : les entrées 30 à 100 d'un flux ne
contiennent pas des articles jamais vus, mais surtout des articles **déjà
dans le fil** — attrapés quand ils étaient en position 1 à 30 aux passages
précédents, ou remontés par Google News entre-temps. La déduplication les
écarte.

Le changement reste justifié, mais pour la seule raison invoquée plus haut :
**le cas de panne**. En régime normal il ne rapporte rien, et c'est ce qu'il
fallait annoncer plutôt qu'une avalanche.

### L'accordéon des soucis, et le piège qu'il a révélé

Deux sources cassées pour de bon — les flux RSS de YouTube — affichaient
**deux lignes orange permanentes** sous la console : `57/59 sources` puis
`2 cassées : Rockstar Games (YouTube), RockstarMag (YouTube)`. Un signal qui
ne s'éteint jamais cesse d'être un signal : on finit par ne plus le voir, et
la vraie panne du jour s'y noie.

Le compteur de sources devient donc le bouton qui replie la ligne du détail.
Il n'est un bouton **que** s'il y a quelque chose à déplier — quand tout
répond, il reste du texte, sans chevron ni soulignement : un chevron qui
n'ouvre rien est une promesse vide. Dix-sept pixels visibles, quarante-sept
cliquables par pseudo-élément, comme le « ? » des paramètres : la ligne fait
10 px de police, l'épaissir pour atteindre 44 px déformerait la console.

**Le comportement retenu : replié, mais rouvert tout seul dès que la liste
des soucis change.** Les deux YouTube restent muettes une fois acquittées ;
le jour où une troisième source tombe, la signature change et la ligne se
rouvre d'elle-même. On se débarrasse du bruit sans devenir aveugle au neuf.
Une seule valeur stockée — la signature acquittée — plutôt qu'un booléen de
plus à tenir en cohérence avec elle : replier acquitte, déplier efface
l'acquittement.

**Le piège, invisible à la lecture.** `storageGet` ne renvoie pas la chaîne
stockée mais `{ value }` ou `null` — c'est ce qui permet de distinguer « rien
de stocké » de « chaîne vide stockée ». Le premier jet écrivait
`storageGet(...) || ""`, qui rend donc un **objet**, jamais égal à une
signature : l'accordéon se rouvrait à chaque rechargement. Le code se lisait
parfaitement ; seul le contrôle navigateur l'a vu, en rechargeant la page
après avoir replié.

**Et un test qui échouait sur sa propre documentation.** Le contrôle qui
interdit ce `|| ""` le trouvait dans le commentaire expliquant justement
pourquoi il est interdit. Les commentaires sont retirés avant la recherche —
même travers que le mot « muette » sur la ligne du haut, rencontré plus tôt.

Dix-huit vérifications dans un vrai Chromium, à 320 et 390 px : ouvert au
premier affichage, la ligne du haut qui ne déborde pas, la zone de clic à
47 px, le repli qui tient au rechargement, et la réouverture automatique
quand une source de plus tombe.

### Les flux YouTube tombent toutes les nuits — 16/09/2026

Remarque du propriétaire du fil : *« j'ai l'impression que YouTube ça plante
tt les nuits en ce moment et sa revient dans la matinée »*. C'est exact, et
c'est plus régulier que « en ce moment » : **seize nuits d'affilée** depuis
le 1ᵉʳ septembre.

Chaque passage du robot étant un commit de `feed.json`, l'historique donne
l'état heure par heure. Relevé sur les 770 passages remontant au 25/08 :

| | |
|---|---|
| Première panne | entre **04h01 et 08h01**, jamais avant 04h |
| Retour | au passage de **09h**, tous les jours |
| Amplitude typique | **3 à 4,5 h** |
| Journées touchées | **17 sur 19** observées |

Répartition par heure de Paris : `04h→10 · 05h→14 · 06h→20 · 07h→26 ·
08h→22`, et **zéro panne entre 09h et 03h**.

**Ce sont bien les flux YouTube, pas le runner** — c'est la vérification qui
comptait, puisqu'une panne réseau du runner ferait tomber tout le monde
ensemble. Dans cette fenêtre, sur 197 pannes de sources relevées, **172 sont
les deux flux YouTube**. Les 25 restantes se concentrent sur trois dates —
30/08, 03/09, 04/09 — où une vingtaine de sources Google News tombent d'un
coup sur un seul passage : le profil d'un throttling ponctuel, pas d'une
panne nocturne récurrente.

**Ce que ça coûte : rien, ou presque.** Les flux YouTube renvoient les quinze
dernières vidéos. Une vidéo publiée à 5h du matin est donc toujours dans le
flux au passage de 9h : elle arrive en retard de quelques heures, jamais
perdue. Il faudrait que Rockstar publie seize vidéos entre 4h et 9h pour
qu'une seule tombe hors fenêtre.

**Et aucune alerte ne part, ce qui est correct.** `DEAD_SOURCE_HOURS` vaut
12, les pannes durent 3 à 4 h : le seuil n'est jamais atteint. Seize nuits
sans une seule alerte Discord. C'est précisément ce que ce seuil sert à
éviter — être réveillé pour un incident passager qui se répare seul. Le seul
indice reste la console, entre 4h et 9h, d'où le fait que ça se remarque le
matin.

**Rien n'a été codé pour ça, délibérément.** Le problème est cosmétique, se
répare seul et ne perd aucun article. Toute machinerie qui apprendrait à
« connaître » cette fenêtre nocturne risquerait de masquer une vraie panne le
jour où elle arriverait au même moment. Cette section existe pour qu'on ne
réenquête pas dans trois semaines en croyant découvrir quelque chose.

**Une limite de l'accordéon, notée au passage.** Il se replie et ne se rouvre
que si la LISTE des soucis change. Or certaines nuits une seule des deux
sources tombe, et certaines passent par un HTTP 500 qui les classe « muette »
avant de repasser « cassée ». La signature varie donc d'une nuit à l'autre :
l'accordéon se rouvrira certains matins, pas tous. Il n'épargne pas
complètement ce bruit-là.

**Deux erreurs de méthode, parce qu'elles se reproduiront.** Le premier
calcul de fenêtre annonçait 23 h de panne par jour — il cherchait
`"status": "ok"` avec une espace que le JSON n'écrit pas, si bien que tout
paraissait cassé. Le second ne trouvait plus rien du tout : il cherchait le
bloc `rockstar-youtube` dans TOUT le fichier et tombait sur le premier, celui
de la liste `sources`, qui décrit la source et ne porte aucun `status`. Les
deux fois, c'est la contradiction avec un relevé déjà fait qui a alerté —
pas la relecture du code. **Extraire d'un JSON à la regex demande de viser la
zone, ici `sources_health`, jamais le fichier entier.**

### Cinq chantiers d'un coup — 16/09/2026

**Le sous-comptage de `new_this_run` : ce n'était pas un bug.** Soupçon
ouvert depuis des jours, instrumenté sans jamais crier. Plutôt que de lire
des journaux, on a mesuré le SYMPTÔME sur les 770 passages de l'historique :
un passage où le total d'articles grimpe de plus que le nombre annoncé de
nouveaux est nécessairement un sous-comptage. **Cinq cas sur 769.** Et les
cinq ont un écart de **0,0 minute** avec le passage précédent : deux commits
portent le même `generated_at`. C'est la signature du chemin de fusion — le
push est rejeté, `merge_feed.py` unit les deux résultats, et le second commit
porte l'union des articles mais le `new_this_run` de son seul passage. Aucun
article perdu, aucun défaut de comptage.

Corollaire à retenir : **l'instrumentation posée pour ça cherche au mauvais
endroit.** Elle vérifie la cohérence à l'intérieur d'un passage, alors que
l'écart n'apparaît qu'entre deux commits, à la fusion. Elle ne criera jamais
pour ce motif.

**Sept mots-clés sur quarante-deux étaient des formes d'URL.** Le filtre lit
le titre et le résumé. Or `gta-6` apparaît dans **2110 liens** et **zéro**
titre ; idem pour `gta-vi`, `grand-theft-auto-6`, `gta_6`, `gta_vi`,
`taketwo`, `take2`. On écrit « GTA 6 » et « Take-Two » dans une phrase,
jamais `gta_6`. Même défaut que les 97 mots retirés plus tôt, en plus
discret : **42 → 35**.

Les quinze autres qui n'attrapent rien — `gta sequel`, `cyber leak`,
`rockstar san diego` — sont **gardés**. Ils sont spéculatifs mais plausibles
dans un titre ; les retirer risquerait un article pour aucun gain.

**Game Rant est doublé.** 4ᵉ source native du fil en articles exclusifs (59),
mais son flux n'expose que **dix entrées** pour environ 77 articles publiés
sur trente jours — relever `MAX_ENTREES` n'y change rien, c'est le flux
lui-même qui est court. Sondé avant d'être ajouté : 100 entrées,
16 pertinentes, la plus récente d'un jour. Doublé et non remplacé, le flux
natif restant plus rapide. **59 → 60 sources.**

**Les onglets d'articles disaient leur sélection par la seule couleur.** Même
défaut que ceux du panneau Paramètres, corrigés la veille — et pas repris
avec eux. Un helper `marqueActif()` pose maintenant la classe ET
`aria-pressed`, pour les onglets, les langues et les filtres. `aria-pressed`
et non `role="tab"`, pour la même raison qu'au panneau : de vrais onglets
ARIA exigent la navigation aux flèches.

**Les soixante bascules sont rangées en cinq familles repliées.** Officielles,
Spécialisées GTA, Recherches Google News, Presse francophone, Presse
anglophone — par ordre de PRIORITÉ, puisqu'une source peut cocher plusieurs
cases (RockstarMag est spécialisée et francophone). Le filtre commande les
familles : il **ouvre** celles où il trouve, masque les autres, et referme
tout quand on le vide. Chercher dans des sections repliées sans les ouvrir
ne montrerait rien, et le filtre aurait l'air cassé.

**Le piège, invisible dans le HTML.** L'attribut `hidden` ne vaut qu'un
`display:none` de la feuille du **navigateur**, que n'importe quelle règle
d'auteur bat. Avec `display:grid` sur le corps de famille, les sections se
rendaient **dépliées** malgré leur `hidden` : la liste faisait **3244 px**,
soit pire qu'avant le regroupement. Une ligne — `.src-famille-corps[hidden]
{display:none;}` — et elle retombe à **244 px**. Le HTML se lisait
parfaitement ; seul le contrôle navigateur l'a vu.

### Où part vraiment le délai, et pourquoi on n'y touche pas — 16/09/2026

Question posée : « il y a rien qui pourrait accélérer et améliorer la
récupération des articles ». La réponse tient dans une mesure, faite sur les
soixante derniers passages en confrontant la date de publication de chaque
article à l'heure du passage qui l'a vu en premier.

```
Délai médian publication → vu par le robot : 54 min
  ├─ cadence entre deux passages ......... 47 min (médiane)
  ├─ durée du passage ..................... 1 min 38
  └─ attente que GitHub Pages serve ....... 36 s
```

**Le code pèse 3 % du délai.** Optimiser la collecte — plus de fils, moins de
décodages, un cache — gagnerait quelques secondes sur cinquante-quatre
minutes. C'est le genre de travail qui a l'air sérieux et ne sert à rien : il
n'a pas été proposé.

Et les flux natifs comme les recherches Google News ont la **même médiane**
(~80 min sur une fenêtre de mesure plus large). Ce n'est donc pas un type de
source qui traîne : la cadence commande les deux.

**Le seul levier réel sur la vitesse coûte cher.** Passer la cadence de ~1 h
à 30 min couperait le délai de moitié, mécaniquement. Mais sur les quatorze
derniers passages, **treize avaient du nouveau** : une notification part donc
presque à chaque fois, de l'ordre de vingt-cinq à trente par jour. Doubler la
cadence double ce nombre. L'arbitrage — voir les articles vingt-cinq minutes
plus tôt contre deux fois plus de notifications — appartient au propriétaire
du fil, qui a tranché : **on ne touche à rien.**

**Un levier qui marche, lui, et qui est prouvé.** Le jumeau Google News de
Game Rant a rapporté **cinq articles exclusifs à son premier passage**. Huit
autres sources natives ont le même profil — fenêtre courte, forte production
— dont `ign` (56 exclusifs, 20 entrées), `rockstarintel` (55, 10 entrées),
`polygon` (36, 10 entrées) et `insider` (26, 10 entrées).

Elles ne sont **pas classables sans sonder** : une fenêtre de dix entrées ne
coûte rien si le site publie peu, et cher s'il publie beaucoup comme Game
Rant. La donnée qui distingue les deux n'est pas dans le journal de santé.
La marche à suivre reste celle qui a servi pour Game Rant — sonder, puis
n'ajouter que ce qui rapporte. Non fait, en attente d'une décision.

**Ce qu'aucun réglage ne rattrapera.** La queue des délais est longue : 5 h au
75ᵉ centile, 8 h au 90ᵉ. Ces articles-là ne sont pas en retard chez nous —
ce sont des sites qui publient tard dans leur propre flux, ou Google News qui
les indexe tard.

**Une mesure jetée en chemin, parce qu'elle ne valait rien.** Un classement
des sources natives « les plus lentes » avait été produit : effectifs de un ou
deux articles, et deux sources renommées mal classées parce que les anciens
articles portent l'ancien nom. Une médiane sur un article n'est pas une
médiane. Elle n'a pas été présentée comme un résultat.

### Les contrôles rendus entrent dans le dépôt — 16/09/2026

Jusqu'ici, deux façons de vérifier coexistaient sans être logées à la même
enseigne. `test_pipeline.py` **lit les fichiers** et vérifie que ce qui est
écrit est cohérent : 1250 vérifications, versionnées, exécutées à chaque
pull request. Les contrôles qui **ouvrent l'app dans un vrai navigateur**,
eux, n'existaient que le temps d'une session de travail, lancés à la main,
puis perdus.

Or ils ont trouvé, en une seule journée, **quatre défauts que la lecture du
code ne pouvait pas voir** :

| Défaut | Ce que le code disait | Ce que l'écran montrait |
|---|---|---|
| `storageGet(...) \|\| ""` | comparaison de chaînes | comparaison d'un **objet** — l'accordéon se rouvrait à chaque rechargement |
| `display:grid` contre `hidden` | « cache cette section » | section **dépliée**, liste à 3244 px au lieu de 244 |
| entête `sticky` à marge négative | entête en haut | entête **recouvrant** 4 px de chaque onglet |
| `display` inline sur un bouton | libellé centré | libellé **8,5 px trop haut** |

**Deux de ces défauts rendaient l'app pire qu'avant** le changement censé
l'améliorer. Aucun n'était visible autrement qu'en ouvrant un navigateur.

`test_navigateur.py` entre donc dans le dépôt, et `checks.yml` l'exécute.
**37 contrôles**, à 320 et 390 px.

**Ce qui y entre, et ce qui n'y entre pas.** Un contrôle qui échoue au hasard
est pire que pas de contrôle : on apprend à ignorer le rouge, et le vrai
défaut passe avec le reste. N'y entrent donc que des mesures
**déterministes** — géométries, présences, attributs :

- tailles de cible au doigt, **zone** comprise et non boîte visible ;
- rien ne déborde, ni de la page ni d'un bouton ;
- ce qui est annoncé replié l'est vraiment ;
- libellés centrés au pixel, avec de l'air autour ;
- exactement une bascule enfoncée par groupe, chaque champ nommé ;
- trois gestes choisis **parce qu'ils ont déjà cassé**.

Pas de comparaison d'images, pas d'animations, pas de délais, pas de parcours
à plusieurs étapes, rien qui dépende du réseau — le fil est servi par un
serveur local jetable.

**Playwright vit dans `requirements-dev.txt`, pas dans `requirements.txt`.**
Ce dernier est installé par les quatre workflows, dont celui du robot qui
tourne vingt-quatre à quarante-huit fois par jour : lui faire télécharger un
navigateur à chaque passage aurait été un coût quotidien pour un usage
limité aux pull requests. La règle « tout workflow installe depuis un fichier
de dépendances » est du coup étendue : elle vérifie maintenant qu'**aucun**
`pip install` ne cite un paquet en clair, et que les trois autres workflows
n'installent pas les dépendances de test.

**Deux critères recadrés en écrivant ces contrôles, et la nuance compte.**
Le premier jet refusait le bouton « ? » parce que son texte « sortait de sa
boîte » : c'est un rond de 24 px contenant un caractère, la notion ne s'y
applique pas. Le second exigeait 13 px d'air autour de chaque libellé, et
butait sur les onglets du panneau, qui n'en ont que **6 à 320 px**. Ce n'est
pas un défaut : un onglet est un tiers de rangée, son air dépend de la
largeur de l'écran et non d'un choix de rembourrage — rien ne déborde ni ne
se décentre. Le seuil d'air ne vaut donc que pour les boutons dimensionnés
par leur contenu ; le contrôle de débordement, lui, continue de surveiller
les onglets.

Recadrer un critère n'est pas l'affaiblir quand on peut dire **pourquoi** il
ne s'appliquait pas. Le dire est la condition.

## Pause nocturne : rien entre 0h et 5h

Demandé le 08/09/2026 : les notifications réveillaient. Entre **00h00 et
05h00, heure de Paris**, le robot ne **notifie** plus — mais il continue de
récupérer et de publier, si bien que le fil est à jour au réveil.

> Cette phrase disait au départ « ne récupère rien, ne publie rien et ne
> notifie rien », ce qui décrivait le dessein initial et contredisait la suite
> de cette même section. L'exigence « les annonces de Rockstar sont
> prioritaires » l'a fait changer avant même la première mise en service : on
> ne peut pas savoir qu'une annonce est tombée sans aller la chercher.

### Éprouvé en conditions réelles, nuit du 08 au 09/09/2026

La première nuit sous le nouveau régime, vérifiée le lendemain matin par deux
chemins indépendants.

**Ce que disent les journaux.** Passage de 01h01, silence actif :

```
SEULEMENT_OFFICIELS: 1
Pause nocturne — 2 article(s) mis de côté, 4 en attente du récapitulatif du matin.
[discord] pause nocturne — 0 annonce(s) officielle(s) envoyée(s), le reste attend le matin.
[push]    pause nocturne et aucune annonce officielle — rien n'est envoyé.
```

Passage de 05h01, silence levé :

```
SEULEMENT_OFFICIELS: 0
[discord] envoi du récapitulatif (7 nouvel(le)(s) article(s))...
[push]    envoi à 1 appareil(s) : 🎮 7 nouveaux articles GTA 6
[push]    1/1 notification(s) envoyée(s)
```

**Ce que dit le dépôt, sans passer par les journaux.** En comparant les liens
présents dans `docs/feed.json` entre le dernier commit d'avant minuit et celui
de 05h01 : **7 articles ajoutés**. Le récapitulatif en a annoncé **7**.

Cette égalité est la vraie preuve, et elle est plus forte que la lecture d'un
journal : elle couvre les **cinq** passages nocturnes, pas seulement celui
qu'on a ouvert. Si l'un d'eux avait notifié, il aurait remis l'ardoise à zéro
et 05h01 aurait annoncé moins de 7.

| | résultat |
|---|---|
| passages pendant la pause | **6** (00h01, 01h01, 01h36, 02h01, 03h01, 04h01) |
| échecs | **aucun** |
| notifications envoyées entre 00h et 04h | **0** |
| articles publiés dans l'app pendant la nuit | **7**, lisibles dès le réveil |
| récapitulatif à 05h01 | **7 annoncés**, sur les deux canaux |
| signal de vie à healthchecks.io | envoyé à **chaque** passage |

**Ce que cette nuit n'a PAS testé.** Aucun article officiel de Rockstar n'est
tombé. L'alerte qui doit percer le silence n'a donc pas eu l'occasion de se
déclencher en vrai : elle reste couverte par les tests, pas par l'usage.

**Le garde est dans le workflow, pas dans le planificateur.** L'horloge réelle
est cron-job.org, qui n'est pas dans ce dépôt et qu'un changement
d'hébergeur remplacerait un jour. En plaçant la décision dans
`update-feeds.yml`, elle s'applique à tous les déclencheurs automatiques sans
rien à configurer ailleurs.

**Une demande à la main passe toujours, à n'importe quelle heure.** La pause
existe pour que le robot ne réveille personne *de lui-même*, pas pour refuser
un ordre explicite. Les deux se distinguent sans ambiguïté par
`github.event_name` :

| déclencheur | qui | pause ? |
|---|---|---|
| `workflow_dispatch` | le bouton « Relancer le robot » de l'app, et « Run workflow » sur GitHub | **jamais** |
| `repository_dispatch` | cron-job.org | oui |
| `schedule` | le filet de GitHub | oui |

Le bouton de l'app poste sur `/actions/workflows/…/dispatches` — c'est bien un
`workflow_dispatch`, pas le `repository_dispatch` qu'utilise cron-job.org. La
distinction est donc gratuite, il n'y a rien à changer côté app.

**Le passage tourne quand même, et publie.** C'est la *notification*, et elle
seule, qui se tait. Le robot récupère, déduplique et publie comme en pleine
journée : le fil est donc à jour au réveil, et healthchecks.io reçoit son
signal chaque heure — sa détection de panne n'est **pas dégradée d'une
minute**.

Ce n'était pas le dessein initial : la pause sautait tout le passage, ce qui
donnait un récapitulatif unique à 5h. C'est l'exigence « les annonces de
Rockstar sont prioritaires » qui l'a fait changer — on ne peut pas savoir
qu'une annonce est tombée sans aller la chercher. Voir *Une annonce de
Rockstar réveille* ci-dessous.

**Le fuseau est calculé, pas figé.** `TZ=Europe/Paris` et non un décalage UTC
en dur : la fenêtre reste 00h-05h locales des deux côtés du changement
d'heure. Un cron UTC figé l'aurait décalée d'une heure fin octobre. Un test
exécute le garde à des instants choisis en été **et** en hiver.

**Un garde en panne laisse passer.** Si l'heure de Paris est indéterminable
(zoneinfo absent, `date` en échec), le passage a lieu normalement. Rater une
pause est un désagrément ; bloquer le robot pour toujours est une panne.

**Exception le jour de la sortie.** La pause est levée du 18 au 20/11/2026
inclus — la veille, le jour même et le lendemain. GTA 6 sort à minuit, et
c'est précisément la nuit où il ne faut rien manquer. Cette date est écrite à
deux endroits (le workflow et `GTA6_RELEASE` dans l'app) : un test vérifie que
la fenêtre encadre bien la date annoncée par l'app, pour qu'elles ne divergent
pas si Rockstar décale encore.

**Le récapitulatif du matin est conservé**, et c'est le seul morceau de
mécanique qu'il a fallu construire pour ça.

Un article n'est « nouveau » que par comparaison avec le `feed.json` publié.
Dès qu'un passage nocturne publie à 2h, l'article n'est plus nouveau à 5h :
sans rien de plus, le récapitulatif du matin annoncerait « 0 nouveau » alors
que la nuit en a apporté douze. Et les articles ne portent **aucune date de
première vue** — seulement leur date de publication d'origine — donc rien ne
permet de le recalculer après coup.

`feed.json` porte donc un champ `attente_recap` : **trois entiers**, le nombre
d'articles, le nombre d'officiels, et le pic de sources sur un même sujet.
Chaque passage nocturne les cumule ; le premier passage de la journée les
ressort, les ajoute aux siens, annonce le tout et remet l'ardoise à zéro.

```
  00h  +3 articles              → en attente {articles:3,  officiels:0, sommet:1}
  01h  +2                       → en attente {articles:5,  officiels:0, sommet:2}
  02h  +4 (dont 1 officiel)     → en attente {articles:9,  officiels:1, sommet:4}
  03h  +0                       → inchangé
  04h  +3                       → en attente {articles:12, officiels:1, sommet:4}
  05h  +2  ON ANNONCE 14, l'ardoise est effacée

  🚨 Actu majeure — 4 sources sur le même sujet
     · 14 nouveaux articles GTA 6 (dont 1 officiel Rockstar)
```

**Trois entiers et non les articles eux-mêmes** : c'est tout ce dont le
libellé a besoin, et `feed.json` est téléchargé par l'app à chaque ouverture —
y stocker des articles en double se paierait à chaque visite.

**Le sommet est un maximum, pas une somme.** Trois passages à quatre sources
sur le même sujet, ça reste quatre sources. Une somme aurait fait passer une
nuit ordinaire pour une actu majeure.

**Le libellé est le même par les deux chemins.** `libelle_recap` compte les
articles puis appelle `libelle_recap_depuis_comptes` ; le récapitulatif du
matin appelle directement la seconde. Une formulation écrite deux fois aurait
dérivé au premier ajustement.

**À la fusion après conflit de push, l'arriéré prend le maximum des deux
côtés, jamais la somme** : les deux partent du même arriéré, les additionner
le compterait deux fois. Le maximum peut sous-estimer d'un passage — dans un
message qui annonce un nombre, mieux vaut annoncer un peu moins que d'inventer.
Le cas reste théorique : le workflow sérialise ses exécutions.

#### Le bug que le test a trouvé

`send_discord_notification` avait **sa propre** garde interne
« rien de neuf, on ne dit rien », en plus de celle de `main()`. N'ayant
corrigé que la seconde, Discord restait muet dans exactement le cas qui
justifie tout ce mécanisme : à 5h, aucun article neuf, mais douze en attente.
Push envoyait, Discord non.

Le test simule une nuit entière passage par passage et compte les envois sur
**les deux canaux** — c'est ce comptage qui a montré « 1 envoi » là où il en
fallait 2.

### Audit complet du 08/09/2026

Mené après une journée de gros changements — échelle de formes, cibles
tactiles, dialogues, filtres persistants, pause nocturne, alertes Rockstar.
Trois outils du dépôt au vert d'emblée (suite de tests, synchronisation des
sources, audit des données). Le navigateur et la relecture adverse ont trouvé
**deux vrais défauts**, tous deux dans du code écrit le jour même.

**1. L'alerte « actu majeure » de la nuit partait à la poubelle.** Si la nuit
n'apportait aucun article *neuf* mais qu'un sujet déjà connu devenait majeur —
repris par une quatrième rédaction — le robot déposait bien
`{articles:0, sommet:4}`, mais la garde des notificateurs ne regardait que le
nombre d'articles et se taisait. C'était précisément le cas pour lequel le
mécanisme `promus` avait été écrit, reproduit à l'identique sur le chemin
nocturne.

La règle « y a-t-il quelque chose à annoncer » vit désormais à **un seul
endroit** : le robot, qui ne dépose le fichier de totaux que dans ce cas. Les
notificateurs testent sa *présence*, jamais son contenu. Un test vérifie
qu'aucun des deux ne réinterprète les totaux.

**2. Quatre boutons à 39 px de large.** À 320 px, sur une carte **avec
vignette**, la rangée de commandes ne mesure que 180 px : les quatre boutons y
tombaient à 39 px de large (la hauteur, elle, était bonne). Invisible jusque-là
parce que les cartes *sans* vignette avaient 58 px par bouton — deux mesures
contradictoires qui décrivaient en réalité deux cartes différentes.

Il a fallu trois essais, et les deux premiers étaient pires que le défaut.

*Essai 1 — autoriser la rangée à passer à la ligne.* Chaque coche étend sa zone
de clic de 7 px au-dessus et en dessous, or l'écart entre rangées était de
8 px : les zones se recouvraient de 6 px et un appui dans cette bande partait
sur le mauvais bouton. **27 chevauchements mesurés.**

*Essai 2 — le même enroulement avec 16 px d'écart vertical.* Plus aucun
chevauchement, mais laid : le drapeau partait seul sur une deuxième rangée
étirée sur toute la largeur de la carte. Et seulement sur **8 cartes sur 30**,
**uniquement à 320 px** — dès 340 px l'enroulement ne se déclenche jamais.
Autrement dit, un défaut bien visible pour réparer un défaut que personne ne
voyait. C'est Antoni qui l'a arrêté, en demandant une capture d'écran avant de
croire la mesure.

*Essai 3, retenu — ne rien changer au dessin, élargir la zone.* La rangée
reste sur une seule ligne, le bouton fait toujours 39 px à l'œil, et son
`::after` déborde de **3 px à gauche et à droite** en plus des 7 px en haut et
en bas : 39 + 6 = 45 px de zone dans le cas le plus serré, 30 + 14 = 44 px en
hauteur. Pourquoi 3 et pas plus : deux boutons voisins sont séparés de 8 px,
donc 6 px consommés et 2 px de marge ; à 4 px les zones se toucheraient, à 5 px
elles se recouvriraient. Le test verrouille l'inégalité `écart > 2 × extension`
plutôt que les deux valeurs séparément.

Vérifié à 320, 360 et 390 px, en mode normal **et** dense : **0 cible sous
44 px, 0 chevauchement**, et le bouton visible mesurait toujours 39 px.

> **Périmé depuis le passage au bandeau** (voir *La vignette : quatre essais
> avant le bandeau*). La vignette ne partage plus la largeur avec la rangée de
> boutons en mode normal, donc le cas des 39 px n'existe plus : le plus petit
> bouton y mesure **58 px à 320 px** et 75 px à 390 px. L'extension latérale de
> 3 px reste en place mais n'y est plus déterminante. Elle l'est toujours en
> mode **compact**, où la vignette est restée à côté du texte : le bouton y
> tombe à 40 px, et 40 + 2×2 = 44. Le récit ci-dessus est conservé pour la
> leçon qu'il porte, pas pour ses chiffres.

La leçon : une mesure peut être juste et la correction quand même mauvaise.
« 36 cibles sous 44 px » était vrai ; ce que ce chiffre ne disait pas, c'est
que le défaut ne concernait qu'un huitième des cartes sur une largeur d'écran
que presque personne n'utilise, et que le remède se verrait, lui, tout le
temps.

**Ce qui a été mesuré et trouvé sain**, sur huit configurations (320 et
390 px × sombre et clair × normal et dense) :

| | résultat |
|---|---|
| contraste | 234 éléments mesurés, **0 sous le seuil** |
| cibles tactiles | 150 par configuration, **0 sous 44 px** |
| chevauchement de zones cliquables | **0** |
| débordement horizontal | **aucun** |
| erreurs JavaScript | **aucune** |
| dialogues | rôle, nom, focus piégé, Échap, fond figé : **5/5** |

Côté sécurité : aucun secret en clair, permissions minimales et explicites
dans les quatre workflows d'alors — trois depuis la suppression du
récapitulatif hebdomadaire, la propriété tient toujours (`contents: read`
partout sauf le robot) — et le fichier de totaux est écrit dans
`$RUNNER_TEMP`, hors du dépôt.

**Une limite assumée, découverte au passage.** Le robot remet l'ardoise à zéro
*avant* que la notification soit confirmée : si la publication réussit mais que
Discord **et** le push échouent tous les deux, le récapitulatif est perdu. Les
articles, eux, sont publiés et visibles dans l'app — seule l'annonce manque.
Le cas existait déjà pour les articles d'un passage ordinaire ; la pause
nocturne en augmente seulement l'enjeu, puisqu'une nuit entière peut y passer.
Corriger demanderait une seconde écriture après notification réussie, donc un
commit de plus par passage : disproportionné pour une panne simultanée des deux
canaux.

### Une annonce de Rockstar réveille

La pause et « les actus Rockstar sont prioritaires » se contredisaient
précisément sur les cas qui comptent. Les dates le montrent sans appel — sur
les 34 articles officiels de l'historique, ramenés à l'heure de Paris :

```
  02h  █ 1          2023-12-05 02h24  la révélation de GTA 6
  03h  ██ 2         2026-02-16 03h48  Watch Trailer 1 Now
  05h  ██ 2         2026-08-28 03h00  An Extended Look
  09h  ████████████████ 16   ← le routinier du Newswire
  12h-15h ███████████ 11
  21h  ██ 2
```

**Les trois plus grosses annonces de l'histoire du jeu sont tombées entre 2h24
et 3h48.** Une pause qui les retiendrait jusqu'à 5h raterait exactement ce
pour quoi cette veille existe.

Pendant la pause, le robot tourne donc et publie, mais ne notifie **que** pour
un article marqué `official` — le Newswire de Rockstar, sa chaîne YouTube, les
relations investisseurs de Take-Two. Ce n'est pas une heuristique sur le
contenu : c'est l'émetteur, déclaré dans `FEEDS`.

**Le volume autorise une alerte par article.** Mesuré sur l'historique
complet : 34 articles officiels sur 2 183 (1,6 %), répartis sur **15 journées
en presque trois ans**, au pire 4 dans la même journée. C'est la deuxième
exception assumée à la règle « un seul message par passage », après les
alertes de source, et elle se justifie de la même façon.

Deux détails qui font la différence :

- **Le titre de l'article apparaît**, contrairement au récapitulatif. Celui-ci
  annonce un nombre parce qu'un lot de dix articles n'a pas de titre
  représentatif ; une annonce de Rockstar est un évènement unique, et c'est
  son contenu qu'on veut lire sans rien ouvrir.
- **Chaque alerte push a son propre `tag`**, dérivé du lien. Le récapitulatif
  utilise un tag commun qui *remplace* la notification précédente : sans tag
  propre, l'annonce d'un trailer serait effacée en silence par le
  récapitulatif du passage suivant, une demi-heure plus tard. Deux annonces du
  même passage ne s'écrasent pas non plus l'une l'autre.

Le récapitulatif continue de les **compter** (« dont 1 officiel Rockstar ») :
il annonce un volume, les alertes annoncent un contenu. L'amputer le ferait
mentir sur ses chiffres.

Le tri du fil, lui, n'a **pas** bougé : Rockstar a déjà son propre onglet.

**Le bandeau « robot en retard » a fait l'aller-retour.** Quand la pause
sautait les passages, l'écart atteignait légitimement 6h et le seuil de 4h
allumait le bandeau chaque nuit pour annoncer une panne inexistante : il avait
été porté à 7h. Depuis que le robot publie toute la nuit, `generated_at`
avance chaque heure sans interruption — il n'y a plus d'écart à tolérer, et le
seuil est **revenu à 4h**, ce qui rend une vraie panne visible trois heures
plus tôt.

`DEAD_SOURCE_HOURS` n'a pas bougé pour autant : il compte en **heures** et
non en passages, précisément pour être insensible à ce genre de changement
de cadence. (Il est passé de 24 à 12 le 07/10/2026, mais pour une autre
raison : la mesure, pas la cadence.)

### Ce que la simulation a prouvé, et ce qu'elle a d'abord raté

Le garde a été rejoué **hors de GitHub**, en extrayant son script du workflow
et en lui faisant croire, via un faux `date`, qu'on était à un instant choisi.
Son verdict est comparé à la règle attendue, recalculée séparément :

| simulation | instants | divergences |
|---|---|---|
| une année entière, heure par heure, trois déclencheurs | 8 760 | 0 |
| un déclenchement **manuel** à chaque heure de l'année | 8 760 | 0 |
| minute par minute aux frontières 23h→01h et 04h→06h, été et hiver | 1 440 | 0 |
| les deux nuits de changement d'heure, minute par minute | 1 200 | 0 |

Et le décompte qui répond directement à la question posée — *est-ce qu'une
notification peut être bloquée en dehors de la plage ?* — sur les 5 840
passages automatiques d'une année :

```
  heures 00h-04h : 1 086 bloqués,     9 passés (fenêtre de sortie)
  heures 05h-23h :     0 bloqués, 4 754 passés
                       ^^^^^^^^^^
```

**Zéro.** Le total 1 086 + 4 754 = 5 840 recoupe le nombre de passages
automatiques, et la répartition inégale par heure s'explique : 210 jours en
CEST et 155 en CET envoient une même heure de Paris sur deux heures UTC
différentes.

**La première version de cette simulation était fausse et annonçait déjà
« 0 divergence ».** Le script de test lisait ses entrées ainsi :

```bash
while read -r instant declencheur; do   # découpe sur les ESPACES
# ligne lue : "2026-03-01 00:00 schedule"
#   instant     = "2026-03-01"      ← la date seule
#   declencheur = "00:00 schedule"  ← n'existe pas
```

Elle testait donc minuit en boucle avec un déclencheur inexistant, et n'a
jamais vu un seul déclenchement manuel. C'est l'histogramme par heure qui l'a
révélé : il rangeait 8 760 instants dans deux heures seulement, ce qui est
impossible.

**Un chiffre rassurant n'est pas une preuve.** C'est le résultat incohérent
posé à côté qui a montré que le rassurant ne valait rien. Les entrées sont
maintenant séparées par une barre verticale.

## Surveillance : savoir quand le robot s'arrête

GitHub envoie un mail quand une exécution **échoue**. Il n'envoie rien
quand aucune exécution ne **part** — et c'est exactement ce qui s'est
produit fin août 2026 : le robot est resté muet des heures sans que rien
ne le signale. Le bandeau dans l'app ne prévient que si on ouvre l'app.

La parade est un *dead man's switch* : le robot envoie un signal de vie à
chaque passage, et c'est l'**absence** de signal qui déclenche l'alerte.

**Mise en place** (gratuit, une fois) :

1. Créer un compte sur [healthchecks.io](https://healthchecks.io) —
   gratuit jusqu'à 20 surveillances.
2. Créer un check, régler la période sur 1 heure et le délai de grâce sur
   3 heures (le planificateur de GitHub prend du retard, inutile de crier
   au loup au premier créneau manqué).
3. Copier l'URL de ping fournie (`https://hc-ping.com/…`).
4. Dans le dépôt : Settings → Secrets and variables → Actions → New
   repository secret, nommé **`HEALTHCHECK_URL`**.
5. Choisir le canal d'alerte dans healthchecks.io : mail, Discord, ou
   notification mobile.

Sans ce secret, l'étape ne fait rien et le robot fonctionne normalement.
En cas d'échec du job, le robot signale explicitement l'échec (`/fail`)
plutôt que d'attendre l'expiration du délai.

## Planificateur externe : réparer le cron plutôt que le contourner

**En place et vérifié depuis le 28/08/2026.** cron-job.org appelle le dépôt
**toutes les heures** (c'était toutes les 30 min jusqu'au 02/09/2026, voir
plus haut). Il appelle 24 fois par jour, nuit comprise ; ce sont seulement
les *notifications* des cinq passages nocturnes que le workflow retient —
**rien n'a été modifié chez cron-job.org**, et c'est voulu : voir *Pause
nocturne*. La fiabilité a été vérifiée à l'époque de la demi-heure : sur la
nuit du 28 au 29 août, les 22 créneaux sont partis sans exception, à la
minute près. À comparer aux 12 créneaux consécutifs purement abandonnés par
le `schedule` de GitHub la veille.

Le `schedule` de GitHub Actions est *best effort* par conception. GitHub
documente que les exécutions planifiées peuvent être retardées, et purement
abandonnées en période de charge. Le décalage à `7,37` n'a rien changé en
pratique.

Le workflow accepte donc aussi un déclenchement **externe** :

```
POST https://api.github.com/repos/antoniman31/gta6-backend/dispatches
Authorization: Bearer <jeton fine-grained, Contents: read and write>
Accept: application/vnd.github+json

{"event_type": "run-feeds"}
```

N'importe quel planificateur sait envoyer ça — [cron-job.org](https://cron-job.org)
est gratuit et suffit largement. À l'inverse du `schedule` de GitHub,
l'appel part à l'heure dite et l'exécution démarre immédiatement.

Le `schedule` reste actif comme filet de sécurité, à **toutes les 3
heures** : si le planificateur externe tombe, GitHub prend le relais tant
bien que mal. Il était horaire jusqu'au 02/09/2026, mais comme il part à des
moments quelconques, ses passages s'intercalaient entre ceux de cron-job.org
et chacun envoyait sa propre notification. Les deux
ensemble ne créent pas de doublon problématique — la file d'attente
(`concurrency`) sérialise les exécutions, et la publication fusionnante
absorbe les chevauchements.

Note : ce déclencheur demande un jeton avec la permission **Contents**,
plus large que celui du bouton dans l'app (Actions seul). À réserver au
planificateur, pas à mettre dans un navigateur.

## Déclenchement à distance depuis l'app

Le déclencheur planifié de GitHub étant best-effort, il arrive qu'un
créneau saute. L'app permet de relancer le robot depuis le téléphone sans
ouvrir l'onglet Actions.

**Créer le jeton** (à faire une fois, sur GitHub) :

1. Settings → Developer settings → Personal access tokens →
   **Fine-grained tokens** → Generate new token
2. **Repository access** : *Only select repositories* → `gta6-backend`
   uniquement
3. **Permissions** → Repository permissions → **Actions : Read and write**.
   Rien d'autre.
4. Choisir une **date d'expiration**, générer, copier le jeton
5. Dans l'app : ⚙️ Paramètres → *Déclenchement à distance* → coller →
   Enregistrer. Le bouton « Relancer le robot » apparaît alors à côté
   d'« Actualiser ».

**Ce que le jeton peut et ne peut pas faire.** Avec la permission
ci-dessus, il ne sait que lister et lancer des exécutions du workflow. Il
**ne peut pas** modifier le code, lire les secrets, ni toucher au contenu
du dépôt. Au pire, quelqu'un qui le récupérerait pourrait déclencher des
mises à jour de flux.

**Où il est rangé.** Dans sa propre clé `localStorage`
(`gta6watch:github-token-v1`), jamais mélangé à `settings-v1` : il ne part
pas dans l'export OPML et n'est pas effacé par « Réinitialiser les
paramètres ». Le bouton « Oublier ce token » l'efface. Il est propre à cet
appareil et à ce navigateur — c'est aussi la limite du procédé : un jeton
stocké dans un navigateur est lisible par tout script s'exécutant sur la
page, d'où l'insistance sur une portée minimale et une expiration.

**Suivi.** Après déclenchement, l'app interroge GitHub toutes les 10 s
(pendant 10 min maximum) et affiche l'état — en file d'attente, en cours,
terminé — puis recharge les articles dès que l'exécution réussit. Un délai
de garde de 2 minutes empêche d'empiler les demandes : le workflow a de
toute façon une file d'attente côté GitHub.

L'état des cinq derniers passages est visible dans la modale ℹ️. Le dépôt
étant public, cette liste s'affiche même sans jeton (quota anonyme de
l'API GitHub : 60 requêtes/h par adresse IP).

## PWA — installabilité

- **`manifest.json`** — 4 icônes déclarées (`icon-192.png`, `icon-512.png`
  en usage normal, `icon-192-maskable.png`, `icon-512-maskable.png` pour
  Android qui peut rogner l'icône en cercle ou autre forme — la version
  maskable a son texte resserré dans une zone sûre pour ne jamais être
  coupée). Texte "GTA 6 WATCH" avec la police Bebas Neue (libre de droits,
  Open Font License) — jamais le logo officiel Rockstar, qui est une
  marque déposée non réutilisable.
- **`sw.js`** — service worker minimal qui met en cache uniquement le
  squelette HTML (network-first, cache en secours si hors-ligne, jamais
  l'inverse), avec vérification que la réponse est bien valide
  (`response.ok`) avant de la mettre en cache. `feed.json` (les vraies
  données d'actualité) n'est jamais mis en cache — toujours 100% réseau,
  pour ne jamais afficher silencieusement une actu périmée en la faisant
  passer pour à jour.
- **Le panneau Paramètres en trois onglets.** Il faisait **2384 px**, soit
  2,8 écrans, dont **1075 px pour la seule liste des sources** : les réglages
  qu'on touche souvent étaient derrière ceux qu'on ne touche jamais, et
  « Appliquer » n'était atteignable qu'après avoir tout défilé. Découpé en
  **Affichage · Contenu · Avancé**, chaque onglet tient entre 362 et 878 px
  et les boutons restent visibles.

  **La barre réutilise la classe `.tab` du site**, pas une copie qui lui
  ressemble : le panneau suivra donc toute évolution des onglets d'articles
  sans qu'on y pense. C'est le point qui manquait — le panneau avait accumulé
  trois variantes de bouton à lui seul, et **dix attributs `style=` en ligne,
  plus que tout le reste du corps du document réuni**. Ils sont remplacés par
  trois classes. Le sélecteur de thème disait « sélectionné » en contour bleu
  quand les onglets le disent en aplat blanc sur accent : il adopte celui du
  site.

  La liste des sources défile **chez elle** (34 vh) au lieu d'allonger le
  panneau, avec filtre par nom, compteur et tout activer/désactiver. Une
  colonne sous 520 px : à 390 px, deux colonnes tronquaient « Rockstar Games
  (officiel EN) » en « (offi… », indistinguable de la version FR. Les
  explications passent derrière un « ? » — le texte reste dans le DOM, mais
  ne mange plus la moitié de l'écran une fois lu.

  **23 des 24 éléments du panneau sont pilotés par le JS**, et déplacer les
  blocs est exactement le geste qui en fait disparaître un en silence : un
  test vérifie que les 24 identifiants sont toujours présents, qu'aucun
  `getElementById` ne vise un élément disparu, qu'un seul onglet est visible
  au départ, que les boutons utilisent bien `.tab`, et qu'aucun style en
  ligne long n'est revenu.
- **L'état du dernier passage, dans l'app.** `feed.json` publiait déjà
  `generated_at`, `new_this_run`, `hot_count` et `sources_health` — l'app ne
  les regardait pas. Seule la durée manquait côté backend
  (`duration_seconds`). Une ligne sous les deux boutons dit maintenant
  `51 s · 5 nouveaux · 50/50 sources`. Placée **sous les boutons** :
  au-dessus, elle séparait le nombre d'articles des actions qui le
  modifient, alors que ce bloc existe pour les tenir ensemble. Masquée en
  mode de secours, où aucun robot ne tourne : y laisser l'état du dernier
  passage backend annoncerait un état qui n'a plus cours.

  **Une seule ligne, toujours ; une seconde seulement s'il y a un souci**
  (02/09/2026). La ligne du haut a une forme FIXE — durée, nouveaux,
  compteur de sources — dimensionnée pour tenir dans tous les cas. Tout ce
  qui peut s'allonger sans limite descend sur une deuxième ligne, qui
  n'existe pas du tout en régime normal : sources muettes, sources cassées
  avec leurs noms, sources en forte baisse, décodages Google News en échec.

  **Les noms des cassées sont plafonnés à cinq** (`CASSEES_NOMMEES`, depuis
  le 04/09/2026), au-delà elles se comptent : « … et 17 autres ». Le
  04/09 un incident a produit 22 cassées d'un coup et la deuxième ligne
  faisait alors **136 px**, soit huit lignes d'orange qui écrasaient la
  console — mesuré dans le navigateur. Nommer les premières garde ce qui
  sert (savoir LAQUELLE est tombée quand il y en a une ou deux) ; le détail
  complet reste dans `sources_health` et dans le journal du passage.

  Mesuré après correction, sur le cas réel du 04/09 : **136 px → 34 px**,
  deux lignes au lieu de huit, sur un écran de 390 px comme de 320 px.

  Deux morceaux ont dû maigrir pour que le haut tienne. « toutes les sources
  répondent » (28 caractères) est devenu le compteur `50/50 sources` (13),
  qui dit la même chose et continue de dire quelque chose quand il devient
  `46/50` — en orange à ce moment-là. Une source **tarie** répond
  parfaitement, elle n'a simplement rien publié depuis 30 jours : la compter
  en échec afficherait `46/50` en permanence pour un état sain. Et le
  préfixe « passage en » a disparu — 11 caractères, 66 px, c'est lui qui
  faisait déborder la ligne sur un écran de 320 px.

  Mesuré dans Chromium sur 320, 360, 375, 390, 412 et 430 px, avec le cas de
  production, un pire cas plausible et un cas extrême
  (`99 min 59 · 9999 nouveaux · 0/100 sources`) : hauteur de 17 px partout,
  soit une ligne exactement, marge la plus serrée +11 px. La ligne du haut
  est en `white-space:nowrap` — si un morceau s'allonge un jour, il débordera
  visiblement au lieu de repasser sournoisement sur deux lignes.

  **Les deux comptes viennent de `sources_health`, et de lui seul.** Une
  source y porte exactement UN statut, donc « muettes » et « cassées » ne
  peuvent pas se recouvrir. Les compter depuis `sources_silence` annonçait
  « 3 sources muettes · 3 cassées » pour trois sources en tout : **six
  problèmes affichés, trois réels**. Et `sources_silence` ne conviendrait
  plus de toute façon — il ne liste plus les sources muettes mais les
  CHRONOMÈTRES en cours, donc une source qui vient de répondre y reste tant
  que sa reprise n'est pas confirmée sur deux passages.
- **Confirmation avant les gestes sans retour.** Cinq actions n'avaient
  aucun garde-fou : « Tout marquer comme lu », « Oublier ce token »,
  « Réinitialiser les réglages », la régénération des clés VAPID et la
  désactivation du push. Un doigt qui ripe suffisait à effacer un token ou
  une paire de clés, sans annulation possible. Elles passent maintenant par
  `demandeConfirmation()`, qui renvoie une promesse : le focus part sur
  **Annuler**, Échap et un clic sur le fond répondent tous les deux non, et
  le bouton de validation est **souligné en rouge, pas rempli** — une
  confirmation ne doit pas se cliquer par réflexe.

  **La coche ✓ des cartes en est exemptée, volontairement.** C'est le geste
  le plus fréquent de l'app, il est réversible d'un second clic, et le faire
  passer par une fenêtre le rendrait insupportable. Un test verrouille cette
  exemption pour qu'on ne l'« harmonise » pas par distraction.

- **Un seul endroit décide ce qui est affiché.** `articlesAffiches()`
  applique dans l'ordre l'onglet, la langue, le filtre lu/nouveau, la
  recherche, puis le plafond d'affichage — et tout ce qui compte des
  articles part de là. La confirmation de « Tout marquer comme lu » annonçait
  auparavant **tous** les articles affichés au lieu des seuls non lus : sur
  l'onglet RockstarMag avec 29 non lus sur 247, elle proposait de marquer les
  247. Elle ne cible plus que les articles dont l'état change réellement, et
  annonce les deux nombres (« 29 non lus parmi les 247 affichés »).

- **Images différées et repères de jour collants.** Les vignettes et favicons
  portent `loading="lazy" decoding="async"` — le navigateur ne télécharge que
  ce qui approche de l'écran. Les libellés de jour restent collés en haut
  pendant le défilement (`position:sticky`), pour qu'on sache toujours de
  quelle journée on lit les articles. Vérifié dans un vrai navigateur, pas
  seulement dans le balisage : la première version du test passait sur une
  étiquette qui avait déjà quitté l'écran par le haut.

- **Recharger l'app sans la tuer.** Le service worker sert bien le squelette
  en réseau-d'abord, mais il n'intercepte que les requêtes de **navigation**
  — et une PWA installée n'en fait plus aucune après son lancement.
  « Actualiser » et le tirer-pour-rafraîchir vont chercher `feed.json`,
  jamais le HTML. Le
  code de l'app servi restait donc celui du démarrage jusqu'à ce qu'on tue
  l'app et qu'on la relance.

  Une requête **HEAD** sur `index.html` (quelques octets, pas les ~150 Ko du
  fichier) relève l'`ETag` au démarrage, puis le compare à chaque
  vérification — au plus une fois par minute, greffée sur « Actualiser ».
  S'il a changé, un bandeau « Nouvelle version disponible » propose de
  recharger ; le bouton existe aussi en permanence dans les Paramètres, pour
  forcer. `location.reload()` **est** une navigation : le service worker la
  voit passer et va chercher le HTML sur le réseau.

  L'`ETag` de GitHub Pages change à chaque déploiement : pas de numéro de
  version à incrémenter à la main, donc pas d'oubli possible. Repli sur
  `Last-Modified` puis `Content-Length` ; si le serveur n'envoie aucun des
  trois, ou si la requête échoue (hors-ligne), la détection reste
  **silencieuse** plutôt que de signaler à tort. Un rechargement ne coûte
  rien : réglages, articles, lu/non-lu et position de lecture vivent dans
  `localStorage`.

  Limite connue : GitHub Pages sert via un CDN dont le cache tient quelques
  minutes. Le `no-store` contourne le cache du navigateur, pas celui de
  GitHub — un rechargement lancé juste après un déploiement peut encore
  servir l'ancienne version. Le bandeau aide justement là : il n'apparaît
  qu'une fois le CDN réellement basculé.

## Diagnostiquer, sans réécrire l'outil à chaque fois

Deux outils sont nés d'une panne, ont servi une fois et ont été jetés — puis
il a fallu les regretter. Ils vivent désormais **dans** le projet, à
l'endroit qui les empêche de diverger ou de disparaître.

- **`python fetch_feeds.py --sonde <url>`** — dit ce qu'une URL renvoie
  réellement, sans rien écrire. C'est un **mode du robot**, pas un script à
  côté : elle emprunte `collect_feed_items`, donc le même agent utilisateur,
  le même délai maximal, le même filtre, les mêmes verdicts. Elle ne peut
  pas annoncer autre chose que ce que le robot verra au prochain passage.

  Cinq verdicts, là où « 0 entrée » ne disait rien : **OK**, **VIDE** (flux
  valide sans article), **PAS UN FLUX** (page de blocage, ou URL qui ne sert
  plus de RSS), **INJOIGNABLE** (aucune réponse HTTP), **INCHANGÉ** (304).

  Quand la réponse est **PAS UN FLUX**, la sonde va plus loin : elle relit la
  page et en extrait les `<link rel="alternate">`, c'est-à-dire les flux que
  le site **déclare lui-même**. Lui passer une page d'accueil suffit donc à
  obtenir la bonne adresse, au lieu d'essayer des chemins au hasard. C'est
  ainsi qu'ont été trouvées celles de Clubic et de TweakTown le 15/09/2026.

- **Le workflow `sonde.yml`** — la même sonde, mais lancée depuis un runner
  GitHub : onglet Actions → *Sonder des flux candidats* → *Run workflow*, on
  colle les adresses séparées par des espaces.

  **C'est souvent le seul chemin praticable, et l'oublier coûte cher.** Le
  15/09/2026, trois sources devaient être diagnostiquées depuis une machine
  dont le réseau bloquait `news.google.com` : la sonde en ligne de commande y
  répondait INJOIGNABLE pour une raison qui n'avait rien à voir avec les
  sources. Le diagnostic a donc été **déduit** du code et des données
  enregistrées, alors qu'il pouvait être **mesuré** — ce workflow existait
  déjà. La conclusion s'est trouvée juste ; la méthode ne l'était pas.

  **Et elle dit vers où le flux a déménagé.** feedparser suit les
  redirections et expose l'adresse finale : quand elle diffère de l'URL
  demandée, c'est exactement ce qu'il faut recopier dans `FEEDS`. Sans cette
  ligne, une redirection vers une page d'accueil ne produit qu'un code 301
  et « 0 entrée » — on sait que ça a bougé, pas où. C'est arrivé le
  30/08/2026 sur IGN (302) et Kotaku (301), et il a fallu un passage de plus
  pour l'apprendre.

  La distinction INJOIGNABLE / PAS UN FLUX n'est pas cosmétique :
  `feedparser` range une panne réseau au même endroit qu'un XML mal formé.
  Les confondre revient à accuser l'URL quand c'est le réseau qui n'a pas
  répondu.
- **`python audit_donnees.py`** — voir la liste des scripts plus haut.

**Détecter la dégradation, pas seulement la mort.** Une source qui passe de
30 entrées à 3 reste « ok » : elle répond, elle renvoie quelque chose. Elle a
pourtant perdu 90 % de sa couverture, et rien ne le signalait. Le volume des
**12 derniers passages** est donc conservé par source
(`sources_entries_history`, en chaîne compacte `"20,20,18"` — une liste JSON
mettrait une ligne par valeur dans un fichier committé à chaque passage). Une source est dite en baisse quand ses **3 derniers passages**
tombent sous **35 %** de sa médiane habituelle, et seulement si cette
médiane atteint **8 entrées** : sans ce plancher, une petite source qui
varie normalement déclencherait à tout bout de champ. Les réponses 304 ne
sont pas empilées — elles ne disent rien du volume, et les compter comme des
zéros ferait chuter la référence de toutes les sources bien élevées.

## Notifications — historique des deux systèmes testés

**Discord** — actif, fonctionnel, confirmé en conditions réelles.

UN SEUL message récapitulatif par exécution (nombre de nouveaux articles +
lien cliquable vers le site), jamais un message par article, jamais de titre
d'article — même texte que la notification push, voir plus haut. Aucun envoi
s'il n'y a rien de neuf, aucun envoi au tout premier lancement. Jusqu'à 3
tentatives en cas d'erreur temporaire (429 rate-limit : le délai indiqué
par Discord est respecté ; 5xx serveur : backoff 2s/4s/8s) ; les erreurs
définitives ne sont pas retentées.

L'envoi est fait par `discord_notify.py`, dans une étape de workflow
distincte qui ne s'exécute qu'**après une publication réussie**. Le robot
se contente de déposer la liste des nouveaux articles dans
`$NEW_ITEMS_FILE`. Auparavant l'envoi partait de `fetch_feeds.py`, donc
avant le push : quand la publication échouait, Discord annonçait des
articles jamais publiés, que l'exécution suivante redétectait et
réannonçait. Conséquence assumée : un `python fetch_feeds.py` lancé à la
main en local ne notifie plus.

**ntfy.sh** — testé puis abandonné. Le serveur confirmait systématiquement
l'envoi (200 OK) mais ne relayait jamais les messages jusqu'au téléphone,
même avec un payload minimal (juste topic + message, sans aucun champ
optionnel). Cause probable, documentée par ntfy lui-même : fail2ban ou
rate-limit silencieux sur les adresses IP partagées des runners GitHub
Actions — un problème structurel, pas un souci de configuration. Le code
correspondant a été entièrement retiré (aucune trace, ni active ni en
commentaire).

## Limites connues et assumées

- **Historique glissant, pas permanent** — une profondeur de 30 jours
  (`MAX_HISTORY_DAYS` dans `feed_store.py`), bornée entre 1 500 et 12 000
  articles, pas un vrai historique complet depuis toujours. Les officiels
  Rockstar, RockstarMag et les actualités majeures y échappent.
- **Poids de `feed.json`** — 2,8 Mo au 14/10/2026, 9,4 Mo au plafond dur, et
  jamais au-delà. L'ouverture de l'app n'est de toute façon pas concernée
  (elle charge `feed-recent.json`), mais toute recherche déclenche le
  téléchargement de l'historique complet.
  Côté dépôt en revanche il n'y a pas de problème : Git ne stocke que les
  lignes changées (~30 à 90 lignes par passage), et l'ensemble du dépôt
  tient dans **4,5 Mo compactés pour 540 commits** (mesuré le 04/09/2026).
- **Deux définitions de sources** — la liste `FEEDS` (Python, source de
  vérité) et `DEFAULT_FEEDS` (JS, utilisé uniquement par le mode de
  secours) doivent être synchronisées manuellement si une source est
  ajoutée ou retirée. Impossible à éliminer complètement sans casser
  l'autonomie du mode de secours, qui a justement besoin des vraies URLs
  même quand `feed.json` (qui pourrait autrement centraliser cette liste)
  est inaccessible. `check_sources_sync.py`, exécuté en CI, garantit au
  moins que les deux copies ne peuvent plus diverger sans que ça se voie.
- **Deux algorithmes de déduplication légèrement différents** — le
  backend Python utilise `SequenceMatcher`, le mode de secours JS une
  comparaison par tokens. Comme le backend est la source principale et le
  mode de secours n'intervient qu'en cas de panne, ce n'est pas un vrai
  risque pratique.
- **Reddit r/GTA6 : essayé, retiré.** Ajouté le 29/08/2026 en version
  « meilleurs posts du jour » plutôt que « tous les nouveaux », précisément
  pour limiter le bruit. Insuffisant : le premier passage a remonté 25
  publications, dont « Sums up people born after 2002 lmao ». Un forum
  communautaire n'a pas la même densité d'information qu'une rédaction, et
  aucun réglage de tri ne corrige ça. Les 25 articles importés ont été
  retirés avec la source.
- **Millenium, XboxEra et Xbox-Mag : retirées faute de résultats.** Leurs
  recherches Google News renvoyaient zéro entrée. Deux causes possibles,
  indiscernables depuis l'environnement d'ajout : domaine mal orthographié,
  ou absence d'articles GTA 6 indexés pour ce domaine. Retirées plutôt que
  laissées muettes — une source qui ne rapporte rien déclenche l'alerte de
  source morte à répétition et brouille le signal.
- **17 sources ajoutées le 29/08/2026 sans que leur URL ait pu être
  testée.** L'environnement depuis lequel elles ont été ajoutées n'avait
  accès à aucun de ces sites. Elles passent donc toutes par une recherche
  Google News restreinte au domaine — le seul format dont la validité était
  certaine, déjà éprouvé par sept sources en production — plutôt que par le
  flux RSS natif de chaque site, dont le chemin varie (`/feed`, `/rss`,
  `/rss.xml`…) et aurait été deviné. Une source dont le domaine serait
  erroné renvoie zéro entrée, bascule en « muette » et déclenche l'alerte
  de source morte sous trois heures : l'erreur se signale d'elle-même.
  Contrepartie : Google News passe de 6 à 23 flux interrogés toutes les 60
  minutes — 20 aujourd'hui, après le retrait de Millenium, XboxEra et
  Xbox-Mag, soit 40 % des 50 sources sur un seul fournisseur — la plus
  grosse dépendance qui reste, désormais loin devant toutes les autres.
  Le plafond de 3 files simultanées par domaine tient (aucune requête
  parallèle supplémentaire vers Google), mais un éventuel rate-limit se
  verrait sur ces sources en premier.
- **rss.app : neuf sources dessus, épuisé d'un coup.** RockstarMag,
  RockstarINTEL, IGN, GameSpot, Polygon, Kotaku, GamesRadar+, Rock Paper
  Shotgun et Eurogamer y passaient — **18 % des sources sur un seul
  fournisseur gratuit**. Le 29/08/2026 vers 13h00 UTC, les neuf se sont
  tues simultanément : d'abord des flux valides mais vides, puis un franc
  **HTTP 402 Payment Required**. Quota épuisé, pas une panne : rien ne
  serait revenu.

  Les neuf sont passées aux **flux natifs des sites**, chaque URL vérifiée
  au préalable depuis un runner GitHub (une sonde jetable, 26 candidates
  testées, supprimée une fois le choix fait) plutôt que devinée. Deux pièges que ce sondage a évités :
  RockstarINTEL doit rester **sans `www`** (les variantes `www.` échouent
  au handshake TLS côté serveur), et GameSpot rapporte deux fois plus sur
  `/feeds/news/` que sur `/feeds/game-news/`. Aucun doublon à la bascule :
  rss.app relayait les liens d'origine des articles, donc l'index par lien
  a reconnu l'existant. Les 50 sources se répartissent maintenant sur
  **30 domaines distincts au lieu de 20**.

  La leçon vaut au-delà de rss.app : `feedparser` ne lève pas d'exception
  sur une panne réseau (il la range dans `bozo`, au même endroit qu'un XML
  mal formé) et avale une page HTML sans protester — `bozo` reste faux et
  la liste d'entrées est vide, **exactement comme un flux valide mais
  vide**. Seul le champ `version` les sépare. C'est cette distinction
  qu'une sonde doit faire, et le premier réflexe si une source se tait à
  nouveau : la refabriquer plutôt que deviner des URL de remplacement.
- **GTAForums et GTA Base** — jamais intégrés, ces deux sites bloquent
  activement les accès automatisés, y compris depuis un vrai serveur (pas
  seulement un navigateur).
- **Diagnostiquer une source qui ne rapporte rien.** Le tableau
  `sources_health` de `feed.json` le permet sans toucher au code : comparer
  `entries_fetched` (ce que le flux renvoie vraiment) au nombre d'articles
  de cette source dans l'historique. Un flux qui renvoie beaucoup et ne
  produit rien n'est pas cassé — il est hors sujet.

  Cas d'école, VG247 le 29/08/2026 : **25 articles récupérés par passage,
  zéro retenu**. Son flux rss.app était un flux VG247 *généraliste* (tout
  le catalogue du site) ; le filtre faisait exactement son travail en
  rejetant tout. Retirer la source aurait été le mauvais geste : vérifié
  au passage, **aucun** article vg247.com n'arrivait non plus par les
  autres flux, donc la couverture manquait réellement. L'URL a été
  remplacée par une recherche Google News restreinte au domaine, sur le
  même modèle que les sources officielles.

  **Le remplacement n'a rien changé, et c'est l'information utile.** Au
  passage n°207 du 29/08/2026 : 100 entrées récupérées, **zéro retenue**,
  et toujours aucun article vg247.com dans l'historique — 764 jours depuis
  le dernier. Le diagnostic « le flux marche, le site ne publie pas sur
  GTA 6 » se confirme donc sur deux formats de flux différents.

  **La source a d'abord été gardée, puis retirée le 15/09/2026.** L'argument
  « elle ne coûte qu'une requête » tenait tant que le doute portait sur le
  flux. Il ne tenait plus après une troisième mesure, 781 jours après le
  dernier article vg247.com : ce n'est plus une source qui dort, c'est une
  source qui ne couvre pas le sujet. Xbox Wire est partie avec elle, pour
  la raison inverse et aussi nette — **zéro article depuis son ajout**,
  jamais un seul. Voir *Retirer une source, et ce qu'elle laisse derrière
  elle*.
- **Miniatures Google News** — un léger pourcentage d'articles n'a pas de
  miniature si le site source bloque les robots ou n'a pas de balise
  exploitable. Comportement normal, pas un bug.
- **Fichier HTML monolithique** — `index.html` regroupe CSS, HTML et JS
  dans un seul fichier de ~3900 lignes plutôt que d'être séparé en
  plusieurs fichiers. Choix assumé : ça simplifie l'upload manuel (un seul
  fichier à remplacer au lieu de plusieurs à garder synchronisés), au
  prix d'un fichier plus long à parcourir si besoin d'y retoucher.

## Décisions prises, et ce qu'elles engagent — 22/09/2026

Trois décisions issues d'un audit complet. Elles sont ici plutôt que dans un
fil de discussion parce que c'est le seul endroit où elles survivent.

### Le projet continue après la sortie — c'est une veille, pas un compte à rebours

GTA6_WATCH ne s'arrête pas le 19/11/2026 : il devient une veille du jeu
(mises à jour, DLC, GTA Online).

**Cela renverse un arbitrage.** Le DÉCOUPAGE de l'historique en fichiers
mensuels, plutôt qu'un seul `feed.json` — à ne pas confondre avec la
pagination de l'affichage, qui existe déjà et sert tout autre chose — avait
été écarté comme trop lourd pour un projet visant une date. Ce motif tombe.
Un fil qui tourne pendant des années finira par rendre le plafond glissant
insatisfaisant quel que soit son réglage : chercher ce qui s'est dit d'un DLC
six mois plus tôt ne rentrera jamais dans la fenêtre glissante. Ce n'est pas décidé,
mais ce n'est plus « trop gros pour ce projet ».

Deux conséquences à prévoir. **Les sources devront être revues** : celles qui
couvrent une attente ne sont pas celles qui couvriront des correctifs et du
multijoueur. Et **la profondeur de la fenêtre** sera à reconsidérer, le
rythme d'une veille n'ayant rien à voir avec celui d'un compte à rebours.
(Elle l'a été depuis : quinze jours au moment où ces lignes ont été
écrites, trente aujourd'hui.)

### Fait le 22/09 : le filtre d'entrée est aligné sur la fenêtre gardée

**Le problème.** `MAX_ARTICLE_AGE_DAYS` acceptait quarante-cinq jours à
l'entrée, alors que l'historique n'en garde que la profondeur visée. Tout
article situé entre les deux était réabsorbé à chaque passage, pris pour
neuf, puis élagué aussitôt. Le correctif du matin l'avait fait taire — il
n'était plus ni annoncé ni compté — mais il était toujours décodé et
dédupliqué pour rien.

**Le correctif.** `feed_store.plancher_de_retention()` calcule la date du
plus vieil article ordinaire que l'historique garde effectivement, et
`merge_results` refuse à l'entrée tout ce qui est plus ancien. Le plancher
ne se calcule que si l'historique est plein (`len(items) >=
taille_historique_visee(items)`) : tant qu'il ne l'est pas, rien n'est
élagué, donc rien ne doit être refusé. Une première version appelait
`cap_items` pour voir ce qui serait coupé — elle ne s'est jamais déclenchée,
puisque l'historique stocké est déjà plafonné : il n'y avait jamais rien à
couper.

**Les trois familles protégées passent toujours**, quelle que soit leur
date : les articles officiels de Rockstar, ceux de RockstarMag, et les
sujets chauds (au moins trois sources). Le filtre appelle exactement le même
`item_protege()` que l'élagage — c'est ce qui garantit que les deux ne
peuvent pas diverger.

**Vérifié par équivalence, pas par raisonnement.** Le vrai historique a été
rejoué deux fois, avec et sans le filtre :

```
sans filtre : 1500 articles publiés
avec filtre : 1500 articles publiés, 150 refusés à l'entrée
FICHIER PUBLIÉ IDENTIQUE : True
  l'officiel vieux est conservé  : True
  le RockstarMag vieux conservé  : True
  les 20 récents sont conservés  : 20/20
```

**Ce que ça rapporte, honnêtement.** Pas les vingt secondes annoncées plus
haut : le travail évité est du décodage de texte, pas du réseau, et il se
compte en quelques secondes par passage. Le vrai bénéfice est ailleurs — le
pipeline arrête de faire un travail qu'il défait aussitôt, et le nombre
d'entrées refusées est désormais imprimé dans le journal, ce qui rend le
gaspillage visible au lieu d'être à déduire. Ce gain grandit avec le volume :
le plafond étant adaptatif, la fenêtre rétrécit le jour de la sortie, et ce
sont les sources LENTES qui alimentent l'écart — **29 sources sur 60**
produisent dix articles ou moins sur la fenêtre, donc leurs cent entrées
couvrent des mois.

**Pourquoi maintenant et pas en octobre**, comme il était écrit ici le matin
même : attendre n'achète rien. Le correctif touche le filtre d'entrée,
l'endroit où une erreur ne se voit pas — un article qui n'arrive jamais ne
manque à personne. C'est précisément un argument pour le poser tôt : poser
aujourd'hui donne huit semaines d'observation avant la sortie, poser en
octobre en donne quatre. La version d'origine de ce paragraphe se
contredisait.

### Fait le 22/09 : un article ne peut plus être daté de 1970

L'historique contenait un article daté du 01/01/1970 — une date d'époque
Unix produite par un flux dont le champ `date` était vide ou illisible, et
que `normalize_date` convertissait fidèlement. Un tel article tombe tout au
fond du tri et n'en remonte jamais ; avec le plancher de rétention il aurait
en plus été refusé à l'entrée à chaque passage.

Trois verrous, parce qu'un seul n'aurait traité qu'un des trois cas :

1. `normalize_date` refuse désormais `DATE_FLOOR` et renvoie `None` plutôt
   qu'une date fausse ;
2. `date_ou_premiere_vue()` donne à l'article sans date exploitable
   l'instant où le robot l'a vu pour la première fois — ce qui est faux de
   quelques heures au pire, au lieu de faux de cinquante-six ans ;
3. `repare_dates_epoque()` fait la même chose rétroactivement sur
   l'historique déjà écrit. La passe est idempotente : vérifié sur le vrai
   fichier, 1 article corrigé au premier passage, 0 au second.

### Fait le 22/09 : les deux lecteurs de liaison sont mutualisés

`lire_liste()` et `lire_totaux_recap()` existaient en double, à l'identique,
dans `push_notify.py` et `discord_notify.py`. Ils vivent maintenant dans
`feed_store.py` et les deux modules les y prennent. Ce n'est pas une
économie de lignes : c'est la garantie que le compte annoncé sur Discord et
le compte annoncé en notification push ne peuvent plus diverger par
divergence de code. Un test vérifie que les quatre références pointent bien
vers la même implémentation.

### La cadence reste horaire, sortie comprise

Pas d'accélération pour le 19/11. Décision cohérente avec ce qui a été
mesuré : le délai médian de 54 minutes vient à 47 minutes de la cadence, et
le code n'y pèse que 3 %. Une cadence à quinze minutes diviserait le délai
par sept, mais multiplierait par quatre les commits, les déploiements et les
notifications — pour une veille qu'on consulte quand on y pense, pas en
direct.

## Les trois chantiers de la veille durable — 22/09/2026

Les décisions ci-dessus laissaient trois sujets ouverts : la profondeur de
l'historique, la révision des sources, le découpage de l'archive. Les trois
ont été mesurés le même jour, parce qu'ils se décident sur les mêmes
chiffres — et la mesure a renversé l'ordre dans lequel je comptais les
prendre.

### Ce que l'historique contient vraiment

Avant tout arbitrage, le décompte sur les 1500 articles en fenêtre :

| ancienneté | articles |
|---|---|
| moins de 24 h | 80 |
| 1 à 3 jours | 122 |
| 3 à 7 jours | 669 |
| 7 à 15 jours | 520 |
| plus de 15 jours | 109 |

Les 109 derniers sont exactement les familles protégées — officiels,
RockstarMag, sujets chauds — que l'élagage épargne. La fenêtre de quinze
jours, elle, était pleine à ras bord : **79 articles par jour en médiane,
94 en moyenne**, soit ~1400 ordinaires sur quinze jours pour un plancher à
1500. Autrement dit le plancher commandait et la profondeur visée n'avait
jamais eu l'occasion de servir.

### Sauf que ça ne marchait pas : le calcul était circulaire

**Le passage de 15 à 30 jours n'a rien changé du tout.** Constaté le jour
même, après la fusion, en vérifiant la sortie du robot en production plutôt
qu'en se fiant à la suite de tests : la fenêtre gardait ses 1500 articles et
ses 14 jours, exactement comme avant.

**La cause.** `taille_historique_visee` comptait les articles DÉJÀ STOCKÉS
qui tombaient dans la fenêtre. Or cette liste est elle-même plafonnée par le
nombre que la fonction rend. Le calcul se mordait la queue. Quarante-cinq
jours de robot simulés sur le vrai historique, avec l'ancien calcul :

| débit | gardés | profondeur obtenue |
|---|---|---|
| 40/jour | 1500 | 33 j |
| **94/jour** (le régime réel) | **1500** | **14 j** |
| 142/jour | 1500 | 9 j |
| 200/jour | 4000 | 19 j |

Le seuil de bascule se calcule : la visée ne dépassait 1500 que si l'apport
d'un passage suffisait à faire franchir ce nombre aux articles ordinaires
stockés — soit un débit supérieur au nombre de protégés, **142 aujourd'hui**.
En dessous, la fenêtre était gelée au plancher et `MAX_HISTORY_DAYS` n'avait
**aucun effet, quelle que soit sa valeur**. Le réglage était décoratif depuis
le jour de sa création.

**Le correctif.** La visée part maintenant du **débit observé** — la médiane
des articles ordinaires par jour sur les sept jours RÉVOLUS — multiplié par
la profondeur voulue. Le débit, lui, ne dépend pas de ce qu'on garde.

Deux détails qui comptent :

- **le jour en cours est exclu.** Il est incomplet par construction : à midi
  il ne porte que la moitié de ses articles, et le compter tirerait la
  mesure vers le bas à chaque passage de la matinée ;
- **la médiane, pas la moyenne.** Le 18/09 a produit 300 articles quand la
  médiane de la semaine est à 94. Une moyenne aurait laissé ce seul jour
  élargir la fenêtre d'un tiers, puis la laisser rétrécir dès qu'il sort de
  la mesure — l'historique respirerait au rythme des journées d'annonce au
  lieu de suivre le régime de fond.

**Et les DEUX estimations sont gardées, la plus généreuse gagne.** Le débit
dit ce que la fenêtre *devrait* contenir, le comptage ce qu'elle contient
*déjà*. Le débit seul jetterait ce qu'on a la place de garder : un afflux
massif sur un historique jeune n'a aucun jour révolu à mesurer, le débit
vaut zéro, et il faudrait couper au plancher des milliers d'articles tous
publiés dans la fenêtre. **C'est un test de la suite qui l'a dit**, pas une
relecture — celui du plafond après fusion, qui a viré au rouge dès la
première version du correctif.

La même simulation, avec le nouveau calcul :

| débit | avant | après |
|---|---|---|
| 40/jour | 1500 / 33 j | 1500 / 33 j |
| **94/jour** | 1500 / **14 j** | 2820 / **28 j** |
| 142/jour | 1500 / **9 j** | 4000 / **27 j** |
| 200/jour | 4000 / 19 j | 4000 / 19 j |
| 500/jour | 4000 / 7 j | 4000 / 7 j |

Les gros débits sont inchangés — le plafond dur reprend la main et la fenêtre
rétrécit, ce qui protège le fichier le 19/11.

**Ce qui manquait pour l'attraper.** La suite vérifiait la FONCTION de calcul,
et elle la vérifiait correctement. Personne ne vérifiait que le robot, en la
rejouant passage après passage, arrivait quelque part. Le nouveau contrôle
`test_la_profondeur_est_reellement_atteinte` rejoue quarante-cinq jours de
cap et regarde la profondeur obtenue — c'est la seule forme de test qui
pouvait voir une boucle fermée sur elle-même.

**Conséquence immédiate, à ne pas prendre pour une panne.** La visée est
passée à ~2790 alors que l'historique n'en contient que 1500 : il n'est donc
plus « plein », le plancher de rétention se met en retrait (`None`) et les
~300 refus par passage tombent à zéro le temps que la fenêtre se remplisse.
Les deux mécanismes se composent comme prévu — le plancher ne refuse que ce
qui serait élagué, et pour l'instant rien ne l'est.

### Le raisonnement qui a mené au réglage — et qui, lui, tenait

Je m'attendais à devoir arbitrer. La mesure dit qu'il n'y avait pas
d'arbitrage à faire, pour une raison que j'avais sous les yeux sans la
voir : **l'ouverture de l'app ne lit pas `feed.json`**. Elle lit
`feed-recent.json`, 300 articles, dont la taille ne dépend pas de la
profondeur. Le fichier complet ne part que sur la recherche et sur « Tout
charger ».

Les trois coûts que je redoutais ont été vérifiés un par un, et aucun ne
tient :

- **le dépôt git** : un commit du robot pèse son *delta*, et le delta suit
  le nombre d'articles qui ont changé, pas la profondeur de l'historique.
  Mesuré : 1028 passages, 1,5 Mo de `feed.json` réécrit à chaque fois, et le
  pack entier fait **7,2 Mo** ;
- **la déduplication** : ses deux passes sont déjà bornées indépendamment de
  l'historique — `FENETRE_MAX` à 5000 et `FUSION_RETRO_MAX` à 3000 ;
- **le téléphone** : inchangé à l'ouverture, par ce qui précède.

Reste le seul coût réel, le téléchargement du fichier complet à la
recherche : ~1,5 Mo devient ~2,6 Mo bruts, 465 Ko devient ~800 Ko une fois
compressés. Sur une action explicite.

`MAX_HISTORY_DAYS` passe donc de 15 à **30**, les deux bornes inchangées.
Le plafond dur de 4000 devient mordant à partir de 134 articles/jour au lieu
de 267 — c'est voulu : c'est lui qui protège le fichier le jour de la sortie.
Le test du plafond, qui n'exerçait que deux de ses trois branches, les
exerce maintenant toutes les trois, et **calcule ses débits à partir de
`MAX_HISTORY_DAYS`** au lieu de les coder en dur — sans quoi il aurait
recommencé à mentir au prochain réglage.

### La fenêtre respirait au rythme de l'horloge — 15/10/2026

**La question d'Antoni, devant son téléphone** : « Pourquoi j'ai 10 articles
non lus, ça me dit que depuis la dernière visite il y a que 5 nouveaux
articles ? » Les deux compteurs ne disaient pas la même chose, et aucun des
deux n'était cassé : le fil lui-même rejouait les mêmes articles.

**Ce qu'on a mesuré.** En relisant les **29 versions successives de
`docs/feed.json`** écrites par le robot le 14/10 — pas une simulation, les
vrais commits :

| | |
|---|---|
| taille de l'historique dans la journée | 3 390 → 3 650 |
| articles sortis de l'historique | **337** |
| articles **revenus** après être sortis | **113** |

Trois retours groupés : 63 articles à 13 h 02, 45 à 15 h 02, 4 à 16 h 02 —
chacun juste après une descente. Des articles récents, pas des vieux :
Reddit, gta6times, rockstaractu, du jour même.

**La cause.** `debit_quotidien` rangeait les articles par âge en jours
**entiers depuis l'instant du passage**. À 11 h, un article d'avant-hier
13 h compte dans le seau « 1 jour » ; à 14 h il bascule dans le seau
« 2 jours ». La médiane saute, et la fenêtre visée — débit × 30 — saute avec
elle. En recalculant la cible sur le contenu réel de l'historique à chacun
de ces 29 passages :

| mesure | cible sur la journée | descentes |
|---|---|---|
| par âge glissant | 3 390 → 4 830 | **14**, la pire de 180 |
| par jour civil (Paris) | **4 170 partout** | **0** |

Et une descente ne fait pas que retirer des articles : elle relève aussi le
**plancher d'entrée**, qui sort du même calcul, donc elle refuse en prime ce
que les flux servent encore. C'est ce qui explique que des articles *du
jour* disparaissent puis reviennent — ils n'étaient pas vieux, ils étaient
sous un plancher qui venait de monter.

**Le correctif, en deux morceaux.**

1. **Le débit se mesure en journées civiles**, sur le fuseau de Paris —
   celui que le robot utilise déjà pour sa pause nocturne. Le pas existe
   toujours, mais il tombe à minuit, une fois, au lieu de n'importe quand
   dans la journée. Repli explicite sur UTC si les données de fuseaux
   manquent : l'artefact reviendrait en partie, mais le robot ne s'arrête
   pas pour ça.
2. **Une mémoire des élagués** (`elagues-recents.json`, 15 jours, 5 000
   entrées au plus) : un article déjà sorti de l'historique et resservi par
   sa source reprend sa place, mais **ne recompte pas comme neuf** — ni dans
   le total, ni dans le décompte par source. La cause de fond est corrigée
   au point 1 ; cette mémoire tient même si la fenêtre bouge pour une vraie
   raison — une semaine creuse, une grosse source qui tombe.

**Ce qui a été écarté, et il faut le dire.** Un troisième morceau était
prévu et validé : faire rétrécir la fenêtre **par petits pas** au lieu d'un
coup. Il a été écrit deux fois et retiré deux fois. Un pas fixe par passage
dépend de la fréquence des passages, réglée **hors du dépôt** (30 jours
demandés donnaient 39 jours obtenus) ; un pas proportionnel casse une
équivalence qui porte tout le filtre d'entrée — *le plancher vient du même
calcul que le plafond, donc tout article refusé aurait été retiré à la fin
du même passage, et les deux chemins doivent donner le MÊME résultat*. Avec
un plafond qui descend plus lentement que le plancher, ce n'est plus vrai.
Cinq contrôles l'ont dit. Non livré.

**Le contrôle qui verrouille ça** : à corpus figé, on balaie les 24 heures
d'une journée et on exige une amplitude de **zéro** et aucune descente.
Vérifié capable d'échouer — en remettant la mesure par âge, il rend 300.

### « Depuis ta dernière visite » comptait la publication, pas l'arrivée — 16/10/2026

> **BLOC RETIRÉ le 16/10/2026**, et le champ `vu_le` avec lui. Antoni :
> « ça ne sert à rien ». Ce qui suit raconte pourquoi le compte était
> faux tant que le bloc existait ; la section de retrait est plus bas.

Suite directe de la section précédente. Une fois l'oscillation de la
fenêtre corrigée, il restait l'autre moitié de l'écart entre les deux
compteurs d'Antoni : le bloc « Ce que j'ai raté » comparait la **date de
publication** d'un article à l'heure de la dernière visite. Un article
publié avant ta visite mais **remonté après** était donc invisible, alors
qu'il est neuf pour toi.

**La mesure, et la correction d'un chiffre que j'avais annoncé trop vite.**
En relisant les 185 passages de la semaine (1 148 articles apparus), j'ai
d'abord dit « 10 % des arrivées ont plus de 24 h de retard, soit ~16 par
jour ». C'était faux : la quasi-totalité de ces 10 % sont des articles que
l'app **ne charge jamais**.

| | articles/semaine |
|---|---|
| arrivées totales | 1 148 |
| **dans** la fenêtre que l'app charge | 1 039 |
| … dont plus de 12 h de retard | **25** |
| … dont plus de 24 h de retard | **7** |
| hors de cette fenêtre | 109 — âge médian **849 h** |

Le vrai gain est donc de **un à quatre articles par jour** selon le rythme
de visite, pas seize. Les 109 hors-fenêtre sont des reprises tardives de
Google News, vieilles de 35 jours en médiane : `feed-recent.json` garde les
300 articles les **plus récents par date**, et ces articles-là n'y entrent
pas. Les repêcher aurait demandé de changer la règle du fichier allégé pour
~5 articles par jour, majoritairement des fiches produit du Rockstar Store.
Écarté, mesure à l'appui.

**Le champ `vu_le`, et où il ne doit surtout pas se poser.** Le robot écrit
l'instant de découverte au seul endroit où un article est reconnu
réellement neuf — `merge_results`, à l'ajout dans `newly_added`. Le réflexe
naturel serait de le poser là où les articles sont construits : cette
boucle-là tourne pour **chaque entrée de chaque flux à chaque passage**, y
compris les articles déjà connus, et le champ serait repoussé toutes les
heures. Un doublon est jeté et c'est l'article stocké qui reste, avec son
`vu_le` d'origine — rien à faire de plus.

Un seul horodatage pour tout le passage, pas un appel d'horloge par
article : deux articles entrés dans la même minute doivent porter le même
instant, sinon le tri par apparition dépendrait de l'ordre des flux.

**Le piège que le correctif de la veille venait de créer.** Un *revenant* —
article élagué puis resservi — repasse par ce chemin et aurait reçu un
`vu_le` tout neuf : l'app l'aurait affiché comme apparu aujourd'hui et
recompté. Le défaut corrigé la veille, revenu par une autre porte. Il prend
donc la **date de son élagage**, que la mémoire connaît déjà : « vu au plus
tard à ce moment-là ». La mécanique est sortie dans
`reprend_les_revenants`, ce qui retire au passage deux assertions sur le
texte source (point 4.6).

**La fusion après conflit de push prend la plus ANCIENNE des deux
apparitions.** C'est la seule exception à la règle « on garde notre
version » de `merge_feed`. Le champ dit quand l'article est apparu pour la
première fois ; garder notre horodatage le ferait passer pour plus frais
qu'il n'est.

**Coût mesuré** : +11 Ko sur `feed-recent.json` (305 → 316, +3,7 %), +133 Ko
sur `feed.json` (+5,1 %), que seul « Tout charger » télécharge. Le champ est
écrit **toujours**, même quand il colle à la date : l'omettre pour
économiser rendrait son absence ambiguë — « article d'avant la bascule » ou
« publié et vu en même temps » — et le repli de l'app ne saurait plus
lequel des deux. Les 3 570 articles déjà publiés n'auront jamais le champ ;
le robot ne peut pas inventer quand il les a vus, et l'app retombe sur leur
date.

**Les deux compteurs, côte à côte.** « 10 articles non lus » contre
« 5 nouveaux depuis ta dernière visite » : les deux avaient raison — l'un
compte depuis toujours, l'autre une fenêtre. Les faire coïncider aurait
menti sur l'un des deux. Le bilan porte désormais les deux, sur la même
liste que les pastilles d'onglet pour qu'un troisième chiffre n'apparaisse
pas. Et un arrivant en retard de plus de 24 h affiche sa date — « paru le
6 octobre » — pour qu'on ne le prenne pas pour une dépêche du jour.

**Le bouton « J'ai tout vu »** s'ajoute au repère posé à la fermeture, il ne
le remplace pas : il couvre le cas « je viens de tout lire et je reste ».
Il n'écrit que le repère, jamais l'état de lecture — marquer les articles
lus effacerait d'un coup le compte que la deuxième ligne du bilan sert
justement à distinguer. Et il **relit** le repère depuis le stockage au
lieu de le poser de mémoire : si l'écriture échoue (quota plein), le bloc
doit rester là plutôt que de disparaître sur un état non enregistré.

**Le piège attrapé au navigateur, pas à la relecture.** Le repli était
écrit `Number.isFinite(vu) ? vu : dateValue(item.date)`. Or `dateValue`
rend **0**, jamais `NaN`, pour une date absente — `isFinite(0)` est vrai,
le repli ne se déclenchait donc **jamais**, et le bloc se vidait
entièrement sur un fil sans `vu_le`, c'est-à-dire sur tout le fil publié
aujourd'hui. Relu deux fois sans le voir ; c'est la suite navigateur qui
l'a sorti. Septième entrée de la liste des sondes fausses.

### Le compteur avait six heures de retard — 16/10/2026

Antoni, en passant : « le jeu sort le 19/11 à 00 h 00 heure de Paris ». Le
code disait autre chose.

```js
const GTA6_RELEASE = new Date("2026-11-19T00:00:00-05:00"); // heure de New York
```

Minuit à New York, soit **6 h du matin à Paris**. Le 19 novembre à 00 h 30,
pendant qu'on y joue, le compteur aurait affiché **« C'EST AUJOURD'HUI —
5h 29m »**. Sur la seule nuit où ce compteur a une raison d'exister.

La justification tenait dans le commentaire : « siège Rockstar/Take-Two ».
Une supposition sur l'endroit où se trouve l'horloge, jamais une
information sourcée, et rien ne la vérifiait.

**Et le fil que cette app collecte portait la réponse depuis le 07/09/2026.**
Il a suffi de relire l'historique publié :

| source | relevé |
|---|---|
| **GTA BOOM** (07/09) | « unlocks at **midnight local time** in staggered global waves on November 19, with New Zealand first and the US going live at midnight Eastern » |
| **VGTimes** (08/09) | « midnight local time in each region […] the earliest unlock in New Zealand is listed as **11:00 UTC on 18 November** » |
| MP1st (08/09) | « New Zealand Players Get a 19-Hour Head Start » |

Le recoupement tombe juste : minuit en Nouvelle-Zélande, UTC+13 en
novembre, **est** 11 h 00 UTC le 18. Déverrouillage à minuit heure locale,
par vagues, et non un instant mondial unique.

La constante vaut donc `2026-11-19T00:00:00+01:00`. Décalage écrit en dur
plutôt que minuit « heure locale du visiteur » : l'app est française et son
heure de référence est celle de Paris, ici comme dans la pause nocturne du
robot. La France est à UTC+1 le 19 novembre, le changement d'heure étant
passé le 25 octobre.

**Le contrôle regarde maintenant la borne des deux côtés** : à 23 h 30 le
18 il compte encore et n'annonce rien, à 00 h 30 le 19 c'est sorti. Vérifié
capable d'échouer en remettant l'ancienne valeur — il rend « C'EST
AUJOURD'HUI — 5h 29m 59s », le symptôme exact.

La fenêtre d'exception de la pause nocturne (18 au 20 novembre, dates de
Paris) couvrait déjà minuit heure de Paris : rien à changer de ce côté, et
le contrôle croisé qui compare les deux endroits reste vert.

### Le compteur repart dans l'autre sens après la sortie — 16/10/2026

Passé le 19 novembre, `updateCountdown` affichait « GTA 6 est sorti ! » et
ne bougeait plus jamais. Au bout d'une semaine, une page qui répète la même
phrase a l'air abandonnée — et c'est le seul endroit de l'app dont le texte
dit explicitement quel jour on est.

Il compte maintenant les jours écoulés : **« Sorti depuis 3 jours »**. Le
premier jour garde le palier `final`, celui qui crie — c'est LE moment, il
le mérite ; ensuite le ton redescend, parce qu'un bandeau rouge permanent
n'alerte plus de rien.

**Écrit pendant le gel, et c'est délibéré.** Le bloc est INERTE avant le 19
novembre : il ne change rien à ce qui tourne d'ici là, et il évite d'avoir
à improviser une modification le 20 au matin, quand plus personne n'aura
envie de toucher au code.

Le contrôle fausse **l'horloge du navigateur** (`page.clock`) au lieu de
déplacer la date de sortie côté page : `GTA6_RELEASE` est un `const` de
module, et un contrôle qui aurait besoin de le réécrire n'éprouverait pas
le vrai chemin. Huit vérifications, des paliers d'avant-sortie jusqu'à
trois mois après. Vérifié capable d'échouer en remettant l'ancien texte
figé : cinq passent au rouge.

Le compteur n'avait, jusqu'ici, **aucun contrôle du tout**.

### Rien ne prévient à minuit, et c'est un choix — 16/10/2026

Le compteur qui bascule sur « GTA 6 EST SORTI ! » est **purement visuel** :
il faut que la page soit ouverte. Aucune notification ne part à
00:00:00 — le push ne se déclenche que sur un article entrant.

C'est documenté ici parce que ça ressemble à un oubli et n'en est pas un.
Le robot aurait pu envoyer une notification dédiée au passage de minuit :
les passages réels tombent à **:00 et ~50 secondes de chaque heure UTC**
(23:00:49Z, 22:00:52Z, 21:00:51Z…), donc minuit à Paris le 19 novembre
— 23:00 UTC le 18 — serait couvert à une cinquantaine de secondes près.
Proposé à Antoni le 16/10, **refusé** : à minuit le 19 novembre il saura
que GTA 6 est sorti sans qu'une app le lui dise. Le premier article
déclenchera de toute façon la notification habituelle.

Deux horloges, donc, et il vaut mieux savoir laquelle fait quoi :
l'affichage bascule à la seconde près sur l'appareil, sans rien attendre
d'un serveur ; le fil, lui, dépend du passage du robot.

**La nuit du 18 au 19 est surveillée** par des tâches planifiées — 22 h 30,
00 h 30, 02 h 00, puis un bilan à 9 h — qui vérifient que le robot publie,
que les workflows passent, que le décodage tourne et que la pause nocturne
est bien levée. Elles se taisent si tout va bien et n'ont le droit de rien
déployer. Le détail est dans `RESTE-A-FAIRE.md`.

### Le bloc « Ce que j'ai raté » est retiré — 16/10/2026

« Dégage-moi le truc de depuis ta dernière visite, ça ne sert à rien. »
C'est la fin d'un dossier ouvert depuis le 13/10 et travaillé trois jours.

**Ce que ça retire**, et tout est parti d'un bloc : le bandeau `#rateBloc`,
son CSS, `majBlocRate`, `articlesDepuisLaVisite`, `apparitionValue`,
`sourceSuivie`, le bouton « J'ai tout vu », le repère `derniere-visite-v1`
et les deux écouteurs qui le posaient en quittant l'app. Environ **13 000
caractères** de `docs/index.html`, et 17 000 de la suite navigateur.
`memoriserReprise` reste : c'est un autre mécanisme, celui du trait « lu
jusqu'ici ».

**Et le champ `vu_le` part avec.** Ajouté la veille, il n'existait que pour
ce bloc. Le garder aurait coûté **+3,7 % sur `feed-recent.json`** — le
fichier que l'app télécharge à chaque ouverture — pour une donnée que plus
personne ne lit. C'est exactement le reproche que l'audit du 08/10 faisait
à `hot_count` (point 4.7, « publié et lu par personne ») ; le refaire
vingt-quatre heures après l'avoir écrit aurait été difficile à défendre.

**Ce qui reste du lot de la veille, et qui sert toujours** : la mémoire des
élagués et `reprend_les_revenants`. Un article resservi par sa source
continue de ne pas être recompté neuf — ça vaut pour les notifications et
pour le compteur par source, indépendamment de tout affichage. Seule la
ligne qui reculait son `vu_le` est partie.

**Les douze articles déjà publiés avec un `vu_le`** le gardent : plus rien
ne l'écrit, et ils sortiront de l'historique d'eux-mêmes en trente jours.
Ajouter du code pour nettoyer un champ mort sur douze articles transitoires
aurait coûté plus que le champ.

**Ce que ça règle au passage.** Les deux compteurs qui avaient lancé tout
ce travail — « 10 non lus » contre « 5 nouveaux » — ne peuvent plus se
contredire : il n'en reste qu'un.

### 87 % des cartes disaient « Google News » — 16/10/2026

Antoni demandait des idées d'options à ajouter. La mesure a répondu autre
chose : il n'y avait pas d'option à ajouter, il y avait une information
**déjà calculée et jetée à l'affichage**.

Relevé sur ce que l'app charge à l'ouverture :

| | |
|---|---|
| articles chargés | 300 |
| étiquetés **Google News** | **262 — 87 %** |
| les dix premières cartes | **dix sur dix** |
| sans aucun badge | 293 — 98 % |

Et les 262 liens sont **tous décodés** — zéro reste sur `news.google.com`.
L'app sait donc que l'article vient de Numerama, IGN, GameSpot ou Kotaku,
et affiche « Google News (FR) ».

**`mediaDe()` existait déjà.** Elle lit le vrai média en queue de titre
(« … - IGN »), avec les règles du robot mesurées sur 1 437 titres dont
1 411 queues sont bien un média. Elle était appelée à trois endroits, **tous
dans les statistiques**. Les statistiques disaient donc « IGN » pendant que
la carte — la seule chose qu'on lit — disait « Google News (FR) ».

Il n'y avait rien à inventer : un helper mesuré, jamais branché là où il
sert. Il l'est maintenant sur la carte, l'aperçu et la chronologie.

**Le titre perd son suffixe** (`titreSansMedia`, qui existait aussi) :
afficher « … - Numerama » sous une ligne qui dit Numerama était une
répétition, et 390 px de large ne les autorisent pas. Revers assumé : la
recherche porte toujours sur le titre complet, donc chercher « Numerama »
trouve l'article sans rien surligner dedans.

**Deux méthodes, et pourquoi.** La queue de titre donne le média **260 fois
sur 262** (99 %). Pour les deux autres, le domaine du lien décodé reste
exact — `theshortcut.com`, `unn.ua` — et il est disponible à 100 %. Sans ce
repli, deux cartes sur trois cents continueraient de nommer l'agrégateur.
`domaineDe()` sert aussi de **seul** recours à la ligne « + N autres
sources » : ces entrées ne portent que `{source, link}`, pas de titre, donc
aucune queue à lire. Elle disait « + 1 autre source : Google News (EN,
7 jours) » ; elle dit maintenant `cjonline.com`.

**L'objection que j'avais soulevée s'est inversée.** Je craignais deux
vocabulaires dans la même app. En lisant le code : les statistiques
disaient *déjà* le vrai média. Après ce changement la carte et les
statistiques **concordent enfin**, et le nom technique ne subsiste que dans
le panneau des réglages — là où on gère les flux, donc là où il doit être.

**Ce qui n'est pas touché** : le robot, le format publié, les
notifications. De l'affichage pur, et c'est à ce titre que ça passe sous
gel. Les favicons restent écartés : le champ n'existe pas dans le flux
publié et le calculer déclencherait une requête vers Google par carte, soit
300 à l'ouverture.

Treize contrôles de navigateur, chacun vérifié capable d'échouer en
remettant `item.source`.

### Mettre un article de côté — 16/10/2026

Antoni a choisi d'avancer deux chantiers prévus pour après la sortie. Le
premier, le **filtre de notifications**, a été **abandonné sur mesure** :
le récapitulatif est une notification par passage et non par article, tous
partagent le même `tag` donc le suivant remplace le précédent, et les
annonces officielles sont à **4,3 par jour** en moyenne (zéro sur six jours
sur neuf), déjà plafonnées à dix par passage. Le « ça va sonner sans
arrêt » annoncé la veille était faux, et c'est la mesure qui l'a dit.
Décision conservée au cas où : si on y revenait, le réglage vivrait dans
une **variable de dépôt GitHub** — le service worker ne peut pas filtrer,
`userVisibleOnly: true` fait révoquer l'abonnement si un push n'affiche
rien.

Le second est livré : une **étoile** sur la carte, un filtre « Mis de
côté », stocké en local.

**Où l'étoile ne pouvait pas aller.** La rangée du bas porte déjà quatre
boutons qui se partagent la colonne de texte — 58 px chacun à 320 px,
mesuré. Un cinquième les ramènerait à ~45 px : au-dessus des 44 px
réglementaires, mais tout juste, et aucun contrôle ne surveille ces
boutons-là. Elle va donc à droite de la ligne de source, dont le côté est
vide, et les quatre du bas ne bougent pas d'un pixel.

**Le ::after de trop.** Une zone tactile étendue avait été ajoutée par
réflexe, comme ailleurs dans l'app. Le contrôle a montré qu'elle était
inutile ET nuisible : l'étoile fait **44 px toute seule**, par le
`min-height:44px` posé en défaut sur tout `button` justement pour ça, et le
pseudo-élément portait la cible à 72 px — un rectangle invisible débordant
de 14 px au-dessus et au-dessous, donc par-dessus le titre, à qui il aurait
volé des clics. Retiré, et le contrôle garde désormais les deux bouts : au
moins 44 px, pas plus de 52.

**Le quatrième filtre a cassé la rangée, et rien ne l'aurait vu.** La
feuille des filtres n'était surveillée par aucun contrôle : celui des
cibles tactiles ne scanne que le panneau des réglages, celui des
débordements porte sur les onglets du fil. Le contrôle ajouté ici a
immédiatement trouvé que **« Nouveaux » débordait de 8,7 px à 390 px** —
un mot que rien ne peut couper, là où « Mis de côté » passait grâce à ses
espaces. La rangée se replie maintenant en deux fois deux
(`#groupeFiltres button{min-width:116px}`), visée par l'identifiant du
groupe pour ne pas toucher aux autres rangées de la feuille.

**Le plafond est celui de `readSet`** (20 000), repris tel quel, y compris
son refus de jeter un lien encore affichable. La dette 4.2 de l'audit était
exactement une liste sans borne ; une seconde l'aurait ramenée par une
autre porte. La liste est pourtant courte par nature — le plafond ne
mordra sans doute jamais, il est là parce qu'une structure qui grandit sans
borne finit toujours par mordre.

**La sauvegarde l'emporte** (`cotes`), et une sauvegarde d'avant cette
version s'importe sans planter.

### Le détail derrière le compte à rebours — 16/10/2026

« Quand j'appuie sur le compte à rebours, ça serait bien que ça m'ouvre une
petite pop-up avec le temps en mois, semaines, jours… » Le panneau porte
la décomposition, les équivalences, la barre de progression et l'heure
exacte de sortie — contenu choisi par Antoni, la Nouvelle-Zélande écartée.

**Des mois CIVILS, et le piège de `setMonth`.** Du 16 octobre au 16
novembre, les gens comptent un mois : c'est ce que fait `decoupeCalendaire`,
pas des blocs de 30 jours. Mais `setMonth` **déborde** — le 31 janvier
+ 1 mois donne le **3 mars**, parce qu'il garde le quantième et laisse
février le reporter. `ajouteUnMois` ramène donc au dernier jour du mois
visé, et le contrôle reproduit le défaut d'origine quand on retire la
garde.

Les unités à zéro sont masquées : « 1 mois, 0 semaine, 2 jours » se lit mal.

**La barre part de l'annonce du jeu**, le 04/02/2022 — le jour où Rockstar
confirme sur son Newswire que le prochain GTA est en développement, sans le
nommer ; le nom n'arrive qu'avec la première bande-annonce, en décembre
2023. Les deux dates donnent 98,2 % et 96,9 %, donc le choix ne change rien
à l'écran. Le panneau **dit d'où elle part** : une proportion sans sa
référence ne veut rien dire.

**L'intervalle est coupé à la fermeture.** Le compteur de l'en-tête évite
exprès de repeindre quand son texte n'a pas changé ; le panneau, lui, bat
chaque seconde. Un intervalle laissé derrière battrait pour toujours sur un
panneau fermé. Deux contrôles le vérifient, par le bouton et par Échap.

**La cible tactile va vers le HAUT, et c'est mesuré.** Le compteur n'a que
14 px de haut ; il lui en faut 30 de plus pour atteindre 44. Vers le bas
c'est interdit : un bouton de l'en-tête commence **14 px plus bas à 390 px**
et 22 px à 320 px, et une zone invisible qui le recouvrirait lui volerait
ses clics — l'erreur commise une heure plus tôt sur l'étoile des articles
mis de côté. Au-dessus il n'y a que le titre, qui ne réagit à rien : 22 px
en haut, 8 px en bas, 44 px en tout, six pixels de marge avec le voisin.

Le compteur devient donc un vrai `<button>`, qui doit **défaire** le style
de bouton par défaut — fond, bordure, rembourrage, `min-height:44px` —
sinon l'en-tête se déforme.

**Et un compteur de dodos**, pour un délire d'Antoni avec un ami. Ce n'est
pas un nombre de jours, et c'est tout l'intérêt : un dodo est une NUIT à
dormir, donc un **minuit à traverser**. Le minuit de la sortie ne compte
pas — le jeu tombe à minuit pile, cette nuit-là on joue. Le 16/10 à
12 h 24 : **33 dodos** pour 34 jours civils d'écart. Les minuits sont
construits par composantes de date, donc locaux : le 25 octobre la France
recule d'une heure, et une division par 24 h décalerait tout le compte
après cette nuit-là.

La version naïve — `Math.ceil(écart / 86 400 000)` — se trompe sur **les
cinq cas du contrôle** : 34 au lieu de 33, 2 au lieu de 1, 1 au lieu de 0
l'avant-veille, et 25 au lieu de 24 en traversant le changement d'heure.

Trente-trois contrôles, chacun vérifié capable d'échouer.

### Les sources : la mesure a surtout confirmé l'existant

Le décompte d'abord, parce qu'il est plus dur qu'attendu :

- **1118 articles sur 1500 viennent de Google News**, soit 75 % ;
- **22 des 63 sources passent par `news.google.com`** — pas seulement les
  six qui portent ce nom, mais aussi The Verge, Engadget, Numerama,
  Frandroid, Dexerto, MGG, Pure Xbox, TrueAchievements et d'autres, qui sont
  des recherches `site:` déguisées sous le nom du média ;
- **13 sources sur 63 n'ont produit aucun article** sur la fenêtre, dont 7
  qui n'en ont jamais produit un seul.

Une panne de ce seul domaine éteindrait donc un tiers de la liste d'un coup.
Douze flux natifs ont été sondés pour voir ce qui pouvait s'en détacher.
**Le résultat est surtout négatif, et c'est le résultat :**

| candidat | verdict |
|---|---|
| The Verge, Engadget, Numerama, Push Square | 200, mais **0 retenue** — flux généralistes courts où GTA 6 ne passe pas |
| TrueAchievements | 403 |
| millenium.org/rss.xml | 404 |
| Dexerto natif | déjà écarté le 15/09 pour la même raison, re-confirmé |
| **xboxygen.com** | 301 → `/feed`, 50 entrées, **3 retenues du jour** |
| **journaldugeek.com/feed/** | 30 entrées, **1 retenue du jour** |

Deux ajouts seulement, et ce sont des **ajouts, pas des substitutions** —
même raison que pour les flux par tag plus haut : un flux maison peut cesser
de couvrir un sujet sans que rien ne le signale. Le cas du Journal du Geek
le prouve sur pièce : ses deux accès existants ne rapportent rien (la
recherche Google News n'a rien sorti depuis 22 jours, le flux par tag
« gta-6 » revient vide) alors que son flux de site avait un article du jour.
C'est exactement le défaut de balisage annoncé en septembre, pris sur le
fait.

Un mot sur un faux défaut. Le flux de Pure Xbox a laissé passer deux
articles dont le titre ne parle pas de GTA 6 — « Final Fantasy VII
Revelation… », « Upcoming Xbox Game Pass Title… ». Vérification faite,
aucun mot-clé ne correspond dans le titre : c'est la *description* qui
mentionne GTA 6. Le filtre lit titre + description, délibérément. Ce n'est
pas un bogue, c'est le compromis assumé entre rappel et précision — mais
c'est un coût des flux natifs que les recherches `site:` ne font pas payer,
puisque Google a déjà trié.

### Une source pour l'après-sortie, sur sept sondées

Toute la liste avait été choisie pour couvrir une attente. Sept candidates
ont été sondées sur l'angle correctifs / DLC / GTA Online :

| candidat | verdict |
|---|---|
| `rockstargames.com/newswire.rss` et `/newswire/rss` | **HTTP 500, deux fois** — le Newswire n'a pas de flux natif |
| `support.rockstargames.com/rss` | aucune réponse |
| gtaforums.com | 403 |
| gtabase.com | 404, comme au 15/09 |
| gtanet.com | 200, 0 retenue sur 10 |
| r/gtaonline (recherche « GTA 6 ») | 200, 2 retenues, la plus récente à **29 jours** — le sujet n'y existe pas encore, à re-sonder après le 19/11 |
| **r/GTA6 (recherche update/patch/DLC/online)** | 25 entrées, **3 retenues**, la plus récente à 4 jours |

La dernière est retenue. Elle cherche les mots qui *manquent* plutôt que
« GTA 6 », qui va de soi sur ce subreddit — d'où « GTA 6 Online en 2027 »
dans ses résultats. Réserve dite plutôt que tue : c'est la deuxième source
sur `reddit.com`, et une première sonde groupée s'est fait renvoyer un 429.

#### Une cause, et une faute sans rapport

La réserve ci-dessus disait aussi que « `PER_HOST_LIMIT` et `HOST_PAUSE`
espacent déjà les requêtes d'un même domaine ». **C'était faux**, et la
source l'a payé. Mesuré sur les 12 derniers passages du 22/09/2026 :

| Source | 12 derniers passages | Articles apportés |
|---|---|---|
| `reddit-leaks` | `25,25,25,25,25,25,25,25,25,25,25,25` | 24 |
| `reddit-gta6-suivi` | `25,25,25,25,0,0,0,0,25` | 3 |

Toujours la même des deux qui tombe, jamais l'autre.

**La cause : les deux requêtes partaient en même temps.**
`chaines_par_hote()` fait `min(PER_HOST_LIMIT, len(liste))` files par
domaine : avec deux sources `reddit.com` et `PER_HOST_LIMIT = 3`, ça donne
**deux files d'une source chacune**. Or `HOST_PAUSE` ne s'applique
qu'*entre deux sources d'une même file*. Les deux requêtes partaient donc à
~0 seconde d'écart. Le garde-fou existait, il ne couvrait simplement pas ce
cas — et le commentaire qui affirmait le contraire a survécu trois semaines.

**La sonde du 22/09 à 20h29 le prouve, et corrige au passage ce que ce
paragraphe affirmait d'abord.** Les deux URL sondées l'une après l'autre,
dans la même seconde :

```
r/GTA6 (reddit-gta6-suivi)              → HTTP 200, 25 entrées, 3 pertinentes
r/GamingLeaksAndRumours (reddit-leaks)  → HTTP 429
```

L'ordre était **inversé** par rapport à la production — et le perdant a
changé avec lui. `reddit-leaks`, qui n'avait pas raté un passage en douze,
prend le 429 dès qu'elle passe en second. Le 429 ne dépend donc ni du
subreddit, ni de la requête, ni de la source : **la seconde requête vers
`reddit.com` dans la même seconde se fait jeter, quelle qu'elle soit.** La
limite d'environ une requête par minute et par IP, rapportée depuis juin
2026, est mesurée chez nous.

Accessoirement : `reddit-gta6-suivi` a rendu 25 entrées dont 3 pertinentes,
la plus récente à 5 jours. Elle n'a jamais été une mauvaise source — elle
perdait la course. L'idée de la retirer, envisagée le matin même faute de
rendement, reposait sur un symptôme.

**Et une faute sans rapport avec le débit : on mentait sur le
`User-Agent`.** Les règles de l'API Reddit sont explicites :

> *NEVER lie about your user-agent. This includes spoofing popular browsers
> […] We will ban liars with extreme prejudice.*
>
> *Many default User-Agents […] are drastically limited to encourage unique
> and descriptive user-agent strings.*

Le robot envoyait un Chrome falsifié depuis une IP de runner GitHub,
partagée et de datacenter. C'est le profil exact qu'ils étranglent — et
c'est une violation qui expose à un bannissement, pas à un ralentissement.

Ce paragraphe a d'abord annoncé « deux causes ». **C'était trop généreux
pour celle-ci, et c'est corrigé ici plutôt que discrètement réécrit** :
avant le correctif, la *première* requête passait déjà en 200 avec le Chrome
falsifié, et la sonde ci-dessus montre que le rang dans la file suffit à
tout expliquer. Rien ne permet de dire que l'agent coûtait du débit. Le
changer était nécessaire ; ce n'est pas lui qui a débloqué la source.

#### Ce qui a été fait le 22/09/2026

**Un `User-Agent` honnête pour `reddit.com`, et lui seul.** `USER_AGENT_REDDIT`
vaut `python:gta6-watch:v1.0`, au format que Reddit documente
(`<plateforme>:<identifiant>:<version>`). Le pseudo que leur format prévoit
est volontairement absent : ils le demandent sans l'imposer, ce dépôt est
public, et le cœur de la règle est de ne pas se faire passer pour un
navigateur. Les 61 autres sources gardent l'agent d'avant.

Le choix passe par `agent_pour(url)` et non par deux constantes recopiées :
**cinq** endroits envoient un `User-Agent` (le flux, l'image de
prévisualisation, la découverte de flux de la sonde, et les deux appels
YouTube). En corriger quatre, c'est continuer de mentir une fois sur cinq
sans que rien ne le dise. Un contrôle intercepte `feedparser` et lit l'agent
*réellement émis* — vérifier la fonction n'aurait rien dit de ses appelants.

**Un tour de rôle.** `ROTATION_REDDIT` fait se relayer les deux sources, sur
la parité de l'heure UTC. Aucun état stocké : rien à fusionner après un
conflit de push, et deux exécutions de la même heure font le même choix. Les
passages tournent toutes les ~30 min, donc chaque source est interrogée au
moins une fois par heure — assez pour du suivi de fuites.

L'alternative écartée : forcer `reddit.com` dans une file unique avec une
longue pause. Il faudrait ~65 s d'attente à l'intérieur d'un passage qui en
dure 40, soit tripler sa durée pour économiser une requête.

#### Le vrai travail n'était pas l'alternance

**Une source non interrogée n'est pas une source muette**, et tout le suivi
de santé raisonne sur « ce passage n'a rien rapporté ». Sans un troisième
état, la rotation aurait produit deux fausses alertes symétriques :

- au bout de `DEAD_SOURCE_HOURS`, une alerte Discord « **source tombée** »
  pour une source qu'on n'avait simplement pas appelée ;
- et pire, deux passages plus tard, ses tours de repos comptés comme des
  réussites par `REPRISE_CONFIRMEE` auraient annoncé le « **retour** » d'une
  source jamais rappelée. La fausse bonne nouvelle est celle qui coûte le
  plus cher : elle clôt le dossier.

D'où le statut `en_attente`, tenu **hors** de `STATUTS_SANS_ARTICLE`, et trois
comportements :

| Mécanisme | Ce qu'il fait d'un repos |
|---|---|
| `sources_health` | statut `en_attente`, ni muette ni cassée ni tarie |
| `maj_historique_entrees` | n'empile **rien** — un `0` ferait voir la source « en forte baisse » un passage sur deux |
| `suivre_sources_muettes` | reconduit le chronomètre **à l'identique** : ni échec, ni réussite |

Le contrôle qui le prouve rejoue **deux jours de rotation à deux passages par
heure**, une fois sur des sources saines (zéro alerte) et une fois avec une
source réellement muette : la panne est bien signalée une fois, au bout de
24 h, et aucun faux retour ne part. Vérifier les trois fonctions séparément
n'aurait pas attrapé l'interaction.

Côté app, une source `en_attente` compte comme répondante dans le compteur
`62/63 sources` — volontairement : le compteur dit « combien ne posent pas
de problème », et une source au repos n'en pose aucun. La déduire ferait
clignoter le compteur toutes les heures pour rien.

#### Ce qui n'a pas été fait

**OAuth « app-only ».** Reddit accorde 60 requêtes/minute à un client OAuth
enregistré, contre ~1/minute par IP en anonyme depuis juin 2026, et le palier
gratuit couvre l'usage non commercial. Le flux est simple (`POST
https://www.reddit.com/api/v1/access_token`, HTTP Basic avec le couple
client, `grant_type=client_credentials`). Deux raisons de ne pas l'avoir
fait tout de suite : `oauth.reddit.com` rend du **JSON et non du RSS**, donc
il faudrait un lecteur Reddit à côté du chemin `feedparser` — le seul endroit
du robot qui ne serait plus « une URL, un flux » ; et le tour de rôle ramène
déjà le robot à UNE requête `reddit.com` par passage, toutes les 30 min, très
loin de la limite. À mesurer une semaine avant d'en refaire un sujet.

Ce qui le rendrait nécessaire, en revanche, est net depuis la sonde : **une
troisième source Reddit est impossible sans lui.** Le tour de rôle fait déjà
tomber chaque source à une interrogation par heure ; à trois, ce serait une
toutes les 90 minutes, et à quatre, deux heures. OAuth est la seule façon
d'en avoir plus de deux. C'est aussi l'assurance du jour où Reddit fermera
le RSS public, ce qu'ils ont laissé entendre.

### L'archive mensuelle : ce qui sort de la fenêtre ne sort plus du projet

C'est le chantier qui change le plus, et celui dont j'avais mal jugé la
place. J'avais dit le matin qu'il fallait régler la profondeur en premier
« parce qu'elle conditionne les deux autres ». C'est l'inverse : une fenêtre,
si profonde soit-elle, ne répondra jamais à « qu'est-ce qui s'est dit de ce
DLC il y a six mois ». Trente jours ou quatre-vingt-dix ne change pas la
nature du problème — il faut *garder*, pas *élargir*.

`docs/archives/` contient désormais **un fichier par mois**, plus un
`index.json`. Le robot y range **tout ce qu'il publie, à chaque passage** —
et non « ce qu'il s'apprête à jeter ». La nuance porte tout le dispositif :

- si l'archive rate un article une fois (passage interrompu, conflit de
  push, bogue), le passage suivant le remet tant qu'il est encore dans la
  fenêtre. N'archiver que les élagués n'offrirait **aucun rattrapage** :
  l'article serait perdu des deux côtés et rien ne le dirait ;
- la première exécution remplit l'archive avec l'historique entier au lieu
  de partir de zéro. Essai à blanc sur les vraies données : **1500 articles
  répartis sur 10 mois**, de décembre 2023 à septembre 2026, aucun perdu,
  aucun inventé.

Pourquoi le mois. Un mois **révolu ne change plus jamais** : son fichier est
écrit une fois, plus aucun commit du robot ne le touche, et le navigateur
peut le garder en cache indéfiniment. Un fichier unique serait réécrit
vingt-quatre fois par jour ; un fichier par jour demanderait des centaines
de requêtes pour couvrir une recherche d'un an.

**Les tranches existent avant d'en avoir besoin.** Au-delà de 2500 articles,
un mois est coupé en `2026-11.json`, `2026-11.2.json`, etc. — la première
garde le nom nu, celui qu'on tape à la main pour vérifier. Un mois ordinaire
tient en une tranche. Le mois de la sortie n'en fera pas 2800 mais plusieurs
dizaines de milliers, et un fichier de 25 Mo ne se télécharge pas depuis un
téléphone. Poser le découpage en novembre voudrait dire changer le format
publié pendant le mois le plus chargé de la vie du projet : c'est le même
argument qui a fait avancer le plancher de rétention au 22/09 plutôt qu'en
octobre, et il vaut ici aussi.

L'ordre d'écriture est réfléchi et le code le dit : l'archive part **après**
le garde-fou — un passage refusé ne doit pas laisser de trace, l'archive
n'ayant pas de second contrôle derrière elle — et **avant** le fichier
publié — si l'écriture s'interrompt entre les deux, une archive en avance
d'un passage ne demande aucune réparation, l'inverse ferait disparaître des
articles élagués.

L'index porte le **poids** de chaque fichier autant que son nombre
d'articles : sans lui, l'app ne pourrait pas prévenir avant de lancer un
téléchargement de plusieurs mégaoctets sur un forfait mobile — et c'est
précisément le mois de la sortie qui sera le plus lourd.

### Et l'app sait la lire

Une ligne apparaît sous le compteur, **une fois la fenêtre déjà complète** —
pas avant, sinon deux boutons concurrents proposeraient le même geste :

```
archive : 20 de plus, 2026-07 → 2026-08 (20 Ko)   [Charger l'archive]
```

Trois choix qui méritent d'être dits, parce qu'ils étaient tous les trois
faciles à rater :

- **elle annonce ce qu'elle AJOUTE, pas le total de l'archive.** L'archive
  est un sur-ensemble de la fenêtre : afficher son total promettrait des
  milliers d'articles pour n'en apporter que quelques dizaines ;
- **elle donne le poids** avant de télécharger. C'est à ça que sert le champ
  `octets` de l'index, et ce sera le mois de la sortie qui en aura besoin ;
- **un article d'archive n'est jamais une nouveauté.** Le chargement ne
  touche ni à `seenMap` ni à `lastNewLinks` — sans ça, un article de juillet
  arrivant aujourd'hui ferait sonner les pastilles de non-lus pour des
  centaines de vieux articles. C'est le défaut le plus probable de cette
  fonctionnalité, et c'est celui qui est verrouillé le plus explicitement.

L'index se charge **sans `await`** derrière l'affichage des articles : c'est
un confort, il ne doit pas retarder le fil d'une milliseconde. Un backend
d'une version antérieure n'a pas de répertoire `archives/` — dans ce cas la
ligne reste muette et **rien ne s'affiche comme une panne**, parce que c'est
une absence, pas une erreur.

Quatorze contrôles en vrai navigateur couvrent tout ça, en interceptant le
réseau plutôt qu'en écrivant de faux fichiers dans `docs/`.

### Un contrôle qui perdait une course, et qui ne vérifiait pas ce qu'il disait

La CI est passée au rouge le 22/09 sur `[vignette] le clic ouvre bien un
onglet sur l'article`, puis au vert au commit suivant sans qu'une ligne de
l'app ait changé. C'est le signalement d'un test fragile, pas un aléa
d'infrastructure, et il avait **deux** défauts :

- il **dormait 700 ms** en espérant que l'onglet soit apparu. Un runner
  chargé met parfois plus longtemps. Remplacé par `expect_page`, qui attend
  l'ÉVÉNEMENT avec une limite haute : le test est du coup plus sûr *et* plus
  rapide dans le cas normal ;
- son commentaire annonçait « on lit l'URL DEMANDÉE », et le code lisait
  `pg.url` — l'URL de l'onglet. Or la cible est un vrai site, injoignable
  depuis la CI, donc Chromium y met `chrome-error://chromewebdata/`.
  L'assertion était donc écrite `... or bool(demandees)` : **n'importe quel
  onglet** suffisait à la satisfaire. Elle lit maintenant l'adresse sur un
  écouteur de requêtes, qui enregistre ce qui a été TENTÉ, et compare à
  l'adresse attendue.

Le contrôle est donc plus strict qu'avant, pas plus indulgent. Suite rejouée
trois fois de suite pour vérifier qu'elle ne rebascule pas.

### L'audit regarde enfin l'archive

L'archive est écrite à chaque passage et **relue par personne**. Un fichier
tronqué, un index périmé, un mois qui se vide : rien ne l'aurait signalé, et
on s'en serait aperçu le jour où l'on aurait cherché quelque chose d'ancien
— c'est-à-dire trop tard, la fenêtre l'ayant depuis longtemps oublié. C'est
un trou que la livraison de l'archive avait creusé le matin même.

`audit_donnees.py` pose maintenant trois questions, par gravité décroissante :

1. **l'archive contient-elle TOUT ce que contient la fenêtre ?** C'est
   l'invariant qui justifie son existence. S'il tombe, des articles sont en
   train de disparaître pour de bon — signalé `grave` ;
2. **l'index dit-il la vérité ?** L'app ne lit que lui. Un index qui annonce
   un fichier absent l'envoie chercher dans le vide ; un fichier présent
   qu'il ne cite pas ne sera jamais demandé, et ses articles n'existent pour
   personne ;
3. **chaque article est-il dans le fichier de son mois ?** Un article d'août
   rangé en septembre ne se perd pas, mais il ne se retrouve pas non plus.

**Les six pannes sont provoquées exprès dans la suite**, parce qu'un audit
qu'on ne met jamais en échec ne prouve rien : article manquant, fichier
annoncé et absent, fichier présent hors index, index illisible, absence
totale d'archive — et le cas où cette absence est **normale**, un dépôt tout
neuf n'ayant rien à se reprocher.

L'audit affiche aussi, en temps normal, ce que l'archive garde **au-delà de
la fenêtre** : c'est le chiffre qui dira, dans quelques mois, si elle sert
vraiment à quelque chose.

### Une tranche abîmée effaçait 2500 articles, en silence

Trouvé en relisant à froid le code de l'archive quelques heures après
l'avoir livré. C'est le défaut le plus grave de la journée, et c'était
exactement la perte que l'archive existe pour empêcher.

**Le mécanisme.** `lire_mois` sautait une tranche illisible pour ne pas
faire échouer la lecture entière — raisonnable pour un LECTEUR, l'app
préférant la moitié d'un mois à rien. Mais `archiver` utilisait la même
fonction avant de **réécrire** le mois. Une tranche qu'on ne sait pas lire
devenait alors une tranche vide, et le mois était republié sans elle.

**Mesuré, pas supposé.** Un mois de 6000 articles en trois tranches, une
seule tronquée :

```
archive initiale : 6000 articles, 3 tranches
après corruption : 3500 articles lisibles
APRÈS le passage suivant : 3500 articles
articles perdus DÉFINITIVEMENT : 2500
```

Sans un mot dans le journal. Et l'archive étant le dernier endroit où
vivent les articles sortis de la fenêtre, « définitivement » est à prendre
au pied de la lettre.

**Le correctif.** `_lire_tranches()` rend les articles **et** la liste des
tranches qu'il n'a pas su lire. `lire_mois` reste au mieux — c'est ce que
veulent l'app et l'audit. `archiver`, lui, **refuse de toucher au mois**
dès qu'une tranche manque à l'appel, et le dit dans le journal.

Perdre la mise à jour d'un passage est sans conséquence : le suivant la
refera, tant que les articles sont encore dans la fenêtre. Réécrire est
irréversible. Entre les deux, le choix ne se discute pas.

**Le revers, assumé et surveillé.** Ce refus **gèle** le mois : il
n'accueillera plus rien tant que la tranche n'est pas réparée (l'historique
git la contient) ou retirée. Un gel silencieux serait pire que la panne,
donc l'audit le signale en **grave** avec le geste à faire.

C'est aussi la démonstration que l'audit de l'archive, écrit une heure plus
tôt, servait déjà : il a fallu l'étendre pour couvrir ce cas, mais sa
structure a rendu l'ajout immédiat.

## Ce qu'Antoni a demandé le 22/09, en fin de journée

### Actualiser ne doit plus jeter ce qu'on a chargé

*« Ça serait bien que l'historique et l'archive se chargent tout seuls suite
à une actualisation. »* Ce n'était pas une demande de confort, c'était un
**défaut**, reproduit dans un vrai navigateur avant d'écrire une ligne :

```
1. ouverture (fichier allégé)     :  300 articles
2. après « Tout charger »         : 1804 articles
3. APRÈS UNE SIMPLE ACTUALISATION :  300 articles
```

La cause tenait en une ligne, `lastItems = all`, où `all` est le contenu du
fichier qu'on vient de lire. Au rafraîchissement c'est le fichier **allégé**,
donc 300 articles écrasaient tout le reste, archive comprise. `partial`
décrivait ce fichier-là, et l'app le prenait pour son propre état.

**Deux correctifs, et le second ne coûte rien :**

- **la fusion.** Quand le fichier reçu est plus court que ce qu'on a déjà,
  on fusionne par lien au lieu de remplacer : l'article qui arrive gagne, ce
  qu'il ne mentionne pas reste en place. Un article que le backend a élagué
  survit ainsi côté app — c'est voulu, c'est justement ce qu'on a demandé à
  garder. Zéro octet de réseau ;
- **le rattrapage au démarrage.** L'historique complet puis l'archive se
  chargent seuls, **une fois par session**, sans `await` et **après**
  l'affichage du fil. Les 300 premiers articles s'affichent aussi vite
  qu'avant ; le reste arrive derrière.

Vérifié en vrai navigateur, huit contrôles : 300 affichés tout de suite,
1807 une fois le rattrapage fini, **1807 après un rafraîchissement et après
un second**, aucun doublon, tri intact — et **une actualisation ne
retélécharge pas le fichier complet**, ce que la fusion rend inutile.

Trois contrôles existants ont dû être ajustés, et pas parce qu'ils avaient
tort : le rattrapage automatique télécharge exprès le fichier complet, ce
qu'ils interdisaient. Ils arment maintenant `rattrapageLance` à la main pour
continuer de vérifier ce qu'ils vérifiaient — qu'une lecture normale
n'**escalade** pas vers le gros fichier faute de savoir lire un échec. Un
téléchargement voulu et une escalade subie ne sont pas la même chose, et les
confondre aurait rendu leur verdict illisible.

### Les notifications disent enfin quoi, et l'officiel se distingue

Deux demandes, deux réponses.

**« Elles ne disent pas assez. »** Le corps portait « Ouvrir GTA6_WATCH ».
Il porte maintenant un vrai titre d'article — et le commentaire d'août qui
refusait ce titre avait raison sur un point qu'il faut garder : *« premier »
ne veut rien dire, c'est l'ordre de FEEDS et pas une importance.* La
réponse n'est donc pas de prendre le premier, mais de **classer** :

1. un article **officiel** de Rockstar passe avant tout ;
2. puis le **nombre de rédactions** sur le même sujet — c'est déjà ce qui
   pilote le badge « actu majeure » ;
3. puis la date.

Le titre de la notification, lui, reste un **compte** : la règle du 29/08
tient, un lot de dix articles n'a pas de titre représentatif. C'est le corps
qui a changé, pas l'en-tête. Et quand il n'y a rien à citer — le
récapitulatif du matin ne travaille que sur des comptes reportés — le corps
retombe sur le texte neutre plutôt que d'inventer.

**« L'officiel devrait se distinguer. »** Il l'était déjà plus que je ne le
croyais : notification séparée, titre de l'article, tag propre, TTL d'un
jour, urgence haute, et elle réveille même pendant la pause nocturne. Ce qui
manquait est ailleurs — **les deux commençaient par le même emoji 🎮**, et
sur un téléphone c'est la première chose qu'on voit. Trois différences
maintenant :

| | routine | officiel Rockstar |
|---|---|---|
| emoji | 🎮 | **⭐** |
| vibration | celle du système | **pulsation double** |
| bannière | s'efface seule | **reste jusqu'à ce qu'on l'écarte** |

Les deux dernières sont ignorées sans risque là où elles ne sont pas gérées.

### Trois dossiers fermés

- **Les 8 sources muettes restent.** Une source qui n'apporte rien coûte une
  requête par passage et rien d'autre ; pour une veille dont le but est de
  ne rien rater, c'est une assurance bon marché. On n'y revient pas.
- **Clubic reste dehors**, et cette fois c'est mesuré une seconde fois : ses
  deux adresses redirigent vers le même flux, 50 entrées, **une** retenue —
  un article sur des manettes Xbox en promotion. ActuGaming en flux natif :
  zéro.
- **Les deux messages de fusion aux balises parasites ne seront pas
  réparés.** Réécrire l'historique de `main` en force pendant que le robot y
  pousse toutes les heures coûte plus que deux lignes moches.

### Et une règle de travail

Antoni, 22/09 : **je fusionne dès que les quatre suites sont vertes**, sans
demander. Ce qui touche au format publié ou aux notifications continue de
passer par lui.

## Ce que game-library a appris à GTA6_WATCH — 22/09/2026

Antoni a un second projet, [`game-library`](https://github.com/antoniman31/game-library) :
une bibliothèque de jeux en **React + Vite**, 33 modules, un Worker Cloudflare.
Question posée : qu'est-ce qui pourrait servir ici ?

**Aucune ligne n'est copiable.** GTA6_WATCH est un fichier HTML unique de
5 000 lignes, sans build, servi tel quel. Ce qui se transporte, ce sont des
décisions — et la lecture a surtout servi à trouver ce qui manquait vraiment,
en écartant tout ce que cette app faisait déjà, parfois mieux (le panneau
`Sheet` de game-library gère Échap et le verrou de défilement, mais pas le
focus ; les dialogues d'ici, si).

### La recherche ignorait les accents

`normalizeTitle()` vivait dans ce fichier depuis longtemps, avec la
normalisation NFD qu'il fallait — mais elle ne servait qu'à la **similarité
des titres**. La recherche, elle, se contentait d'un `toLowerCase()`.

Mesuré sur les 1 846 articles du fil :

```
523 titres portent un accent  (28 %)

  31× « crème »        22× « vidéo »        15× « détails »
  29× « dévoilé »      20× « précommande »  15× « édition »
  24× « déjà »         19× « aperçu »       12× « présentation »
```

Ce sont exactement les mots qu'on tape dans une barre de recherche, et sur un
téléphone on les tape **sans accent**. `precommande` ne renvoyait rien.

Le vrai travail n'était pas le filtre, qui tient en une ligne, mais le
**surlignage**. Une fois les accents retirés, la position d'une correspondance
ne désigne plus le texte d'origine : « é » compte pour un caractère avant
décomposition et deux après, donc `<mark>` se décalait d'un caractère par
accent qui précède. `indexSansAccents()` garde la correspondance entre les
deux textes, et le surlignage retrouve les bornes exactes.

Bénéfice de bord : la `RegExp` a disparu. L'ancienne version cherchait dans le
texte **déjà échappé**, ce qui obligeait à échapper aussi les caractères
spéciaux de la requête — deux échappements imbriqués pour un surlignage. On
cherche maintenant dans le texte aplati et on n'échappe qu'à l'écriture.

La liste noire a suivi, et **des deux côtés** : n'aplatir que le texte des
articles aurait rendu muet un mot déjà enregistré avec ses accents. Une liste
affinée pendant des semaines aurait cessé de filtrer sans que rien ne le dise.

### La barre d'état restait bleue

`<meta name="theme-color">` valait le bleu de l'accent depuis le premier jour,
et **aucune ligne ne la touchait**. En PWA installée, une bande bleue coiffait
donc en permanence une application noire — un bleu qui n'était le fond d'aucun
des deux thèmes. `COULEUR_BARRE` reprend les valeurs de `--bg`, et
`majCouleurBarre()` est appelée là où `data-theme` est posé, donc au démarrage,
au changement manuel, et quand le téléphone bascule le soir.

### Ce qui se défait tout seul ne demande plus la permission

game-library efface avec un toast « Annuler » de 5 s. Ici tout passait par une
confirmation modale. Le garde-fou suit désormais la **réversibilité** :

| Geste | Garde-fou | Pourquoi |
|---|---|---|
| Marquer N articles comme lus | **Toast « Annuler », 5 s** | état local, se rétablit à l'identique |
| Effacer le jeton GitHub | Confirmation | GitHub ne réaffiche jamais un jeton créé |
| Générer des clés VAPID | Confirmation | tous les appareils abonnés décrochent |
| Réinitialiser les réglages | Confirmation | sources et mots-clés ne se rendent pas |
| Tout désactiver | Confirmation | la sélection perdue ne se rend pas |

Le piège n'était pas le toast mais l'**annulation**. Elle doit défaire ce que
le geste a fait, pas rejouer l'inverse sur la liste affichée : un article déjà
lu avant le geste serait alors remarqué non lu, et l'annulation ferait plus
que défaire. `markAllRead` note donc les liens **réellement modifiés**, et ce
sont eux seuls qui reviennent en arrière. Un contrôle navigateur place un
article déjà lu au milieu du lot et vérifie qu'il l'est encore après retour.

Le toast ne prend pas le focus — le voler après un geste volontaire fait
perdre sa place dans la liste — mais son bouton reste atteignable au clavier,
et il s'annonce en `role="status"` et non `alert` : il accompagne une action
voulue, il ne l'interrompt pas.

### Sortir ses réglages de l'appareil

Tout vit dans le `localStorage` d'un navigateur : les réglages, les mots-clés
affinés pendant des semaines, les 63 sources, l'état de lecture. Vider les
données du site ou changer de téléphone efface le tout, sans retour.

**Deux boutons dans ⚙️, et rien à déployer.** Le fichier porte les réglages,
les articles lus et les articles déjà vus. Il ne porte **pas** :

- **le jeton GitHub** — leçon reprise telle quelle de game-library (« l'export
  contient les jeux mais jamais les clés »). Une sauvegarde doit pouvoir
  rester dans un dossier de téléchargements, être envoyée par message ou
  stockée ailleurs sans rien exposer. Le jeton se refabrique sur GitHub ; il
  n'a rien à faire dans un fichier qui voyage ;
- **le cache du fil** (`last-items-v1`), qui se reconstruit seul à la première
  ouverture. Le recopier alourdirait le fichier de centaines de kilo-octets
  d'articles qui reviennent tout seuls.

**Un seul mode : remplacer.** game-library propose aussi « fusionner », parce
qu'il réconcilie deux bibliothèques divergentes. Ici le besoin est un
téléphone unique qu'on restaure : sur un appareil neuf il n'y a rien à
fusionner, et sur l'appareil courant la question est justement « est-ce que je
remplace ». Le mode manquant s'ajoutera le jour où deux appareils existeront.

**La confirmation montre les chiffres des deux côtés** — `1 846 → 1 200`
articles lus, les sources, les mots-clés — et la date de la sauvegarde.
Importer par mégarde un fichier d'il y a un mois effacerait sinon un mois de
lecture en silence.

**Un fichier douteux est refusé EN BLOC**, jamais appliqué à moitié : un
import partiel laisse un état que personne ne sait décrire, qui n'est ni
l'ancien ni le nouveau. `valideSauvegarde()` rend une raison précise pour
chacun des sept cas — pas du JSON, une autre application, une version plus
récente, un champ absent, un champ du mauvais type — et sept contrôles
navigateur les rejouent.

Un détail qui aurait coûté un bug silencieux : le champ de fichier est **remis
à zéro** après lecture. Sans ça, réimporter deux fois le même fichier ne
déclenche pas de second `change`, et le second import semblerait ignoré sans
qu'on sache pourquoi.

Et le contrôle d'accessibilité du dépôt a attrapé un vrai défaut au passage :
le champ de fichier n'avait pas de nom. Masqué ou non, il en a un maintenant —
`display:none` est un détail de présentation, qui peut sauter.

### La vue statistiques, et le piège mal jugé deux fois

Une icône 📊 dans l'en-tête, à côté du Journal — et pas dans la rangée
d'onglets, qui ne porte que des **filtres** sur le fil. Les statistiques sont
une **vue**, comme le Journal : elles remplacent le fil et masquent la
recherche, qui n'y a pas de sens. Deux rubriques, sur le modèle de
game-library : **Le fil** et **Les sources**, et chaque bloc disparaît quand il
n'a rien à dire.

**Le piège, jugé faux deux fois avant d'être compris.** Un graphique par mois
tiré des articles montrerait un effondrement spectaculaire en remontant le
temps. Ce n'est pas la presse qui se tait, c'est la rétention.

1. *Première idée : l'archive corrige ça.* Fausse, mesurée : l'archive a été
   créée le 22/09 à partir de `feed.json`, donc ses vieux mois ont le même
   défaut — de 2023-12 à 2026-07, **uniquement des officiels**, zéro article
   ordinaire.
2. *Seconde idée : dessiner à partir du plus ancien article ordinaire.* Fausse
   aussi, vue **en regardant le rendu** et pas en lisant le code :

```
04/09 → 07/09 :   7 à 8 articles par jour
08/09 → 22/09 :  33 à 299 articles par jour
```

La falaise du 07/09, c'est 22/09 moins 15 jours : la limite de l'**ancienne
fenêtre de rétention**, passée à 30 jours seulement le 22/09 à 14h44. Ce qui
survit avant elle n'est même pas protégé — c'est ce que le plancher de 1 500
articles a gardé. Et le volume dépend en plus des sources ajoutées au fil des
semaines. La première version affichait donc « couverture complète depuis le
07/08, soit 46 jours », et une médiane de 43 articles par jour tirée vers le
bas par des jours élagués. Les deux étaient faux.

**Rien dans `feed.json` ne permet de dater une couverture complète.** Toute date
calculée côté app serait une devinette présentée comme un fait. La règle
retenue n'en devine aucune : **la fenêtre de rétention n'est jamais descendue
sous 15 jours**, donc un histogramme borné aux **14 derniers jours complets** ne
contient, par construction, aucun jour élagué — avec l'ancienne fenêtre comme
avec la nouvelle. La médiane, calculée sur ces seuls jours, passe à **84**.

Le graphique dit aussi ce qu'il mesure, parce que sa lecture naturelle serait
fausse : *« il mesure le fil, pas la presse »*. Un jour qui double peut être un
jour où une source a été ajoutée.

**Pas d'histogramme mensuel.** Il faudrait que le robot publie depuis quand il
garde tout — une modification du format publié, à décider séparément.

**Le graphique suit les règles de visualisation**, vérifiées plutôt
qu'estimées : une seule série donc pas de légende (le titre la nomme) ;
colonnes d'au plus 24 px, arrondies au sommet et carrées à la base, séparées
par 2 px de fond ; **un seul chiffre écrit** — le maximum — plutôt qu'un par
colonne ; et **un tableau** sous chaque histogramme, parce qu'une infobulle ne
s'affiche pas au doigt. La couleur d'accent a été passée au validateur :
**8,56:1** sur le fond sombre, **6,70:1** sur le clair, pour 3:1 requis.

**Tant que l'historique est partiel, la rubrique « Le fil » attend** au lieu de
calculer : sur les 300 articles du fichier allégé, elle annoncerait un rythme
faux sans le dire. Elle déclenche le rattrapage, qui est idempotent, et se
redessine quand il arrive.

Deux libellés corrigés en regardant la capture : « leur contenu arrive déjà par
d'autres sources » était faux pour une source tarie, qui n'apporte rien du
tout ; et « dernière *annonce* officielle » promettait trop — le dernier élément
officiel du 23/09 était un *« Follow … on yt »* de Rockstar. C'est une
**publication** officielle.

**La bascule de vue était le risque annoncé.** `setTab()` testait `isLogs` à
trois endroits ; ajouter une vue en en oubliant un seul laissait le fil ou la
recherche affichés sous les statistiques, sans la moindre erreur. `estVue` est
calculé une fois, et un contrôle navigateur vérifie chaque panneau dans chaque
vue. Une vue n'est jamais mémorisée : rouvrir l'app ramène au fil.

### Deux données de plus dans `feed.json` — 23/09/2026

Antoni a demandé « le plus de statistiques possible ». Deux d'entre elles
étaient impossibles sans que le robot publie une donnée de plus ; il a
autorisé les deux changements de format.

**La langue de chaque article.** 39 sources sur 63 n'avaient pas de champ
`lang` — toutes anglophones : Google News (EN), IGN, GameSpot, Polygon, Game
Rant, Reddit, Take-Two… Leurs articles partaient donc sans langue, et
**1 210 des 1 873 articles du fil** n'en avaient pas. Conséquence déjà visible
avant toute statistique : **l'onglet « News EN » de l'app ne montrait qu'une
minorité des articles anglais**, puisqu'il filtre sur `lang === "en"`.

Les 39 sources sont étiquetées dans `FEEDS` et dans la copie de secours de
l'app (`check_sources_sync` compare les deux). `repare_langues()` complète ce
qui a déjà été publié, d'après la source : les 1 210 sont tous réparés, il
n'en reste aucun. La passe ne fait que **compléter** — une langue déjà posée
n'est jamais réécrite, et une source inconnue laisse l'article sans langue
plutôt que de lui en supposer une. Elle tourne **après** le renommage des
sources, sans quoi une source renommée ne retrouverait pas la sienne ; un
contrôle lit l'ordre des appels dans le code compilé de `main()`.

L'onglet « News EN » se répare donc tout seul, au prochain passage du robot,
sans une ligne de code côté app.

**Depuis quand le fil est complet** — `couverture_depuis: "2026-09-08"`. C'est
une constante (`COUVERTURE_COMPLETE_DEPUIS`), et elle est écrite en dur parce
qu'**aucun article ne permet de la recalculer**. Elle vient de deux faits
datés : jusqu'au 22/09 la fenêtre était de 15 jours, donc ce qui a survécu
avant le 07/09 n'est qu'un reste ; et depuis le 22/09 l'archive reçoit le fil
entier à chaque passage, donc plus rien ne se perd. Le 07/09 est partiel, le
premier jour complet est le 08/09.

Tant que l'archive tient, cette date ne bouge plus. `audit_donnees.py` le
vérifie : **un mois absent de l'archive depuis cette date est signalé en
grave**, parce que l'app dessinerait un creux qui n'a jamais existé.
Contrôle structurel, volontairement : un jour sans article peut être vrai, un
mois absent de l'archive ne l'est pas.

### L'entête avait un grand vide — 23/09/2026

Signalé par Antoni, capture à l'appui : sous le titre, tout le bloc de droite
(badge et boutons) passait à la ligne et laissait un grand vide à gauche.

**Mesuré plutôt que supposé**, et le constat est plus nuancé qu'attendu : à sa
largeur (≈ 368 px), **le vide existait déjà avec quatre boutons**. Le 📊 ajouté
la veille l'a seulement étendu aux téléphones plus larges (390–412 px). Cinq
boutons tactiles de 34 px ne tiennent pas à côté du titre sous 390 px.

Deux dispositions ont été maquettées **dans l'app réelle** et envoyées en
capture : deux lignes voulues avec les cinq boutons en pleine largeur, ou trois
boutons seulement. Antoni a choisi la seconde. Le thème et ℹ️ quittent
l'entête : le thème avait déjà son sélecteur à trois modes en tête de ⚙️,
et les informations gagnent un bouton dans ⚙️, en plus de celui en bas du fil.
La carte perd 52 px de haut, soit plus de fil visible à l'ouverture.

**Le piège, annoncé avant de toucher à quoi que ce soit** : `applyTheme()`
écrivait l'icône dans `#themeBtn` à chaque changement de thème. Retirer le
bouton sans cette ligne, c'était un `getElementById` qui rend `null` et un
démarrage d'app qui plante dès le thème. La ligne est partie avec le bouton,
`toggleTheme()` aussi, qui n'avait plus d'appelant. Un contrôle navigateur
guette les erreurs au démarrage à chaque largeur.

Le bouton « Informations » de ⚙️ **ferme le panneau avant d'ouvrir le sien** :
deux dialogues empilés se disputeraient le piège du focus et la touche Échap.

Un contrôle existant exigeait 🌙 et ☀️ dans la page — ils servaient au bouton
de thème. Il est réécrit, pas supprimé : il vérifie désormais que l'entête ne
porte plus de bouton de thème *et* que le sélecteur de ⚙️ existe toujours, en
disant pourquoi, pour que personne ne le remette « par cohérence » en
réintroduisant le vide.

**Ce qui reste : 320 px.** L'entête tient sur une ligne de 340 à 412 px. À 320
il manque 16 px (258 disponibles, 274 nécessaires) ; les gagner demanderait de
réduire le titre sur ces seuls écrans. Le retour à la ligne y reste le repli
prévu pour ne pas déborder de la carte — sur des téléphones devenus rares.

### Le plus de statistiques possible : quatre rubriques — 23/09/2026

La vue passe de deux rubriques à quatre, en sous-onglets : **Le fil**,
**Sources**, **Robot**, **Ma lecture**. Chaque bloc disparaît toujours quand il
n'a rien à dire. Deux paragraphes plus haut sont dépassés : il y a désormais un
histogramme mensuel, et les jours ne sont plus bornés à 14.

**Le fil.** Articles par jour sur **tous les jours complets depuis
`couverture_depuis`**, plafonnés à 30 pour rester lisibles ; sans cette date
(ancien `feed.json`), la règle des 14 jours reste en secours. Un jour sans
article compte zéro au lieu d'être sauté. **Par mois**, seulement pour les mois
entièrement couverts, et seulement une fois l'archive chargée : le mois de la
couverture (commencé le 08) et le mois en cours sont exclus, puisqu'ils
dessineraient une baisse qui n'en est pas une. Puis l'heure (Paris) et le jour
de la semaine, les médias qui en parlent le plus (le vrai média est retrouvé
dans le suffixe des titres Google News, selon une règle stricte : au plus 32
caractères et 4 mots, sans ponctuation finale), les mots les plus fréquents
hors mots vides, **les mots qui montent** (7 derniers jours contre les 7
précédents, seulement avec 14 jours couverts, sinon la comparaison serait
inégale), la répartition français/anglais, les sujets les plus repris, et les
publications officielles par année, sur un axe continu : une année sans
publication apparaît à zéro.

**Sources.** L'état au dernier passage, celles qui apportent des articles
qu'aucune autre ne remonte, le volume rapporté, les codes HTTP avec un
libellé, les plus silencieuses (« jamais » d'abord), celles sans article
exclusif, et celles en forte baisse. La source Reddit au repos (tour de rôle)
n'a pas de code : elle n'a pas été interrogée, elle ne compte donc pas parmi
les réponses.

**Défaut vu en regardant la capture, pas dans les tests** : 17 sources
s'affichaient « sans réponse ». Elles avaient toutes répondu 304. Sur un 304,
le robot écrit `not_modified` et **n'écrit pas** `http_status` (le retour
anticipé de `fetch_feeds.py` ne le porte pas), alors que le contrôle se
servait d'un 304 dans `http_status`, une forme que le robot ne produit jamais.
L'app lit maintenant `not_modified`, et le contrôle reprend la forme réelle,
avec en plus une vraie source muette pour que les deux cas restent distincts.

**Robot.** Heure du dernier passage et son ancienneté, durée, nouveaux
articles, sources suivies, et la taille de ce qu'il garde : le fil et
l'archive. Tant que l'app n'a pas reçu de réponse du robot depuis
l'ouverture, Sources et Robot disent de toucher « Actualiser », parce que
l'app ne relit pas le robot toute seule au démarrage. « Arrive avec la
prochaine réponse » laissait croire qu'il suffisait d'attendre.

**Ma lecture.** Calculée sur le téléphone, rien n'en sort : les articles lus,
la part lue sur la fenêtre étudiée, les médias que tu lis le plus, et les
publications officielles encore non lues.

**Entre la publication et ton écran.** Pour mesurer ce délai, l'app note
maintenant **l'heure de première vue** de chaque article (`vu` dans
`seenMap`, jamais réécrite une fois posée), ainsi que la date de début de cet
enregistrement (`vus-depuis-v1`). Les deux vont dans la sauvegarde. Le délai
médian n'est affiché qu'à partir de **20 articles notés**, et seulement pour
ceux **publiés après le début de l'enregistrement** : un article de la veille
découvert à la mise à jour a été vu tard, pas en retard. Les délais négatifs
(horloge d'une source en avance) sont écartés. Avant 20, le bloc dit où en est
l'enregistrement plutôt que d'afficher un chiffre bâti sur trois articles.

**Mis en page à 320 px.** Quatre sous-onglets dans 288 px, avec les 14 px de
marge des onglets ordinaires, ne laissaient que 36 px de texte : « Le fil »
passait à la ligne et « Sources » débordait dans sa marge. Leur marge passe à
4 px. Un contrôle navigateur vérifie qu'aucune des quatre rubriques ne déborde
à 320 px, la largeur la plus étroite.

**Remarqué en passant, hors de ce lot** : à 320 px, la rangée de filtres
« Non Rockstar · Rockstar · RockstarMag » rogne ses libellés et le compteur de
RockstarMag. La règle CSS en cause n'est pas modifiée ici.

### « Officiel » veut dire publié par Rockstar — 23/09/2026

Le dernier « officiel » du fil était *« Follow affmalyt on yt by DEV_GTA6 in
Grand Theft Auto Online »*. En suivant le lien : une course GTA Online
**créée par un joueur**, hébergée sur `socialclub.rockstargames.com`. Elle
passait pour officielle parce que la règle ne regardait que le domaine — et
un officiel part en notification. Trois décisions d'Antoni, sur mesure faite
du fil et de l'archive entiers :

**Social Club n'est jamais officiel** (`DOMAINES_NON_OFFICIELS`, robot et app).
L'article reste dans le fil comme un article ordinaire. Rien à écrire pour le
passé : `recheck_official_status` recalcule déjà chaque drapeau à chaque
passage, il sera déclassé au suivant. Conséquence assumée : un officiel est
gardé à vie, celui-ci sortira du fil avec la fenêtre (l'archive le garde).
Le reste du domaine reste officiel, pages d'aide (`support.`) et boutique
(`store.`) comprises.

**Le site de Rockstar, en anglais et en français seulement.** Chaque article
du Newswire existe en plusieurs langues avec le même identifiant ; l'annonce
de l'album apparaissait en anglais, en allemand (`/de/`) et, en « autre
source », en espagnol du Mexique (`/mx/`). La collecte écarte désormais ces
pages dès que leur vrai lien est connu, et le journal dit combien.
`retire_pages_hors_langue` a retiré celles déjà publiées — l'article et
l'autre source —, et `archiver(…, exclure=…)` les retire de l'archive, qui
sinon les garderait par construction. L'exclusion ne s'applique qu'aux mois
que le fil touche, les seuls que l'archive relit ; une page à retirer encore
dans le fil y est forcément. Si une fusion après conflit de push la
remettait (`merge_feed.py` ne connaît pas la règle), le passage suivant la
retire de nouveau.

**Le piège, annoncé avant d'écrire une ligne** : `/VI/` — les pages du jeu —
se lit comme un code de langue (le vietnamien). La liste est donc
**explicite** et pas devinée : le site de Rockstar étant inaccessible d'ici,
elle vient de tous les liens Rockstar de l'historique git du fil. Une langue
jamais vue passe le filtre ; `audit_donnees.py` la signale
(`rockstar-langue-inconnue`), pour qu'on l'ajoute en connaissance de cause.

**Et c'est exactement ce qui s'est passé le 09/10/2026.** L'audit a signalé
`/it/` et `/es/`, jamais vus jusque-là. Relevé sur le fil ET l'archive avant
de décider :

```
/fr/ : 34   gardé — le français est suivi
/VI/ : 16   GARDÉ, ce n'est pas une langue
/it/ :  2   écarté
/br/ :  2   écarté
/es/ :  2   écarté
/ru/ :  1   écarté — apparu PENDANT le changement, le 09/10
/zh/ :  1   écarté — signalé par l'audit le 13/10, quatre jours après
```

La liste passe donc à
`LANGUES_ROCKSTAR_ECARTEES = ("br", "de", "es", "it", "mx", "ru", "zh")`.
La raison est mesurée : **10 des 12 articles du Newswire présents
dans l'historique y sont en plusieurs langues**, et celui des stations de
radio y figure **six fois** — en, fr, es, br, ru, zh. La cinquième est
apparue pendant l'écriture de ce paragraphe le 09/10, la sixième quatre
jours plus tard : ce n'était pas une projection pour novembre, c'est le
rythme réel du fil. Chaque nouvelle langue coûte une ligne, parce que
l'audit la nomme avant qu'elle ne fasse du bruit.

**Ce que ça coûte, dit plutôt que taire** : la page boutique du vinyle
(`store.rockstargames.com/it/…`) n'a aucun équivalent en ou fr dans le fil.
Elle part. Un article perdu contre trois doublons retirés, et le choix est
assumé.

**Un garde-fou de plus, au passage.** Le `/VI/` était protégé par un
commentaire et par un contrôle de comportement. Rien n'empêchait d'écrire
`vi` dans la liste — le jour où quelqu'un lirait l'avertissement de l'audit
et le prendrait pour du vietnamien, **16 pages Rockstar disparaîtraient du
fil et de l'archive, en silence**. Un contrôle verrouille maintenant la
cause : `"vi" not in LANGUES_ROCKSTAR_ECARTEES`.

**Des domaines vérifiés strictement.** En lisant le code : le domaine était
cherché *n'importe où* dans l'adresse (`in netloc` côté robot, `includes`
côté app). `faux-rockstargames.com`, `rockstargames.com.arnaque.net` ou
`rockstargames.com@arnaque.net` auraient été officiels. Désormais : le nom
d'hôte exact, ou un vrai sous-domaine — pour Rockstar, Take-Two et Rockstar
Mag. Vérifié avant de corriger : **aucun article** du fil ni de l'archive ne
change de statut.

Effet mesuré sur une copie des vraies données : **45 officiels → 43** (la
page allemande retirée, la course du joueur déclassée), 1 880 articles →
1 879, l'archive de septembre de 1 555 à 1 554 ; un second passage ne
réécrit rien.

### Les trois filtres du fil sur téléphone — 23/09/2026

Remarqué sur les captures de la vue statistiques : « Non Rockstar ·
Rockstar · RockstarMag » rognait ses libellés à 320 px. **Mesuré plutôt que
supposé, le défaut était bien plus large** : libellé et compteur côte à côte
ne tiennent dans leur bouton qu'à partir de **480 px** de fenêtre. À 390 px,
la largeur d'un téléphone courant, « RockstarMag 83 » touchait le bord.

**Le premier contrôle écrit était faux**, et ce sont les captures qui l'ont
montré : il comparait `scrollWidth` à `clientWidth`. Mais le contenu du
bouton est centré, il déborde donc des deux côtés, et `scrollWidth` ne voit
pas le débordement à gauche — le contrôle passait pendant que le texte
touchait le bord. Il compare désormais la boîte réelle du texte à la zone
intérieure du bouton, de 320 à 600 px.

Sous 480 px, le compteur passe sous le libellé et la marge latérale descend
à 4 px, comme pour les sous-onglets des statistiques ; sous 360 px,
l'espacement entre lettres disparaît, sans quoi « RockstarMag » dépassait
encore de 0,7 px à 320.

### Des graphiques plus détaillés — 23/09/2026

Demandé par Antoni : « des graphiques plus détaillés et jolis ». Une maquette
a d'abord été dessinée **dans l'app réelle, sur son vrai fil**, et envoyée
en capture ; il l'a validée telle quelle. Ce qui change :

- **Histogrammes** : une grille de repères ronds (0, 100, 200, 300) en
  trait fin, des dates sous l'axe à chaque semaine, les heures à 0, 6, 12,
  18 et 23 h, les sept jours de la semaine. La **médiane** est tracée sur le
  graphique par jour. Le maximum reste le seul chiffre écrit, en accent
  plein ; les autres colonnes sont atténuées.
- **Toucher une colonne ou une case écrit sa valeur** au-dessus du graphique
  — au doigt, une infobulle ne s'affiche pas. Un seul écouteur, posé sur le
  document, parce que les graphiques sont redessinés à chaque rendu.
- **Une carte jour × heure** (« Quand tombent les articles ») : 7 × 24 cases
  d'une seule teinte, cinq crans du clair au foncé, le fond gardé pour une
  heure sans article. Elle dit ce que les deux histogrammes ne disent qu'à
  moitié : *le jeudi à 14 h*, pas « le jeudi » et « 14 h » séparément.
- **Classements en barres** : médias, mots, sources qui apportent le plus,
  volume rapporté, médias lus. Le nom, un trait proportionnel dessous, la
  valeur à droite.
- **Français et anglais** : une barre à deux parts, avec sa légende et ses
  pourcentages. Une langue inconnue, s'il en reste, prend le gris des textes
  secondaires : ce n'est pas une troisième série, c'est un manque.
- **Les mots qui montent en haltères** : la semaine d'avant en gris, cette
  semaine en accent, sur une échelle commune.
- **Une jauge** pour la part lue, dans « Ma lecture ».

**Les couleurs sont calculées, pas choisies à l'œil.** Les deux teintes des
langues ont été passées à un validateur de palette (écart perçu, trois
formes de daltonisme, contraste), chacune sur le fond de son thème : bleu et
orange, `#3987e5` / `#d95926` en sombre, `#1d4ed8` / `#eb6834` en clair.
L'accent de l'app, trop clair pour servir de série en thème sombre, a été
refusé par le validateur pour ce rôle. Les colonnes atténuées sont l'accent
mélangé à 70 % au fond de la carte : **4,77:1** en sombre, **3,57:1** en
clair. La maquette était à 55 %, soit 2,61:1 en clair, sous les 3:1 requis
— refusé au calcul avant d'écrire la version finale.

**Deux défauts vus sur les captures, corrigés avant de publier** :
- la graduation arrondissait max/3 vers le haut, et 402 montait à **600** —
  un tiers du graphique vide. Elle prend désormais le plus petit pas rond
  qui couvre le maximum en cinq intervalles : 402 monte à 500 ;
- « Langue inconnue 4 · 0 % » se lisait comme « aucune » : une part qui
  existe mais s'arrondit à zéro s'écrit « < 1 % ».

Et un troisième, trouvé par le contrôle : la valeur touchée était collée à
son libellé, un lecteur d'écran annonçait « 503/10 ». Une vraie espace les
sépare.

Chaque graphique garde son tableau « Voir les chiffres », carte comprise ;
un contrôle navigateur compte un tableau par graphique.

### Sources, Robot et Ma lecture en graphiques — 23/09/2026

Suite directe du lot précédent, sur une seconde maquette tirée des vraies
données et validée par Antoni, avec trois choix de sa part. **Rien ne change
dans ce que le robot publie** : tout vient de données qui existaient déjà.

**Sources**
- *État des sources* : une barre à parts, une couleur d'état par statut
  (vert, gris au repos, ambre tarie, rouge muette ou cassée), chaque part
  nommée avec son nombre dans la légende.
- *Ce que chaque source rapporte, relevé après relevé* : une mini-courbe
  par source, **pour les 63** (choix d'Antoni), tirée de
  `sources_entries_history`. En tête, celles dont le volume bouge, puis les
  courbes plates. On y voit par exemple les 404 intermittents des flux
  YouTube, en dents de scie. Ce sont des *relevés* et non strictement des
  passages : le robot n'empile pas un 304, qui ne dit rien du volume (voir
  `maj_historique_entrees`) — le sous-titre le dit.
- *Réponses au dernier passage* : une barre en quatre familles (flux reçu,
  inchangé, erreur, sans réponse), la source au repos exclue ; le détail
  des codes reste dans son tableau.
- *Les plus silencieuses* : toutes celles qui se taisent depuis au moins
  une semaine, en barres, « jamais » d'abord et en gris — ce n'est pas une
  durée.

**Robot**
- *Les derniers passages* : les 30 derniers, lus sur GitHub **à l'ouverture
  de la rubrique** (choix d'Antoni), avec le jeton s'il est enregistré. Une
  colonne par passage : la hauteur est la durée totale, installation
  comprise ; un échec est en rouge ; un passage en cours est écarté.
  Toucher une colonne donne l'heure, le déclencheur (cron-job.org,
  planifié GitHub, manuel) et l'issue. La réponse est gardée cinq minutes :
  `renderStats()` est rappelé à chaque actualisation, et sans jeton GitHub
  n'accorde que 60 requêtes par heure. Si GitHub ne répond pas, le bloc le
  dit, le reste s'affiche.
- *L'archive, mois par mois* : en gris, les mois d'avant la couverture
  complète, qui ne gardent que les publications officielles — leur creux ne
  dit rien de la presse.

**Ma lecture**
- *Jour par jour* : lus en accent, non lus en gris, empilés, sur les mêmes
  jours et les mêmes articles que la part lue écrite au-dessus.
- *Par onglet* : trois jauges, aux règles des onglets (un article peut être
  à la fois Rockstar et RockstarMag). Les officiels n'étant pas dans la
  fenêtre des jours — gardés à vie —, la jauge Rockstar compte ceux publiés
  sur les mêmes jours.
- *Délais* : en sept tranches fines (choix d'Antoni) — < 5 min, 5–15,
  15–30, 30–60 min, 1–3 h, 3–12 h, > 12 h —, dès les 20 articles notés.

**Deux défauts pris par le contrôle avant de publier** : la colonne touchée
d'un graphique empilé passait entièrement en accent (la règle générale
« colonne choisie » peignait le non-lu en lu), et les graduations « 5 min »
passaient sur deux lignes à 390 px.

### Ce qui n'avait rien à faire

**Nommer ce qu'on perd avant d'effacer.** C'était la proposition, et elle était
fondée sur une lecture trop rapide : les confirmations d'ici nomment déjà la
conséquence, mot pour mot dans l'esprit de `garde-fous.js`. Et le champ du
jeton n'est jamais pré-rempli — on ne peut pas écraser d'un doigt qui glisse ce
qu'on ne voit pas. Zéro ligne écrite, la proposition était en trop.

**La synchronisation entre appareils.** Écartée après une question : GTA6_WATCH
se consulte surtout depuis un téléphone, donc un Worker à déployer et un état
partagé qui peut diverger ne répondraient à rien. Le vrai risque restant — un
navigateur qui nettoie ses données, un changement de téléphone — se couvre par
un export de fichier, sans infrastructure.

## Deux reprises de la même dépêche, à 0,003 du seuil — 06/10/2026

En comparant tous les titres deux à deux, 307 paires d'articles de sources
DIFFÉRENTES se ressemblent sans être fusionnées. Les huit plus proches sont
toutes la même actualité, et toutes entre **0,743 et 0,747** — contre un
seuil de 0,75. Ce n'est pas une dispersion, c'est un mur.

```
0.747  Twitch CEO claims GTA 6 Online will launch in 2027 - TheSixthAxis
       Twitch CEO says GTA 6 multiplayer will launch in 2027 - PC Gamer

0.747  Could GTA VI bring back casinos? - Omaha World-Herald
       Could GTA VI bring back casinos? - suncommercial.com
```

### La cause : le nom du média survit quand il est rare

`_SUFFIXES_MEDIAS` s'apprend sur l'historique, avec un minimum de trois
occurrences. Une **dépêche d'agence** est par nature reprise par des dizaines
de petits titres qui n'apparaissent qu'une fois chacun : aucun n'atteint le
minimum, leur nom reste dans le titre comparé, et c'est lui seul qui fait
diverger deux copies du même article.

Le correctif coupe aussi le segment final quand c'est un **nom de domaine
nu** — `suncommercial.com`, `newscentermaine.com` — sans attendre de l'avoir
vu trois fois. Un vrai bout de titre ne se termine jamais par un domaine
seul, donc le risque de couper du sens est nul.

**22 paires rapprochées → 43, et aucun titre réduit à moins de deux mots de
plus qu'avant.**

### Ce qui a été essayé et REFUSÉ

Couper tout segment final, sans condition : 60 paires au lieu de 43. Mais
sur les 618 segments vus une seule fois, cinq sont du vrai contenu :

```
« GTA 6 cars - all 89 confirmed vehicles »  ->  « GTA 6 cars »
« GTA 6 - La collector en images »          ->  « GTA 6 »
« Cover Reveal – Grand Theft Auto VI »      ->  « Cover Reveal »
« DualSense PS5 – Édition spéciale GTA 6 »  ->  la manette
« GTA 6 : UN LARGE APERÇU - ON DÉCOUVRE CELA ENSEMBLE ! »
```

Le dernier est le plus parlant : c'est la série de RockstarMag que
`titres_dune_meme_serie` existe pour tenir séparée. Couper ce suffixe
rendrait ses trois épisodes identiques et désarmerait le garde-fou. Le
minimum d'apprentissage est là pour ça, et il reste.

## Le seuil de ressemblance descend à 0,72 — 06/10/2026

Le retrait du nom de média a rapproché 43 paires au lieu de 22. Restait le
mur : huit reprises de la même actualité groupées entre **0,743 et 0,747**,
juste sous un seuil de 0,75.

Le README demandait déjà que toucher à ce seuil se vérifie « en rejouant
l'historique, pas en raisonnant ». C'est ce qui a été fait : la passe de
fusion rejouée sur le fil (3 248 articles) ET sur l'archive entière (3 637),
à chaque seuil, en lisant **une par une** les fusions supplémentaires.

```
0,74    +5 fusions
0,73    +9
0,72   +13 sur le fil, +15 sur l'archive
```

**Les 28 sont de vrais doublons, sans exception** : le coffret à 400 $ chez
cinq médias, le teasing Spotify en français et en anglais, les 4,1 millions
d'écoutes de l'album, la blague de Steven Adams sur la NBA, la carte « deux
fois plus grande », Lucia comparée à Arthur Morgan. Aucune fusion abusive.

On s'arrête à **0,72 et pas plus bas** : c'est la limite de ce qui a été
relu. En dessous, personne ne peut dire ce qui se passerait.

Le seuil est partagé avec la déduplication de la COLLECTE, pas seulement
avec la passe rétroactive — c'est ce qui rendait l'abaissement délicat, et
c'est pourquoi il a fallu un rejeu plutôt qu'un échantillon. Le défaut par
défaut de l'app (`similarityThreshold`) suit, pour que le mode direct juge
comme le robot.

### Le corpus figé a fait son travail

`test_fusions_du_corpus_fige` attendait huit fusions et en a trouvé neuf : le
coffret à 400 $ chez IGN Nordic et chez consequence.net, publiés le même
jour, que 0,75 laissait passer. Le test a signalé le changement avant qu'on
le découvre en production — c'est exactement ce qu'on lui demande. Le nombre
reste écrit en dur pour qu'un réglage ne puisse pas bouger ces fusions en
silence.

## Une bourse de crypto n'est pas une source d'actualité — 06/10/2026

Un jeton nommé « RICH OFF GTA 6 » a suffi à faire entrer Coinbase, OKX et
Binance dans le fil : quatre pages de cours, qui ne sont pas des articles.
Il y en aura d'autres — la spéculation sur le nom d'un jeu s'intensifie à
l'approche de sa sortie.

**Le filtre est sur le DOMAINE, et seulement sur lui.** Le premier réflexe
était d'écarter les titres contenant « price », « charts » ou « marketcap ».
Mesuré avant de l'écrire : **43 titres du fil les contiennent, dont 41
parfaitement légitimes** — le prix de GTA 6 à 80 $, le coffret à 400 $, les
audiences Netflix. Le filtre par mots-clés aurait supprimé l'un des sujets
les plus chauds du moment.

Une bourse ne publie jamais d'article de jeu vidéo : le domaine ne se trompe
pas, là où le vocabulaire se trompait quarante et une fois.

## Le robot passait 60 % de son temps sur deux fusions — 06/10/2026

Chronométrage de chaque passe rétroactive, sur les 3 240 articles réels :

```
fusionne_ressemblances_de_titre    19 973 ms   ← 60 % du passage
recheck_official_status                62 ms
fusionne_doublons_de_titre             12 ms
cap_items                               6 ms
repare_noms_de_sources                  2 ms
repare_attributions_croisees            1 ms
deduplique_couverture                   0 ms
repare_langues                          0 ms
```

Vingt secondes, sur un passage qui en dure trente-quatre, pour trouver
**deux** articles à fusionner.

### La cause

Pas la génération des paires candidates — elle coûte 748 ms. La boucle de
comparaison, sur **243 983 paires**. Et leur nombre grandit au carré :

| titres | plafond de rareté | paires | comparaison |
|---|---|---|---|
| 500 | 75 | 8 404 | 782 ms |
| 1 000 | 150 | 28 225 | 1 977 ms |
| 2 000 | 300 | 111 443 | 8 033 ms |
| 3 000 | 450 | **223 997** | **18 411 ms** |

`FUSION_RETRO_MOT_COMMUN = 0.15` est un seuil **relatif** : « un mot présent
dans plus de 15 % des titres ne désigne plus personne ». À 3 000 titres, un
mot présent dans 450 comptait donc encore comme rare, et produisait à lui
seul une centaine de milliers de paires.

**Le filtre se desserrait à mesure que le fil grandissait**, exactement à
l'envers de ce qu'on veut. Un mot dans 15 % des titres n'est rare à aucune
échelle.

### Le correctif, et son point de rupture

`FUSION_RETRO_MOT_RARE_MAX = 80`, pris en `min` avec le relatif — sous 533
titres, le relatif reste plus serré et rien ne change.

La valeur vient d'une mesure, pas d'une intuition. La passe a été rejouée
sur trois corpus en vérifiant à chaque fois que **les mêmes articles** sont
fusionnés :

| plafond | fil (3 240) | archive (3 635) | fil d'il y a 60 passages |
|---|---|---|---|
| relatif 15 % | 20 159 ms | 19 452 ms | 22 024 ms |
| 120 | 4 177 ms ✓ | 3 746 ms ✓ | 4 422 ms ✓ |
| **80** | **2 452 ms ✓** | **2 712 ms ✓** | **2 795 ms ✓** |
| 60 | 1 674 ms ✓ | 1 710 ms ✓ | 2 151 ms ✓ |
| 40 | 1 164 ms ✓ | 1 259 ms ✗ **perd une fusion** | 1 378 ms ✓ |

À 40, l'archive perd un rapprochement réel — ScreenRant et GameRant sur le
prochain jeu de Rockstar. 80 est le double de ce seuil.

**Résultat : les huit passes rétroactives enchaînées passent de ~20,1 s à
2,4 s, et le passage médian de 34 s à ~16 s.** Vingt-huit fois par jour.

### Ce que la mesure a RASSURÉ

`FUSION_RETRO_MAX = 3000` plafonne déjà le nombre de titres balayés : le
coût n'explosait donc pas le jour de la sortie, il était borné. C'était ma
crainte en commençant, et elle était infondée.

### Deux gardes, parce qu'un seul ne suffisait pas

`corpus_fusion.json` fige 700 articles réels — les 17 qui participent aux
huit fusions connues, plus du remplissage. `test_fusions_du_corpus_fige`
vérifie que les huit tiennent.

**Mais ce corpus ne garde PAS le plafond, et c'est écrit dans le test.** À
700 articles les fréquences de mots sont cinq fois plus basses que sur
l'archive entière : même un plafond de 15 y conserve les huit fusions. Le
corpus garde la LOGIQUE de rapprochement — règle des sources, interdit de
chaînage, séries, minimum de mots — pas le réglage.

Le plafond, lui, est tenu par `test_plafond_des_mots_rares`, qui fabrique
1 000 titres synthétiques : deux mots partagés par 100 titres ne doivent
apparier personne, deux mots partagés par 60 doivent toujours apparier. Il
faut plus de 533 titres pour que le plafond absolu morde, et un corpus de
cette taille se fabrique en trois lignes plutôt que de peser 200 Ko de plus.

Le premier jet de ce contrôle était faux, d'ailleurs : 60 titres partageant
tous les mêmes deux mots, en attendant qu'ils soient appariés. À 60 titres
le seuil relatif vaut 9, donc un mot présent 60 fois était DÉJÀ écarté bien
avant qu'on parle de plafond absolu — le contrôle vérifiait l'inverse de ce
qu'il annonçait.

## Une rafale d'annonces ne fait plus une rafale de réveils — 06/10/2026

La boucle d'envoi des annonces officielles n'avait pas de borne : un
article officiel, une notification, autant de fois qu'il le faut — dans
`push_notify` comme dans `discord_notify`.

Mesuré à l'époque sur tout l'historique : jamais plus de 3 dans une même
heure, 4 par jour. Le problème était donc théorique, et le plafond fut posé
à 5 — « au-dessus de tout ce qu'on a jamais observé : il ne se verra
jamais ».

**Ce paragraphe est devenu faux, et la façon dont il l'est vaut d'être
gardée.** Remesuré le 13/10/2026 sur le fil réel :

| | avant (mesure d'origine) | remesuré le 13/10 |
|---|---|---|
| maximum par heure | 3 | **16** (08/10, 18h) |
| maximum par jour | 4 | **27** (08/10) |

Le plafond avait déjà servi, et il avait été dépassé **d'un facteur trois**,
pendant que le commentaire continuait d'annoncer qu'il ne servirait jamais.
Une mesure vieillit ; une mesure **datée** se rattrape — c'est pour ça
qu'elles le sont toutes ici.

`NOTIFS_OFFICIELLES_MAX = 10` depuis le 13/10/2026 — au-delà, une seule
notification groupée qui annonce le nombre et, côté Discord, liste les
titres restants. Dix, choisi par Antoni : le jour de la sortie, chaque
annonce officielle compte vraiment et les regrouper ferait perdre le détail
de celle qu'on attend.

**Ce que ça coûte, dit plutôt que tu** : de 0h à 5h, seules les annonces
officielles réveillent le téléphone. Une rafale nocturne peut donc faire
dix vibrations d'affilée au lieu de cinq. C'est un choix assumé.

## Le journal des incidents — 06/10/2026

Ce chantier vient d'une erreur que j'ai commise, et il existe pour qu'elle
ne se refasse pas.

### Ce que j'ai dit, et ce qui était vrai

Le 05/10 au soir, j'ai annoncé à Antoni que `reddit-leaks` rendait un flux
vide « depuis deux passages » et qu'une alerte Discord partirait le
lendemain vers 18h. En rejouant **120 versions de `feed.json`** :

| annoncé | réel |
|---|---|
| flux vide depuis deux passages | **un seul** passage muet sur 120 |
| hier soir | le **02/10 à 00h02 UTC**, trois jours plus tôt |
| une alerte va partir | `alertee: false` — aucune, et aucune possible |

Rejouer l'historique Git était le **seul** moyen de le savoir. Le projet
savait dire « elle va mal MAINTENANT » (`sources_health`) et « DEPUIS
QUAND » (`sources_silence`). Il ne savait pas dire « elle est tombée deux
fois ce mois-ci, et les deux fois elle est revenue seule ».

La mémoire se perdait à une ligne précise de `suivre_sources_muettes` :

```python
if chrono["succes"] >= REPRISE_CONFIRMEE:
    ...
    continue          # l'incident disparaît pour toujours
```

À cet endroit le robot a tout sous la main — date de chute, date de retour,
alerte ou non — puis il jette.

### La règle qui sépare les deux

```
sources_silence    est l'ÉTAT     : ce qui va mal en ce moment.
sources_incidents  est la MÉMOIRE : ce qui est allé mal et n'y va plus.
```

Une panne **en cours** n'entre donc jamais au journal. L'y écrire créerait
deux sources de vérité qui finiraient par se contredire, et obligerait à
réécrire une entrée ouverte à chaque passage.

### Déduit, et non posé

`incidents_termines()` ne vit pas dans `suivre_sources_muettes` : une source
rétablie est exactement **celle qui était suivie avant et ne l'est plus
après**. Le déduire du dehors évite de changer une signature qu'appellent
six contrôles.

Deux cas ressemblent à un rétablissement sans en être un, et les confondre
écrirait des incidents imaginaires :

- une **source au repos** (tour de rôle Reddit) garde son chronomètre dans
  le suivi — elle n'en sort pas, donc elle n'est jamais vue comme revenue ;
- une **source retirée de FEEDS** en sort sans être revenue de quoi que ce
  soit. Elle n'a plus d'état dans `sources_health` : c'est ce qui la
  distingue.

### Le décodage compte comme une source

`suit_le_decodage` a la même forme que `suivre_sources_muettes`, et perd son
épisode de la même façon. Il entre au journal sous l'identifiant réservé
`__decodage__` — deux soulignés, hors d'atteinte d'un identifiant de FEEDS.

Sans lui, le journal aurait oublié **la panne du 03/10 : 61,6 heures, 851
articles abîmés**, le plus gros incident de la vie du projet. Un journal
d'incidents qui rate celui-là rate sa cible — et il l'a ratée quand même,
pour une autre raison. Voir « Les sept incidents d'avant le journal », plus
bas.

### Rétention

Trente jours (`INCIDENTS_JOURS`), plafonné à 100 (`INCIDENTS_MAX`), élagué
par l'âge d'abord et par le nombre ensuite — pour qu'un afflux récent ne
pousse pas dehors un incident d'hier au profit d'un d'il y a trois semaines.

### Le lendemain : le journal tel que livré se serait noyé — 07/10/2026

Le 06/10 au soir, j'ai écrit que le plafond de 100 ne servirait jamais,
parce qu'une source qui **alterne** échec et réussite ne ferme jamais son
incident. Le raisonnement est juste. La conclusion était fausse : je n'avais
pas compté les sources qui ne clignotent pas, mais qui tombent et reviennent
proprement, plusieurs fois par jour.

Les **630 versions de `docs/feed.json`** ont été rejouées à travers
`incidents_termines` le lendemain. Sur 21,3 jours :

| durée | nombre |
|---|---|
| moins d'1 h | 25 |
| 1 à 3 h | **246** |
| 3 à 12 h | 48 |
| plus de 12 h | **0 — jamais** |
| **total** | **319, soit 15 par jour** |

**449 incidents par mois pour un plafond de 100.** Le journal se serait
rempli en une semaine, à quinze lignes par jour, et « aucun incident depuis
30 jours » — la ligne qui justifiait de l'écrire — ne se serait plus jamais
affichée. La fonctionnalité se serait annulée elle-même au premier mois.

### La liste filtre, le compteur prend tout

Deux champs plutôt qu'un, parce qu'il y a deux questions :

```
sources_incidents         qu'est-ce qui est tombé ?      filtré, lisible
sources_incidents_compte  cette source va bien ?         tout, par mois
```

`incident_notable()` écarte de la **liste** deux choses :

- **les pannes de moins de `INCIDENTS_DUREE_MIN_H` = 3 h.** Un hoquet d'un
  passage n'est pas une panne, et il y en a 380 par mois ;
- **les sources déclarées `tombe_la_nuit`** dans `FEEDS`. Les deux flux
  YouTube descendent chaque nuit entre 4 h et 8 h — 43 épisodes sur 21
  jours, soit 61 par mois à eux deux, et **les deux premières places du
  classement**. Ce n'est pas une panne, c'est un horaire, documenté plus
  haut dans ce README depuis le 16/09.

Il en reste **8 par mois**. C'est une liste qu'on lit.

Rien n'est jeté pour autant, et c'est la contrepartie qui rend le filtre
acceptable : `compte_incidents()` compte **tout**, par mois et par source,
hoquets et nuits compris. Une source qui tomberait onze fois par jour sans
jamais passer trois heures deviendrait invisible sans lui — or c'est
exactement le profil des deux flux YouTube. Deux mois gardés
(`INCIDENTS_MOIS_GARDES`), 5 ko bruts pour 320 coupures sur 38 sources.

Le marquage `routine` est posé à la **clôture**, dans `incidents_termines`,
là où l'incident est fabriqué. Il est **déclaré dans `FEEDS`, pas deviné** :
une source non déclarée qui se mettrait à tomber toutes les nuits verrait
son compteur grimper tout de suite, ce qui permet de ne déclarer que ce
qu'on a réellement observé.

### Les sept incidents d'avant le journal

Le journal est **chronologique** : il n'enregistre un incident qu'au moment
où celui-ci se referme. Écrit le 06/10 à 22h33, il était donc vide — et la
panne du décodeur, rétablie le matin même à 07h36, n'y figurait pas. Quinze
heures d'écart, et l'incident le plus grave du projet manquait au journal
des incidents.

Les notables des trois semaines précédentes ont donc été **semés** dans
`docs/feed.json`, reconstruits par le même rejeu :

| fin | durée | source |
|---|---|---|
| 06/10 | **61,6 h** | Décodage Google News |
| 05/10 | 3,1 h | Xboxygen (flux natif) |
| 02/10 | 4,0 h | Reddit — fuites et rumeurs |
| 29/09 | 3,0 h | Jeuxvideo.com |
| 23/09 | 6,0 h | Reddit — fuites et rumeurs |
| 22/09 | 7,6 h | Reddit — mises à jour et DLC |
| 18/09 | 5,0 h | VGTimes |

La panne du décodeur est la seule qui ne vienne pas du rejeu :
`decodage_etat` n'existait pas encore pendant la panne, donc **aucune**
version de `feed.json` ne la porte. Elle a été datée sur `decode_failures`,
qui lui était publié :

```
03/10 15h02:51 UTC    0 échec     <- dernier passage sain
03/10 16h01:34 UTC  126 échecs    <- premier passage en panne
06/10 05h01:39 UTC  428 échecs    <- dernier passage en panne
06/10 05h36:17 UTC    0 échec     <- premier passage réparé (PR #131)
```

Soit 61,6 h, aux bornes exactes qu'aurait retenues `suit_le_decodage`. (Le
chiffre de 62,2 h annoncé le 06/10 était une approximation de mémoire ; les
bornes ci-dessus sont mesurées.) Le compteur a été semé de la même façon,
avec les 320 coupures des deux derniers mois.

### Le bloc qui s'affiche même vide

Dans les statistiques, rubrique Sources, juste après l'état courant :

```
Incidents des 30 derniers jours (2)
Pannes de source de plus de trois heures, terminées. Une source en
difficulté en ce moment figure dans le bloc du dessus.

  Reddit — fuites et rumeurs · 2 oct., 4 h        résolu seul
  Décodage Google News · 6 oct., 3 j           alerte envoyée

Coupures par source, ce mois-ci
Toutes les interruptions, y compris celles d'un seul passage et les
nuits où YouTube ne répond pas. Un chiffre qui monte sans qu'aucun
incident ne soit listé, c'est une source qui s'effrite.

  Rockstar Games (YouTube)              6 coupures · 2 j au total
  RockstarMag (YouTube)                 6 coupures · 2 j au total
  Rockstar Games (officiel EN)          4 coupures · 6 h au total
```

Et quand il n'y a rien :

```
Incidents des 30 derniers jours
Aucun incident de plus de trois heures depuis 30 jours.
```

**C'est cette dernière ligne qui justifie le chantier.** C'est l'affichage le
plus fréquent, et c'est celui qui m'aurait évité de me tromper. La masquer
quand il n'y a rien reviendrait à ne rendre lisible que la mauvaise
nouvelle. Elle **dit son seuil** : sans « de plus de trois heures », elle
promettrait zéro coupure là où il y en a 449 par mois, et redeviendrait le
genre de phrase qui m'a fait me tromper.

Le compteur ne montre que **le mois le plus récent** : deux mois empilés
diraient une tendance que personne n'a demandée, et le mois précédent reste
dans `feed.json` pour qui veut le lire.

Le titre évite soigneusement les mots « État des sources » : les contrôles
navigateur repèrent les blocs par leur texte, et deux blocs portant cette
phrase casseraient le sélecteur des autres. Un contrôle le vérifie.

## main() s'exécute enfin dans un test — 09/10/2026

**Le constat 4.5 de l'audit du 08/10.** `main()` fait 493 lignes et une
complexité de 82 — trois fois la fonction suivante. C'est elle qui décide
de tout ce qui est publié. **Aucun test ne l'exécutait.** Deux d'entre eux
découpaient son texte source à partir de `def main(` et vérifiaient que des
chaînes s'y trouvaient :

```python
check('"sources_incidents": journal_incidents' in corps, …)
```

Tout ce qu'elle orchestre était bien testé isolément ; l'orchestration, non.
Un test qui lit du texte ne peut attraper ni un ordre d'opérations inversé,
ni une mauvaise variable passée, ni un chemin d'exception. Et il casse sur
un renommage anodin : le 07/10, renommer une variable locale a fait tomber
un contrôle alors que le comportement était rigoureusement identique.

### Ce qui est neutralisé, et rien d'autre

| neutralisé | pourquoi |
|---|---|
| `collect_feed_items` | la feuille réseau. Tout le reste de `fetch_all_feeds` tourne pour de vrai : les files par domaine, les fils, la reprise. |
| `fetch_missing_images` | va chercher les `og:image` sur le web. |
| `HOST_PAUSE` | une politesse d'une seconde entre deux requêtes vers le même domaine. Il n'y a pas de serveur à ménager ici, et la garder coûtait **8,5 s par passage** pour ne rien vérifier. |

Le reste s'exécute : lecture du fil, réparations rétroactives,
déduplication, plafond, santé des sources, incidents, garde-fou de
publication, écriture du fil, de l'allégé, de l'archive, de son index et du
cache de décodage. Le tout dans un répertoire jetable, et le répertoire de
travail est rendu tel qu'il était — un contrôle le vérifie.

### Ce que seul un passage complet montre

- **La déduplication de bout en bout.** Deux reprises du même sujet entrent
  par deux sources et ressortent **en une**, la perdante conservée en
  source supplémentaire. C'est l'ordre de `FEEDS` qui décide laquelle
  possède l'article, et cet ordre ne s'observe nulle part ailleurs.
- **L'état cumulatif fait l'aller-retour.** `sources_incidents` et
  `sources_incidents_compte` sont relus depuis `stored` et republiés : les
  perdre les remettrait à zéro à chaque passage, en silence.
- **Le compteur annoncé est le vrai.** `new_this_run` est comparé à ce qui
  est réellement entré, et le journal du passage ne signale aucun écart.
- **Les quatre fichiers sont écrits ensemble**, et l'allégé annonce le
  total du fichier COMPLET — le piège documenté plus haut.
- **Ce que le fil écarte n'entre pas dans l'archive.** Elle garde par
  construction ; c'est `exclure=` qui l'en empêche.
- **L'idempotence.** Un second passage sur les mêmes données n'ajoute ni ne
  perd aucun article. Chaque étape prise à part peut être idempotente sans
  que leur enchaînement le soit.

**18 vérifications, en moins d'une seconde.** Les deux contrôles sur le
texte de `main()` restent : ils vérifient un ORDRE d'instructions que le
résultat seul ne montre pas.

## L'onglet « Actu majeure » — 09/10/2026

Demandé par Antoni : un onglet à côté de « Tous les articles ».

### La mesure qui a décidé de ce qu'il contient

Avant d'écrire une ligne, compté sur le fil réel :

```
50 articles majeurs sur 3 291        1,5 %
   3 rédactions : 40
   4 rédactions :  9
   5 rédactions :  1

médiane : 1 par jour
12 des 30 derniers jours : AUCUN
```

**C'est ce 12 sur 30 qui a tranché.** En filtre du jour, l'onglet aurait été
vide 40 % du temps — on l'ouvre une fois, il est vide, on ne l'ouvre plus.
En **chronologie complète** il couvre deux mois, il est toujours plein, et
il se lit d'un bout à l'autre comme l'histoire de ce qui a compté. Antoni a
choisi la chronologie.

Le filtre est le même dans les deux cas ; c'est la PROMESSE qui change.

### Un seul juge, trois appelants

L'onglet, sa pastille de non-lus et le badge 🔥 de la carte répondent à la
même question. Le badge la calculait en ligne dans `renderCard` ; l'onglet
aurait pu la recalculer ailleurs. Deux calculs séparés peuvent diverger —
un article avec le badge mais absent de l'onglet, ou l'inverse — et les
deux auraient été « justes » isolément, donc invisibles à tout contrôle.

`estMajeur(item)` est désormais le seul endroit qui décide, et il lit
`hotThreshold` (publié par le backend sous `hot_threshold`) plutôt qu'une
constante recopiée : le jour où le seuil bougera, les trois bougeront
ensemble. Un contrôle vérifie qu'aucun des trois ne refait le calcul dans
son coin.

Le vocabulaire suit : la carte passe de `🔥 3 SOURCES` à
**`🔥 ACTU MAJEURE · 3 SOURCES`**. En lisant une carte on voit maintenant
POURQUOI elle est dans cet onglet. Le nombre reste — un sujet à cinq
rédactions n'est pas un sujet à trois.

### Le défaut trouvé en le livrant, et qu'aucune relecture n'aurait vu

La rangée du haut porte maintenant deux boutons. Mesuré au navigateur,
pastille à « 50 » :

```
320 px : contenu 338 px pour 288 px visibles -> « Actu majeure » coupé de 50 px
360 px :                                     -> coupé de 10 px
390 px et au-delà : entier
```

**Et le texte ne débordait d'aucun bouton.** C'est ce qui rend le défaut
sournois : `.tab` est en `white-space:nowrap` et `flex-shrink:0`, donc les
boutons gardaient leur largeur idéale et c'est la RANGÉE qui débordait, en
devenant scrollable. Le contrôle de débordement de texte existant — celui
écrit pour « RockstarMag » le 23/09 — serait passé au vert.

Un onglet qu'il faut deviner et faire défiler pour voir est un onglet mort,
et c'était justement le nouveau. Même remède que pour la rangée du bas :
sous 479 px, les deux boutons ont le droit de rétrécir et de revenir à la
ligne.

Deux contrôles plutôt qu'un, maintenant, à huit largeurs : le texte tient
dans son bouton, **et** la rangée entière tient dans l'écran.

### Ce que ça n'a pas coûté

**Zéro ligne de backend.** `extraSources` est publié sur chaque article
depuis le début et `hot_threshold` depuis presque aussi longtemps : l'app
avait déjà tout ce qu'il fallait, elle ne s'en servait que pour un badge.

`HOT_SOURCE_THRESHOLD` n'a pas bougé et reste à 3. L'onglet le rend visible
pour la première fois, ce qui augmente l'enjeu du seuil à l'approche du
19 novembre — mais la mesure est faite : le 17/09, 309 articles dans la
journée, et la proportion de majeurs est restée à 2 %. Le seuil fixe a tenu
le seul vrai pic qu'on ait. Le changer en même temps que l'onglet aurait
été changer deux choses à la fois.

## L'archive se charge mois par mois — 06/10/2026

GTA 6 sort le 19 novembre. L'archive pèse aujourd'hui 3,4 Mo pour onze mois ;
le mois de la sortie en pèsera plusieurs fois autant à lui seul, à ~986
octets par article. Le changement se fait donc maintenant, tant que le volume
permet de le tester tranquillement — le faire en décembre serait le faire
dans l'urgence.

### Ce que je croyais, et ce qui est vrai

Je pensais l'archive purement optionnelle : une ligne, un bouton, un poids
annoncé avant de cliquer. C'est faux. `rattrapeToutEnArrierePlan()` la
télécharge **en entier, automatiquement, à chaque ouverture de l'app**, après
l'affichage du fil. Le bouton n'est qu'un recours pour quand ce rattrapage
n'a pas abouti.

Antoni a décidé de **ne pas toucher à ce chargement automatique** : il reste
global et sans limite. Le choix est assumé, et il a son revers, dit ici plutôt
que taire : en décembre, l'app prendra plusieurs mégaoctets toute seule à chaque
ouverture. Le jour où ça gêne, c'est `rattrapeToutEnArrierePlan` qu'il faudra
borner, pas la ligne d'archive.

### Un bouton par mois

La ligne d'archive n'apparaît que lorsque le rattrapage automatique n'a pas
abouti — réseau coupé, délai dépassé, onglet fermé trop tôt. C'est
précisément le moment où tout redemander d'un coup a le plus de chances
d'échouer encore, et où ne vouloir qu'un mois est légitime.

`docs/archives/index.json` porte le poids de CHAQUE mois depuis le 22/09 : il
a été écrit pour ça, il suffisait de s'en servir.

```
archive : 20 de plus, 2026-07 → 2026-08 (20 Ko)
[ août 26 (12 Ko) ] [ juil. 26 (8 Ko) ] [ Tout (20 Ko) ]
```

Trois règles tiennent le reste :

- **`loadArchive(mois)`** prend un mois, `loadArchive()` prend tout ce qui
  manque. Le rattrapage automatique et le bouton « Tout » passent par la
  seconde forme, inchangée ;
- **un mois n'est acquis que si TOUTES ses tranches sont arrivées.** Le
  marquer sur une lecture partielle le retirerait des boutons, et ce qui
  manque ne serait plus jamais redemandé ;
- **`archiveChargee` se déduit** des mois réellement lus au lieu d'être posé
  dès qu'une passe se termine. C'est lui qui commande le graphique mensuel
  des statistiques, qu'un mois manquant fausserait.

Le bouton « Tout » disparaît quand il ne reste qu'un mois : deux boutons pour
le même geste ne servent personne.

### Ce que le test a appris

Deux échecs à l'écriture du contrôle navigateur, aucun dans le code de l'app :

- `poidsLisible` compte en multiples de 1024. 1 500 000 octets font 1,4 Mo,
  pas 1,5. Mon attente était fausse, pas l'affichage ;
- **Playwright donne la priorité au gestionnaire de route enregistré en
  DERNIER.** Une route précise posée avant une route générale est masquée par
  elle : mon 503 simulé n'était jamais servi, et le test passait en croyant
  vérifier l'échec d'une tranche. Un seul gestionnaire qui aiguille, et le
  cas se vérifie vraiment.

## Le cache de décodage quitte le réseau — 06/10/2026

Une mesure, et tout le reste en découle. Poids réellement transféré, gzippé,
comme GitHub Pages le sert :

```
feed.json      1004 Ko  dont 533 Ko de source_link   (53 %)
archives       1127 Ko  dont 593 Ko de source_link   (53 %)
```

`source_link` — le lien de kiosque Google News d'où vient un article — pesait
**33 % des octets bruts mais 53 % des octets compressés**. Ces liens sont du
base64 : à haute entropie, donc quasi incompressibles, là où titres,
descriptions et domaines se tassent très bien. Ils dominaient le fichier
compressé sans dominer le fichier brut, ce qui est exactement le genre de
chose qu'on ne voit pas sans mesurer.

**Et l'app ne s'en sert presque pas.** Son unique lecteur côté navigateur est
`migreLiensDecodes`, qui suit un article jusqu'à sa nouvelle adresse quand le
robot corrige son lien. Le vrai consommateur est le ROBOT : sans ce cache, il
re-décoderait à chaque passage des liens déjà résolus, à une seconde pièce.

Le besoin était réel, sa place sur le réseau ne l'était pas.

### Ce qui a changé

Le cache a son propre fichier, **`decode-cache.json`, à la racine et non dans
`docs/`** : GitHub Pages ne sert que `docs/`, si bien que l'app ne peut même
pas le demander par erreur. C'est de l'état de travail, pas du contenu de
site.

Deux détails qui comptent plus qu'ils n'en ont l'air :

- **il est écrit TRIÉ.** Le robot le réécrit 28 fois par jour ; dans l'ordre
  d'insertion, deux passages voisins le brasseraient différemment et Git ne
  saurait plus en faire un petit delta. Trié, un passage qui ajoute trois
  liens produit un diff de trois lignes ;
- **il s'élague tout seul.** Une entrée n'est gardée que si son article est
  encore joignable — dans la fenêtre, ou cité comme « autre source » d'un
  article de la fenêtre. Un lien de kiosque qui reparaît dans un flux pointe
  vers un article que `plancher_de_retention` refuserait de toute façon, et
  ce refus tombe AVANT le décodage. Garder l'entrée ne ferait rien gagner.

Les articles publiés gardent `source_link` **sept jours**
(`JOURS_SOURCE_LINK_PUBLIE`), pour que l'app puisse suivre un lien corrigé.
Le réglage vient de la mesure, pas du jugé — poids de `feed.json` gzippé
selon la fenêtre : aucune 461 Ko, 2 j 504 Ko, **7 j 615 Ko**, 14 j 749 Ko,
30 j 966 Ko. Sept jours prennent les trois quarts du gain et couvrent tout
téléphone qui ouvre l'app une fois par semaine.

L'ordre dans `main` n'est pas négociable, et un test le verrouille : le
garde-fou de publication, PUIS l'écriture du cache, PUIS l'élagage du champ,
PUIS la publication. Retirer le champ avant d'avoir écrit le cache perdrait
la correspondance pour de bon.

### L'archive aussi, et il fallait y penser

`archiver` ne relit que les mois que la fenêtre touche. Les mois plus anciens
ne sont jamais réécrits : ils auraient gardé leur `source_link` indéfiniment,
or c'est là qu'est la moitié du poids de l'archive.
`elague_source_link_archives` fait la passe, une fois, puis ne trouve plus
rien à faire. Même garde-fou que partout ailleurs : un mois dont une tranche
est illisible n'est pas touché.

### Le résultat

```
                      avant      après
index.html            108 Ko     108 Ko
feed-recent.json      107 Ko     107 Ko
feed.json            1004 Ko     619 Ko
archives             1127 Ko     681 Ko
chargement complet   2,29 Mo    1,48 Mo    (−35 %)
```

La **première ouverture ne change pas** : les 300 articles du fichier allégé
ont tous moins de sept jours, ils gardent donc leur `source_link`. Le gain
est sur ce qui vient après — le rattrapage automatique de l'historique
complet, et l'archive. C'est-à-dire sur tout ce qu'un téléphone télécharge
une fois qu'il a affiché quelque chose.

Effet secondaire : 832 Ko bruts de moins à chaque écriture de `feed.json`,
soit 28 fois par jour, ce qui freine d'autant la croissance du dépôt.

### Ce que la mesure a fait ABANDONNER

Ne plus stocker les booléens à `false` (`official`, `rockstarmag`,
`specialist`) retire 166 Ko bruts — et **6 Ko gzippés, 0,6 %**. Les booléens
répétés sont précisément ce que la compression efface. L'idée paraissait
bonne et aurait touché le format publié pour rien ; elle a été écartée sur
le chiffre, pas sur l'intuition.

## La panne du décodage Google News — 03/10/2026

Trois jours de panne totale, silencieuse, sur la moitié des sources. Elle est
racontée ici en entier parce que la cause n'était pas dans le code du dépôt et
qu'aucun test ne pouvait la voir venir.

### Ce qui s'est passé

Les six sources Google News ne donnent pas l'adresse de l'article : elles
donnent une adresse de kiosque, `news.google.com/rss/articles/CBMi…`, qu'il
faut décoder. C'est le rôle de `googlenewsdecoder`, et le décodeur est importé
sous `try` — sans lui le robot doit continuer de tourner plutôt que de
s'arrêter net.

Le 03/10/2026 à 15h23 UTC, `selectolax` publie sa version 1.0.0 et retire son
ancien moteur d'analyse, « Modest ». `googlenewsdecoder` en dépend sans borne
haute (`selectolax>=0.4.12`) et importe précisément celui-là. Au passage
suivant, 16h00 UTC — trente-sept minutes plus tard — `pip` installe la 1.0.0,
l'import lève `ImportError`, le `try` l'attrape, `HAS_DECODER` passe à `False`,
et le robot continue comme si de rien n'était.

Les conséquences se sont empilées, et aucune n'était visible dans le journal :

- les articles entrent avec le lien du kiosque. 398 dans la fenêtre, 453 dans
  l'archive au moment de la réparation ;
- l'app affiche le favicon et le nom du kiosque au lieu de ceux du média,
  parce qu'elle les déduit du domaine du lien ;
- Google News sert la même vignette grise pour tous : les articles perdent
  leur miniature ;
- **plus aucun article n'est reconnu comme officiel.** `statut_officiel` juge
  sur le domaine du lien DÉCODÉ : une annonce de Rockstar arrivée par Google
  News devenait un article ordinaire, sans notification ;
- la déduplication par lien ne rapproche plus deux kiosques différents qui
  mènent au même article.

Un second défaut s'est glissé par-dessus, et il aurait prolongé la panne après
la réparation du premier : Dependabot avait relevé `googlenewsdecoder` dans la
PR #130, et la nouvelle version renomme la clé de sa réponse — `status`
devient `success`. Le code lisait `result.get("status")`, donc même un
décodeur réparé n'aurait rien rendu. Il lit désormais les deux.

### La vraie cause

Pas `selectolax`, et pas `googlenewsdecoder` : **onze dépendances indirectes
n'étaient pas épinglées**. `requirements.txt` ne figeait que les cinq paquets
que le robot importe lui-même. Tout ce que `pip` tirait derrière elles prenait
la dernière version publiée, à chaque passage, sans que rien ne soit testé.

Épingler les directes ne protège donc de rien : la version qui tourne
réellement est celle du graphe entier. `requirements.txt` fige maintenant les
35 paquets, et Dependabot voit enfin ce qui est installé plutôt qu'un tiers de
l'ensemble. `selectolax` y reste sous la 1.0 tant que le décodeur importe
`selectolax.parser` ; à relever quand il passera à `selectolax.lexbor`.

Pour mettre à jour : installer dans un environnement vide, vérifier que
`from googlenewsdecoder import gnewsdecoder` passe, puis `pip freeze`.

### Le garde-fou qui manquait encore — 16/10/2026

Tout ce qui précède surveille le décodage **à l'exécution**. Rien ne
surveillait sa **mise à jour**, et ça s'est vu dix jours plus tard :
Dependabot a ouvert une PR remontant `selectolax` à 1.0.0 — le paquet et la
version exacts de la panne — et elle est passée **verte sur les quatre
suites**, décodeur cassé.

Logique, et c'est le piège : le repli est volontaire. Sans décodeur le robot
doit continuer de tourner, donc rien ne plante. Les deux seules assertions
qui parlaient du décodeur portaient sur le **texte** de `fetch_feeds.py`
(« `HAS_DECODER` et `DECODEUR_ABSENT` existent bien »), pas sur le fait que
l'import réussisse.

`test_le_decodeur_google_news_est_vraiment_la` l'exige désormais :

- `fetch_feeds.HAS_DECODER is True` — le contrôle qui compte, à lui seul
  suffisant pour faire virer la PR au rouge ;
- `selectolax.parser` s'importe et analyse — le module nommément retiré par
  la 1.0, cité pour que le prochain lecteur ait le nom exact ;
- `_parse.parse_signature()` et `_parse.article_id()`, **hors ligne** :
  deux fonctions pures qui passent par selectolax, pour exercer l'étage qui
  casse sans ouvrir une connexion — la suite ne fait pas de réseau, c'est sa
  propriété de fond.

Vérifié capable d'échouer en simulant selectolax 1.0 (un faux paquet qui
n'expose que `lexbor`) : quatre contrôles passent au rouge, avec le message
`No module named 'selectolax.parser'` — mot pour mot celui du 03/10. Et
l'import de `_parse` est protégé : un `from googlenewsdecoder import _parse`
sec aurait levé à cet endroit précis et emporté les mille contrôles suivants.

**Les trois PR Dependabot du moment, tranchées avec ça en main** :
`pycparser 3.11` passe (transitive de `cffi`, sans borne, quatre suites
vertes) ; `multidict 7.1.0` est refusée — `aiohttp 3.14.4` exige
`multidict<7.0`, l'installation échoue avant les tests ; `selectolax 1.0.0`
est refusée tant que `googlenewsdecoder` (toujours en 0.2.1, publiée le
20/09/2026) importe `selectolax.parser`.

### Pourquoi personne n'a rien vu pendant trois jours

Le robot surveille ses sources — une source muette déclenche une alerte
Discord — mais le décodage n'était surveillé par rien. Il échouait à 100 %
sans qu'une seule ligne le dise, et les sources, elles, répondaient
parfaitement : elles rendaient des articles, simplement avec le mauvais lien.

`suit_le_decodage()` comble ce trou. Le décodage est désormais suivi comme une
source : il a un état publié dans `feed.json` (`decodage_etat`), il déclenche
une alerte Discord quand il tombe et une autre quand il revient, et l'alerte
n'est émise qu'au CHANGEMENT d'état — pas à chaque passage. Deux garde-fous :

- `DECODAGE_MIN_POUR_JUGER = 10` : en dessous de dix tentatives, on ne
  conclut rien. Un passage où trois liens échouent n'est pas une panne ;
- la raison est conservée. Quand c'est l'import qui a échoué, le message
  Discord porte le texte de l'`ImportError`, c'est-à-dire exactement le nom
  du paquet fautif.

### La réparation rétroactive — 06/10/2026

Réparer le décodeur ne répare pas les articles déjà entrés : l'historique est
rechargé tel quel, il ne repasse jamais par la collecte. Les 453 seraient
restés pour toujours avec le lien du kiosque. Antoni a demandé une correction
rétroactive, et tout d'un coup plutôt qu'étalée.

Trois passes, dans cet ordre :

1. **`redecode_liens_stockes()`** reprend les articles du fil. Pour chacun,
   l'ancien lien part dans `source_link`, le vrai lien le remplace, et la
   vignette du kiosque est effacée pour que la vraie soit cherchée ensuite.
   Elle tourne AVANT `recheck_official_status`, qui juge sur le domaine : lui
   donner les liens réparés est ce qui remet les annonces Rockstar à leur
   place ;
2. **`fetch_missing_images()`** reçoit ces articles en plus des articles
   neufs. C'est la seule exception à sa règle « jamais sur l'historique », et
   elle est nécessaire : sans elle, les articles qu'on vient de priver de leur
   vignette grise n'en auraient plus du tout ;
3. **`redecode_archives()`** fait la même chose dans `docs/archives/`. Elle
   n'est pas facultative pour deux raisons. L'archive garde ce que le fil a
   perdu — 55 articles n'existaient plus que là, et aucune autre passe ne
   serait venue les chercher. Et surtout, sans elle la réparation du fil
   ABÎMERAIT l'archive : `archiver` fusionne par lien, donc un article dont le
   lien change y entrerait une seconde fois, à côté de sa copie restée sous
   l'ancien lien, que plus rien ne retirerait. Elle corrige la copie archivée
   en place, et la fusion retrouve sa clé.

Un budget de temps encadre les deux passes de décodage
(`BUDGET_REDECODAGE_S`, `BUDGET_REDECODAGE_ARCHIVE_S`). Le job est coupé à
20 minutes et un job coupé ne publie RIEN — ni les articles du jour, ni les
réparations déjà faites. Ce qui dépasse repart au passage suivant, puisqu'un
décodage raté n'est jamais mis en cache. La passe s'arrête aussi d'elle-même
si un lot entier ne résout rien : insister sur 400 liens quand Google refuse
ne ferait qu'aggraver le refus.

Tout cela est idempotent. Un article déjà décodé n'a plus de lien
`news.google.com`, donc plus rien à faire — les passes coûtent zéro une fois
le travail fait, et peuvent rester en place.

### Côté app : ne pas perdre les articles lus

Tout l'état local est rangé PAR LIEN — articles lus, articles déjà vus, copie
locale du fil. Changer un lien côté serveur revient donc, vu du navigateur, à
remplacer un article par un autre : les 453 seraient redevenus non lus ET
« nouveaux » d'un coup, badge compris.

`migreLiensDecodes()` suit le déménagement. `source_link` porte l'ancien lien
et était déjà publié : il suffit. La fonction ne CRÉE jamais rien, elle
déplace ce qui existe — donc elle est sûre, et idempotente puisqu'au passage
suivant l'ancienne clé n'existe plus. Elle est appelée sur le fil et sur
chaque fichier d'archive, les 55 articles sortis de la fenêtre ne passant que
par le second.

Elle sert au-delà de cette panne : `source_link` est posé chaque fois qu'un
lien Google News est résolu, donc toute correction future de lien sera reprise
de la même façon, sans une ligne à écrire.

### Ce qu'on en retient

- Une dépendance indirecte non épinglée est une dépendance non testée. Le
  fichier fige le graphe entier, pas la façade.
- Un `try: import` qui se rabat silencieusement doit garder la raison et la
  dire. `DECODEUR_ABSENT` existe pour ça.
- Tout ce qui peut tomber tout seul doit être surveillé comme une source. Les
  sources l'étaient, le décodage ne l'était pas, et c'est exactement par là
  que c'est arrivé.
- Une correction de collecte ne corrige pas l'historique. Toute passe
  rétroactive doit traiter le fil ET l'archive, sans quoi la fusion par lien
  fabrique des doublons.

## Un article republié restait dans deux mois — 13/10/2026

L'audit annonçait, quatre jours après le lot précédent :

```
⚠ L'index annonce un total différent de ce qu'il contient
     index : 4647 articles
     fichiers : 4641 articles
```

Six articles étaient rangés dans **deux mois d'archive à la fois**. Ils
étaient trois quatre jours plus tôt : l'écart grandissait tout seul.

**La cause, et elle n'avait rien d'un bogue d'écriture.** Les six avaient
exactement le même motif — un média republie un article sous la **même
URL** avec une date fraîche, parfois un nouveau titre :

```
2026-09.json  2026-09-15T21:35:50  7 Major GTA 6 Questions the Previews Hav…
2026-10.json  2026-10-06T21:35:51  12 Biggest GTA 6 Questions the Previews…
```

`archiver()` range chaque article dans le mois de **sa date du jour**, et ne
relit que les mois que la fenêtre touche. Quand la date passe de septembre à
octobre, la copie neuve est écrite dans octobre et **celle de septembre
devient orpheline pour toujours** : plus rien ne la relira. Rien dans le
code n'imposait qu'un lien n'existe que dans un mois.

Ce n'était pas visible sur le site — le fil dédoublonne à l'affichage —
mais le compteur de l'archive dérivait, et il allait dériver bien plus vite
en novembre.

**`dedoublonne_archives()`** fait désormais respecter l'invariant sur toute
l'archive, à chaque passage, entre `archiver` et l'écriture de l'index. En
cas de doublon, **la copie la plus récente gagne** : c'est la version mise à
jour, et c'est déjà la règle de fusion d'`archiver`. Mesuré sur l'archive
réelle : 4647 → 4641, deux mois réécrits, et le rejeu ne touche plus rien.

**Ce que ça coûte, dit plutôt que tu.** Un mois révolu pouvait jusqu'ici
n'être écrit qu'une fois et mis en cache pour toujours. Il peut maintenant
être réécrit, le jour où il perd un doublon. C'est rare — six en un mois —
et c'est le prix de l'invariant.

**Le piège, écrit puis corrigé.** Ma première version retirait « le lien »
du mois perdant. Quand les deux copies sont dans le **même** mois (deux
tranches d'un gros mois, ce que novembre fera), ça emportait aussi le
gagnant : un doublon serait devenu une disparition. On reconstruit donc le
mois à partir des gagnants, jamais en filtrant par lien. Un test tient ce
cas.

Garde-fou habituel, le même que partout dans l'archive : un mois dont une
tranche est illisible n'est **ni lu ni réécrit**, et ses articles ne
participent pas à la comparaison. On ne retire jamais une copie en se fiant
à un mois qu'on ne sait pas lire.

## Les interrupteurs de source disent enfin la vérité — 13/10/2026

Le panneau Paramètres affichait soixante-trois interrupteurs, un par source,
et **aucun ne faisait quoi que ce soit** tant que le robot alimentait le
fil. Le chemin backend lit `feed.json` et ne consulte jamais
`settings.feeds[].enabled` : décocher « IGN » n'en retirait pas un article.

Pire, la page affirmait le contraire à deux endroits :

- la description de la section : « *une source éteinte n'est plus
  interrogée, et ses articles déjà reçus sortent de la liste* » ;
- le panneau Informations : une ligne `sources : A · B · C` construite
  depuis les cases cochées.

**Ni les faire marcher, ni les masquer.** Les masquer aurait eu un revers :
on ne pourrait plus préparer le réglage à froid, seulement pendant une
panne — c'est-à-dire au pire moment. La section reste donc, **repliée et
étiquetée** quand le robot répond, **dépliée et pleinement utile** en mode
de secours, où ces interrupteurs sont la vraie commande.

Un **juge unique**, `sourcesAgissent()`, décide pour les trois endroits qui
en dépendent — le repli, le titre, la ligne des Informations. Sans lui on
remplaçait un mensonge par trois. Il lit le mode **réellement en cours** et
pas l'intention : un backend configuré mais injoignable fait basculer la
page en mode direct, et ce jour-là les interrupteurs redeviennent vrais.

**La ligne des Informations n'est pas retirée, elle devient vraie.** Le fil
publie `sources_count`, donc elle annonce « sources : 63 interrogées par le
robot » — ce que je ne savais pas en rédigeant la fiche 3.7, qui proposait
seulement de la supprimer.

### Deux pièges de balisage, signalés parce qu'ils étaient invisibles

`greffeAides()` greffe le bouton « ? » de chaque réglage en cherchant une
`.setting-desc[hidden]` en **`:scope >`** du `.setting-group`, et l'injecte
dans `.setting-label`. Donc :

- enfermer le groupe entier dans le `<details>` faisait **disparaître
  l'aide**, sans un mot. Seul le *contenu* est replié ; l'étiquette et la
  description restent enfants directs ;
- écrire le nouveau titre avec `label.textContent` aurait **effacé le
  bouton `?`**. Le titre passe par un `<span>` dédié.

Un contrôle vérifie que le « ? » a survécu.

### Ce que les captures ont corrigé, et que les tests ne voyaient pas

Deux fois, comme pour l'onglet « Actu majeure » :

- le titre et le résumé **disaient la même chose**, et à 320 px les deux
  passaient à la ligne. Le résumé ne porte plus que le décompte ;
- la pastille du résumé utilisait `--card`/`--border` : la bordure
  **disparaissait** sur le fond du panneau, et le seul contrôle qui ouvre
  les soixante-trois interrupteurs ne se lisait pas comme un contrôle. Elle
  reprend les jetons des boutons de famille, `--bg-panel`/`--line`.

### Trois contrôles existants ont dû être corrigés, et un de justesse

Trois tests atteignaient `#sourceList` directement ; ils ouvrent maintenant
le repli. Le cas délicat est `test_replie_est_replie`, qui mesure la hauteur
de la liste pour prouver que les **familles** sont repliées : à travers un
`<details>` fermé cette hauteur vaut 0, et le contrôle serait passé **pour
la mauvaise raison**. Il ouvre donc explicitement le repli avant de mesurer,
après avoir vérifié qu'il partait bien fermé.

## Ce que j'ai raté, et les trois idées que la mesure a tuées — 13/10/2026

> **BLOC RETIRÉ le 16/10/2026.** Les trois idées tuées par la mesure
> gardent leur intérêt — c'est le dossier le plus utile du fichier sur
> ce qu'un signal rétrospectif ne peut pas faire. Le bloc lui-même
> n'existe plus.

Chaque ouverture posait Antoni en haut d'une liste de plus de trois mille
articles. Le chip « Reprendre où j'en étais » restaure une *position* ; il
ne dit pas ce qui s'est passé.

L'idée écrite était : **cinq lignes en tête, les sujets importants parus
depuis la dernière visite**. Mesuré sur le fil réel avant d'écrire une
ligne de code, elle ne tient pas. Trois fois.

**1. « Majeur » est un signal rétrospectif, pas une actualité.**

| âge de l'article | majeurs |
|---|---|
| 0–1 j | **0 %** |
| 1–2 j | **0 %** |
| 2–3 j | **0 %** |
| 7–14 j | 1,4 % |
| 14–30 j | 1,8 % |

Un article ne devient majeur que quand d'autres rédactions le reprennent,
ce qui prend des jours. Un bloc filtré là-dessus aurait été **vide presque
tous les jours**. Même chose pour « officiel » : 26 jours sur 30 à zéro.

**2. Les articles ne se regroupent pas en sujets.**

Espoir : transformer 121 articles en 5 sujets. Mesuré : **119 articles
donnent 117 groupes**, et le top 5 des groupes couvre 5 à 11 % de la
journée. La déduplication du robot a déjà absorbé la redondance ; ce qui
reste est vraiment une centaine d'histoires distinctes par jour.

**3. Un top 5 par score se répète, et son cinquième est tiré au sort.**

Essayé sur de vrais jours. Le 11/10, **quatre des cinq meilleures lignes
étaient la même fuite Cyberleek**. Et 10 à 23 articles étaient à égalité
avec le cinquième : le trait entre 5e et 6e place ne décidait rien.
Filtrer les doublons par recouvrement de titre échoue aussi — « *Cyberleek's
New GTA 6 Leak: Naked Lucia* » et « *GTA 6's Leaked Naked Lucia May Not Be
in The Game* » ne partagent que deux mots utiles.

### Ce qui est livré à la place

Un **bilan chiffré**, toujours vrai, puis **jusqu'à quatre lignes de ce que
les sources suivies ont publié** — officiels, spécialistes GTA,
RockstarMag. Pas de classement inventé : on ne juge pas les articles, on
nomme qui les a publiés. Mesuré : médiane 3 par jour, 2 jours à zéro sur
30, et c'est disponible **dès l'arrivée** de l'article, contrairement à
« majeur ».

Il **rétrécit** les jours creux au lieu de se remplir, et n'apparaît pas du
tout à la première visite ni quand rien n'est paru. Un bandeau qui montre
cinq lignes quoi qu'il arrive apprend vite à être ignoré.

### Le compte qui aurait menti

L'app démarre sur le fichier allégé : environ 300 articles, soit **deux
jours et demi** au rythme mesuré de 121 par jour. Une absence plus longue
déborde cette fenêtre, et un compte sec aurait affiché « 300 articles »
après une semaine, alors qu'il y en a eu mille. On ne sait pas combien il
en manque, donc on ne l'invente pas : le bloc dit « **au moins** 300 ». Un
contrôle tient les deux cas, à 36 h et à 10 jours.

### Deux détails qui comptent

- **`derniere-visite-v1` est lu AVANT d'être écrasé**, à l'init, à côté de
  `chargerReprise()` et pour la même raison. L'horodatage est réécrit dès
  que la page passe en arrière-plan ; une lecture plus tardive ne
  trouverait que l'heure de la visite en cours, et le bloc n'aurait plus
  rien à comparer.
- **Le bloc est hors de `#feed`**, parce que `renderFeed()` réécrit
  `innerHTML` en entier et sort tôt quand aucun article ne passe les
  filtres. Dedans, il disparaîtrait au premier filtre — alors qu'il parle
  de ce qui est *paru*, pas de ce qui est *affiché*. Il est masqué avec le
  fil sous Statistiques et Journal, dans `setTab`, qui portait déjà
  l'avertissement sur ce piège exact.

### Un contrôle qui passait pour la mauvaise raison

Le test d'ordre rendait `[1, 1, 1, 1]` : le fil réel ne contenant que des
spécialistes ce jour-là, « trié » était vrai par accident et n'importe quel
ordre serait passé. Il injecte maintenant un article officiel **daté de 30
heures**, plus vieux que les spécialistes présents : s'il remonte, c'est
son rang qui l'a placé, pas sa fraîcheur.

## Le mur du jour J — 13/10/2026

Le 17/09, **223 articles sont tombés dans un seul palier « Aujourd'hui »** ;
le 08/10, **290**. Les paliers `Aujourd'hui / Hier / Cette semaine / Plus
ancien` sont bien pensés pour une dizaine d'articles par jour. À 290 ils ne
séparent plus rien : on fait défiler, on charge trente de plus, on
recommence. Le 19 novembre sera pire, et c'est déjà arrivé sans lui.

### Deux pistes sur trois sont mortes à la mesure

| piste | verdict mesuré |
|---|---|
| replier les reprises par sujet | **91 % des articles n'ont qu'une rédaction.** Replier n'absorbe que 10,6 % : le pire jour passe de 290 à 247 |
| barre de pic « N articles, 6 sujets majeurs » | « majeur » est à **0 % pendant trois jours** — un jour de pic, elle annoncerait zéro |
| tranches horaires **fixes** | **23 en-têtes** sur une journée normale, et encore **177 articles** dans un palier le 19 novembre |

### Ce qui marche : un découpage adaptatif

On fusionne les minutes consécutives tant que le groupe tient sous la
cible. La granularité se resserre donc **toute seule** là où ça déborde. Le
pire jour réel, 290 articles :

```
00h25 – 10h54 :  30      ← la nuit en un seul bloc de dix heures
10h54 – 13h59 :  29
13h59 – 15h40 :  27
16h25 – 16h49 :  30      ← vingt-quatre minutes, là où ça déborde
16h49 – 17h30 :  30
20h26 – 23h59 :  27
```

**10 en-têtes, aucun groupe au-dessus de 30.** Un jour calme reste un seul
bloc nommé « Aujourd'hui » : l'app ne change de forme que les jours où elle
le doit.

Les deux réglages sont mesurés, pas devinés. **Cible 30** : 4 en-têtes
médians sur un jour chargé, 10 au pire ; à 20 on monte à 16 et la journée
se couvre de titres, à 40 un groupe fait déjà trois écrans de téléphone.
**Seuil 60** : 23 jours sur 34 basculent, ce qui correspond au fil depuis
septembre (médiane 94 articles/jour).

« Cette semaine » ne se découpe jamais — il couvre plusieurs jours, et une
tranche horaire y serait ambiguë sans la date.

### Deux pièges, et une mesure que j'ai dû refaire

- **On ne coupe jamais au milieu d'une minute.** Sans cette règle, deux
  articles de 16h49 tombaient de part et d'autre d'une frontière et deux
  en-têtes voisins affichaient la même borne — « … – 16h49 » suivi de
  « 16h49 – … », ce qui se lit comme un bogue. Une tranche déborde donc
  plutôt que de couper : mesuré à 42 dans le test, pour une cible de 30.
- **Le seuil se mesure sur la vraie taille du jour, pas sur les cartes
  rendues.** Le fil n'en affiche que trente au départ : sur les cartes
  rendues, aucun palier n'aurait dépassé soixante avant trois « charger
  plus ». Or la journée compte 290 articles dès le premier écran.
- **Une mesure refaite** : mon premier « plus gros groupe = 59 » venait des
  jours **non basculés** — un jour à 59 articles reste un bloc — et pas du
  découpage. Corrigée, elle montre que descendre sous l'heure n'apporte
  rien, ce que la première version laissait croire.

## Le ménage de l'audit : neuf points, et leurs garde-fous — 13/10/2026

L'audit complet du 09/10 avait laissé neuf constats réels mais sans urgence.
Les voici traités, chacun avec le contrôle qui l'empêche de revenir.

### 4.3 — `merge_feed.py` perdait quatre champs cumulatifs

Le script de reprise après conflit de push fait `merged = dict(ours)` et ne
traitait explicitement que trois clés. Le piège d'`attente_recap` — « c'est
un CUMUL, et le nôtre a été calculé à partir d'un feed.json que le distant a
entre-temps dépassé » — s'appliquait mot pour mot à quatre clés ajoutées
depuis. Elles n'ont pas la même forme, donc pas la même règle :

| clé | règle | pourquoi |
|---|---|---|
| `sources_incidents` | union par (source, début) | une liste : celui qui a vu une panne de plus ne doit pas la perdre |
| `sources_incidents_compte` | maximum entrée par entrée | même raison qu'`attente_recap` : additionner compterait double |
| `sources_entries_history` | la chaîne la plus longue | fenêtre glissante, elle se recoupe d'elle-même |
| `sources_silence` | le nôtre, mais `depuis` le plus ancien et `alertee` en OU | voir ci-dessous |

**`sources_silence` n'est pas cumulatif au même sens**, et c'est ce qui
rendait la règle non évidente : ce sont des états vivants, reconstruits à
chaque passage depuis les 63 sources réellement contactées. Notre côté est
donc le plus frais. Mais deux détails, précisément ceux qu'une fusion naïve
casse : reprendre notre `depuis` remettrait le chronomètre à zéro et une
panne de six heures repartirait à zéro ; perdre `alertee` renverrait
l'alerte Discord à chaque passage.

### 4.4 — Le cache de décodage était perdu après un conflit

`git reset --hard origin/main` efface tout ce que le passage a écrit.
`merge_feed.py` réécrit le fil et les archives — mais pas
`decode-cache.json`, ajouté au `git add` plus tard. Le `git add` portait
donc sur la version d'`origin/main` : **un non-opérant**, et tous les liens
décodés pendant le passage étaient perdus. Sans gravité pour le fil publié,
mais c'est du réseau payé deux fois, sur le composant précisément tombé le
3 octobre. Le cache est maintenant mis à l'abri avant le reset et remis
après.

Deux asymétries du même chemin, corrigées aussi : la fusion archivait
**sans** le `exclure=` que `main()` applique — un conflit de push
réintroduisait dans l'archive les pages Rockstar hors langue et les
cotations crypto que le passage venait d'écarter — et n'allégeait pas
`source_link`, c'est-à-dire la moitié du poids de l'archive.

### 4.7 — Le README décrivait une protection à moitié existante

Il affirme que le test « compare `total_articles` **et `hot_count`** au
fichier complet ». Le test ne couvrait que `total_articles`. Corrigé en
ajoutant le contrôle manquant, pas en affaiblissant la phrase.

### 4.8 — La dérive documentaire

| écrit | réel |
|---|---|
| docstring : « les mêmes **35** que dans le tracker HTML » | **63** sources (35 était le nombre de *mots-clés*) |
| docstring : « contacter **34** flux » | **63** |
| `dependabot.yml` : « les **130** vérifications » | **1 775** |

Les vingt premières lignes du fichier principal sont celles qu'on lit en
premier, et elles mentaient depuis des mois. **Les nombres sont retirés
plutôt que corrigés** : ils vivent dans le code (`len(FEEDS)`) et dans
`feed.json` (`sources_count`), et un compte recopié dérive tout seul. Un
test interdit désormais qu'un compte de sources revienne dans la docstring.

Au passage, deux fois le même piège en écrivant ces correctifs : ma note
historique citait « 35 » et « 130 », et déclenchait mes propres contrôles.
L'histoire appartient à ce README, pas aux fichiers.

### 4.9 — 26 vignettes ne s'affichaient jamais

L'app est servie en HTTPS ; une image en `http://` est du **contenu mixte**,
que le navigateur bloque sans rien dire. 26 articles, presque tous sur deux
domaines. `onerror` masquait proprement, donc ça dégradait bien — mais pour
une raison purement mécanique.

**On ne perd rien à essayer**, et c'est ce qui rend le correctif évident :
l'image est déjà bloquée. Si l'hôte ne répond pas en https elle reste
masquée, exactement comme avant ; s'il répond, la carte gagne sa vignette.
Le pire cas est le statu quo. Rejoué sur l'historique à chaque passage, au
même endroit que `normalize_stored_dates` et pour la même raison.

### 4.10 — `.gitignore` ne couvrait pas `.env`

Deux lignes seulement. Rien n'a jamais fuité — vérifié sur tout
l'historique — mais c'était la protection la moins chère du dépôt, dans un
dépôt **public**.

### 4.11 — Les Actions étaient épinglées au tag majeur

`requirements.txt` fige tout le graphe au numéro exact, avec trente lignes
expliquant pourquoi (l'incident `selectolax` du 03/10). Les workflows, eux,
utilisaient `actions/checkout@v7` — un tag **mobile**. Dependabot signale
une nouvelle *version*, jamais un *retag* de `v7`. Tout est désormais
épinglé au SHA de commit, avec le commentaire `# v7` pour que Dependabot
continue de les suivre. Un test refuse toute référence qui ne soit pas
quarante caractères hexadécimaux.

### 4.12 — Le garde-fou de publication ne protégeait que les articles

`valide_avant_ecriture` ne regardait que `items`. Le choix de portée était
défendable, mais il laissait passer en silence un bug qui viderait la
mémoire des incidents ou ferait reculer un compteur — des champs que
personne ne regarde au quotidien, et dont le passage suivant repart.

Deux règles seulement, volontairement grossières : un champ cumulatif
présent avant ne peut pas **disparaître**, et le journal des incidents ne
peut pas tomber de moitié d'un coup. On ne vérifie pas que les valeurs sont
justes — c'est le travail des tests — mais qu'elles ne s'évaporent pas.

### 4.6 — Non fait, et pourquoi

55 assertions portent sur du texte source plutôt que sur du comportement.
Le constat est juste. Mais convertir 38 tests est un gros remaniement à
faible gain : la suite navigateur couvre déjà ces comportements, et
réécrire des tests verts est le meilleur moyen d'en casser un sans s'en
apercevoir. Laissé ouvert, délibérément.

## Les quatre derniers points de l'interface — 13/10/2026

### 3.8 — Les badges deviennent des filtres, mais la regex d'abord

Trois signaux étaient **déjà visibles** sur la carte et on ne pouvait rien
en faire : c'est le profil exact qui a fait marcher l'onglet « Actu
majeure ». Mesuré sur 3 511 articles — spécialiste 191 (5,4 %), vidéo 148
(4,2 %), fuite 221 (6,3 %).

**La regex VIDÉO était fausse à un quart.** Elle contenait `\bvideo\b` nu,
qui attrapait :

```
GTA 6 On Track To Overthrow The Best-Selling Video Game Of All-Time
Will GTA 6 make its way to Switch 2? — Video Games Chronicle
Bad Bunny et Lana Del Rey, animateurs de radio du jeu vidéo GTA VI
Jeux vidéo : le mode multijoueur de GTA 6 attendu en 2027
```

199 articles marqués VIDÉO, dont **51 faux positifs**. Après resserrage
(`\bvideo\b(?!\s*games?\b)` et `vidéo` non précédé de « jeu(x) ») : **148**,
et les 51 écartés **vérifiés un par un** — aucune vraie vidéo perdue.

**Pas de nouvel onglet** : la rangée en compte déjà cinq et déborde à
320 px. Le geste est posé là où l'information est — on clique le badge
qu'on voit. Une barre nomme le filtre actif, sans quoi un fil filtré
ressemblerait à un fil vide.

### Le badge devenu un pavé, et la cinquième dérogation aux 44 px

Vu par Antoni sur son téléphone, en thème sombre, l'heure suivant la mise
en ligne : le badge LEAK rendu comme **un pavé rouge de 44 px de haut**,
contre 17 pour un badge ordinaire, poussant toute la rangée de source de
17 à 44.

La cause : `button{}` impose `min-height:44px` à **tout** bouton — c'est la
règle des cibles tactiles du site, posée en défaut plutôt qu'énumérée. Mon
reset ne neutralisait que la bordure, le curseur et l'interligne. La police
et le remplissage, eux, étaient déjà bons.

**Pourquoi aucun test ne l'a vu** : le contrôle tactile vérifie qu'un
bouton fait **au moins** 44 px. Le badge en faisait exactement 44, donc il
passait. Un bouton trop **gros** était invisible pour lui — la règle était
à sens unique. Un contrôle regarde maintenant l'autre sens.

**Et la règle des 44 px n'est pas satisfaisable à cet endroit.** Mesuré sur
une carte réelle à 390 px : le badge fait 18 px, il y a **zéro** pixel
au-dessus de lui (il ouvre le corps de la carte) et **six** en dessous
avant le titre. Une zone de 44 px mordrait donc de 13 px sur le titre —
l'action principale de la carte — et lui volerait des appuis.

C'est la **cinquième dérogation**, et la seule qui n'atteint pas la cible :
le pseudo-élément porte la zone à ~24 px, tout ce que la place permet. Elle
est écrite dans le CSS avec sa mesure, parce qu'une entorse tue plus
sûrement en silence qu'en étant nommée. Deux contrôles la tiennent : le
badge garde la taille d'une étiquette, et il ne vole aucun appui au titre.

**Un seul juge par badge**, comme `estMajeur`. Et le juge « spécialiste »
dit exactement ce que la carte montre — `specialist && !official` — sinon
le filtre ramènerait des cartes dépourvues du badge qu'on vient de cliquer.

### 3.4 — Les officiels en chronologie

L'onglet Rockstar filtrait déjà sur `official` et rendait la **même liste
de cartes**. Ils sont 77 depuis le début : ça ne se lit pas comme un fil,
ça se lit comme une histoire. Colonne datée, séparée par année (2022 →
2026), **sans pagination** — une histoire se lit d'un bout à l'autre.

**Les vignettes, oubliées puis remises le 13/10.** La première version
n'affichait que la date, le titre et la source. J'avais pourtant mesuré que
**69 des 77** officiels portent une image, puis construit une forme qui les
jetait toutes — sans le signaler. Antoni l'a vu dans l'heure : « pourquoi
il y a plus les images des articles ». Une chronologie d'annonces Rockstar
sans les images, c'est précisément ce qu'elle est censée mettre en valeur.

Vignette carrée de 72 px, pas pleine largeur : à 200 px par entrée on
retrouvait la liste de cartes qu'on venait de remplacer. Un contrôle exige
maintenant que chaque officiel qui a une image la montre.

**Et les images n'étaient que la perte VISIBLE.** En cherchant pourquoi je
ne l'avais pas vue, j'ai comparé ligne à ligne ce que porte une carte et ce
que portait la chronologie. Elle laissait aussi tomber les quatre boutons
d'action, les badges, la ligne « + N sources », l'heure exacte, le balayage
et le repère « lu jusqu'ici ». Signalé à Antoni avant qu'il ne les trouve
un par un ; il a demandé de remettre **les boutons et les badges**.

Trois mesures ont décidé du détail :

| badge | sur les 77 officiels | rendu ? |
|---|---|---|
| OFFICIEL ROCKSTAR | **77** (100 %) | non — un badge sur toutes les lignes n'informe pas |
| LEAK | **0** | non — un badge qui n'apparaît jamais est du code mort |
| 🔥 ACTU MAJEURE | 4 | oui |
| VIDÉO | 10 | oui |

**Un bouton qui n'aurait rien fait.** `openPreview` lit `itemsById`, que
seule `renderFeed` remplissait — et la chronologie sort AVANT. Le bouton
👁️ aurait été muet, en silence. La chronologie inscrit donc chaque entrée
dans `itemsById`, et un contrôle l'exige.

**Les boutons sont compacts, et c'est la deuxième version.** La première
reprenait `.card-actions` tel quel : quatre boutons pleine largeur par
entrée, et la chronologie redevenait une liste de cartes avec un trait à
gauche — exactement ce qu'elle existe pour ne pas être. Mesuré : une entrée
fait **121 px**, et un contrôle refuse qu'elle dépasse 200.

**Ce que la chronologie a révélé, et que personne n'avait vu** : 28 des 77
« officiels » (36 %) sont des pages `store.rockstargames.com` — porte-clés,
t-shirts — et 5 des pages de support. Les cinq premières entrées de
l'histoire officielle sont des articles de boutique. Les écarter serait une
**décision de contenu**, et une page boutique a déjà été gardée
délibérément le 09/10 ; c'est signalé, pas tranché.

### 3.5 — La recherche se souvient

Quatre puces sous le champ. Mémorisées **après le débounce**, pas à chaque
frappe — sinon « d », « da », « dat » auraient rempli la rangée. Moins de
trois caractères n'est pas une recherche, c'est une frappe en cours. La
casse ne crée pas de doublon : « lucia » et « LUCIA » ne gâchent pas deux
des quatre places. Quatre et pas dix : au-delà, la rangée passe à la ligne
et devient une deuxième barre d'outils.

### 3.3 — Close sans travaux, parce que la fiche était fausse

Elle annonçait « jusqu'à six badges » et « rien ne hiérarchise — le badge
de langue a le même poids visuel que le badge officiel ». Mesuré :

| badges affichés | cartes |
|---|---|
| **0** | **52,3 %** |
| 1 | 39,6 % |
| 2 | 5,0 % |
| 3 | 2,9 % |
| 4 | 0,2 % |

Maximum observé : **quatre**, jamais six. Et le badge de langue n'apparaît
que pour le français, avec `background:transparent` et `--text-dim` — il
est **déjà** en gris muet. Toucher à la hiérarchie visuelle pour 3,1 % des
cartes serait du risque sans bénéfice.

## La répétition générale du 19 novembre — 13/10/2026

Tout ce qui a été construit en octobre est dimensionné pour le jour de la
sortie, mais rien n'avait jamais été éprouvé **ensemble** à cette échelle.
Une journée de sortie a donc été fabriquée à partir des **vrais titres** du
corpus (8 258 titres de l'archive et du fil), puis passée dans le robot
entier, plusieurs fois, à trois volumes.

### Le robot tient

| volume d'un jour | gardés | dédupliqués | 1er passage | 2e passage |
|---|---|---|---|---|
| 300 | 294 | 2,0 % | 2,5 s | 0,1 s |
| 900 | 849 | 5,7 % | **26,4 s** | 0,8 s |
| 1 800 | 1 500 | 16,7 % | **91,5 s** | 1,2 s |

La durée est **quadratique** — six fois le volume, trente-sept fois le
temps — ce qui est attendu d'une comparaison de similarité par paires. Pour
un cron horaire, 91 s reste confortable, et c'est dit plutôt que découvert
le 19 au matin.

Le taux de déduplication **monte avec le volume**, et c'est le
comportement voulu : plus il arrive d'articles dans la fenêtre, plus il y a
de reprises à fusionner.

### L'app tient aussi

**1 800 cartes rendues en 265 ms**, 61 en-têtes, aucune erreur JavaScript.
Le découpage adaptatif du jour J donne bien un en-tête pour une trentaine
d'articles, à l'échelle où il a été conçu.

### Une fausse alerte, corrigée en la mesurant

Le second passage rendait 591 articles au lieu de 579 : douze de moins sans
la moindre nouvelle entrée. J'ai d'abord annoncé une perte. **C'en est
pas une** : c'est la déduplication rétroactive qui rattrape des reprises
arrivées ensemble au premier passage, et l'archive garde les 591. Vérifié
sur sept passages d'affilée : 579 puis stable. Ça converge.

### LE VRAI RISQUE, et aucune fiche ne l'avait vu

`MAX_HISTORY_DAYS` vaut trente jours et `MAX_HISTORY_SIZE` quatre mille
articles. Le fil annonce une
rétention de **trente jours** — mais le plafond est un **nombre
d'articles**, pas un nombre de jours :

| rythme | ce que 4 000 articles couvrent |
|---|---|
| 125/jour (octobre) | **32 jours** — la fenêtre de 30 jours est ce qui lie |
| 900/jour | **4,4 jours** |
| 1 800/jour | **2,2 jours** |

La semaine de la sortie, la fenêtre de trente jours devient une fiction :
l'app par défaut ne montrerait plus que l'avant-veille. **Rien n'est
perdu** — l'archive garde tout et se charge mois par mois — mais le fil
principal, les statistiques calculées dessus et le bloc « Ce que j'ai
raté » travailleraient sur deux jours sans le dire.

(Le bloc d'entrée, lui, le dit déjà : il annonce « au moins N » dès que
l'historique chargé ne couvre pas l'absence.)

**Décision prise le 13/10/2026 : le plafond passe à douze mille.** Il
couvre 13 jours à 900 articles/jour et 6,6 à 1 800 — une vraie semaine sous
les yeux le jour où il y a le plus à lire.

Ce que ça coûte, et ce que ça ne coûte pas. À 732 octets par article,
12 000 font ~8,4 Mo bruts contre ~2,9, et la croissance du dépôt passe
d'environ **1,1 à ~3 Mo par jour** (mesure du 13/10 par deux méthodes
concordantes : ratio de compression global, et 34,3 Mo ÷ 896 commits × 27
commits/jour). En revanche **la déduplication ne paie rien** : ses deux
passes sont bornées indépendamment de l'historique (`FENETRE_MAX`,
`FUSION_RETRO_MAX`), et la répétition le confirme — la durée d'un passage
suit le nombre d'articles REÇUS, pas la profondeur gardée. L'ouverture de
l'app ne paie rien non plus : elle lit `feed-recent.json`, dont la taille
est fixée par `RECENT_FEED_SIZE`.

**La durée quadratique, elle, reste telle quelle.** Même à 3 600 articles
dans une heure on serait autour de six minutes, très en dessous de ce
qu'un job GitHub Actions accepte. Optimiser le cœur de la déduplication
sans en avoir besoin, à cinq semaines de la sortie, serait du risque
gratuit — la mesure est écrite, on saura où regarder.

## La répétition des notifications — 13/10/2026

Le robot et l'app avaient été éprouvés au volume du jour J ; les
notifications, non. Or c'est le seul composant qui réveille vraiment
quelqu'un.

### Les plafonds tiennent

| rafale | notifications Discord |
|---|---|
| 1 officiel | 1 |
| 5 officiels | 5 |
| 16 officiels | **11** (10 détaillées + 1 groupée) |
| 150 officiels | **11** |
| 900 articles ordinaires | **1** |

La charge utile du push reste à ~230 octets quel que soit le volume, très
en dessous des 4 Ko que les pousseurs acceptent.

### Le défaut que la répétition a trouvé

Le message groupé annonçait « **+ 140 autre(s) annonce(s) officielle(s)** »
et n'en listait que **29** — la vingt-neuvième coupée en plein milieu d'un
mot. L'ancienne écriture joignait tous les titres puis coupait à 3 800
caractères : le compte du titre était juste, le corps mentait, et rien ne
le disait.

Les lignes s'empilent maintenant une par une tant que le budget tient, et
ce qui ne rentre pas est **nommé** : « … et 111 autre(s), toutes dans
l'app. » Un message qui s'arrête proprement en disant combien il cache vaut
mieux qu'un message coupé net.

### Un test qui aurait menti

Ma première version du contrôle écrivait « 113 » en dur — un chiffre relevé
sur un autre jeu de titres. Il serait tombé le jour où Rockstar intitule
ses annonces autrement, sans qu'aucun défaut n'existe. Le nombre est
désormais **lu dans le message**, et c'est l'arithmétique qui est vérifiée :
listées + annoncées non listées = le compte du titre.

## Sept badges de plus, et ce que la mesure a écarté — 13/10/2026

Trois badges de contenu existaient (spécialiste, vidéo, fuite) et le filtre
venait d'être branché dessus. La question posée était : lesquels ajouter.
Elle a été traitée en sondant le corpus — 8 378 titres, dont 7 215 sur la
fenêtre de trente jours — avant d'écrire une ligne.

### Les sept retenus

| badge | sur 30 j | part du fil | jours à zéro sur 31 |
|---|---|---|---|
| PC | 471 | 6,5 % | 2 |
| LUCIA / JASON | 319 | 4,4 % | 5 |
| PRÉCOMMANDE | 242 | 3,4 % | 6 |
| PRIX | 233 | 3,2 % | 7 |
| TAKE-TWO | 209 | 2,9 % | 8 |
| RUMEUR | 179 | 2,5 % | 9 |
| DATE DE SORTIE | 129 | 1,8 % | 4 |

Aucun n'est en dessous du plus rare des trois existants, et aucun ne passe
plus d'un jour sur trois à zéro : un badge absent la moitié du mois est un
filtre qui rend un fil vide.

### Les quatre écartés, et pourquoi

- **CARTE** : 643 articles avec une expression large, 56 une fois
  resserrée. « Vice City » attrape les maillots des Miami Heat ;
- **DÉMENTI** : 18 articles, et vingt-neuf jours à zéro sur trente et un ;
- **BANDE-ANNONCE** : 35 articles, tous déjà pris par vidéo ;
- **RETARD** : en français, « report » et « reporté » sont ambigus — un
  média qui *rapporte* une information n'annonce aucun retard.

Deux expressions ont aussi été resserrées avant d'être retenues : celle du
prix a perdu les montants nus, qui lui faisaient prendre « piracy could
cost $1 billion », et celle de la date a perdu « lancement », qui lui
faisait prendre une soirée de lancement à Genève.

### La densité, mesurée et non supposée

J'avais annoncé qu'à quatre badges on retomberait dans le problème de
l'encombrement des cartes. C'était faux, et la mesure le dit : sur
3 589 articles, les cartes sans aucun badge passent de 52,5 % à 42,2 %,
celles qui en portent trois ou plus de 3,0 % à 5,1 %, et le maximum observé
est de six — sur exactement deux cartes. Le coût réel est de 1,3 point.

### Une seule boucle, et neuf couleurs

Les neuf badges se rendent par une boucle unique sur `ORDRE_BADGES`,
partagée mot pour mot par la carte et par la chronologie. Neuf lignes
recopiées garantissaient qu'un ajout en oublierait une — c'est exactement
ce qui était arrivé à la vidéo, dont l'expression avait divergé entre la
carte et le filtre. `JUGES_BADGE` décide, `NOMS_BADGE` nomme, et un
contrôle exige que les deux tables aient les mêmes clés.

L'ordre n'est pas alphabétique : les alertes d'abord (fuite, vidéo, date),
les sujets ensuite. Un lecteur qui parcourt le fil voit le signal urgent en
tête de rangée.

Chaque badge a sa couleur, et **les neuf contrastes ont été calculés avant
d'écrire le CSS** : de 4,70:1 pour le plus serré à 7,90:1, tous au-dessus
du seuil AA. Un contrôle refuse tout badge rendu sans sa classe de couleur.

### « Le texte sur les badges est mal centré en hauteur »

Antoni, en regardant la page. Il avait raison, et deux fois plutôt qu'une.

**Les hauteurs ne se suivaient pas.** Mesuré sur une carte réelle :
« SPÉCIALISTE GTA 6 » faisait 16 px, « FR » 17 et les badges de couleur
18 — trois remplissages et deux bordures différents pour des étiquettes
posées côte à côte.

**Et le texte était haut d'un pixel.** Une boîte se centre sur
ascendante + descendante de la police ; des capitales n'occupent jamais la
descendante. Mesuré au gabarit de capitale : 4,50 px au-dessus, 5,50 en
dessous, sur les neuf badges. L'étiquette « FR » tombait juste, elle, parce
qu'elle héritait d'un interligne plus serré — autrement dit le défaut
venait du `line-height` posé sur la forme bouton, pas de la couleur.

Les badges partagent maintenant **une seule géométrie** : interligne
explicite plutôt qu'hérité, bordure transparente pour que les pleins et les
bordurés fassent la même hauteur, et un remplissage asymétrique qui rend au
bas du badge le pixel que la descendante inoccupée lui prenait. Les douze
badges font 18 px et affichent 5,00 px de part et d'autre des capitales.

**Deux contrôles le verrouillent**, et ils mesurent le gabarit de capitale
et non l'encre du libellé : « VIDÉO » monte plus haut que « LEAK » à cause
de son accent, et l'œil ne juge pas là-dessus. Les métriques sont lues au
canvas avec la police réellement résolue, donc aucune valeur de police
n'est codée dans le test.

Le contrôle qui existait ne pouvait pas voir ce défaut : il comparait la
hauteur d'un badge-bouton à celle d'un badge-étiquette avec deux pixels de
tolérance. Un pixel d'écart passait, et le centrage interne ne l'intéressait
pas.

### Un test qui accusait le code d'un défaut lui appartenant

Quatre contrôles de la chronologie sont tombés d'un coup : cinquante
officiels rendus sur soixante-dix-sept, les vignettes en proportion, une
seule année au lieu de deux. Le code de la chronologie n'avait pas changé.
La cause était dans le contrôle d'avant, qui abaisse le plafond
d'affichage pour rendre un fil fabriqué d'un seul coup et ne le remettait
pas. Le plafond est désormais remis explicitement, avec la raison écrite
à côté.

## Les deux derniers points de l'audit — 14/10/2026

### 4.1 — Le filtre officiel divergeait sur LE mot qui compte

Le robot donne à la chaîne YouTube de Rockstar un mot-clé de plus :

```python
"official_keywords_extra": ["trailer"],
```

Une vidéo intitulée simplement *Trailer 3* ne contient aucun des six
mots-clés GTA 6 et serait rejetée — précisément le jour qui compte. **Le
mode de secours de l'app n'avait pas d'équivalent** : six mots-clés en dur,
aucune extension possible. Il perdait donc cette vidéo le jour où le
backend est injoignable, c'est-à-dire le seul jour où ce mode sert à
quelque chose.

La source est vivante : elle répond, elle est seulement **tarie depuis
46 jours**, ce qui est normal pour une chaîne qui publie rarement.

L'app a maintenant le même mécanisme que le robot : la source déclare un
**supplément**, jamais une liste complète — recopier les six dans une
entrée les ferait diverger au premier ajustement, ce qui est exactement le
défaut réparé. Et `check_sources_sync.py` compare désormais ce champ
source par source, comme il le faisait déjà pour les domaines officiels :
la divergence ne peut plus revenir en silence, y compris pour une source
ajoutée en novembre. Vérifié capable d'échouer avant d'être retenu.

**Le coût, mesuré plutôt que supposé** : la chaîne a cinq articles
conservés dans tout le dépôt, tous déjà retenus par les six mots-clés de
base. Le supplément n'en fait entrer aucun de plus aujourd'hui — il
n'existe que pour celui qui n'est pas encore publié.

**Un piège évité de justesse.** `check_sources_sync.py` retrouve la liste
de référence en cherchant la première occurrence de `const
officialKeywords =` dans le HTML, et attend un tableau juste derrière.
Mon premier jet nommait pareil la variable locale de la fonction de
filtre, déclarée plus haut dans le fichier : le garde-fou censé empêcher
la divergence aurait lu un appel de fonction au lieu de la liste, et
serait tombé en premier. La variable locale porte un autre nom, et un
contrôle vérifie que la première déclaration lue est bien la liste.

### 4.2 — La liste des articles lus n'avait pas de plafond

`seenMap` était plafonné à 2 000 entrées, la copie locale du fil aussi,
dans les deux cas en citant la limite de 5 Mo. **`readSet` y avait
échappé** : la seule structure qui grandissait sans borne, et la seule
dont le contenu ne se reconstitue pas — un article lu l'est pour toujours,
aucun serveur ne le redira.

Trois décisions, et c'est leur combinaison qui rend le plafond sûr :

1. **Il ne s'applique qu'à la copie écrite sur l'appareil.** En mémoire, et
   donc dans le fichier de sauvegarde, la liste reste entière : un fichier
   n'a pas la limite de 5 Mo, et une sauvegarde amputée ne serait plus un
   filet.
2. **On ne jette que ce qu'aucun écran ne peut plus afficher** — un lien
   absent à la fois du fil et de l'archive ne peut pas réapparaître « non
   lu », puisqu'il ne peut pas réapparaître du tout. Sans l'historique
   complet ET l'archive entière en mémoire, « plus affichable » n'est pas
   calculable : on ne jette alors rien, quitte à dépasser.
3. **Ce n'est pas une limite dure.** Si l'appareil a plus de liens lus
   encore affichables que le plafond, ils sont tous conservés et le plafond
   est dépassé sciemment. Faire revenir un article en « non lu » sous les
   yeux du lecteur serait pire que d'écrire un peu plus.

**Le chiffre venait d'une mesure, et elle était deux fois trop
pessimiste.** Sur les 4 795 liens du dépôt on avait compté « environ
300 octets par lien » — un comptage en UTF-16 qui ne correspond pas à ce
que pèse la chaîne réellement stockée. Remesuré le **20/10/2026 sur la
sauvegarde réelle d'Antoni** (7 548 liens) : **104 octets en moyenne,
101 en médiane, 149 au neuvième décile**.

**Le plafond est donc passé de 8 000 à 20 000**, à sa demande : il en
était à 94 % après un mois d'usage. Budget remesuré poste par poste —
liens lus 2,04 Mo (2,90 au pire cas), fil en cache 0,25 Mo, dates de
première vue 0,65 Mo, soit **2,94 Mo** et 3,80 au pire sur les 5 Mo
accordés. Et c'est le plafond du FIL, à 300 articles, qui tient ce
budget : sans lui, l'historique complet pèserait à lui seul plus que
tout le reste.

**Et le message qui conseillait de tout détruire.** Quand le quota
débordait, l'app disait « vide les données du site pour repartir sur une
base saine » — autrement dit, efface la seule chose qui ne se reconstitue
pas. Il renvoie maintenant vers l'export de sauvegarde, qui contient
précisément les articles lus.

## La deuxième répétition générale — 14/10/2026

La première avait éprouvé le robot et l'app ensemble, puis les
notifications. Depuis, presque tout ce qui touche au volume a changé : le
plafond d'historique est passé à douze mille, celui des notifications
officielles à dix, neuf badges se calculent sur chaque article, le fil se
découpe en tranches adaptatives, les officiels se lisent en chronologie, et
les articles lus ont un plafond. **Rien de tout ça n'avait été rejoué à
l'échelle du jour J.**

### Le robot tient, et le coût ne vient pas d'où je croyais

Journée fabriquée à partir des vrais titres du corpus, passée dans le robot
entier, deux passages d'affilée :

| volume/jour | gardés | 1er passage | 2e passage | fil | archive |
|---|---|---|---|---|---|
| 300 | 3 673 | 9,4 s | 8,8 s | 1,49 Mo | 1,48 Mo |
| 900 | 3 669 | 12,2 s | 12,1 s | 1,63 Mo | 1,68 Mo |
| 1 800 | 3 328 | 17,9 s | 23,7 s | 1,67 Mo | 1,93 Mo |
| 3 600 | 2 406 | 28,3 s | 53,3 s | 1,59 Mo | 2,25 Mo |

**Le nombre d'articles gardés BAISSE quand le volume monte**, et ce n'est
pas une perte : c'est la fusion rétroactive qui absorbe les reprises —
1 570 sujets majeurs à 3 600/jour contre 27 à 300. Les articles deviennent
des `extraSources`, l'archive garde tout. Un jour de pic **comprime** le
fil au lieu de le gonfler.

**Ce qui coûte, c'est le nombre de titres PROCHES dans la fenêtre de
comparaison** — ni le volume reçu, ni la profondeur gardée. Mesuré à
volume constant (1 800 articles reçus) :

| articles reçus | historique en place | composition des titres | durée |
|---|---|---|---|
| 1 800 | 3 600 | titres réels, distincts | **17,9 s** |
| 1 800 | 3 600 | chaque titre a des quasi-jumeaux | 131 s |
| 1 800 | 7 000 | chaque titre a des quasi-jumeaux | 275 s |
| 1 800 | 11 000 | chaque titre a des quasi-jumeaux | **194 s** |
| 3 600 | 7 000 | chaque titre a des quasi-jumeaux | **749 s** |

La colonne de droite n'est pas monotone en profondeur, et c'est ce qui
tranche : à volume reçu constant, le cas à 194 s est le plus profond et pas
le plus lent. **La profondeur gardée n'explique rien.**

Le volume reçu, lui, explique beaucoup : doubler les articles reçus à
historique constant fait passer de 275 à **749 s**, soit 12 min 29 — 2,7
fois le temps pour deux fois le volume. C'est le seul cas éprouvé qui
dépasse cinq minutes, et il reste très en dessous de ce qu'un cron horaire
tolère. Il cumule d'ailleurs deux invraisemblances : 3 600 articles en un
jour ET des sujets presque tous distincts, alors que le corpus entier n'en
compte que 4 816 en trois ans.

### Une mesure à moi, fausse, et ce qu'elle apprend

Pour atteindre le plafond de douze mille il faut des titres distincts, et le
corpus n'en compte que 4 816. J'ai donc fabriqué un socle de onze mille en
suffixant les vrais titres — « … — dépêche 7 041 ». **Ce socle est
pathologique** : chaque article y a deux quasi-jumeaux, ce qui donne à la
déduplication dix fois plus de candidats qu'un fil réel. Les 131 à 275 s
ci-dessus en viennent. C'est une borne haute utile, pas une prévision.

### Le plafond de douze mille n'a jamais été atteint

Socle de onze mille, journée de 1 800 : **11 390 articles gardés, 24,8
jours couverts, 4,70 Mo**. C'est la fenêtre de trente jours qui lie, pas le
plafond — exactement la situation d'avant la sortie, et l'inverse du défaut
trouvé à la première répétition.

### L'app

| fil | dont le jour même | première peinture | « tout charger » | en-têtes |
|---|---|---|---|---|
| 3 589 | 135 | **21 ms** | 863 ms | 8 |
| 6 000 | 1 800 | **91 ms** | 2 559 ms | 62 |
| 12 000 | 3 600 | **173 ms** | 3 968 ms | 122 |

L'ouverture reste rapide parce que l'app lit `feed-recent.json`, dont la
taille ne bouge pas. **Les neuf juges de badge ne coûtent rien : 27 ms pour
douze mille articles**, 4 646 badges posés. Le découpage adaptatif tient son
contrat, un en-tête pour une trentaine d'articles du jour.

**Le coût est sur « Tout charger »** : quatre secondes d'interface figée, et
surtout **9,3 Mo à télécharger** au plafond, contre 2,8 aujourd'hui. Sur un
téléphone en données mobiles le jour de la sortie, c'est le chiffre à
connaître.

### Le stockage local, pire cas honnête

Fil de douze mille, **tout lu**, « déjà vus » à son plafond :
**3,26 Mo sur les ~5 Mo** du navigateur. Ça passe, avec 1,7 Mo de marge.

Mais il faut dire comment : **le plafond des lus ne sert à rien dans ce
cas**, parce que les douze mille liens sont encore affichables et qu'on ne
jette jamais un lien affichable. C'est le plafond du FIL qui protège le
stockage, pas celui des lus. Dès que la moitié du fil sort de la fenêtre,
le plafond agit — chiffres de l'époque, quand il valait 8 000 : 1,70 Mo
écrits.

### Les notifications, et le défaut de la première répétition

Les plafonds tiennent à toutes les rafales : **douze messages au maximum**
— dix alertes officielles détaillées, une groupée, un récapitulatif — que
la rafale fasse 16 officiels ou 150, avec ou sans 3 600 articles ordinaires
derrière. Neuf cents articles ordinaires seuls : **un** message.

Et le message groupé ne ment plus : il annonce 140, en liste 37, dit « et
103 autres ». **37 + 103 = 140.** Corps de 3 679 caractères sous le budget
de 3 800, dernière ligne entière.

### Deux choses à savoir, aucune n'est un défaut

**La chronologie bascule en liste de cartes au-delà de 400 officiels, sans
rien dire.** Mesuré : 400 entrées en chronologie, 401 en cartes. C'est le
seuil voulu, et 77 officiels se sont accumulés en trois ans d'archive, donc
la marge est large. Le changement de forme reste silencieux.

**« Ce que j'ai raté » tient le volume** : 4 ms sur 3 600 articles, et il
annonce « 3 600 articles · 77 officiels · 230 sur une fuite ». Je l'avais
d'abord noté comme absent — c'était mon sondage qui cherchait le mauvais
identifiant d'élément, pas le bloc qui manquait.

## Deux durcissements avant la sortie — 14/10/2026

Les deux viennent de la deuxième répétition, et ce sont les seuls travaux
retenus : à partir d'ici le code est gelé, correctifs seulement.

### Le garde-temps du robot passe de 20 à 45 minutes

Le workflow coupait le passage à vingt minutes, avec un commentaire
annonçant « ~1 min 35 » — la durée mesurée en septembre, en régime normal.
La répétition a chronométré **12 min 29** au pire cas du jour J. Avec
l'installation des dépendances et la poussée par-dessus, il ne restait que
quelques minutes de marge.

Ce que coûte un passage coupé mérite d'être dit : **tout**. Pas de fichier
écrit, pas de notification, et l'horloge externe rappellera dans l'heure
sur un état inchangé. Le garde-temps existe contre un site qui ne répond
jamais, pas contre un jour chargé. Quarante-cinq minutes laissent passer le
pire cas mesuré avec trois fois la marge, et arrêtent quand même un passage
parti en vrille.

### « Tout charger » annonce son poids

Le bouton télécharge le fichier complet : **2,8 Mo aujourd'hui, 9,3 Mo** si
le fil atteint son plafond. En données mobiles le jour de la sortie, ça se
paie sans que rien ne l'ait dit.

**Le chiffre vient du fichier, jamais d'une constante** — une valeur écrite
en dur deviendrait fausse au premier jour chargé, et un chiffre faux est
pire que pas de chiffre. Il est lu dans l'en-tête `Content-Length` d'une
requête HEAD, donc la taille réellement transférée, compression du serveur
comprise : ce que l'abonnement facture. Et si on ne sait pas — serveur
muet, requête échouée — **le bouton reste exactement ce qu'il était**, sans
message d'erreur : une taille inconnue est un confort manquant, pas une
panne.

**Un contrôle existant a dû être affiné, et c'est le bon sens de
l'affinage.** Un contrôle interdit à une lecture normale de demander le
fichier complet — c'est toute la raison d'être du fichier allégé. La
requête HEAD le déclenchait. Mais ce contrôle porte sur ce qui se
TÉLÉCHARGE, et un HEAD ne ramène aucun corps : il ne retient donc plus que
les GET. C'est son intention qui est gardée, pas sa lettre.

## Un bouton mort pendant vingt-trois secondes — 14/10/2026

Antoni a demandé combien de temps la ligne « Tout charger » reste visible.
La question avait l'air anodine. Elle a trouvé un défaut que ni les tests
ni les captures ne pouvaient voir, parce qu'il ne dure que le temps d'un
téléchargement.

**Trois endroits écrivaient dans cette ligne.** Le chargement y posait
« Chargement de l'historique complet… », l'échec y posait « indisponible »
avec un bouton « Réessayer », et `updateHistoryLine()` y reposait le
bouton. Or `applyFilters()` appelle `updateHistoryLine()` à chaque rendu :
il passait **toujours en dernier** et effaçait les deux autres.

Mesuré en bridant le réseau par le protocole de débogage de Chromium :

| réseau | message de chargement visible | bouton mort ensuite |
|---|---|---|
| sans bride | — | 8,2 s |
| 4G (12 Mb/s) | **0,01 s** | 10,4 s |
| 3G lente (1,6 Mb/s) | **0,26 s** | 23,4 s |

Pendant ces huit à vingt-trois secondes, l'app affichait un bouton
« Tout charger » qui **ne fait rien** : `loadFullHistory` sort tout de
suite tant qu'un chargement court. Et le message d'échec, lui, était
effacé dans la milliseconde — **une panne de chargement ne se voyait nulle
part**.

`updateHistoryLine()` est désormais le **seul juge** de ce que la ligne
affiche, à partir de deux variables d'état. Écrire dans `innerHTML` depuis
ailleurs redeviendrait le même défaut, et cinq contrôles l'interdisent, y
compris « un rendu du fil ne l'efface plus ».

**Et le poids passe aussi sur « Réessayer ».** C'est même là qu'il sert le
plus : après un échec, la question « est-ce que je relance 2,8 Mo sur mes
données mobiles ? » se pose vraiment. Sur le chemin normal, le rattrapage
automatique du démarrage part immédiatement et la ligne passe directement
en « Chargement… » : le poids annoncé le matin même n'y est quasiment
jamais lu. Dit autrement, **la fonction livrée ce matin ne servait presque
à rien jusqu'à cette correction**.

### Trois sondages faux avant le bon

Consigné parce que c'est la leçon de la journée. Le premier bloquait le
gestionnaire de routes de Playwright avec un `sleep`, ce qui arrêtait tout
le réseau et pas seulement le fichier visé. Le deuxième supposait que
l'app interroge le backend au démarrage — elle ne le fait pas, il faut
« Actualiser ». Le troisième mesurait la visibilité de la LIGNE et non le
TEXTE qu'elle portait, et aurait donc conclu que tout allait bien. Seul le
quatrième, qui suit les libellés successifs horodatés sur un réseau bridé,
a vu le défaut.

## La relecture à froid des chemins du jour J — 14/10/2026

Demandée après qu'une simple question — « combien de temps ce bouton
reste-t-il visible ? » — eut trouvé un défaut vieux de plusieurs semaines
sous 466 contrôles verts. Même méthode : chercher ce qui n'est vrai que
pendant quelques secondes, ou que lorsque quelque chose tombe.

### Un balayage mécanique plutôt qu'une lecture au jugé

Le défaut du bouton mort avait une forme précise : **un élément de la page
écrit depuis plusieurs endroits**, dont l'un passe toujours en dernier. Ça
se cherche automatiquement. Sur les 42 éléments que l'app écrit, six le
sont depuis deux fonctions :

| élément | écrit par | verdict |
|---|---|---|
| `historyLine` | (corrigé le matin même) | c'était le défaut |
| `archiveLine` | `loadArchive`, `updateArchiveLine` | **sain, vérifié en panne réelle** |
| `lastCheck`, `proxyLine`, `modeIndicator` | `checkNow` puis `applyBackendData` | séquence voulue |
| `feed` | `showSkeletons` puis `renderFeed` | séquence voulue |
| `simValue` | deux endroits du panneau de réglages | sans état transitoire |

`archiveLine` était le suspect sérieux : même forme, même voisinage. Éprouvé
en faisant échouer pour de vrai les fichiers mensuels, le message
« Archive indisponible · Réessayer » **survit** au rendu suivant. Le défaut
était propre à l'historique.

### Les chemins de panne, joués un par un

Cinq pannes forcées, et ce que l'app en fait :

| panne | ce que l'app fait |
|---|---|
| backend en erreur 500 | bascule en mode direct, montre l'archive |
| backend qui répond du JSON cassé | pareil |
| backend qui répond `{}` | reste en mode backend, l'archive comble |
| archive en erreur 500 | silencieuse — décision assumée : un backend plus ancien n'a pas d'archive |
| archive au JSON cassé | « Archive indisponible · Réessayer » |

**Aucune erreur non rattrapée, dans aucun des cinq cas.**

### LE DÉFAUT TROUVÉ : Discord pouvait emporter le push

`discord_notify.py` porte ce commentaire depuis des semaines : « Cette
étape ne doit JAMAIS faire échouer le workflow ». Le commentaire
l'affirmait, le code ne le garantissait pas. Une **panne** de Discord était
bien absorbée — l'envoi renvoie `False` — mais une **exception** ne l'était
pas : un fichier d'articles malformé, un article d'une forme inattendue, et
l'étape sortait en erreur.

Ce que ça coûtait est caché dans le workflow : l'étape suivante, la
notification **push**, est conditionnée à `if: success()`. Or les deux
canaux sont réputés indépendants — c'est même la raison d'être du second,
puisque taper une notification Discord ouvre Discord et jamais l'article.
**Un plantage du premier emportait silencieusement le second**, le jour où
il sert le plus.

`main()` est maintenant une enveloppe qui tient la promesse : elle annonce
l'échec dans le journal, masque l'URL du webhook au passage, et rend 0.
Quatre contrôles le verrouillent, dont « la notification push dépend
toujours de la réussite de l'étape d'avant » — car le jour où cette
condition changerait, l'enveloppe deviendrait inutile et il faudrait le
savoir.

### Six sondages faux pour trois vrais résultats

Consigné parce que c'est la part la plus instructive de la journée. Pour
mesurer ces trois choses, mes sondages se sont trompés six fois :

1. un `sleep` dans le gestionnaire de routes de Playwright, qui bloquait
   **tout** le réseau de test et pas seulement le fichier visé ;
2. la supposition que l'app interroge le backend au démarrage — elle ne le
   fait pas, il faut « Actualiser » ;
3. la mesure de la visibilité d'une **ligne** au lieu du **texte** qu'elle
   portait : elle aurait conclu que tout allait bien ;
4. la lecture du texte d'un élément **masqué**, qui garde son ancien
   contenu — un faux « message bloqué » ;
5. une route Playwright déclarée **avant** l'attrape-tout : la dernière
   enregistrée gagne, la mienne ne voyait rien ;
6. un `endswith(".json")` sur des URL qui portent un paramètre anti-cache —
   exactement le piège déjà écrit pour les vignettes, répété.

Aucune de ces six erreurs n'était dans le code du projet. Toutes auraient
produit un verdict : quatre un faux « tout va bien », deux un faux
« défaut ». **Un banc de mesure se vérifie avant de croire ce qu'il
dit.**

### Le contrôle qui vivait sur une mesure périmée

La CI de cette relecture est tombée au rouge, sur un contrôle que la
relecture n'avait pas touché. Reproduit en local en ramenant les données
les plus fraîches du robot : le bloc « Ce que j'ai raté » annonçait
« au moins 300 articles » là où le contrôle exigeait un compte exact.

**L'app avait raison.** Le fichier allégé garde **un nombre d'articles**,
pas un nombre de jours. Le contrôle écrivait 36 h en dur, « parce que la
fenêtre chargée fait 2 j ½ » — une mesure vraie début octobre. Le rythme du
fil est passé de ~125 à **~248 articles/jour** à l'approche de la sortie :
les mêmes 300 articles ne couvrent plus que **29 h**. Le compte EST minoré,
et le bloc le dit, ce qui est exactement ce pour quoi il a été écrit.

Le contrôle lit désormais la couverture réelle du fil chargé et se place de
part et d'autre : une absence que la fenêtre couvre, où le compte doit être
exact, et une absence qu'elle ne couvre pas, où « au moins » doit
apparaître. **La seconde moitié du contrat n'était pas éprouvée** — et
c'est elle qui servira le 19 novembre, quand trois cents articles ne feront
plus que quelques heures.

Le même contrôle injectait un article officiel vieux de 30 h pour vérifier
l'ordre d'affichage. Trente heures, c'était « dans » un écart de 36 h ; ce
n'est plus dans un écart de 14. Son âge suit maintenant l'écart mesuré.

**Deux valeurs écrites en dur, deux fois la même leçon** : un contrôle qui
fige une mesure du fil meurt à la première variation du fil. Et d'ici
novembre, le fil ne fera que varier.

### « Le README est à jour ? » — non, et voilà ce qui ne l'était pas

Question d'Antoni, le 14/10/2026. Vérifiée plutôt que répondue de mémoire,
en confrontant les constantes citées dans le README à celles du code.
**Quatre chiffres étaient faux**, dont trois dans la rubrique « Limites
connues et assumées » — celle qu'un lecteur croit le plus :

| ce que le README disait | ce que le code fait |
|---|---|
| profondeur de **15 jours** (deux endroits) | 30 |
| historique borné à **4 000** articles | 12 000 |
| `feed.json` : **1,31 Mo**, 3,4 Mo au plafond | 2,8 Mo, 9,4 Mo au plafond |
| alerte à partir de **4** rédactions | 3, depuis le 29/08/2026 |

Les trois premiers dataient du réglage d'avant le 22/09 et du plafond
relevé le 13/10 ; le quatrième traînait depuis fin août, alors qu'une
autre page du même fichier annonçait correctement le passage de 4 à 3.

**Le point 4.8 de l'audit avait déjà nommé la dérive documentaire. La
nommer ne suffit pas.** Un contrôle lit désormais la profondeur et les
bornes annoncées dans le README et les compare au code — vérifié capable
d'échouer avant d'être retenu. Les occurrences historiques (« jusqu'au
22/09 la fenêtre était de 15 jours ») restent intactes : elles décrivent
le passé et le disent.

### Et `RESTE-A-FAIRE.md` ? La même dérive, sur un chiffre du jour J

Deuxième question d'Antoni, le 14/10/2026, et deuxième vérification plutôt
que réponse de mémoire. Une seule valeur périmée, mais mal placée :
`RESTE-A-FAIRE.md` annonçait un plafond de **cinq** notifications
officielles au présent, dans la phrase même qui décrit le risque de
novembre — alors que la première répétition générale l'a porté à **10**.
(La forme fautive n'est pas recopiée ici : les deux garde-fous lisent tout
le fichier et la reprendraient pour du texte encore faux. Même piège que
le mot « muette » et que le badge entre accents graves, déjà rencontrés.)

Le contrôle écrit le matin même ne pouvait pas le voir : il ne regardait
que le README, et que la fenêtre d'historique. Un second contrôle est donc
général : **partout où la documentation écrit une constante AVEC sa
valeur**, dans l'un ou l'autre fichier, la valeur doit être celle du code.
Il en lit onze aujourd'hui, et il a été vérifié capable d'échouer : remis
à l'ancienne valeur, il nomme le fichier, la constante et les deux
valeurs.

Les mentions sans valeur (« `NOTIFS_OFFICIELLES_MAX` plafonne les
notifications ») ne sont pas concernées : elles ne peuvent pas mentir.

`RESTE-A-FAIRE.md` reçoit aussi l'entrée du 14/10 qui lui manquait — six
lots en une journée, et le gel décidé en cours de route.

### Le panneau du compteur en deux dispositions — 16/10/2026

« Tu peux pas faire plus joli ? », capture d'écran à l'appui. Deux défauts,
et le premier n'était pas une question de goût.

**Le découpage était une phrase.** « 1 mois · 2 jours · 11 heures · 5
minutes · 57 secondes » rendu en texte se casse où le navigateur peut :
entre le nombre et son unité. Sur l'écran d'Antoni, « 5 / minutes ».
Chaque unité est maintenant une **tuile** — nombre au-dessus, unité
dessous — et une tuile ne peut pas se couper au milieu d'un mot. Le motif
n'est pas inventé : c'est `.stats-chiffre`, déjà en place dans le panneau
Statistiques, que la première version avait ignoré au profit de styles
écrits pour l'occasion.

**Et le panneau traitait de la même façon J-34 et la dernière nuit.** Il a
donc deux visages. Au-delà de 24 h, les dodos sont la vedette : 40 px, le
plus gros chiffre de l'écran, le découpage précis en dessous. En dessous
de 24 h, la seconde devient l'information : les tuiles précises montent en
tête et le dodo redescend en ligne simple.

**24 h, et pas un seuil inventé.** C'est le palier `final` dont l'en-tête
se sert déjà — celui où elle se met elle-même à afficher les secondes. Les
deux bascules tombent au même instant. Et il en découle une propriété
vérifiée plutôt que supposée : passer sous 24 h, c'est exactement avoir
franchi le dernier minuit avant la sortie, donc **la vedette n'affiche
jamais « 0 dodo »**. Deux contrôles l'encadrent à une minute près, de part
et d'autre de la bascule.

Le reste du nettoyage : le pourcentage passe **dans** la barre, qui monte
de 6 à 18 px pour le contenir, au lieu d'une légende sous elle ; les deux
paragraphes de note deviennent une ligne ; `phraseDecoupe` ne disparaît
pas mais devient l'**étiquette du groupe de tuiles**, pour qu'un lecteur
d'écran entende une phrase au lieu d'une pile de chiffres nus.

#### Trois contrôles qui ne prouvaient rien, et la mesure qui l'a dit

Chaque contrôle a été vérifié capable d'échouer. Trois ne l'étaient pas,
et la façon dont ils mentaient vaut d'être notée.

**Le débordement mesuré au mauvais endroit.** Le garde comparait
`scrollWidth` à `clientWidth`. Mais des colonnes `1fr` se serrent jusqu'à
leur contenu minimum : une grille trop étroite sort du conteneur **sans
que son `scrollWidth` bouge d'un pixel**. Remplacé par une comparaison
géométrique des rectangles.

**Le pourcentage comparé à sa propre boîte.** Le `<i>` est en `inset:0` :
sa boîte épouse la barre par construction, et vérifier qu'elle y tient ne
prouve rien. Avec la barre ramenée à 6 px pour essayer, la boîte restait
sagement dedans pendant que les chiffres en sortaient. Mesuré sur le
**texte lui-même**, par un `Range`, le contrôle tombe.

**Le pire cas jamais joué.** Les deux instants de test encadrent la
bascule, donc à un jour de la sortie : deux ou trois tuiles seulement. La
grille ne risquait rien et le garde ne gardait rien. Un troisième instant
a été ajouté — le 10 septembre, où les six unités sont non nulles d'un
coup — et c'est lui qui exerce vraiment la grille.

Au passage, un « cassage » s'est révélé n'en être pas un : passer la
grille de trois à six colonnes **ne déborde pas** à 320 px, les colonnes
se serrant au contenu. C'est laid, pas cassé — et le contrôle avait raison
de rester vert.

**Un quatrième défaut, pris par la CI et pas par moi.** Un contrôle
cherchait le mot « secondes » dans le texte du panneau. Il tournait à
l'heure réelle, et la tuile des secondes est masquée quand elles valent
zéro : une chance sur soixante d'échouer, introduite en retirant les
secondes des équivalences. Il porte maintenant sur la STRUCTURE — une
tuile par unité non nulle, toutes prises dans la liste connue — ce qui ne
dépend plus de l'instant. Dans la foulée, les deux instants qui encadrent
la bascule sont passés d'une minute à cinq de marge : l'horloge installée
avance pendant que la page charge.

### Tout sur une ligne, et une ligne qui ne bouge plus — 16/10/2026

Deuxième retour d'Antoni sur le même panneau, capture à l'appui, et deux
défauts dans la même phrase : « tu peux pas faire en sorte que tout tienne
sur une ligne, c'est quand les mois partiront… ».

**Six unités en trois colonnes se rangeaient en 3 + 2.** Et comme les
unités à zéro étaient masquées, le nombre de tuiles changeait à chaque
fois qu'une d'elles tombait — donc toute la disposition avec.

#### La mesure avant la proposition

Trois options ont été chiffrées avant d'en dessiner une seule, à 320 px,
où le panneau a **246 px** de contenu :

| | largeur |
|---|---|
| un nombre à deux chiffres, 20 px | 25 px |
| « mois » à 11 px | 24 px |
| « sem » · « min » · « sec » | 18–21 px |
| « semaines » · « secondes » | **48 px** |

Six colonnes à 25 px plus cinq écarts font 190 px : ça tient avec 56 px de
marge. **La place n'était donc pas le problème — les libellés en toutes
lettres l'étaient.** Un cassage l'a confirmé après coup : remis en toutes
lettres, le panneau déborde, et c'est le garde géométrique qui le dit.

#### Trois rendus plutôt qu'un paragraphe

Les trois options ont été **rendues en images** à 320 px, en thème clair,
avec la vraie police, chacune montrant deux moments — aujourd'hui et la
dernière nuit, le seul endroit où elles diffèrent. Antoni a choisi la
première : **les six unités toujours affichées**, grisées à zéro.

Les rendus ont appris une chose que le texte cachait : collées à leur
contenu, les tuiles font lire « 1 0 2 9 59 5 » comme une suite de
chiffres. Les colonnes sont donc de largeur **régulière**, bornées entre
34 et 52 px pour que trois tuiles ne s'éparpillent pas le dernier jour.

#### Le reste

Le compte de dodos passe **sous la barre** : « c'est juste un truc en
plus, pas un truc hyper important ». Sa vedette à 40 px aura vécu une
demi-journée. La bascule des 24 h survit, réduite à son seul effet de
taille : 28 px en accent la dernière nuit, en même temps que l'en-tête
vire au rouge.

`phraseDecoupe` reste l'étiquette du groupe, et elle **masque** les zéros
là où la ligne les affiche : un lecteur d'écran entend « 1 mois, 2 jours,
9 heures », pas « 1 mois, 0 semaine, 2 jours ». La ligne se regarde, la
phrase s'écoute, et les deux n'ont pas les mêmes besoins.

#### Le contrôle que j'avais écrit sur une valeur devinée

Les cinq gardes ont été vérifiés capables d'échouer. L'un d'eux attendait
que les tuiles grisées soient « mois, sem » à T-24 h 05 : c'était faux,
les heures y sont à zéro aussi, et je l'avais déduit au lieu de le
calculer. Remplacé par l'invariant qui compte vraiment — **les tuiles
grisées sont exactement celles dont le nombre affiche zéro** — qui ne
dépend d'aucune heure et casse si la marque cesse de suivre la valeur.

Le garde central est nouveau et dit littéralement la demande : **toutes
les tuiles partagent le même haut**, donc une seule rangée. Remis à trois
colonnes, il en compte deux.

### Le total en secondes revient, et la géométrie qui m'avait eu trois fois — 16/10/2026

Les équivalences étaient passées de quatre à trois en même temps que la
grille, et le total en secondes avait disparu avec. Signalé par Antoni,
remis.

**Les quatre ne tiennent pas sur une ligne, et c'est mesuré :** le total
en secondes fait 87 px aujourd'hui (2 888 596) et 106 px au pire cas
(151 millions, deux jours après l'annonce), quand quatre colonnes n'en
offrent que 55 à 320 px. Irrattrapable en réduisant le corps, où il tient
encore 71 px. Grille à **deux colonnes sur deux rangées**, 119 px la case
— exactement la disposition d'avant la refonte.

#### Le même contrôle faux, trois fois de suite

Trois fois dans la même journée, un garde de débordement s'est révélé
incapable de voir ce qu'il surveillait, et trois fois pour la même
raison : **il mesurait le conteneur, qui ne peut pas déborder, au lieu du
contenu, qui le peut.**

1. `scrollWidth` contre `clientWidth` sur le panneau : des colonnes `1fr`
   se serrent jusqu'à leur contenu minimum, le compte ne bouge pas.
2. La boîte du `<i>` du pourcentage, en `inset:0` : elle épouse la barre
   par construction.
3. La boîte de la **grille** contre celle du panneau : une grille est un
   bloc, sa largeur est contrainte par son parent. Avec quatre colonnes
   d'équivalences au pire cas, les pistes totalisent 299 px dans une
   boîte qui en mesure 246 — la boîte reste à 246, et ce sont les
   **tuiles** qui sortent, jusqu'à 321 px pour un bord à 283.

Le garde porte maintenant sur chaque tuile. Cassé à quatre colonnes comme
à trois, il nomme la tuile fautive et les deux abscisses.

#### Et un pire cas qui n'était toujours pas joué

Les trois instants de la boucle sont tous à moins de 70 jours de la
sortie : quatre colonnes y tiennent encore, parce qu'une colonne `1fr`
s'élargit à son contenu. Le contrôle des équivalences a donc été posé sur
l'instant qui exerce vraiment la grille — **deux jours après l'annonce**,
déjà utilisé pour la barre quasi vide, où le total en secondes fait onze
caractères. Un contrôle vérifie que cet instant-là porte bien onze
caractères, pour que le pire cas ne redevienne pas silencieusement tiède.

### « On n'a plus le pourcentage » — il y était, à 2,43:1 — 16/10/2026

Antoni le signale comme disparu. Il était dans la barre depuis la
refonte du matin. Mesuré avant de toucher à quoi que ce soit, et c'est
toute l'explication :

| texte sur le remplissage | clair | sombre |
|---|---|---|
| `--text` (ce qui était écrit) | **2,43:1** | **1,78:1** |
| `--accent-contrast` | 6,70:1 | 8,74:1 |

Présent et illisible donne le même résultat que disparu. Le jeton
`--accent-contrast` existe dans ce dépôt pour exactement ce cas : « ce
qui s'écrit SUR un aplat `--accent` ». Il n'avait pas été utilisé ici.

**Mais un seul exemplaire ne peut pas servir les deux fonds.** Le
chiffre est calé à droite de la barre, donc tantôt sur le remplissage,
tantôt sur la piste, et entre 83 et 97 % de remplissage il est à cheval
sur la limite — ce qui fut le cas de janvier à septembre 2026. La barre
porte donc **deux exemplaires superposés** : celui du dessous en
`--text` pour la piste, celui du dessus vivant DANS le remplissage, qui
le rogne, en `--accent-contrast`. Sa largeur est celle de la barre
exprimée relativement au remplissage (100/part, posé en ligne), si bien
que les deux coïncident au pixel.

La barre passe de 18 à 26 px et le chiffre de 10 à 12 : à l'ancienne
taille, même lisible, il restait minuscule.

#### Le contrôle calcule le contraste, il ne le suppose pas

Deux thèmes, le vrai rapport calculé depuis les couleurs **calculées**
par le navigateur. Remis en `--text`, il tombe à 2,43 et 1,78 — les
mêmes chiffres qu'à la main, ce qui vérifie le diagnostic de bout en
bout. Deux autres gardes : la barre fait au moins 24 px et le chiffre
12, et les deux exemplaires se superposent (une largeur fausse les
décale de 4,7 px et le contrôle le dit).

### Un balayage du contraste sur toute l'app — 16/10/2026

Demandé par Antoni après le pourcentage illisible du matin : écrire la
correction ne suffisait pas, rien n'empêchait la suivante.

Le balayage parcourt **chaque élément porteur de texte** de dix surfaces
— le fil, le compteur, les filtres, les réglages, les informations, les
quatre onglets de Statistiques, le journal — dans les **deux thèmes**, et
calcule le vrai rapport de contraste : fond effectif remonté jusqu'à la
première couche opaque, opacité héritée fondue dans la couleur. Environ
**2 465 éléments par thème**. Seuil WCAG AA : 4,5:1, ou 3:1 pour le grand
texte.

Coût mesuré : **57 s**, la suite passe de 81 à 143 s. Antoni a tranché :
un garde qu'on doit penser à lancer ne garde rien. Le fil allégé a été
essayé pour réduire la note — il ne paie pas, l'app rattrape l'historique
complet derrière.

#### QUATRE FOIS L'INSTRUMENT, PAS LE DÉFAUT

C'est le vrai enseignement de la journée, et il mérite d'être écrit en
entier : à quatre reprises, un contrôle de géométrie ou de couleur a
rapporté quelque chose de faux, et à chaque fois parce qu'il mesurait à
côté.

1. **`scrollWidth` ne bouge pas** quand une grille `1fr` sort du
   conteneur : les colonnes se serrent jusqu'à leur contenu minimum.
2. **Un `<i>` en `inset:0` épouse sa barre par construction** : vérifier
   qu'il y tient ne prouve rien. Avec la barre ramenée à 6 px pour
   essayer, la boîte restait dedans pendant que les chiffres sortaient.
3. **Une grille est un bloc** : sa largeur est contrainte par son parent,
   donc elle ne déborde jamais. À quatre colonnes d'équivalences, les
   pistes totalisaient 299 px dans une boîte de 246 — et ce sont les
   tuiles qui sortaient, jusqu'à 321 px pour un bord à 283.
4. **`color(srgb 0.07 0.43 0.20 / 0.15)`** — Chromium rend un
   `color-mix()` en flottants de 0 à 1, pas en entiers sur 255. Lus comme
   du `rgb()`, ils donnent du presque-noir : le badge vert de l'app était
   rapporté à 4,38:1 sur un fond gris imaginaire, alors qu'il est à
   **4,96:1** sur son vrai fond vert pâle. Un faux positif entier, et une
   correction du CSS proposée pour rien, retirée avant d'être écrite.

Et un cinquième, de la même famille : les premières cartes relevées comme
« estompées » étaient des cartes **en pleine animation d'entrée**, lues à
mi-course — 0,71 puis 0,52 selon le thème, jamais deux fois pareil. Les
animations sont désormais coupées par le chemin que la page gère déjà
(`prefers-reduced-motion`), pas par du CSS bricolé depuis le test.

#### Ce que le balayage a réellement trouvé

**Zéro défaut de couleur.** Toutes les teintes de l'app tiennent le
seuil ; tout ce qui dépassait venait d'une opacité.

- **La ligne d'état** sous les boutons portait `opacity:0.85`, invisible
  à l'œil et suffisant pour la faire tomber à **4,01:1**. Elle dit la
  durée du passage, les nouveaux, l'état des sources — des chiffres qu'on
  vient lire. L'opacité est retirée : 5,53:1.
- **Les articles lus** étaient estompés à 0,45, ce qui mettait leur
  **titre** à 2,80:1 en thème clair. Ils passent à **0,70** : le titre
  remonte à 6,05:1 et la carte reste visiblement seconde. Leur date et
  leur source restent à 2,98 et 3,57 — décision d'Antoni, c'est de
  l'accessoire sur un article déjà lu.

#### Un angle mort qu'il a fallu créer pour voir

Le profil de test est neuf : **aucun article n'y est lu**, donc
`.card.read` n'existait jamais et son estompage n'était couvert par rien.
Le balayage marque maintenant douze articles comme lus avant de regarder.

Les exceptions sont nommées une par une, avec leur mesure, et le contrôle
**vérifie que chacune désigne encore quelque chose** — une exception qui
couvre du code disparu est signalée. Le titre d'un article lu n'est pas
dans la liste : il reste vérifié à chaque passage.

Enfin un plancher de 900 éléments examinés, parce qu'un balayage qui
cesserait de balayer serait indiscernable d'un sans-faute. Il a servi dès
le premier jour : l'app démarre sur « Clique sur Actualiser », et sans
chargement du fil le balayage n'examinait que 16 éléments en rendant du
vert. Les quatre gardes ont été vérifiés capables d'échouer — et le
dernier essai, en coupant le chargement du fil, fait tomber le plancher
ET les exceptions d'un coup.

### Le balayage trouve son premier vrai défaut — 20/10/2026

Quatre jours après sa mise en place, et le jour même où la condition est
apparue : dans la nuit du 19 au 20 octobre, le compte à rebours est passé
sous les trente jours, donc au palier `soon`. Sa couleur est à
**2,16:1** en thème clair.

| palier | quand | clair | sombre |
|---|---|---|---|
| `soon` | 20/10 → 12/11 | **2,16:1** | 8,51 |
| `urgent` | 12/11 → 18/11 | **2,32:1** | 7,93 |
| `final` | **la nuit de la sortie** | **3,27:1** | 5,61 |

Les trois étaient écrits en hex dans leurs règles — `#e8a33d`, `#ff8c3d`,
`#ff4d4d` — et ont donc échappé au travail sur le thème clair, qui avait
précisément assombri `--warn` à 6,26:1 et `--danger` à 6,47:1 pour ce
motif. Ils deviennent des jetons, surchargés en clair par une gamme
chaude à trois crans : `#9a6410` ambre (4,99:1), `#b4530a` orange
(5,02:1), puis `--danger` pour la nuit de la sortie (6,47:1). Le thème
sombre ne bouge pas.

C'est la ligne qu'on regarde à chaque ouverture, et elle serait restée
illisible pendant les trente derniers jours — le pire palier tombant la
seule nuit où il compte.

> **Mesuré au passage, non corrigé** : la pulsation des paliers `urgent`
> et `final` descend l'opacité à 0,55, ce qui fait tomber leur contraste
> à 2,29 et 2,82 au creux, dans les deux thèmes. C'est une animation
> d'alerte qui revient à pleine opacité deux fois par seconde ; le seuil
> WCAG ne s'applique pas au creux d'une animation. Noté pour qu'on ne le
> redécouvre pas.

#### Un écart qui disparaît tout seul n'en était pas un

La CI a ensuite rapporté un onglet des Statistiques à **4,10:1** que la
même exécution en local ne voyait pas. En remontant le calcul, l'élément
avait été lu à **0,89 d'opacité** : une apparition saisie en vol, pas une
couleur mal choisie — et aucune animation connue du dépôt n'explique ce
0,89 à cet endroit.

Plutôt que de chasser une course que je n'arrivais pas à reproduire —
quatre fois ce jour-là, le fautif était l'instrument et pas le défaut —
le balayage **confirme désormais** : quand un relevé trouve quelque
chose, il refait la mesure 500 ms plus tard et ne garde que ce qui tient
aux deux. Un vrai défaut de contraste est immobile par nature. Vérifié
dans les deux sens : le palier `soon` remis à son ancien ambre échoue
toujours, aux deux relevés.

#### Une liste d'exceptions tirée d'un échantillon

Le même balayage avait, lui, **bloqué trois pull requests Dependabot**
depuis le 19 octobre. Sa liste d'exceptions pour les cartes lues
énumérait les éléments *que le relevé du 16 octobre avait montrés* :
date, source, étoile, boutons, badges. Le 19, un article lu portait pour
la première fois une source supplémentaire (« + 1 autre source »),
absente de la liste — et le contrôle est passé au rouge.

Une liste tirée d'un échantillon n'est pas une liste de ce que la
structure peut contenir. L'exception devient **structurelle** :
`.card.read *`, tout l'intérieur d'une carte lue.

Mais cela couvrirait aussi le titre, qui est la seule chose qu'on relit
dans un article déjà lu — et c'est pour lui que l'estompage était passé
de 0,45 à 0,70 quatre jours plus tôt. Il est donc **vérifié par un
contrôle à part**, dans les deux thèmes : remis à 0,45, celui-ci tombe à
2,80:1 pendant que le balayage, lui, reste vert. Les deux gardes ont été
éprouvés dans cet état.

### Le panneau prend les couleurs du compte à rebours — 20/10/2026

Demandé par Antoni. Le panneau n'avait que deux états — chiffres
ordinaires, puis accent dans les dernières 24 heures — quand l'en-tête en
a quatre.

**Un seuil écrit deux fois, donc un seuil de trop.** Les 24 heures
vivaient à la fois dans SEUIL_COMPTEUR_PRECIS (supprimée) et dans
`updateCountdown`, et rien n'empêchait les deux de diverger : la
disposition précise du panneau aurait pu basculer sans que l'en-tête vire
au rouge, ou l'inverse. Le calcul est désormais dans `palierCompteur()`,
appelé par les deux, et la disposition précise EST le palier `final`.

Seuls les gros chiffres prennent la teinte (choix d'Antoni) : la barre
garde son bleu, qui est la couleur de l'app, et le panneau ne vire pas
entièrement au rouge la dernière nuit. Les unités à zéro gardent leur
gris — la teinte du palier dirait « regarde » sur un chiffre qui n'a rien
à dire.

Aucun risque de lisibilité : les trois teintes étaient déjà mesurées sur
les deux fonds de panneau, et à 20 px gras elles passent en « grand
texte », seuil 3:1. Le balayage les vérifie de toute façon.

#### Les contrôles, et un qui ne prouvait rien

Trois gardes, chacun éprouvé en le cassant : un panneau qui reprendrait
un seuil à lui annonce un palier différent de l'en-tête ; un seuil de
30 jours glissé à 29 est pris à la milliseconde ; une teinte mal branchée
est prise en comparant la couleur RENDUE au jeton RÉSOLU — la première
version se contentait de vérifier qu'une couleur existait, ce qu'un
`color: red` aurait satisfait.

#### Et une attente qui manquait depuis le début

Le balayage de contraste marque douze articles comme lus pour couvrir les
cartes estompées. Il le faisait trop tôt : l'app affiche d'abord le
fichier allégé, puis l'historique complet arrive seul et remplace
`lastItems`. Marquer pendant ce remplacement donne un `readSet` qui ne
correspond à aucune carte affichée — et plus aucune `.card.read`. Le
contrôle tombait en attente une fois sur quelques-unes. Il attend
maintenant `historyPartial === false`, le signal de l'app elle-même.

### Les trois plafonds du stockage, et le garde qui les tient ensemble — 20/10/2026

La sauvegarde d'Antoni a montré qu'il était à **94 % du plafond des liens
lus** (7 548 sur 8 000) et **exactement à celui des articles déjà vus**
(2 000 sur 2 000, donc déjà élagué en silence). Les deux sont relevés :
**20 000** et **4 000**.

#### La mesure d'origine était deux fois trop pessimiste

Elle annonçait « environ 300 octets par lien » — un comptage en UTF-16
qui ne correspond pas à ce que pèse la chaîne stockée. Remesuré sur ses
7 548 liens réels : **104 octets en moyenne, 149 au neuvième décile**.

#### Et une entrée « vue » n'est pas un horodatage

Elle porte tout le résumé de l'article — titre, date, source, drapeaux —
soit **342 octets en moyenne, 414 au neuvième décile**. Dix fois le coût
d'un lien lu. C'est elle qui limite le budget, pas les liens.

#### Le pire cas, qu'aucun des deux calculs séparés ne montrait

Antoni avait d'abord demandé **5 000** entrées vues, sur un chiffre que
je lui avais donné au cas moyen (3,92 Mo, « ça tient »). En additionnant
les trois réserves **au neuvième décile**, 5 000 arrive à **5,12 Mo** :
au-delà du quota. Il a choisi 4 000 en connaissance de cause — 4,75 Mo,
0,25 Mo de marge.

| réserve | plafond | coût unitaire (9e décile) | poids |
|---|---|---|---|
| liens lus | 20 000 | 149 o | 2,84 Mo |
| articles déjà vus | 4 000 | 414 o | 1,58 Mo |
| fil en cache | 300 | 1 145 o | 0,33 Mo |
| | | **total** | **4,75 Mo** |

#### Le garde

Un commentaire « ne pas monter plus haut sans refaire la mesure » ne
protège que celui qui le lit. `test_budget_du_stockage` lit les trois
constantes, leur applique le coût unitaire mesuré et refuse que la somme
franchisse 5 Mo — ou que la marge tombe sous 128 Kio. Éprouvé dans les
deux sens : remis à 5 000 entrées vues il rend 5,14 Mo, et un fil en
cache ramené à 1 000 articles rend 5,51 Mo.

> Un chiffre de ce tableau avait été **posé au jugé** avant d'être
> mesuré : j'avais écrit 874 octets pour un article en cache, la mesure
> en donne 1 145. Corrigé avant d'être livré, mais c'est la deuxième
> fois de la journée.

### Ce que la répétition post-sortie a trouvé — 20/10/2026

Le panneau du compteur a été rendu à quatre instants simulés avec
`page.clock` — la veille à 23 h 30, une demi-heure après minuit, le
lendemain soir, une semaine après — sans rien toucher. Aucune erreur
JavaScript, le titre bascule, le décompte repart à l'endroit, les dodos
disparaissent. **Trois défauts d'affichage**, aucun bloquant, tous les
trois visibles uniquement ce soir-là. Antoni a tranché sur chacun.

#### La note parlait au futur sous un titre au passé

« Depuis la sortie » en titre, et dessous « Sortie le jeudi 19 novembre
2026 à 00:00 ». Un mot s'ajoute : **« Sortie depuis le »** une fois la
date franchie.

#### La barre restait à 100,0 % pour toujours

Elle mesure l'annonce (4 février 2022) → la sortie. Après le 19 novembre
elle ne mesure plus rien, et un pourcentage figé sous un compteur qui
bouge chaque seconde se lit comme une panne. Elle reste pleine — c'est
vrai, l'attente est finie — mais son chiffre devient le mot **« Sorti »**.
Les deux exemplaires superposés qui règlent le contraste sur le
remplissage sont inchangés.

#### Et cinq zéros gris la nuit de la sortie

C'était la rançon des six tuiles toujours affichées, choisies le 16/10
pour que la ligne ne se redispose plus : à T-30 min le panneau annonçait
`0 mois 0 sem 0 j 0 h 30 min 14 s`.

**Un premier jet remplaçait tout par le total en secondes**, seul, à
44 px. Antoni l'a refusé le jour même : « 1 799 secondes », ce n'est pas
un temps qu'on lit. Ce qui est livré est plus petit — **les unités de
tête à zéro s'effacent**, et seulement elles. Il reste « 29 min 58 s » en
grand, un temps lisible.

Les zéros du **milieu** et de la **fin** restent, grisés : sans eux,
« 23 h 5 s » se lirait « 23 h 5 min » d'un coup d'œil, le chiffre des
secondes prenant la place de celui des minutes.

Le seuil n'est pas écrit une deuxième fois : c'est `palierCompteur()` qui
le tient, et son palier `final` veut dire « moins de 24 heures ». C'est
un **écart**, pas une date, donc la coupe vaut aussi dans les 24 heures
qui suivent minuit, où le défaut est le même en miroir.

#### Les contrôles

Trois instants dont deux encadrent minuit, et chacun annonce la liste
d'unités qu'il attend : `min s` de part et d'autre de la sortie,
les six juste au-dessus des 24 heures. Plus la première tuile qui ne vaut
jamais zéro sous 24 h, la ligne unique, et l'étiquette parlée — qui
masquait déjà les zéros, et que la coupe ne change pas.

Trois cas limites sur la fonction elle-même, parce que les instants qui
les produisent ne durent qu'une minute et que l'horloge installée avance
pendant que la page charge : **tout à zéro** garde une tuile (sinon la
ligne disparaît pendant la seconde qui enjambe minuit), une seule unité
vivante ne garde qu'elle, et le **zéro du milieu** reste. Plus deux
contrôles à J+3 sur le mot de la note et sur celui de la barre, et un
qui vérifie que les six tuiles sont bien de retour une semaine après.

### Douze catégories pour l'après-sortie — 20/10/2026

« Pour après la sortie faudra créer d'autres catégories d'article (test,
astuces, tuto, gameplay...) ». Pas de nouvel onglet : les deux rangées
sont pleines depuis le 16/10, et c'est écrit. Douze badges de plus, par
le chemin déjà en place — un juge unique partagé par la carte et par le
filtre.

#### Ce que la mesure dit, et ce qu'elle ne peut pas dire

Le fil d'aujourd'hui est **pré-sortie**. Un test de GTA 6 n'existe pas,
une soluce non plus. Les volumes ci-dessous ne disent donc pas ce que ces
badges pèseront en novembre ; ils disent **quels faux positifs existent
déjà**. Antoni a tranché « tout maintenant, quitte à corriger » en le
sachant, contre ma proposition de n'en livrer que trois et de mesurer le
reste le 22 novembre.

| | | | |
|---|---|---|---|
| GAMEPLAY 97 | MOD 59 | ONLINE 51 | PERFORMANCES 39 |
| VENTES 17 | ASTUCE 8 | SOLUCE 4 | BUG 4 |
| TROPHÉES 1 | TEST 0 | MISE À JOUR 0 | SPEEDRUN 0 |

#### Le nom du média n'est pas le titre

Le vrai défaut trouvé en chemin, et il touchait les badges d'octobre.
Les titres arrivent sous la forme « Le titre - Nom du média » : **3 406
sur 4 225**. Dans **302** d'entre eux, un mot du motif n'est QUE dans le
nom du média. *PC Gamer*, *PC Astuces*, *Tom's Guide*, *Gadget Review*,
*Instant Gaming News* — le badge PC se posait sur **21 articles qui ne
parlent pas de PC**, uniquement parce que leur média s'appelle PC Gamer.

Tous les juges lisent désormais le **corps** du titre, les neuf d'octobre
compris : deux notions de « titre » dans le même fichier finiraient par
diverger. Le suffixe n'est retiré que s'il ressemble à un nom de média —
majuscule, chiffre ou domaine. Sans cette garde, « GTA 6 map - confirmed
and rumored locations » perdait sa fin et son badge RUMEUR ; mesuré,
c'était le seul du fil entier.

#### L'adresse avant le titre

Aujourd'hui **aucun** article n'a `/test/` ou `/soluce/` dans son
adresse, mais **951 ont `/news/`** et 126 `/actualite/` : le chemin
existe et se remplira. JVC, Gamekult et IGN France rangent leurs guides
sous `/soluce/` ou `/guide/`. TEST, SOLUCE et ASTUCE regardent donc
l'adresse d'abord — un chemin d'URL ne se trompe presque jamais là où un
mot du titre se trompe une fois sur deux.

#### Ce que les motifs ont dû perdre, un titre à la fois

- **TEST** : « review copies », « Private **Board** Review », « the
  **best-reviewed** game of the year », « noté 18/20 » (d'un autre jeu),
  « le **verdict** du GOTY ». De 16 pris à **0** — les seize étaient des
  faux positifs ;
- **SOLUCE** : « guide » attrape *Tom's Guide* et *PC Guide* (réglé par
  le corps du titre), « how to **get** » attrape « How to Get Time Off
  for the Game ». De 38 à 4 ;
- **ASTUCE** : « cheating » — six titres sur vingt-quatre parlent du
  système de drague du jeu, pas de triche. Le motif exige « cheat code »
  ou « code de triche » ;
- **BUG** : « crash » — neuf titres sur treize parlent de la
  cryptomonnaie du leaker qui s'effondre. Le mot nu est parti ;
- **MISE À JOUR** : « update » — « Map Update », « development Update »,
  « release date Update ». Trois sur quatre ne sont pas un correctif ;
- **VENTES** : « vente » au singulier attrape « la vente aux mineurs » et
  « met en vente un disque ». Le pluriel seul.

#### GAMEPLAY était un doublon de VIDÉO, alors VIDÉO a changé

Mesuré avant d'écrire : les **97** cartes que marquerait GAMEPLAY étaient
**toutes les 97** déjà marquées VIDÉO, parce que `\bgameplay\b` était
dans `RE_VIDEO`. Je l'avais signalé à Antoni comme la raison de ne pas
créer ce badge ; il l'a demandé quand même.

Le mot en est donc sorti, et c'est un gain de précision pour VIDÉO :
342 → 271, et les 71 écartés relus un par un — « Bloomberg a révélé de
nouveaux détails sur le gameplay », « GTA 6 File Size Confirmed By
Gameplay Leaker ». Aucune vraie vidéo perdue. Les deux badges disent
maintenant deux choses différentes.

#### Deux familles, parce qu'à vingt et un badges il le fallait

Choix d'Antoni posé **avant** d'écrire la moindre ligne. Les badges
d'**alerte** gardent leur aplat vif : il s'est passé quelque chose. Les
badges de **catégorie** sont au trait, fond transparent : ils disent de
quoi l'article parle, information de second rang. C'est la **forme** qui
sépare les familles. Les alertes passent toutes devant dans l'ordre
d'affichage.

#### Et une couleur par catégorie

J'avais livré les douze avec un même trait neutre, en écrivant qu'une
douzième couleur ne se retiendrait pas. Antoni a tranché l'inverse le
jour même : « faut faire des couleurs pour chaque badge ».

**Douze tons à 30° l'un de l'autre** sur la roue, ce qui est le mieux
qu'on puisse faire à douze. Les deux paires les plus proches sont
mesurées et dites plutôt que cachées — GAMEPLAY/MOD en sombre,
TROPHÉES/VENTES en clair, une cinquantaine d'unités RVB d'écart. C'est
le prix de douze couleurs.

**Par thème, et pas une valeur fixe** comme les neuf badges d'alerte :
ceux-là sont des aplats, qui portent leur propre fond. Une catégorie est
au trait, donc sa couleur s'écrit directement sur la carte — blanche en
clair, `#10151a` en sombre. Aucun ton unique ne tient 4,5:1 sur les deux.
Chaque valeur est la plus saturée qui passe **4,6:1** sur sa carte,
mesurée avant d'être écrite et revérifiée par le balayage.

Le fond reste transparent : c'est lui qui sépare les deux familles, et
une couleur de plus ne doit pas effacer cette séparation.

Densité mesurée sur les 4 225 articles, les vingt et un badges en place :
**67 % n'en portent aucun**, 25,5 % un seul, 5,8 % deux, 1,4 % trois,
0,3 % quatre, et **une seule carte** en porte cinq.

#### Une boucle qui existait en deux exemplaires

La carte et la chronologie portaient la même boucle de rendu, recopiée
mot pour mot. Le commentaire d'octobre avertissait déjà qu'à neuf badges
la duplication garantissait un oubli ; à vingt et un, avec une classe de
famille à poser en plus, elle le garantissait deux fois. Les deux vues
appellent maintenant `boutonsBadges()`.

### Trois préparatifs pour l'après-sortie — 20/10/2026

Trois décisions d'Antoni, prises sur mesures, après une liste de propositions.

#### Le mode sans spoiler

Le 19 au soir, les titres se mettent à raconter le jeu ; il y jouera
pendant des semaines. Trois réponses étaient possibles — masquer, grouper
à part, flouter. Il a choisi **flouter** : masquer perd l'information,
flouter la diffère.

Le point qui n'est pas cosmétique : **un flou ne désarme pas un lien**.
Le titre resterait cliquable et un doigt l'ouvrirait, ce qui est
exactement l'accident que ce mode doit empêcher. Le voile est donc un
bouton qui couvre toute la carte et intercepte le geste, et le contenu en
dessous porte `pointer-events:none` par surcroît. Un geste révèle, et
seulement cet article-là — par une mise à jour ciblée du DOM, pas un
`applyFilters()` qui ferait sauter le défilement sous le doigt.

**La liste est pré-remplie**, vingt-deux mots dans les deux langues du
fil, et c'est la moitié de l'idée : une liste vide obligerait à deviner
les mots le soir même, c'est-à-dire trop tard.

**Et le mode est ALLUMÉ par défaut — revirement du jour même.** Il avait
été livré éteint, au motif qu'avant la sortie il n'y a rien à protéger
et qu'un fil flouté sans raison ressemble à une panne. La mesure a dit
l'inverse quelques heures plus tard : la liste voile **déjà 41 articles
sur 4 350 (0,9 %)**, et ce ne sont pas des faux positifs — « Cyberleek
stops GTA 6 leaks after posting parts of **final missions** », « des
copies complètes du jeu vont circuler dès la fin octobre ». Les fuites
racontent la fin du jeu un mois avant la sortie. À 0,9 %, le coût est
nul pour qui s'en moque : un article voilé par mois, qu'un appui
révèle.

Trois choses dites plutôt que tues : le compte d'articles **ne bouge
pas** (flouter n'est pas masquer, sinon le mode ferait doublon avec les
mots d'exclusion) ; changer la liste **remet les révélations à zéro**,
sans quoi le mot qu'on vient d'écrire pour se protéger n'aurait servi à
rien ; et le floutage est **visuel** — il protège d'un regard, pas d'une
recherche, le texte reste dans la page.

#### Le récapitulatif se tait après la sortie

Aujourd'hui il part dès qu'un article est entré, et c'est ce qu'il faut.
Après le 19 il dirait « 180 nouveaux articles » toutes les heures : un
seul message, donc pas du spam, mais un message qui n'apprend plus rien.
Il ne partira plus que s'il y a une **annonce officielle** ou une **actu
majeure** — exactement ce que la pause nocturne laisse déjà passer.

**La date décide, pas un interrupteur.** Un réglage à basculer le soir du
19 est un réglage que personne ne bascule : ce soir-là, Antoni jouera.

Les deux canaux se taisent **ensemble** — un seul juge,
`recap_merite_notification`, appelé par le push et par Discord. Couper
l'un en laissant l'autre bavard serait pire que ne rien couper. Et les
trois nombres de la décision viennent de `comptes_du_recap`, pour que le
choix d'envoyer ne reparte pas d'un calcul à lui, à côté de celui du
libellé.

Les notifications par **annonce officielle** ne sont pas concernées :
elles partent une par une, avant le récapitulatif, et c'est leur raison
d'être.

#### Six sources qui ne ramèneront rien avant le 19

Choix d'Antoni entre « maintenant, elles dormiront » et « le
20 novembre ». Ajoutées aujourd'hui, elles se remplissent seules sans
qu'il y ait de session ce soir-là.

**Des requêtes, pas des sites**, et c'est le point. Les tests et les
soluces de GTA 6 paraîtront chez des médias **déjà présents** — JVC,
Gamekult, IGN France, GameRant y sont tous. Ce qui manque n'est pas le
média, c'est l'angle : leur flux général est trié par date et Google News
plafonne chaque requête à cent entrées, si bien qu'un test publié un jour
à trois cents articles passe sous la ligne de flottaison. C'est la raison
d'être des quinze requêtes ciblées déjà en place.

Aucun domaine nouveau, donc aucune sonde à faire et aucun 429 à craindre.

> **Correction, le soir même.** J'avais écarté
> `support.rockstargames.com` en écrivant « Google News n'indexe pas les
> pages d'assistance, la requête aurait été vide pour toujours ».
> **C'était faux**, et le fil le prouvait déjà : cinq articles de ce
> domaine y sont, tous marqués officiels, dont « Grand Theft Auto VI
> Pre-Order Details ». Je l'ai vu en mesurant tout autre chose. La source
> a été ajoutée — voir plus bas.

#### Ce que la mesure du poids a corrigé

Antoni a demandé de mesurer avant de décider, et la mesure a **corrigé
mon propre chiffre**. J'avais annoncé « 9,6 Mo au plafond » : c'était la
taille non compressée.

| | brut | servi (gzip) |
|---|---|---|
| `feed-recent.json` (300) | 0,33 Mo | **0,10 Mo** |
| `feed.json` (4 235) | 3,23 Mo | **0,79 Mo** |
| au plafond (12 000) | 9,15 Mo | **2,24 Mo** |

194 octets par article une fois compressé, contre 798 bruts. Au plafond
absolu : 1,8 s en 4G correcte, 6 s en 4G faible, 18 s en 3G. **Le poids
n'est donc pas le problème que je croyais** : `MAX_HISTORY_SIZE` reste à
12 000 et le fil n'est pas découpé par mois — c'était le plus gros
chantier de la liste pour un problème qui n'existe pas.

Deux réserves : la compression est **calculée, pas mesurée en ligne**
(`github.io` est bloqué depuis le conteneur de travail), et les 9 Mo
bruts sont bien analysés en mémoire par le téléphone, compression ou pas.

Reste ouvert, non fait : `source_link` pèse **11,5 %** du fichier (65 o
par article) et ne sert qu'au mode de secours. Le retirer du fil rendrait
0,27 Mo bruts sans rien perdre à l'écran.

### Les résumés, deux bugs et une erreur à moi — 20/10/2026

« Ya des bugs dans les descriptions » (Antoni). Il y en avait deux, et
les mesurer en a révélé un troisième — le mien.

#### Les entités HTML s'affichaient telles quelles

La collecte retirait les balises (`re.sub("<[^<]+?>", "")`) mais ne
décodait rien. **3 700 articles sur 4 235 — 87,4 %** portaient un
`&nbsp;`, un `&#8217;` ou un `&rsquo;` en toutes lettres, et l'aperçu les
affichait ainsi : « …de GTA 6**&nbsp;&nbsp;**Dexerto.fr ». 7 245
occurrences de `&nbsp;` à elles seules.

Le mode de secours, lui, était propre depuis toujours : son `stripHtml`
passe par `innerHTML`, qui décode gratuitement. **Seul le chemin backend
était atteint**, et c'est celui qu'on utilise tous les jours.

#### Quatre résumés sur cinq n'étaient que le titre

Une requête Google News **ne fournit pas de résumé** : elle renvoie le
titre, et y colle le nom du média derrière deux espaces insécables. Le
bouton « aperçu » promettait un extrait et rendait le titre qu'on venait
de lire.

| | |
|---|---|
| résumé = titre + nom du média | **3 626 · 85,6 %** |
| vrai résumé, différent du titre | 609 · 14,4 % |

Choix d'Antoni : **« le cacher quand il n'apprend rien »**. Ce qui ne dit
rien est donc **vidé**, pas marqué — le bouton d'aperçu ne s'affiche déjà
que si `description` est non vide, le vider le fait disparaître tout
seul, sans second drapeau à tenir d'aplomb.

**Le seuil des 25 caractères est mesuré, pas choisi.** Ce qui reste une
fois le titre retiré du résumé est le nom du média ; le plus long du fil
entier en fait exactement 25 (« timesofindiaindiatimescom »). Et **aucun**
des 609 résumés conservés ne commence par son titre : le seuil ne coûte
aucun vrai résumé.

Nettoyé **à la collecte ET rétroactivement** (choix d'Antoni) : comme les
dates, l'historique est rechargé tel quel et ne repasse jamais par la
collecte, donc les 3 700 résumés déjà stockés garderaient leurs entités
pour toujours. `normalize_stored_descriptions` est idempotente, comme sa
voisine.

Le mode de secours reçoit le même nettoyage, en miroir — il doit se
passer du backend précisément quand le backend manque. Il réutilise
`corpsDuTitre`, qui existait déjà pour les badges, plutôt qu'une
troisième façon de retirer le nom d'un média.

#### Et l'erreur : j'avais écarté l'assistance Rockstar pour une raison fausse

Le matin même, en ajoutant les six sources de l'après-sortie, j'ai écrit
que `support.rockstargames.com` était écarté parce que « Google News
n'indexe pas les pages d'assistance, la requête aurait été vide pour
toujours ».

**C'était faux, et le fil le prouvait déjà** : cinq articles de ce
domaine y sont, tous marqués officiels, dont « Grand Theft Auto VI
Pre-Order Details ». Ils entrent par `rockstar-en`
(`site:rockstargames.com`, qui couvre les sous-domaines). Je l'ai vu le
soir, en mesurant tout autre chose.

La source est ajoutée. Elle n'est pas redondante : la requête large est
plafonnée à cent entrées comme toutes les autres, et le 19 novembre le
Newswire seul peut la remplir — les notes de patch passeraient dessous.

Un contrôle refuse maintenant de me croire sur parole : il compte les
articles de ce domaine déjà présents dans `feed.json`.

### Revue d'améliorations, première tranche — 27/10/2026

Antoni a demandé de passer le projet au crible. Les mesures ont d'abord
servi à **défaire trois de mes affirmations**, et seulement ensuite à
proposer.

#### Trois choses que j'avais mal dites

- **« Le fil perd 1 500 articles » : fausse alerte.** Il est passé de 4 470
  à 2 970 articles entre le 21 et le 24/10, mais c'est la fenêtre de 30
  jours qui fonctionne : les 411 articles retirés le 22/10 datent tous du 8
  au 24 septembre, **les 411 sont dans les archives**, aucun officiel n'a
  été touché. Zéro perdu.
- **« Les six sources d'après-sortie ne rapporteront rien avant le 19 » :
  faux.** Elles avaient déjà apporté **71 articles exclusifs** en quatre
  jours (guides EN 21, online EN 19, tests EN 17, tests FR 6, guides FR 6,
  patch FR 2).
- **`rockstar-support` est redondante aujourd'hui** : 100 entrées lues, 0
  exclusive. Gardée comme assurance pour le 19, à revoir le 22/11.

Les tests écrits le 20/10 ont aussi été éprouvés par mutation : six
conditions cassées volontairement côté Python, **six fois détectées**. Le
côté JavaScript n'a pas été rejoué, trop long.

#### JeuxActu : pas une panne de serveur

Le robot la voit en HTTP 503 depuis le 21/10 — mais le journal du passage
dit `undefined entity` à la ligne 65 : ce qu'il reçoit est une **page HTML
de refus**, illisible comme du XML, cohérente avec un blocage des clients
automatiques. Aucune URL de remplacement à chercher. Et ça ne coûte rien :
sur 6 641 articles (fil et archives), **4** viennent de ce site, tous en
août. Laissée telle quelle, l'alerte est déjà partie.

Tom's Hardware, nouvellement « tarie », n'est pas cassée non plus : elle
reçoit ses 50 entrées via une redirection 301 vers `/feeds.xml`, et « tarie »
veut seulement dire zéro article exclusif.

La sonde, elle, ne dit rien : elle échoue en `Tunnel connection failed: 403`
parce que **le proxy du conteneur bloque ces hôtes** — comme `github.io`.
C'est le journal du robot, lu par `get_job_logs`, qui renseigne.

#### Le nom de média qui était une URL

Une capture à 1280 px montrait « HTTPS://TECH-INSIDER.ORG/ » en tête de
carte. **22 articles sur 2 970** ont un titre qui finit par
« - https://tech-insider.org/ » : l'éditeur a mis son adresse là où Google
News attend un nom. Le test générique de `mediaDe` la refusait (elle finit
par `/`), et le repli rendait alors l'URL brute.

La correction a un piège, et c'est lui que le contrôle garde : si `mediaDe`
rend le domaine, **`titreSansMedia` ne reconnaît plus la queue** — le titre
se termine par l'URL entière — et la laisserait affichée. La queue brute est
donc une fonction à elle (`queueDeTitre`), que les deux appellent pour deux
questions différentes : le NOM à afficher, le TEXTE exact à retirer.
La même URL faussait aussi les badges (« pc-news » déclenchait PC) et la
comparaison titre/résumé : la regex du corps de titre, copiée en JavaScript
et en Python, la connaît maintenant des deux côtés.

Éprouvé contre l'ancien code : 3 des 5 contrôles JS et le contrôle Python
échouent sans la correction ; les deux autres sont des gardes de
régression et passent des deux côtés, volontairement.

#### Un défaut que seul le contenu du fil révélait

En relançant la suite navigateur, le balayage de contraste a rendu un
verdict que rien dans le code n'expliquait : le badge « 🔥 ACTU MAJEURE »
tombait à **1,92:1** en thème clair (#ff8c3d sur un orange à 18 %). Le
défaut était ancien. Il n'était visible que si le fil contenait un article à
trois sources dans ce que le balayage rend, et le 27/10 il en a eu un pour
la première fois.

**Conséquence : la CI de toutes les pull requests est passée au rouge**,
Dependabot compris — #201 et #202 étaient rouges pour cette seule raison.
C'est la deuxième fois que le balayage, qui lit le vrai fil, bloque des PR
sans que le code ait changé (la première était `.card-extra`, le 19/10).

Le remède est celui du compteur : un jeton par thème (`--hot-texte`). La
mesure se fait sur le **fond composité** et non sur le blanc — `#b4530a`,
qui passe 5,02:1 sur blanc, ne fait que 4,15 sur ce fond teinté. `#8f4407`
donne 5,79:1 sur la carte, 5,45 sur `--bg`, 5,28 sur `--bg-elevated`. Le
thème sombre (6,22 et 5,76) ne bouge pas.

**Un défaut qui dépend du contenu ne se garde pas avec un balayage du
contenu.** Le nouveau contrôle fabrique lui-même l'article à trois sources,
dans les deux thèmes. Son instrument est validé avant d'être cru : le fond
composité sur un canevas doit retrouver exactement les (255, 228, 219) que
le balayage avait mesurés. Éprouvé contre l'ancien CSS : il rend 1,92:1 et
échoue ; contre le nouveau, 5,79:1.

#### Un `CLAUDE.md`

Il n'en existait pas, et les mêmes règles étaient recopiées dans neuf
prompts de tâches planifiées. Il porte les quatre suites, les règles qui ont
déjà coûté un cycle, et surtout **une que rien n'écrivait** : l'identité de
commit. Toute adresse autre que le noreply fait refuser le push
(« email privacy restrictions »).

## Ajuster quelque chose

- **Fréquence** : dans cron-job.org, l'horloge principale. La ligne `cron`
  de `.github/workflows/update-feeds.yml` n'est qu'un filet de secours
  best-effort — la changer n'a pratiquement aucun effet.
- **Parallélisme** : `FETCH_WORKERS`, `PER_HOST_LIMIT`, `HOST_PAUSE`,
  `DECODE_WORKERS`, `IMAGE_WORKERS` en tête de `fetch_feeds.py`
- **Sources** : liste `FEEDS` dans `fetch_feeds.py` (penser à reporter
  tout changement dans `DEFAULT_FEEDS` côté `index.html`, voir limite
  ci-dessus)
- **Dépendances** : `requirements.txt`, épinglées à la version exacte. Les
  trois workflows installent depuis ce fichier. La règle vient d'un défaut
  du récapitulatif hebdomadaire, qui faisait `pip install requests` tout
  court jusqu'au 04/09/2026 et tournait donc sur une version que rien
  n'avait testée ; le récapitulatif a été supprimé depuis, la règle est
  restée et un test interdit qu'un workflow réinstalle sans passer par
  `requirements.txt`.
- **Taille max de l'historique** : `MAX_HISTORY_SIZE` dans `feed_store.py`
  (partagé par le robot et l'outil de fusion, pour que les deux appliquent
  exactement la même règle). Les articles marqués `official` y échappent,
  voir `cap_items`
- **Déduplication** : `SIMILARITY_THRESHOLD` (le seuil de 0,72),
  `FENETRE_HEURES`, `TITLE_SIMILARITY_WINDOW` (plancher) et `FENETRE_MAX`
  (plafond), en tête de `fetch_feeds.py`. Toucher au seuil se vérifie en
  rejouant l'historique, pas en raisonnant : c'est la mesure qui a montré
  qu'un titre réduit au seul nom du jeu se comportait en aimant
- **Webhook Discord** : secret GitHub `DISCORD_WEBHOOK_URL` (Settings →
  Secrets and variables → Actions) — ne jamais partager cette URL en
  clair ; si elle fuite, la régénérer immédiatement côté Discord
- **Revenir au mode direct sans backend** : vider le champ backend dans
  les paramètres de l'app

## Licence

[MIT](LICENSE) — réutilisation libre, y compris commerciale, à condition de
conserver l'avis de copyright. Aucune garantie.

Ne couvre que le code de ce dépôt. Les articles agrégés restent la propriété
de leurs éditeurs respectifs, et « Grand Theft Auto » est une marque déposée
de Take-Two Interactive : ce projet n'est ni affilié à Rockstar Games ni
approuvé par eux.

### L'agenda du panneau du compteur — 27/10/2026

Voulu par Antoni (« je propose, tu valides ») : sous les dodos du panneau,
jusqu'à cinq rendez-vous avec leur « J-N ». Trois entrées, validées une à
une : 29/10 (prochaine actualité officielle), 12/11 (début de la précharge)
et 18/11 (levée de l'embargo des tests), toutes `presse` pour l'instant.

- **Données** : `docs/agenda.json`, validé par `test_agenda_est_valide`
  (dates ISO triées et sans doublon, libellé ≤ 80 caractères, source https,
  `annonce` réservé à un domaine officiel, `verifie_le` non futur).
- **Jours civils à Paris** : `rendezVousAVenir` compte en jours civils, pas
  en tranches de 24 h (le 25/10/2026 en dure 25). Le contrôle
  `test_agenda_jours_civils` place ses vecteurs à la seconde de part et
  d'autre de minuit, aux deux changements d'heure.
- **Résistance** : le fichier est chargé à l'ouverture du panneau ; absent,
  404 ou JSON corrompu, le compteur s'ouvre sans section et sans erreur.
  Une entrée mal formée est écartée, pas fatale. Au-delà de 14 jours sans
  vérification, la ligne dit « à revérifier ».
- **Rendu** (`test_agenda_dans_le_panneau`) : aucune cellule ne déborde à
  320 px (mesure par `scrollWidth` en plus des boîtes), contraste ≥ 4,5:1
  dans les deux thèmes, aucune opacité. Éprouvé par mutation : retour à la
  ligne supprimé, opacité ajoutée et repeint oublié sont **détectés**.
- **Règle** : aucune entrée n'est ajoutée sans validation d'Antoni
  (`CLAUDE.md`).

### « Ne pas déranger », 2 heures — 27/10/2026

Voulu par Antoni, **une seule durée** : un silence oublié la nuit de la
sortie coûterait plus cher que le confort d'un choix.

- **Où** : bouton « Silence 2 h » dans les réglages des notifications, et
  pastille « 😴 silence jusqu'à HH:MM » (heure de Paris) sous le compteur de
  l'en-tête ; un appui sur la pastille annule.
- **Comment** : le service worker ne lisant pas `localStorage`, le réglage
  est un cache à part, `gta6watch-prefs`, écrit par la page et lu par
  `sw.js`. L'`activate` supprimait tous les caches sauf le sien : il
  épargne maintenant celui-là, sans quoi chaque déploiement aurait effacé
  le silence.
- **Les options** vivent dans `docs/notif-options.js`
  (`optionsNotification`, pure). En silence : `silent`, `renotify` coupé,
  **ni `vibrate` ni `requireInteraction`** (`silent` avec `vibrate` lève une
  `TypeError`). La notification reste **visible**, faute de quoi le
  navigateur révoquerait l'abonnement. Une échéance à plus de deux heures
  est jugée corrompue et ignorée.
- **Tests** (`test_ne_pas_deranger`, 27 contrôles) : la fonction pure à la
  milliseconde de l'échéance ; le vrai `sw.js` exécuté avec un faux
  environnement (activation, push silencieux, expiré, sans réglage, réglage
  illisible) ; la page (écriture, rechargement, annulation, échéance,
  320 px, cible de 44 px). Éprouvé par cinq mutations, **cinq détectées** :
  exemption retirée, `vibrate` ajouté, `<=` à l'échéance, garde de
  corruption retirée, silence non lu par `sw.js`.
- **Non vérifié** : `silent` n'a été lu que dans des extraits de recherche
  (MDN injoignable d'ici), et l'effet de `renotify` combiné à `silent` est
  inconnu. L'essai sur l'Android d'Antoni tranchera ; il faut son accord
  avant d'envoyer un push de test.
- Deux contrôles anciens lisaient le badge et la vibration dans `sw.js` ;
  ils lisent maintenant `notif-options.js` aussi.

### Des vecteurs partagés entre le robot et le mode de secours — 27/10/2026

`nettoie_resume` (Python) et `nettoieResume` (JavaScript) existent en double
et seule leur *présence* était vérifiée. Un fichier, `vecteurs_resume.json`
(16 cas : entités, balises, espaces insécables, titre répété, seuil de 25
caractères à l'unité près, suffixe de média en URL), est maintenant lu par
**les deux suites** : `test_vecteurs_du_resume` dans `test_pipeline.py` et
dans `test_navigateur.py`.

- **Il a trouvé une divergence réelle** : un flux qui échappe son HTML deux
  fois (`&amp;nbsp;`) était décodé deux fois par le robot et une seule par le
  mode de secours, qui affichait `&nbsp;` en toutes lettres. Corrigé côté
  JavaScript par une seconde passe de décodage (cache v59).
- **Éprouvé par mutation, tout détecté** : côté Python, seuil 25→24, regex
  du suffixe sans l'URL, une seule passe de décodage, espaces insécables non
  reconnus ; côté JavaScript, seuil 25→26, seconde passe retirée, regex sans
  l'URL. Deux premiers vecteurs ne distinguaient rien (le résumé portait
  lui-même l'URL) : un cas où le résumé n'a que le titre nu l'a rendu
  discriminant.

### Le temps de chaque source dans `sources_health` — 27/10/2026

Le robot a doublé de durée les 22 et 23/10 (36 s → 70 s) puis est revenu à
36 s le 27, et **on ne pouvait pas dire pourquoi** : aucun temps par source
n'était enregistré. Chaque entrée de `sources_health` porte maintenant
`duree_ms`, et le journal du robot ajoute une ligne « ⏱ les sources les plus
lentes à ce passage ».

- **Ce qui est mesuré** : la requête et la lecture du flux, **sans** la pause
  de politesse qui précède un second flux du même hôte (c'est la durée de la
  source, pas celle de la file où elle attend). Une source reprise coûte ses
  **deux** tentatives. Une source jamais mesurée dit `None`, pas zéro.
- **Ce qui ne l'est pas** : le décodage des liens Google News et la
  récupération des images, qui se font après, par lot et non par source.
- **Poids** : simulé sur le `feed.json` publié (70 sources, durées tirées au
  hasard entre 150 et 9 000 ms) : **+1 111 octets bruts (0,058 %), +245 octets
  gzip (0,045 %)**. Les vraies durées seront mesurées au prochain passage.
- **Une erreur de ma part, corrigée** : `test_fetch_parallele_identique`
  comparait l'état HTTP de chaque source d'égal à égal, et la durée, qui
  change à chaque passage, l'a fait échouer. Le test ignore maintenant ce
  seul champ (c'est une mesure, pas un contenu) et vérifie à part qu'il
  existe partout sur le chemin parallèle. Aucun seuil n'a bougé.
- **Tests** (`test_duree_par_source`) : pause de politesse exclue, reprise
  sommée, `None` conservé. Éprouvé par trois mutations, **trois détectées**
  (pause incluse dans la durée, sommation de la reprise retirée, `None`
  remplacé par zéro). **Ma première version du test ne détectait pas la
  première** : avec deux flux sur un même hôte, `chaines_par_hote` les met
  dans deux files et personne n'attend ; il en faut quatre pour qu'un flux
  attende derrière un autre. Corrigé et rejoué.

### `source_link` : je proposais de le retirer, et j'avais tort — 27/10/2026

Le point 4 de la revue du 24/10 proposait de retirer `source_link` (19 % du
fil brut, 24,7 % servi) parce que **zéro** décodage était évité (950 sur 950
dans `decode-cache.json`). Cette mesure ne regardait que **le robot**. L'app
lit aussi ce champ : `migreLiensDecodes` s'en sert pour déplacer « lu » et
« vu » de l'ancien lien vers le nouveau quand le robot corrige un lien.
Sans lui, les articles corrigés redeviendraient non lus **et** « nouveaux »
d'un coup, comme les 453 de l'incident d'octobre.

Je l'ai vu en cherchant ses lecteurs avant de coder, et j'ai posé la
question à Antoni : **on garde les 7 jours** (`JOURS_SOURCE_LINK_PUBLIE`),
choisis le 06/10 sur mesure. Rien n'a été modifié.

Mesuré le 27/10 sur le `feed.json` publié (3 210 articles), poids gzip selon
la fenêtre : 7 j **530 Ko** (615 articles portent `source_link`), 3 j 450 Ko
(204), 2 j 444 Ko (168), 1 j 429 Ko (91), aucune 410 Ko. Si le poids redevient
un sujet, réduire la fenêtre est le levier, pas supprimer le champ.

### La CI : un job de 10 minutes, trop juste — 27/10/2026

Deux jobs de contrôles sur trois ont été **annulés** le 27/10 avant d'avoir
lancé un test : #205 (installation du navigateur 8 min 27 s, puis 1 min 14 s
pour une suite qui en demande ~1 min 30) et #208 (9 min 38 s sans finir
l'installation). Les deux ont réussi à la relance. Pour #204 la même étape
avait pris 1 min 40 s.

**Ce n'était pas mon code**, et **ce n'est pas le téléchargement de
Chromium** : le journal de #208 montre `apt-get` (`--with-deps`) bloqué sur
le miroir Ubuntu, un paquet de police de 7 Mo mettant plus de 2 minutes à
arriver. Antoni avait choisi un cache du navigateur ; je ne l'ai **pas**
fait, parce qu'il n'aurait pas touché la cause (apt n'est pas mis en cache).
`timeout-minutes` passe de 10 à **20**, et `test_pipeline.py` refuse un
délai inférieur à deux fois la pire installation mesurée (17 minutes).
Éprouvé : remis à 10, le contrôle échoue.

### La mesure d'`og:description` — 27/10/2026

Validée par Antoni (spec : `tasks/spec-og-description.md`). 85,5 % des
résumés sont vides, donc le bouton d'aperçu n'existe que sur 14,5 % des
cartes ; on ne décide **rien** avant d'avoir le chiffre.

- **Ce que fait le robot** : (1) quand il lit déjà une page pour y chercher
  une image, il note si elle porte une description, **sans requête de plus** ;
  (2) il lit en plus **au plus 8 pages par passage** d'articles sans résumé
  qui ont déjà une image (`PLAFOND_ECHANTILLON_DESCRIPTION`), avec le même
  `User-Agent` et le même délai de 8 s. Un article dont la page a déjà été
  lue n'est jamais relu.
- **Ce qu'il ne fait pas** : aucun texte conservé, aucun champ ajouté à
  `feed.json`, aucun extrait dans le journal. Seulement des comptes et des
  longueurs, par source : présente, absente, refusée.
- **Où lire** : le journal du passage porte une ligne
  `[og:description] mesure — N page(s)…` puis une ligne JSON
  `[og:description] {"par_source": …, "total": …}`. Après 24 passages, on
  additionne ces lignes (`mcp__github__get_job_logs` sur les passages du
  robot) : part de pages avec description, par source, et longueur médiane.
- **Ce que la mesure ne dit pas** : combien de sites de presse refusent le
  robot. Le proxy du conteneur bloque la plupart d'entre eux, seule la CI le
  montrera.
- **Tests** (`test_mesure_og_description`, 13 contrôles) : l'ordre de repli
  des balises, zéro requête de plus pour une page déjà lue, le plafond de 8
  sur 12 candidates, le saut des pages déjà lues, le rapport par source, un
  extrait de page absent du journal. Éprouvé par mutation, **tout détecté** :
  repli retiré, mesure retirée de `fetch_og_image`, note du refus retirée
  (le test plante), plafond retiré, garde « jamais deux fois » retiré,
  rapport qui compte aussi les articles avec résumé.
- **Deux erreurs de ma part, corrigées** : mon premier jeu de tests laissait
  passer trois de ces mutations (le garde « déjà lue » n'était jamais
  atteint, aucun article avec résumé n'avait de page mesurée), et les
  contrôles écrits sous `redirect_stdout` partaient dans le tampon au lieu
  du terminal. Les contrôles se font maintenant après la redirection.

### Simulation de la nuit du 19/11 — 27/10/2026

Rejouée dans un navigateur à 390 px, horloge posée à 23:59:45 Paris le
18/11, puis +20 s, +30 min et +12 h. Résultat : à 00:00:05 le panneau dit
« Depuis la sortie » (6 s), la barre « Sorti », la ligne des dodos a disparu,
l'agenda montre « Hier » en gris pour le 18/11, aucune erreur JavaScript.

**Ce que la simulation a montré** : le 18/11, les trois entrées de l'agenda
portent « à revérifier » (vérifiées le 27/10, soit plus de 14 jours). C'est le
comportement voulu, mais il faut donc **revérifier les dates avant la sortie** ;
c'est noté dans `RESTE-A-FAIRE.md`. La liste de la répétition du 10/11 est
dans `tasks/repetition-10-11.md`.

### L'agenda passe à quatre dates — 27/10/2026

Antoni a confirmé les trois dates après une vérification dans le fil (12/11 :
21 articles, 18/11 : 24, aucun démenti, **aucune source Rockstar** : elles
restent « selon la presse ») et a validé une quatrième : le **9/11, résultats
trimestriels de Take-Two**, la dernière publication avant la sortie. Source :
GTA BOOM (14/10), 3 titres dans le fil dont un en français. C'est la plus
fragile des quatre : une seule source principale est lue.

- **Affichage** mesuré à 320 et 390 px : quatre lignes, aucun débordement,
  aucune erreur JavaScript.
- **Confirmation d'aujourd'hui** : les entrées portaient déjà `verifie_le`
  au 27/10, donc rien ne change. **Ce qui compte, c'est la prochaine** : une
  date vérifiée le 10/11 reste valable jusqu'au 24/11. Les reconfirmer à la
  répétition du 10/11, sinon « à revérifier » dès le 11/11. Un rappel est
  programmé le 10/11 à 9 h (Paris).

### Retour à l'ancien titre — 28/10/2026

Antoni a demandé de **revenir à l'ancien style** de « GTA6_WATCH » (JetBrains
Mono 800, 20 px, « _WATCH » en couleur d'accent) le lendemain de la mise en
ligne du titre en dégradé (#213). Le retour est un `git revert` de ce lot : le
titre, ses jetons `--brand-*`, ses deux contrôles (`test_titre_en_degrade` et
son garde statique) et la lecture des dégradés dans le balayage de contraste
disparaissent ensemble, puisque ce dernier n'existait que pour lui. Le cache du
service worker passe à v61 pour que les téléphones rechargent la page.

**Ce que ce lot a appris, au cas où on y reviendrait** (le détail complet est
dans l'historique git, commit « Le titre de l'entête en coucher de soleil ») :
- le gras italique en capitales est bien plus large que l'ancien titre : même à
  20 px il dépassait la place laissée par le badge « Backend GitHub » à 340 px ;
- `background-clip:text` ne peint que dans la boîte (le dernier « H » penchait
  dehors), et `color:transparent` sans lui efface le texte ;
- le balayage de contraste lisait ce texte à 1,00:1 : il faut juger la plus
  faible des teintes du dégradé, jamais baisser le seuil ;
- mes mesures de taille avaient oublié le badge Backend, qui est l'état réel.

### Le compte à rebours, plus flashy — 28/10/2026

« Pas assez flashy » (Antoni). Trois palettes montrées en maquette, **Feu**
choisie, avec les mêmes teintes pour les gros chiffres du panneau.

- **Sombre** : jaune vif `#ffc400`, orange vif `#ff7a00`, rouge vif `#ff2b2b`
  (contrastes 11,49 / 7,02 / 4,92:1 sur la carte, contre 8,51 / 7,93 / 5,61
  avant), gras 800 à tous les paliers et **halo lumineux**.
- **Clair** : teintes plus foncées, **sans halo** (`#8a5a00`, `#b34700`,
  `#c01010` : 5,93 / 5,50 / 6,32:1 sur blanc). Une teinte vive sur blanc
  tombe sous 4,5:1 et un halo y salit le texte : le clair sera donc moins
  éclatant, c'est la limite du contraste.
- **La taille ne bouge pas** : le texte fait déjà 142 px à 12 px sur 156 px
  disponibles à 340 px, avec le badge Backend.
- **Tests** (`test_compte_a_rebours_flashy`, 66 contrôles) : les trois paliers,
  les deux thèmes, 340 et 390 px, avec l'horloge posée ; contraste 4,5:1 sur le
  vrai fond, gras 800, halo en sombre et pas en clair, même teinte dans le
  panneau. Rejoué contre l'ancien code, il **échoue 14 fois** (halo, poids).

**Trouvé en mesurant, et qui existait déjà** (le même résultat avant mon
changement, vérifié sur le code d'avant) : à **340 px**, dès le palier
« 1 à 7 jours » (le texte « Sortie dans 4j 12h 59m » fait 164 px pour 156
disponibles), l'entête passe sur **deux lignes** (195 px de haut au lieu de
143). Pour le **dernier jour**, le texte « C'EST BIENTÔT — 7h 59m 59s » fait
226 px : l'entête passe sur deux lignes **même à 390 px** (198 px). Ce n'est pas
le vide signalé le 23/09 pour le palier courant, mais c'est ce que verra
l'écran le jour de la sortie. Aucun correctif sans l'avis d'Antoni.

### Le compte à rebours en fluo — 28/10/2026

Le lendemain de la palette « Feu », Antoni a préféré des **couleurs fluo**.
Trois palettes en maquette, **« Chaud »** choisie : jaune fluo `#f7ff00`
(7 à 30 jours), orange fluo `#ff8a00` (1 à 7 jours), rose vif `#ff2fa8` (dernier
jour). Mêmes teintes dans les deux thèmes ; ce qui change, c'est le traitement.

- **Sombre** : le texte est fluo, avec un halo. Sur la carte : 16,83 / 7,77 /
  5,44:1.
- **Clair** : un texte fluo sur blanc est illisible (le jaune tombe à 1,1:1), donc
  le compteur devient un **surligneur** : fond fluo, texte foncé `#10222f`
  (14,91 / 6,88 / 4,82:1). Contour par `outline`, qui déborde de 3 px **sans
  rien pousser** : la largeur de l'entête ne change pas. Dans le panneau, des
  pastilles séparées par une marge (sans contour, collées elles fusionnaient en
  une barre sur ma première capture).
- **Une correction faite avant d'écrire** : le rose de la maquette, `#ff1493`,
  donnait **4,47:1** en surligneur, juste sous le seuil. Éclairci à `#ff2fa8`.
- **Tests** (`test_compte_a_rebours_flashy`, 84 contrôles) : la teinte est fluo
  (un canal à fond, un autre presque éteint), texte fluo et halo en sombre,
  surligneur et contraste en clair, même teinte dans le panneau, et **même largeur
  de compteur dans les deux thèmes**. Éprouvé par mutation, **quatre détectées** :
  l'ancien rose, une teinte ambre non fluo, un halo retiré, un `padding` à la
  place de l'`outline` (le compteur grossissait de 12 px).
- **Un contrôle existant adapté, pas assoupli** : `test_panneau_du_compteur`
  lisait la couleur du TEXTE des gros chiffres et a échoué (texte foncé) ; en
  clair la teinte du palier est maintenant le FOND du chiffre, il lit donc le
  fond quand il y en a un. Il garde sa comparaison au jeton, et il a bien échoué
  tant que le fond n'était pas lu.
- Le défaut de largeur du dernier jour, déjà noté plus haut, reste entier :
  `RESTE-A-FAIRE.md`.

### L'abonnement push meurt tout seul : de quoi le diagnostiquer — 29/10/2026

Antoni : « PUSH_SUBSCRIPTIONS saute tout le temps, je dois chaque fois changer
le secret ». Ce que les journaux du robot disent (lus le 28/10) :

- le **27/10 à 13 h 03** (Paris), `[push] 1/1 notification(s) envoyée(s)` ;
- le **28/10 à 22 h 03 puis 23 h 03**, `abonnement #1 expiré (HTTP 410)`, **y
  compris après** qu'Antoni a dit avoir réabonné : le secret lu par le robot
  était donc encore l'ancien, ou le nouveau n'est pas arrivé dans le secret.

Antoni dit n'avoir ni réinstallé l'app, ni vidé les données de Chrome entre
les deux : l'abonnement meurt **seul**. Je n'ai **pas** pu en trouver la cause
d'ici (le conteneur ne peut pas recevoir de vrai push : la notification n'y
est pas affichable, ni avec le service worker actuel ni avec celui d'avant le
silence, ce qui écarte au moins mon lot « ne pas déranger » comme coupable
évident ; la fonction `push` de `sw.js`, exécutée en environnement simulé,
appelle bien `showNotification`).

**Ce que le robot écrit maintenant**, pour chaque abonnement à chaque envoi :

```
[push] abonnement #1 : empreinte 40c94227 · hôte fcm.googleapis.com · expiration aucune
```

- l'**empreinte** (8 caractères d'un SHA-256 de l'endpoint) reconnaît le même
  abonnement d'un passage à l'autre **sans révéler l'endpoint** (c'est un
  secret, et le journal d'un dépôt public est public) ;
- l'**hôte** du service de push reste en clair, comme dans le masquage
  existant ;
- l'**`expirationTime`**, quand le navigateur en fournit une, est une date et
  non un secret : si elle existe, c'est la cause de la mort ;
- sur une 404/410, le **corps de la réponse** du service de push (« NotRegistered »,
  « expired »…), masqué **avant** d'être tronqué à 120 caractères, car couper un
  endpoint en deux avant le masquage en laisserait un morceau en clair.

**Comment lire le résultat** : la prochaine fois qu'Antoni réabonne et met à
jour le secret, noter l'empreinte du premier envoi réussi, puis la retrouver
dans les passages suivants. Si la même empreinte passe en 410 au bout de N
heures, **le navigateur ou le service de push tue l'abonnement** (la cause est
alors le téléphone, pas le dépôt) ; si l'empreinte change sans réabonnement, le
secret n'est pas ce qu'on croit.

- **Tests** (`test_push_empreinte_abonnement`, 11 contrôles) : empreinte stable,
  différente d'un abonnement à l'autre, sans jeton ni chemin, hôte lisible,
  date d'expiration reproduite telle quelle, abonnement mal formé sans plantage,
  et de bout en bout une 410 dont le corps répète l'endpoint ne le laisse jamais
  dans le journal. Éprouvé par mutation : empreinte = endpoint, corps non masqué,
  expiration ignorée, **détectés** ; ma première version du test ne détectait pas
  le corps non masqué (l'endpoint tombait au-delà des 120 caractères).
- **Ce qui reste manuel** : le secret `PUSH_SUBSCRIPTIONS`. L'automatiser demande
  un jeton GitHub avec le droit d'écrire les secrets, rangé lui-même dans un
  secret : proposé à Antoni, **pas fait**.

### Un ruleset qui bloquait le robot, et le premier abonnement suivi — 29/10/2026

Le 29/10 à 09:23 (Paris), une règle de dépôt « Protection de main » a été créée
(exiger une pull request, interdire force-push et suppression, **deux contrôles
requis nommés `test` et `e2e`**, liste de contournement **vide**). Elle est
restée active quelques minutes, le temps d'un passage **manuel** du robot qui a
échoué à la publication (« GH013 : Changes must be made through a pull request »,
cinq tentatives rejetées) : le robot pousse **directement** sur `main`, c'est sa
conception. Aucun passage horaire n'est tombé dans la fenêtre. Antoni a supprimé
le ruleset ; le passage relancé juste après a publié (commit « Mise à jour
automatique des flux », 08:29 UTC).

Deux leçons, à garder si une protection de branche revient :
- tant que le robot pousse sur `main`, **« exiger une pull request » le bloque**,
  quel que soit le reste ; les protections qui lui laissent la voie sont
  « interdire la suppression » et « interdire le force-push » ;
- les contrôles requis doivent porter les **vrais noms** de ce dépôt (`controles`),
  sinon plus aucune PR ne peut être fusionnée.

**Premier abonnement suivi** (diagnostic de #216) : le passage de 09:29 (Paris, UTC+1) a
envoyé « 1/1 notification » avec `empreinte 42310181 · hôte jmt17.google.com ·
expiration aucune`. L'hôte du service de push n'est donc pas `fcm.googleapis.com`
(celui que citent les tests) mais un hôte en `google.com` : **je n'ai pas vérifié**
que le masquage d'endpoints le traite comme les autres ; il masque le chemin quel
que soit l'hôte (voir `test_push_masquage_endpoint`), mais aucun test n'utilise cet
hôte précis. **À suivre** : si `42310181` finit en 410, l'heure
du dernier envoi réussi donne la durée de vie de l'abonnement.

### L'abonnement push est mort en moins de 35 minutes : le téléphone tient un journal — 29/10/2026

Le robot a confirmé la mort de l'abonnement `42310181` : envoi accepté (1/1) au
passage de 08:27 UTC (09:27 Paris), puis **HTTP 410** au passage de 09:00 UTC
(10:00 Paris), avec la réponse de Google « push subscription has unsubscribed or
expired ». Même empreinte des deux côtés, donc ce n'est pas un remplacement :
c'est le même abonnement, fermé côté téléphone en moins de 35 minutes, alors qu'il
avait tenu environ 33 heures la fois précédente. Antoni n'avait rien touché (réponse
« Rien du tout »), et ouvre l'app par l'icône de l'écran d'accueil.

Le robot sait *quand* Google répond 410, pas ce que le téléphone a vu. D'où un
**journal de diagnostic** (choisi par Antoni parmi trois suites), 40 lignes au plus,
dans le cache `gta6watch-prefs` (adresse `./prefs/trace`), qui survit aux
déploiements comme le réglage du silence :
- **le service worker** note « push reçu (permission …) », puis « push affiché »
  ou « push NON affiché : <cause> » (l'échec est relancé, jamais avalé), et le
  signalement `pushsubscriptionchange` quand le navigateur l'envoie. Un push reçu
  mais pas affiché fait révoquer l'abonnement par le navigateur : c'est la seule
  cause que ce journal puisse prouver ou écarter ;
- **la page** note à chaque ouverture si l'abonnement est présent (avec la **même
  empreinte que le robot**, huit caractères d'un SHA-256 de l'endpoint) ou
  « ABSENT », et la permission. Une ligne identique à la précédente n'est pas
  répétée ;
- le journal s'affiche dans Réglages → onglet Avancé → Notifications (« Journal de diagnostic du
  push », avec « Copier le journal »), à l'heure de Paris.

**Garde-fous éprouvés** (`test_journal_push`, `test_journal_push_sans_secret`) : un
journal impossible à écrire n'empêche pas la notification de s'afficher ; l'endpoint
n'est écrit nulle part ; l'empreinte de la page est égale à celle de `hashlib`.
Le nom du cache du service worker passe à `v64`.

**Ce que je ne peux pas dire** : si Chrome sur le téléphone enregistrera quelque
chose avant la mort. Un abonnement survit à la mise à jour du service worker : il
suffit d'**ouvrir l'app une fois après le déploiement** pour que le journal se mette
à noter, sans rien recoller dans le secret. Ce qui précède l'ouverture n'est pas vu.

### Le journal était invisible : mon erreur — 29/10/2026

Antoni a ouvert l'app après le déploiement de #218 et n'a pas trouvé le journal.
La cause est la mienne : je l'avais posé dans un `<details>` portant la classe
`bloc-replie`, qui fait `display:none` (c'est le JavaScript qui la rouvre pour les
blocs qu'il pilote, et il ne pilote pas celui-là). Mon test lisait la *valeur* du
champ, jamais sa *visibilité* : il passait sur un bloc que personne ne pouvait ouvrir.
Je lui avais en plus donné un mauvais chemin (« Réglages → Notifications ») : le
groupe est dans l'onglet **Avancé**.

Corrigé : plus de classe `bloc-replie`, et un titre de 44 px (le `<summary>` par
défaut en faisait 18, mesuré). Le contrôle mesure désormais la boîte du titre, son
ouverture, le texte et le bouton « Copier », à 320 px, en passant par
`openSettings()` puis l'onglet Avancé ; rejoué contre l'ancien code (classe remise), il
échoue (`none, 0 x 0`). Cache du service worker : `v65`.

### Une erreur d'heure de ma part : Paris est à UTC+1 depuis le 25/10 — 29/10/2026

Antoni l'a rappelé : on est passé à l'heure d'hiver. J'ai converti plusieurs heures
de ce jour avec UTC+2 (heure d'été) au lieu de UTC+1, et écrit des heures fausses
dans le README, dans RESTE-A-FAIRE et dans le message du commit de #218 (qui ne se
corrige plus : « 10:29 → 11:02 Paris » y est faux). Les heures justes : dernier envoi
réussi de `42310181` à **09:29** Paris, premier 410 à **10:00** Paris (passage de
09:00 UTC). La durée de vie (moins de 35 minutes) ne change pas, c'est un écart, pas
une erreur de mesure. Le journal du téléphone, lui, écrit ses heures avec le fuseau
`Europe/Paris` et n'était pas concerné.

### Le journal a parlé : l'abonnement disparaît du téléphone, sans signal — 29/10/2026

Troisième abonnement, `052d3adf` (hôte `jmt17.google.com`). Journal copié par Antoni :
présent à 10:36:40, push reçu et affiché à 11:06:00 (envoyé à 11:03:17, soit 2 min 43 s
de délai), présent à 11:17:06, push reçu et affiché à 12:03:32-33, présent à 12:03:37,
puis **ABSENT à 13:04:08**, permission toujours « granted ». Le robot avait reçu un
**HTTP 410** à 13:03:43 pour le même abonnement : Google le tenait déjà pour désinscrit
avant qu'Antoni n'ouvre l'app. Heures de Paris.

Ce que ça établit, et seulement ça :
- le service worker a reçu et **affiché** chaque push qui lui est parvenu : le défaut
  « push reçu mais pas affiché », qui fait révoquer l'abonnement, est écarté pour ces
  deux envois ;
- l'abonnement a disparu entre 12:03:37 et 13:03:43, sans `pushsubscriptionchange`
  noté par le service worker et sans que l'app (qui ne désabonne que sur « Désactiver »)
  n'y soit pour rien ;
- la permission de notification n'a pas bougé.

Ce que ça n'établit pas : **la cause**. Le téléphone est un Samsung dont la batterie de
Chrome est en « Optimisée » ; c'est une piste, pas une preuve. Antoni a demandé
l'automatisation du secret : voir `tasks/spec-abonnement-auto.md`, qui propose, avec ses
risques, sans rien coder. Elle ne guérit pas la mort de l'abonnement.

### Notification Discord : six améliorations proposées, rien de codé — 29/10/2026

À la demande d'Antoni, sept idées ont été dessinées (maquettes à partir du vrai fil),
puis réduites à six par son choix. La spec groupée et son visuel final sont dans
`tasks/spec-discord-notification.md`. Mesures qui la fondent : 87 % des 300 articles
récents ont une image, tous en https ; les lignes du récapitulatif font 200 caractères
en médiane et dix lignes au pire 3 195 ; les passages du 29/10 en comptaient 9 à 31 pour
cinq lignes affichées. **Constat inattendu** : les « sources » de l'actu majeure sont des
flux, pas des médias, et 90 des 93 articles à trois sources ou plus en ont moins de trois
hors Google News. Le seuil de l'actu majeure est donc à mesurer avant de nommer les
sources ; la spec le pose comme question distincte.

Les annonces officielles s'ajoutent à la même spec, par choix d'Antoni. Mesures : 85
officiels, dont **32 sont des produits de la boutique** (28 le seul 08/10) ; 77 ont une
image ; 30 portent un identifiant d'article du Newswire, et **10 des 14 identifiants
existent en anglais et en français**, donc des alertes en double. Le retard réel
(publication contre alerte) n'est pas mesuré : la spec le propose d'abord.

Mise à jour du 29/10/2026 : « 5 liens max par notification, plus un compteur, quelle que
soit la catégorie ». Le récapitulatif reste à 5 lignes (idée 4 retirée). Les annonces
officielles d'un même passage tiennent dans **un seul message** de 5 liens au plus et d'un
compteur, au lieu de 10 alertes séparées puis une carte : la rafale du 08/10 (32 officiels)
donnerait 1 message au lieu de 11. **Erreur de ma part, corrigée** : j'avais d'abord compris
« 5 messages puis une carte de 5 liens ». Point d'attention mesuré : 28 des 32 officiels de ce
jour étaient des produits de la boutique ; l'ordre retenu (annonces d'abord) évite que les 4
vraies annonces (rangs 27 à 32 par date décroissante) se retrouvent cachées dans le compteur.

RockstarMag s'ajoute à la même spec (29/10/2026). Mesures : 130 articles sur 3 300, 54
jours, médiane de 2 par jour (au plus 14), 44 % de vidéos YouTube, 130 sur 130 avec image,
100 sur 130 avec résumé, mais 3 des 4 articles du 29/10 arrivés par Google News n'en
avaient pas. Choix d'Antoni : une carte séparée, 🎬 pour les vidéos, un extrait, silence
la nuit.

**Plus aucune image dans les notifications** (29/10/2026, au soir, demande d'Antoni) : ni grande
image ni vignette, sur Discord comme sur le push ; l'icône et le badge de l'app dans le push
restent. Ce choix annule celui de l'après-midi (« une grande image partout »). Spec et visuels
refaits sans image.

### Notification Discord « ultime » : un message par passage, à sections — 29/10/2026

Sur demande d'Antoni (« les meilleures notifications possibles avec ce que propose Discord »),
la spec est réécrite autour d'**un seul message par passage** : une ligne d'aperçu, un nom
d'expéditeur selon la catégorie, des sections colorées (officiel, actu majeure, RockstarMag,
autres), des temps relatifs et un compte à rebours que Discord recalcule, un tableau du jour
modifié en place, un bilan du soir dans un fil de forum. Choix d'Antoni : rien de silencieux, un
seul salon, un récapitulatif à l'heure. **Garde-fou mesuré** : quatre sections de cinq lignes au
pire font 6 860 caractères pour 6 000 permis ; la spec prévoit la coupe. Boutons, modification
en place et fil de forum sont à vérifier par un premier envoi réel.

Ajouts du 29/10/2026 à la spec Discord : des jalons du compte à rebours, un bilan de la semaine et une
alerte de report limitée aux articles officiels. **Mesure** : 39 titres sur 3 300 contiennent un mot de
report ou de retard, presque tous des démentis ou d'autres jeux, et aucun n'est officiel ; avec le motif
restreint (sans l'anglais « report »), 0 officiel sur 85.

### Lot 1 de la notification Discord : deux mesures, sans effet sur ce qui part — 29/10/2026

Premier lot de code de la spec `tasks/spec-discord-notification.md`, choisi par Antoni : **mesurer avant de
changer quoi que ce soit.** Deux lignes de journal par passage, et un script.

**Le retard des annonces officielles.** Pour chaque annonce, le journal du robot écrit
`[officiel] retard : 54 min (publication 14:08, envoi 15:03)`, en minutes et en heures de Paris, **sans
titre ni lien** (le journal d'un dépôt public est public). Trois cas sont rangés à part et non comptés :
une date « première vue » (le robot en pose une quand le flux n'en donne pas, et elle porte des
microsecondes : un retard calculé dessus vaudrait toujours zéro), une date dans le futur, et un article
arrivé par Google News (« via agrégateur »). Écart avec la spec : j'y avais écrit « sans retard calculé »
pour Google News ; je le **calcule** et je l'étiquette, ce qui permet de comparer les deux populations.
**À relire après dix alertes**, pas avant.

**Les sites derrière une actu majeure.** `python3 mesure_actu_majeure.py` (lecture seule) et une ligne par
actu majeure dans le journal : `[majeur] 3 flux : 3 site(s) distinct(s), 0 lien(s) non décodé(s)`.
**Mesuré le 29/10/2026 sur les 93 articles à trois flux ou plus** (sur 3 300) : 30 reposent sur 1 site, 24
sur 2, 29 sur 3, 9 sur 4 et 1 sur 6 ; **39 sur 93 ont au moins trois sites distincts (42 %)**, 49 au mieux
(53 %) si les 15 articles qui ont un lien resté sur Google News cachaient un site de plus. Le seuil de
l'actu majeure (trois flux) laisse donc passer **de 44 à 54 articles sur 93 qui ne reposent pas sur trois
sites**. Le compte par nom de flux sous-estimait (3 sur 93, puis 9 avec le suffixe du titre) : le robot
décode les liens Google News jusqu'à l'adresse de l'éditeur (57 liens principaux sur 57), et c'est le
domaine du lien qui sert de repère. Limite : un site qui n'est pas une rédaction (une page de jeu, un
annonceur) compte quand même, et deux éditions régionales d'un média sont ramenées à un seul site.
Rien n'est décidé : le seuil est à trancher par Antoni.

**Contrôles** (`test_mesure_retard_officiel`, `test_mesure_actu_majeure`, 28 vérifications) : heures de
Paris des deux côtés du changement d'heure, date première vue, futur toléré, étiquette agrégateur,
absence de titre et de lien dans le journal, bout en bout par `discord_notify.main`, le script ne
modifie pas son fichier. **Douze mutations rejouées, douze détectées** : date première vue ignorée, UTC à
la place de Paris, titre dans la ligne, étiquette oubliée, futur sans tolérance, jour omis, journal
absent de `discord_notify`, régions non fusionnées, seuil ignoré, titre dans la mesure majeure, script
qui écrit.


### Lot 2 de la notification Discord : les jalons du compte à rebours et l'alerte de report — 29/10/2026

Deuxième lot de la spec `tasks/spec-discord-notification.md`. Deux messages nouveaux, **sans image**, qui
n'existaient pas.

**Les jalons.** Un message par étape du compte à rebours : **J-14, J-7, J-3, J-1** (9 h, heure de Paris,
le jour civil), **H-12, H-1**, puis « **GTA VI est sorti** » à minuit. Le calendrier se déduit de
`SORTIE_GTA6` (rien n'est recopié). Chaque jalon part **une seule fois** : `jalons_envoyes` vit dans
`feed.json` et `merge_feed.py` en fait l'**union** après un conflit de push (garder un seul côté ferait
repartir un jalon). Un jalon manqué de plus de **90 minutes** ne part pas ; « sorti » est rattrapé jusqu'à
24 h ; passé la sortie, ni H-1 ni J-1 ne repartent. Le message affiche la date en balise Discord
(`<t:…:F>` et `<t:…:R>`) : le « dans 14 jours » **reste juste** sans nouveau message. Il résume ce qui
s'est passé depuis le jalon précédent (7 jours pour le premier) : nombre d'articles, officiels Rockstar,
sujets les plus repris. La barre prend la couleur du palier du compteur de l'app (rose < 24 h, orange <
7 j, jaune < 30 j, bleu sinon). Le jalon part **même pendant la pause nocturne**.

**L'alerte de report.** Rouge, **officiels seulement**, envoyée **avant** les autres annonces et en pause
nocturne. Mesuré le 29/10/2026 : 39 titres du fil contiennent un mot de report ou de retard, presque tous
des démentis, **aucun officiel** ; le détecteur ne regarde donc que les officiels et exclut l'anglais
« report(s) » (« Reports Results »). Il ne remplace pas l'annonce normale, il la précède.

**Mes erreurs de test, corrigées avant commit** : j'avais attendu qu'un H-1 manqué d'une demi-heure ne
reparte pas — il est dans la tolérance de 90 minutes, donc rattrapé, c'est voulu ; et j'avais appelé une
fonction de fusion qui n'existe pas (`merge_feeds`).

**Contrôles** (`test_jalons_du_compte_a_rebours`, `test_couleur_du_compteur`, `test_alerte_report_officielle`) :
calendrier, tolérance des deux côtés, déjà-envoyé, après-sortie, état assaini, résumé, union à la fusion,
message, bout en bout par `discord_notify.main`, workflow, seuils et couleurs **lus dans la page** (pile
24 h, 7 j, 30 j). **Treize mutations rejouées, treize détectées** : tolérance élargie, règle d'après-sortie retirée, « déjà annoncé » ignoré, seuil du compteur décalé, union des jalons cassée, couleur du report, état non écrit dans `feed.json`, fichier de jalons non lu, mot « delay » retiré, « repouss », « postpon », filtre « officiel » retiré, et la couleur. Une mutation était un faux test de ma part (un `sed` qui ne trouvait pas son motif : 0 échec = rien muté) ; je l'ai refaite sur le vrai motif.

### Lot 3 de la notification Discord : un seul message, à sections — 29/10/2026

Troisième lot de `tasks/spec-discord-notification.md`. **Ce que reçoit Antoni change** : à chaque passage,
**un seul message** au lieu d'une alerte par annonce officielle plus un récapitulatif.

- **Expéditeur** (`username`, sans avatar) : « ⭐ Rockstar » s'il y a une annonce officielle, sinon
  « 🚨 Actu majeure » (un article majeur à citer, ou un sommet à trois flux ou plus), sinon « 🎮 GTA6_WATCH ».
- **Ligne d'aperçu** (`content`) : le texte du titre du push (`libelle_recap_depuis_comptes`, écrit une
  fois). La nuit : « ⭐ N annonce(s) officielle(s) Rockstar » (`libelle_officiels`).
- **Sections**, une carte chacune, vide = absente : « ⭐ Officiel · N » (orange), « 🚨 Actu majeure · N »
  (rouge), « 🎮 Les autres · N » (couleur du palier du compteur). **Cinq liens au plus**, puis « + N autres
  dans l'app » : le N est juste, le titre porte le total.
- **Pied** de la dernière carte : « ⏳ Sortie » + balise de temps Discord qui se recalcule seule, puis le lien
  vers l'app ; après la sortie « Sorti » avec la même balise.
- **Garde-fou des 6 000 caractères** : coupe d'abord « Les autres », puis l'actu majeure, **jamais** une annonce
  officielle ; on s'arrête à 5 800. Le total du titre ne bouge pas, le « + N » grossit.
- **La nuit** : seule la section ⭐ part, seule dans son message. ~~**Après la sortie** : « Les autres » n'en fait
  plus partie…~~ **Corrigé le 03/11/2026** (voir « Les messages ordinaires restent après la sortie »).
- **Rien à citer** (aperçus absents) : le message garde la ligne d'aperçu et une carte avec le lien, comme
  l'ancien corps.

**Ce qui change côté robot.** `apercus_recap` garde désormais **cinq aperçus par section** et non cinq en tout
(sinon cinq articles récents auraient chassé l'actu majeure) ; mesuré le 29/10/2026 sur le fil réel : 9 aperçus
= 2 729 octets, soit environ 300 octets pièce, donc **au plus ~4,5 Ko** à quinze, stockés seulement de 0 h à
5 h et retirés du fichier allégé que l'app télécharge. Le compteur `majeurs` s'ajoute à `attente_recap` (fusion :
le plus élevé l'emporte) et dans le fichier de totaux.

**Écarts avec la spec, dits :**
1. La spec voulait que `NOTIFS_OFFICIELLES_MAX` (10, choisi par Antoni le 13/10 pour le push) devienne le
   nombre de liens de la section. Je ne l'ai **pas** touché : la section a ses cinq liens
   (`LIGNES_PAR_SECTION`), et le push garde ses dix tant qu'il est éteint. À trancher si tu veux un seul réglage.
2. La **ligne de détail** (🇫🇷 / 🇬🇧, nombre de médias) n'est pas écrite : elle demande des compteurs de langue
   et de médias que le robot ne garde pas encore. Elle viendra avec le tableau du jour.
3. Les annonces officielles ne sont plus des cartes séparées avec « Ouvrir dans GTA6_WATCH » : elles sont
   dans la section ⭐ (type, heure, ordre annonces/boutique et fusion EN/FR : lot suivant). Les alertes de
   source, de report et les jalons restent des messages à part, comme la spec le prévoit.

**Contrôles** (`test_message_a_sections`, 37 vérifications, plus les anciens tests réécrits : rafale, plafond,
récapitulatif détaillé, nuit entière) : forme du message, ordre et couleurs des sections, un article dans une seule
section, cinq liens et « + N » exact pour 1, 5, 6, 11 et 32 articles, pied avant et après la sortie, coupe sous
6 000 caractères avec officiel intact et ordre de coupe, nuit, enveloppe d'un embed seul, compteurs du robot et
fusion.

**Quinze mutations rejouées, quinze détectées** : six liens par section, garde-fou relevé, ordre de coupe
inversé, coupe dans l'officiel, officiel non reconnu, expéditeur, balise remplacée par un nombre, « Les autres »
après la sortie, compteur `majeurs` non cumulé ou hors fusion, embed toujours enveloppé, nuit muette, aperçu non
borné, plafond par section levé, `APERCU_RECAP_MAX` changé. **Ma première série était fausse** : mon dossier de
copie omettait `corpus_fusion.json`, la suite plantait sans écrire « ÉCHEC » et je lisais « 0 échec ». Je compte
désormais aussi les plantages, et le plafond « cinq » était d'abord masqué par un test à huit articles (sous le
seuil) : je l'ai remonté à soixante.

### Lot 4 de la notification Discord : le détail des annonces officielles — 03/11/2026

Quatrième lot de `tasks/spec-discord-notification.md`. La section « ⭐ Officiel » du message ne cite plus
seulement un titre : chaque annonce tient sur **deux lignes**.

```
📰 [L'album arrive](<lien FR>) · [EN](<lien EN>)
*Newswire · <il y a 12 minutes> · 12:50*
```

- **Le type** se lit sur le **domaine du lien**, jamais sur le nom du flux : 📰 Newswire, 🎬 Vidéo (YouTube et
  les pages `/videos/` du site), 🛠 Assistance, 📈 Investisseurs Take-Two, 🛍 Boutique, ⭐ pour tout autre
  domaine ou un lien illisible. Mesuré le 03/11/2026 sur les 86 officiels du fil : 23 produits de boutique
  (+ 7 en français, + 3 pages de boutique), 16 Newswire en anglais, 15 en français, 8 pages `/VI`, 5 YouTube,
  4 + 1 pages d'assistance, 3 vidéos du site, 1 communiqué Take-Two.
  *Écart avec la spec* : elle ne citait que YouTube pour 🎬 ; j'y ai ajouté les 3 pages `/videos/` de
  rockstargames.com, qui sont des vidéos.
- **L'heure** : balise de temps Discord (« il y a 12 minutes », recalculée à l'affichage) et heure exacte de
  Paris. Elle n'est écrite **que si la date est une vraie date de publication** (pas la date « première vue »
  posée par le robot, pas le futur) : une heure inventée serait pire que pas d'heure. L'heure est en italique et
  non en « texte gris » (`-#`) : je ne sais pas si Discord rend ce style dans une carte, l'envoi TEST le dira.
- **L'ordre** : les annonces d'abord, la boutique ensuite, chacune par date décroissante. La boutique garde la
  catégorie « officiel ».
- **La fusion EN/FR** : deux articles du même passage qui portent le **même identifiant du Newswire** n'occupent
  qu'une ligne, au **titre français**, avec le lien de l'autre langue. Sans identifiant, jamais de fusion. La
  section et le titre de la nuit comptent les **annonces** : une paire FR/EN en fait une. Sur tout le fil
  (pas sur un passage), mesuré le 03/11/2026 : 86 officiels donnent 70 annonces une fois fusionnés.

**Un contrôle fragile trouvé en route.** À la reprise du 03/11, `test_un_passage_complet_du_robot` était déjà
rouge sur `main` sans qu'aucune ligne n'ait changé : il semait un incident de source daté du 01/10/2026 et le
robot élague le journal à 30 jours (`INCIDENTS_JOURS`) avec l'horloge réelle. Il a donc cessé de passer le
31/10. Je l'ai corrigé en datant l'incident de deux jours avant l'horloge réelle, sans toucher au seuil.

**Contrôles** (`test_detail_des_officiels`, 35 vérifications) : un type par famille de lien et les pièges
(domaine qui commence comme la boutique, lien absent), identifiant FR/EN, fusion dans les deux ordres d'arrivée,
non-fusion, tri annonces/boutique, heure absente (première vue, futur), heures de Paris des deux côtés du
changement d'heure, forme des deux lignes, Markdown échappé, compte de la section et du titre de nuit.

**Quatorze mutations rejouées, quatorze détectées** (le harnais ajoute deux échecs de base, dus à la copie hors
dépôt ; chaque mutation en ajoute au moins un, ou plante la suite) : boutique reconnue par suffixe de domaine,
assistance, `youtu.be`, pages `/videos/`, fusion supprimée, fusion par titre, anglais prioritaire, boutique
mélangée aux annonces, tri par date retiré, heure écrite même sans vraie date, heure du dernier article au lieu
du premier, heure absente de la ligne, Markdown non échappé, section comptée sur les articles bruts.

### Les messages ordinaires restent après la sortie — 03/11/2026

Antoni, à la lecture du lot 3 : « Je veux pas perdre les messages ordinaires du Discord ». Le lot 3 avait
reporté dans le nouveau format la règle du 20/10/2026 (après le 19 novembre, le récapitulatif ne part que s'il y
a une annonce officielle ou une actu majeure) et **retirait la section « Les autres »** après la sortie : c'était
lui retirer ses articles ordinaires, et il ne l'a jamais voulu pour Discord.

**Corrigé pour Discord seulement.** Le message part dès qu'un article, une annonce officielle ou une actu
majeure est entrée (`feed_store.recap_a_dire`, la règle d'avant la sortie), en tout temps, avec « Les autres » et
le pied « Sorti il y a… ». Le **push**, éteint, garde son juge à date (`recap_merite_notification`) : il ne sera
changé que si Antoni le demande quand il sera rallumé. Les deux canaux ne « se taisent » donc plus ensemble ;
le contrôle qui l'exigeait est réécrit.

**Contrôles** : « Les autres » reste après la sortie, un message ordinaire part seul avec « Sorti », la règle de
Discord est celle d'avant la sortie, `discord_notify` n'appelle plus le juge à date. Trois mutations rejouées,
trois détectées (silence rétabli, compte des autres forcé à zéro, règle réduite aux officiels). Limite : le
silence d'après-sortie rétabli n'est attrapé que par la lecture du code et par `send_message`, pas par un
passage complet de `main()` à une date simulée.

### Lot 5 de la notification Discord : la section RockstarMag — 03/11/2026

Cinquième lot de `tasks/spec-discord-notification.md`. Le message gagne une section « 📰 RockstarMag · N »
(couleur de l'accent de l'app, `#58b9ff`), entre l'actu majeure et « Les autres ».

- **Lignes** : 🎬 pour une vidéo YouTube, 📰 pour le site ; cinq liens au plus, puis « + N autres dans l'app ».
  L'**extrait** (160 caractères, nettoyé par `nettoie_resume`) est celui du **premier article qui en a un**, sous sa
  ligne ; un résumé qui répète le titre ne donne rien. Mesuré le 29/10/2026 : 100 articles sur 130 ont un résumé,
  mais 3 des 4 du jour, arrivés par Google News, n'en avaient pas : l'extrait manquera parfois.
- **Expéditeur** « 📰 RockstarMag » quand c'est la plus forte catégorie ; la ligne d'aperçu s'allonge de
  « · 📰 N RockstarMag ». Seule RockstarMag peut justifier un message (rien de neuf par ailleurs).
- **Le repère n'est pas la date de publication.** Le robot garde dans `feed.json` les **50 derniers liens
  annoncés** (`rockstarmag_envoyes`) et annonce tout article RockstarMag des **48 dernières heures** dont le lien
  n'y est pas (comparé après `canonical_link`). Un article publié à 11 h et trouvé à 13 h part donc quand même ; une
  relance à la main ne renvoie rien ; la fusion après conflit fait l'union (50 gardés).
- **Premier passage après ce lot** : la clé est absente, le robot retient l'existant **sans l'annoncer** (sinon deux
  jours d'articles d'un coup), sauf ce que ce passage vient de trouver.
- **La nuit** : aucune exception à la pause, rien n'est annoncé **ni retenu** ; à 5 h la section réunit la nuit.
- **Un article n'est donné qu'une fois** : officiel, puis actu majeure, puis RockstarMag, puis « Les autres ».
  Ordre de coupe sous 6 000 caractères : « Les autres », puis RockstarMag, puis l'actu majeure, jamais l'officiel.

**Limite connue** : le « + N » de « Les autres » retire les articles RockstarMag annoncés ; un article trouvé en retard
et déjà compté dans un message précédent serait retiré deux fois (rare, le compte reste positif).

**Contrôles** (`test_section_rockstarmag`, 34 vérifications) : choix des articles (fenêtre, déjà envoyés, futur, doublon),
premier passage, relance, article trouvé en retard, nuit, borne de 50, fusion, 🎬/📰 et pièges de domaine, extrait,
section, couleur, expéditeur, absence de doublon avec les autres sections, ordre de coupe, passage complet par `main()`
(seul RockstarMag, nuit, rien), câblage du robot et du workflow.

**Seize mutations rejouées, seize détectées** (le harnais ajoute deux échecs de base) : fenêtre de 48 h élargie,
futur accepté, comparaison sans `canonical_link`, la nuit annonce, borne de 50 supprimée, pas d'amorçage, faux
YouTube, extrait non nettoyé, extrait sur chaque article, doublons avec l'actu majeure et avec « Les autres »,
ordre de coupe, RockstarMag seul qui se tait, fusion non bornée ou sans le distant, fichier non déposé. **Une
mutation passait inaperçue** (un domaine finissant par `tube.com` valait YouTube) : j'ai ajouté `notyoutube.com` au
contrôle, et elle est maintenant détectée.

### Les messages de TEST Discord : un workflow à lancer à la main — 03/11/2026

Antoni, le 29/10 : « Envoi les notif de test ». La spec veut vérifier avec le **vrai lien d'envoi** ce que Discord
accepte avant de coder le tableau du jour (message modifié sur place) et les boutons-liens. Le workflow
`.github/workflows/test-discord.yml` (`workflow_dispatch` seulement, `contents: read`, un seul secret :
`DISCORD_WEBHOOK_URL`) lance `test_discord.py`, qui envoie **sept messages au plus**, chacun marqué
« TEST · » dans le nom de l'expéditeur et « 🧪 TEST — » dans le texte :

- **A. Boutons-liens** : deux boutons de style « lien » (pas d'identifiant interactif), d'abord avec
  `with_components=true`, puis sans le paramètre si Discord refuse.
- **B. Modification** : un message avec `?wait=true`, puis une requête PATCH sur son identifiant. On doit voir **un seul**
  message, à sa version 2, sans nouvelle notification.
- **C. Balise de temps** : « Sortie dans N jours », la date complète, et « écrit il y a quelques secondes ».
- **D. Les vrais messages du robot** (articles fictifs, construits par le vrai code) : le message de jour complet
  (officiel en paire FR/EN plus boutique, actu majeure, RockstarMag avec 🎬 et extrait, « Les autres »), le message de
  nuit (section ⭐ seule) et un message ordinaire d'après la sortie.
- **E. Style gris `-#`** dans une carte (la seconde ligne des annonces est en italique faute de savoir).

Le journal, public, ne reçoit que **ce que Discord a répondu** (code HTTP, code d'erreur, message), jamais le lien. Le
programme **échoue quand aucun message n'est accepté** (même leçon que `test-push.yml`) ; une fonction refusée est un
résultat, pas une panne.

**Contrôles** (`test_envoi_discord_de_test`, 18 vérifications) : déclenchement manuel et lecture seule, un seul
secret, marquage de **chaque** envoi, limites de Discord, adresse de modification, boutons de style lien, code de
sortie dans les trois cas (tout accepté, tout refusé, panne réseau), journal sans le lien même quand l'exception le
contient. **Sept mutations rejouées, sept détectées** : marquage retiré, lien écrit dans le journal, sortie toujours
verte, boutons non-liens, mauvaise adresse de modification, déclenchement planifié, droit d'écriture.

### Lot 6 de la notification Discord : le bouton « Ouvrir GTA6_WATCH » et le petit texte gris — 03/11/2026

L'envoi TEST du 03/11/2026 a répondu à ce que la spec ne savait pas, et Antoni a confirmé sur son téléphone :
- **Boutons-liens : oui.** Deux boutons de style « lien » s'affichent sous le message et ouvrent leur adresse. Un lien
  d'envoi sans bot les accepte avec `with_components=true`.
- **Modification d'un message : oui.** Un seul message, marqué « (modifié) », à sa version 2, sans nouvelle notification.
- **Balise de temps : oui.** « Sortie dans 16 jours » et « il y a 2 heures » se recalculent à l'affichage.
- **Petit texte gris `-#` : oui**, la capture d'Antoni le montre en petit et gris. Je m'étais trompé en le croyant incertain
  (ses réponses n'avaient coché ni l'un ni l'autre) : c'est la capture qui tranche.
- **Lisibilité sur le téléphone, écran verrouillé compris : « oui, c'est bien ».**

**Ce que ce lot change.** Le message à sections porte désormais un **bouton « Ouvrir GTA6_WATCH »** au lieu du lien texte
dans le pied ; le pied ne garde que le compte à rebours vivant. **Repli** : si Discord refusait un jour les boutons
(refus définitif, code 4xx), `send_discord_with_retry` renvoie le même message **sans bouton, avec le lien en texte**
plutôt que de le perdre. Les annonces officielles passent leur seconde ligne (type, « il y a N minutes », heure) en
`-# …`, petit texte gris, au lieu de l'italique. Les jalons, alertes de source et alertes de report ne changent pas.

**Deux effets de l'envoi TEST, pas des défauts.** (1) La seconde ligne des annonces d'exemple n'avait pas de
« il y a 12 minutes » : mes dates fictives portaient des microsecondes, que le code prend pour une date « première vue »
et n'affiche pas (voir le lot 4). Les vraies dates n'en ont pas ; j'ai corrigé les données d'exemple. (2) « 🎮 Sorti dans
16 jours » : j'avais simulé une date d'après la sortie, mais Discord calcule « dans / il y a » avec l'heure réelle ; après
le 19/11 il dira « il y a N jours ».

**Contrôles** : un bouton de style lien (sans identifiant interactif) sous le message, pied sans lien texte, repli sans
bouton avec le lien texte et le même contenu, paramètre `with_components` demandé seulement pour un message à boutons,
repli essayé après un refus et pas sans repli, seconde ligne en `-#`, données d'exemple sans microsecondes.

**Sept mutations rejouées, sept détectées** : bouton absent, repli non transmis ou jamais essayé, paramètre
`with_components` absent, lien texte en plus du bouton, italique à la place du gris, données d'exemple avec
microsecondes.

### Lot 7 de la notification Discord : le tableau du jour, un message modifié sur place — 03/11/2026

Septième lot de `tasks/spec-discord-notification.md` (§6). Un message « 📊 02/11 · 141 articles » est **créé au premier
passage de 5 h** (sa création notifie, une fois par jour), puis **modifié à chaque passage** : une modification ne
notifie pas, et le message affiche « (modifié) ». La modification avait été **vérifiée par l'envoi TEST** de ce jour.

**Le contenu**, sur le fil publié (`tableau_discord.py` lit le `docs/feed.json` qui vient d'être poussé) :
le total du jour de Paris, 🇫🇷/🇬🇧, le nombre de **médias distincts** (domaine du lien, comme la mesure de l'actu majeure),
les annonces officielles du jour, le dernier article avec « il y a N minutes » (balise vivante) et le compte à rebours.
Mesuré en rejouant le code sur le fil réel pour le 02/11 à 20 h : 141 articles, 44 FR et 97 EN, 92 sites distincts.
Le jour est borné à **minuit de Paris** : 25 h le 25/10/2026 (retour à l'heure d'hiver), 23 h le 29/03/2026, et un
article daté de plus de cinq minutes dans le futur n'est pas compté.

**Où vit l'identifiant du message.** La spec le rangeait dans `feed.json`, mais le message est créé APRÈS la publication
(l'étape Discord suit le push, pour que les liens soient en ligne) : le robot ne peut donc pas connaître l'identifiant
avant de publier. Il vit dans **`tableau-discord.json`**, un fichier de la racine (un jour et un nombre, rien de secret),
que l'étape « Retenir le tableau du jour » commite **seulement quand il change** : une fois par jour. Cette étape ne
commite que ce fichier, ne voit aucun secret et n'est jamais bloquante ; la CI l'ignore (`paths-ignore`). Écart assumé avec
la spec, donc.

**Les pannes.** Message supprimé (404) : le robot en recrée un. Panne passagère (5xx, 429, réseau) à la modification :
**aucun second message** (il dupliquerait le tableau et sonnerait), le passage suivant réessaie. Création refusée : rien
n'est retenu, la réponse de Discord est dans le journal, jamais le lien d'envoi. L'identifiant n'est retenu que s'il est
**un nombre** : un jeton ou une adresse est refusé à l'écriture.

**La nuit** : rien n'est envoyé ni retenu ; le tableau du jour naît à 5 h. Il continue après la sortie.

**Contrôles** (`test_tableau_du_jour`, 44 vérifications) : bornes du jour de Paris des deux côtés de minuit et aux deux
changements d'heure, langues, médias distincts, tolérance du futur, pluriels, état illisible ou incohérent, refus d'un
jeton, modification ou création selon le jour, 404, 5xx, 429, création refusée, journal sans le lien, passages complets par
`main()` (création, modification, nuit, sans lien, erreur imprévue), câblage du workflow. J'ai aussi dû limiter le contrôle
des `git add` du robot à l'étape de publication, que la nouvelle étape faussait.

**Treize mutations rejouées, treize détectées** : toujours recréer, toute erreur qui recrée, panne passagère qui
recrée, `?wait=true` absent, identifiant non validé, tolérance du futur retirée, médias comptés par lien au lieu du
site, la nuit aussi, exception non rattrapée, dernier article = le plus ancien, jour borné en UTC, `git add -A`,
étape de commit bloquante. **Une mutation passait inaperçue** : mon jeu de test écartait l'un des deux liens du même
site (il était dans le futur), donc « 92 sites » et « 92 liens » ne se distinguaient pas. J'ai ajouté un article du même
site dans la journée, et elle est maintenant détectée.

### Lot 8 de la notification Discord : le bilan du soir de 22 h — 03/11/2026

Dernier lot de contenu de `tasks/spec-discord-notification.md` (§7). Au **premier passage dont l'heure de Paris est 22 h
ou plus**, un seul message par jour civil, dans le salon principal : « 🌙 Bilan du 02/11 : 15 articles », en violet, avec
le bouton « Ouvrir GTA6_WATCH » (et le repli avec le lien texte).

- **Contenu** : total du jour de Paris, 🇫🇷/🇬🇧, médias distincts (domaine du lien), annonces officielles du jour, les
  **cinq médias les plus actifs** et les **trois sujets les plus couverts** (articles repris par deux rédactions ou plus,
  « 🔥 titre · N sources », une source principale comptée avec ses reprises).
- **Le média est celui du TITRE**, pas du flux : « Google News (EN) — 124 » n'apprend rien. À défaut de suffixe, le nom du
  flux s'il n'est pas un agrégateur, sinon le site du lien. Deux orthographes d'une même casse (« IGN France », « ign france »)
  ne font qu'un média ; à égalité, l'ordre alphabétique. Un titre qui finit par une adresse (« … - https://tech-insider.org/ »,
  trouvé en rejouant le code sur le fil du 01/11) donne le site, pas l'adresse.
- **Le dimanche**, le message gagne une **section « 📅 Cette semaine »** (total depuis lundi 00:00 de Paris, annonces
  officielles, sujets les plus couverts de la semaine) : une carte de plus, **pas un message de plus**. « Dimanche » se lit à
  Paris : le dimanche à 23:30 UTC est déjà lundi.
- **Qui décide.** Le robot, comme pour les jalons : `prepare_bilan` ne rend un bilan que s'il est 22 h ou plus à Paris et que
  `bilan_envoye_le` (dans `feed.json`) n'est pas déjà le jour même. Une relance à 22 h 30 ne le renvoie pas ; le jour est retenu
  même si Discord est en panne (un bilan du soir annoncé le lendemain ne vaut rien) ; la fusion après un conflit de push garde
  le jour le plus récent. Discord ne fait que le dire, **après tout le reste et quoi qu'il arrive** : un passage sans rien de
  neuf, sans fichier d'articles ou en pause nocturne n'étouffe pas le bilan.
- **Limite** : si aucun passage ne tombe entre 22 h et minuit (GitHub a déjà retardé des exécutions de plusieurs heures), ce
  soir-là n'a pas de bilan. Je ne le rattrape pas le lendemain.

**Refactor nécessaire** : le calcul de la journée de Paris (bornes de 23, 24 ou 25 h, tolérance du futur, langues, médias) vivait
dans `tableau_discord.py` ; il est maintenant dans `feed_store` et partagé par le tableau du jour et le bilan.

Mesuré en rejouant le code sur le fil réel du dimanche 01/11 à 22 h 30 : 82 articles (39 FR, 43 EN) sur 52 sites ; la semaine
en compte 1 169, dont 1 annonce officielle.

**Contrôles** (`test_bilan_du_soir`, 40 vérifications) : média du titre et ses repli, total et langues d'un jour de Paris,
fusion de casse, tri, sujets, semaine du dimanche et sa borne du lundi, heure de décision des deux côtés des changements d'heure,
un seul bilan par jour, état assaini, fusion, forme du message, bouton et repli, section de la semaine, jour vide, passages
complets par `main()` (rien de neuf, sans fichier, pause nocturne, sans bilan), câblage du workflow.

**Seize mutations rejouées, quinze détectées, une équivalente** : heure de décision à 21 h ou lue en UTC, plusieurs bilans
par jour, jour non retenu, section « semaine » tous les jours ou le dimanche lu en UTC, semaine réduite à aujourd'hui, média
pris sur le flux, casse non fusionnée, sujets à une seule source, adresse gardée en guise de média, fusion qui garde le jour le
plus ancien, bilan jamais dit, section semaine absente. **Deux mutations passaient inaperçues** : un jeu de test où trois
articles ont plusieurs sources ne prouve pas qu'un article à une seule source est écarté (j'ai ajouté un jour avec un seul
sujet), et mon premier `sed` visant l'adresse ne trouvait pas son motif (rien muté). **La seizième est équivalente** : trier à
égalité sur la clé en minuscules ou sur le nom en minuscules donne le même ordre ; ce n'est pas un défaut non détecté, c'est
un code différent au comportement identique.

### Les notifications push sont retirées du robot (lot A) — 03/11/2026

Antoni, le 03/11 : « on ne la réactivera jamais, on la dégage du code » (le push était éteint depuis la mort de l'abonnement,
le 29/10 : trois abonnements morts en 33 h au plus, moins de 35 min et 2 h 27, sans cause trouvée, et Discord porte désormais les
mêmes liens par un bouton). Il a choisi : lots A puis B, retrait aussi du bouton de test local et de « ne pas déranger »,
désinscription finale de l'ancien abonnement, **secrets VAPID gardés** (inutilisés).

**Ce lot A est le côté robot, sans effet visible** :
- supprimés : `push_notify.py` (541 lignes), `test-push.yml`, l'étape « Notifier par push » du workflow, la clé `vapid_public_key`
  de `feed.json` (l'app masque alors sa section Notifications) et l'alerte Discord « push mort » ;
- `requirements.txt` : `pywebpush` et tout son graphe (`cryptography`, `aiohttp`, `py-vapid`, `http_ece`, `cffi`… 14 paquets) sont
  retirés. Les pins restants sont ceux d'avant ; **vérifié dans un environnement neuf** : `pip install -r requirements.txt` passe,
  `pip check` ne trouve rien de cassé, la liste installée est exactement la liste épinglée, et les imports du robot fonctionnent ;
- code devenu mort retiré de `feed_store` : `recap_merite_notification` (le silence d'après-sortie, qui ne valait que pour le push),
  `libelle_officiel`, `etiquette_officiel`, `corps_recap`, `article_le_plus_notable`, `est_actu_majeure`. `NOTIFS_OFFICIELLES_MAX`
  reste : il plafonne les alertes de report de Discord ;
- tests : sept fonctions de test entièrement push retirées ; les tests mixtes (récapitulatif du matin, alerte officielle, plafond,
  rafale, liaison des lecteurs, workflow) ne gardent que la partie Discord. **Le total passe de 2 270 à 2 157 vérifications** : ce
  sont celles du code retiré, pas un seuil abaissé ;
- le silence d'après-sortie n'existe plus nulle part : le test qui le tenait devient « Discord continue de parler après la sortie ».

**Un dégât de mon retrait, rattrapé** : en retirant les tests du push, j'ai aussi retiré trois fonctions utilitaires
(`_fausses_sources`, `_article`, `_fausse_collecte`) rangées entre deux tests, ce qui a fait planter des tests de récupération
parallèle sans rapport. Retrouvées dans l'ancien fichier et remises.

**Deux mentions du README** (TTL_RECAP et TTL_OFFICIEL, constantes du push) ne sont plus entre apostrophes inversées : le contrôle
« toute constante citée existe » les aurait fait échouer, et le journal garde le récit tel quel.

**Contrôle du retrait** (`test_le_push_est_retire`, 6 vérifications) : ni `push_notify.py` ni `test-push.yml`, aucune étape push ni
secret VAPID dans le workflow, `requirements.txt` sans `pywebpush` ni son graphe, `fetch_feeds` sans clé VAPID, le code mort retiré.

**Six mutations rejouées, six détectées** : `push_notify.py` recréé, `test-push.yml` recréé, une étape push remise dans le workflow,
`pywebpush` réépinglé, la clé VAPID republiée dans `feed.json`, le juge d'après-sortie recréé.

### Retrait du push, lot B : l'app — 03/11/2026

Suite du lot A. Antoni, le 03/11 : « On oublie le gel et go » : le **gel de l'app est abandonné** (il devait tomber le 10/11) et
le lot B est fait maintenant. Il retire de `docs/index.html`, de `docs/sw.js` et des fichiers de l'app tout ce que le push touchait :

- **L'écran de réglages** perd sa section « Notifications » : la configuration des clés VAPID, « Activer », « Aperçu » (le bouton de
  test local), « Silence 2 h » (le « ne pas déranger »), « Envoi réel », « Désactiver », la zone de l'abonnement et le **journal de
  diagnostic du push**. « Avancé » passe de trois sujets à deux (la connexion à GitHub et l'entretien de l'app).
- **L'en-tête** perd la pastille du silence ; le script perd environ 570 lignes (`index.html` : 9 675 → 9 103 lignes), dont toute la
  gestion de l'abonnement, du silence, du journal et la lecture de `vapid_public_key`.
- **`docs/sw.js`** ne sait plus recevoir un push ni cliquer une notification : il ne garde que son rôle de coque hors-ligne (ce qui
  rend l'app installable) et passe à `gta6watch-shell-v66`. **`docs/notif-options.js`** et **`docs/icon-badge.png`** sont supprimés.
- **Le nettoyage du téléphone d'Antoni.** À l'activation du nouveau service worker, il **ferme l'ancien abonnement** s'il en reste un
  (le dernier était mort côté Google mais encore présent dans le navigateur), supprime **tous les anciens caches, celui des
  réglages d'avant compris** (`gta6watch-prefs`, où vivaient le silence et le journal), puis reprend le contrôle. Une panne en
  cherchant l'abonnement, ou un navigateur sans gestionnaire de push, n'empêche jamais l'activation. Ce code peut être supprimé
  quand tous les appareils ont reçu cette version ; il ne coûte rien d'ici là.

**Tests** : retirés `test_journal_push_sans_secret`, `test_badge_de_notification_a_un_canal_alpha` (pytest) et, dans la suite
navigateur, `test_ne_pas_deranger` et `test_journal_push`. Les contrôles du panneau n'attendent plus ses anciens éléments, et « Avancé »
doit avoir deux sujets sans les notifications. Nouveaux : `test_le_push_est_retire_de_lapp` (aucun jeton du push dans la page ni dans
`sw.js`, fichiers supprimés, service worker toujours enregistré) et `test_le_service_worker_sans_push`, qui **joue le vrai
`docs/sw.js` dans un navigateur** avec un `self` et des `caches` factices : il n'écoute plus que `install`, `activate` et `fetch` ;
l'ancien abonnement est fermé **avant** la reprise du contrôle ; les anciens caches partent mais pas le courant ; sans abonnement, en
cas de panne ou sans gestionnaire de push, l'activation aboutit quand même.

**À faire par Antoni** : ouvrir l'app une fois pour que le nouveau service worker s'installe (sinon l'ancien reste actif jusqu'à la
prochaine ouverture), et vérifier que Réglages → Avancé n'a plus de section « Notifications » ni de pastille de silence dans l'en-tête.

**Quinze mutations rejouées, quatorze détectées, une équivalente.** Sur le service worker, joué dans le navigateur : un écouteur `push`
remis, l'ancien abonnement jamais fermé, fermé APRÈS la reprise du contrôle, le cache des réglages gardé, une panne qui n'est pas
avalée, le cache courant supprimé (six sur sept). Sur les fichiers : « pushManager » ou « Notifications » réintroduit dans la page, le
service worker non enregistré, `notif-options.js` ou `icon-badge.png` recréés, un écouteur `push` ou `importScripts` remis dans `sw.js`
(huit sur huit). **L'équivalente** : retirer le test `if(!self.registration || !self.registration.pushManager)` ne change rien, parce que
l'appel qui suit est déjà dans un `try/catch` qui rend le même résultat. C'est une double sécurité, pas un défaut non détecté.

### Agenda : le préchargement passe du 12 au 10/11 — 03/11/2026

Antoni a posté la page officielle (Newswire, publiée le 03/11/2026) : le préchargement commence le **mardi 10/11**, pas le 12. **Mon erreur,
et celle de la presse que j'avais suivie** : l'entrée du 12/11 venait de GameGPU (« selon la presse », six titres dans le fil), et aucune
source Rockstar ne la contredisait le 27/10. Le 12/11 est en réalité la date des **boîtes avec code de téléchargement** chez les revendeurs.

- **Entrées validées par Antoni** (réponses « 2 et 3 » puis « J'ai une xbox »), toutes en `annonce` avec le lien officiel : 10/11
  « Précharge (jusqu'à 212 Go) : Xbox à 01:00, PS5 à 00:00 (Paris) » (la Xbox d'abord, puisqu'Antoni joue sur Xbox) ; 12/11 « Boîtes avec code
  de téléchargement chez les revendeurs » ; 19/11 « Affiche et carte de Leonida, en téléchargement gratuit ».
- **Heures** lues dans l'article, converties à Paris (UTC+1 depuis le 25/10) : PS5 minuit heure locale = 00:00 ; Xbox 00:00 GMT = 01:00.
- **Mesuré avec le vrai `agenda.json`**, horloge au 03/11 et au 10/11, à 320 et 390 px : cinq lignes, aucune ligne ni cellule hors du panneau,
  aucune erreur JavaScript. Le 03/11 le panneau montre J-6, J-7, J-9, J-15, J-16 ; le 10/11, « Hier », « Aujourd'hui », J-2, J-8, J-9.
- Les entrées portent `verifie_le` 03/11 ; à reconfirmer à la répétition du 10/11 comme les autres.
- Aucun test ajouté : `test_agenda_est_valide` refuse déjà une « annonce » sans domaine officiel, et il passe. Le HTML ne change pas, donc
  pas de bump de `sw.js`.

### Lot C : le filtre de titre de rockstar-support — 03/11/2026

La revue de couverture des sources (routine du 03/11) a relevé que `rockstar-support` jette des titres officiels. **Mon erreur du 20/10** : le
commentaire de `test_pipeline.py` disait que « Title Update 1.02 » passerait le filtre, et le test ne regardait que la REQUÊTE Google News,
jamais le filtre de TITRE. Mesuré avec la vraie `passe_le_filtre` : « GTAVI Title Update 1.01 Notes » passe ; « Title Update 1.02 Notes »,
« GTAV Title Update 1.73 Notes » et « Rockstar Games Service Status » étaient jetés.

- **Choix d'Antoni** : « service status » seul. `official_keywords_extra: ["service status"]` sur `rockstar-support`, aucune autre source touchée.
- **Pas « title update »** : un titre officiel part en notification Discord, et les notes de GTA V (« GTAV Title Update 1.73 Notes ») auraient
  alerté pour un autre jeu. Pour les patchs de GTA VI on compte sur le nom du jeu dans le titre, ce que je ne peux pas vérifier avant la sortie.
- **Contrôle ajouté** (dans `test_lassistance_rockstar_est_une_source`) : la vraie `passe_le_filtre` sur six titres, dont « GTAV Title Update »
  et « Red Dead Online Update Notes » qui doivent rester refusés. **Rejoué contre l'ancien code** (`git archive HEAD` plus le test) : il échoue
  sur « Rockstar Games Service Status -> False ». Le commentaire faux est corrigé.
- **Même réglage côté page** : `check_sources_sync.py` a refusé (`officialKeywordsExtra` absent du JS) ; `DEFAULT_FEEDS` porte maintenant la même
  valeur, donc le nom du cache passe à `gta6watch-shell-v67`.- **Un test que j'avais rendu fragile** : `test_le_service_worker_sans_push` (lot B du 03/11) recopiait « gta6watch-shell-v66 » comme cache courant ;
  le bump à v67 l'a fait échouer sur « sans toucher au cache courant ». Ce n'était pas un défaut du service worker : le test lit maintenant le nom
  du cache courant dans `docs/sw.js`, et l'ancien cache est un nom qui ne change plus.

### Lot B : quatre requêtes patchs, serveurs, streamers — 03/11/2026

Choix d'Antoni après la revue de couverture : « les quatre, tel quel ». Quatre requêtes Google News, chacune avec les six écritures du jeu, une requête
par heure, aucun domaine nouveau : `gta6-patch-en` (patch, patch notes, title update, hotfix), `gta6-serveurs-en` (outage, servers down, server status,
maintenance, server issues), `gta6-serveurs-fr` (panne, serveurs, maintenance, serveurs HS), `gta6-streamers-en` (Twitch, Kick, streamer, streamers).

- **Mesuré avant l'ajout** (14 jours, titre comparé au fil par similarité > 0,8) : patchs EN 10 articles, dont 4 sans équivalent, un seul utile (le
  patch du jour J et les 210 Go) ; serveurs EN 1 sans équivalent, hors sujet (EA FC) ; serveurs FR 1, hors sujet (« panne moteur ») ; streamers 3, dont
  1 utile (le marathon GTA de Kai Cenat dès le 5/11). **Deux articles utiles en quatorze jours** : c'est un filet pour le jour J, pas un gain
  d'aujourd'hui. Le filtre du robot (mots-clés GTA) écarte une partie du bruit, pas les articles sur le firmware PS5 qui citent « GTA 6 ».
- **Aucun test copié** : le contrôle lit `FEEDS` ; `check_sources_sync.py` a d'abord refusé (virgule manquante dans `DEFAULT_FEEDS`, corrigée).
  Le nom du cache passe à `gta6watch-shell-v68`.
- **Contrôle ajouté** `test_les_requetes_patchs_serveurs_streamers` : présence, news.google.com seulement, six écritures, mot du sujet, non officielle,
  langue, identifiants uniques. **Rejoué contre l'ancien code** : il échoue sur les quatre sources manquantes.
- **À remesurer le 22/11** (tâche planifiée) : combien d'articles exclusifs chacune a apportés. Si l'une reste stérile, on le dit ; on n'en retire aucune
  sans ton instruction.

### L'agenda du compteur en frise — 03/11/2026

Demandé par Antoni (« propose 4 design »), puis choix de la maquette **A2** parmi quatre variantes de la frise, les quatre totaux du bas gardés.
Avant : date, libellé et statut collés dans une phrase de trois ou quatre lignes ; à 320 px, « annoncé » tombait seul sur sa ligne, en petit gris.

- **Rendu** : le jour en gros à gauche, le mois en petit dessous (« 10 NOV », choix d'Antoni), un rail avec un point par rendez-vous, puis
  « J-7 · mar. · annoncé » au-dessus du libellé. Le libellé ne répète plus la date.
- **Marque « annoncé »** (choix d'Antoni : point, sans emoji) : point plein couleur d'accent, point creux pour « selon la presse ». **Écart avec la
  maquette** : elle utilisait un orange ; j'ai pris l'accent de l'app, qui a déjà ses deux thèmes mesurés, plutôt qu'une couleur de plus. Le mot reste
  écrit : la couleur seule ne porte jamais l'information.
- **Statut dans `data-statut`**, pas dans la classe : le contrôle existant lit `className` à l'identique (« passe »). Les classes `ag-j`, `ag-t`,
  `ag-s` restent, donc les contrôles de contraste et de débordement continuent de mesurer les mêmes éléments. Le nom du cache passe à
  `gta6watch-shell-v69`.
- **Contrôle ajouté** dans `test_agenda_dans_le_panneau` : jour et mois de chaque ligne, un rail par ligne, `data-statut`, libellé sans la date.
  **Rejoué contre l'ancien code** (`git archive HEAD` plus le test) : il échoue sur ses trois contrôles.

### Textes de l'app raccourcis — 03/11/2026

Antoni a demandé de vérifier si les textes de l'app étaient trop verbeux, puis validé un tableau avant/après (« Go »). **Texte seul**, aucune logique touchée.

- **Mesuré** : sur 28 textes statiques de plus de 25 caractères, neuf dépassaient 150 caractères (24 à 71 mots), tous des aides de Réglages. Une même
  explication (« les interrupteurs de sources n'agissent qu'en mode de secours ») était écrite à quatre endroits.
- **Fait** : les neuf aides, la section Sources (deux textes), la ligne « sources » de l'en-tête, deux textes d'état des statistiques fondus en un
  seul, le texte d'échec du robot, deux lignes de journal du stockage et l'alerte de stockage plein. Sur ces 17 lignes : environ 690 mots avant,
  387 après (-44 %), comptés sur le tableau.
- **Écart avec le tableau, dit** : pour le journal du stockage, j'avais écrit « n'ont pas pu être sauvegardés ». C'est faux : ces liens sont
  écartés par un PLAFOND, pas par une erreur. Le texte dit « ne sont plus gardés sur l'appareil (plafond de stockage). Ils restent dans l'export. »
- **Pas touchés** : les légendes des statistiques (j'avais proposé de les laisser de côté), les messages d'erreur du jeton et du réseau (une ligne,
  la cause et la marche à suivre), les libellés de moins de 28 caractères.
- Le nom du cache passe à `gta6watch-shell-v70`. Aucun contrôle ajouté : aucun test ne cite ces phrases (cherché dans `test_pipeline.py` et
  `test_navigateur.py` avant de modifier), donc rien à prouver capable d'échouer.

## Ancien RESTE-A-FAIRE.md — déplacé le 04/11/2026

Contenu repris tel quel du fichier `RESTE-A-FAIRE.md` quand il a été réduit à ce qui reste vraiment. Il décrit un état d'octobre 2026 : les en-têtes
(« base : main après la PR #142 », « dans 42 jours ») et plusieurs « à faire » sont dépassés. **`RESTE-A-FAIRE.md` fait foi pour ce qui reste.**

### Ce qu'il reste à faire (ancien titre)

**Rien n'est cassé.** Ce fichier existe pour qu'on reprenne plus tard sans
redériver ce qui a déjà été mesuré.

Deux choses ne sont plus « sans urgence » depuis l'audit du 08/10, et les
deux se corrigent en quelques lignes : **4.1** (un mot-clé manquant au mode
de secours, sur le scénario exact du jour de la sortie) et **4.2** (le
message de quota conseille de détruire l'état de lecture). Tout le reste
attend.

Écrit le 06/10/2026 au soir, complété le 07/10, le 08/10 par un audit
complet des 46 fichiers (section 4), et le 09/10 (3.6 annulée, 3.7 et 3.8
ajoutées, onglet « Actu majeure » livré).
Base : `main` après la PR #142.
**GTA 6 sort le 19 novembre 2026, soit dans 42 jours.**

---

## 1. Le badge « actu majeure » — j'avais tort, mesure à l'appui

**Ce que j'ai écrit ici le 06/10 au soir** : « Le 19 novembre, *tout* sera
couvert par trois sources ou plus. Le badge cessera de distinguer quoi que
ce soit. » C'était affirmé comme une certitude. Ça n'en était pas une.

**Mesuré le 07/10 sur le fil réel :**

| jour | articles | « majeurs » (3 rédactions ou plus) |
|---|---|---|
| **17/09**, le pic absolu | **309** | 6 — **2 %** |
| 06/10, une journée normale | 113 | 2 — **2 %** |

Le 17 septembre, l'app a encaissé **309 articles dans la journée** et la
proportion de majeurs n'a pas bougé d'un point. La déduplication fait son
travail : 309 articles, mais répartis sur beaucoup de sujets distincts, et
seuls six réunissaient vraiment trois rédactions.

C'est la seule expérience naturelle qu'on ait, et elle dit **le contraire**
de ce que j'avais affirmé.

**Ce qui reste vrai** : le 19 novembre est différent en nature, pas
seulement en volume — tout parlera du même sujet, et la convergence sera
plus forte qu'un jour de rumeur. Mais c'est une hypothèse. `HOT_SOURCE_THRESHOLD`
reste à 3 et il n'y a **aucune raison mesurée** d'y toucher avant la sortie.

**MESURÉ LE 09/10/2026 — ET LE SEUIL TIENT.** 4 203 articles uniques, fil
et archive, sur les 32 jours de couverture complète.

| journées | nb | part de majeurs, médiane | max |
|---|---|---|---|
| moins de 100 articles | 17 | 0,0 % | 2,4 % |
| 100 à 149 | 8 | 1,3 % | 3,4 % |
| **150 et plus** | 7 | **1,4 %** | **3,8 %** |

Corrélation entre le volume du jour et la part de majeurs : **r = +0,32**.
Faible. En appliquant la pire part observée au volume d'un jour de sortie :

```
 300 articles/jour ->  3 majeurs (médiane) ...  11 (au pire observé)
1000 articles/jour ->  9 majeurs            ...  38
2000 articles/jour -> 19 majeurs            ...  75
```

Même au pire, une liste de 38 reste lisible — vingt-cinq fois plus courte
que le fil. **`HOT_SOURCE_THRESHOLD` reste à 3, et la question est close.**

**Ce que la mesure a sorti d'autre, et qui compte plus.** Le taux de
regroupement (2 rédactions ou plus) **ne suit pas le volume** : 6,4 % en
médiane les petites journées, 7,0 % les grosses. Ce qui le fait bouger,
c'est l'ÉVÉNEMENT, pas le nombre d'articles :

```
17/09   315 articles   13,7 % regroupés   (Twitch CEO)
24/09   212 articles   19,3 %             (coffret 400 $)
02/10   200 articles   15,5 %             (Miami HEAT)
18/09   182 articles    4,4 %             rien de fédérateur
07/10   188 articles    4,8 %             idem
08/10   285 articles    7,0 %             idem
```

**Le badge mesure donc la bonne chose** : la convergence éditoriale, pas le
volume. C'est précisément ce qu'on lui demande.

**Mais le rappel de la déduplication est le vrai plafond.** Le 08/10, 265
des 285 articles sont restés seuls, et parmi eux **24 paires se recouvrent
à 50 % ou plus**. Deux vraies reprises manquées, vérifiées à la main :

```
0,717  « GTA VI to include Metal themed radio station hosted by SLAYER's… »
       « 'Grand Theft Auto VI' To Feature An In-Game Metal Radio Station… »
```

**0,717 pour un seuil à 0,72.** Trois millièmes.

La cause n'est pas le seuil, c'est que **le nom du jeu n'est pas ramené à
une forme unique avant la comparaison** : « GTA VI » et « Grand Theft Auto
VI » font diverger deux titres qui disent la même chose. `_MOTS_SANS_VALEUR`
le fait déjà, mais seulement pour l'appariement par mot rare, pas pour la
similarité elle-même. Mesuré sur les deux paires manquées : unifier le nom
en ferait passer **une** (0,717 → 0,769, fusionnée), pas l'autre (0,595 →
0,705).

**Piste pour 3.1, pas pour le seuil.** Et elle exige le même rejeu complet
des deux corpus que le passage à 0,72 : améliorer le signal n'est pas
abaisser la barre, mais ça déplace quand même ce qui fusionne.

**Le vrai problème du jour J n'est pas le badge : c'est le mur.** Voir la
rubrique interface ci-dessous, point 3.1.

---

## 2. La revue de sécurité — FAITE le 08/10/2026

Elle était la rubrique « jamais faite formellement » de ce fichier. L'audit
du 08/10 l'a couverte, sauf un point. Le dépôt est **public** et manipule un
PAT GitHub (cron-job.org), les clés VAPID (la privée en secret, la publique
dans `feed.json`), `PUSH_SUBSCRIPTIONS`, `DISCORD_WEBHOOK_URL` et
`HEALTHCHECK_URL`.

**Ce qui est vérifié, et comment :**

| surface | résultat |
|---|---|
| secrets dans le dépôt | **aucun**, ni dans les fichiers suivis ni dans **tout l'historique Git** (`.py`, `.yml`, `.html`, `.md`). Le seul « webhook » du dépôt est une valeur de test. |
| injection XSS | **close.** Les 7 interpolations `href`/`src` passent par `safeUrl()` (http(s) seulement) ; les deux `a.href = url` sont des `blob:` locaux. `escapeAttr` échappe l'antislash **puis** l'apostrophe **avant** l'échappement HTML — l'ordre correct pour un gestionnaire `onclick` à guillemets simples. |
| permissions des workflows | minimales : `contents: read` partout, `contents: write` pour le seul robot. |
| PR de fork | `checks.yml` tourne sur `pull_request` et **non** `pull_request_target` : jeton en lecture seule, aucun secret atteignable. |
| injection de script Actions | **aucune surface.** Zéro `${{ }}` dans un bloc `run:` — tout passe par `env:`, et `sonde.yml` documente explicitement pourquoi. |
| service worker | n'intercepte que les navigations (jamais `feed.json`). La charge utile du push est chiffrée VAPID ; son `url` vient de `item.link`, mais `statut_officiel` compare le **nom d'hôte** et `urlparse("javascript:…").hostname` vaut `None` — un lien à schéma douteux ne peut donc pas devenir officiel ni atteindre une notification. |
| ce que `feed.json` expose | 21 clés passées en revue, **rien de sensible**. `vapid_public_key` est publique par construction. `feed_http_state` publie les ETags par source : de la plomberie interne servie à tous les visiteurs, 3,3 ko, sans conséquence. |

**Le dernier point est CLOS le 20/10/2026.** Antoni a ouvert
`github.com/settings/personal-access-tokens` et montré les deux jetons à
portée fine. Les deux sont limités au seul dépôt `antoniman31/gta6-backend`,
sans aucune permission utilisateur :

| jeton | expire | permissions dépôt |
|---|---|---|
| `horloge-gta6` (cron-job.org) | 28/08/2027 | métadonnées en lecture + **code en lecture-écriture** |
| `gta6watch mobile` (bouton « Relancer le robot ») | **26/11/2026** | métadonnées en lecture + **actions en lecture-écriture** |

`horloge-gta6` est exactement ce que cette revue demandait. Le second
n'était pas couvert par la revue et se révèle plus serré encore : il
déclenche le workflow mais **ne peut pas écrire de code**, ce qui est le
minimum pour ce qu'il fait.

> **À surveiller** : `gta6watch mobile` expire le **26 novembre 2026**,
> soit une semaine après la sortie. La nuit du 19 est couverte ; le bouton
> « Relancer le robot » cessera de fonctionner huit jours plus tard, sans
> avertissement.

**Deux durcissements à faire** (voir 4.10 et 4.11) : `.gitignore` ne couvre
pas `.env`, et les Actions sont épinglées au tag majeur alors que PyPI est
épinglé à l'exact.

---

## 3. Interface et expérience — huit pistes, par ordre d'intérêt

Relevé le 07/10/2026 en relisant `docs/index.html` en entier.

**D'abord, ce qui existe DÉJÀ** et qu'il ne faut pas reproposer : le
balayage sur les cartes (`swipe-wrap`, `surTouchStart`), le tirage pour
rafraîchir, le chip « Reprendre où j'en étais », le mode compact, les trois
modes de thème, l'avertissement quand une recherche porte sur un
historique incomplet (`historyPartial`), et l'onglet Rockstar qui filtre
bien sur `item.official` — le « fil officiel » existe comme filtre.

---

### 3.1 — Le mur du jour J

> **FAIT le 13/10/2026 — et deux des trois pistes ci-dessous sont mortes à la mesure.** Replier les reprises n'absorbe que 10,6 % du volume (91 % des articles n'ont qu'une rédaction) : le pire jour passe de 290 à 247. La barre de pic annoncerait « 0 sujet majeur » un jour de pic, « majeur » étant à 0 % pendant trois jours. Et les tranches horaires FIXES donnent 23 en-têtes sur une journée normale tout en laissant 177 articles dans un palier le 19 novembre. Livré : un découpage **adaptatif à la minute**, cible 30, seuil 60, sur « Aujourd'hui » et « Hier ». Le pire jour réel (290) devient 10 en-têtes, aucun groupe au-dessus de 30, la nuit en un bloc de dix heures et le pic en tranches de vingt minutes. 11 contrôles de navigateur. Voir le README, « Le mur du jour J ».

**Le point le plus important de cette rubrique, et le seul qui ait une
échéance.**

Le 17/09, **309 articles sont tombés dans un seul palier « Aujourd'hui »**.
Les paliers `Aujourd'hui / Hier / Cette semaine / Plus ancien` sont bien
pensés pour la médiane de 13 articles par jour. À 309 ils ne séparent plus
rien : tu fais défiler, tu charges 20 de plus, tu recommences.

Le 19 novembre sera pire, et c'est **déjà arrivé une fois sans le 19
novembre**.

Trois pistes, de la moins à la plus ambitieuse :

- **Des paliers horaires qui apparaissent tout seuls** au-delà d'un certain
  volume quotidien : `Ce matin`, `Cette nuit`, `14 h – 18 h`. La mécanique
  des paliers existe (`bucketOrder`), il s'agit de la subdiviser sous
  condition. Le seuil de bascule est **à mesurer**.
- **Une barre de pic en tête de fil** les jours chargés : « 309 articles
  aujourd'hui, 6 sujets majeurs », avec un bouton qui saute aux six. Le
  jour où il s'est passé quelque chose, c'est la seule chose qu'on veut.
- **Replier les reprises par sujet.** 289 articles regroupent déjà
  plusieurs rédactions, et la carte le dit en bas en petit (« + 3 autres
  sources »). Les jours de pic, l'inverse aiderait : une carte par sujet,
  les reprises pliées dessous.

### 3.2 — « Ce que j'ai raté » : le point d'entrée qui manque

> **FAIT le 13/10/2026, mais PAS comme décrit ci-dessous.** La mesure a contredit le plan : « majeur » est à 0 % pendant trois jours (signal rétrospectif), les articles ne se regroupent pas en sujets (119 → 117 groupes), et un top 5 par score servait quatre fois la même fuite avec 10 à 23 articles à égalité avec le cinquième. Le bloc livré est donc un **bilan chiffré toujours vrai** (minoré explicitement quand l'historique partiel ne couvre pas l'absence) suivi de **jusqu'à quatre lignes des sources suivies** — officiels, spécialistes, RockstarMag. Il rétrécit les jours creux au lieu de se remplir, et n'apparaît pas à la première visite. Nouvel horodatage `derniere-visite-v1`. 12 contrôles de navigateur. Voir le README, « Ce que j'ai raté, et les trois idées que la mesure a tuées ».

**La meilleure idée de la liste, et le meilleur amortisseur pour le jour J.**

Chaque ouverture te pose en haut d'une liste de 3 266 articles. Le chip
« Reprendre où j'en étais » restaure une *position* ; il ne dit pas ce qui
s'est passé.

Un bloc de cinq lignes en tête : les sujets importants parus depuis la
dernière visite et non ouverts. Toutes les données existent déjà —
`readSet`, le nombre de rédactions, le drapeau officiel, l'heure de
première vue. **C'est de l'assemblage, pas de la collecte.**

Un bon point d'entrée rend le mur de 1 000 articles supportable même sans
toucher aux paliers. C'est pour ça qu'il passe avant 3.1 dans l'ordre de
réalisation, alors que 3.1 est le problème plus grave.

### 3.3 — La carte porte sept informations à plat

> **CLOSE SANS TRAVAUX le 13/10/2026 — la fiche était fausse.** Mesuré sur 3 511 articles : **52 % des cartes n'affichent AUCUN badge**, 40 % en affichent un, et **3,1 % seulement en portent trois ou plus** (maximum observé : quatre, jamais six). Le badge de langue, désigné comme fautif, n'apparaît que pour le français et il est **déjà** en gris muet (`.tag-lang` : fond transparent, `--text-dim`). Toucher à la hiérarchie visuelle pour 3 % des cartes serait du risque sans bénéfice.

Une carte peut afficher : vignette, favicon, nom de source, **jusqu'à six
badges** (majeur, officiel, spécialiste, fuite, vidéo, langue), titre, date,
ligne « + N sources », et **quatre boutons** d'action.

2 851 articles sur 3 266 ont une vignette : c'est le cas courant, pas
l'exception. Et rien ne hiérarchise — le badge de langue a le même poids
visuel que le badge « officiel », qui ne concerne que 51 articles sur
3 266.

**Pistes** : réserver la couleur pleine à l'officiel et au majeur, passer
langue et vidéo en gris muet ou en icône seule ; ne révéler les quatre
boutons qu'au survol ou à l'appui long, comme le fait déjà le balayage.

**Légèrement aggravé le 09/10** : le badge est passé de « 🔥 3 SOURCES » à
« 🔥 ACTU MAJEURE · 3 SOURCES » pour s'aligner sur l'onglet. Sur une carte
qui cumule majeur + officiel, les badges tiennent maintenant sur deux
rangs au lieu d'un. Vérifié au navigateur : ça reste lisible, et la
hiérarchie se lit même mieux — mais c'est une ligne de plus, et ce point-ci
est celui qui en comptait déjà sept.

### 3.4 — Les 51 officiels méritent une forme, pas qu'un filtre

> **FAIT le 13/10/2026.** Ils sont 77 aujourd'hui. L'onglet Rockstar se rend en colonne datée, séparée par année (2022 → 2026), sans pagination : une histoire se lit d'un bout à l'autre. Aucun nouvel onglet. **Signalé au passage, non tranché** : 28 des 77 (36 %) sont des pages `store.rockstargames.com` — porte-clés, t-shirts — et 5 des pages de support. Les écarter serait une décision de contenu, et une page boutique a déjà été gardée délibérément le 09/10.

L'onglet Rockstar filtre déjà sur `official`, et ça marche. Mais il rend la
**même liste de cartes**, dans le même ordre, à la même densité. Or 51
articles depuis le début, c'est court : ça se lit comme une **chronologie**,
pas comme un fil. Une colonne verticale datée, du premier teaser à
aujourd'hui, serait la page qu'on montre à quelqu'un.

### 3.5 — La recherche n'a pas de mémoire

> **FAIT le 13/10/2026.** Quatre puces sous le champ, remplies après le débounce (pas à chaque frappe), insensibles à la casse, chacune effaçable. Moins de trois caractères n'est pas mémorisé : c'est une frappe en cours.

Champ, mot-clé, résultats. Pas d'historique, pas de recherche enregistrée.
Surveiller « date de sortie » ou « précommande » chaque semaine veut dire
le retaper chaque semaine. Trois ou quatre puces de recherches récentes
sous le champ coûtent peu.

### 3.6 — ~~Une pastille de santé dans l'entête~~ — ELLE EXISTE DÉJÀ

**Annulée le 09/10/2026. C'est moi qui avais écrit cette idée, et elle
partait d'une affirmation fausse** : « tout est dans `feed.json`, mais ne se
lit qu'en ouvrant Statistiques → Sources ». Non. L'entête le dit déjà, et
plutôt bien :

| ce qui existe | où | quand |
|---|---|---|
| `● Backend GitHub` / `● Mode direct` | entête, à droite | toujours |
| `26 s · 9 nouveaux · 63/63 sources` | sous les boutons | toujours |
| le compteur devient un **bouton rouge dépliable** | même ligne | dès qu'un souci apparaît |
| `N muettes · N cassées : IGN, Kotaku… · N en forte baisse · N décodages en échec` | ligne du dessous | seulement s'il y a un souci, et il se souvient si on l'avait déplié, par *signature* du problème |
| bandeau pleine largeur « aucune mise à jour depuis N h » | haut de page | si `generated_at` dépasse **4 h** |

Le seuil de 4 h porte même trois calibrations documentées (2 h → 7 h → 4 h).
Et le jour de la panne du décodeur, la ligne des soucis aurait affiché
« 126 décodages Google News en échec » : la donnée y était.

**Rien à construire.** La leçon est pour moi : c'est la deuxième idée de ce
fichier à ne pas survivre à la lecture du code — après « un fil officiel
seulement », qui était déjà l'onglet Rockstar. Les deux ont été écrites sans
avoir ouvert `docs/index.html` assez loin.

---

### 3.7 — Les 63 interrupteurs de source ne font RIEN en mode backend

> **FAIT le 13/10/2026.** La section est repliée et étiquetée « Sources — n'agit qu'en mode de secours » quand le robot répond, dépliée et pleinement utile en mode direct ; la ligne du panneau Informations annonce désormais les 63 sources que le ROBOT interroge, lues dans `sources_count`, au lieu des cases cochées ici. Rien n'est effacé. Un juge unique, `sourcesAgissent()`, décide pour les trois endroits. 15 contrôles de navigateur. Voir le README, « Les interrupteurs de source disent enfin la vérité ».

**Trouvé le 09/10/2026. Ce n'est pas une idée, c'est une dette : l'app
affiche une fonction qui n'existe pas.**

Le chemin backend construit le fil depuis `feed.json` et ne consulte
**jamais** `settings.feeds[].enabled`. La chaîne d'affichage
(`articlesAffiches`) filtre sur les mots-clés exclus, l'onglet, la langue,
l'état lu, la recherche et le plafond — **jamais sur la source**. Décocher
« IGN » dans Paramètres ne retire pas un seul article.

Ils ne servent qu'au **mode de secours**, où l'app va chercher les flux
elle-même (`activeFeeds` dans `checkNow`).

Et ce n'est pas un oubli discret. Un commentaire du 22/09 affirme le
contraire, noir sur blanc :

> « le plafond, les mots-clés d'exclusion et **les sources actives**
> décident pourtant de ce qu'affiche `applyFilters()`, qui n'était jamais
> rappelé. Couper une source puis presser "Appliquer" ne changeait donc
> rien à l'écran. »

Le correctif de l'époque a ajouté le **redessinage**. Le filtre que ce
redessinage devait déclencher n'a jamais existé côté backend.

**DÉCISION PRISE (Antoni, 09/10)** : ni les faire marcher, ni les masquer —
**garder la section, repliée, sous un titre qui dit la vérité** (« Sources
— n'agit qu'en mode de secours »). Masquer aurait eu un revers : on ne
pourrait plus préparer le réglage à froid, seulement pendant une panne,
c'est-à-dire au pire moment.

À faire avec :

- la même correction sur le panneau Informations, qui affiche
  `sources : A · B · C` construit depuis les sources actives — trompeur
  pour exactement la même raison ;
- **ne rien effacer** : `enabled` reste en mémoire, dans `localStorage` et
  dans la sauvegarde, pour que le mode de secours continue de le respecter ;
- des contrôles : section repliée et étiquetée quand le backend répond,
  pleinement utile en mode direct, et l'état survit à l'aller-retour.

---

### 3.8 — Trois badges affichés, aucun moyen de filtrer dessus

> **FAIT le 13/10/2026.** La regex VIDÉO d'abord : **199 → 148**, les 51 écartés vérifiés un par un, aucune vraie vidéo perdue. Puis les badges deviennent cliquables — pas de nouvel onglet, la rangée en compte déjà cinq et déborde à 320 px. Un seul juge par badge, partagé par la carte et le filtre.

C'est le profil exact qui a fait marcher l'onglet « Actu majeure » : un
signal **déjà visible sur la carte**, sur lequel on ne peut pas agir.
Mesuré le 09/10/2026 :

| badge | articles | % du fil | médiane/jour | jours à 0 sur 30 |
|---|---|---|---|---|
| **SPÉCIALISTE GTA 6** | 251 | 7,6 % | 3 | 1 |
| **VIDÉO** | 183 | 5,5 % | 3 | 5 |
| **LEAK** | 162 | 4,9 % | 2 | 9 |

**Mais deux des trois ont un défaut de qualité, et il faut le régler AVANT
de les exposer comme filtre.**

- **VIDÉO est faux à 25 %.** La regex contient `\bvideo\b`, qui attrape
  « video game », « jeux vidéo » et le nom du média *Video Games
  Chronicle*. 45 des 183 n'ont rien d'une vidéo : « GTA 6 On Track To
  Overthrow The Best-Selling **Video Game** Of All-Time », « Faut-il
  craindre une hausse du prix des **jeux vidéo** ». Sur une carte, un badge
  de travers fait hausser les épaules ; **comme filtre, un quart de faux
  serait inutilisable**. Resserrer ramène à 138 — et corrige du même coup
  45 cartes mal badgées aujourd'hui, ce qui vaut d'être fait même sans
  filtre.
- **SPÉCIALISTE est à 38 % du Netflix.** 95 des 251 viennent de « Google
  News (Netflix) », qui est une recherche thématique et non une rédaction
  spécialiste GTA 6. Les vrais spécialistes (RockstarMag, RockstarINTEL,
  GTA6 Times) font 156. Un filtre rendrait ce mélange visible d'un coup :
  c'est peut-être très bien, mais c'est une décision à prendre.
- **LEAK est propre** : 8 sur 8 à la vérification à l'aveugle.

**Où les mettre : PAS en onglet.** Mesuré en livrant « Actu majeure » : la
rangée du haut est à sa limite (sous 479 px ses deux boutons doivent déjà
rétrécir et passer à la ligne) et celle du bas aussi (deux media queries
rien que pour « RockstarMag »). Un sixième bouton ne rentre pas. La feuille
**Filtres** a la place, quatre sections déjà, et une pastille qui compte
les filtres actifs.

---

### 3.9 — Sept badges de plus

> **FAIT le 13/10/2026.** Sondé sur 8 378 titres avant d'écrire une ligne. Sept retenus : PC, LUCIA / JASON, PRÉCOMMANDE, PRIX, TAKE-TWO, RUMEUR, DATE DE SORTIE. Quatre écartés à la mesure : CARTE (« Vice City » attrape les maillots des Miami Heat), DÉMENTI (29 jours à zéro sur 31), BANDE-ANNONCE (déjà couvert par vidéo), RETARD (« report » est ambigu en français). Cliquables comme les trois autres, une couleur par badge, les neuf contrastes calculés avant le CSS.

**La densité, que j'avais annoncée en l'air.** J'avais dit qu'à quatre
badges on retomberait dans le problème de 3.3. Mesuré sur 3 589 articles :
les cartes sans badge passent de 52,5 % à 42,2 %, celles à trois ou plus de
3,0 % à 5,1 %, maximum six sur deux cartes. 1,3 point de coût, pas un
problème.

**Une seule boucle.** La carte et la chronologie parcourent `ORDRE_BADGES`
avec le même code. Neuf lignes recopiées auraient garanti qu'un ajout en
oublie une — ce qui était déjà arrivé à la vidéo.

---

### Ce que je recommanderais de faire en premier

**3.7 d'abord** — ce n'est pas une idée mais une dette, la décision est
prise, et c'est petit. Puis **3.2**, de l'assemblage pur qui sert tous les
jours et prépare le jour J mieux que n'importe quoi d'autre. **3.1** est le
problème plus grave mais demande une mesure avant de choisir les seuils.

3.3 à 3.5, 3.8 et 3.9 sont du confort réel, sans échéance. **3.6 est
annulée.**

Dans 3.8, le resserrage de la regex VIDÉO se tient tout seul : il corrige
45 cartes mal badgées aujourd'hui, sans attendre qu'on construise un
filtre.

---

### Ce qui a été LIVRÉ de cette rubrique

**L'onglet « 🔥 Actu majeure » (09/10/2026, PR #144).** Chronologie
complète des sujets couverts par trois rédactions ou plus, à côté de
« Tous les articles ». 50 articles, deux mois d'histoire, pastille de
non-lus.

Trois choses à en retenir pour les suivantes :

1. **Le profil qui marche** : le signal existait déjà à l'écran (le badge
   🔥) sans qu'on puisse agir dessus, la donnée était déjà publiée
   (`extraSources`), et c'était mesurable avant de construire. C'est ce
   dernier point qui a choisi la chronologie plutôt que le filtre du jour —
   12 jours vides sur 30.
2. **Un seul juge.** Le badge calculait « est-ce majeur » en ligne dans
   `renderCard`. Deux calculs séparés peuvent diverger sans qu'aucun
   contrôle ne le voie. `estMajeur()` est maintenant le seul à décider, et
   lit `hotThreshold` publié par le backend.
3. **La capture a servi à quelque chose.** À 320 px, « Actu majeure » était
   coupé de 50 px — et le texte ne débordait d'aucun bouton : `.tab` est en
   `white-space:nowrap` et `flex-shrink:0`, donc c'est la RANGÉE qui
   débordait. Le contrôle de débordement existant serait passé au vert. Il
   en mesure deux maintenant.

---

## 4. Ce que l'audit complet du 08/10/2026 a trouvé

Les 46 fichiers suivis, ~24 000 lignes. Analyse statique (AST Python,
extraction des 225 fonctions JS), relecture des chemins à risque, et
**mesure sur les données réelles** : 3 270 articles, 2 835 entrées de cache,
46 jours d'historique Git.

### Ce qui est sain — et c'est l'essentiel du résultat

**Code mort : zéro.** 225 fonctions JS, 88 fonctions Python de premier
niveau, toutes référencées. Aucun import inutilisé, aucun `except` nu,
aucun défaut mutable, aucun TODO.

**Intégrité des données : zéro anomalie** sur six contrôles indépendants de
`audit_donnees.py` — aucun lien hors http(s), **aucune collision de
`safeId`** sur 3 270 liens, aucune date aberrante, aucune entité HTML ni
mojibake dans les titres, aucune source orpheline, `extraSources` sain.
L'élagage de `source_link` est exact (0 article hors fenêtre n'en garde un),
et le cache de décodage est propre (0 valeur restée sur `news.google.com`).

`audit_donnees.py`, lui, a trouvé un vrai défaut que mes contrôles ne
cherchaient pas — voir **4.13**. C'est exactement ce pour quoi il existe.

**Trois pistes explorées qui ne sont PAS des problèmes**, à ne pas rouvrir :

- un lien `javascript:` ne peut pas devenir officiel (comparaison sur le
  nom d'hôte) ;
- un article promu majeur ne peut pas être élagué puis annoncé quand même
  (`item_protege` protège exactement la condition qui le rend majeur) ;
- `build_sources_health` et `echecs_decodage` ne rendent jamais `None` —
  faux positifs de mon analyseur (`return` nu dans une fonction imbriquée,
  `return` dans un `with`).

---

### 4.1 — Le filtre officiel diverge en mode de secours, sur LE mot qui compte

> **FAIT le 14/10/2026.** L'app a le même mécanisme que le robot : la source déclare un SUPPLÉMENT de mots-clés officiels, jamais une liste complète. `check_sources_sync.py` compare désormais ce champ source par source — vérifié capable d'échouer. Mesuré : la chaîne a cinq articles conservés dans tout le dépôt, tous déjà retenus par les six mots-clés de base, donc le supplément n'en fait entrer aucun de plus aujourd'hui. Il n'existe que pour celui qui n'est pas encore publié.

**Le constat le plus sérieux de l'audit, et le seul qui ait une échéance.**

`FEEDS` donne à la chaîne YouTube de Rockstar un mot-clé supplémentaire :

```python
"official_keywords_extra": ["trailer"],
```

Le commentaire juste au-dessus dit pourquoi : « Une vidéo intitulée
simplement *Trailer 3* ne contient aucun de ces mots-clés et serait
rejetée : **précisément le jour qui compte.** »

Le mode de secours de l'app (`filterFeedItems`, docs/index.html) n'a
**aucun mécanisme équivalent** : sa liste de six mots-clés officiels est
codée en dur, sans extension par source.

Le reste concorde — j'ai comparé : les six mots-clés de base sont
**identiques**, et les deux côtés filtrent sur le **titre seul**. L'écart se
réduit à ce seul mot, sur cette seule source. Mais c'est celui qui a été
ajouté exprès.

**Conséquence** : backend injoignable + vidéo appelée « Trailer 3 » =
l'app ne l'affiche pas. Deux conditions rares, que le mois de la sortie
maximise toutes les deux.

**Et rien ne le dirait.** `check_sources_sync.py`, dont c'est toute la
raison d'être, ne compare pas ce champ. Quatre champs de `FEEDS` lui
échappent : `garder_les_archives`, `max_entrees`, `tombe_la_nuit` (les trois
sans équivalent JS, légitimement) et `official_keywords_extra`.

**Correctif** : la donnée côté JS, **plus** la comparaison du champ dans
`check_sources_sync.py` pour que ça ne redérive pas.

---

### 4.2 — `readSet` n'a pas de plafond, et le message d'erreur conseille de détruire l'irremplaçable

> **FAIT le 14/10/2026.** Plafond à 8 000 liens, mesuré (300 octets par lien au neuvième décile, soit 2,3 Mo) — **relevé à 20 000 le 20/10/2026**, la mesure d'origine étant deux fois trop pessimiste : 149 octets au neuvième décile sur la sauvegarde réelle. Trois garde-fous : il ne s'applique qu'à la copie écrite sur l'appareil — la sauvegarde exportée garde tout ; on ne jette que les liens absents à la fois du fil et de l'archive, et seulement si les deux sont en mémoire ; et un lien encore affichable n'est jamais jeté, même au-dessus du plafond. Le message de quota ne conseille plus d'effacer les données du site, il renvoie vers l'export.

`seenMap` est plafonné à 2 000 entrées, `lastItems` à 300, dans les deux cas
avec un commentaire citant la limite de 5 Mo. **`readSet` a échappé au même
traitement** : c'est la seule structure qui croît sans borne, et la seule
dont le contenu ne se reconstitue pas.

Mesuré, en UTF-16 (ce que compte réellement le navigateur) :

```
seenMap    plafonné à 2000   0,47 Mo
lastItems  plafonné à  300   0,53 Mo
readSet    NON PLAFONNÉ      1,67 Mo aujourd'hui (3 270 liens)
                             -> il reste 4,00 Mo, soit ~19 600 liens
```

| échéance | liens lus | empreinte |
|---|---|---|
| aujourd'hui | 3 270 | 1,67 Mo |
| 19 novembre | 7 932 | 2,62 Mo |
| 31 décembre | 12 594 | 3,57 Mo |
| 1er mars 2027 | 19 254 | **4,93 Mo** |

À 111 articles/jour le quota tombe vers **début mars**. Mais si la sortie
fait monter le volume : à 600/jour, **27 jours** ; à 1 000/jour, **16
jours**. Le pire cas n'est pas théorique — « Tout marquer lu » ajoute
jusqu'à 500 liens d'un geste (`maxDisplay` vaut 500 par défaut et monte à
20 000).

**Le vrai problème est ce qui se passe ensuite.** Quand l'écriture échoue,
`storageSet` affiche : « Stockage local plein — […] **Vide les données du
site** pour repartir sur une base saine. » Suivre ce conseil détruit
`readSet` définitivement. La sauvegarde existe et contient bien `lus` (et
exclut correctement le jeton GitHub) — mais **le message ne la mentionne
pas**, et elle est dans un autre panneau. Au moment précis où il faut
exporter, l'app dit de supprimer.

**Correctif immédiat** : une phrase dans ce message. Le plafonnement de
`readSet` lui-même demande une mesure — borner sans faire réapparaître des
articles comme non lus, par exemple en ne gardant que les liens encore
présents dans le fil ou l'archive.

---

### 4.3 — `merge_feed.py` ne fusionne pas les champs cumulatifs ajoutés depuis

> **FAIT le 13/10/2026.** Les quatre clés ont chacune leur règle : union par (source, début) pour le journal, maximum entrée par entrée pour le compteur, la chaîne la plus longue pour l'historique, et pour les chronomètres de silence le nôtre mais avec le `depuis` le plus ancien et `alertee` en OU.

Le script de reprise après conflit de push fait `merged = dict(ours)` et ne
traite explicitement que **trois clés** : `items`, `total_articles`,
`attente_recap`.

Pour `attente_recap`, le piège est identifié et commenté sur place : « c'est
un CUMUL, et le nôtre a été calculé à partir d'un feed.json que le distant a
entre-temps dépassé ». Le même raisonnement s'applique maintenant à quatre
clés postérieures au script :

```
sources_incidents           cumulatif — le distant est perdu
sources_incidents_compte    cumulatif — le distant est perdu   (livré le 07/10)
sources_entries_history     cumulatif — le distant est perdu
sources_silence             cumulatif — le distant est perdu
```

Gravité faible : le workflow sérialise ses exécutions (`concurrency`) et le
checkout force `ref: main`. Mais c'est le même angle mort, laissé ouvert
pour les champs d'après.

---

### 4.4 — Le cache de décodage est perdu après un conflit de push

> **FAIT le 13/10/2026.** Le cache est mis à l'abri avant le `git reset --hard` et remis après. Les deux asymétries sont corrigées aussi : la fusion archive avec le même `exclure=` et allège `source_link`.

Dans la boucle de reprise de `update-feeds.yml` :

```bash
git reset --hard origin/main        # efface tout ce que le passage a écrit
python merge_feed.py ...            # réécrit feed.json, feed-recent.json, docs/archives
git add docs/feed.json docs/feed-recent.json docs/archives decode-cache.json
```

Le commentaire raisonne explicitement sur les archives effacées par le
`reset` (« ici elle compte double ») — mais `decode-cache.json`, ajouté à
cette ligne plus tard, n'est **pas** réécrit par `merge_feed.py`. Le
`git add` porte donc sur la version de `origin/main` : **c'est un
non-opérant**, et les liens décodés pendant le passage sont perdus.

Sans gravité pour le fil publié (les liens décodés sont déjà dans les
articles) : le passage suivant re-décode. Mais c'est du réseau payé deux
fois, sur le composant qui est précisément tombé le 3 octobre.

Deux autres asymétries du même chemin, auto-réparées au passage suivant :
`merge_feed.py` archive **sans** le `exclure=` que `main()` applique (pages
Rockstar hors langue, cotations crypto), et n'élague pas `source_link`.

---

### 4.5 — ~~`main()` jamais exécutée par un test~~ — RÉGLÉ le 09/10/2026

De loin la plus grosse fonction du dépôt — trois fois la suivante
(`collect_feed_items`, 302 lignes). Elle décide de tout ce qui est publié.

**Aucun test ne l'exécute.** Deux tests ouvrent `fetch_feeds.py`, découpent
le texte à partir de `def main(` et vérifient que des chaînes s'y trouvent :

```python
check('"sources_incidents": journal_incidents' in corps, ...)
```

Tout ce qu'elle orchestre est bien testé **isolément** ; l'orchestration,
non. Un test qui lit du texte ne peut attraper ni un ordre d'opérations
inversé, ni une mauvaise variable passée, ni un chemin d'exception.

La fragilité est vécue, pas théorique : le 07/10, renommer une variable
locale de `compte_incidents` en `compteur_incidents` a cassé un test alors
que le comportement était rigoureusement identique.

`main()` prend ses entrées de `load_feed()` et du réseau, et
`fetch_all_feeds` a déjà un paramètre `collecte` injectable : **un test qui
l'exécute de bout en bout sur un faux fil est à portée.**

**C'est fait.** `test_un_passage_complet_du_robot`, 18 vérifications, moins
d'une seconde. Trois choses seulement sont neutralisées — `collect_feed_items`
(la feuille réseau), `fetch_missing_images`, et `HOST_PAUSE` (une seconde de
politesse par requête, 8,5 s par passage pour ne rien vérifier). Tout le
reste s'exécute, dans un répertoire jetable.

Ce que seul le passage complet montre : la déduplication de bout en bout
(deux reprises entrent par deux sources, ressortent en une, la perdante
gardée en source supplémentaire — c'est l'ordre de `FEEDS` qui décide), le
report de l'état cumulatif, l'exactitude de `new_this_run`, l'écriture
simultanée des quatre fichiers, le fait que l'archive n'hérite pas de ce
que le fil écarte, et **l'idempotence** : un second passage n'ajoute ni ne
perd rien.

Les deux contrôles sur le texte de `main()` restent : ils vérifient un
ORDRE d'instructions que le résultat seul ne montre pas. **4.6 reste donc
ouvert**, mais avec un argument de moins.

---

### 4.6 — 55 assertions portent sur du texte source

> **NON FAIT, délibérément (13/10/2026).** Le constat est juste, mais convertir 38 tests verts est un gros remaniement à faible gain — la suite navigateur couvre déjà ces comportements, et réécrire des tests verts est le meilleur moyen d'en casser un sans s'en apercevoir.

38 tests sur 123 inspectent du texte plutôt que du comportement. Une partie
est légitime — le README ne citant que des constantes réelles, les workflows
épinglant leurs dépendances, les contrastes CSS : là, **le texte EST
l'artefact**.

Mais une bonne part pose des assertions sur le JS
(`"demandeConfirmation(" in corps`, `"readSet.has(i.link)" in corps.split(…)`)
alors qu'une suite navigateur de 331 contrôles existe et pourrait les
vérifier en les exécutant. Coût : un renommage anodin casse un test vert, et
une régression qui préserve le texte passe.

---

### 4.7 — `hot_count` est publié et lu par personne

> **FAIT le 13/10/2026.** Le test compare désormais `hot_count` au fichier complet, comme le README l'affirmait déjà — la phrase devient vraie au lieu d'être affaiblie.

Écrit une fois (`fetch_feeds.py:4195`), **relu nulle part** : ni le robot,
ni l'app, ni Discord, ni le push, ni l'audit, ni un test. Vestige de la
ligne d'état, qui a fini par n'afficher que durée / nouveaux / sources.

Deux octets : le coût n'est pas la place. Le coût est que le README
(ligne 2278) décrit un test qui « compare `total_articles` **et
`hot_count`** au fichier complet » — or **ce test ne couvre que
`total_articles`**. La documentation décrit une protection à moitié
existante.

---

### 4.8 — Dérive documentaire

> **FAIT le 13/10/2026.** Les nombres sont RETIRÉS plutôt que corrigés : ils vivent dans `len(FEEDS)` et `sources_count`. Un test interdit qu'un compte de sources revienne dans la docstring.

La docstring de `fetch_feeds.py`, les vingt premières lignes du fichier
principal, celles qu'on lit en premier :

| écrit | réel |
|---|---|
| « les mêmes **35** que dans le tracker HTML » | **63** sources (35 est le nombre de *mots-clés*) |
| « contacter **34** flux » | **63** |

Et `.github/dependabot.yml` : « une montée de version qui casserait les
**130** vérifications » → **1 709**.

Le garde-fou contre ce genre de dérive existe
(`test_readme_ne_cite_que_des_constantes_reelles`) mais sa portée s'arrête
aux **constantes du README** : ni les nombres, ni les docstrings des autres
fichiers.

---

### 4.9 — 21 vignettes ne s'afficheront jamais

> **FAIT le 13/10/2026** (26 au moment du correctif). `https_les_vignettes()` les repasse en https à chaque passage. On ne perd rien à essayer : l'image est déjà bloquée comme contenu mixte.

21 articles portent une image en `http://`. L'app est servie en HTTPS :
c'est du **contenu mixte**, le navigateur les bloque. `onerror` les masque
proprement, donc ça dégrade bien — mais ce sont 21 cartes sans vignette pour
une raison purement mécanique. Presque toutes viennent de deux domaines
(`gamekyo.com`, `geeknplay.fr`) et se réduisent à ~5 URL distinctes.

Cinq articles ont aussi un **lien** en `http://`, dont deux sur
`store.rockstargames.com` — correctement reconnus officiels (la comparaison
porte sur l'hôte), donc sans incidence.

---

### 4.10 — `.gitignore` ne couvre pas `.env`

> **FAIT le 13/10/2026.**

Deux lignes : `__pycache__/` et `*.pyc`. Rien n'empêche un `.env` local de
partir dans un dépôt **public**. Rien n'a jamais fuité — vérifié sur tout
l'historique — mais c'est la protection la moins chère du dépôt, et elle
manque.

---

### 4.11 — PyPI est épinglé à l'exact, les Actions au tag majeur

> **FAIT le 13/10/2026.** Toutes les Actions sont épinglées au SHA de commit, avec `# v7` pour que Dependabot continue de les suivre. Un test refuse toute référence qui ne soit pas 40 caractères hexadécimaux.

`requirements.txt` fige **tout le graphe**, avec trente lignes de
commentaire expliquant pourquoi (l'incident `selectolax` du 03/10). Les
workflows, eux, utilisent `actions/checkout@v7` — un tag mobile. Dependabot
surveille les deux, mais il signale une *nouvelle version*, pas un *retag*
de `v7`. Seule asymétrie avec la politique affichée du dépôt.

---

### 4.12 — Le garde-fou de publication ne protège que les articles

> **FAIT le 13/10/2026.** Deux règles grossières : un champ cumulatif ne peut pas disparaître, et le journal des incidents ne peut pas tomber de moitié d'un coup.

`valide_avant_ecriture` vérifie la structure, les liens, les titres, les
doublons et la perte massive — **sur `items` uniquement**. Un bug qui
viderait `sources_incidents` ou ferait reculer le compteur publierait en
silence. Choix de portée défendable (les articles sont le produit), mais il
mérite d'être nommé.

---

### 4.13 — Trois articles vivent dans deux tranches d'archive à la fois

> **RÉGLÉ le 13/10/2026.** Ils étaient **six** au moment du correctif, contre trois le 09/10 : l'écart grandissait tout seul. `feed_store.dedoublonne_archives()` fait désormais respecter l'invariant « un lien n'est rangé que dans un mois » sur toute l'archive, à chaque passage, entre `archiver` et l'écriture de l'index — la copie la plus récente gagne. Mesuré sur l'archive réelle : 4647 → 4641, deux mois réécrits, rejeu à zéro. Voir le README, « Un article republié restait dans deux mois ».

**Le seul défaut VIVANT trouvé par l'audit** — et c'est `audit_donnees.py`
qui l'a signalé tout seul, ce qui est plutôt une bonne nouvelle :

```
⚠ L'index annonce un total différent de ce qu'il contient
     index : 4123 articles
     fichiers : 4120 articles
```

Trois liens apparaissent dans **deux tranches mensuelles**, avec **deux
dates différentes** :

| lien | tranche | date |
|---|---|---|
| `lacremedugaming.fr/…-boite-v` | `2026-09.json` | 10/09 |
| | `2026-10.json` | 07/10 |
| `lacremedugaming.fr/…-7-nouvelle` | `2026-09.json` | 10/09 |
| | `2026-10.json` | 07/10 |
| `mashable.com/…netflix-extended-look` | `2026-08.json` | 27/08 |
| | `2026-10.json` | 07/10 |

**Mécanisme** : la date de l'article a changé entre deux archivages (la
source a republié avec un nouveau `pubDate`). `archiver` l'écrit dans
`mois_de(item)`, donc dans la tranche du **nouveau** mois, et **rien ne le
retire de l'ancienne** : son `exclure=` « ne s'applique qu'aux mois que
`items` touche », et l'ancien mois n'est plus jamais relu.

**Ce que ça fait vraiment** : l'app déduplique sur le lien au chargement
(`connus.has(item.link)`), donc **aucune carte en double à l'écran**. Mais
elle garde la **première** occurrence rencontrée : pour ces trois articles,
la date affichée dépend de l'ordre de chargement des mois. Et l'index
annonce 3 articles et un poids qui n'existent pas.

3 sur 4 120, soit 0,07 % — mais ça **s'accumule**, et c'est apparu entre le
07 et le 08/10.

---

### 4.14 — Une décision à prendre : les pages Rockstar en italien et en espagnol

> **TRANCHÉ le 09/10/2026, et reconduit le 13/10.** `it`, `es`, `br` puis `ru` ont rejoint `LANGUES_ROCKSTAR_ECARTEES` le 09/10 ; `zh`, signalé par l'audit quatre jours plus tard, l'a rejointe le 13/10 — c'était la **sixième** copie du même article des stations de radio. L'analyse ci-dessous reste lisible pour la trace, mais sa conclusion (« les équivalents anglais ne sont pas dans le fil ») s'est révélée fausse à la vérification du 09/10. Le mécanisme tient : l'audit nomme la langue, elle coûte une ligne.

`audit_donnees.py` signale deux préfixes de langue jamais vus, avec la
consigne « à ajouter à `LANGUES_ROCKSTAR_ECARTEES` si ce n'est ni de
l'anglais ni du français » :

```
/it/ : 1 lien   store.rockstargames.com/it/…/buy-gta-vi-album-standard-vinyl
/es/ : 1 lien   rockstargames.com/es/newswire/…/the-music-of-grand-theft-auto-vi…
```

**Suivre cette consigne aurait coûté du contenu.** J'ai vérifié : les
équivalents anglais de ces deux annonces **ne sont PAS dans le fil**. Ces
pages localisées en sont la seule copie. `LANGUES_ROCKSTAR_ECARTEES` ne
vaut que `('de', 'mx')` — c'est une liste de REFUS, pas une liste
d'autorisation, et c'est précisément ce qui a évité la perte.

**Le vrai risque est en novembre.** Rockstar publiera en huit langues, et
chaque page localisée est `official: True`, donc une notification. Le
`NOTIFS_OFFICIELLES_MAX` plafonne les notifications (5 à l'écriture de
cette fiche, **10** depuis la première répétition générale), mais rien ne
regrouperait les huit pages dans le fil : les URL diffèrent, et la fusion
par similarité de titre ne les attrapera que si le titre reste en anglais
(ce qui est le cas de ces deux-là, pas forcément des suivantes).

**Décision à prendre, pas un bug** : ne rien faire (on garde tout, au risque
de voir la même annonce huit fois), ou regrouper les pages Rockstar sur
l'identifiant d'article plutôt que sur l'URL complète. À mesurer sur
l'historique avant de choisir.

---

### L'ordre dans lequel je ferais ça

1. **4.1 — le mot `trailer` en mode secours.** Petit, daté, et c'est le
   scénario du jour de la sortie.
2. **4.2 — la phrase du message de quota.** Ajouter « exporte d'abord ta
   sauvegarde » avant « vide les données du site ». Le plafonnement de
   `readSet` demande une mesure et peut attendre ; la phrase, non.
3. **4.8 et 4.10** — dix minutes à deux : la docstring, le
   `dependabot.yml`, et `.env` dans `.gitignore`.
4. ~~**4.5** — le test qui exécute `main()`.~~ **Fait le 09/10/2026.**

~~Puis **4.13** (trois articles en double dans l'archive) et **4.14** (la
décision sur les pages Rockstar localisées, à mesurer avant novembre).~~
**Les deux sont faits le 13/10/2026.**

4.3, 4.4, 4.6, 4.7, 4.9, 4.11 et 4.12 sont réels mais sans urgence.

---

## La deuxième répétition générale — 14/10/2026

Rejouée parce que presque tout ce qui touche au volume avait changé depuis
la première : plafond d'historique à douze mille, plafond de notifications
à dix, neuf badges calculés par article, découpage adaptatif du fil,
chronologie des officiels, plafond des articles lus.

**Rien n'a cassé.** Aucune erreur JavaScript, aucun garde-fou franchi,
aucune notification en trop. Les quatre chiffres à retenir :

- le robot reste **sous cinq minutes** dans toutes les configurations
  éprouvées à 1 800 articles/jour, et à 17,9 s avec un fil réaliste ; le
  seul cas qui dépasse est le pire cas théorique (3 600 articles reçus,
  sujets presque tous distincts) à **12 min 29**, toujours très en dessous
  d'un cron horaire ;
- l'app ouvre en **173 ms** même avec douze mille articles chargés, et les
  neuf juges de badge coûtent **27 ms** sur tout le fil ;
- le stockage local plafonne à **3,26 Mo sur ~5** au pire cas honnête ;
- les notifications plafonnent à **douze messages**, quelle que soit la
  rafale.

**Ce qui n'a PAS été atteint** : le plafond de douze mille articles. Un jour
de pic comprime le fil au lieu de le gonfler — la fusion rétroactive
absorbe les reprises. C'est la fenêtre de trente jours qui lie.

**Le seul coût notable** : « Tout charger » demande **9,3 Mo** au plafond,
contre 2,8 aujourd'hui, et fige l'interface quatre secondes. Rien n'est
cassé, mais c'est le chiffre à connaître avant de presser le bouton en
données mobiles le 19 novembre.

---

## Ce qui a été fait le 14/10/2026

Six lots, et le gel décidé en cours de route.

1. **4.1 et 4.2**, les deux derniers points de l'audit : le mode de secours
   sait étendre ses mots-clés officiels, et la liste des articles lus a un
   plafond.
2. **La deuxième répétition générale.** Rien n'a cassé. Le plafond de douze
   mille n'est jamais atteint : un jour de pic comprime le fil au lieu de
   le gonfler.
3. **Deux durcissements**, puis **gel** : garde-temps du robot à 45 min
   (12 min 29 mesurées au pire cas), et « Tout charger » annonce son poids.
4. **Un bouton mort pendant 8 à 23 secondes**, trouvé en chronométrant à la
   demande d'Antoni. Trois endroits écrivaient dans la même ligne ; le
   rendu du fil passait toujours en dernier.
5. **La relecture à froid des chemins du jour J.** Un défaut :
   `discord_notify` pouvait emporter la notification push, les deux canaux
   n'étant indépendants qu'en intention.
6. **Le README annonçait une fenêtre qui n'existe plus** — quatre chiffres
   faux, dont trois dans « Limites connues et assumées ». Un contrôle les
   compare désormais au code.

**Rien n'était ouvert au soir du 14/10** — voir plus bas le 15/10, qui a
rouvert un point. Les neuf pistes d'interface (3.1 à 3.9) et
les quatorze points de l'audit sont livrés ou clos à la mesure. Le code est
gelé : correctifs seulement jusqu'au 19 novembre.

**Ce qui reste, et qui n'est pas du code** : vérifier la portée réelle du
jeton d'accès personnel (`gta6-backend` seul, Contents en lecture-écriture
et rien d'autre), et une troisième répétition vers le 10 novembre, avec les
données d'alors.

---

## Ce qui a été fait le 15/10/2026

**Un seul lot, parti d'une question d'Antoni** : « Pourquoi j'ai 10 articles
non lus, ça me dit que depuis la dernière visite il y a que 5 nouveaux ? »

Ni l'un ni l'autre des deux compteurs n'était faux : le fil rejouait les
mêmes articles. Relu dans les 29 versions successives de `docs/feed.json`
du 14/10 — les vrais commits, pas une simulation — **337 articles sont
sortis de l'historique dans la journée et 113 sont revenus**, par paquets,
chacun juste après une descente de la fenêtre.

La cause : le débit se mesurait par **âge glissant** depuis l'instant du
passage, donc la cible bougeait avec l'heure (3 390 → 4 830, 14 descentes
dans la journée). Chaque descente élaguait *et* relevait le plancher
d'entrée — même calcul — donc refusait des articles du jour même.

Livré :

1. **Le débit se mesure en journées civiles**, fuseau de Paris. Sur les
   mêmes 29 passages réels : cible **4 170 partout, zéro descente**.
2. **Une mémoire des élagués** (`elagues-recents.json`, 15 jours) : un
   article resservi par sa source reprend sa place sans recompter comme
   neuf. Filet, au cas où la fenêtre bouge pour une vraie raison.
3. **Un contrôle qui verrouille l'amplitude**, vérifié capable d'échouer.
4. Au passage : la suite navigateur plantait sur une trace de pile au lieu
   de rendre son verdict quand le fil servi datait de la veille.

**NON LIVRÉ, et c'était validé** : le troisième morceau prévu — faire
rétrécir la fenêtre par petits pas. Écrit deux fois, retiré deux fois. Un
pas fixe dépend de la fréquence des passages, réglée hors du dépôt (30
jours demandés, 39 obtenus) ; un pas proportionnel casse l'équivalence qui
porte le filtre d'entrée (le plancher et le plafond doivent donner le même
résultat). Cinq contrôles l'ont dit. La correction du point 1 supprime la
cause ; ce pas-là n'aurait été qu'une ceinture, et une ceinture qui casse
autre chose ne se met pas.

**Ce qui restait ouvert au soir du 15/10** : le bloc « Ce que j'ai raté »
comptait les articles par leur **date de publication**, pas par le moment
où ils sont **apparus** dans le fil. **Livré le 16/10**, voir la section
suivante — et par un champ publié par le robot plutôt que par une trace
locale, la mesure ayant montré que la trace locale est vide exactement
quand elle sert : appareil neuf, cache vidé, navigation privée.

---

## Ce qui a été fait le 16/10/2026

**Le dernier point ouvert du dépôt est livré** : le bloc « Ce que j'ai
raté » compte désormais ce qui est **apparu**, et non ce qui a été publié.

Le robot écrit `vu_le` — l'instant où il découvre l'article — au seul
endroit où un article est reconnu réellement neuf. Les articles déjà
publiés n'auront jamais ce champ ; l'app retombe sur leur date et le fil se
remplit en quelques jours.

**Un chiffre que j'avais annoncé et qui était faux.** J'avais dit « 10 %
des arrivées ont plus de 24 h de retard, soit ~16 par jour ». La
quasi-totalité de ces 10 % sont des articles que l'app ne charge jamais :
`feed-recent.json` garde les 300 plus récents **par date**, et ces
arrivants tardifs ont 35 jours d'âge médian. Dans la fenêtre réellement
chargée, le retard concerne **25 articles par semaine au-delà de 12 h et 7
au-delà de 24 h** — un à quatre par jour selon le rythme de visite. Le lot
reste justifié, mais pour ce gain-là, pas pour celui que j'avais annoncé.

Livré avec :

1. **Les deux compteurs côte à côte** dans le bilan. « 10 non lus » contre
   « 5 nouveaux » : les deux avaient raison, et l'écart passait pour un
   bug. Il est maintenant lisible d'un coup d'œil.
2. **Un arrivant en retard dit son âge** — « paru le 6 octobre » — pour
   qu'on ne le prenne pas pour une dépêche du jour.
3. **Un bouton « J'ai tout vu »**, qui s'ajoute au repère posé à la
   fermeture au lieu de le remplacer.
4. **Le piège du revenant**, créé par le correctif de la veille : un
   article resservi aurait pris un `vu_le` tout neuf. Il prend la date de
   son élagage.

**Écarté, mesure à l'appui** : repêcher dans le fichier allégé les ~5
articles par jour qui arrivent hors fenêtre. Ce sont majoritairement des
fiches produit du Rockstar Store et des reprises Google News d'il y a un
mois, et il aurait fallu changer la règle du fichier que l'app charge.

### Et dans la foulée, les trois PR Dependabot

Antoni les a sorties du lot : trois PR ouvertes, trois sorts différents.

- **#157 pycparser 3.0 → 3.11** — fusionnée. Transitive de `cffi`, qui la
  requiert sans borne, quatre suites vertes. Rebasée d'abord sur le
  nouveau `main` pour que le garde-fou ci-dessous tourne dessus.
- **#156 multidict 6.9.1 → 7.1.0** — fermée. `aiohttp 3.14.4` exige
  `multidict<7.0,>=4.5` : le `pip install` échoue avant les tests. Ce
  n'est pas le code qui refuse, c'est la résolution des dépendances.
- **#150 selectolax 0.4.13 → 1.0.0** — fermée. C'est le paquet et la
  version exacts de la panne du 03/10. Vérifié le jour même :
  `googlenewsdecoder` est toujours en 0.2.1 (publiée le 20/09) et importe
  toujours `selectolax.parser`, sans borne haute de son côté.

**ET C'EST LA PR #150 QUI A RÉVÉLÉ LE VRAI DÉFAUT : elle était VERTE.**
Les quatre suites passaient avec le décodeur cassé. Le repli est
volontaire — sans décodeur le robot doit continuer de tourner, donc rien
ne plante — et les deux seules assertions qui parlaient du décodeur
portaient sur le TEXTE de `fetch_feeds.py`, pas sur le fait que l'import
réussisse. Un clic et la panne de trois jours revenait à l'identique.

`test_le_decodeur_google_news_est_vraiment_la` exige désormais
`HAS_DECODER is True`, que `selectolax.parser` réponde, et exerce deux
fonctions pures du décodeur **hors ligne** (la suite ne fait pas de
réseau). Vérifié capable d'échouer en simulant selectolax 1.0 par un faux
paquet n'exposant que `lexbor` : quatre contrôles au rouge, avec le
message mot pour mot du 03/10.

**Laissé de côté, et c'est une question ouverte pour Antoni** : Dependabot
réouvrira une PR selectolax à la prochaine version. On pourrait l'ignorer
dans `.github/dependabot.yml`. Pas fait : avec le contrôle, une telle PR
vire au rouge toute seule — c'est du bruit, plus un danger — et l'ignorer
ferait manquer le jour où le décodeur passera à `selectolax.lexbor`.

### Le compteur avait six heures de retard

Antoni, en passant : « le jeu sort le 19/11 à 00 h 00 heure de Paris ». La
constante valait minuit à **New York** — 6 h du matin à Paris — sur la foi
d'un commentaire disant « siège Rockstar/Take-Two », supposition jamais
sourcée et que rien ne vérifiait. Le 19 à 00 h 30, pendant qu'on y joue, le
compteur aurait annoncé « C'EST AUJOURD'HUI — 5h 29m ».

La réponse était dans le fil que l'app collecte elle-même depuis le
07/09/2026 : déverrouillage à **minuit heure locale**, par vagues, la
Nouvelle-Zélande à 11 h 00 UTC le 18 — chiffre qui recoupe exactement
UTC+13. Corrigé en `2026-11-19T00:00:00+01:00`, et le contrôle regarde
désormais la borne des deux côtés de minuit.

### L'après-19-novembre, décidé

Rien n'était prévu pour le lendemain de la sortie : le compteur affichait
« GTA 6 est sorti ! » et se figeait là pour toujours. Antoni a tranché
pour **un compteur à l'envers** — « Sorti depuis 3 jours ».

Écrit tout de suite bien que le code soit gelé, et c'est délibéré : le
bloc est inerte avant le 19 novembre, donc il ne touche à rien de ce qui
tourne d'ici là, et il évite d'improviser une modification le 20 au matin.

Trois autres décisions prises au passage, toutes dans le sens du statu
quo : **gel strict** d'ici la sortie (correctifs seulement, plus la
répétition du 10 novembre) ; **pause nocturne inchangée**, levée du 18 au
20 novembre seulement — les annonces Rockstar passent de toute façon la
nuit ; **Dependabot laissé libre** de reproposer selectolax, puisque le
contrôle du décodeur fait virer une telle PR au rouge et que le jour où
elle deviendra verte sera le signal que le verrou peut sauter.

### La carte nomme enfin l'éditeur — 16/10/2026

Antoni demandait des idées d'options. La mesure a répondu autre chose :
**87 % des cartes chargées disaient « Google News »** (262 sur 300, et les
dix premières toutes les dix) alors que l'app connaissait déjà le vrai
média. `mediaDe()` existait, mesurée sur 1 437 titres, et n'était appelée
que par les statistiques. Branchée sur la carte, l'aperçu et la
chronologie ; le titre perd son suffixe redondant ; la ligne « + N autres
sources » nomme le domaine au lieu de l'agrégateur.

Rien à inventer, rien côté robot, rien dans le format publié.

### Le panneau du compte à rebours — 16/10/2026

Demandé par Antoni : appuyer sur le compte à rebours ouvre son détail —
décomposition en mois / semaines / jours / heures / minutes / secondes,
équivalences, barre depuis l'annonce du jeu (04/02/2022) et heure exacte
de sortie. La Nouvelle-Zélande a été proposée et écartée.

Trois pièges nommés avant d'écrire, trois contrôles : le débordement de
`setMonth` (31 janvier + 1 mois = 3 mars), l'intervalle de la seconde qui
tourne et qu'il faut couper à la fermeture, et la cible tactile qui ne
peut PAS s'étendre vers le bas — un bouton de l'en-tête commence 14 px
plus bas.

Ajouté dans la foulée : un **compteur de dodos**, un délire d'Antoni avec
un ami. Un dodo est une NUIT, donc un minuit à traverser — et celui de la
sortie ne compte pas, puisqu'on joue au lieu de dormir. La version naïve
par division se trompe sur les cinq cas éprouvés, changement d'heure
compris.

### Les trois plafonds du stockage — 20/10/2026

Liens lus **8 000 -> 20 000**, articles déjà vus **2 000 -> 4 000**. Les
deux étaient pleins ou presque sur la sauvegarde réelle d'Antoni.

Deux mesures ont corrigé des chiffres faux : un lien lu pèse 149 octets
au neuvième décile et non 300 (comptage UTF-16), et une entrée « vue »
pèse 414 octets parce qu'elle porte tout le résumé de l'article, pas un
horodatage.

5 000 entrées vues avait été demandé d'abord : en additionnant les trois
réserves au pire cas, ça donne 5,12 Mo, au-delà du quota. 4 000 tient à
4,75 Mo, 0,25 de marge, assumé.

`test_budget_du_stockage` fait respecter la somme : il lit les trois
constantes et refuse qu'elles franchissent 5 Mo. Éprouvé en le cassant
des deux côtés.

### Revue d'améliorations du 24/10 — où elle en est (27/10/2026)

Antoni a choisi de tout faire. **Fait** : `CLAUDE.md` et le nom de média qui
était une URL (voir le README, « Revue d'améliorations, première tranche »).
**Reste, dans cet ordre** :

1. ~~**Vecteurs de test partagés Python/JS**~~ — **FAIT le 27/10/2026** (voir le README, « Des vecteurs partagés ») : `nettoie_resume` ↔
   `nettoieResume` et la regex du suffixe de média existent en double et
   seule leur présence est vérifiée. Un fichier d'entrées/sorties lu par les
   deux suites ferait échouer toute divergence. Reprend le cas tech-insider.
2. **Mesurer `og:description` sur 24 h** — **CODÉ le 27/10/2026, à LIRE** (voir le README, « La mesure d'`og:description` ») : après 24 passages du robot suivant le déploiement, additionner les lignes `[og:description]` du journal et décider si on conserve un extrait. Énoncé d'origine : : une ligne de journal dans
   `fetch_og_image`. 85,5 % des résumés sont vides, donc le bouton d'aperçu
   n'existe que sur 14,5 % des cartes. On ne décide qu'après la mesure, et ce
   chantier veut une mini-spec (plafond de requêtes, extrait tronqué, jamais
   le texte complet).
3. ~~**Temps par source dans `sources_health`**~~ — **FAIT le 27/10/2026** (voir le README, « Le temps de chaque source »). Reste à LIRE les vraies durées au prochain passage du robot : : le robot a doublé de durée
   les 22 et 23/10 (36 s → 70 s) puis est revenu à 36 s le 27 ; on ne peut
   pas dire pourquoi, aucun temps n'est enregistré.
4. ~~**Retirer `source_link`**~~ — **ABANDONNÉ le 27/10/2026** : l'app s'en sert (`migreLiensDecodes`), voir le README, « `source_link` : je proposais de le retirer, et j'avais tort ». Antoni garde les 7 jours. Ancien énoncé : : 19 % du fil brut, 24,7 % servi, **zéro**
   décodage évité (950 sur 950 sont dans `decode-cache.json`).

**Non vérifié, et ça compte** : que GitHub Pages **compresse le JSON**. La
recherche n'a renvoyé que de la documentation GitLab. Sans compression le
fil complet pèse 3,3 Mo, pas 0,8 ; le premier écran n'a de toute façon besoin
que de `feed-recent.json` (0,33 Mo brut). Se vérifie en 30 secondes dans
l'onglet Réseau de Chrome, colonne « Content-Encoding ».

**Écartés, avec leurs chiffres** : découper `index.html` (459 Ko, 295
fonctions, mais 27 tests Python lisent son texte, plus `check_sources_sync`
et le précache du service worker) ; sortir les commits du robot de `main`
(déjà tranché) ; tags et versions sémantiques (un seul utilisateur, et
`CACHE_NAME vN` joue déjà ce rôle).

**Corrigé en route** : le badge « ACTU MAJEURE » à 1,92:1 en thème clair, qui
faisait passer la CI de toutes les PR au rouge dès que le fil contenait un
article à trois sources. #201 et #202 (Dependabot) étaient rouges pour cette
seule raison ; à relancer une fois cette PR fusionnée.

En attente aussi : trois PR Dependabot (#200 `certifi`, #201
`actions/setup-python`, #202 `soupsieve`).

### Les résumés d'articles — 20/10/2026

Signalé par Antoni : « ya des bugs dans les descriptions ». Deux défauts,
et une erreur à moi découverte en les mesurant.

| | |
|---|---|
| entités HTML affichées telles quelles | **3 700 / 4 235 · 87,4 %** — décodées à la collecte et rétroactivement |
| résumé = titre + nom du média | **3 626 / 4 235 · 85,6 %** — vidés, le bouton d'aperçu disparaît tout seul |

Le seuil des 25 caractères est **mesuré** : le plus long nom de média
collé du fil en fait exactement 25, et aucun des 609 résumés conservés ne
commence par son titre.

**Mon erreur** : j'avais écarté `support.rockstargames.com` le matin même
en affirmant que Google News n'indexe pas les pages d'assistance. Cinq
articles de ce domaine étaient déjà dans le fil. La source est ajoutée,
et un contrôle vérifie désormais la prémisse au lieu de me croire.

### Trois préparatifs pour l'après-sortie — 20/10/2026

Trois décisions d'Antoni, prises sur propositions chiffrées.

| | tranché |
|---|---|
| les titres vont raconter le jeu | **mode sans spoiler** : flouter, un geste révèle ; liste pré-remplie, **allumé par défaut** |
| le récap dira « +180 articles » toutes les heures | après la sortie, il ne part que s'il y a un **officiel** ou une **actu majeure** ; la DATE décide, pas un interrupteur |
| les soluces et les tests n'ont pas de source | **six requêtes** ajoutées maintenant, muettes jusqu'au 19 |

J'avais écarté `support.rockstargames.com` en affirmant que Google News
n'indexe pas les pages d'assistance. **C'était faux** — cinq articles de
ce domaine sont déjà dans le fil. Corrigé le soir même, la source est
ajoutée.

**Revirement du soir même sur le mode sans spoiler** : livré éteint, il
est allumé par défaut depuis. La liste voile déjà 41 articles sur 4 350
(0,9 %) et ce ne sont pas des faux positifs — les fuites racontent la
fin du jeu un mois avant la sortie.

Et une quatrième question, tranchée en « mesurer d'abord » : **le poids du
fil n'est pas un problème**. J'avais annoncé 9,6 Mo au plafond, c'était la
taille NON COMPRESSÉE ; servi en gzip, le fil fait 0,79 Mo aujourd'hui et
2,24 Mo au plafond de 12 000. `MAX_HISTORY_SIZE` ne bouge pas, le fil
n'est pas découpé par mois.

**Reste ouvert, non fait** : `source_link` pèse 11,5 % du fichier et ne
sert qu'au mode de secours — le retirer rendrait 0,27 Mo bruts. Proposé,
pas tranché.

**Toujours à remesurer après le 19** : les douze motifs de catégorie, et
le seuil de l'onglet « Actu majeure » (0 à 1,7 % des articles aujourd'hui
— après la sortie il peut aussi bien déborder que rester vide, et je ne
sais pas lequel).

### Douze catégories d'article pour l'après-sortie — 20/10/2026

Demandées par Antoni : « test, astuces, tuto, gameplay... ». Livrées en
badges, pas en onglets — les deux rangées sont pleines depuis le 16/10.
TEST, SOLUCE, ASTUCE, MISE À JOUR, BUG, MOD, ONLINE, PERFORMANCES,
TROPHÉES, VENTES, GAMEPLAY, SPEEDRUN.

**La limite est dite** : le fil est pré-sortie, donc les motifs n'ont pu
être éprouvés que sur leurs faux positifs d'aujourd'hui. J'avais proposé
d'en livrer trois maintenant et de mesurer les autres le 22 novembre sur
le corpus réel ; Antoni a tranché « tout maintenant, quitte à corriger ».
**À remesurer vers le 22/11** — c'est la seule chose que ce lot laisse
ouverte.

Trois choses trouvées en chemin, toutes mesurées :

- **le nom du média polluait les badges d'octobre** : 3 406 titres sur
  4 225 finissent par « - Nom du média », et le badge PC se posait sur
  21 articles à cause de *PC Gamer* et *PC Astuces*. Tous les juges
  lisent désormais le corps du titre ;
- **GAMEPLAY était un doublon total de VIDÉO** (97 sur 97). Je l'avais
  dit avant ; il a été demandé quand même. `\bgameplay\b` est donc sorti
  de VIDÉO, qui y gagne : 342 → 271, les 71 écartés relus, aucune vraie
  vidéo perdue ;
- **la boucle de rendu des badges existait en deux exemplaires**, carte
  et chronologie. Une seule fabrique désormais.

Deux familles visuelles, choix d'Antoni : alerte en aplat, catégorie au
trait. Densité mesurée avec les vingt et un badges : 67 % des cartes n'en
portent aucun, une seule en porte cinq.

**Et une couleur par catégorie**, demandée le jour même contre mon avis
(j'avais livré un trait neutre en écrivant qu'une douzième couleur ne se
retiendrait pas). Douze tons à 30° l'un de l'autre, déclinés PAR THÈME —
une catégorie est au trait, sa couleur s'écrit donc sur la carte, et
aucun ton unique ne tient 4,5:1 sur le blanc et sur le #10151a. Les deux
paires les plus proches font une cinquantaine d'unités RVB, et le
contrôle le dit plutôt que de le cacher.

### La répétition post-sortie, et ses trois défauts — 20/10/2026

Le panneau du compteur rendu à quatre instants simulés autour du
19 novembre. Rien ne casse. Trois défauts d'affichage, visibles seulement
ce soir-là ; Antoni a tranché sur chacun le jour même.

| ce qui n'allait pas | tranché |
|---|---|
| « Sortie le 19 novembre » sous un titre « Depuis la sortie » | « **Sortie depuis le** 19 novembre » |
| la barre figée à **100,0 %** pour toujours | pleine, mais le chiffre devient le mot « Sorti » |
| `0 mois 0 sem 0 j 0 h 30 min 14 s` la nuit de la sortie | sous 24 h, les unités de tête à zéro s'effacent |

Le troisième est la rançon des six tuiles toujours affichées, choisies le
16/10. **Un premier jet remplaçait tout par le total en secondes**, à
44 px ; refusé le jour même — « 1 799 secondes » ne se lit pas. Ne
s'effacent donc que les zéros **de tête** : ceux du milieu et de la fin
restent, sinon « 23 h 5 s » se lirait « 23 h 5 min ».

Le seuil est celui de `palierCompteur()`, pas un deuxième, et c'est un
**écart** : la coupe vaut aussi dans les 24 heures qui suivent minuit.

24 contrôles de navigateur de plus (627).

### Le plafond des liens lus passe à 20 000 — 20/10/2026

Antoni a exporté sa sauvegarde : **7 548 liens lus sur un plafond de
8 000**, soit 94 % après un mois d'usage. Il a demandé 20 000.

Remesuré sur ses données réelles avant de toucher à la constante, et la
mesure d'origine était **deux fois trop pessimiste** : 104 octets par lien
en moyenne, 149 au neuvième décile — pas les 300 annoncés, qui venaient
d'un comptage en UTF-16. Budget à 20 000 : liens lus 2,04 Mo (2,90 au pire
cas), fil en cache 0,25 Mo, dates de première vue 0,65 Mo, soit **2,94 Mo**
sur les 5 Mo accordés. C'est le plafond du FIL, à 300 articles, qui tient
ce budget.

La sauvegarde a aussi été passée au peigne : **aucun secret**, sous aucune
forme — ni jeton, ni webhook, ni clé VAPID, ni URL de supervision.

Au passage, les 109 articles « masqués » qui l'inquiétaient sont ses six
mots d'exclusion (noms d'autres jeux) faisant leur travail. J'avais déduit
de cet écran qu'il n'avait que 109 articles chargés : c'était faux, les
comptes « affichés » et « masqués » sont indépendants.

### Le panneau prend les couleurs du compte à rebours — 20/10/2026

Demandé par Antoni. Le panneau avait deux états quand l'en-tête en a
quatre, et le seuil des 24 h était écrit deux fois — rien n'empêchait les
deux de diverger. Le calcul passe dans `palierCompteur()`, partagé, et la
disposition précise EST le palier `final`.

Seuls les gros chiffres prennent la teinte : la barre garde son bleu, les
zéros leur gris. Trois gardes éprouvés, dont un réécrit — il vérifiait
qu'une couleur existait, pas que c'était la bonne.

Au passage : le balayage marquait ses articles lus AVANT la fin du
rattrapage de l'historique, ce qui le faisait tomber en attente une fois
sur quelques-unes. Il attend maintenant `historyPartial === false`.

### Le balayage trouve son premier vrai défaut — 20/10/2026

Le compte à rebours est passé au palier « soon » dans la nuit : sa
couleur est à **2,16:1** en thème clair. Les trois paliers étaient en hex
en dur et avaient échappé au travail sur le thème clair ; `urgent` est à
2,32 et `final`, celui de la nuit de sortie, à 3,27. Ils deviennent des
jetons avec une gamme chaude surchargée en clair (4,99 / 5,02 / 6,47).
Le thème sombre était conforme et ne bouge pas.

Noté sans le corriger : la pulsation de `urgent` et `final` descend
l'opacité à 0,55, soit 2,29 et 2,82 au creux. Animation d'alerte, le
seuil ne s'y applique pas.

Au passage, le balayage avait bloqué trois PR Dependabot depuis le 19 :
sa liste d'exceptions pour les cartes lues était tirée de l'échantillon
du 16 octobre et ne prévoyait pas « + 1 autre source ». Elle devient
structurelle (`.card.read *`), et le titre d'un article lu — la seule
chose qu'on y relit — passe dans un contrôle à part.

### Un balayage du contraste sur toute l'app — 16/10/2026

Dix surfaces, deux thèmes, ~2 465 éléments par thème, seuil WCAG AA.
Coût 57 s : la suite passe de 81 à 143 s, choix d'Antoni (« un garde
qu'on doit penser à lancer ne garde rien »).

**Zéro défaut de couleur** dans toute l'app. Deux opacités en cause : la
ligne d'état (0,85 retiré, 4,01 -> 5,53) et les articles lus (0,45 ->
0,70, le titre passe de 2,80 à 6,05). Date et source d'un article lu
restent sous le seuil, exception nommée, décision d'Antoni.

QUATRE FOIS DANS LA JOURNÉE, un contrôle a rapporté du faux parce qu'il
mesurait à côté : scrollWidth sur une grille qui se serre, une boîte en
inset:0 qui épouse sa barre, une grille-bloc qui ne peut pas déborder,
et `color(srgb ...)` lu comme du rgb() — ce dernier a produit un faux
positif complet sur le badge vert, et une correction proposée pour rien.
Un cinquième : des cartes mesurées en pleine animation d'entrée.

Le profil de test n'ayant aucun article lu, `.card.read` n'était couvert
par rien ; le balayage en marque douze. Plancher de 900 éléments
examinés, et chaque exception doit encore désigner quelque chose.

### Le pourcentage de la barre, présent mais illisible — 16/10/2026

Signalé comme disparu ; il y était. Mesuré : **2,43:1** en thème clair et
**1,78:1** en sombre, parce qu'il était écrit en `--text` sur l'aplat
`--accent`. Le jeton `--accent-contrast` existe pour ce cas exact (6,70
et 8,74) et n'avait pas été utilisé.

Un seul exemplaire ne peut pas servir les deux fonds — le chiffre est à
cheval sur la limite du remplissage entre 83 et 97 %. La barre porte donc
deux exemplaires superposés, celui du dessus rogné par le remplissage.
Barre de 18 à 26 px, chiffre de 10 à 12.

Le contrôle CALCULE le rapport de contraste dans les deux thèmes au lieu
de le supposer.

### Le total en secondes revient — 16/10/2026

Perdu quand les équivalences sont passées de quatre à trois. Mesuré :
87 px aujourd'hui, 106 au pire cas, pour des colonnes de 55 — les quatre
ne tiennent pas sur une ligne. Grille à deux colonnes sur deux rangées,
comme avant la refonte.

Au passage, le garde de débordement s'est révélé faux pour la TROISIÈME
fois dans la journée, et toujours pour la même raison : il mesurait le
conteneur, qui ne peut pas déborder, au lieu du contenu. Il porte
maintenant sur chaque tuile, et le contrôle des équivalences est posé sur
l'instant qui exerce vraiment la grille — deux jours après l'annonce, où
le total en secondes fait onze caractères.

### Le même panneau, troisième passe : une seule ligne — 16/10/2026

« Tout tienne sur une ligne », et « c'est quand les mois partiront ». Les
six unités tiennent sur une rangée dès lors que les libellés sont abrégés
— mesuré : « secondes » fait 48 px à lui seul, et c'était ça qui forçait
le 3 + 2, pas la place. Les unités à zéro **restent affichées**, grisées,
pour que la ligne ne se redispose plus jamais.

Trois options rendues en images avant de coder ; Antoni a choisi celle-là.
Les rendus ont montré qu'il fallait des colonnes de largeur régulière,
sans quoi « 1 0 2 9 59 5 » se lit comme une suite de chiffres.

Le dodo passe sous la barre — « juste un truc en plus ». La bascule des
24 h ne pilote plus que la taille des tuiles.

Cinq gardes vérifiés capables d'échouer, dont un réécrit : il attendait
une liste de tuiles grisées **devinée** au lieu d'être calculée. Remplacé
par l'invariant « les grisées sont exactement celles qui valent zéro ».

### Le même panneau, refait en deux dispositions — 16/10/2026

« Tu peux pas faire plus joli ? » Le défaut n'était pas qu'esthétique : le
découpage était rendu en **phrase**, et une phrase se casse entre le
nombre et son unité — « 5 / minutes » sur l'écran d'Antoni. Tout est passé
en **tuiles**, sur le motif `.stats-chiffre` déjà en place dans les
Statistiques, que la première version avait ignoré.

Et le panneau a maintenant deux visages : **dodos en vedette** au-delà de
24 h, **tuiles précises** en dessous. Le seuil est le palier `final` de
l'en-tête, celui où elle affiche elle-même les secondes — pas un
cinquième seuil inventé. Il en découle que la vedette n'affiche jamais
« 0 dodo », ce que deux contrôles encadrent à une minute près.

Trois contrôles écrits pour l'occasion **ne prouvaient rien**, et c'est la
mesure qui l'a dit : `scrollWidth` ne bouge pas quand une grille `1fr`
sort du conteneur ; un `<i>` en `inset:0` épouse la barre par
construction ; et les deux instants testés, à un jour de la sortie,
n'affichaient que deux tuiles — le pire cas de la grille n'était jamais
joué. Corrigés par une mesure géométrique, un `Range` sur le texte, et un
troisième instant à six unités.

### Les deux options : une livrée, une abandonnée — 16/10/2026

Antoni a décidé d'avancer ces deux chantiers plutôt que d'attendre le
20 novembre. Résultat : **une livrée, une abandonnée sur mesure**.

**Le filtre de notifications est ABANDONNÉ.** Mesuré avant de coder : le
récapitulatif est une notification par PASSAGE et non par article, tous
partagent le même `tag` donc le suivant remplace le précédent, et les
officielles sont à 4,3 par jour en moyenne — zéro sur six jours sur neuf —
déjà plafonnées à dix par passage. Mon « ça va sonner sans arrêt » de la
veille était faux. Ne pas reproposer sans chiffres nouveaux.

> Si on y revenait quand même, deux choses sont tranchées : le réglage
> vivrait dans une **variable de dépôt GitHub** (choix d'Antoni), et le
> filtre ne peut PAS vivre dans le service worker — `userVisibleOnly: true`
> fait révoquer l'abonnement si un push n'affiche rien.

**La mise de côté est LIVRÉE** : étoile sur la ligne de source, filtre
« Mis de côté », plafond de `readSet` repris tel quel, emportée par la
sauvegarde. Deux défauts trouvés en chemin par les contrôles ajoutés —
une zone tactile de 72 px qui aurait volé les clics du titre, et
« Nouveaux » qui débordait de son bouton depuis qu'ils sont quatre.

**La tâche planifiée du 20 novembre est donc sans objet** et peut être
supprimée.

### Ce qui était prévu — pour mémoire

Antoni les a choisies le 16/10 et a décidé qu'elles attendaient le
19 novembre. Une tâche planifiée au **20 novembre** les ramènera.

1. **Un filtre de notifications par importance** — trois crans : tout /
   officiels seulement / officiels + actus majeures. Aujourd'hui c'est
   tout ou rien par appareil. Deux implémentations possibles : le service
   worker refuse d'afficher (côté app, sans risque backend), ou le robot
   n'envoie pas (plus propre, mais touche la chaîne de push).
2. **Mettre un article de côté** — une étoile sur la carte, un filtre
   « Mis de côté », stocké en local comme `readSet` (qui a un plafond :
   prévoir le même).

Ni l'une ni l'autre n'est mesurée. Les proposer était une supposition
d'usage, et la dernière supposition d'usage a fini supprimée trois jours
plus tard — commencer par mesurer l'usage réel après la sortie.

### Le bloc « Ce que j'ai raté » est RETIRÉ — 16/10/2026

« Dégage-moi le truc de depuis ta dernière visite, ça ne sert à rien. »
Fin d'un dossier ouvert le 13/10 et travaillé trois jours : le bandeau,
son bilan, ses quatre lignes, le bouton « J'ai tout vu » et le repère de
dernière visite. Environ 13 000 caractères d'app et 17 000 de contrôles.

**Le champ `vu_le` part avec**, pour la raison qui l'aurait condamné de
toute façon : ajouté la veille uniquement pour ce bloc, il coûtait +3,7 %
sur le fichier que l'app télécharge à chaque ouverture et plus personne ne
le lisait. C'est le reproche du point 4.7 à `hot_count`, mot pour mot.

**Ce qui reste et qui sert toujours** : la mémoire des élagués et
`reprend_les_revenants` — un article resservi par sa source n'est pas
recompté neuf, ce qui vaut pour les notifications quel que soit
l'affichage. Et la correction de fond du 15/10, la mesure du débit en
journées civiles, qui n'avait jamais rien eu à voir avec ce bloc.

**Ce que ça règle** : les deux compteurs qui avaient lancé tout ce travail
ne peuvent plus se contredire, il n'en reste qu'un.

**Conséquence sur la piste 3.2** de ce fichier (« Ce que j'ai raté : le
point d'entrée qui manque ») : elle est close, par décision et non par
mesure. Ne pas la rouvrir sans qu'Antoni le demande.

### Quatre dernières décisions, et le calendrier qui les porte

Antoni a tranché quatre questions le 16/10 au soir :

| question | sa réponse |
|---|---|
| Une notification push à minuit pile le 19 ? | **Non.** Le compteur suffit — il saura que GTA 6 est sorti sans qu'une app le lui dise. Rien de codé. |
| Surveiller la nuit du 18 au 19 ? | **Oui**, des réveils automatiques, avec consigne de **silence si tout va bien**. |
| Revoir la couverture des sources avant la sortie ? | **Oui**, une revue en novembre — mesure et proposition, aucun changement sans son accord. |
| Sécuriser son état de lecture ? | **Rappel à la mi-novembre** : il exporte depuis les paramètres, dix secondes. |

### LE CALENDRIER EST PLANIFIÉ, PAS PROMIS

Les trois dernières réponses ci-dessus sont des rendez-vous en novembre.
Une promesse dans un fil de conversation ne vaut rien : la session qui
l'a faite n'existera plus. Sept **tâches planifiées** les portent donc, et
chacune se déclenche dans une session neuve avec sa consigne complète.

| quand (Paris) | ce qui se passe |
|---|---|
| **3 nov, 10 h** | Revue de couverture des 63 sources |
| **10 nov, 10 h** | Troisième répétition générale |
| **15 nov, 11 h** | Rappel : exporter la sauvegarde, vérifier la portée du jeton |
| **18 nov, 22 h 30** | Veille : robot, workflows, décodage, pause nocturne bien levée |
| **19 nov, 00 h 30** | Le passage de minuit — le plus chargé de la vie du projet |
| **19 nov, 02 h 00** | Volume, durée des passages, sources tombées |
| **19 nov, 09 h 00** | Bilan de la nuit, au réveil |

Les trois de la nuit se taisent si tout va bien — une ligne, pas un
rapport. Seul le bilan de 9 h s'écrit dans tous les cas, et il vérifiera
au passage le compteur « GTA 6 EST SORTI ! », livré le 16/10 et jamais
éprouvé en vrai. **Toutes ont pour instruction de ne RIEN déployer sans
l'accord d'Antoni** : le code est gelé et la nuit de la sortie est la pire
pour improviser.

**Une limite à connaître** : ces sessions tourneront sans les connecteurs
MCP, donc sans les outils `mcp__github__*`. Ce n'est pas bloquant —
`gh api` suffit à tout ce qui leur est demandé — mais pour leur donner
l'interface GitHub complète il faudrait les recréer depuis la page des
tâches planifiées sur claude.ai.

Si une tâche est supprimée par accident, ce tableau est la trace qui
permet de la refaire.

**Ce qui reste, et qui n'est pas du code** : vérifier la portée du jeton
d'accès personnel — c'est le seul point qui dépende du compte d'Antoni, et
le rappel du 15 novembre le redira.

---

## Ce qui est RÉGLÉ et ne doit pas être rouvert

### Le mode hors-ligne : vérifié, il marche

Mesuré le 06/10 : réseau coupé, rechargement, **la page s'ouvre, 30 cartes
affichées, zéro erreur JavaScript**. Pas de page blanche dans le métro.

300 articles disponibles hors ligne au lieu de 3 266, et c'est voulu :
`MAX_PERSISTED_ITEMS = 300`. Sans ce plafond, localStorage dépasserait son
quota de 5 Mo et une écriture sur deux échouerait en silence. **Ne pas y
toucher.**

### La croissance du dépôt : fausse alerte, puis mauvais thermomètre

**Premier temps.** J'avais annoncé le 06/10 au matin « 68 Mo en 21 jours,
~97 Mo par mois ». C'était faux : je mesurais `.git` en incluant les objets
non compactés, que Git rassemble ensuite. J'ai corrigé en me reportant au
chiffre de l'API GitHub — 35 Mo — en écrivant ici qu'il était « **la seule
qui compte** ».

**Second temps, l'audit du 08/10.** Ce chiffre-là ne compte pas non plus :
l'API annonçait **53 Mo** deux jours plus tard, soit +50 % en 48 h, pendant
que le contenu réel n'avait pas bougé. C'est de la comptabilité
serveur avant ramassage, pas de la croissance.

**Le bon thermomètre est le paquet local**, et il est stable :

```
git count-objects -vH  ->  size-pack: 28,44 Mio   (46 jours)
```

Croissance réelle mesurée sur cinq jours : **~130 Mo de blobs bruts par
jour**, que la compression delta ramène à **~0,6 Mo/jour** empaqueté — ce
qui confirme l'ordre de grandeur annoncé le 06/10 (0,7 Mo/jour). `feed.json`
est réécrit en entier à chaque passage mais change très peu : Git ne stocke
que l'écart.

À la sortie : ~40 Mo empaquetés. GitHub est à l'aise jusqu'à 1 Go. **Rien à
faire** — et si on regarde un jour, c'est `size-pack` qu'on lit, pas l'API.

### Reddit : on n'y touche plus (décision du 06/10)

Deux sources, zéro 429 sur 120 passages, 22 articles exclusifs. Trois portes
fermées, et pour de bonnes raisons :

- **élargir les mots-clés de r/GTA6** — la sonde a tranché le 05/10 ;
- **une troisième source Reddit** — impossible sans OAuth : le tour de rôle
  ferait déjà tomber chaque source à une interrogation par heure, à trois ce
  serait une toutes les 90 minutes ;
- **OAuth « app-only »** — `oauth.reddit.com` rend du JSON et non du RSS, il
  faudrait un lecteur Reddit à côté de `feedparser`. À rouvrir seulement si
  Reddit ferme le RSS public, ou si tu veux plus de deux sources.

### Le chargement automatique de l'archive : choix assumé

`rattrapeToutEnArrierePlan()` télécharge l'archive **en entier, à chaque
ouverture de l'app**. Antoni a choisi de ne pas le borner, en connaissance
du revers : en décembre, l'app prendra plusieurs mégaoctets toute seule à
chaque ouverture.

Le jour où ça gêne, c'est **`rattrapeToutEnArrierePlan` qu'il faut borner**,
pas la ligne d'archive — celle-ci a déjà ses boutons par mois.

### Le graphique mensuel

Apparaîtra tout seul le 1er novembre, quand il y aura deux mois complets à
comparer. **Rien à faire.**

---

## Ce que la mesure a fait ABANDONNER

À ne pas reproposer sans chiffres nouveaux :

| idée | pourquoi non |
|---|---|
| Ne plus stocker les booléens `false` | 166 Ko bruts, mais **6 Ko gzippés (0,6 %)**. La compression efface déjà les booléens répétés. |
| Couper tout suffixe « - X » des titres | 60 paires au lieu de 43, mais **cinq vrais contenus détruits** — dont la série RockstarMag que `titres_dune_meme_serie` existe pour tenir séparée. |
| Filtrer la crypto par mots-clés | 43 titres contiennent « price / charts / marketcap », **41 sont légitimes**. Le filtre est sur le domaine. |
| Descendre le seuil de ressemblance sous 0,72 | 0,72 est la limite de ce qui a été **relu article par article**. En dessous, personne ne peut dire. |
| Élargir les mots-clés de r/GTA6 | sonde du 05/10. |

---

## Chiffres de référence au 09/10/2026, 08h00 Paris

Le fil bouge d'heure en heure : ces chiffres sont un instantané, pas des
constantes. Ceux cités dans la section 4 sont ceux mesurés **au moment de
l'audit**, et ne bougent plus.

| le fil | |
|---|---|
| articles dans le fil | 3 222 |
| articles dans l'archive | 4 123 |
| **jour le plus chargé jamais vu** | **309 articles le 17/09**, dont 6 majeurs (2 %) |
| durée d'un passage | 34,6 s |
| chargement complet sur téléphone | **1,49 Mo** gzip (2,29 Mo avant le 06/10) |
| liens dupliqués | 0 |
| articles regroupant plusieurs rédactions | 291 (jusqu'à 5 sources) |
| articles officiels | 62 |
| articles avec vignette | 2 840 |
| sources | 63 |
| mots-clés | 35 |

| le dépôt | |
|---|---|
| `size-pack` (**la mesure à suivre**) | **28,44 Mio** — ~0,6 Mo/jour |
| taille annoncée par l'API GitHub | 53 Mo — *instable, à ne pas suivre* |
| fichiers suivis / lignes | 46 / ~24 000 |
| fonctions JS / mortes | 225 / **0** |
| fonctions Python de premier niveau (`fetch_feeds`) | 88 |
| `main()` | 493 lignes, complexité ≈ 82, **1 test l'exécute** |

| les contrôles | |
|---|---|
| `test_pipeline` | 126 tests, 1 743 vérifications |
| `test_navigateur` | 360 contrôles |
| articles « actu majeure » | 51 (1,5 %) |
| badge SPÉCIALISTE / VIDÉO / LEAK | 251 / 183 / 162 |
| tests inspectant du texte source | 38 (55 assertions) |

| les constantes | |
|---|---|
| CACHE_NAME | `gta6watch-shell-v19` |
| onglets du fil | 5 — **les deux rangées sont pleines** |
| `SIMILARITY_THRESHOLD` | 0,72 |
| `HOT_SOURCE_THRESHOLD` | 3 |
| `MAX_PERSISTED_ITEMS` | 300 |
| `MAX_SEEN_ENTRIES` | 2 000 |
| `readSet` | **aucun plafond** — voir 4.2 |
| `DEAD_SOURCE_HOURS` | **12** (24 jusqu'au 07/10) |
| `INCIDENTS_DUREE_MIN_H` | 3,0 |
| `JOURS_SOURCE_LINK_PUBLIE` | 7 |

---

## Ce qui a été livré le 06/10/2026

Sept fusions : #132, #133 (plan), #134, #135, #136, #137, #138, #139.

1. **Réparation rétroactive** des 851 articles abîmés par la panne du
   décodeur — 0 lien `news.google.com` restant, 251 doublons cachés retirés.
2. **Le cache de décodage sort du réseau** — chargement complet 2,29 → 1,49 Mo.
3. **L'archive se charge mois par mois.**
4. **Journal des incidents** — « aucun incident depuis 30 jours » s'affiche
   même quand il est vide, et c'est tout son intérêt.
5. **La déduplication passe de 20,1 s à 2,4 s** par passage.
6. **Les reprises d'une même dépêche se rejoignent** — 22 paires → 43.
7. **Le seuil descend à 0,72**, après rejeu complet des deux corpus.

---

## Ce qui a été livré le 07/10/2026

**Le journal des incidents, repris le lendemain de sa livraison.** Antoni a
demandé pourquoi la panne du décodeur n'y figurait pas. Réponse : le journal
est chronologique, il n'inscrit un incident qu'à sa clôture, et le décodeur
s'était rétabli quinze heures avant que le journal n'existe.

La question en a ouvert une autre. Les **630 versions de `feed.json`** ont
été rejouées : **319 pannes terminées en 21 jours**, soit **449 par mois
pour un plafond de 100**. Le journal livré la veille se serait rempli en une
semaine et « aucun incident depuis 30 jours » ne se serait plus jamais
affiché — la fonctionnalité s'annulait elle-même.

1. **La liste ne retient que les incidents de plus de 3 h**, et jamais les
   nuits YouTube, déclarées `tombe_la_nuit` dans `FEEDS`. Il en reste 8 par
   mois au lieu de 449.
2. **Un compteur par source et par mois** prend tout le reste, hoquets
   compris — sinon une source qui tombe onze fois par jour sans jamais
   passer trois heures redeviendrait invisible.
3. **Les sept incidents notables d'avant le journal ont été semés**, dont la
   panne du décodeur, redatée sur `decode_failures` : 61,6 h et non 62,2.
4. **`DEAD_SOURCE_HOURS` passe de 24 à 12 h.** La plus longue des 319 pannes
   dure 8 h 30 : le seuil de 24 h ne pouvait pas se déclencher.

---

## Ce qui a été fait le 09/10/2026

**Livré : l'onglet « 🔥 Actu majeure »** (PR #144), avec son correctif de
mise en page trouvé à la capture — voir « Ce qui a été LIVRÉ de cette
rubrique », plus haut.

**Consigné, sans toucher au code** :

- **3.6 annulée.** La pastille de santé existe déjà dans l'entête, et mon
  affirmation du contraire était fausse.
- **3.7 ajoutée** — les 63 interrupteurs de source ne font rien en mode
  backend, et un commentaire du code affirme l'inverse. Décision prise :
  section repliée et étiquetée « n'agit qu'en mode de secours ».
- **3.8 ajoutée** — trois badges affichés sans filtre possible, dont deux à
  nettoyer avant de les exposer (VIDÉO faux à 25 %, SPÉCIALISTE à 38 % du
  Netflix).

**Les deux rangées d'onglets sont désormais pleines.** Toute vue
supplémentaire passera par la feuille Filtres, pas par un sixième bouton.

**Plus tard dans la journée** : la mesure du seuil (§1, question close — il
reste à 3), l'extension de `LANGUES_ROCKSTAR_ECARTEES` à br, es, it, ru, et
**le test qui exécute `main()`** (4.5, réglé).
`/ru/` est apparu PENDANT le changement, cinquième copie de la même annonce
Rockstar : la duplication multilingue n'était pas une projection pour
novembre. Et un contrôle verrouille enfin `"vi" not in` la liste — le
commentaire avertissait depuis le 23/09, rien ne l'empêchait.

---

## Ce qui a été fait le 08/10/2026

**L'audit complet** des 46 fichiers suivis — aucune ligne de code modifiée.
Le résultat est la section 4 ci-dessus : quatorze constats, et surtout la
confirmation mesurée que l'essentiel est sain (zéro code mort, zéro anomalie
de données, surface XSS close, aucun secret dans tout l'historique).

Il clôt au passage la **revue de sécurité** (section 2), qui était ouverte
depuis la création de ce fichier. Il reste un seul point qui ne se vérifie
pas depuis le dépôt : la portée réelle du PAT cron-job.org.

Deux chiffres de ce fichier étaient faux et sont corrigés : la taille du
dépôt (l'API GitHub n'est pas un thermomètre) et le nombre de contrôles
navigateur.

### L'agenda du compteur — où il en est (27/10/2026)

Fait : données, calcul en jours civils, affichage, tests (voir le README,
« L'agenda du panneau du compteur »). Reste à Antoni : valider toute
nouvelle date avant qu'elle n'entre dans `docs/agenda.json`, et relire les
trois existantes à mesure que la presse les confirme ou les dément (passer
une entrée à `annonce` exige un lien officiel). Prochain lot déjà approuvé :
« ne pas déranger » (2 h), voir `tasks/spec-silence.md`.

### « Ne pas déranger » — où il en est (27/10/2026)

Fait : fonction pure, `sw.js`, bouton, pastille, tests (voir le README).
**Reste** : l'essai réel sur l'Android d'Antoni (Chrome) pendant un silence :
notification visible, ni son ni vibration ; normale après l'échéance. Il
passe par `test-push.yml` et **demande l'accord d'Antoni** avant l'envoi.
Si `silent` ou `renotify` se comporte autrement qu'attendu, le dire ici.

### Avant la sortie — ce qui attend Antoni (27/10/2026)

- **Reconfirmer les dates de l'agenda LE 10/11** (et non « avant le 18/11 », mon énoncé était trop large : une date vérifiée le 10/11 reste valable jusqu'au 24/11, donc toute la nuit de la sortie) : elles portent `verifie_le`
  27/10 (les deux entrées du 10/11 et du 12/11, ajoutées le 03/11 depuis la page officielle, portent 03/11) ; au-delà de 14 jours (donc dès le 11/11) la ligne dit « à revérifier »,
  et la simulation du soir du 19/11 le montre sur les trois. Antoni confirme
  chaque date, puis on met la date du jour (règle : aucune entrée sans lui).
- **Répétition du 10/11** : la liste à cocher est dans
  `tasks/repetition-10-11.md`.
- **Rappels programmés** : lecture d'`og:description` le 28/10 à 21 h 07, lecture
  des durées par source le 2/11 à 10 h 10 (Paris). Ces sessions n'ont aucun
  connecteur MCP : si la lecture des journaux GitHub y est impossible, le dire
  et lire les durées dans l'historique git de `docs/feed.json`, qui ne dépend
  pas des journaux.
- **Gel** : jusqu'au 10/11 on peut ajouter ; après la répétition, correctifs
  seulement (choix d'Antoni).

### L'entête et le compte à rebours du dernier jour (28/10/2026)

Trouvé en mesurant les couleurs (voir le README, « Le compte à rebours, plus
flashy ») : le texte du palier « 1 à 7 jours » fait 164 px et celui du dernier
jour 226 px, pour 156 px (à 340 px d'écran) et 206 px (à 390 px) de disponibles
avec le badge Backend. L'entête passe donc sur deux lignes à 340 px dès le
11/11, et **à 390 px le jour de la sortie**. Existait avant les couleurs. Pistes
mesurables : raccourcir le texte du dernier palier, ou le laisser sur deux lignes
volontairement. À trancher avec Antoni avant le 18/11.

### Le push qui meurt tout seul (29/10/2026)

Cause **inconnue** : l'abonnement a marché le 27/10 à 13 h 03 et était mort le
28/10 à 22 h 03, sans réinstallation ni nettoyage de Chrome. Le robot note
désormais une empreinte, l'hôte et l'expiration de chaque abonnement (voir le
README). **À faire** : après le prochain réabonnement, relever l'empreinte du
premier envoi réussi et suivre ce qu'elle devient. Décision pour Antoni :
automatiser la mise à jour du secret (jeton à droit d'écriture des secrets).

### Suivre l'empreinte 42310181 (29/10/2026)

Abonnement valide depuis le passage de 09:29 (Paris, UTC+1), hôte `jmt17.google.com`. À
chaque passage horaire, chercher la ligne `[push] abonnement #1 : empreinte …` : si
elle disparaît au profit d'un « expiré (HTTP 410) », noter l'heure du dernier envoi
réussi. Cette durée dit si l'abonnement meurt seul (cause : le téléphone ou Chrome)
ou à un événement précis.

### Lire le journal de diagnostic du push (29/10/2026)

Après la fusion et le déploiement, **ouvrir l'app une fois** (le service worker se
met à jour ; l'abonnement existant n'a pas à être refait, et le journal ne voit que
ce qui arrive après), puis, quand l'abonnement meurt, ouvrir Réglages → Avancé →
« Journal de diagnostic du push » et le copier. Lecture : « push reçu » sans
« push affiché » = cause trouvée dans le code ; « push affiché » puis 410 plus tard
= le navigateur ou Android a fermé l'abonnement ; « changement d'abonnement » =
Chrome l'a dit lui-même ; « ABSENT » à l'ouverture suivante = il a disparu côté
téléphone.

### Automatiser le secret PUSH_SUBSCRIPTIONS : décision en attente (29/10/2026)

Antoni a choisi « Préparer l'automatisation ». La spec est dans
`tasks/spec-abonnement-auto.md` ; **rien n'est codé** tant qu'il n'a pas validé la
spec et créé lui-même le jeton (fine-grained, ce seul dépôt, Secrets seulement). Il
reste aussi à tester la piste batterie Samsung (Chrome en « Sans restriction ») : le
journal dira si la durée de vie s'allonge. Code gelé sauf correctifs après le 10/11.

### Notification Discord : spec en attente de validation (29/10/2026)

Six améliorations choisies par Antoni (vignette, compte à rebours en pied et couleur
du compteur, ligne de chiffres, plus de lignes, médias nommés, bilan du soir) : voir
`tasks/spec-discord-notification.md` et son visuel. **Rien n'est codé.** Cinq décisions
l'attendent (liste dans la spec), dont une mesure à faire avant de nommer les sources :
90 articles « à trois sources » sur 93 en comptent moins de trois hors Google News.
La spec couvre aussi les annonces officielles (grande image, vrai type, heure et pied,
mesure du retard, fusion EN/FR) : trois décisions de plus, dont le sort des fiches de la
boutique (32 officiels sur 85, 28 le seul 08/10).

Mise à jour du 29/10/2026 : Antoni demande « 5 liens max plus un compteur » pour le
récapitulatif (déjà le cas : l'idée 4, plus de lignes, est retirée) et pour les annonces
officielles (5 alertes détaillées puis une carte de 5 liens et un compteur : 6 messages
au lieu de 11 pour la rafale du 08/10). Décision restante : l'ordre des 5, pour qu'une
rafale de boutique ne masque pas une annonce.

RockstarMag (29/10/2026) : Antoni a choisi une carte séparée avec 🎬 pour les vidéos, un
extrait et le silence la nuit ; la section est dans la spec. Trois décisions restent :
couleur de la carte, le récapitulatif compte-t-il sans lister, la carte après la sortie.

Spec Discord finale (29/10/2026) : toutes les décisions sont prises, le visuel est dans
`tasks/visuels-discord/` et la spec dans `tasks/spec-discord-notification.md` ; elle propose
six lots, le premier étant des **mesures** (retard des officiels, médias distincts de l'actu
majeure). Rien n'est codé : il manque l'avis d'Antoni sur les visuels, puis son « go ».

Correction du 29/10/2026 : « 5 liens max par notification, quelle que soit la catégorie ». Les
annonces officielles d'un passage tiennent désormais dans **un seul message** de 5 liens au
plus et un compteur (j'avais compris 5 messages puis une carte). Visuels et spec mis à jour.

Plus aucune image dans les notifications (29/10/2026, au soir) : Antoni retire la grande image
et la vignette, sur Discord comme sur le push, ce qui annule son choix de l'après-midi. Spec et
visuels refaits sans image.

Réponses d'Antoni du 29/10/2026 au soir : récapitulatif toujours à l'heure, un seul salon, une
ligne d'aperçu avant la carte, le push avec le même vocabulaire plus tard. La spec a un tableau
« vocabulaire commun ». À faire au premier envoi réel : regarder l'écran verrouillé.

Spec Discord « ultime » (29/10/2026, au soir) : un seul message par passage, à sections colorées
(officiel, actu majeure, RockstarMag, autres), expéditeur par catégorie, ligne d'aperçu, temps
relatifs, tableau du jour modifié en place, bilan dans un fil de forum, boutons-liens à vérifier.
Remplace la carte RockstarMag séparée et le message officiel séparé. Deux points ouverts :
5 liens par section ou 5 au total ; « dans 20 jours » contre « J-21 ».

Spec Discord, ajouts du 29/10/2026 (au soir) : 5 liens par section (confirmé), compte à rebours vivant
seul, **jalons** (J-14, J-7, J-3, J-1, H-12, H-1, « GTA VI est sorti »), bilan de la semaine en section
du dimanche, **alerte de report limitée aux officiels** (0 faux positif sur 85 officiels). **À prévoir
avant le 05/11** pour le jalon J-14 : le lot « jalons et report ». Rien n'est codé.

Décisions d'Antoni du 29/10/2026 (au soir) : fusion de la spec #222 ; premier lot = **mesures, puis
jalons et alerte de report** (J-14 tombe le 05/11) ; vérification des fonctions Discord incertaines
par **trois messages marqués TEST dans le salon principal**, déclenchés par lui ; **fil de forum
abandonné** (le bilan reste dans le salon principal).

### Lire les deux mesures du lot 1 (29/10/2026)

- **Retard des officiels** : chercher `[officiel] retard` dans le journal du robot ; après **dix
  alertes** mesurées (catégorie « direct » seule, puis « via agrégateur »), décider d'un éventuel
  second déclencheur sur les flux officiels. Avant, rien à conclure.
- **Seuil de l'actu majeure** : `python3 mesure_actu_majeure.py` donne 39 articles sur 93 avec au moins
  trois sites distincts (49 au mieux). Décision d'Antoni à prendre : garder trois flux, ou compter les
  sites (le seuil compterait alors ce qu'on croit qu'il compte).


### Lot 2 de la notification Discord : à surveiller (29/10/2026)

- **Jalon J-14 le 05/11 à 09:00 (Paris)** : doit apparaître dans le salon (ou dans le journal du robot
  « jalon j14 »). Les suivants : J-7 12/11, J-3 16/11, J-1 18/11, H-12 18/11 12:00, H-1 18/11 23:00.
- Pas encore fait de la spec : message à sections, détail des officiels, section RockstarMag, tableau du
  jour modifié sur place, bilan du soir, boutons-liens, puis les messages TEST.

### Lot 3 de la notification Discord : à regarder au premier envoi réel (29/10/2026)

- Le premier message à sections arrive au prochain passage avec des nouveautés : vérifier sur le téléphone
  que la **ligne d'aperçu** (`content`) n'est pas redondante avec la première carte, que le nom d'expéditeur
  s'affiche, et que l'écran verrouillé montre un texte utile.
- Reste de la spec : détail des officiels (type, heure, ordre, fusion EN/FR), section RockstarMag, tableau du
  jour modifié sur place, bilan du soir, boutons-liens, puis les messages TEST.

### Lot 4 de la notification Discord : à regarder au premier envoi réel (03/11/2026)

- Les annonces officielles s'affichent sur deux lignes : vérifier que l'italique de la seconde ligne se lit bien
  sur téléphone, et si le style gris `-#` serait rendu (à tester avec le message TEST).
- Reste de la spec : section RockstarMag, tableau du jour modifié sur place, bilan du soir, boutons-liens, puis les
  messages TEST.

### Lot 5 de la notification Discord : à regarder au premier envoi réel (03/11/2026)

- Au premier passage après la fusion, le robot **amorce** `rockstarmag_envoyes` sans annoncer l'existant : la
  première section RockstarMag n'apparaît qu'avec un article publié ensuite. Vérifier la clé dans `docs/feed.json`.
- Reste de la spec : tableau du jour modifié sur place, bilan du soir, boutons-liens, puis les messages TEST.

### Lancer les messages de TEST Discord, puis lire le résultat (03/11/2026)

- Actions → « Tester les notifications Discord » → Run workflow, ou je le lance avec ton accord. Sept messages
  marqués TEST arrivent dans le salon.
- À me dire en retour : les deux boutons sont-ils là ? un seul message « version 2 » pour la modification ? « il y a
  quelques secondes » s'affiche-t-il ? la ligne `-#` est-elle petite et grise ? les messages du robot sont-ils
  lisibles sur le téléphone (écran verrouillé compris) ?
- Selon le résultat : tableau du jour modifié sur place ou repli en nouveau message, boutons-liens ou lien texte.

### Lot 6 de la notification Discord : à regarder au premier envoi réel (03/11/2026)

- Le message du robot porte un bouton « Ouvrir GTA6_WATCH » et plus de lien texte dans le pied. Si le bouton manque un
  jour, le journal du robot dit « nouvel essai sans les boutons ».
- Reste de la spec : tableau du jour modifié sur place (la modification est vérifiée, reste à persister l'identifiant
  du message), bilan du soir de 22 h.

### Lot 7 de la notification Discord : à regarder au premier envoi réel (03/11/2026)

- Au premier passage de jour après la fusion, un message « 📊 JJ/MM · N articles » est créé (une notification), et un
  commit « Tableau du jour Discord : message du jour » ajoute `tableau-discord.json` à la racine. Les passages suivants
  modifient le message sans nouveau commit. Si un second message apparaît dans la journée, lire le journal de l'étape
  « Tableau du jour Discord » (« modifié », « créé », « échec transitoire »).
- Reste de la spec : le bilan du soir de 22 h (et la section « Cette semaine » le dimanche).

### Lot 8 de la notification Discord : à regarder au premier soir réel (03/11/2026)

- Le premier bilan arrive au premier passage de 22 h ou plus, heure de Paris. Vérifier `bilan_envoye_le` dans `docs/feed.json`
  (la date du jour) et qu'un seul message « 🌙 Bilan du JJ/MM » est parti. Le premier dimanche (08/11), il porte la carte
  « 📅 Cette semaine ».
- **La spec de notification Discord est entièrement codée.** Restent à lire : le retard des officiels (après dix alertes) et le seuil
  de l'actu majeure (39 articles sur 93 avec trois sites distincts), voir le lot 1.

### Retrait du push : le lot B reste à faire (03/11/2026)

- **Lot A (robot) fait.** Reste le **lot B (l'app)** : le panneau Notifications, le journal de diagnostic, le bouton de test local, le
  réglage « ne pas déranger » et les gestionnaires push de `docs/sw.js`, plus une désinscription finale de l'ancien abonnement au
  premier démarrage du nouveau service worker. À faire **avant le gel du 10/11**, avec vérification à 320 et 390 px.
- Les secrets `VAPID_PRIVATE_KEY`, `VAPID_PUBLIC_KEY` et `VAPID_SUBJECT` sont gardés par Antoni mais ne servent plus à rien.

### Retrait du push : lot B fait, gel abandonné (03/11/2026)

- **Lot B fait** (l'app et le service worker) ; le retrait du push est terminé. Reste à **ouvrir l'app une fois** sur le téléphone, puis
  regarder Réglages → Avancé (plus de section « Notifications ») et l'en-tête (plus de pastille de silence).
- **Le gel de l'app est abandonné** (Antoni, 03/11/2026 : « On oublie le gel »). Les mentions de « gel après le 10/11 » plus haut dans
  ce fichier ne valent plus ; la répétition du 10/11 et la reconfirmation des dates de l'agenda restent à faire.
- Les secrets `VAPID_PRIVATE_KEY`, `VAPID_PUBLIC_KEY` et `VAPID_SUBJECT` restent chez GitHub, inutilisés.

### Le README remanié, le journal à part — 04/11/2026

Antoni a demandé de remanier le README « de manière détaillée sans être verbeux » ; parmi trois options (README court plus journal, un seul fichier réorganisé,
README court plus journal plus réécriture des chapitres), il a choisi **README court + `JOURNAL.md`**.

- **Mesuré avant** : `README.md` faisait 10 337 lignes, dont 236 entrées datées de lots empilées depuis septembre. Son introduction annonçait encore « 60 sources »
  quand `FEEDS` en compte 74 : un chiffre écrit à la main, jamais relu. Le nouveau README ne donne plus ce nombre, il renvoie à `sources_count` de `feed.json`.
- **Fait** : l'ancien contenu est déplacé tel quel dans ce fichier (seul son titre et le nombre de vérifications changent). Le nouveau `README.md` décrit l'état
  actuel : architecture, fichiers, robot, publication, Discord, app, données, tests, règles d'exploitation, limites, où chercher.
- **Tests adaptés** : les contrôles de constantes citées lisent `README.md` et `JOURNAL.md` (une constante inventée ou une valeur périmée dans le journal est refusée, comme avant) ;
  le contrôle de la fenêtre d'historique et celui du nombre de vérifications lisent le README. Un contrôle ajouté vérifie que `JOURNAL.md` est bien lu : il échoue
  si le journal n'apporte plus de constantes en plus de celles du README. **Rejoué avec une constante inventée et une valeur fausse dans `JOURNAL.md`** : refusé.
- **`CLAUDE.md` mis à jour** : le README décrit l'état et change seulement si l'état change ; chaque lot s'écrit dans `JOURNAL.md`.
- **Reste à voir** : des commentaires du code (« voir le README, La dérive documentaire ») et les consignes des tâches planifiées du 10/11 et du 19/11 renvoient
  au README ; ces sections sont maintenant dans `JOURNAL.md`.

### Les renvois au README du code et des tâches planifiées corrigés — 04/11/2026

Suite du lot précédent (« Le README remanié, le journal à part »), qui avait laissé ce point ouvert.

- **Commentaires du code** : huit renvois à une section du README (« La dérive documentaire », « le README le documente depuis le 16/09/2026 »…) visent maintenant
  `JOURNAL.md`, où ces sections ont été déplacées. Un seul garde `README.md` : le renvoi de `update-feeds.yml` à l'architecture, qui dit aussi où lire l'histoire.
  Commentaires et docstrings seulement, aucune logique touchée.
- **Tâches planifiées** (texte seul, heures inchangées) : « Reconfirmer l'agenda » (dates actuelles, officielles ou presse), « troisième répétition générale »
  (comptes rendus dans `JOURNAL.md`, canal Discord seul), « minuit passé » et « bilan du 19/11 » (plus de push, `JOURNAL.md`), « remesure des catégories » (les quatre requêtes du 03/11).
  Non modifiées : la veille du 18/11 à 22 h 30, qui ne citait ni le README ni le push, et la tâche de 02 h du 19/11, à relire.

### RESTE-A-FAIRE.md réduit à ce qui reste — 04/11/2026

Antoni a choisi « court + historique dans `JOURNAL.md` » (« Pose tes questions »). L'ancien fichier faisait 1 978 lignes, 15 chapitres, 76 sous-titres, et son en-tête était
périmé (« base : main après la PR #142 », « GTA 6 sort dans 42 jours »). Il est repris tel quel plus haut, sous « Ancien RESTE-A-FAIRE.md ».
  Seuls changements au texte repris : deux noms de constantes (CACHE_NAME et TODO, entre accents graves dans l'original) sont écrits sans accents graves, parce que le contrôle des constantes citées lit maintenant ce
  fichier et refuse un nom qui n'est pas une constante du code.

- **Le nouveau `RESTE-A-FAIRE.md`** tient en un écran par section : le calendrier jusqu'au 24/11, ce qui est à trancher, ce qui est à regarder, les décisions à ne pas rouvrir, les idées
  non faites. Chaque chiffre a été **mesuré le 04/11/2026**, pas recopié.
- **Mesuré pour l'occasion** : `bilan_envoye_le` vaut 2026-11-03 (le premier bilan du soir est parti), `tableau-discord.json` porte le jour 2026-11-04, `rockstarmag_envoyes` compte 50 entrées,
  `jalons_envoyes` est vide (le premier jalon, J-14, tombe le 05/11 à 09:00). Le champ `source_link` est **encore présent** sur 1 205 articles de 4 389, alors qu'Antoni avait choisi
  de le retirer le 27/10 : ce n'est pas fait.
- **En-tête du compteur, remesuré avec une horloge simulée** (320, 340 et 390 px) : à 340 px il passe de 130 à 182 px dès le 12/11 ; à 390 px il reste à 130 px puis passe à
  185 px le 18/11 (« C'EST BIENTÔT — 11H 59M 58S ») et revient à 130 px le 19/11 (« GTA 6 EST SORTI ! ). À 320 px il est déjà à deux lignes aujourd'hui. Point à trancher, noté dans le nouveau fichier.
- **Erreur à moi trouvée au passage** : `tasks/repetition-10-11.md`, la liste que tu utiliseras le 10/11, parlait encore du « Silence 2 h » (retiré avec le push le 03/11) et d'un
  agenda à quatre dates (la précharge au 12/11). Corrigée : agenda actuel, plus de section silence, une section Discord ajoutée.
- **Décision d'Antoni du 04/11/2026** sur le seuil de l'actu majeure : garder « trois flux ». Mesure du jour (`mesure_actu_majeure.py`) : 109 articles à trois flux ou plus sur 4 389, dont 44 à 54 avec au moins
  trois sites distincts. À reprendre après la remesure du 22/11.

### Un écran de chargement blanc ou noir selon le thème — 07/11/2026

Demandé par Antoni (« un splash screen blanc/noir en fonction du thème »), avec la maquette validée (logo + décompte) et le lot « A + B » : un écran dans l'app, plus le manifeste aligné.

- **Mesuré avant** : le premier affichage de l'app a déjà le bon thème dans les quatre cas (clair, sombre, système clair, système sombre), même avec les polices ralenties de 1,2 s. Ce qui ne suit pas le thème,
  c'est l'**écran de lancement d'Android**, généré à l'installation d'après le manifeste (`background_color` valait #0a0e14, `theme_color` le bleu d'accent #5493ff, alors que le fond sombre de l'app est #0a0d0f).
  Une variante par thème dans le manifeste n'est pas confirmée par la documentation : non retenue.
- **Constat qui change la promesse** : j'avais dit que l'écran disparaîtrait « quand les articles sont prêts ». Or l'app ne charge rien au démarrage (« vérification manuelle uniquement ») : le fil vient de la
  copie locale, lue avant le premier affichage. Sans durée minimale l'écran serait retiré avant d'avoir été peint. Il reste donc **450 ms après le premier affichage**, puis s'efface en 250 ms
  (`SPLASH_DUREE_MIN_MS`, mettre 0 le supprime). C'est le coût de chaque ouverture ; il se règle ou se retire en une ligne.
- **Fait** : l'écran (fond, texte et logo de la feuille de style, logo embarqué en base64 de `icon-192.png`), le décompte en jours civils à Paris (« J-12 », puis « SORTI ! » le 19/11, puis
  « SORTI / DEPUIS N JOURS »), un petit script dans l'en-tête qui pose le thème avant l'écran, le manifeste aligné sur le fond sombre exact. `sw.js` passe à v71.
- **Deux contrôles ajoutés**. `test_ecran_de_chargement` (navigateur) : fond clair ou sombre selon le thème dans les quatre cas, texte lisible, décompte à quatre dates, écran effacé, thème identique à `applyTheme()`.
  `test_ecran_de_chargement_et_manifeste` (pipeline) : manifeste égal au fond sombre, octets du logo égaux au fichier.
  **Rejoués contre l'ancien code** (`git archive HEAD` plus les nouveaux tests) : le contrôle du pipeline échoue sur quatre points (manifeste #0a0e14 et #5493ff, pas de logo embarqué, pas d'écran), celui du navigateur sur huit.
- **Erreur de test trouvée en route, pas de moi** : `test_les_incidents_passes_sont_dans_le_fil` exigeait que l'incident du décodeur (clos le 06/10) soit encore au journal des incidents. Ce journal ne garde que 30 jours : il en
  sort par construction depuis le 05/11, et le test est tombé en échec le 06/11 sans que rien ne soit cassé (mesuré le 07/11 : les 55 incidents du fil commencent au 10/10). Il exige maintenant sa présence tant qu'il doit y être,
  puis plus rien ; le seuil de 48 heures n'a pas bougé, et le nombre de vérifications ne dépend plus de l'horloge.
- **Environnement** : Playwright et les dépendances du robot n'étaient plus installés dans ce conteneur ; réinstallés (`requirements-dev.txt`, `requirements.txt`).

### L'écran de chargement reste 1,5 s, et se coupe dans les Réglages — 07/11/2026

Antoni : « il disparaît trop vite, on pourrait pas le laisser afficher une ou deux secondes ». Choix (« Pose tes questions ») : **1,5 s**, un appui le ferme et les touches sont bloquées sinon, au lancement seulement (jamais au retour d'arrière-plan), et un **réglage « Écran de chargement »**.

- **Fait** : `SPLASH_DUREE_MIN_MS` passe de 450 à 1500 ; l'écran bloque les touches (un appui involontaire atteindrait un bouton qu'on ne voit pas) et un appui ou une touche du clavier le ferme ; le filet de sécurité vaut la durée plus 2,5 s au lieu d'un 3 s écrit
  à part. Le réglage est dans Réglages › Affichage, sous « Apparence », allumé par défaut, enregistré et exporté avec les autres réglages ; coupé, le petit script d'en-tête retire l'écran avant le premier affichage. `sw.js` passe à v72.
- **Écart avec ce que j'avais annoncé, dit** : j'avais écrit que les tests couperaient l'écran « par leur réglage enregistré ». Une cinquantaine de contextes de test posent leur propre réglage : le leur faire ajouter partout n'aurait pas tenu. Le petit script d'en-tête coupe donc l'écran quand le navigateur est piloté
  (`navigator.webdriver`) **tant que le réglage n'est pas explicitement allumé**. Un téléphone réel n'a pas `webdriver` : sans réglage enregistré, l'écran est allumé. Le test de l'écran, lui, l'allume (ou retire `webdriver`).
- **Contrôles** : le test de l'écran vérifie maintenant qu'il est encore là une seconde après le chargement, qu'il bloque les touches (le point central est atteint par lui), qu'un appui et une touche le ferment, que le réglage coupé n'affiche rien dès le premier affichage, que piloté sans réglage il est coupé, que sur un téléphone réel sans réglage il est
  allumé, et que l'interrupteur écrit le réglage.
  **Rejoué contre l'ancien code** (`git archive HEAD` plus le nouveau test) : douze échecs.

### Icônes Material Design — 07/11/2026

- **Demande d'Antoni** : supprimer toutes les émoticônes de l'application et mettre les icônes Material Design de Google. Choix : style Outlined, SVG embarqués dans la page.
- **Fait** : sprite de symboles SVG (paquet npm des icônes Material, Apache-2.0, licence copiée dans le dépôt) juste après l'ouverture du corps de la page, aide `ic()`, classe `.ic` qui prend la couleur du texte. La flèche des repliables est un masque CSS qui pivote à l'ouverture. Le drapeau devient l'icône « traduire ». Les flèches « → » du texte et les emojis des messages Discord ne changent pas.
- **Contrôle** : `test_icones_material` remplace le contrôle qui exigeait les emojis (choix du 14/09, renversé par cette demande) : aucun emoji hors commentaires, chaque icône utilisée est dans le sprite, aucune icône inutilisée, la coche de copie se teinte. Premier passage rouge : un symbole inutilisé et deux emojis cités dans des commentaires de ligne ; le filtre de commentaires était trop étroit, corrigé.
- Le cache de l'app passe à la version 73.

### Réglages refaits (direction V3) — 07/11/2026

- **Demande d'Antoni** : tout le panneau, « le foutoir ». Gênes nommées : aspect irrégulier, trop long à faire défiler. Direction choisie sur planche : barre d'onglets en bas, cartes groupées.
- **Fait** : quatre rubriques au lieu de trois — Apparence, Filtres, Sources, Données — dans une barre collée en bas du panneau, avec une icône Material chacune. Chaque réglage est une carte ; un seul style de titre (les intertitres h3 disparaissent). « Réinitialiser » quitte la barre du bas et vit seul dans la carte « Zone sensible » des Données ; « À propos » rejoint les Données. Les mots-clés et le mode sans spoiler ont leur rubrique, séparés des cinquante-neuf sources.
- **Mesuré** (clair à 390 px, sombre à 320 px) : aucun débordement horizontal, barre collée en bas, aucune erreur JavaScript. À 320 px le libellé « Apparence » était tronqué : police de la barre à 10 px, rembourrage réduit.
- **Contrôles** : les contrôles de structure du panneau passent à quatre rubriques, plus la barre du bas et la carte « Zone sensible ».

### Barre du bas et entête à tuile — 07/11/2026

- **Demande d'Antoni** : une barre d'onglets en bas, et revoir l'entête. Choix sur planches : barre flottante arrondie (variante C), entête à tuile de compteur (H2), actualisation en icône, « Relancer le robot » en petite icône discrète dans la tuile, Journal des passages dans Statistiques › Robot, temps écoulé en grand après la sortie.
- **Fait** : barre à quatre entrées (Fil, Compteur, Stats, Réglages), « Fil » revient au dernier filtre choisi. L'entête ne garde que le titre, l'icône ↻ et la tuile : gros chiffre « J-n » (jours civils à Paris, comme l'écran de chargement), « H-n » dans les dernières 24 h, « +n j » après la sortie, « SORTI ! » le jour même. Les pastilles d'erreur ont suivi leurs boutons (Stats, Réglages).
- **Ce que ça règle** : l'entête sur deux lignes à 320 px et le saut du 18/11, qui figuraient à trancher dans RESTE-A-FAIRE ; la tuile est faite pour plusieurs lignes.
- **Écart avec ce que j'avais annoncé, dit** : j'avais écrit que « Relancer le robot » irait dans Réglages › Données, une carte qui n'existait pas, avant qu'Antoni choisisse la tuile ; et mes premières mesures d'entête (159 px) omettaient ce bouton.
- **Contrôles** : un test de structure et un test navigateur (320 et 390 px, clair et sombre : aucun débordement, entrées de 44 px, barre entière, gestes, gros chiffre à quatre dates, icône ▶ avec jeton). Plusieurs anciens contrôles ont été adaptés : l'entête à trois icônes et la rangée « Actualiser ». Le cache de l'app passe à la version 75.- **Ajusté après coup (07/11/2026)** : le gros chiffre dit les jours ENTIERS restants (« J-11 » pour 11j 13h), comme le texte de la tuile, et non plus les jours civils de l'écran de chargement (« J-12 »). Choix d'Antoni : mieux vaut que la tuile ne se contredise pas.

### Un seul compteur dans la tuile — 07/11/2026

- **Demande d'Antoni** : « pourquoi il y a 2 fois le compteur en haut ? fusionne les 2, on garde que le gros ». C'était ma faute de conception : la tuile portait le gros chiffre ET l'ancien texte « Sortie dans 11j 11h », et je l'avais signalé sans le faire trancher.
- **Fait** : #countdown EST le gros chiffre. Sa précision croît avec l'urgence : jours et heures, puis jours-heures-minutes sous sept jours, puis HH:MM:SS le dernier jour ; « +n j » après la sortie, « SORTI ! » le jour même. Sous-titre fixe « avant la sortie » (« depuis la sortie » après). La phrase « C'EST BIENTÔT » est partie ; la couleur et la pulsation du palier final restent. Le bouton, dont le texte est un chiffre nu, a un nom accessible qui dit ce qu'il compte.
- **Gardé tel quel, dit** : les couleurs fluo des paliers (surligneur en thème clair, choix du 28/10), donc le chiffre est posé sur une bande jaune à plus de sept jours. Le gros chiffre « J-n » et « H-n » du lot précédent disparaît.
- **Contrôles** : un test de structure (plus de « Sortie dans », trois précisions, nom accessible) et le test navigateur à cinq dates avec un seul compteur de plus de 30 px. Les anciens contrôles du texte du compteur sont adaptés. Cache v76.

### Compteur coloré, sans surlignage — 07/11/2026

- **Demande d'Antoni** : « supprime le surlignage et colore plutôt ». Le surligneur fluo du thème clair (fond jaune, orange ou rose derrière le chiffre) était posé sur un gros chiffre de 32 px et pesait trop.
- **Fait** : en thème clair, le compteur est un texte coloré, sans fond, sans contour (le `outline` du surligneur est parti) ni halo : jaune doré, orange, rose, versions assombries des teintes fluo, car le fluo ne passe pas sur blanc (le jaune tombe à 1,1:1). Mesuré sur la tuile, fond le plus clair qui les porte : 4,9 / 4,9 / 5,4:1, pour un seuil de 4,5. Le panneau du compteur reprend les mêmes teintes. Le thème sombre ne change pas (texte fluo et halo).
- **Aussi retiré, dit** : l'anneau statique que le dernier palier affichait en mode « mouvement réduit » autour du chiffre, qui ressemblait à un cadre de surlignage. En mouvement réduit, le dernier jour n'a donc plus que sa couleur ; sans réduction de mouvement, il garde sa pulsation.
- **Contrôles** : le contrôle des paliers fluo, qui exigeait le surligneur en clair, exige maintenant un texte coloré sans fond ni contour, à 4,5:1 sur la tuile, et le même texte dans le panneau ; un contrôle de structure lit la feuille de style. Cache v77.- **Revu aussitôt (07/11/2026)** : Antoni veut le fluo « tout le temps », y compris en thème clair, donc pas de texte assombri. Planche à trois pistes (tuile sombre, trait sombre, ombre serrée) ; il a choisi le trait. Le texte est donc le fluo des paliers, cerné d'un trait sombre de 1,5 px (--compte-encre, derrière le remplissage), sans fond, contour, ni halo, dans l'en-tête et le panneau. La lisibilité ne vient plus du contraste fluo/fond (le jaune y fait 1,1:1) mais du trait : 16,8 / 7,8 / 5,4:1 entre le fluo et lui. Cache v78.- **Contrôle de contraste modifié, dit** : le balayage de contraste des deux thèmes a d'abord échoué sur ce choix (le jaune fluo à 1,02:1 sur la tuile, 15 textes en défaut). Je n'ai pas baissé de seuil : la sonde tient maintenant compte d'un trait de contour opaque d'au moins 1 px, et retient le PLUS FAIBLE des deux rapports (remplissage/trait, trait/fond), seulement s'il dépasse celui du remplissage nu. Le seuil exigé ne bouge pas. Sans trait, ou avec un trait clair, le contrôle échoue comme avant, ce que sa première exécution a prouvé (1,02:1).

### Compteur retiré de la barre du bas — 07/11/2026

- **Demande d'Antoni** : « supprime compteur de la barre des onglets, j'y accède directement en appuyant sur les jours dans l'entête ». La tuile ouvrait déjà le détail : l'entrée de la barre était un doublon.
- **Fait** : la barre garde trois entrées, Fil, Stats, Réglages ; le bouton et l'icône « timer », devenue inutilisée, sont retirés (le contrôle des icônes refuse un symbole sans usage). Le test navigateur ouvre maintenant le détail en touchant la tuile.
- Cache v79.

### Réglages en page, plus en pop-up — 07/11/2026

- **Demande d'Antoni** : « quand j'appuie sur réglages, il faut ouvrir une nouvelle page plutôt qu'un pop-up ». Choix : vue dans l'app (pas de changement d'adresse, comme Stats), barre du bas visible avec « Réglages » allumé, entête visible.
- **Fait** : #settingsOverlay devient une section de page, sous l'entête, qui masque le fil tant qu'elle est ouverte (classe vue-reglages sur le corps). Plus de voile, de cadre, de fond figé ni de piège du focus : le titre reçoit simplement le focus à l'ouverture. Le bouton « Fermer » disparaît : « Fil » ou « Stats » dans la barre referment la page. Les quatre rubriques, qui étaient collées en bas du pop-up, passent EN HAUT de la page (collées en défilant), puisque le bas est pris par la barre de l'app. Une fonction unique allume l'entrée de la barre du bas (Fil, Stats ou Réglages, jamais deux).
- **Contrôles** : le contrôle des dialogues ne compte plus les Réglages parmi les pop-ups ; la structure de la page est vérifiée ; un test navigateur à 320 et 390 px (clair et sombre) mesure l'ouverture sous l'entête, la barre allumée, le focus, les rubriques collées, le dernier réglage au-dessus de la barre et la fermeture par Stats et Fil.

### Statistiques sans les onglets du fil — 07/11/2026

- **Demande d'Antoni**, capture à l'appui : dans la page Statistiques, les onglets du fil (Tous les articles, Actu majeure, Non Rockstar, Rockstar, RockstarMag) et la ligne « n affichés · n non lus · n masqués » restaient affichés alors que le fil est masqué : « y a pas besoin de ça ». Un reste du temps où Statistiques était un simple bouton de l'entête.
- **Fait** : une classe sur le corps (vue-detail) les masque dans Statistiques ET dans le Journal, qui avait le même défaut ; « Fil » les rend. Aucun onglet ni compteur n'est retiré du fil lui-même.
- **Contrôles** : le test navigateur vérifie qu'aucun des six éléments n'est visible dans Statistiques et dans le Journal, et qu'ils reviennent avec le fil ; un contrôle de structure lit la règle et le basculement. Cache v81.

### En-tête final : quatre tuiles et ligne réduite — 07/11/2026

- **Demande d'Antoni**, sur planches : revoir l'entête. Choix : l'idée « quatre tuiles » (jours, heures, minutes, secondes, toutes vivantes, la tuile des jours grisée le dernier jour), le libellé centré dessous (« avant la sortie », puis « depuis la sortie »), la pastille « Backend » à côté du ↻ avec le titre et un ▶ discret pour relancer le robot, et une ligne réduite de 52 px qui se colle en haut dès que l'entête complète a quitté l'écran.
- **Fait** : la rangée du haut (titre, pastille, ▶, ↻) est centrée sur une seule ligne ; la pastille est un point seul sur petit écran (le mot dès 360 px sans jeton, dès 430 px avec : le ▶ prend la place) ; #countdown est le bouton qui porte les quatre tuiles, coloré par son palier (fluo et halo en sombre, fluo et trait sombre en clair) ; la ligne réduite (observateur d'intersection, 52 px) affiche le titre, un point vert seulement en mode backend GitHub et le compteur à précision croissante (jours-heures, puis minutes, puis HH:MM:SS le dernier jour, « +n j » après la sortie). Le jour « AUJOURD'HUI » et les rubriques des Réglages se collent dessous.
- **Défaut de ma maquette, dit** : avec un jeton à 390 px, titre + pastille avec son mot + ▶ + ↻ mesuraient 360 px pour 330 disponibles, et le ↻ était coupé ; ma première planche l'affichait sans que je l'aie vu. D'où la règle : avec un jeton, le point remplace le mot sous 430 px. La pastille était aussi posée 6 px plus bas que le titre sur la maquette ; le code les centre, et un contrôle le mesure.
- **Contrôles** : un test de structure et un test navigateur (320 et 390 px, avec et sans jeton) : centres verticaux alignés à 1 px, rien ne sort de la carte, libellé centré, ligne réduite cachée en haut et collée en défilant, point vert seulement en mode backend, jour et rubriques sous la ligne. Les contrôles du compteur, de l'entête et des rubriques sont adaptés. Cache v82.

### Fenêtre du compteur centrée, barre rectangulaire — 07/11/2026

- **Demande d'Antoni**, capture à l'appui : la fenêtre du compteur devait être centrée en hauteur et en largeur sur l'écran, arrondie sur ses quatre coins (elle ne l'était qu'en haut), et la barre de progression devait être rectangulaire « pour mieux voir le pourcentage complété ».
- **Cause** : la fenêtre avait le style d'une feuille ancrée en haut (coins du haut arrondis, pas de bord en bas), et la barre était une pastille dont les bouts arrondis mangeaient les derniers pourcents : à 99,4 % elle paraissait pleine.
- **Fait** : fenêtre centrée (verticalement et horizontalement), quatre coins arrondis avec un bord en bas, hauteur maximale de l'écran moins 32 px (elle défile alors chez elle) ; barre à coins vifs, haute de 28 px, avec un contour et un fond de piste qui montrent la part restante. Rien d'autre ne change : les feuilles Filtres et Informations gardent leur style.
- **Contrôles** : un test navigateur (320 et 390 px, clair et sombre) mesure le centre de la fenêtre (à 1 px), les quatre rayons égaux, la barre à coins vifs et la part restante visible ; un contrôle de structure lit la feuille de style. Cache v83.

### Compteurs jumeaux : mêmes tuiles dans l'en-tête et la fenêtre — 07/11/2026

- **Demandes d'Antoni** : « grossis les chiffres du compteur comme ceux de la carte en tuiles, dégage les mois, fais les mêmes tuiles que sur l'entête », puis « le compteur principal et celui en haut de la carte doivent toujours être pareils, de vrais jumeaux monozygotes ».
- **Fait** : les mois et les semaines disparaissent. Le haut de la fenêtre reprend les quatre tuiles de l'en-tête (jours au total, heures, min, sec, libellé « avant la sortie » dessous). Pour qu'ils ne puissent JAMAIS diverger, il n'y a plus qu'UNE implémentation : une fonction de balisage (htmlTuilesCompteur), une fonction d'écriture (ecritCompteur, qui vise tous les compteurs d'un coup avec le même instant), une feuille de style (.tuile-compteur .countdown). Le panneau pose ses tuiles vides puis appelle updateCountdown, comme le rythme de l'en-tête. Retirés : le découpage en mois civils (et son piège de setMonth), les six unités, la coupe des zéros de tête sous 24 h, la phrase parlée, les tuiles propres du panneau, et deux exceptions de contraste (la tuile des jours à 00 est grisée sans opacité).
- **Défaut trouvé en route, dit** : un nombre de jours à TROIS chiffres (après le 27/02/2027, soit 100 jours après la sortie) débordait de sa tuile à 320 px, dans l'en-tête comme dans la fenêtre ; les chiffres passent à 20 px au-delà de 99. Mesuré à 111 jours.
- **Contrôles** : un test « jumeaux » compare, tuile par tuile, chiffres, tuile grisée, libellé, nom accessible et rendu (corps, graisse, couleur, halo, trait, fond, bord, rayon), à six échéances, deux thèmes, deux largeurs, et une seconde plus tard. **Preuve qu'il sait échouer** : en faisant diverger le panneau (chiffres à 30 px), il rend 36 échecs. Cache v84.- **Équivalences en cartes à icônes (07/11/2026)** : Antoni a demandé cinq nouvelles présentations pour les quatre totaux du bas de la fenêtre (11 jours, 273 heures, 16 439 minutes, 986 397 secondes) et a choisi la 2 : quatre cartes 2 × 2, une icône Material et le nom de l'unité au-dessus, le nombre en gros dessous, un filet d'accent à gauche. Les icônes (calendrier, horloge, sablier, minuteur) entrent dans le sprite. Un total de neuf signes ou plus passe à 15 px : sans cela, le pire cas (150 893 998 secondes à deux jours de l'annonce) dépassait de sa carte à 320 px ; mesuré, il tient. Choix à garder en tête : « 11 jours » y répète la première tuile du haut. Cache v85.

### Après la sortie : mois et années, agenda caché, note réduite — 07/11/2026

- **Demandes d'Antoni** : après la sortie, sur tous les compteurs, ajouter les mois et les années quand il y en a besoin ; supprimer le 9 novembre de l'agenda ; ne garder de la note que « Barre remplie depuis l'annonce du jeu, le 4/02/22 » ; après la sortie, plus de dodos, et l'agenda caché (son code reste de côté, pour de futurs DLC ou mises à jour avec des dates officielles).
- **Fait** : des mois civils (comptés depuis le 19) puis des années s'ajoutent aux tuiles seulement quand il y en a besoin : quatre tuiles jusqu'à un mois, cinq (mois, j, h, min, s) ensuite, six (an, mois, j, h, min, s) à partir d'un an, dans l'en-tête ET dans la fenêtre, par la même fonction : les jumeaux le restent. À cinq tuiles et plus, les libellés s'abrègent (j, h, min, s) et les chiffres passent à 22 puis 18 px pour tenir à 320 px (mesuré : rien ne sort, six tuiles comprises). La ligne réduite dit « +3 j », « +1 mois 5 j », « +1 an 2 mois ». Avant la sortie, rien ne change : quatre tuiles, pas de mois. Le piège du 31 janvier + 1 mois, qui avait été retiré avec le découpage en mois, revient avec sa fonction.
- **Agenda** : l'entrée du 9 novembre (résultats trimestriels de Take-Two) est retirée de docs/agenda.json sur instruction explicite d'Antoni ; il reste cinq entrées. Après la sortie la fenêtre n'affiche plus l'agenda ni les dodos ; le code de l'agenda et son fichier restent.
- **Note** : elle ne dit plus que d'où part la barre ; la date de sortie en toutes lettres et sa variante « depuis » sont retirées.
- **Retiré avec la refonte, pour mémoire** : la tuile de trois chiffres de jours (plus possible : les jours repartent à zéro chaque mois). Cache v86.- **Après la sortie : plus de barre, une note qui explique le compteur (07/11/2026)** : la barre de progression allait de l'annonce à la sortie, donc elle restait pleine pour toujours ; elle disparaît de la fenêtre dès la sortie (elle avait déjà perdu son pourcentage au profit d'un « Sorti » le 20/10). La note devient « Temps écoulé depuis la sortie du jeu, le 19/11/26 », sans phrase de plus. Avant la sortie, rien ne change. Cache v87.

### Documents de suivi remis d'aplomb — 07/11/2026

- **Constat, dit** : après le retrait de l'entrée du 9 novembre de l'agenda et le masquage de l'agenda après la sortie, RESTE-A-FAIRE.md et la liste de la répétition du 10/11 (tasks/repetition-10-11.md) parlaient encore de cinq dates et du 9/11. CLAUDE.md demande de tenir RESTE-A-FAIRE.md à jour à chaque lot : je ne l'avais pas fait pour ces lots.
- **Fait** : quatre dates à reconfirmer au lieu de cinq ; la ligne du 11/11 ne cite plus que l'entrée du 18/11 ; une rubrique « À trancher » note que l'agenda, les dodos et la barre disparaissent à la sortie.
- **Pas fait** : les tâches planifiées du compte (list_triggers) ne sont pas dans le dépôt ; leurs messages peuvent encore citer le 9/11.

### Chemin du navigateur de test et rappels du compte remis d'aplomb — 07/11/2026

- **Constat** : `CLAUDE.md` et `README.md` citaient `chromium_headless_shell-1194/chrome-linux/headless_shell`. Ce dossier n'existe plus dans le conteneur : `ls /opt/pw-browsers` donne `chromium_headless_shell-1243`, et le binaire s'appelle `chrome-headless-shell` (lancé avec Playwright : Chromium 153.0.8010.12).
- **Fait** : les deux fichiers cherchent désormais le dossier (`$(ls /opt/pw-browsers/chromium_headless_shell-*/*/chrome-headless-shell)`) au lieu de le figer. Les quatre rappels du compte qui étaient périmés ont été réécrits (10/11 ×2, 19/11 09h00, 22/11) : quatre dates d'agenda, compteur « Depuis la sortie », même recherche du dossier.
- **Pas rejoué** : la suite navigateur complète n'a pas été relancée avec la nouvelle commande ; seul le lancement du binaire a été vérifié. La CI, elle, la lance de son côté.

### Palette du jour J, texte à 12 px, balayage « mettre de côté », cycle de couleurs — 10/11/2026

Demandé par Antoni sur planches (07 au 10/11/2026) : A palette du jour J, B texte et coins, C balayage, puis un cycle de couleurs cyan ↔ rose. Rien de tout ça n'est vu sur un vrai téléphone : tout est mesuré dans le navigateur de test (320 et 390 px).

- **A. Palette du jour J.** Dès le 19/11/2026 00:00, l'accent passe du bleu au rose (sombre `#ff5cae`, clair `#b8146f`) et les chiffres du compteur au cyan `#19e6ff`, cerné du trait sombre en clair. Contrastes mesurés avant d'écrire : rose sombre 6,46:1 sur `--bg-panel`, rose clair 6,24:1 sur blanc, cyan 12,06:1 sur la tuile sombre. **Erreur de ma part** : ma règle claire ne posait que le contour, pas la couleur, et le palier « final » (plus spécifique) gardait le premier jour rose en clair. `test_palette_du_jour_j` l'a attrapé à sa première exécution.
- **B. Texte à 12 px, coins.** Avant : 207 éléments de texte à 10 ou 11 px (72 + 135) et quatre rayons. Après : aucun texte sous 12 px, et les 4 px ne restent qu'aux éléments sans texte (favicons de 14 px, barres et pastilles de légende des graphiques, poignée de feuille) : 31 éléments au lieu de 140 sur le fil. Les cartes passent de 377 à 380 px (181 à 184 sans photo). **Régression trouvée par la suite** : à 360 et 368 px la pastille « Backend GitHub » passait de 116 à 132 px et ↻ tombait à la ligne (rangée de 308 px pour 298). Corrigé en retirant l'espacement des lettres, en passant le remplissage à 5 px et l'écart de la rangée de 8 à 6 px : 295 px.
- **C. Balayage d'une carte.** Vers la droite : lu / non lu (inchangé). Vers la gauche : mettre de côté / retirer, la même fonction que l'étoile (`basculeCote`). Avant, les deux sens faisaient lu / non lu. Changement de comportement voulu par Antoni.
- **Cycle de couleurs.** L'accent et les chiffres passent du cyan au violet vif puis au rose en 4 s, tuiles décalées de 450 ms (« en vague »). Actif d'office les 24 h qui suivent la sortie, allumable un autre jour, coupable (case « Couleurs animées » des Réglages ; `settings.cycleCouleurs` : `null` automatique, `true`, `false`). Remplace la pulsation d'opacité du premier jour tant qu'il tourne ; à l'arrêt si le téléphone réduit les animations. Contraste mesuré sur les couleurs intermédiaires : sombre ≥ 5,96:1, clair ≥ 5,10:1.
  - **Erreur de conception, rattrapée par la mesure.** Ma première version animait `--accent` sur `<html>` : 6 016 ms de calcul de style sur 8 s (75 % du processeur) avec 60 cartes, 18 ms par image, et 109 ms avec 500 cartes. Figer l'accent sur `#feed` n'y changeait rien (16,6 ms). Version livrée : une animation par petit bloc (en-tête, barres, recherche, onglets, statistiques, journal, pages), la liste d'articles exclue, 12 pas par seconde. Coût mesuré, cycle allumé : style 6,4 % (0 carte), 6,8 % (60), 10,4 % (500), contre 0,05 à 0,4 % cycle coupé. **Ce coût n'est pas nul** : à surveiller sur le téléphone.
  - **Ce qui ne cycle pas**, et c'est dit : la liste d'articles (une animation par carte coûtait encore 21 ms par image avec 500 cartes), les couleurs de statut (vert, orange, rouge) et les badges de catégorie (ils portent un sens).
  - **Un réglage jamais touché reste automatique** : seul le clic sur la case écrit `cycleCouleurs`. Sans cela, enregistrer un autre champ hors du jour J aurait figé le réglage sur « non ».
  - Le contrôle du pipeline qui exige `ease-in-out` sur toute animation infinie traite le cycle à part (il est par pas, exprès) et verrouille `--cycle-pas: steps(12)` ; ce n'est pas un seuil baissé.
- **Contrôles ajoutés** : palette (`test_palette_du_jour_j`), contraste de cette palette (`test_contraste_jour_j`), 12 px et coins (`test_texte_douze_px_et_coins`), balayage (`test_balayage_des_cartes`, vrais gestes tactiles), cycle (`test_cycle_de_couleurs`) et son contraste à cinq instants (`test_contraste_du_cycle`). **Prouvés capables d'échouer** : contre l'ancien code, 27 vérifications échouent sur les quatre premiers et 44 sur le cycle et la palette ; recalage des horloges supprimé → le contrôle de synchronisation échoue ; violet clair `#d8c8ff` → 83 textes sous le seuil ; réglage écrit par un autre champ → deux échecs.
- **Premier passage de la CI : trois échecs que mon poste ne voyait pas** (corrigés dans le même lot).
  - Un `<small>` de la jauge « Ma lecture » valait 10 px (83 % de son parent à 12 px) : la CI a un réseau ouvert, l'app y charge le vrai fil et la jauge apparaît, alors que mon poste reste hors ligne. Corrigé (12 px explicites), et le contrôle fabrique maintenant la jauge pour la balayer toujours. **Mon contrôle « 12 px » avait donc un angle mort** que le jeu de données du poste cachait.
  - Deux échecs des « tuiles identiques » le jour J : l'écart était d'un point sur une couleur (`rgb(25, 230, 255)` contre `rgb(26, 229, 254)`), la fin d'une transition de couleur sur une machine plus lente. Artefact de mesure, pas un défaut visible : le contrôle attend maintenant la fin des transitions avant de lire.
  - J'avais ajouté une resynchronisation du panneau du compteur à l'ouverture, avant de mesurer qu'elle était superflue : `getAnimations()` force le calcul du style, donc `syncCycle()` voit déjà les tuiles qui viennent d'apparaître. Retirée ; le contrôle de phase du panneau est gardé, et il échoue (700 ms d'écart) quand le recalage est neutralisé.
  - Mon gel des animations pour mesurer le contraste du cycle mettait en pause **toutes** les animations, transitions de couleur des onglets comprises, et les ramenait à leur premier instant : à 0 ms l'onglet « Robot » était lu blanc sur blanc (1,00:1), un contraste qui n'a jamais existé à l'écran. Erreur de mon instrument, pas de l'app. Le gel ne touche plus que les animations du cycle, et le contrôle attend la fin des transitions avant de mesurer.
- **Pas fait** : Stats et Réglages gardent leur en-tête déplié et leurs onglets (choix d'Antoni) ; cycle sur la liste d'articles ; essai sur un vrai téléphone.

### Agenda reconfirmé, Stats et Réglages compacts, plan pour `source_link` — 10/11/2026

- **Agenda.** Antoni a confirmé les quatre dates (10/11, 12/11, 18/11, 19/11) : `verifie_le` passe au 2026-11-10 (valable jusqu'au 24/11, donc toute la nuit de la sortie) et `genere_le` aussi. Preuves du fil (09:01 UTC) : précharge 224 articles sur 7 jours et 168 sites, « preload begins today » à 08:47 ; boîtes 6 articles (« en magasin dès le 12 novembre », « boxed code copies on November 12 ») ; embargo 24 articles et 22 sites, tous au conditionnel, rien de neuf depuis le 04/11 ; carte de Leonida 7 articles. **Doutes écrits, que la confirmation n'a pas levés** : Amazon repousse la livraison Xbox des exemplaires physiques au 28/02/2027 (GameGPU, 09/11) ; le mot « gratuit » de la carte n'est pas confirmé (RTBF : « une carte du jeu à 1 dollar » ; Push Square : l'édition physique n'inclut pas la carte). Antoni a confirmé le 19/11 malgré ce doute. Je n'ai pas pu lire l'article officiel : la page Rockstar ne livre qu'une coquille de 7 Ko dans le conteneur, le contenu est chargé par JavaScript.
- **Stats et Réglages sans l'en-tête déplié** (planche de Antoni). Sur ces deux pages l'en-tête (environ 268 px sur 844) est masqué ; l'observateur de `brancheBarreHaute` voit alors l'en-tête hors de l'écran et allume la ligne réduite, sans code de plus. Classe `vue-stats` posée par `setTab`. « Ma lecture » devient « Lecture » (une ligne comme ses trois voisins), « Dans le fil » passe en grille à deux colonnes. **Erreur de ma maquette, corrigée avant de coder** : elle masquait tous les paragraphes « Touche une colonne » sauf le premier, mais ce paragraphe est aussi l'endroit où s'écrit la valeur de la colonne touchée : sans lui, le toucher ne montrait plus rien. Le code vide les paragraphes sauf le premier et GARDE leur hauteur (`min-height`), sinon le graphique sauterait sous le doigt au premier toucher ; un contrôle le mesure. Contre l'ancien code, 10 des 24 vérifications du contrôle échouent. Le contrôle des Réglages, qui exigeait l'en-tête déplié, est adapté : c'est le changement voulu, pas un seuil baissé.
- **`source_link` : plan, rien codé** (choix d'Antoni : 3 jours au lieu de 7). Mesuré sur le fil du 10/11 09:01 : `feed.json` compressé 1040 Ko à 7 jours (état actuel), 871 Ko à 3 jours (−16 %), 852 Ko à 2 jours (−18 %), 748 Ko sans le champ (−28 %) ; `feed-recent.json` −52 % sans le champ. Le champ ne sert plus qu'à `migreLiensDecodes` : retirer tout rendrait possible un nouvel incident comme celui du 03 au 06/10. En attente du « go » avant de changer `JOURS_SOURCE_LINK_PUBLIE` (et les contrôles qui citent 7 jours).
- **Rappels du compte** : ceux qui touchaient l'app ou disaient « le code est gelé » sont mis à jour ; un rappel est créé pour le 20/11 à 10h (le cycle de couleurs s'est-il arrêté ?).
- **La CI de cette PR a relevé deux défauts de mes contrôles du cycle de couleurs (lot du 10/11, PR #256)** — erreurs de ma part, dites et corrigées.
  - J'avais retiré la resynchronisation du panneau du compteur à l'ouverture en la jugeant « superflue » : mon poste, rapide, voyait le panneau en phase avec l'en-tête. La CI, plus lente, l'a vu à 623 ms. J'ai remis une resynchronisation, cette fois sur l'événement `animationstart`, qui part exactement quand une animation du cycle démarre, et non sur un délai.
  - **Le contrôle qui devait la protéger ne la protégeait pas.** Posé dans `test_cycle_de_couleurs`, qui installe l'horloge simulée de Playwright, il restait vert avec les deux affectations de recalage supprimées (53 sur 53) : sous cette horloge, toutes les animations démarrent à la même date, 0, sans aucun recalage. Je l'ai déplacé dans `test_cycle_synchronise`, sur l'horloge RÉELLE, avec le processeur ralenti ×6 à l'ouverture du panneau. Prouvé : recalage supprimé, il échoue trois fois (écart de 467 ms sur le panneau) ; sur le code réel, six passages sur six. Les anciennes vérifications sont retirées de l'ancien test, parce qu'elles donnaient une assurance qu'elles n'avaient pas.
  - Un navigateur sans tête ne produit pas d'image tant que rien ne l'y oblige : les animations du panneau restaient « en attente » (`startTime` nul) et étaient lues avant leur départ. Une capture d'un pixel force l'image.
  - Un contrôle de la jauge « Ma lecture » (`test_graphiques_detailles`) lisait la première image, avant que le chargement d'arrière-plan de l'historique (la CI a le réseau, pas mon poste) ne la redessine : il attend maintenant qu'une part lue soit visible. Je n'ai pas reproduit cet échec en local : l'hypothèse (course avec le chargement) n'est pas prouvée ; si la CI le revoit, ce sera un vrai défaut.

### `source_link` : trois jours au lieu de sept — 10/11/2026

- **Décision d'Antoni** (« Go pour source_link à 3 jours »), à la place de la suppression complète décidée le 27/10 et jamais faite : le champ sert encore à l'app (`migreLiensDecodes`) pour suivre un article dont le robot corrige le lien. `JOURS_SOURCE_LINK_PUBLIE` passe de 7 à 3 dans `feed_store.py`.
- **Mesuré avec la vraie fonction** (`elague_source_link`) sur le fil publié du 10/11 (5 754 articles, 1 498 avec le champ) : 862 champs retirés, `feed.json` compressé 1 044 Ko → 876 Ko (−16,1 %). Même fil, autres fenêtres : aucune 748 Ko, 1 j 827 Ko, 2 j 852 Ko. Le gain n'apparaît qu'au PROCHAIN passage du robot : je n'ai pas touché `feed.json` à la main.
- **Ce qui se perd**, écrit dans le code et ici : un téléphone resté fermé plus de trois jours, pendant lequel le robot corrige un lien, verrait l'article repasser « non lu » (comme les 453 du 03 au 06/10).
- **Pourquoi les contrôles existants ne suffisaient pas** : ils passent tous `jours=7` en dur, donc changer la constante ne les faisait pas bouger. Deux contrôles ajoutés au pipeline verrouillent la valeur (3) et le comportement par défaut (un article de 2 j 23 h garde son champ, un de 3 j 1 h le perd). Prouvé contre l'ancien code : ils échouent (« trouvé : 7 »).

### Carte de Leonida précisée, répétition du 10/11 faite — 10/11/2026

- **Doute levé par Antoni, après lecture de l'article officiel** : la carte de Leonida est GRATUITE en téléchargement ; l'affiche recto-verso LIVRÉE coûte 0,99 $. Cela concorde avec Push Square (« l'édition physique inclut un poster, mais ce n'est toujours pas la carte ») et lève le doute posé par le titre de la RTBF (« une carte du jeu à 1 dollar »). Je n'avais pas pu lire cet article moi-même : la page ne livre qu'une coquille vide dans le conteneur. Le libellé de l'entrée du 19/11 passe de « Affiche et carte de Leonida, en téléchargement gratuit » (qui laissait croire que l'affiche aussi était gratuite) à « Carte de Leonida en téléchargement gratuit ; affiche recto-verso livrée : 0,99 $ » (80 caractères au plus, limite du contrôle). Aucune entrée n'entre ni ne sort ; la correction est soumise à Antoni par la PR.
- **Répétition générale du 10/11** : faite par Antoni, « tout va bien ». La liste `tasks/repetition-10-11.md` est cochée, et sa section sur la nuit du 18 au 19/11 est réécrite pour l'état actuel : le compteur monte, plus de barre, plus de dodos, plus d'agenda, palette rose et cyan, cycle de couleurs 24 h. Elle parlait encore d'une barre « Sorti » et de dodos qui disparaissent.
- **Vérifié par Antoni sur son téléphone** : le cycle de couleurs lui plaît ; le texte à 12 px et les coins tiennent bien ; le balayage vers la gauche (mettre de côté) lui convient ; Stats et Réglages sans l'en-tête déplié lui conviennent. Les mesures (6,4 à 10,4 % de calcul de style avec le cycle allumé) restent celles du poste de test : il n'a signalé ni chauffe ni saccade.

### Les effets du jour J, lot 1 — 11/11/2026

- **Demandé par Antoni sur planches** (idées 1, 6, A à E, puis « le liseré autour de tout l'écran, écran de démarrage compris », « le cycle partout », « une case par effet pour tester ») : tout est codé, rien n'est vu sur un vrai téléphone, tout est mesuré dans le navigateur de test.
- **Un cadre de 3 px** en dégradé cyan, violet, rose fait le tour de l'écran (`#cadreEcran`, par-dessus l'écran de chargement, sans gêner les appuis). Il REMPLACE les liserés du panneau et de la barre réduite (choix d'Antoni). Un élément et non un pseudo-élément : l'animation d'un pseudo-élément n'est pas celle que `syncCycle` recale. Il tourne en 24 pas en 4 s (jamais en courbe continue : une couche plein écran redessinée à chaque image coûterait cher ; verrouillé dans `test_pipeline`), et reste fixe sans le cycle ou quand le téléphone réduit les animations.
- **Cinq cases** dans « Couleurs » (`cycleCouleurs`, `coulCadre`, `coulBarreEtat`, `coulChargement`, `coulControles`), même règle que le cycle : `null` automatique (24 h), `true`, `false`, écrites par `basculeEffet` seulement. **Plus un bouton « Lancer le halo »** : le halo de minuit dure une seconde, il ne se règle pas par une case. Il part tout seul quand le compteur passe à zéro SOUS LES YEUX (pas à l'ouverture après minuit).
- **Libellé** « GTA VI est sorti · J+N » en dégradé (« depuis la sortie · J+N » sans la case). Le dégradé garde le violet du cycle comme couleur de repli, c'est celle que lit le contrôle de contraste : chaque couleur du dégradé tient 4,5:1 sur le panneau, en clair comme en sombre. Deux contrôles de l'en-tête attendaient l'ancien libellé : mis à jour, c'est le changement voulu et non un seuil baissé.
- **Barre d'état** : 16 % de la couleur du cycle mêlés au fond de la page, réécrits quatre fois par seconde sur l'horloge du document ; rose fixe sans cycle. **Non vérifié sur un téléphone** : selon l'appareil la barre peut ne pas se redessiner.
- **Écran de chargement** : le « VI » du logo vire au rose par rotation de teinte (125°). **Défaut connu** : le carré sombre du logo prend aussi une teinte et devient faiblement visible (`#140d0d` environ contre `#0a0d0f`). À regarder sur le téléphone.
- **Discord** : `couleur_compteur` rend le rose du site (`COULEUR_COMPTEUR_APRES`) à partir de la sortie, au lieu du bleu neutre ; un contrôle le relie à l'accent de `html.apres-sortie`.
- **Preuves par mutation** : le test des effets a d'abord passé du premier coup (95/95), ce qui ne prouve rien. Douze mutations du code : dix attrapées tout de suite, **deux échappaient** (une case qui figeait les AUTRES effets en « true », et un dégradé dont le remplissage n'était jamais lu). J'ai ajouté les deux contrôles ; les douze mutations sont maintenant attrapées.
- **Pas dans ce lot** (lot 2) : le chevron « Par source », les idées 4, 5, 7, 8, 9, 10, 11, et le cycle sur les étoiles et pastilles des cartes (coût processeur à mesurer avant).

### Les coins du cadre, écran arrondi du S26 — 11/11/2026

- **Défaut trouvé par Antoni sur son téléphone** : le cadre du lot 1 avait des angles droits, rognés par les coins arrondis de son écran. **Mon erreur** : je l'avais signalé comme réserve (« coins rognés sur un écran arrondi ») sans le corriger d'avance, alors que le jour J on regarde l'écran, pas la page.
- **Le rayon n'est pas dans les fiches.** Antoni m'a envoyé à la fiche technique du S26 Ultra : Samsung publie 6,9 po pour le rectangle et 6,7 po « coins arrondis compris », jamais un rayon. L'écart de 0,2 po (5,1 mm) donne un rayon d'environ 6 mm, à ±3 mm près (les deux diagonales sont arrondies au dixième), soit une trentaine de pixels CSS. Le défaut est donc **32 px, une estimation et non une mesure**, écrite comme telle dans le code et dans les Réglages.
- **Le curseur** « Coins de l'écran » (0 à 60 px, `settings.rayonCadre`) règle le rayon ; le cadre s'affiche tout seul pendant le réglage, même case décochée, pour régler ce qu'on voit.
- **Le trait est maintenant une vraie bordure arrondie** : son bord intérieur prend de lui-même le rayon moins l'épaisseur, ce que ne faisait pas le masque sur la zone de contenu. Le halo suit les mêmes coins.
- **Contrôle** (`test_coins_du_cadre`, 10 contrôles) : il lit les PIXELS d'une capture à rayon 40 (hors de l'arc : le fond ; sur l'arc à 45° : le trait ; à l'intérieur : le fond). Contre un cadre aux angles droits (mutation), 4 contrôles échouent. Cache v91.
- **Précision d'Antoni juste après** : « je parle pour le bas de l'écran, en haut laisse 90 degrés ». Seuls les deux coins du BAS sont donc arrondis (`border-radius:0 0 R R`, le halo aussi) ; le haut reste à angle droit, sous la barre d'état. Le curseur s'appelle « Coins du bas de l'écran ». Le contrôle lit maintenant les pixels des deux coins du haut (le trait y va jusqu'au coin) et du bas (la courbe) ; il échoue si le haut est arrondi (3 échecs) ou le bas droit (4).
- **Contrôle des rayons de la feuille** (`test_pipeline`) : il exigeait que tout rayon passe par l'échelle `--r-*`. Exception ajoutée, une seule et comptée (deux usages exactement : le cadre et son halo), parce que ce rayon est celui de l'ÉCRAN du téléphone et se règle au curseur. Ce n'est pas un seuil baissé.
- **Rayon confirmé par Antoni : 32 px** (« 32 px, c'est nickel », sur son S26 Ultra, au curseur « Coins du bas de l'écran »). Mon estimation de départ était donc la bonne et reste le défaut. **Mon erreur** : j'avais d'abord lu « 33 px » (faute de frappe d'Antoni, corrigée aussitôt) et j'avais changé le défaut, la documentation et le texte des Réglages avant sa correction ; tout est remis à 32, rien n'a été poussé avec 33. Les contrôles lisent le défaut dans la page : aucun nombre recopié.

### Lot 2a : chevron « Par source », loupe, titres, fondu — 11/11/2026

- **Demandé par Antoni sur planches** (idées 2 variante B, 7, 8, 9, 10). Le chevron replie les trois sources derrière « Par source ⌄ » ; avec un filtre de source actif, le bouton porte son nom en couleur d'accent et la rangée s'ouvre toute seule ; fermé à chaque ouverture sinon (jamais mémorisé, choix d'Antoni). La zone de toucher fait 44 px grâce à un `::after`, sans grossir la ligne.
- **Deux défauts trouvés par le test avant la livraison** : un `button{min-height:44px}` global faisait passer la ligne de comptage de 16 à 44 px (le gain de 50 px de la planche était mangé) ; corrigé, la ligne ne gagne que 2 px. Et le bouton n'avait pas de nom accessible au démarrage, `majSources()` n'étant appelée que par `setTab`.
- **Contrôles anciens adaptés, intentionnellement** : deux tests cliquaient ou mesuraient les trois boutons de source supposés visibles. Celui des badges mesurait des boutons cachés à 0 px et passait donc « sans débordement » pour une mauvaise raison ; il déplie maintenant et attend une largeur réelle.
- **Preuves par mutation** : neuf mutations du code (filtre actif qui n'ouvre plus, zone de toucher réduite, loupe qui prend l'appui, titre resté à 14 px, trait de jour retiré, fondu qui prend l'appui ou passe au-dessus de la barre, rangée jamais repliée, nom jamais posé) : toutes attrapées, de 1 à 6 échecs.
- **Rayon des coins du cadre** : 32 px confirmé par Antoni sur son S26 Ultra (voir l'entrée précédente). Cache v92.
- **Pas dans ce lot (2b)** : tuiles de Stats (4), repère « nouveaux » (5), squelettes de chargement (11), cycle sur les étoiles et pastilles, et la bordure en dégradé de 2 px sur les cartes et les tuiles du compteur (y compris la tuile « jours » grisée, dont le texte reste gris), tournant avec le cycle.

### Lot 2b : bordures en dégradé, case globale, repère « nouveaux », tuiles de Stats — 11/11/2026

- **Demandé par Antoni sur planches** : la bordure en dégradé du cadre « sur la bordure des cartes et des tuiles », 2 px, tuile « jours » grisée comprise (la bordure, pas le texte) ; puis « une case par effet et une case globale » ; puis « pour être harmonieux, que toutes les bordures fassent la même taille ». Résultat : un jeton `--bord-ep` (2 px) pour le cadre (qui était à 3 px), les cartes et les tuiles ; une case « Tous les effets du jour J » (cochée, décochée ou à moitié) qui ÉCRIT chaque réglage ; un bouton « Remettre en automatique » (tout à `null`).
- **Coût processeur MESURÉ avant de livrer** (navigateur sans tête, logiciel, part d'un cœur ; 30 cartes affichées, 8 s) : cycle seul 11,3 % avant ce lot ; avec le cycle sur les cartes à l'écran 13,8 % ; avec les bordures 15,7 % ; avec le cadre 16,3 %. À 500 cartes : 20,9 % → 26,0 %. Seules les cartes à l'écran tournent (IntersectionObserver). **Écart avec ce que j'avais écrit** : le README annonçait « environ 6 % » pour le cycle ; cette mesure-ci donne 11 % à 30 cartes et 21 % à 500. Ce n'est pas la même machine ni le même nombre de cartes ; je corrige le chiffre du README plutôt que de le laisser.
- **Idée 11 (squelettes de chargement) : elle existait déjà** (`.skeleton-card`, cartes grises qui pulsent, absentes de mes notes). Je ne l'ai pas recodée.
- **Le repère « nouveaux · déjà vus »** n'est posé qu'une fois, avant la première carte déjà vue qui suit des cartes neuves, et jamais si tout ou rien n'est neuf. Il ne remplace pas « lu jusqu'ici » (où la lecture s'est arrêtée).
- **Les chiffres de Stats en tuiles** : 30 px, police du compteur, accent pour les deux premiers, couleur d'avertissement pour les suivants.
- **Preuves** : trois nouveaux tests (bordures 25 contrôles, repère et Stats 22, case globale 14) rejoués contre des mutations du code. Le test des bordures laissait passer une tuile décalée de 700 ms : `currentTime` d'une animation CSS n'inclut pas son délai négatif, la mesure de phase soustrait maintenant `effect.getTiming().delay`. Aucune mutation n'échappe plus.

### Le grand moment de minuit — 11/11/2026

- **Demandé par Antoni** (« on pourrait rendre le halo de minuit plus impressionnant »), sur storyboard : flash, onde de choc, halo qui respire, confettis, vibration ; six secondes ; les touches passent à travers. Le halo d'une seconde devient un moment de six secondes : un flash bref (un seul éclair, bien sous trois par seconde), deux ondes de choc parties du centre du compteur, le halo des bords qui respire trois fois, 70 confettis (départs entre 0,3 et 1,5 s, chute de 2,4 à 4,2 s : plus aucun avant 5,7 s), une vibration `[180, 80, 180, 80, 420]`. Le calque est posé à la demande et retiré à 6,3 s ; lancer deux fois n'en pose qu'un.
- **Mon premier storyboard était vide** : le navigateur de test était réglé sur « réduire les animations », et l'app coupe alors tout (c'est voulu). Je l'ai régénéré avec les animations autorisées avant de le montrer.
- **Limite dite** : la vibration est une faveur du navigateur, Android seulement, et seulement après un premier appui sur la page. À minuit, si Antoni n'a pas touché l'écran depuis l'ouverture, elle peut être refusée sans bruit ; le reste joue quand même. Non vérifiée sur un téléphone.
- **Preuves** : un test dédié (15 contrôles) et le test des effets mis à jour (le halo s'éteint à six secondes) ; sept mutations du code (dix confettis, lancements empilés, durée de 700 ms, vibration retirée, calque qui prend les appuis, animations réduites ignorées, ondes parties d'un coin), toutes attrapées. Cache v94.

### Les ondes du grand moment partaient du coin — 11/11/2026

- **Défaut trouvé par Antoni** (« le halo part depuis le coin en haut à gauche, pas du centre ») en lançant le grand moment depuis Réglages. **Mon erreur** : j'avais posé l'origine des ondes sur la boîte du compteur de l'en-tête, qui est MASQUÉ sur Réglages et Stats (sa boîte vaut zéro) : l'origine tombait en (0, 0). Mon test lisait la valeur écrite (`--cx`) et la comparait au compteur, à l'écran de départ, où il est visible : il ne pouvait pas voir le cas, et ne regardait pas où l'onde était réellement posée.
- **Corrigé** : les ondes partent du compteur de l'en-tête s'il est visible à l'écran, sinon de celui de la ligne réduite, sinon du centre de l'écran (un peu au-dessus du milieu). Le test lance maintenant le moment depuis Réglages et depuis un fil défilé : contre l'ancien code il lit exactement (0, 0) et échoue ; contre le nouveau il lit (320, 23), le compteur de la ligne réduite. Cache v95.

### Réglages › Couleurs rangés : aperçu, préréglages, détail replié — 11/11/2026

- **Demandé par Antoni** (capture à l'appui : « les paramètres couleurs, c'est le bordel »), trois visuels proposés, **rangement C choisi** avec les trois ajouts (préréglages, aperçu vivant, curseur des coins ailleurs). Avant : dix lignes à plat, des boutons de largeurs différentes, un curseur coincé, la case globale et le bouton de retour en tête. Maintenant : l'aperçu en haut (il réagit aux réglages), quatre préréglages, « Personnaliser » qui déplie les six effets, le grand moment de minuit à part, et un groupe « Écran » pour le curseur des coins.
- **Ce que j'ai décidé sans qu'on me le dise** : « Discret » = le cadre et les bordures, fixes ; ni mouvement, ni barre d'état, ni chargement, ni commandes. L'aperçu et le détail sont repliés à chaque ouverture. Remplace la case globale « Tous les effets du jour J » et le bouton « Remettre en automatique » (les préréglages « Jour J complet » et « Automatique » font la même chose).
- **Preuves** : le test de la section est réécrit (22 contrôles) ; sept mutations du code (préréglage faux, « Automatique » qui écrit false, jamais surligné, aperçu sans bordures, détail jamais replié, compte faux, curseur resté dans Couleurs) sont toutes attrapées. Cache v96.

### Tout ce qui n'est pas blanc passe dans le cycle — 11/11/2026

- **Demandé par Antoni** (« plus de couleurs dans le cycle, tout ce qui n'est pas blanc de base »), planche avant/après à l'appui. Il a retenu les quatre familles proposées, **y compris les statuts malgré mon avertissement**, avec deux précisions : l'orange suit un dégradé blanc, jaune, orange, et (après ma recommandation) **les erreurs rouges restent rouges** ; les textes gris sont teintés à 55 %.
- **Fait par jetons, pas par règles dispersées** : `--ok`, `--warn`, `--text-dim` (teinté), `--hot-texte` (« Actu majeure »), `--langue-fr/en` et les quatorze `--cat-*` prennent la valeur de l'accent LOCAL, posés sur les mêmes blocs animés et sur les cartes à l'écran ; l'orange des officiels passe par `--orange` (animé, enregistré). Deux jeux de teintes pour l'orange : `--orange` en aplat (texte presque noir par-dessus), `--hot` en texte ; en clair le « blanc » serait invisible, donc des ambres pour l'aplat et des bruns pour le texte.
- **Trois défauts rencontrés** : (1) l'ancien contrôle « couleur fixe #FF6B00 » ne voyait plus l'orange, devenu un jeton animé : je l'ai remplacé par un contrôle du pipeline qui exige 4,5:1 pour le texte #100800 sur CHAQUE teinte de l'aplat, dans les deux thèmes ; (2) **l'instrument était faux une sixième fois** : Chromium rend ce color-mix sous la forme `oklab(0.68 0.03 -0.08)`, lue comme du rgb() elle donnait du presque-noir et le balayage de contraste a rapporté 200 textes sous le seuil qui n'existaient pas ; la sonde lit maintenant toute écriture qui n'est ni rgb() ni color() par un canvas ; (3) les chiffres de mon aperçu des Réglages étaient en cyan sur fond clair (1,4:1) : ils prennent l'accent.
- **Preuves** : nouveau test (47 contrôles, trois instants, deux thèmes) et six mutations toutes attrapées (gris jamais teinté, statuts hors du cycle, erreurs rouges dans le cycle, dégradé de l'orange décalé, catégories hors du cycle, orange resté fixe) ; les balayages de contraste à cinq instants passent avec les nouvelles teintes. Cache v97.

### Le chevron « Par source » toujours sur une ligne — 11/11/2026

- **Défaut vu par Antoni** (capture à l'appui) : « Par source ⌄ » passait seul sur une deuxième ligne quand le texte de comptage (« 50 affichés · 50 non lus · 142 masqués ») était long ; il veut « toujours sur une ligne, pour tous les cas de figure ». Trois solutions dessinées ; **choisie : le chevron réduit à son icône, avec des abréviations (NR, R, RM)**, et, après sa réponse « jamais plus d'une ligne de hauteur », le texte de comptage lui-même ne passe plus à la ligne.
- **Fait** : une ligne `.comptage-ligne` qui ne passe jamais à la ligne ; le chevron en `flex:none` ; le texte en `nowrap` avec ellipse en dernier recours ; `ajusteComptage` garde la phrase la plus complète qui tient (complète, sans « masqués », « N non lus »), rappelée au redimensionnement et quand le libellé du chevron change. Les lignes d'historique et d'archive gardent leur propre rangée.
- **Mon premier test ne testait rien** : il posait le texte long AVANT de changer d'onglet, et le changement d'onglet réécrit le comptage : il mesurait donc le texte court. Quatre mutations sur six passaient. Le pire cas est posé après le changement d'onglet ; les mutations qui recréent le défaut d'origine (ligne qui passe à la ligne, texte non réductible) échouent maintenant (6 échecs).
- **Aussi corrigés dans ce lot** : le bouton « Personnaliser » des Réglages manquait d'air (2 px au lieu de 13) ; deux contrôles du lot des bordures supposaient l'orange fixe et le gris d'origine, alors que l'orange et le gris sont désormais dans le cycle.

### Minuit : 200 confettis et l'écran noir « GTA VI EST DISPO ! » — 10/11/2026

- **Demandé par Antoni** : « vraiment plus de confettis, et à la fin un écran noir avec GTA 6 est dispo en gros, avec le cycle de couleur ». Réponses aux questions : environ 200 confettis ; texte « GTA VI EST DISPO ! » ; l'écran noir reste jusqu'au toucher ; le cycle en boucle de 4 s (lecture « a »).
- **Fait** : FETE_CONFETTIS (retirée depuis, voir l entrée sur la pluie de confettis) passe de 70 à 200 ; `afficheEcranFinal` pose à 4,8 s (FETE_FINAL_MS, retirée aussi) un calque noir plein écran, fondu en 1,2 s, dont les deux lignes de texte portent `cycle-accent` ; il reste jusqu'à un appui, Échap ou Entrée ; relancer la fête le retire avant d'en reposer un ; rien du tout quand le téléphone réduit les animations. `docs/sw.js` : cache v99.
- **Pas mesuré** : le coût de 200 confettis sur le S26 Ultra (la fête ne dure que 6 s) ; à regarder avec « Lancer le halo ».
- **Un contrôle cassé par la donnée, pas par le code** (10/11/2026) : `test_vignette_ouvre_larticle` échouait aussi sur `main` : la première carte à vignette du fil est devenue un article voilé (« Afficher cet article, qui peut contenir un spoiler »), le voile recouvre la vignette et le clic n'atteint pas le lien. Le contrôle choisit maintenant une carte sans voile, sans baisser aucune exigence ; la vérification « marqué comme lu » se fait par l'identifiant de la carte (markRead relance applyFilters, qui refait la carte). Rejoué contre un lien de vignette qui ne marque plus lu : attrapé.
- **Défaut trouvé par mon propre test** : l'écran de fin ne se fermait pas avec Échap, il n'avait pas le focus ; il le prend à l'affichage.

### Frise des jalons J+1, J+7, J+30 — 10/11/2026

- **Demandé par Antoni** (« jalons J+1, J+7, J+30 », puis maquette B, la frise de progression, choisie sur trois visuels).
- **Fait** : sous la tuile du compteur, `#friseJalons`, rempli par `friseJalons(now, diff)` à chaque tick de `updateCountdown`, seulement après la sortie. Les jalons sont des jours civils à Paris (comme « J+N ») ; la barre se remplit en continu sur 30 jours (millisecondes écoulées). Les repères sont posés à leur place (J+1 à un trentième, J+7 à sept trentièmes, J+30 au bout) et leurs étiquettes sont ancrées dessus, la dernière alignée à droite : à 320 px rien ne sort de l'écran ni ne touche sa voisine. Une ligne dit « Prochain jalon : J+7, dans 5 j » (« demain » la veille), ou « Les 30 premiers jours sont passés ». Case « Frise des jalons après la sortie » dans Réglages › Écran (`settings.friseJalons`, vrai d'office). Cache v100.
- **Défaut trouvé par mon propre test** : décochée puis recochée, la frise ne revenait pas : le rendu était mémorisé (`dataset.etat`) alors que son contenu avait été vidé. La mémoire est maintenant effacée en même temps.
- **Mes dates de test étaient fausses** (J+3 et J+8 écrits pour le 21 et le 26/11, qui sont J+2 et J+7) : le test a échoué avant le code ; corrigé.

### Minuit : 400 confettis, et le texte de fin change enfin de couleur — 10/11/2026

- **Demandé par Antoni** (vu sur son téléphone) : « plus de confettis », et « le texte GTA VI… ne change pas de couleur selon le cycle ». Confettis : 200 → 400.
- **Défaut, à moi** : la couleur était posée sur le calque `.fete-final`, l'animation `cycle-accent` sur les lignes de texte. `color:var(--accent)` du parent est calculé AVANT l'animation : les lignes en héritaient une valeur figée, seule l'ombre (posée sur les lignes) bougeait. Mon test ne lisait que le NOM de l'animation, pas la couleur réelle : il passait. La couleur est posée sur les lignes ; le test lit maintenant la couleur calculée à trois instants du cycle.
- **Non mesuré** : le coût de 400 confettis sur le S26 Ultra.

### Les textes oubliés du cycle — 10/11/2026

- **Demandé par Antoni** : « il y a encore des textes qui ne changent pas de couleur, on en a oublié ». Je n'avais pas la liste : j'ai balayé huit vues (fil, fil défilé, panneau du compteur, aperçu, filtres, réglages, stats, journal) dans les deux thèmes, en figeant le cycle à 0 et à 2 s et en comparant la couleur réelle de chaque texte visible.
- **Trouvés** : les titres de jour (« Aujourd'hui ») et le repère « nouveaux » (dans la liste, qui ne bouge pas : leur accent restait celui de la page), la ligne « 8 affichés · 7 non lus » (hors de tout bloc animé, gris figé), le sous-titre « GTA VI est sorti · J+N » (dégradé figé cyan-violet-rose qui ne tournait pas).
- **Fait** : titres de jour et repère animés quand ils sont à l'écran (même observateur que les cartes) ; `.feed-count` rejoint les blocs animés et leurs jetons ; sous-titre en aplat à l'accent quand le cycle tourne. Cache v101.
- **Le contrôle reste** : `test_aucun_texte_oublie_du_cycle` refuse tout texte coloré ou gris moyen figé (sont exemptés : le blanc de base, le texte sombre sur aplat coloré, les erreurs rouges). Rejoué contre cinq mutations (un bloc retiré de la liste animée, la règle des titres de jour, le sous-titre, l'observateur, les jetons) : attrapées.
- **Limite** : le balayage ne voit que les vues listées et les textes présents avec les données injectées ; une vue que je n'ai pas ouverte peut cacher un oubli : dis-moi lequel.

### Minuit : la pluie de confettis qui s'accumule, refaite — 10/11/2026

- **Demandé par Antoni** : « refaire les confettis, plus, qu'ils tombent en continu plus longtemps, qu'ils remplissent l'écran entier en s'accumulant en bas, et quand l'écran est plein on passe à la suite (écran noir + texte) ». Réponses aux questions : environ 7 secondes ; « chaque confetti reste où il tombe » ; texte « GTA VI EST DISPO ! ».
- **Refait** : les confettis ne sont plus des éléments animés en CSS (un élément ne peut pas se poser sur les autres) mais deux calques canvas : le tas, dessiné une fois par confetti posé, et la chute, effacée à chaque image. Une carte de hauteurs (une colonne tous les 4 px) dit où se pose le suivant ; il naît au-dessus de la colonne la plus basse de six tirées au hasard. La cadence est calculée pour remplir l'écran en environ 7 s. « Plein » : 97 % de la hauteur en moyenne et 85 % partout, au plus tard à 9 s ; alors l'écran noir arrive, la pluie s'arrête et la fête est retirée sous le noir. Cache v102.
- **Mes erreurs en route** : (1) première règle d'empilement : un confetti relevait ses colonnes « au niveau de la plus haute » ; cet étalement s'emballait et l'écran était plein en 0,3 s. Chaque colonne monte maintenant de sa propre hauteur. (2) La maquette de remplissage laissait 28 % de trous à « plein » ; le pas de 12 px par confetti est passé à 6 px (90 % de pixels pleins). (3) Une entrée de ce JOURNAL citait deux constantes retirées : le test du dépôt refuse les constantes citées qui n'existent plus ; j'ai ôté les guillemets de l'ancienne entrée.
- **Mesuré** (navigateur de test, écran 390 px, densité 2) : plein à environ 6,7 à 7,2 s, 2100 à 4250 confettis posés selon la cadence, images à 16,7 ms en moyenne (3 images sur 435 au-dessus de 33 ms). **Non mesuré** : la fluidité sur le S26 Ultra ; si ça saccade, on baisse la densité de l'écran du canvas ou la cadence.
- **Les contrôles lisent les PIXELS du calque** (part de pixels pleins en haut, en bas, au total ; somme de contrôle de la bande du bas pour « ça ne bouge plus »), pas seulement la carte de hauteurs du code.

### Tout le texte dans le cycle, sauf les titres d'articles — 10/11/2026

- **Demandé par Antoni** (capture à l'appui : le champ « Filtre par mot-clé… », sa loupe et le bouton « Filtres » restaient figés) : « vérifie vraiment tout, laisse juste l'intitulé des articles en blanc, fais des captures de tous les écrans ».
- **Pourquoi mon balayage ne les voyait pas** (mon erreur) : il ne lisait que les nœuds de texte (le texte d'un champ vide est un pseudo-élément `::placeholder`, la loupe et les boutons-icônes n'ont pas de texte), et j'avais exempté le blanc d'origine, que tu viens de me demander de faire tourner aussi.
- **Fait** : `--text-base` garde le blanc d'origine ; avec le cycle, `--text` devient l'accent sur les blocs animés ; la couleur HÉRITÉE y est reposée (`color` se transmet calculée depuis le body : un bloc qui ne change que `--text` ne repeint pas les étiquettes, titres de pages et cellules qui n'ont pas leur propre règle, d'où le premier essai à 23 familles figées) ; `::placeholder` prend le gris teinté. Les titres d'articles (`.card-title a`, liste des statistiques, titre de l'aperçu) gardent `--text-base`. Cache v103.
- **Captures** : neuf vues (fil, fil défilé, panneau du compteur, aperçu, filtres, réglages haut et bas, statistiques « fil » et « sources ») × deux thèmes × deux instants du cycle (0 et 2 s), regardées une à une : le champ, la loupe et « Filtres » passent du cyan au rose ; les titres restent blancs.
- **Le contrôle permanent** (`test_aucun_texte_oublie_du_cycle`) refuse maintenant le blanc d'origine figé, les colorés et les gris moyens, lit les champs vides, les boutons-icônes et la loupe, exige au moins 150 éléments vus et 8 champs/icônes (pour qu'un balayage vide ne passe pas), et vérifie que les titres restent blancs.

### Réglages › Couleurs par catégories, et la maquette fidèle — 10/11/2026

- **Demandé par Antoni** : « dans le paramètre des couleurs, sépare le plus possible en catégorie par rapport à ce qu'il contrôle, pour choisir quoi mettre en couleur ou pas, et mets à jour l'aperçu pour le rendre vraiment précis ». Réponses aux questions : catégories par TYPES puis par ZONES ; une case par catégorie plus un détail replié ; une maquette fidèle de l'écran.
- **Fait** : quatre familles (textes et icônes, fonds-boutons-onglets, bordures, badges et statuts) × quatre zones (en-tête et compteur, fil, barres, réglages-statistiques-fenêtres), derrière un « Où ? » replié sous chaque famille. Les 93 usages de l'accent dans la feuille de style passent par un jeton typé (`--c-texte` pour 28 couleurs et une ombre de texte, `--c-fond` pour 42 fonds et les cases-curseur, `--c-bord` pour 22 bordures) ; une famille coupée dans une zone ramène ses jetons à `--accent-stat` (l'accent fixe de la page) ; les statuts retrouvent leurs valeurs d'origine, figées dans des jetons `-base` au niveau de la page. Les familles sont en trois états comme les effets (null automatique les 24 h de la sortie, true, false) ; `coulZones` n'écrit que les couples coupés. La maquette est faite de VRAIS éléments copiés (en-tête et tuiles, recherche, onglets, barre du bas) plus deux cartes et un jour bâtis avec les vraies classes : elle suit donc les zones et les familles sans règle à part. Cache v104.
- **Mes erreurs en route** : (1) j'ai appelé ma fonction `basculeFamille`, qui existait déjà (le dépliage des familles de sources) : la dernière définition écrasait l'autre, et un `sed` global a ensuite renommé les DEUX ; la mienne s'appelle `basculeCouleurFamille`, l'ancienne est rétablie (trois occurrences, comme avant). (2) Les règles des zones en-tête, fil et barres perdaient contre le bloc du cycle : la spécificité d'un `:is()` est celle de son argument le plus spécifique, et le bloc du cycle contient `#statsContenu` et `#logsPanel` ; seule la zone des fenêtres (qui contient des identifiants) se coupait. Trouvé par le test des 16 couples ; corrigé par un identifiant fantôme dans chaque `:is()`. (3) Mes premiers comptes (« 3 sur 9 » la veille) comptaient les familles allumées par défaut ; elles sont maintenant en automatique, comme les effets.
- **Le contrôle** (`test_categories_de_couleur`) : la structure ; les trois états et ce qui est écrit ; pour CHACUN des 16 couples famille × zone, le jeton de la zone tourne avec le cycle quand elle est allumée et reste sur l'accent fixe quand elle est coupée ; une zone coupée ne touche pas les autres ; les vrais éléments (dégradé des tuiles, des cartes, orange des officiels) ; la maquette (éléments, sans identifiants, suit les zones, tient dans l'écran à 320 et 390 px).
- **Deuxième vue de l'aperçu** (Antoni : « un aperçu détaillé mais minimaliste aussi ») : un bouton « Détaillée / Minimaliste » au-dessus de l'aperçu ; la vue minimaliste est un schéma fait de l'ÉTAT des réglages (pas d'éléments copiés) : quatre blocs (les zones) × quatre pastilles (les familles), plus les trois effets de l'écran du téléphone ; pastille pleine = colorée (elle prend l'accent, donc tourne), pointillée et barrée = coupée ; chaque bloc se lit en clair pour un lecteur d'écran. Le choix est gardé (`apercuVue`). Mon premier test attendait une pastille coupée « grise fixe » : fausse hypothèse, le gris est teinté par le cycle comme tous les gris ; il vérifie maintenant le pointillé, l'opacité et le texte barré.
- **CI rouge de la PR « tout le texte dans le cycle »** (mon contrôle, pas le code) : sur la machine de la CI, l'animation des onglets des statistiques en thème clair n'avait pas démarré quand le cycle a été figé, et leur texte paraissait figé. Le contrôle revoit maintenant tout suspect une seconde plus tard ; un vrai oubli reste figé (mutation du champ vide toujours attrapée).

### Agenda : un événement passé disparaît — 11/11/2026

- **Demandé par Antoni** : « quand un événement de l'agenda est passé il doit disparaître : on est le 11 et j'ai toujours l'événement du 10 dans mon agenda, c'est bizarre ».
- **Cause** : un choix de ma part, ancien (« passé d'un jour : grisé, au-delà : disparu ») : le 10/11 restait affiché le 11, grisé, avec « Hier ». `rendezVousAVenir` écarte maintenant tout ce qui est antérieur à aujourd'hui (jour civil à Paris) ; le jour même reste affiché, « Aujourd'hui », jusqu'à minuit. L'état « passe », ses deux règles CSS et le libellé « Hier » de l'agenda sont retirés.
- **Rien n'a bougé dans `docs/agenda.json`** : aucune entrée n'entre ni ne sort ; c'est l'affichage qui filtre. Cache v105.
- **Contrôles** : l'entrée est encore là à 23:59:59 le jour même, a disparu à minuit ; dans le panneau, la ligne d'« hier » n'apparaît plus et le contraste n'a plus d'état « passé » ; rejoués contre l'ancienne règle (`jours < -1`) : attrapés.
- **Le libellé du 19/11 modifié à la main a fait planter la CI** (11/11/2026, commit 85d370b sur `main`) : Antoni a réécrit l'entrée 5 de `docs/agenda.json` (« Map de Leonida en téléchargement gratuit ; Map/Affiche recto-verso vendu : 0,99 € ») ; elle faisait 81 caractères, le contrôle « le vrai fichier est valide » (`test_pipeline.py`) en accepte 80 au plus, pour que la ligne tienne dans le panneau du compteur à 320 px. Rien n'était cassé côté données : seul le seuil. Choix d'Antoni parmi quatre : retirer les deux-points avant le prix (79 caractères) ; le seuil n'a PAS été relevé. C'est la seule modification de `docs/agenda.json` de ce lot, faite sur son instruction.

### L'aperçu des couleurs : écran resserré, sans la vue minimaliste — 11/11/2026

- **Demandé par Antoni** : après trois séries de maquettes, « on oublie la version minimale », puis, sur « l'écran resserré » (version 3) : « avec moins de hauteur, et enlève les détails inutiles ».
- **Fait** : la vue minimaliste, son bouton, `settings.apercuVue` et leur test sont retirés. La maquette n'occupe plus que 74 % de la largeur (l'échelle baisse d'autant), sans la frise des jalons, le sous-titre « GTA VI est sorti », le jour, le repère « nouveaux », les dates ni les boutons des cartes ; marges et commandes resserrées. **Mesuré** : 243 px de haut à 320 px de large et 309 px à 390 px, contre 620 avant. Cache v106.
- **Mon erreur** : en retirant le bloc CSS de la vue minimaliste, j'ai emporté avec lui les règles de la maquette qui le suivaient (barre d'état, marges de l'en-tête, barre du bas dans le flux) ; je les ai réécrites, resserrées.
- **Contrôles** : la maquette ne contient aucun des six détails retirés et fait au plus 330 px de haut aux deux largeurs.

### Réglages › Couleurs : des pastilles à la place des listes à déplier — 11/11/2026

- **Demandé par Antoni** (capture à l'appui : seize cases et quatre « Où ? » dépliés, 660 px) : « il faut modifier ça aussi, propose plusieurs versions » ; quatre dispositions proposées (matrice, pastilles par famille, **pastilles par zone**, onglets de famille) ; choix : « 3 », une zone, quatre familles.
- **Fait** : une ligne « Toute la famille » et une ligne par zone de l'écran, quatre pastilles chacune (Aa textes · ▬ fonds · ▢ bordures · ● badges). Ce sont de VRAIES cases à cocher (mêmes identifiants, même événement « change », nom lisible) cachées sous leur pastille ; « Toute la famille » est cochée si les quatre zones le sont, « à moitié » (`indeterminate`) sinon. **Règles** : allumer UNE pastille d'une famille éteinte n'allume que celle-là (la famille passe à `true`, les trois autres zones sont coupées) ; allumer « Toute la famille » efface aussi les coupures de la famille. Les « Où ? », `.famille` et `.zones` sont retirés. Cache v107.
- **Mesuré** : la grille fait 407 px de haut à 320 comme à 390 px, sans rien à déplier, contre 280 px replié (rien de visible) et 660 px déplié. **Mon écart** : la maquette annonçait 327 px ; les pastilles de 44 px (minimum tactile) et les titres de ligne font 407 px, je l'ai dit à Antoni.

### Réglages › Couleurs : les quatre modes en grille 2 × 2 — 11/11/2026

- **Demandé par Antoni** : « niveau bouton pour le truc de sélection pour activer les modes couleur ».
- **Fait** : les quatre préréglages (Jour J complet, Discret, Aucun, Automatique) passent en grille 2 × 2, boutons de même largeur, une seule ligne de texte (police 12 px), 44 px de haut ; la ligne « Personnaliser · N sur 9 allumés » ne passe plus à la ligne.
- **Mesuré** : à 320 px, quatre boutons de 126 px ; à 390 px, de 161 px ; Personnaliser sur une ligne (16 px de texte dans 44 px) aux deux largeurs.
- **Contrôle** : `test_categories_de_couleur` vérifie les deux largeurs ; refusé face à l'ancienne mise en page en flex-wrap (boutons de 258 px, une colonne) et face à un `white-space:normal` sur « Personnaliser » (texte sur deux lignes). Un `white-space:normal` sur les préréglages seuls passe encore : les libellés tiennent déjà, le `nowrap` n'est qu'un garde-fou.

### Préréglage « Discret » supprimé — 11/11/2026

- **Demandé par Antoni** : « supprime Discret ».
- **Fait** : le bouton, son entrée dans `PREREGLAGES`, sa phrase d'explication et son contrôle sont retirés. Restent trois préréglages : « Jour J complet » sur toute la largeur, « Aucun » et « Automatique » côte à côte dessous (grille 2 colonnes, 258 px puis 126 + 126 px à 320 px ; 328 puis 161 + 161 à 390 px). Les réglages déjà écrits ne changent pas : un téléphone qui avait « Discret » n'a simplement plus de bouton surligné.
- **Contrôles** : le test des préréglages compte trois boutons ; le test « réglage à la main » passe par « Aucun » avant de cocher une case (sinon « Jour J complet » restait surligné). Cache `gta6watch-shell-v108`.

### Dépendances : googlenewsdecoder 0.2.2 puis selectolax 1.0.2 — 11/11/2026

- **Demandé par Antoni** : trois PR de Dependabot ouvertes (#244, #228, #227), « fais ce qu'il faut ».
- **Ordre** : #244 (googlenewsdecoder 0.2.1 → 0.2.2) fusionnée d'abord, CI verte : cette version passe de `selectolax.parser` à `selectolax.lexbor`, la correction que `requirements.txt` attendait depuis la panne du 03/10/2026. Puis selectolax 0.4.13 → 1.0.2 (#228, rouge : elle passait seule, avec l'ancien décodeur) refaite à la main, dans le bon ordre.
- **Mesuré** : avec googlenewsdecoder 0.2.2 et selectolax 1.0.2 installés, l'import du décodeur réussit, `parse_signature` et `article_id` répondent comme avant et `selectolax.lexbor` analyse.
- **Contrôle** : le test du décodeur vérifiait que `selectolax.parser` répond, le module que la 1.0 retire exprès, il aurait refusé la mise à jour. Il vérifie maintenant `selectolax.lexbor`, le moteur réellement utilisé ; refusé quand l'import est cassé dans une copie.
- **Règle gardée** : toujours relever le décodeur AVANT selectolax, jamais l'inverse (écrit dans `requirements.txt`).

### Dépendances : playwright 1.64.1 — 11/11/2026

- **Pourquoi à la main** : la PR Dependabot #227 était rouge sur une base vieille de 9 jours, et `@dependabot rebase` n'a rien changé en dix minutes (même commit, même base). Une ligne dans `requirements-dev.txt`.
- **Mesuré** : playwright 1.64.1 lance le Chromium déjà installé du conteneur et rend une page ; pipeline, sources et audit verts. La suite navigateur complète a tourné avant le commit.

### Robot bloqué : le garde-fou du journal des incidents — 11/11/2026

- **Constat** : les passages du robot de 16:00 et 16:08 UTC (runs 2443 et 2444) sont rouges ; `feed.json` reste à son dernier état publié (15:01 UTC). Journal : `FeedInvalide : le journal des incidents tombe de 33 à 11 entrées — trop pour la seule fenêtre de rétention`. Rien à voir avec les dépendances.
- **Cause** : vingt-deux des trente-trois incidents du journal datent du MÊME jour, le 12/10 (une seule panne). La rétention de 30 jours les a retirés tous ensemble ; le garde-fou, qui attend « un ou deux mois à la fois, jamais la moitié d'un coup », y a vu une perte et a refusé d'écrire. À chaque passage le même résultat : bloqué jusqu'à correction.
- **Correction** : le garde-fou compare à ce qui SURVIT à la rétention (entrées de moins de 30 jours ; sans date de fin lisible, elles comptent comme survivantes), pas au journal brut. Une perte d'incidents récents reste refusée (11 attendus, 3 reçus : refusé).
- **Contrôles** : deux dans l'audit 4.12 ; le premier échoue sur l'ancien code avec le message exact du robot. README à 2260 vérifications.
- **Mon écart** : mes tests des lots précédents n'avaient aucun cas de rafale d'incidents sortant ensemble de la fenêtre.

### soupsieve 4.1 : alerte de sécurité Dependabot n° 2 — 14/11/2026

- **Alerte** (vue par Antoni sur son téléphone) : GHSA-mmhr-3c5m-f64f, gravité haute, déni de service en temps polynomial dans le combinateur « descendant » de soupsieve, versions avant 4.0.0 ; `requirements.txt` épinglait la 3.0.4.
- **Fait** : épinglée à la 4.1 (dernière version, correction depuis la 4.0.0). Le robot n'appelle jamais `select()` (aucune occurrence dans les cinq scripts) : la faille ne l'atteignait pas, mais l'alerte est levée.
- **Mesuré** : avec beautifulsoup4 4.15.0 et soupsieve 4.1, `select('div p')` et `select_one('div > p.a')` rendent les mêmes résultats ; le décodeur Google News s'importe (`HAS_DECODER` vrai) ; pipeline, sources et audit verts. Pas de suite navigateur locale : rien de visuel ne change (la CI la lance).
### Contrôles plus rapides : la suite navigateur en parallèle — 14/11/2026

- **Demandé par Antoni** : « on ne peut pas accélérer les contrôles sérieux, c'est trop long ». Trois choix retenus : pas de suite navigateur locale quand rien de visuel ne change, suite en parallèle, rejouer seulement les contrôles concernés en cours de route.
- **Mesuré** (chronométrage de chaque contrôle) : 501 s au total en séquentiel ; cinq contrôles font 41 % (`test_contraste_partout` 69 s, `test_aucun_texte_oublie_du_cycle` 38 s, `test_effets_du_jour_j` 35 s, `test_categories_de_couleur` 32 s, `test_contraste_du_cycle` 32 s). Une grande part du temps perdu était un doublon : suite complète en local PUIS dans la CI, même pour des lots de documentation.
- **Fait** : `python3 test_navigateur.py --workers N` lance N processus (navigateur et serveur chacun) qui se partagent les 65 unités en les réclamant par un fichier créé en exclusivité (pas de table de durées à tenir à jour), puis fusionne les bilans ; `--seulement NOM...` rejoue quelques contrôles. Sans option, la suite se joue comme avant. La CI utilise `--workers 3`.
- **Mesuré** : à 4 processus, 150 s mais 2 passages rouges sur 11 (délais de 20 s dépassés sous charge, dans `test_actualiser_ne_jette_plus_rien` puis `test_contraste_partout`) ; à 3 processus, 180 s et six passages sur six verts. Gain : environ 2,8 fois plus rapide, 1749/1749 dans les deux cas.
- **Mon écart** : la première version perdait les résultats de tout un processus quand un contrôle plantait (35 contrôles disparus) ; un contrôle qui plante est maintenant noté comme un échec. L'attente de `test_actualiser_ne_jette_plus_rien` passe de 20 à 60 s (borne d'attente, le contrôle qui suit vérifie toujours le résultat).
- **Règle** : `CLAUDE.md` mis à jour (suite en parallèle, ne pas monter à quatre, pas de suite navigateur locale sans changement visuel).

### Interface : mode compact en un toucher, ligne d'état repliée, photo 21:9 — 14/11/2026

- **Demandé par Antoni** : « propose des améliorations d'UI », puis, sur trois planches de maquettes (deux variantes chacune, faites sur la vraie page par styles injectés, rien dans le dépôt avant son oui) : « A1, B1 mais avec chevron pour tout voir, C2 ».
- **Mesuré à 390 px, vrai feed** : en-tête 253 px (30 % de l'écran), première carte à 483 px (57 %), cartes de 380 à 399 px (une seule visible) ; en compact 155 px, deux visibles, et 30 cartes font 5 817 px au lieu de 11 716.
- **Fait** : (A1) icône `#densiteBtn` sur `.comptage-ligne`, zone de toucher 44 px, `aria-pressed` ; (B1) la ligne des soucis est repliée la première fois, on acquitte l'état du jour, le chevron existant de « 72/74 sources » la déplie, un changement de la liste la rouvre toujours ; (C2) `.card-thumb` en 21:9 : cartes de 333 / 351 px (−47 px), photo rognée.
- **Mon erreur** : mes maquettes B1 écrasaient le texte de la ligne (« 2 muett… » coupé, chevron effacé) et B2 réduisait les tuiles à environ 9 px de texte, sous la règle des 12 px ; je l'ai dit à Antoni avant qu'il choisisse, et B2 n'est pas retenue. Un contrôle du pipeline défendait le 16:9 « rien n'est rogné » : mis à jour, daté, parce que le rognage est le choix d'Antoni.
- **Contrôles** : `test_compact_en_un_toucher_entete_replie_photo_basse` (24 contrôles, 320 et 390 px) ; six mutations (photo 16/9, bouton sans action, soucis ouverts au départ, zone de toucher retirée, `aria-pressed` figé, un changement qui ne rouvre plus) échouent toutes. Suite navigateur complète à trois processus : 1773/1773 en 183 s. Cache `gta6watch-shell-v109`.

### Lenteur du chargement et de Stats : titres en cache, un seul formateur de date — 14/11/2026

- **Demandé par Antoni** : « le chargement des articles et des stats rame, on ne peut pas l'optimiser ? ». Réponse après mesure, « mettre les titres en cache » et « un seul formateur de date » choisis sur propositions chiffrées.
- **Mesuré avant** (navigateur de test, vrai fil, 11 318 articles en mémoire) : à l'arrivée de l'historique complet, UN SEUL calcul bloquait l'écran 20 142 ms (92 605 ms avec un processeur 4 fois plus lent) ; ouvrir Stats bloquait 4 787 ms (19 333 ms à 4 fois plus lent). Profil : 91 % du chargement dans la détection de doublons de titres (`titleTokens` 38,6 %, `normalizeTitle` 36,9 %, expressions régulières 11,1 %, comparaison 4,7 %), 77 % du calcul de Stats dans `jourParis` et `heureParis`, qui reconstruisaient un formateur de date à chaque appel.
- **Fait** : les jetons d'un titre sont calculés UNE fois (`cacheJetonsTitre`, vidé au-delà de 40 000 titres) et `isDuplicate` ne tokenise l'article qu'une fois ; un seul `Intl.DateTimeFormat` par fonction, créé à la première demande ; `jourParis` n'est plus définie en double (la seconde écrasait la première sans que rien ne le dise).
- **Mesuré après** (même protocole, même nombre d'articles) : historique complet affiché en 900 ms au lieu de 20 296 ms, pire blocage 776 ms au lieu de 20 142 ms ; Stats 320 ms au lieu de 4 787 ms. À 4 fois plus lent : 4 513 ms au lieu de 93 273 ms, et 982 ms au lieu de 19 333 ms. Je ne sais pas à quelle vitesse le S26 exécute cela par rapport à ce conteneur : les proportions tiennent, pas les secondes.
- **Contrôles** : `test_titres_en_cache_et_dates_paris` : similarité IDENTIQUE à l'ancienne sur 21 025 paires de vrais titres, même verdict de `isDuplicate` sur 160 articles dont 40 quasi-doublons fabriqués, mêmes jours et heures de Paris que l'ancienne écriture sur 430 dates (changements d'heure et Nouvel An compris), et le travail compté (normalisations, formateurs construits) au lieu d'un chrono qui dépendrait de la charge. Cinq mutations échouent toutes (sans cache, formateur reconstruit pour le jour puis pour l'heure, similarité faussée, `jourParis` redéfinie).
- **Mon écart** : ma première mesure ne chargeait aucun article (« 0 article ») et donnait des chiffres vides ; je l'ai vu et refaite. Mon premier contrôle de doublons ne trouvait aucun doublon dans les 120 premiers articles (le fil est déjà dédoublonné) : il ne prouvait rien, j'ai ajouté 40 quasi-doublons.
- **Lien avec la CI** : la CI rouge de la PR d'interface (#278) venait de cette lenteur : `test_contraste_partout` charge le vrai fil et dépassait son attente de 20 s sous trois navigateurs en parallèle. Corrigée à la racine, pas par une attente plus longue. Cache `gta6watch-shell-v110`.

### Alerte Discord quand le robot tombe — 14/11/2026

- **Demandé par Antoni** : « message Discord dans ton salon » si le robot ou la CI tombe, après la panne du 11/11 (rouge de 16:00 à 16:52 UTC, vue par lui sur une app figée : la surveillance externe n'écrit pas dans Discord).
- **Fait** : `alerte_panne.py` et deux étapes dans `update-feeds.yml` : « Le robot a échoué » au premier passage rouge après un vert, « Le robot est reparti » au premier vert après un rouge, rien entre les deux (le passage d'avant est lu dans l'historique du workflow, `actions: read`). Heure de Paris, lien du passage, aucun contenu. Jamais bloquant (`continue-on-error` et sortie toujours à 0). Un historique illisible ne fait jamais envoyer « reparti », et fait envoyer l'alerte de panne par prudence. L'essai : `python alerte_panne.py --essai` dans le workflow « Tester les notifications Discord », message marqué TEST.
- **Limite assumée** : un échec avant le checkout ou l'installation de Python (réseau de GitHub) ne peut pas la déclencher ; healthchecks.io prévient alors.
- **Contrôles** : 23 contrôles sans réseau (décision, heure d'hiver et d'été, un seul lien, aucune fuite du webhook sur l'ensemble des messages, envoi qui plante, API en erreur, texte du workflow). Six mutations échouent toutes (plus de limitation, « reparti » sans preuve, passage courant pris pour le précédent, heure UTC, alerte bloquante, webhook dans le message).
- **Mon écart** : mon contrôle de fuite du webhook regardait une liste déjà vidée : il passait à vide, et la mutation « webhook dans le message » lui a échappé. Corrigé (il lit désormais tous les messages envoyés), mutation attrapée.
- **Mesuré au passage (même demande, piste C)** : fil d'une journée à 300 puis 1 000 articles, affichage de 20 cartes en 31 puis 21 ms (jusqu'à 100 ms avec un processeur 4 fois plus lent), trois pages de plus 82 à 728 ms, aucune tâche longue. Rien à corriger pour le fil du 19/11 de ce côté.

### Répétition de minuit sur le téléphone — 14/11/2026

- **Demandé par Antoni** : « une répétition de minuit sur ton téléphone » (réponse à mes questions). Constat : « Lancer le halo » joue le spectacle, mais pas le vrai déclenchement à 00:00:00 ni l'état d'après la sortie (palette rose, J+N, frise) : l'app ne sait pas simuler une date.
- **Fait** : `docs/repetition.html`, une page à part, non liée depuis l'app, qui réécrit la vraie `index.html` dans la page avec un script posé tout en haut : `Date` remplacée par un proxy décalé (`new Date()` et `Date.now()` rendent l'heure simulée ; les dates données, `Date.UTC` et `Date.parse` restent exacts), `localStorage` remplacé par une copie en mémoire (l'app lit les réglages réels, rien de ce qu'elle écrit ne persiste), bandeau violet « RÉPÉTITION · heure de Paris simulée » avec « Quitter ». Six scènes sur l'accueil ; l'adresse `?cible=` accepte n'importe quelle heure UTC. `index.html` n'est pas modifié : aucun risque pour la vraie sortie.
- **Mesuré** : « minuit dans 6 s » dans le navigateur de test : le compteur tombe à zéro, `.fete` apparaît tout seul, aucune erreur ; le vrai stockage est identique avant et après (clés et valeurs), même quand la page écrit.
- **Contrôles** : `test_repetition_de_minuit` (15 contrôles : accueil à 320 et 390 px, heure illisible, horloge avancée, dates données intactes, copie en lecture, fête au zéro, isolation du stockage, la veille et le lendemain, l'app ne renvoie pas vers la page). Six mutations échouent toutes (stockage réel, horloge non avancée, bandeau absent, lien depuis l'app, scènes sans heure, `Date.UTC` cassé). La mutation « bandeau absent » plantait d'abord le test sur un délai au lieu d'échouer sur un contrôle : rendue lisible.
- **Pas fait** : la page ne simule pas le réseau ni le robot (les articles viennent du vrai fil), et elle ne rejoue pas le passage « J+0 de la veille » du robot : ce sont ses propres tâches planifiées.

### Le logo de l'en-tête remonte en haut — 14/11/2026

- **Demandé par Antoni** : « quand j'appuie sur le logo gta6_watch dans l'en-tête, ça remonte en haut de la page ».
- **Fait** : le titre devient `<h1 class="brand"><button class="brand-btn">` : un vrai bouton, nommé (« GTA6_WATCH, remonter en haut de la page »), focalisable au clavier, avec l'apparence exacte du titre (police 20 px, graisse 800, ni cadre ni fond) et les 44 px de haut par défaut ; l'en-tête reste à 44 px. `remonteEnHaut()` : `scrollTo` doux, instantané avec `prefers-reduced-motion`. UN écouteur sur le document, et pas d'`onclick` dans la balise : `construitMaquette` copie l'en-tête dans l'aperçu des couleurs, et un `onclick` copié y aurait fait défiler la page.
- **Contrôles** : `test_le_logo_remonte_en_haut` (16 contrôles, 320 et 390 px, avec et sans animations) : bouton dans le titre, nom, 44 px, apparence, un toucher depuis 1 800 px ramène à 0, Entrée au clavier, la copie de l'aperçu ne défile pas, aucune erreur. Six mutations échouent toutes (plus d'écouteur, remontée à 100 px, la copie réagit, bouton trop bas, apparence de bouton ordinaire, bouton hors du titre). Cache v111.

### Le bouton « remonter en haut » passe sur la ligne réduite — 14/11/2026

- **Demandé par Antoni**, le jour de la fusion de la #281 : « le logo qui renvoie en haut, c'est celui de l'en-tête réduit qu'il faut utiliser, car l'autre n'est pas visible ».
- **Mon erreur** : j'avais posé le bouton sur le titre du GRAND en-tête (`h1.brand`), qui quitte l'écran dès qu'on a défilé : quand on veut remonter, il n'y avait rien à toucher. Mes six mutations et mon contrôle ne le voyaient pas, parce que le contrôle appelait `.click()` en JavaScript sur un bouton hors de l'écran ; le seul contrôle qui dit ce que l'utilisateur voit est le toucher réel, sur ce qui est visible.
- **Corrigé** : le titre de la ligne réduite (`#barreHaut`, visible quand l'en-tête a quitté le haut) devient `button.bh-titre` avec l'apparence exacte de l'ancien titre (16 px, graisse 800, ni cadre ni fond), 44 px de haut dans une ligne qui reste à 52 px ; le grand en-tête retrouve son titre simple ; le bouton est caché du clavier tant que la ligne est cachée (`visibility:hidden`). Même fonction `remonteEnHaut()` (doux, instantané si les animations sont réduites), même écouteur unique. Cache v112.
- **Contrôles** : `test_le_logo_remonte_en_haut` refait (18 contrôles, 320 et 390 px, avec et sans animations) : on défile à 1 800 px, on attend que la ligne réduite soit visible, TOUCHER RÉEL (`page.click`, qui exige un élément visible et touchable), retour à 0 ; Entrée au clavier ; apparence ; le grand titre n'est pas un bouton ; une copie de la barre n'a pas d'effet (position mesurée après l'insertion de la copie, qui décale la page de 52 px : une première mesure l'avait confondu avec un défilement). Six mutations échouent toutes (plus d'écouteur, remontée à 100 px, la copie réagit, titre simple texte, apparence de bouton ordinaire, le grand titre redevient un bouton).

### Essai des confettis — 14/11/2026

- **Demandé par Antoni** : « améliore les confettis, je veux que ça soit plus réaliste », puis, devant la planche avant/après : « envoie un truc que je puisse tester pour toutes tes versions ».
- **Livré** : `docs/essai-confettis.html`, page autonome (non liée depuis l'app, `noindex`, ni lecture ni écriture du stockage) avec cinq versions : l'actuelle, l'actuelle + canons, réaliste, réaliste dense, spectaculaire (serpentins, retournement des pastilles, ombre à l'atterrissage, physique de l'air). La cadence de chaque version est calée pour que l'écran se remplisse avant la limite de 9 s ; mesuré à trois passages : de 6,3 à 7,6 s, 60 images/s partout, aucune version n'atteint la limite. Remarque honnête : la version 5 a un creux visible vers 3 s.
- **Mon erreur** : ma première version « après » finissait à 8,9 s sur un écran noir au départ, avec un tas moins dense ; dite à Antoni, corrigée par la cadence.
- **Contrôle** : `test_essai_des_confettis` (28 contrôles, 320 et 390 px). Sept mutations jouées : la limite de 12 s et un REMPLIT à 30 s ont échappé (le moteur plafonne à 9 s : l'essai finissait « plein » de force, à 9,0 s) ; le test exige maintenant `plein < 9` et `limite` faux, et la cadence à 0,25 le fait échouer. Écriture dans le stockage, lien depuis l'app et boutons à 24 px échouent aussi.
- **Hors ligne** (mesuré, pas codé) : voir `RESTE-A-FAIRE.md`.

### Confettis : la version 6, canons renforcés et tas en rangées — 14/11/2026

- **Demandé par Antoni** (il a retenu la version 2) : plus de canons, pas de gros paquets à la fin, un remplissage en rangées consécutives, 5 s, des canons qui continuent quand « GTA VI EST DISPO ! » s'affiche, et plus de texte « Touche pour revenir » ; à tester avant tout passage dans l'app.
- **Livré** : version 6 dans `docs/essai-confettis.html` (les cinq autres restent pour comparer). Salves de 450 confettis toutes les 0,8 s sur 4 salves (1 800 au total) contre 120 toutes les 1,3 s ; les canons continuent de tirer sur l'écran final, au-dessus du texte ; la consigne « Touche » est retirée (« Quitter » reste). `lanceConfettis` de l'app n'est pas modifiée.
- **Mesuré** : l'écart de hauteur entre la colonne la plus haute et la plus basse du tas (max après 1 s) est de 0,84 pour la version 2 et de 0,04 à 0,06 pour la 6 ; 60 images/s ; écran plein en 4,4 s à 4,5 s (cadence 1,0), 3,9 s à 320 px et 4,5 s à 390 px au dernier réglage (0,85).
- **Mes erreurs en chemin** : trois règles d'atterrissage essayées avant la bonne. (1) Glisser vers la colonne basse la plus proche : écart 0,43. (2) Glisser vers les colonnes sous la moyenne : 0,55, pire. (3) Tirage de la plus basse de 6 colonnes : 0,51, aucune amélioration. Le profil des hauteurs a donné la cause : une dent de scie 43 % / 85 % une colonne sur deux, parce qu'un confetti large de 3 colonnes relève aussi ses voisines. La règle retenue compare des fenêtres de 3 colonnes et pose le confetti à plat sur la plus haute des trois.
- **Contrôles** : `test_essai_des_confettis` passe à 50 contrôles (régularité du tas, canons vivants sur l'écran final, pas de consigne « touche »). Mutations : voir ci-dessous.
- **Mutations jouées sur la version 6** : tas posé colonne par colonne (écart 0,38 et 0,32, le contrôle échoue), animation gelée à l'écran final (les canons ne continuent plus, échec), consigne « Touche » remise (échec sur chaque version). Chacune est détectée.

### Confettis : l'écran final lisible — 14/11/2026

- **Demandé par Antoni**, après avoir essayé la version 6 : « avec le texte "GTA 6 est dispo", il faut réduire les canons et ne pas cacher le texte », puis « grossis le texte ».
- **Mon erreur** : à la version 6, j'avais mis les confettis AU-DESSUS du texte final, ce qui le cachait.
- **Corrigé** (page d'essai seulement, l'app n'est pas touchée) : sur l'écran final, les canons tirent un cinquième des confettis, un tir sur 1,5 ; le canvas des confettis est déplacé dans `#noir`, sous le texte (`.t` en `position:relative; z-index:2`) ; le texte passe sur trois lignes (GTA VI / EST / DISPO !) et grossit : 58 px à 320 px de large et 70 px à 390 px (`clamp(44px, 18vw, 96px)`), contre 46 px à 390 px avant, sans déborder.
- **Contrôles** : `test_essai_des_confettis` passe à 62 contrôles (texte d'au moins 15 % de la largeur et dans l'écran, confettis derrière le texte, canons vivants). Mutations : texte rétréci, texte remis devant, canons gelés.

### Confettis : la version 6 entre dans l'app — 14/11/2026

- **Demandé par Antoni** (« Ok ajoute », après avoir essayé la page d'essai ; « Go jusqu'à fusion ») : la version 6 dans l'app, avec ses retouches : canons, tas en rangées, canons réduits sous le texte final, texte plus gros, plus de « Touche l'écran pour continuer ».
- **Fait dans `docs/index.html`** : 4 salves de 450 confettis toutes les 0,8 s depuis les deux côtés ; un confetti se pose à plat sur la fenêtre de 3 colonnes la plus basse parmi 7 ; cadence × 0,85 (`FETE_CADENCE`). L'écran de fin garde la boucle : le calque des confettis qui tombent change de parent (dans `.fete-final`, z-index 1 sous le texte à 2), les canons tirent un cinquième des confettis, un tir sur 1,5, et fermer l'écran de fin arrête la boucle. Texte sur trois lignes : « GTA VI » (inchangé, `min(24vw, 120px)`), « EST » et « DISPO ! » à `min(18vw, 96px)`. `docs/sw.js` : le nom du cache passe de v112 à v113.
- **Mon écart avec la page d'essai** : le texte validé dans la page d'essai était à 18 vw sur les trois lignes ; dans l'app, « GTA VI » garde sa taille d'avant (24 vw, plus grande), seuls « EST » et « DISPO ! » sont à 18 vw.
- **Mon erreur en route** : `afficheEcranFinal` appelait `fermeEcranFinal`, devenue celle qui arrête les canons : ils s'arrêtaient dès l'écran de fin. Un contrôle l'a révélé (la fête « s'arrête » alors qu'elle devait continuer) ; corrigé en séparant `retireEcranFinal` (retire seulement l'écran) de `fermeEcranFinal` (retire et arrête).
- **Contrôles** : `test_grand_moment_de_minuit` recalé (l'écran est plein vers 4,5 s au lieu de 7 s : points de contrôle à 2 s, 2,8 s et 3,5 s, fenêtre de 3,5 à 6,5 s) et 43 contrôles : canons dès 0,6 s (539 confettis en l'air, seuil 300), tas en rangées (écart de 0,03), canons vivants sur l'écran de fin, calque sous le texte, plus de consigne, fermer arrête les canons. Suite navigateur complète 1879/1879 avant l'ajout des deux derniers contrôles.
- **Mutations jouées, toutes détectées** : fermer ne coupe plus les canons ; l'écran de fin coupe les canons ; calque au-dessus du texte (ma première version de cette mutation visait le CSS, qui est surchargé par le z-index posé en ligne : elle avait échappé, je l'ai refaite sur le code réel) ; consigne remise ; tas posé colonne par colonne (écart 0,10 à 0,13) ; canons à zéro (91 confettis à 0,6 s).

### Un lien vers la répétition dans les Réglages — 14/11/2026

- **Demandé par Antoni** : « un lien vers répétition.html directement dans l'app, dans les paramètres, pour que je teste quand je veux », puis « et halo de minuit devient inutile alors » (il a choisi de REMPLACER le bouton, après que je lui ai rappelé ce qu'il perdait : l'essai instantané, sans les 30 secondes). Même onglet, sous l'ancien emplacement.
- **Fait** : dans les Réglages, la ligne « Halo de minuit » et son bouton « Lancer le halo » deviennent « Répétition du jour J » avec un vrai lien « Ouvrir » (`repetitionLien`, `href="repetition.html"`, pas de `target`), 44 px de haut (classe `lien-bouton`, mêmes jetons qu'un bouton). `lanceHalo`, `lanceFete` et le déclenchement à minuit ne bougent pas. Le nom du cache du service worker passe de v113 à v114.
- **Contrôles** : l'ancien test qui interdisait tout lien vers la répétition exige maintenant UN SEUL renvoi (le lien des Réglages) ; nouveau contrôle à 320 et 390 px (href, même onglet, 44 px de haut au moins, dans l'écran, libellé, et un vrai clic qui ouvre la page de répétition dans le même onglet) ; les deux tests qui citaient l'ancien bouton sont adaptés (le test des effets appelle `lanceHalo()` directement, celui des Réglages mesure le nouveau lien).
- **Mutations jouées, toutes détectées** : lien vers une autre page, ouverture dans un nouvel onglet, lien rétréci à 24 px, deuxième lien vers la répétition ailleurs dans l'app.

### La vibration suit les canons — 14/11/2026

- **Demandé par Antoni** : « ça pourrait pas vibrer à chaque coup de canon ? ». Il a choisi : un battement par CÔTÉ de la salve, et une pulsation légère à chaque tir de l'écran de fin.
- **Fait dans `docs/index.html`** : à chaque salve de canons (4 au début, à 0,1 s, 0,9 s, 1,7 s et 2,5 s), `vibreTir` joue `FETE_VIBRATION_SALVE` = deux battements de 60 ms séparés de 90 ms ; sur l'écran de fin, chaque salve réduite (toutes les 1,2 s) joue `FETE_VIBRATION_FINAL` = 40 ms, 90 ms, 40 ms ; fermer l'écran de fin appelle `vibrate(0)` avec l'arrêt des canons. L'ancien motif unique du début (180, 80, 180, 80, 420) disparaît. Le nom du cache du service worker passe à v115.
- **Ce que je n'ai PAS pu mesurer** : la sensation. Les durées sont des valeurs de départ ; je n'ai pas de téléphone ici, mon contrôle simule `navigator.vibrate` et vérifie QUAND et COMBIEN. Les deux « côtés » vibrent en un seul appel (une pause de 90 ms entre deux battements), car à l'écran les deux canons tirent en même temps : le « gauche puis droite » est une mise en scène, dite à Antoni avant qu'il valide.
- **Contrôles** : `test_grand_moment_de_minuit` passe à 48 contrôles : pas de motif unique au lancement, une seule vibration par salve et à l'instant de la salve (1 à 0,6 s, 3 à 2 s, 4 à 2,8 s, pas de cinquième avant l'écran de fin), motif léger sur l'écran de fin, `vibrate(0)` à la fermeture. Mutations jouées (voir ci-dessous).
- **Mutations jouées, toutes détectées** : vibration retirée des salves, vibration décalée d'une seconde, ancien motif unique remis, pas de `vibrate(0)` à la fermeture, pas de vibration sur l'écran de fin.

### Agenda : la sortie de GTA VI le 19/11 — 14/11/2026

- **Demandé par Antoni** : « faut mettre dans l'agenda que le jeu sort le 19 », avec le statut « annoncé par Rockstar », puis « avec "sur XSX et PS5" » ; il a validé l'entrée avant que je la code (règle de l'agenda : aucune entrée sans sa validation).
- **Source** : la règle exige un lien sur un domaine officiel pour « annoncé ». Je n'ai pas pu lire la page du magasin Rockstar de sa capture (elle ne montrait que le domaine). Le lien retenu, [l'article de la newswire Rockstar](https://www.rockstargames.com/newswire/article/ak3ak31a49a221/grand-theft-auto-vi-is-now-set-to-launch-november-19-2026), vient des résultats d'une recherche, pas d'une adresse devinée ; ce que j'ai pu lire dessus est son titre, qui porte la date du 19/11/2026.
- **L'heure** : Antoni avait d'abord dit « 00:00 (Paris) sur Xbox Series X ». Sa capture ne montre pas l'heure et les sources lues se contredisent sur le déblocage (par région ou non) : à ma question, il a choisi de RETIRER l'heure et de garder la date et les deux consoles.
- **Fait** : `docs/agenda.json` : entrée « Sortie de GTA VI sur XSX et PS5 », statut `annonce`, `verifie_le` 14/11/2026, au-dessus de la carte de Leonida ; `genere_le` au 14/11. L'affichage de deux lignes le même jour est resté tel quel (chaque ligne garde son « 19 NOV », choix d'Antoni, mesuré lisible à 320 et 390 px, rien ne déborde).
- **Contrôles** : `test_agenda_sortie_du_19` (8 contrôles, 320 et 390 px, vrai fichier, horloge au 14/11 à 22 h 30 Paris) ; le pipeline valide déjà le fichier (un « annoncé » sans domaine officiel est refusé). Mutations jouées, toutes détectées : plateforme retirée, heure remise, date décalée au 20/11, statut passé à « presse », lien non officiel (refusé par le pipeline : « annonce sans source sur un domaine officiel »). Pas de nom de cache à changer : l'agenda n'est pas dans le cache du service worker.

### Mode sans spoiler : la recherche par début de mot — 16/11/2026

- **Demandé par Antoni** : « Tu penses quoi de ma liste » (187 mots anti-spoilers), puis, après mes mesures, « début de mot » et « jusqu'à la PR verte » (c'est lui qui fusionne).
- **Mesuré avant de coder** (sur les 7 619 articles de `feed.json`, titre + description, la règle réelle de l'app) : la liste d'origine (22 mots) voile 64 articles (0,8 %) ; la sienne brute, 1 048 (13,8 %) ; nettoyée de 9 mots (178 mots), 691 (9,1 %). Neuf mots voilaient à tort parce que l'app cherchait chaque mot n'importe où dans le texte : `rat` (337 articles, aucun avec le mot « rat » : « Génération », « Rockstar »), `tue` et `tué` (« statue », « continue »), `indic` (« indicates »), `spoil` (redondant), `script`, `kill`, `kills`, `tuer`. Même la liste d'origine avait le défaut : « ending » voilait « trending » et « spending », « dies » voilait « studies ».
- **Trois recherches comparées** sur la liste nettoyée : morceau de mot 691 articles ; **début de mot 666** (25 faux positifs de moins : « trending », « impending ») ; mot entier strict 533 (133 vrais spoilers de moins : « leaker », « leaked », « leaking » ne seraient plus voilés par « leak »). D'où le début de mot, pas le mot entier : le choix d'Antoni, sur ma recommandation.
- **Fait dans `docs/index.html`** : `contientSpoiler` passe par `regexSpoiler`, UNE expression régulière pour toute la liste, recompilée seulement quand la liste change, sans lookbehind (qui casse des navigateurs anciens : le caractère d'avant est consommé dans l'expression) ; caractères spéciaux échappés ; lignes vides ignorées ; accents aplatis des deux côtés comme avant ; la description d'aide des Réglages le dit. Le nom du cache du service worker passe de v115 à v116.
- **Contrôles** : `test_spoiler_debut_de_mot` (24 contrôles : vingt cas de recherche, le cache qui suit la liste, la description, le mode éteint, la vitesse : 76 ms pour 178 mots sur 7 619 articles, limite 500 ms, soit une marge de six pour la CI). Mutations jouées, toutes détectées : plus de frontière (retour au morceau de mot), mot entier strict, caractères spéciaux non échappés, cache figé, accents non aplatis, lignes vides gardées.
- **Livré à Antoni** : la liste nettoyée, en fichier texte (178 mots) à coller dans Réglages « Mots-clés de spoiler » ; le réglage reste sur son téléphone, la liste par défaut du code (22 mots) ne change pas.

### Service worker : l'erreur 5xx et la coque polluée — 16/11/2026

- **Demandé par Antoni** : « le service worker (erreur 5xx) », choisi parmi les lots avant la sortie ; « jusqu'à la PR verte », c'est lui qui fusionne.
- **Mesuré d'abord** (vrai service worker installé, serveur local, Chromium) : (1) hors ligne l'app s'ouvre avec ses 30 articles mémorisés (183 Ko dans `localStorage`) : le point que ma première mesure du 14/11 avait raté (« 0 article », un montage faux) ; (2) une réponse 503 sur la page de l'app la REMPLAÇAIT par « 503 Service Unavailable », zéro carte : `sw.js` ne retombait sur sa copie que sur un échec réseau ; (3) **un défaut que je n'avais pas vu** : `sw.js` traitait TOUTE navigation de sa portée comme la coque et rangeait la réponse comme `./index.html`. Ouvrir `repetition.html` faisait passer le titre de la copie de « GTA6 Watch » à « Répétition du jour J » ; hors ligne, ouvrir l'app affichait la répétition, sans fil. Ça vaut aussi pour `essai-confettis.html`. Le lien « Répétition du jour J » des Réglages, ajouté plus tôt le même jour, rendait le cas courant.
- **Corrigé dans `docs/sw.js`** : seules la racine de la portée et `index.html` sont interceptées (`estLaCoque`, sur la portée lue dans `self.registration.scope`) ; sur cette navigation, une réponse 5xx retombe sur la copie (`copie || response` : sans copie, l'erreur passe telle quelle), comme un échec réseau ; les 4xx ne retombent pas (ce n'est pas une panne). Le nom du cache passe à v117, ce qui purge aussi, sur le téléphone d'Antoni, une copie déjà polluée.
- **Contrôles** : `test_le_service_worker_coque` (15 cas sur le vrai `sw.js` avec `self`, `caches` et `fetch` factices : 200, 503, 500, 504 avec et sans copie, 404, échec réseau, `repetition.html`, `essai-confettis.html`, requête qui n'est pas une navigation, autre origine) et `test_le_service_worker_en_vrai` (vrai service worker : hors ligne, 503 via le réseau du contexte, répétition ouverte puis coque relue). Mutations : voir ci-dessous.
- **Non couvert** : un réseau très lent (le service worker attend toujours la réponse avant de retomber sur sa copie).
- **Mutations jouées, toutes détectées** : plus de repli sur 5xx ; le service worker intercepte de nouveau toute navigation (la répétition écrase la coque) ; repli sans `copie || response` (sans copie, plus de réponse d'erreur) ; repli aussi sur les 4xx ; la racine de la portée n'est plus reconnue ; l'origine n'est plus vérifiée ; la copie n'est plus rangée.

### La liste de contrôle du jour J — 16/11/2026

- **Demandé par Antoni** : « une liste de contrôle de la veille » (parmi les lots avant la sortie), puis, après le visuel : un lien dans les Réglages, les cases mémorisées sur le téléphone, deux ajouts (la sauvegarde de l'app, le jeton mobile), la case du robot manuelle, une confirmation avant « Tout décocher », « jusqu'à la fusion ».
- **D'où vient le contenu** : la relecture du chemin de minuit du même jour (répétition rejouée en temps réel à 320 et 390 px) : ce qui reste fragile sans que le code puisse le garantir : l'app visible à minuit (rien ne se joue à l'ouverture après minuit), le premier appui exigé par Android pour la vibration, les animations réduites qui coupent tout le grand moment, l'écran allumé. S'y ajoutent les jalons Discord lus dans `feed_store.py` (H-1 à 23 h, « sorti » vers 00:02 : au dernier passage mesuré, l'étape Discord a tourné 1 min 20 s après le déclenchement de l'heure).
- **Fait** : `docs/liste-jour-j.html` (17 cases, `noindex`, une clé de `localStorage`, aucune requête réseau, confirmation en deux appuis avec annulation à 3 s, stockage refusé toléré) ; `docs/index.html` : la ligne « Liste de contrôle du jour J » sous « Répétition du jour J » (vrai lien, même onglet, 44 px) ; nom du cache du service worker v117 → v118. Le service worker n'intercepte pas la page (seule la page de l'app l'est depuis la correction du même jour).
- **Mesuré au passage** (non codé) : pendant la fête seule, 0 image à plus de 50 ms à vitesse normale (60 images/s) ; avec le processeur ralenti 4 fois, une image de 83 à 117 ms au lancement et 5 à 10 images de 50 à 83 ms vers 2 s à 3 s. Ma mesure de la veille comptait des images AVANT la fête (« 3 images lentes ») : corrigée.
- **Contrôles** : `test_liste_du_jour_j` (23 contrôles : le lien à 320 et 390 px, même onglet, 44 px ; 17 cases de 44 px ou plus ; mémoire après rechargement ; la page n'écrit que sa propre clé ; la confirmation, son annulation à 3 s et l'effacement en deux appuis ; stockage refusé). Mutations : voir ci-dessous.
- **Mutations jouées, toutes détectées** : la mémoire retirée ; la demande de confirmation sans annulation à 3 s ; « Tout décocher » sans confirmation ; cases rétrécies à 24 px ; `noindex` retiré ; lien des Réglages en nouvel onglet ; un stockage refusé qui lève une erreur ; une dix-huitième case. Deux m'ont d'abord échappé et je les ai refaites : ma première mutation des cases (hauteur minimale 20 px) ne les rétrécissait pas, leur texte les tient déjà au-dessus de 44 px (je l'ai refaite avec une hauteur imposée de 24 px) ; et la mutation de la mémoire faisait PLANTER le contrôle par un `TypeError` (rien de mémorisé) au lieu de le faire échouer : le contrôle est rendu robuste.

### Bilan de santé avant la sortie — 16/11/2026

Lecture seule, à J-3, rien de modifié dans le code ni les dépendances.

- **Robot** : 30 passages sur 30 verts du 15/11 07:00 au 16/11 09:00 (Paris), pour la plupart déclenchés par cron-job.org, quelques-uns par le cron de secours. Le décodage Google News tient avec les dépendances remontées le 11/11 (des liens décodés à chaque passage ; cache de 7 865 liens). Jalon J-3 envoyé, signal de vie envoyé.
- **Sources sans entrée** au passage de 09:00 : JeuxActu (HTTP 503, connu depuis le 21/10), Reddit fuites et rumeurs (HTTP 429, repasse seul). Take-Two Investor Relations : aucun article depuis 144 jours. Aucune source ajoutée ni retirée.
- **`source_link`** (lot du 10/11) : l'allègement tient. `feed.json` : 5 030 615 octets bruts, 1 191 493 compressés (gzip -9) pour 7 707 articles, soit 155 octets par article contre 181 le 10/11 (1 044 Ko pour 5 754 articles) : −15 %, dans l'ordre de grandeur des −16,1 % mesurés alors sur un fil fixe. `feed-recent.json`, que l'application charge d'abord : 109 104 octets compressés.
- **Croissance** : +34 % d'articles en six jours (5 754 → 7 707). Rien à faire avant la sortie : l'application ne dépend pas de la taille de `feed.json` pour son premier affichage.

### CI, trois niveaux (règle seule) — 16/11/2026

Bloc commun : règle « CI, trois niveaux » (rapide à chaque PR, lourd seulement si autre chose que des `.md` change, appareil réel). La CI de ce dépôt ne change pas avant la sortie : le saut de la suite navigateur sur une PR de documentation est
noté dans `RESTE-A-FAIRE.md`, pour après le 20/11, avec le passage à 48 px.

### Zones tactiles à 48 px et CI à trois niveaux, avant la sortie — 16/11/2026

Antoni a choisi de les faire tout de suite plutôt qu'après le 20/11, risque dit : un changement visible à trois jours de la
sortie.

- **48 px** : le seuil des contrôles tactiles (`test_navigateur.py`) passe de 44 à 48, et les douze contrôles qui écrivaient « 44 » en dur s'y branchent. Vus
  échouer d'abord sur le CSS d'avant (boutons du panneau, ligne de source, filtres à 44 px). Puis : `min-height` de 44 à 48
  partout (20 règles), curseurs et pages annexes (liste du jour J, essai des confettis) aussi. Trois zones étendues au lieu
  d'agrandir la boîte, pour ne rien déplacer : `.icon-btn` (34 px visibles, débord de 7 px), `.icon-btn-grand` (44
  visibles, débord de 2 px : agrandi, le bouton ↻ passait sous le titre à 360 px), `.relance` (40 visibles, 4 px). Le `?`
  d'aide gagne ses 4 px vers le haut seulement (le champ commence 8 px sous lui). Mode compact : interligne des titres de
  22 à 24 px, pour que deux lignes fassent les 48 px. Grille des catégories : borne de 420 à 430 px (427 mesurés, +4 px
  par rang ; loin des 660 de la version dépliée). Cache du service worker v119.
- **CI** : la suite navigateur passe dans un job `navigateur`, sauté sur une PR qui ne touche que des `.md` ; pipeline,
  sources et audit restent dans `controles`. Le contrôle du délai (`test_pipeline.py`) vise désormais le job qui installe
  le navigateur ; vu échouer sur l'ancien `checks.yml`.
- **CSP écartée** : 122 gestionnaires d'événements dans le HTML (voir `RESTE-A-FAIRE.md`, 4 bis).
- Un contrôle a échoué une fois puis réussi au passage suivant, sans changement : « le panneau du compteur, ouvert longtemps
  après l'en-tête, est en phase avec lui » (écart de 6,8 s). Instable ; cause non cherchée dans ce lot.
- Qualité : `test_pipeline.py` 2286/2286, sources synchronisées, audit vert, `test_navigateur.py` 1966/1966.

### Essais sur le téléphone après le passage à 48 px — 16/11/2026

Antoni a regardé l'app sur le S26 après la mise en ligne de la #299 : en-tête, filtres, Réglages, pastilles des
catégories et mode compact à 48 px, puis la répétition de minuit. Rien à corriger. Première PR de documentation seule
depuis la CI à trois niveaux : la suite navigateur doit y être « sautée ».

### Liste du jour J : une case pour les actualités Rockstar — 17/11/2026

Google News limite le robot depuis le 16/11 à 21h (Paris) : de 3 à 13 flux « cassés » et de 2 à 11 « muets » par passage, sans changement de notre volume ; cause non prouvée. Antoni a choisi d'attendre et de ne rien toucher au robot. Seule contrepartie : une 18e case dans `docs/liste-jour-j.html`, « Vers 00:05 : les actualités de Rockstar ouvertes à la main », pour couvrir l'officiel même si le robot est limité. Aucune source ajoutée, pas de lien cliquable. Le contrôle `test_liste_du_jour_j` passe de 17 à 18 cases ; vu échouer sur la page d'avant.

### Nouveau logo VI et cycle bleu / rose / blanc — 17/11/2026

Antoni a fourni trois images du logo (VI bleu, rose, blanc, fond transparent, 1420×1582 px, VI de 1048×780 px une fois recadré) et validé sur maquettes (planches envoyées, rien dans le dépôt) : logo dans l'en-tête, sur l'écran de chargement (avec GTA6_WATCH dessous) et sous « GTA VI EST DISPO ! », cycle du jour J en bleu, rose, blanc (bleu foncé, rose foncé, gris foncé en clair) pour tout l'écran.

- **Un masque, pas trois images** : `docs/logo-vi.png` (360 px, 25 071 octets, alpha conservé) est embarqué une fois dans la feuille de style (`--logo-vi`) ; la couleur vient du CSS. Hors jour J : rose fixe. Le jour J : `--accent`, la variable que le cycle anime, donc la même couleur que le texte au même instant, mesurée à 0, 1 et 2 s du cycle (sombre et clair). L'ancienne rotation de teinte (`hue-rotate`) de l'écran de chargement disparaît.
- **Le bleu du cycle n'est pas celui du logo** : `#2f7dff` donnait 4,495:1 sur `--bg-elevated`, juste sous 4,5. Le cycle utilise `#3380ff` (4,637:1).
- **Palette « après sortie »** : l'accent reste rose `#ff5cae` (c'est la couleur des messages Discord du robot, vérifiée par un test ; la changer aurait touché le robot à deux jours de la sortie, écartée). Les chiffres du compteur, eux, passent du cyan `#19e6ff` au bleu du logo `#4a8dff` : ils restaient cyan dans la miniature des Réglages (Couleurs) et partout où le cycle est coupé, ce qu'Antoni a remarqué (« les couleurs ne sont pas à jour »). En clair ils sont cernés d'un trait sombre : `#4a8dff` tient 5,07:1 contre lui (`#3380ff` : 4,39).
- **Icônes : ancienne version rétablie** (Antoni, après avoir vu les visuels : « je n'aime pas la nouvelle »). Les quatre PNG sont ceux d'avant ; le contrôle de la zone sûre maskable cherche de nouveau le bleu d'accent #58b9ff.
- **Tests** : nouveau `test_logo_vi` (en-tête à 320 et 390 px dans les deux thèmes, couleur = texte à trois instants, animations réduites, écran de chargement) ; l'écran final de minuit contrôle le logo sous la dernière ligne et sa couleur ; le test du logo embarqué compare `logo-vi.png` à la feuille de style ; les contrôles de couleurs du cycle passent aux nouvelles teintes.
- **Le VI de l'en-tête n'apparaît qu'à partir de 410 px de large** (mesuré, mode « Backend GitHub » affiché) : à 360 px, titre 116 + pastille 123 + ↻ 44 + deux écarts de 6 = 295 px pour 298 de place, soit 3 px de marge ; le VI ajoute 42 px et le bouton ↻ passait à la ligne à 360, 368 et 390 px (la première suite complète l'a montré : 15 échecs). En dessous de 410 px il est caché, et les autres écrans (chargement, minuit, icône) le gardent. Antoni l'avait voulu dans l'en-tête : à lui de dire s'il préfère faire de la place autrement.
- **Deux ajustements de test, dits ici** : le contrôle « le trait du cadre suit la courbe » exigeait un pixel saturé (écart max-min > 60) ; le cycle passe maintenant par le blanc, dont un pixel anti-crénelé à 222/193/207 n'est pas saturé. Il exige désormais un pixel clair (> 140) ; le contrôle « hors de l'arc » (fond sous 60) garde la détection d'un trait absent. Et les chiffres du compteur resserré en thème clair (cernés d'un trait sombre) prennent `#4a8dff` (5,07:1 contre le trait) au lieu de `#3380ff` (4,39:1, trouvé par le balayage de contraste).
- Barre d'état sans animation : elle prend la deuxième teinte du cycle (le rose), plus la troisième (devenue blanche).
- **Centre du logo = son centre de masse** (Antoni) : il a d'abord demandé l'intersection entre le V et le I (0,72 de la largeur de `logo-vi.png`), puis l'a trouvée bizarre à l'écran (le V, plus grand que le I, pendait à gauche) et a choisi sur planche le centre de masse : moyenne des x pondérée par l'opacité, mesurée à 0,5724. Les grands logos (chargement, minuit) sont décalés de 7,2 % de leur largeur ; un test mesure l'écart de ce point à l'axe de l'écran (moins de 1 px). Le petit VI de l'en-tête reste aligné à gauche du titre.
- **Le bleu du logo devient le bleu de base de l'app** (Antoni : « quand rien n'est activé ») : accent sombre `#58b9ff` → `#3380ff` (texte 4,64 à 5,27:1 sur les trois fonds sombres, avant 8,01 à 9,09) ; accent clair `#1d4ed8` → `#1f5fd9` (5,09 à 5,68:1, avant 6,0 à 6,7) ; le texte sur l'aplat accent passe de `#06131f` à `#0b0b14` (5,29:1, avant 8,74). C'est aussi le bleu du début du cycle du jour J. La marge de contraste baisse : le balayage de la suite navigateur contrôle tout l'écran. Les anciennes icônes gardent leur bleu clair (Antoni n'a pas aimé les nouvelles).
- **Robot** (accord explicite d'Antoni) : `COULEUR_ROCKSTARMAG` passe de `0x58B9FF` à `0x3380FF`, la bande de couleur des messages RockstarMag sur Discord ; un nouveau contrôle lie cette constante à `--accent` de la page, pour qu'elles ne se séparent plus en silence.
- **Erreur de ma part, corrigée avant fusion** : l'écran final de minuit est noir dans les deux thèmes, mais le thème clair lui donnait les teintes claires-foncées du cycle (bleu foncé, rose foncé, gris foncé `#3a4350`) : au tiers du cycle le texte tombait à 1,9:1 sur le noir (3,7:1 pour le bleu, 2,94 pour une teinte intermédiaire). Vu en ouvrant la démo en thème clair, pas par les contrôles (ils tournaient en sombre). Corrigé : `.fete-final` reprend toujours les teintes sombres du cycle ; nouveau contrôle à 7 phases, dans les deux thèmes, vu échouer d'abord.
- **Confettis** (Antoni : « teintes vives dans les deux thèmes ») : la pluie est faite de bleu `#3380ff`, rose `#f87db7` et blanc à parts égales, quel que soit le thème. Elle lisait les teintes du cycle du thème : en clair (bleu, rose, gris foncés) elle était terne sur l'écran noir final, et en sombre le blanc comptait pour moitié (la teinte du cycle plus un blanc ajouté). Nouveau contrôle qui compte les pixels des calques : en clair, 22 799 pixels de teintes foncées avant, 0 après. Le blanc se voit peu sur la page claire pendant les premières secondes : accepté.
- Cache du service worker v120.

### Le VI sur Discord et les paliers en dégradé (PR A) — 17/11/2026

Antoni a choisi sur visuels, après avoir demandé « d'autres idées pour utiliser encore plus » les trois couleurs : tout en dégradé, trois PR, jusqu'à la PR verte. Cette PR est la A, le robot, à fusionner avant le jalon J-1 de 09:00 le 18/11 (un message part avec les couleurs du code de ce moment-là).

- **Paliers du compteur du bleu au rose**, page et robot ensemble (un test les lit) : bleu `#3380FF` (au-delà de 30 jours), `#8488E7` (moins de 30 jours), `#BE82CF` (moins de 7 jours), rose `#F87DB7` (moins de 24 h). Les deux teintes intermédiaires sont le mélange à 1/3 et 2/3 du bleu `#4A8DFF` et du rose : 5,15 et 5,64:1 contre le trait sombre du compteur en clair, 5,44 et 5,95:1 sur `--bg-elevated` en sombre. Avant : jaune fluo, orange fluo, rose fluo (« palette Chaude » du 28/10/2026) : la perte du côté « chaleur » a été dite à Antoni, qui l'a acceptée.
- **Après la sortie** : le rose du logo `#F87DB7` côté robot et côté page (`html.apres-sortie`, accent sombre ; `#C01F6E` en clair), à la place de `#FF5CAE`. Le bilan du soir passe du violet `#8E5CFF` au même rose.
- **Avatar et pied de message** : `avec_le_vi` ajoute `avatar_url` et, sur le dernier embed, un pied avec l'icône du VI, dans `send_discord_with_retry` (donc sur tous les messages) ; `tableau_discord` met l'avatar à la création de son message. Le pied saute si le message dépasse alors 6 000 caractères. L'image `docs/avatar-discord.png` (512 px, le VI de 390 px en dégradé bleu → rose sur le fond sombre ; la première version, un VI bleu de 320 px, était illisible à 40 px sur la maquette Discord ; le dessin tient dans le cercle : rayon 243 px sur 256, un test le mesure) est servie par GitHub Pages : **elle n'est visible sur Discord qu'après la mise en ligne de la page**, et seulement sur les nouveaux messages.
- **Le message « sorti »** (00:02) : trois embeds, bleu, rose, blanc ; la première carte garde le texte d'avant, les deux autres portent « Bonne partie ! » et « GTA6_WATCH » avec des textes proposés par moi et acceptés par Antoni sur la maquette.
- Tests : nouveau `test_le_vi_sur_chaque_message_discord` (couleurs, dégradé, copie, pied jamais au-delà de 6 000, envoi réel, avatar de 512 px avec son cercle) ; quatre contrôles existants adaptés (couleur du bilan, forme d'un envoi, message « sorti », avatar du tableau).

### Le rose du logo dans l'app (PR B) — 17/11/2026

Deuxième des trois PR validées par Antoni sur visuels (« go » après la planche B1 à B5). Sans modifier le robot.

- **Rose en deuxième accent** hors jour J : badge et cadre NOUVEAU, trait « nouveaux », étoile « mis de côté », compteur d'« Actu majeure » (texte `#1a0612` sur `#f87db7` : 7,98:1 ; blanc sur `#c01f6e` : 5,73:1). Avec le cycle ou après la sortie, les nouveaux jetons `--c-*-2` reprennent les jetons typés d'avant : les cases « fonds », « bordures », « textes » des Réglages gardent leur effet, et un test le contrôle.
- **Trait en dégradé sous l'en-tête** : posé en image de fond, pas en pseudo-élément (la miniature des Réglages copie l'en-tête en position statique : un élément absolu y serait parti au bas de la miniature). Hors jour J seulement.
- **↻ bicolore** : `checkNow` est enveloppé (`checkNow` pose la classe `en-cours`, `verifieMaintenant` fait le travail d'avant, `finally` la retire) ; l'anneau tourne 1,1 s par tour, immobile si les animations sont réduites. Un test remplace `checkFromBackend` par une promesse en attente pour voir la classe apparaître puis disparaître.
- **État vide** avec le VI (120 px, rose, 28 % d'opacité), **frise des jalons** de `--cycle-a` à `--cycle-b` (teintes du thème), **chargement** où le VI passe du bleu au rose en 1,5 s hors jour J (le jour J il suit le cycle ; « J-2 » est bleu), **« À propos »** avec le VI, le nom et la ligne de présentation (dans l'onglet « adv » des Réglages ; pas de numéro de version : l'app n'en a pas de source fiable).
- **Paire français / anglais** : bleu `#3380ff` et rose `#f87db7` en sombre, `#1f5fd9` et `#c01f6e` en clair. L'écart de couleur baisse (114 → 70 en sombre ; protanope 97 → 49) : la légende donne les chiffres et les pourcentages, la barre ne repose pas sur la couleur seule.
- Test : nouveau `test_rose_deuxieme_accent_et_vi_de_l_app` (22 contrôles, 16 échouent sur le code d'avant) ; deux contrôles existants adaptés (paire de langues, couleur d'arrivée du VI au chargement). Cache du service worker v121.

### Aperçu de lien et couverture du dépôt (PR C) — 17/11/2026

Dernière des trois PR validées par Antoni sur visuels (cartes `og` et couverture, planche C).

- **Aperçu de lien** : balises `og:*` et `twitter:card` dans l'en-tête de `docs/index.html` (titre, description, adresse du site, image `docs/og-image.png` de 1200 x 630 px, 35 919 octets, texte alternatif) ; adresses absolues, un aperçu ne lit pas la page. Le VI y est en dégradé bleu → rose (le masque de `logo-vi.png` rempli par un dégradé), nom à droite, bande bleu, rose, blanc en bas.
- **Couverture du dépôt** : `docs/couverture.png` (1280 x 320, 19 087 octets) en tête du `README.md`.
- **À faire par Antoni, à la main** : l'« image de prévisualisation sociale » du dépôt GitHub (Settings › General › Social preview) ne se règle pas par l'API de cette session ; il peut y envoyer `docs/og-image.png`.
- Test : `test_apercu_de_lien_et_couverture` (balises, adresses absolues, image présente, vraie taille et poids, couverture du README). Cache du service worker v122 (`index.html` a changé).
- Les polices des deux images viennent du rendu local (DejaVu Sans Mono, à défaut de JetBrains Mono) : le dessin diffère légèrement de la police de l'app.

### Le filet sous l'en-tête retiré — 17/11/2026

Antoni a vu sur son téléphone le filet bleu → rose de 2 px de la PR B (« c'est quoi ce trait ? ») : sous le panneau du compteur et sa ligne « avant la sortie », avec un vide au-dessus, il paraissait détaché du reste. Il a choisi de l'enlever. Je l'avais montré sur la planche B1, où il se lisait à peine ; sur l'écran réel, au bas de la carte, il flottait : une erreur d'appréciation de ma part, à ne pas répéter (regarder un élément nouveau sur l'écran réel et pas seulement sur une planche à l'échelle réduite). Le contrôle correspondant vérifie désormais l'absence de trait. Cache du service worker v123.

### PR E — le cycle partout, l'orange du logo Rockstar, les annexes à la palette — 17/11/2026

Antoni : « Ça ne change pas avec le cycle » (le repère « lu jusqu'ici »), puis « vérifie vraiment tout, oublie rien ». Un scan par teinte de chaque écran (fil, onglets, stats et ses trois sous-onglets, réglages, infos, clic sur une carte ; sombre et clair, veille et jour J, cycle actif et coupé) a cherché tout ce qui sort du bleu, rose, blanc.

- **Le repère « lu jusqu'ici »** n'était pas dans la liste des blocs que l'observateur marque `.dans-ecran` : il restait à la couleur de la page. Ajouté (texte, deux traits), comme les titres de jour. Il est souvent sous la ligne de flottaison (mesuré à 951 px dans un écran de 800) : il ne s'anime qu'une fois à l'écran, comme le reste.
- **L'orange : un détour, puis le bon choix.** Le scan n'a trouvé qu'un reste de l'ancienne palette : l'orange (#FF6B00) de la carte « officielle », du badge OFFICIEL et d'« Actu majeure ». Je l'ai d'abord passé au rose ; Antoni : « le rose était une mauvaise idée pour le cycle orange / blanc ». Il a envoyé le logo Rockstar : l'orange mesuré sur l'image (deux points du fond) est **#FFAB00** ; mon « #FCAF17 de mémoire » était faux. Officielles : le **badge OFFICIEL est orange #FFAB00 fixe** (tous thèmes, toutes phases, choix d'Antoni sur planche) ; la **bordure** tourne orange, noir, blanc en clair, et orange, orange foncé #B36B00, blanc en sombre (le noir y ferait disparaître la bordure sur le fond : planche du 17/11/2026). Le blanc de la bordure claire est presque invisible sur la carte blanche, c'est le choix d'Antoni. La section « Officiel » de Discord prend #FFAB00 aussi.
- **« Actu majeure » devient rouge, FIXE, sans cycle** (choix d'Antoni, deux fois : d'abord rouge, rose, blanc dans le cycle, puis « le badge reste rouge dans tous les thèmes ») : fond du badge #E04F5F (celui de la section Discord) à 18 %, texte et trait en `--rouge-majeur` : #F06F7D en sombre (#E04F5F ne faisait que 3,96:1 sur le fond composité (53, 31, 38), #EA6573 fait 4,8), #B3202E en clair. Le jeton `--hot` et son cycle sont supprimés.
- **Une erreur de ma part, trouvée par le test** : les jetons « -2 » (rose hors cycle) définis sur `<html>` se figeaient à la valeur de la page, donc les blocs du cycle ne les recalculaient pas ; ils le sont maintenant. Et en coupant les badges, l'orange figé était la dernière étape du dégradé (devenue blanche) : il prend la première (`--orange-a`).
- **Pages annexes** (`liste-jour-j`, `repetition`, `essai-confettis`) et grille de fond : l'ancien cyan, le jaune fluo et le rose fluo sont retirés ; commentaires périmés corrigés.
- **Laissé tel quel, par choix d'Antoni (« couleurs de sens »)** : le vert (ok), le rouge (danger), le jaune ou orange du bandeau « données périmées », les étiquettes de catégorie, le cadre d'écran. Dans les pages d'essai, `essai-confettis` garde des variantes or et `repetition` un violet de repère de test : ce sont des pages de comparaison, pas l'app.
- **Contrôles** : `test_repere_lu_jusquici_dans_le_cycle` (14 contrôles, échoue sur l'ancien code par délai dépassé) ; les contrôles de l'orange (cycle, bordures, zones, README) sont ajustés aux nouvelles valeurs, avec un contrôle de « Actu majeure » à chaque cran ; le fond composité du badge est recalculé à la main ((249, 223, 226) en clair). Contrôle du pipeline « annexes à la palette » (échoue sur l'ancien code). Cache du service worker v124.
- **Limite du scan** : l'écran des stats recrée son contenu pendant la mesure ; je l'ai donc vérifié autrement (aucun des 1 314 éléments bleus à t = 0 n'est encore bleu 1 s plus tard).
- **RockstarMag, nouveau** (Antoni : « pour RockstarMag, le badge et les bordures en fixe et en cycle ») : un badge « ROCKSTARMAG » à lui (avant : « SPÉCIALISTE GTA 6 », partagé avec RockstarINTEL), **violet fixe** #8488E7 en sombre, #5258C4 en clair (6,18:1 et 5,5:1 mesurés sur le fond de page) ; la **bordure de ses cartes tourne bleu, violet, rose** dans le cycle (les jetons `--cycle-b` et `--cycle-c` sont redéfinis sur la carte seule : le reste du fil garde bleu, rose, blanc). Test `test_rockstarmag_badge_et_bordure` (38 contrôles ; échoue sur l'ancien code).
- **Des bordures pour RockstarMag et Actu majeure** (Antoni : « rajoute des bordures à RockstarMag et Actu majeure », avant la fusion) : 1,5 px comme les officielles. RockstarMag : violet fixe, remplacé au jour J par le dégradé bleu, violet, rose. Actu majeure : **rouge fixe** (voile rouge à 8 %), exclue du dégradé du jour J comme les officielles (`:not(.card-majeur)`) ; une carte à la fois RockstarMag et Actu majeure prend le rouge. Chromium arrondit 1,5 px à 1 px quand l'écran a un pixel par pixel CSS (mesuré : 1 px dans le navigateur de test) : le contrôle accepte 1 ou 1,5 ; sur le téléphone la bordure fait 1,5. 46 contrôles dans `test_rockstarmag_badge_et_bordure`, vus échouer sur l'ancien code.
- **Après les visuels, trois retouches d'Antoni** : (1) **voile violet** sur les cartes RockstarMag (8 %, aussi sous le dégradé du jour J : le fond à deux couches le reprend) ; (2) la **bordure des cartes Actu majeure tourne** rouge, rose, blanc au jour J (rouge, rose, rouge foncé en clair, le blanc y serait invisible), rouge fixe hors cycle, avec le même mécanisme que l'orange (`--rouge`, `--c-rouge`, figé à `--rouge-a` en coupant les badges) ; le badge, lui, reste rouge fixe ; (3) « on n'a rien oublié d'autre ? » : j'ai trouvé trois oublis, tous acceptés : les **pastilles des onglets** (Actu majeure rouge, RockstarMag violet, Rockstar orange ; le compteur d'Actu majeure était rose), l'**aperçu des couleurs** de Réglages (une carte Actu majeure et une carte RockstarMag ajoutées) et la **section RockstarMag de Discord** (`COULEUR_ROCKSTARMAG` : du bleu 0x3380FF au violet 0x8488E7 ; le contrôle qui la liait à l'accent de la page la lie au violet).
- **L'onglet sélectionné** (capture d'Antoni avec « RM ^ » entouré : « ça aussi faut que ça respecte la couleur suivant l'onglet sélectionné, et le bouton de l'onglet sélectionné ») : Actu majeure rouge, Rockstar orange, RockstarMag violet, **fixes hors cycle** ; **au jour J ils tournent dans la famille de l'onglet** (choix d'Antoni) : Actu majeure rouge, rose, blanc (clair : rouge, rose, rouge foncé) ; Rockstar orange, orange foncé, blanc (clair : orange, noir, orange vif : le blanc y ferait disparaître le texte du bouton « R ») ; RockstarMag bleu, violet, rose. Le bouton « R / RM » (texte et chevron) suit, avec des bruns lisibles en clair. « Tous » et « Non Rockstar » gardent l'accent ; **le gros bouton « Fil » de la barre du bas reste bleu** (choix d'Antoni : il indique la page, pas l'onglet). Mécanisme : `data-onglet` posé sur `<html>` par `setTab`, deux animations par pas `cycle-onglet` (fond et encre, qui se retourne selon la teinte) et `cycle-onglet-texte`, et `--accent-contrast` déclaré en `@property` pour qu'il s'anime avec le fond. Test `test_onglet_selectionne_aux_couleurs_des_cartes` (52 contrôles, 31 échouent sur l'ancien code). L'onglet a une transition de couleur : le contrôle attend 600 ms (150 ms mesuraient un état à mi-chemin, à un point de couleur près).
- **Une erreur de ma part** : en réécrivant un contrôle du pipeline, mon découpage a recopié 500 lignes du fichier (positions d'index prises dans le désordre) ; vu au `git diff --stat` (521 ajouts), restauré depuis le commit puis réappliqué avec des garde-fous (`assert` sur la longueur de la zone remplacée).
- **Deux retouches de plus (Antoni)** : « pour les boutons, ils gardent la couleur de base, c'est juste quand ils sont sélectionnés que ça respecte la couleur de leur carte » : les **pastilles colorées des onglets sont retirées** (celle d'Actu majeure retrouve son rose d'origine ; seule la couleur de l'onglet sélectionné suit sa carte) ; et « le bouton Non Rockstar, renomme-le Autres » : l'onglet s'appelle **Autres** (identifiant interne `non-rockstar` inchangé : il est mémorisé chez l'utilisateur), son bouton de source « NR » devient « AU », la jauge des statistiques aussi. Ce que cette PR avait ajouté et que les suites ont fait tomber : (1) l'aperçu des couleurs à quatre cartes l'une sous l'autre faisait 406 px au lieu des 330 du cadre, que je n'ai pas relevés : Actu majeure et RockstarMag sont maintenant **côte à côte** ; (2) le balayage « aucun texte figé » trouvait le badge violet RockstarMag dans cet aperçu : exception écrite (il est fixe par choix) ; (3) le contrôle de la bordure d'Actu majeure supposait le rouge fixe.
- **« Autres » devient gris quand il est sélectionné** (Antoni : « juste le bouton, on change que ça, comme ça on aura les trois boutons qui auront de la couleur ») : fond #9AA7B4 et texte #0B0B14 en sombre, #566B7E et blanc en clair (contrastes mesurés par le pipeline), **fixe**, y compris au jour J ; le bouton « AU », le bouton « Fil » et les cartes ne changent pas. Les trois onglets de source ont donc chacun une couleur : Autres gris, Rockstar orange, RockstarMag violet.
- **Deux défauts de mes contrôles** (trouvés par la suite complète) : la carte Actu majeure est souvent sous la ligne de flottaison, donc sans animation (seules les cartes visibles tournent) : le contrôle la fait défiler à l'écran avant de mesurer ; et l'aperçu des couleurs mesurait encore 360 px après le côte à côte (330 de plafond, fixé par Antoni) : les deux cartes n'y portent plus que leur badge.
- **Dernier balayage « on n'a rien oublié ? » (Antoni), tout accepté** : (1) le bouton « Autres » **tourne gris, gris clair, blanc** au jour J (gris ardoise #566B7E, gris moyen #627689, gris foncé #2F3B47 en clair : le blanc y serait invisible ; contrastes 4,7:1 minimum en clair, 12,8 en sombre), fixe gris hors cycle ; (2) son abréviation devient « **A** » (au lieu de « AU », puis « NR ») ; (3) les **jauges « lus par source »** de l'écran Stats prennent la couleur de leur onglet (Rockstar orange, RockstarMag violet, Autres gris ; en clair l'orange passe à #B36B00 car #FFAB00 ne fait que 1,9:1 sur blanc, et une barre demande 3:1) ; (4) la section « 🎮 Les autres » du bilan Discord est **grise** (`COULEUR_AUTRES` 0x9AA7B4) au lieu de la couleur du palier du compteur : les quatre sections ont chacune la leur (orange, rouge, violet, gris) ; (5) l'aperçu des couleurs de Réglages, encore à 343 px pour 330 de plafond, est compacté (marges des deux cartes réduites). Contrôles : cycle de « Autres » aux trois instants, jauges, contrastes, couleur Discord.

### PR F — les couleurs gagnent le fil — 17/11/2026

Antoni : « d'autres idées pour les couleurs ». Quatre maquettes (nom de source, titres de jour, barre d'état, frise), puis quatre autres (bordure « nouveau », cartes lues, sélection et curseur, ↻) : il a tout retenu, « tout dans la PR F ».

- **Rien à coder pour deux idées** : la bordure « nouveau » selon le type et les cartes lues avec une teinte pâle. Les cartes officielle, Actu majeure et RockstarMag ont déjà leur bordure et leur voile de couleur, qu'elles soient nouvelles ou lues (capture de l'app sans maquette) : mon visuel montrait déjà l'état réel. Seule l'étiquette « NOUVEAU » reste rose.
- **Titre de jour, ligne « n affichés · n non lus » et bouton ↻** de l'en-tête : couleur de l'onglet sélectionné (`--tt`), **fixe hors cycle**, **dans la famille de l'onglet au jour J** (même animation `cycle-onglet-texte` que le bouton « R / RM ») ; l'année de la frise de l'onglet Rockstar prend la même couleur (elle y tient la place du titre de jour). « Tous les articles » garde l'accent.
- **Sélection de texte et curseur de saisie** : fond et encre de l'onglet (fixes).
- **Nom de source par type** : orange (officielle), rouge (Actu majeure), violet (RockstarMag), gris pour les autres cartes **hors cycle** seulement (avec le cycle les autres gardent l'accent, sinon le cycle perdrait le nom de source de la plupart des cartes). Textes fixes : le blanc du cycle clair serait illisible.
- **Frise de l'onglet Rockstar** : point orange (annonce officielle), rouge (actu majeure), gris pour le reste ; un point lu reste gris.
- **Barre d'état du téléphone** : hors jour J, 16 % de la couleur de l'onglet sélectionné sur le fond (même part que les couleurs du jour J) ; même case « Barre d'état du téléphone » pour la couper. Sur certains téléphones la barre ne se redessine pas : l'effet peut ne rien changer sur le S26, à vérifier.
- **Contrôles** : `test_couleur_de_l_onglet_dans_le_fil` (88 contrôles, 66 échouent sur l'ancien code) ; pipeline : jetons, contrastes (4,5:1 sur le fond de page pour les huit couples texte d'onglet).

### PR G — la photo de fond — 17/11/2026

Antoni : « est-ce qu'on pourrait inclure dans les paramètres le fait de mettre deux images en fond de la page, j'ai deux photos : la violette c'est le mode sombre, l'orange le mode clair, un paramétrage actif ou inactif ». Ses réponses : photos rangées dans l'app (pas d'import), photo **à travers les cartes avec un voile**, **inactif par défaut**, voile de **30 à 85 %, départ 55 %**.

- **Les photos** : `docs/fond-sombre.jpg` (157 273 octets) et `docs/fond-clair.jpg` (170 820 octets), 1 080 px de large (sources : 2 353 x 5 099, PNG de 10,2 Mo, et 2 352 x 5 098, JPEG de 1,8 Mo ; JPEG qualité 74 progressif, métadonnées retirées). Elles passent par le cache HTTP du navigateur : le service worker n'y touche pas (cache v125 pour `index.html`).
- **Réglages** : nouveau groupe « Photo de fond » (case + curseur « Voile »). Réglage lu comme une entrée non fiable : seul un vrai `true` allume la photo, le voile est ramené entre 30 et 85 (`null`, texte ou nombre absurde : 55).
- **Deux voiles** : un voile GÉNÉRAL de la couleur de la page sur la photo (réglable), car sans lui les textes posés directement dessus (titre de jour, ligne « n affichés ») devenaient illisibles sur le ciel rose (maquette : planche 2) ; et les panneaux et cartes à **94 %** d'opacité (82 % sur la maquette). Couche fixe en pseudo-élément (pas d'`background-attachment: fixed`, qui se redessine à chaque défilement sur mobile).
- **La lisibilité, mesurée** : un contrôle peint le fond réel derrière chaque texte (le texte est masqué, on lit les pixels, 10e et 90e centiles) et exige 4,5:1, au voile MINIMUM, dans les deux thèmes, onglets Tous et Rockstar. Il a trouvé : (1) la **chronologie** de l'onglet Rockstar (textes posés directement sur la photo : 1,0:1 en clair, 1,8:1 en sombre) : elle, la ligne « n affichés » et le message de liste vide reçoivent un fond de page à 94 % ; (2) le texte rouge d'Actu majeure à 4,26:1 en clair avec des cartes à 82 % : cartes à 94 %, et rouge un cran plus sombre (#A81F2B) avec la photo ; (3) **un défaut de la PR E, sans lien avec la photo** : la pastille de l'onglet sélectionné prenait `--accent-contrast`, blanc en clair, soit 1,7:1 sur le fond orange de l'onglet Rockstar : elle prend maintenant l'encre de l'onglet. Preuve que le contrôle sait échouer : cartes à 50 % et fonds à 20-40 % : 4 passes sur 4 en rouge.
- **Mon premier balayage était faux** : il comparait chaque texte au pixel le plus mauvais de son rectangle, bords arrondis compris, et signalait par exemple la ligne « n affichés » à 2,6:1 alors que le pixel derrière le texte donne 5:1 (vérifié sur la capture) ; le contrôle final mesure l'intérieur du rectangle (3 px de marge) et des centiles.
- **Limite** : les textes sous la barre du bas ne sont pas mesurés (elle les cache) ; le défilement change ce qui est dessous : le contrôle mesure la page en haut.
- **Contrôles** : `test_photo_de_fond` (27 contrôles), pipeline (fichiers : vrais JPEG de 1 080 px, 2 340 ou 2 341 de haut : la photo claire fait 2 341, rapport de sa source ; réglages par défaut ; réglages et couche).

### PR H — tout prend la forme d'une carte, interlignes resserrés — 17/11/2026

Capture d'Antoni sur son S26, photo de fond allumée : le titre de jour (« AUJOURD'HUI ») était une barre noire pleine largeur sans angles, la ligne « n affichés » un bandeau collé aux onglets. Ses demandes, dans l'ordre : « corrige ça, mais sous forme de carte, et le repère lu jusqu'ici aussi » ; « réduis les interlignes » ; « le bandeau du bas (Fil, Stats, Réglages) n'est pas pareil, mets-le dans le même style que les cartes » ; « et tout en forme carte même si le fond n'est pas activé ».

- **Une erreur de ma PR G** : je n'avais donné à ces éléments qu'un fond de page à 94 % (angles de 8 px), et le titre de jour gardait son fond collant d'origine : mesuré lisible, mais laid. Mon contrôle ne regardait que le contraste, pas la forme : c'est son trou.
- **Tout en forme de carte, avec ou sans photo** (choix d'Antoni, titres de jour collants au défilement) : le titre de jour, la ligne « n affichés », le repère « lu jusqu'ici », le repère « nouveaux · déjà vus », l'année et les points de la chronologie Rockstar et le message de liste vide ont le fond (`--bg-panel` : à 94 % sous photo, plein sans), le filet et les angles (`--r-md`, 12 px) des cartes d'articles ; marge intérieure de 7 px (8 px pour un point de chronologie).
- **Le bandeau du bas** : mêmes angles que les cartes (12 px au lieu d'une pilule), partout ; le bouton actif a les mêmes angles (12 px) : je l’avais laissé en pilule sans te le demander, Antoni l’a relevé sur capture.
- **Interlignes** : mesure avant de coder (j'avais écrit à Antoni un 1,35 non mesuré : le titre est à 1,3, soit 20,8 px sur 16 px ; la date et la ligne « autres sources » étaient en `normal`) ; titre 1,3 → **1,2** (19,2 px), date et « autres sources » → **1,25** (15 px). La zone tactile du titre reste à 48 px.
- **Une erreur d'outillage de ma part** : en réécrivant un contrôle, une affectation conditionnelle a donné `None` et le fichier `test_navigateur.py` a été écrit VIDE ; vu tout de suite (0 octet), restauré depuis git, réappliqué, aucune perte (rien n'avait été commité entre-temps).
- **Contrôles** : dans `test_photo_de_fond` : cinq éléments (titre de jour, comptage, deux repères, bandeau du bas) × quatre cas (sombre, clair, avec et sans photo) : filet, mêmes angles que la carte, fond à 90 % au moins, marge intérieure ; et les interlignes, avec la zone tactile du titre. Vus échouer sur l'ancien code (27 sur 51). Cache du service worker v126.
- **L'audit du cycle par onglet au jour J** (Antoni : « tout ce qui prend la couleur de l'onglet doit l'avoir aussi au jour J, avec le cycle qui respecte la couleur de base » ; « vérifie bien ») : pour chaque onglet, deux thèmes, trois instants du cycle, la couleur de tout ce qui dépend de l'onglet ou du type. **Trouvés FIXES au jour J** : le nom de source des cartes officielle, Actu majeure et RockstarMag, et les points de la frise Rockstar ; et la **barre d'état** tournait dans le cycle GÉNÉRAL (bleu, rose, blanc) au lieu de celui de l'onglet. Corrigés : ils tournent dans la famille de leur type ou de leur onglet (mêmes teintes de texte que l'onglet : orange, orange foncé, blanc ; rouge, rose, blanc ; bleu, violet, rose ; gris, gris clair, blanc ; en clair des teintes qui restent lisibles sur blanc). Déjà tournants et confirmés : l'onglet sélectionné, le bouton « A / R / RM », le titre de jour, la ligne « n affichés », le ↻, l'année de la frise, les bordures des cartes typées. **Restent fixes par choix d'Antoni** : les trois badges (OFFICIEL orange, ACTU MAJEURE rouge, ROCKSTARMAG violet), la sélection de texte et le curseur de saisie (une sélection ne s'anime pas).
- **Un contrôle ajusté, avec sa raison** : « la ligne de comptage ne grossit pas » mesurait la hauteur de la ligne (< 30 px) ; la ligne est une carte (marge de 7 px et filet : 34 px). Le contrôle mesure maintenant le CONTENU (hauteur moins marges et filets) : il garde son rôle, qui est de voir que le texte ne passe pas sur deux lignes.
- **Un défaut de mon contrôle, avant de le croire** : le nom de source des cartes RockstarMag et Actu majeure « restait fixe » dans mon premier contrôle : ces cartes étaient sous la ligne de flottaison, donc sans animation (seules les cartes à l'écran tournent) ; le contrôle amène chaque carte à l'écran avant de figer.
- **La petite entête collée en haut est une carte, avec le logo** (Antoni : « la petite entête qui reste collée en haut quand on défile, avec GTA6_WATCH et le compteur, sous forme de carte, et ajoute le logo en rose à côté de GTA6_WATCH pour que ça ressemble à la carte d'en-tête ») : carte flottante à 10 px du haut et 12 px des côtés (comme la barre du bas : angles de 12 px, filet, fond du panneau, ombre), logo VI de 30 px devant le titre (rose, ou la couleur du cycle). Mesuré de 320 à 430 px, deux thèmes : le titre, le logo et le compteur tiennent sur la ligne, la page ne défile pas de côté.
- **L'aperçu des Réglages perdait sa barre du bas** (Antoni : « peu importe quelle option je sélectionne, que tous les éléments soient affichés dans l'aperçu, car des fois la barre du bas disparaît ») : **reproduit** dès la première case cochée (`cycleCouleurs`). **Cause** : pour copier la barre du bas, l'aperçu prenait le premier `.barre-bas` de la page ; après sa première construction, sa propre copie précède la vraie barre dans la page et il copiait... sa copie (qu'il écartait) : plus de barre. **Correction** : il cherche hors de lui. L'aperçu montre aussi la photo de fond (et son voile) quand elle est allumée. **Contrôle** : après chacune des 103 cases (cochée puis décochée) et chaque préréglage, l'aperçu garde barre d'état, en-tête, recherche, onglets, quatre cartes et barre du bas à trois boutons ; 20 contrôles sur 40 échouent sur l'ancien code. Cache du service worker v127.
- **Contraste du compteur au palier « dernières 24 h »** : passé minuit le 18/11 (heure de Paris), les étiquettes jours/heures/min/sec tombaient à 2,5–3,8:1 dans le balayage. Cause : `.tuile-compteur .countdown.final` redéclare la pulsation (opacité jusqu'à 0,55) et, plus précise, battait la coupure du mouvement réduit. Vrai défaut d'accessibilité, corrigé dans l'app (règle ajoutée au bloc `prefers-reduced-motion`), pas dans le test ; aucun seuil touché. Le contrôle de la ligne réduite attend désormais `top ≈ 10` (carte flottante).
- **Un contrôle qui s'appuyait sur le défaut** : `test_palette_du_jour_j` lisait la pulsation du premier jour sous mouvement réduit et ne passait que parce que la tuile pulsait quand même. Il vérifie maintenant deux choses : coupée en mouvement réduit, gardée sans préférence. Suite navigateur complète avant ce changement : 2384/2386, les deux échecs étant celui-là.
- **Les deux barres collées aux bords et opaques** (Antoni, capture du S26 : « je ne veux pas voir ce qu'il y a en dessous de la barre du bas et au-dessus de la barre du haut » ; planches A à E proposées, il a choisi E ; son « 3 » était un numéro de ma liste, pas une option, et il a ensuite validé le fondu du bas). Le flou et le fondu ajoutés la veille au soir ne cachaient pas les marges des cartes flottantes : retirés, ainsi que le calque du haut. Barres à `--bg-panel-plein` (100 %, même sous la photo), `left/right/bottom/top:0`, remplissage `safe-area` pour la barre d'état et le geste, angles de carte sur le bord intérieur ; le fondu du bas du 11/11 reste (translucide avec la photo). Le titre de jour et les rubriques collants descendent de `safe-area-inset-top`. Contrôles : `test_barres_collees_et_opaques` remplace `test_flou_et_fondu_sous_les_barres`, deux contrôles de la ligne réduite passent de « flotte à 10 px » à « collée au bord » ; le contrôle de la courbe du cadre (`[coins]`) cache la barre du bas, dont la pastille active tombait sur le point mesuré. Une erreur de ma part : mon remplacement de CSS avait avalé les règles `.bh-*` voisines (logo énorme sur la capture), vu sur la capture avant tout commit et restauré. Non mesuré : l'effet sur le S26 (zone du geste, encoche).
- **Le jour en cours fusionné dans la barre du haut** (Antoni : « le petit truc "Aujourd'hui" avec l'heure fusionné avec la mini-entête, une seule carte, avec un trait pour séparer, synchronisé avec le cycle ou la couleur de base » ; proposé d'abord, trait fin dans la couleur de l'onglet choisi) : la barre passe en grille à deux lignes (52 px, puis trait de 1 px et 32 px : 85 px mesurés), la deuxième affiche le titre du dernier groupe passé sous son bord (`majBhJour`, recherche dichotomique, une lecture par image) ; les titres de jour du fil ne sont plus collants ; la ligne n'existe pas dans Statistiques et Réglages (la barre y reste à 52 px). Trait et texte prennent la couleur de l'onglet comme les titres de jour (même jeton), et tournent avec lui au jour J. Contrôle : `test_jour_dans_la_barre` (texte juste et qui change au défilement, 85 px, mêmes couleurs, couleur de l'onglet Autres, cycle aux trois crans en sombre et en clair).
- **Le jour et le nombre d'articles dans la barre** (Antoni : variante 5 sur cinq planches : trait fin, dégradé, bande claire, pastille, jour + compte) : à droite du jour, le nombre d'articles AFFICHÉS du groupe en cours (« 13 affichés », « 1 affiché »), en minuscules et graisse normale, même couleur que le jour ; il change avec le jour au défilement. Mon choix de lecture, à corriger si Antoni voulait le total du fil : j'ai pris le groupe du jour, qui bouge avec le texte. Mesuré à 320 px : tient sans coupure. Le contrôle `test_jour_dans_la_barre` lit le compte, l'aligne à droite et compare sa couleur à celle du jour ; il échoue sur le code d'avant.
- **Le trait de la barre mesuré sur tous les onglets** (Antoni : « le trait va changer de couleur avec le cycle ? », puis « et le cycle de base ? ») : `test_jour_dans_la_barre` couvre maintenant Autres, Actu majeure, RockstarMag et Tous, hors cycle (couleur de base de l'onglet) et au jour J (trois crans de la famille), en sombre et en clair ; trait et texte ont la même couleur à chaque cran. L'onglet Rockstar n'a pas de deuxième ligne : sa chronologie n'a pas de titres de jour. Test seul : l'application n'a pas changé depuis la suite complète précédente (2438/2438).

### PR J — espaces resserrés d'un cran — 18/11/2026

- **La demande** (Antoni, capture du S26 : « réduis les espaces » ; proposé d'abord avec les chiffres mesurés ; il a choisi « un cran », sur « entre les blocs du haut et du fil » et « entre les cartes », pas dans l'en-tête ni dans les cartes). Mesuré avant, à 390 px : en-tête → recherche 14, recherche → onglets 14, onglets → comptage 8, comptage → jour 18, jour → première carte 18, carte → carte 10. Après : 10, 10, 6, 12, 12 et 8. La première carte remonte de 22 px (482 → 460). Une erreur de ma part : j'avais annoncé « environ 30 px » par calcul sur ces chiffres ; la mesure en donne 22.
- **Contrôle** : `test_espaces_resserres` (sombre et clair, 320 et 390 px) mesure les six espaces contre ces plafonds ; il échoue sur l'ancien code avec les anciennes valeurs. Les zones tactiles ne bougent pas (seules des marges changent). Suite navigateur complète avant l'ajout du contrôle : 2462/2462, sans autre changement de l'application.
- **Le deuxième cran, finalement** (Antoni, après les planches avant / premier cran / deuxième cran : « je veux le cran 2, go jusqu'à fusion ») : en-tête → recherche 8, recherche → onglets 8, onglets → comptage 4, comptage → jour 8, jour → carte 8, carte → carte 6 (mesuré 446 px pour la première carte, contre 482 avant et 460 au premier cran). Il avait aussi demandé d'oublier l'idée d'un espacement identique partout : rien n'a été fait dans ce sens. Le contrôle échoue sur l'ancien code et sur le premier cran.

### PR K — la languette « Reprendre » posée sur la barre — 18/11/2026

- **Le « truc bleu »** (Antoni, capture du S26 : « c'est quoi ce truc bleu ? ») : la pastille « Reprendre où j'en étais ». Fixée à 18 px du bas, haute de 50 px, au même niveau d'empilement (60) que la barre du bas : cachée derrière l'ancienne barre flottante (haut à environ 769 px sur 844), elle dépassait de 5 px (mesuré : pastille 776 → 826, barre à 781) depuis que la barre est collée au bord. Un défaut plus ancien, que mon changement du 18/11 a rendu visible ; je l'ai dit à Antoni comme tel.
- **Correction, deux fois** : d'abord une pastille de 40 px centrée au-dessus de la barre (choix d'Antoni), puis, sur ses remarques (« pas une pilule, une carte ») et cinq planches, **la languette collée à la barre** : posée sur le haut de la barre (63 px du bas plus la zone du geste), angles de carte en haut seulement, 36 px de haut, texte « Reprendre » (nom complet « Reprendre où j'en étais » en `aria-label`). Fond et encre de la pastille de l'onglet sélectionné (`--of` / `--oe`), fixes hors cycle ; au jour J, `cycle-onglet` comme la pastille ; sur « Tous », l'accent. La règle des 48 px de tout bouton est levée (`min-height:0`) et la zone tactile de 48 px est tenue par un `::after` qui monte de 12 px.
- **Un défaut trouvé par le contrôle, avant de le croire** : au jour J, la languette tournait dans le cycle GÉNÉRAL et son texte prenait la couleur du fond. Cause : la règle de groupe « tout dans le cycle » contient des `#id` (`#statsContenu`, `#logsPanel`) ; la spécificité d'un `:is()` est celle de son argument le plus fort, donc la règle de groupe battait ma règle par classe. Corrigé en passant par `#resumeChip.resume-chip`. Le même défaut existait pour le texte de l'ancienne pastille (invisible en cycle), jamais vu parce qu'elle était cachée derrière la barre.
- **Contrôle** : `test_pastille_reprise_au_dessus_de_la_barre` (sombre et clair, 320 et 390 px) affiche la languette par le vrai chemin (`majPastilleReprise`) et mesure : posée sur la barre sans la recouvrir, 36 px, zone de 48 px, angles de carte en haut et droits en bas, centrée, nom accessible, et fond et encre égaux à ceux de la pastille de l'onglet sur les cinq onglets, hors cycle et aux trois crans du jour J (80 contrôles). Il échoue sur l'ancienne pilule.

### PR L — la frise de l'onglet Rockstar sans trait, en barres de couleur — 18/11/2026

- **La demande** (Antoni, capture du S26 : « c'est moche ça », le trait et les points de la frise ; proposé d'abord, avec cinq planches ; il a choisi « C — barre de couleur » et l'année « en carte pleine largeur comme un titre de jour ») : plus de trait vertical de 2 px ni de points de 8 px à 21 px à gauche. Les cartes de la frise ont la largeur du fil (avant : 32 → 304 sur 320 px, contre 16 → 304 pour le reste) ; une barre de 4 px au bord gauche dit le type (orange officiel, rouge Actu majeure, gris), et l'année est une carte pleine largeur, comme les titres de jour, mais sans le filet en dégradé : Antoni l'a fait retirer sur la capture (« enlève le trait »).
- **Un choix qui garde les contrôles** : la barre est le `::before` des anciens points, donc les couleurs par type et le cycle du jour J (`cycle-onglet-texte`) sont inchangés et déjà contrôlés par `test_couleur_de_l_onglet_dans_le_fil`.
- **Contrôle** : `test_frise_barre_de_couleur` (sombre et clair, 320 et 390 px) : plus de trait, largeur des cartes égale à celle du fil, barre de 4 px sur toute la hauteur, année pleine largeur sans filet ; il échoue sur l'ancien code.

### Le message Discord « GTA VI est sorti » refait — 18/11/2026

- **La demande** (Antoni : « elle ressemble à quoi, on peut pas faire un truc hyper stylé avec les fonctionnalités de Discord ? ») : proposé d'abord avec cinq maquettes (le message d'alors : trois bandes sans image ; galerie, décompte en couleurs, tout-en-un…), puis une affiche sur mesure animée (GIF néon, abandonnée) ; il a validé la direction « affiche + cartes aux couleurs des onglets + @here », puis fourni **l'affiche officielle de la couverture** (« utilise cette image »). Maquettes faites en HTML qui imite Discord : rien n'a été envoyé sur son Discord pendant les essais.
- **Le message** : un `@here` (seul ce message pingue), une carte principale bleue (auteur « GTA6_WATCH · en direct », titre, balise de temps vivante « Sortie il y a N minutes », trois champs articles / officiels Rockstar / depuis, l'affiche en grande image), une carte par type qui a un article sur les 24 dernières heures (officiel orange, actu majeure rouge avec son nombre de sources, RockstarMag violet) et un bouton-lien « Ouvrir GTA6_WATCH ». Sans article d'un type, pas de carte : à l'heure pile de la sortie la dernière heure peut n'avoir aucune annonce officielle, d'où les 24 h. Si Discord refuse le bouton, le message part sans lui (repli, comme les autres).
- **Technique** : `feed_store.derniers_par_type`, joint au seul jalon « sorti » par `fetch_feeds.prepare_jalons` ; `discord_notify.cartes_derniers` et `send_jalons`. L'affiche est `docs/sorti-affiche.jpg` (590 Ko, JPEG), le trait bleu, rose, blanc en bas est celui de l'app. Un contrôle vérifie que le fichier existe et fait moins de 5 Mo : une affiche absente donnerait un message sans image à minuit.
- **À savoir** : l'image est une illustration de Rockstar, placée dans un dépôt public (GitHub Pages) ; c'est à Antoni d'en juger. L'affiche n'est servie qu'après le déploiement de Pages : si la fusion se fait juste avant minuit, le message pourrait partir sans image.
- **Rendu réel d'abord, puis « le plus de choses possible »** (Antoni : « avant de pousser, montre-moi le visuel » ; j'avais déjà poussé en brouillon, je le lui ai dit ; puis : mettre le texte en gras, « GTA 6 est sorti » en taille 48, « le message Discord le plus important depuis que j'ai créé cette appli »). Recherche sur internet, doc officielle de Discord comprise : pas de taille de texte libre (le plus gros est le titre `#`, donc le gros texte se fait dans l'image) ; les webhooks sans bot peuvent envoyer `username`/`avatar_url`, `tts`, `poll`, et des composants NON interactifs avec `with_components=true` ; le drapeau `IS_COMPONENTS_V2` (1 << 15) permet une vraie mise en page (conteneur à barre colorée, galerie de 10 images, séparateurs, sections, boutons-liens) mais interdit alors `content` et `embeds` (erreur 400). Choix d'Antoni : V2 avec repli classique, pas de voix (tts), un envoi de test réel.
- **Le message** : un ping court (`@here` + `# 🎮 GTA VI EST SORTI`), puis le principal en V2, puis, si Discord refuse, la classique avec bouton, puis sans. « Depuis H-1 » devient « la dernière heure » (le jalon est une étiquette interne, illisible pour lui). Le robot et l'essai partagent les mêmes fonctions (`message_ping_sorti`, `message_sorti_v2`, `message_sorti_classique`). L'essai (`test_discord.py --sorti`, par le workflow de test) pingue personne : `allowed_mentions` vide et @here entre parenthèses. Contrôles : drapeau, types des composants, couleurs, boutons « Lire », limite de 40 composants, repli, envoi non enveloppé.
- **Le message « sorti » solitaire** (Antoni, devant la capture de ses TEST : « un message unique et solitaire : si un autre message du robot sort, il ne faut pas qu'il se mélange avec celui-là » ; choix : une annonce officielle de Rockstar passe quand même). Ce qui se serait mélangé au passage de minuit : le résumé des articles (avec alertes de sources et RockstarMag), le tableau du jour (créé au premier passage de la journée, donc à minuit pile cette nuit-là puisque la pause nocturne est levée) et l'alerte « est reparti ». Règle unique `feed_store.passage_solitaire` : `fetch_feeds` met les articles de côté (la mécanique de la pause nocturne, annoncés au passage de 01h01 avec l'arriéré), `discord_notify` n'envoie que « sorti » et les officiels, `tableau_discord` et `alerte_panne succes` s'abstiennent (le workflow leur passe `JALONS_FILE`) ; une alerte de panne passe toujours. Contrôles de bout en bout sur `discord_notify.main` (étiquettes envoyées : ping, V2, officiels seuls), sur le tableau et sur l'alerte.
- **Vu sur la capture d'Antoni** (son téléphone, rendu réel) : le V2 s'affiche, y compris les boutons « Lire » et les trois cartes colorées ; la galerie était vide (l'affiche n'est pas encore en ligne, attendu) et le symbole ⭐ / 🔥 apparaissait deux fois dans une carte (titre et ligne) : retiré de la ligne (`ligne_apercu(…, marqueur_visible=False)`).
- **Correction : plus de passage solitaire, une pause de 3 minutes** (Antoni, 18/11/2026 : « je vois pas pourquoi il faudrait que tu décales les trucs des autres articles… on envoie ce message en solo et quelques minutes après je reçois le message normal du robot » ; choix : pause de 3 min). Mon premier montage reportait articles, RockstarMag, tableau du jour et « est reparti » au passage de 01h01 : trop, il n'avait demandé que de la séparation. Retiré : `feed_store.passage_solitaire` devient `porte_sorti` (sert seulement à décider de la pause), `fetch_feeds` ne met plus rien de côté, `tableau_discord`, `alerte_panne` et le workflow retrouvent leur état d'avant. `discord_notify.main` envoie « sorti », attend `PAUSE_APRES_SORTI_S` = 180 s, puis fait tout le reste du passage. Tests remplacés (la pause est vue dans l'ordre des envois, une seule fois ; le reste part bien après). Non éprouvé sur un vrai passage de minuit.

### Onglet Rockstar : chronologie ou cartes, balayage des lignes — 18/11/2026
- **Demande d'Antoni** : dans l'onglet Rockstar, pouvoir afficher « en mode normal » (les cartes du fil) et pouvoir balayer pour mettre en favori ou lu / non lu. Ses choix : le bouton sur la ligne du compteur, à côté du chevron (je l'ai posé avant le mode compact), le balayage comme les cartes, l'année gardée entre les cartes, à faire avant minuit.
- **Fait** : bouton `#vueBtn` (caché hors Rockstar, 48 px de zone de toucher), réglage `rockstarCartes`, `vueChronologie()`, `basculeVueRockstar()`, `majBoutonVue()` ; chaque ligne de la chronologie est enveloppée dans `.swipe-wrap` (le geste existant cherche `.card, .chrono-point`) et porte une étoile ; séparateur d'année entre les cartes de l'onglet Rockstar ; deux icônes de plus au sprite (`view_agenda`, `timeline`) ; `sw.js` v140.
- **Une erreur de ma part, dite à Antoni** : je lui avais écrit qu'Actu majeure se rendait aussi en chronologie. C'était faux : j'avais lu un commentaire, pas `renderFeed`, où seul « rockstar » appelle `renderChronologie`. Actu majeure est déjà en cartes balayables ; il n'y avait rien à y basculer. Le bouton n'existe donc que sous Rockstar.
- **Contrôles** : `test_vue_rockstar_et_balayage_chronologie` (42 contrôles : bouton, 48 px, même rang à 320 et 390 px, deux vues, année, choix enregistré et relu après rechargement, valeur douteuse, VRAIS gestes tactiles par le protocole du navigateur). Vu échouer sur le code d'avant (le bouton n'existe pas). Un faux départ de mon contrôle : le script d'initialisation du navigateur réécrivait les réglages à chaque rechargement ; il n'écrit plus que s'ils sont absents. Non vérifié sur le S26.

### La sortie : minuit du 19/11/2026 vu par le robot et par Antoni — 19/11/2026
- **Message « sorti »** : le passage de 00h01 (Paris) l'a envoyé après l'étape « Attendre que la page soit réellement en ligne » : étape « Notifier Discord » de 23:03:10Z à 23:06:11Z, soit 3 min 01 s, avec les lignes « 1 jalon(s) du compte à rebours envoyé(s) sur 1 » et « « sorti » envoyé : pause de 180 s avant le reste du passage », puis le message normal (RockstarMag 1, Les autres 67) et le tableau du jour. Antoni a vu le résultat dans Discord : « tout était bon ». La pause de 3 minutes, jamais éprouvée avant, a donc tourné sur un vrai passage.
- **Une précision à ne pas oublier** : « sorti » n'arrive pas à 00h00 pile mais vers **00h03**. Le passage horaire démarre à 00h01 (le journal le dit : exécution créée à 23:00:58Z), récupère les flux, attend la mise en ligne de la page (36 s cette nuit-là), puis notifie. S'il veut un jour 00h00 pile, il faudra un envoi séparé du passage horaire.
- **Les sources, pendant la nuit** (15 passages relus, de 20h02 le 18/11 à 08h02 le 19/11) : aucun passage en échec ; `rockstar-en` ok à chaque passage (302, 100 entrées) ; redirections Google News entre 17 et 20, sans tendance (20 hier à 08h01, 20 ce matin) ; cassées entre 0 et 8 ; décodages en échec entre 3 et 28. Les contrôles planifiés de 12h10 à 08h10 sont terminés ; ils n'ont rien modifié.
- **Onglet Rockstar** (PR N, #316) : Antoni a essayé le bouton de vue et le balayage sur son téléphone : « tout marche ».

### Panne du robot, 21/11/2026 (mon bug de la PR M) — 21/11/2026
- **Ce qui s'est passé** : le passage de 02h00 (Paris) a planté (`AttributeError: 'bool' object has no attribute 'get'`, `fetch_feeds.py`, `suivre_sources_muettes`). Antoni l'a signalé : « On est down ». L'alerte d'échec Discord est partie, le site répondait (200) mais plus rien n'était publié depuis 00h02.
- **Cause, la mienne** : dans la PR M (#315, 18/11) j'ai écrit `silence = SILENCE_NOCTURNE` dans `main()`. Mais `silence` y portait déjà le SUIVI DES SOURCES MUETTES (rendu par `suivre_sources_muettes`, publié sous `sources_silence`). Je l'ai écrasé par un booléen. Du 18/11 au 21/11 le robot a donc publié `sources_silence: false` (relu comme `{}` : les chronomètres des sources muettes repartaient de zéro à chaque passage, sans bruit), puis `true` quand la pause de nuit est revenue le 21/11 à 00h (Paris) ; le passage suivant a lu `true` et planté. Mesuré : une seule fois dans le journal (run 44840909307, étape « Récupérer et traiter les flux », 86 s).
- **Ce que j'ai manqué** : aucun contrôle ne regardait ce que `main()` écrit dans `sources_silence`, et un de mes contrôles de la PR M vérifiait même la ligne fautive (`silence = SILENCE_NOCTURNE`). Je l'ai écrit sans relire la variable que j'écrasais.
- **Correctif** : la pause de nuit s'appelle `SILENCE_NOCTURNE` partout (plus de variable intermédiaire) ; `lis_silence_precedent()` lit `sources_silence` comme une entrée non fiable (tout ce qui n'est pas un dictionnaire repart d'un suivi vide). Contrôles : `test_le_suivi_des_sources_muettes_reste_un_dictionnaire` (6 vérifications ; main() n'affecte `silence` qu'une fois, la clé publiée, les valeurs douteuses, le suivi ne plante plus avec `true`), et le contrôle fautif de la PR M réécrit pour vérifier la même intention sans la variable écrasée. README à 2409.
- **Dégâts à mesurer** : les alertes « source tombée » de ces trois jours ont pu être perdues ou retardées (chronomètres remis à zéro) ; non mesuré.

### Après la panne du 21/11 : mesure des alertes perdues et garde-fou des types — 21/11/2026
- **Mesure (lecture seule)** : j'ai rejoué `suivre_sources_muettes` et `incidents_termines` sur les 74 passages de `docs/feed-recent.json` du 18/11 07h au 21/11 02h (Paris), à partir de l'état d'avant le bug (18/11 09:02Z, 10 sources suivies). Résultat : **0** alerte « tombée » ou « retour » perdue (aucune source n'est restée muette 12 h d'affilée, sauf JeuxActu et Reddit, déjà alertées avant) ; **275** épisodes de panne clos non notés au journal des incidents (35 sources, médiane 2 h, plus long 8 h, aucun ≥ 12 h), dont **90** retenus par `incident_notable`. Les compteurs « n pannes / heures » par source de novembre sont donc sous-estimés de ces trois jours. Rien reconstitué à la main : ce serait écrire de l'historique de robot.
- **Pourquoi ce n'a pas été vu plus tôt** : le contrôle de données de l'époque lisait `d.get(cle) or []`, et `false` passait pour une liste vide. Mon bug était publié (`"sources_silence": false`) dès le premier passage après la PR M, le 18/11, et visible dans la CI de la PR #316 le jour même.
- **Garde-fou, choisi par Antoni** : `test_les_cles_publiees_ont_le_bon_type` (6 vérifications). Chaque clé de `docs/feed.json` et `feed-recent.json` a le bon type (`bool` exclu des nombres) ; `main()` n'écrit exactement que les clés dont le type est déclaré dans le test (une clé ajoutée sans type déclaré le fait échouer). README à 2417.
- **Le passage complet simulé** (`main()` de bout en bout, deux passages d'affilée) n'est pas fait : lourd et fragile, à chiffrer avant, si Antoni le veut.
- **Décision d'Antoni consignée** : le mode sans spoiler reste allumé, c'est lui qui décide quand l'enlever (`RESTE-A-FAIRE.md`, section 4).

### Réparation de la CI de main, rouge depuis la sortie — 21/11/2026
- **Constat** : depuis la fusion de la PR #317 (19/11, première fusion après la sortie), la suite navigateur de `main` était rouge : 14 échecs sur 2570, identiques avec ou sans mes PR (mesuré le 21/11 en rejouant la suite sur `main` seul). Je ne l'avais pas relue ce jour-là et je t'avais dit que tout était bon : omission de ma part. Les PR du 18/11 n'avaient pas le problème, la date n'était pas encore passée.
- **Quatre causes, quatre réparations (Antoni : « le jeu est déjà sorti »)** :
  1. `test_panneau_du_compteur` et `test_fenetre_du_compteur` tournaient à l'heure réelle et mesuraient un panneau « Avant la sortie » (dodos, barre de progression). Horloge figée au 12/11/2026 pour les vérifications d'avant-sortie, qu'on garde (le code d'avant-sortie reste dans l'app pour de futures sorties), et un bloc d'après-sortie qui mesure ce que l'app affiche vraiment (« Depuis la sortie », J+2, ni dodos ni barre, note « le 19/11/26 ») ; la fenêtre est aussi mesurée après la sortie (centrée, coins arrondis, rien ne déborde).
  2. La frise des jalons portait du texte à **11 px** (20 éléments à 320 et 390 px) : règle de 12 px minimum. Elle passe à 12 px, la ligne des repères de 14 à 15 px. Mesuré avec une horloge au 21/11 : texte non tronqué, étiquettes J+1, J+7, J+30 sans contact, rien ne déborde, l'en-tête grandit de 2 px (253 à 255). `sw.js` v141.
  3. « Carte NOUVEAU : cadre et badge roses » chargeait le vrai fil et marquait « nouvelles » ses deux premières cartes : quand elles sont des « Actu majeure » (bordure rouge fixe), le cadre mesuré est rouge. Reproduit à l'identique (`rgb(224, 79, 95)` et `rgb(179, 32, 46)`) avec une carte majeure en tête. Le contrôle fabrique maintenant ses articles : six ordinaires, un majeur en dernier.
  4. « Le titre d'un article LU reste lisible » (1,17:1) : un instrument faux, pour la cinquième fois dans ce dépôt. Une carte officielle ou RockstarMag a un fond transparent et un dégradé clair, lu comme `rgba(0,0,0,0)` donc comme du noir. Le contrôle regarde maintenant toutes les cartes lues et remonte à un fond opaque, un dégradé comptant pour son pire bord. Mesuré sur des cartes injectées de chaque type, en thème clair : 5,74:1 au pire. Il n'y a pas de défaut de contraste à corriger.
- **Résultat** : suite navigateur complète à 3 processus : 2647/2647 ; pipeline, sources et audit verts. Vu échouer sur le code d'avant : `test_fenetre_du_compteur` plante sur la barre absente, `test_panneau_du_compteur` plante sur le panneau, le cadre rouge de la carte NOUVEAU est reproduit, la frise donne 11 px.
- **Non vérifié** : le rendu sur le S26.
- **Cinquième cause, trouvée sur la CI de la PR #320 : le contrôle « vignette » (3 vérifications)** : il échouait sur certains passages de CI (PR #318 puis #320) et passait sur d'autres, sans qu'une ligne de l'app change. Cause prouvée, pas « un flake » : le contrôle marque une carte (`data-test-vignette`) puis clique ; si l'historique complet arrive entre les deux (mesuré sur la vraie page : de 300 à 16 870 articles), l'app redessine le fil, le marqueur disparaît et le clic ne trouve plus rien. Reproduit à l'identique (mêmes 3 vérifications, même adresse `big-n.fr`) en attendant la fin de l'historique avant le clic. Réparation : `rattrapageLance = true` avant le chargement, comme les autres contrôles du dossier ; vu passer 9/9. Les passages de CI verts de ce contrôle depuis le 06/10 étaient donc une course gagnée.

### Règles communes : trois changements — 21/11/2026

Bloc commun de `CLAUDE.md` mis à jour (décision d'Antoni) : deux règles en plus et une règle précisée, « Versions et API » (vérifier les
versions dans la doc officielle, signaler tout code déprécié) et « Contradiction » (signaler une demande qui contredit une
règle avant de l'appliquer) ; « Proposer d'abord » demande désormais un plan détaillé et des suggestions avant tout code, et un visuel (maquette HTML ou schéma ASCII) pour une fonctionnalité ou un design ; « les 8 dépôts » devient « tous les dépôts d'Antoni, existants et futurs », avec l'arrivée de game_timer.

### Règles communes : « Proposer d'abord » reformulée — 21/11/2026

Formulation d'Antoni : un plan détaillé (étapes, fichiers touchés, approche) et des suggestions d'amélioration avant tout changement, puis l'« ok » ; pour une fonctionnalité ou un design, proposer sans coder, avec questions et visuel (maquette HTML sans canvas ou schéma ASCII). Le bloc est identique dans tous les dépôts et dans le skill `regles-communes-depots`.

### Règles communes mises à jour — 21/11/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 98885d3), par la propagation automatique.

### Règles communes mises à jour — 21/11/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 400626b), par la propagation automatique.

### Règles communes mises à jour — 21/11/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 2005adb), par la propagation automatique.

### Polices servies par le site — 21/11/2026

Audit de la règle commune « Design » et de « rien qui piste » : la page importait JetBrains Mono et Inter de
fonts.googleapis.com (chaque ouverture appelait Google, mesuré dans le navigateur de test : une feuille et deux fichiers de
fonts.gstatic.com) et, hors ligne, retombait sur les polices du système. Elles sont désormais dans `docs/fonts/` : fichiers
variables Fontsource 5.3.0, jeu « latin » (celui que Google servait), Inter 48 256 o et JetBrains Mono 40 404 o, licence
OFL dans `docs/fonts/OFL.txt`. Le service worker (cache v142) les précache sans bloquer son installation et les sert depuis
le cache ; la police du compteur est préchargée (avec `crossorigin`, sans quoi le préchargement est jeté et refait). Choix
d'Antoni pour le cache hors ligne et le préchargement.

Contrôles ajoutés, chacun vu en échec sur l'ancien code : `test_pipeline.py` (aucune ressource d'un autre site dans
`docs/*.html`, les deux `@font-face` et leurs fichiers, le précache, la licence, le préchargement) ; dans le navigateur, trois
cas de polices du service worker et une ouverture réelle qui ne doit appeler aucun autre site et charger les deux polices.

### Version PC — 24/11/2026

Demande d'Antoni : « faire une version PC du site ». Proposé d'abord (règle commune) : dix idées en schémas, puis la
n° 1, « deux colonnes, menu à gauche, fil au centre », en maquette à l'échelle réelle (1280 px, 1920 px, téléphone) ;
validée avec ses réponses : panneau de droite avec compteur, frise, état du robot et dernières actus majeures ; raccourcis
`o`, `f`, `l`, `/` et `1` à `5` (pas de `j`/`k`) ; seuil à mesurer.

Mesuré avant de coder, sur l'ancien code à 1280 et 1920 px : le site était une colonne de 640 px centrée, l'en-tête
(255 px de haut) y occupait le haut du fil et la barre du bas s'étirait sur toute la largeur. Le bloc « bilan du robot »
(`#runLine`) était déjà dans l'en-tête : le panneau n'a eu à gagner qu'une liste, les trois dernières actus majeures.

Fait dans `docs/index.html` (un seul bloc CSS `@media (min-width:1100px)`, un panneau, deux fonctions JS) : grille à deux
colonnes (fil 640 px, panneau 300 px) centrée à droite du rail de 84 px ; le rail est la barre du bas passée en
`position:fixed` vertical ; l'en-tête devient le panneau, collé à 24 px du haut ; la barre du haut réduite et le fondu du
bas disparaissent ; la languette « Reprendre » et le toast se recentrent sur le fil. Seuil 1100 px : mesuré, c'est la
plus petite largeur où rail (84), fil (640) et panneau (300) tiennent avec leurs gouttières sans rien recouvrir
(rail 0–84, fil 110–750, panneau 774–1074 pour 1100). Le panneau lit la même liste que le fil (`lastItems`), juge avec le
même `estMajeur`, écarte les articles masqués par le mode sans spoiler (le panneau est toujours à l'écran sur PC) et les
liens douteux (`safeUrl`). Les raccourcis agissent sur la carte sous le pointeur (identifiant retenu, pas l'élément :
marquer lu refait tout le fil) ou au focus ; ignorés dans un champ, sous un panneau ouvert, avec Ctrl/Alt/Méta.
`docs/sw.js` : cache v142 → v143.

Contrôle : `test_version_pc` (36 contrôles), vu échouer sur l'ancien code (23 échecs, 13 passent parce qu'ils décrivent
des propriétés que l'ancienne page tenait aussi : rien ne déborde, le toast est centré). Erreur de départ corrigée en
route : mon premier essai d'un contrôle de `o` ciblait la quatrième carte, qui était justement celle au lien
`javascript:` ; l'appli refusait de l'ouvrir, et c'était le bon comportement. Le contrôle choisit maintenant une carte au
lien sûr et vérifie à part que le lien douteux n'ouvre rien. Non mesuré ici : le rendu sur l'écran Windows d'Antoni (voir RESTE-A-FAIRE 5 ter). « Stats » et « Réglages » gardent
leur colonne de 640 px à 1280 px (mesuré : 640 px de large, rien ne déborde).

### Téléphone en paysage : la disposition PC — 24/11/2026

Demande d'Antoni : « si sur mobile je passe en mode paysage ça m'affiche la version PC ». Proposé d'abord (visuel et
mesures), puis choix d'Antoni : garder « Dernières actus majeures » dans le panneau, avec défilement. Prévu comme une PR
à part (règle « une PR, un sujet »), après la #328.

Mesuré sur une simulation à 915 × 412 (taille simulée d'un téléphone en paysage, pas mesurée sur le S26) : avec la
disposition d'avant, l'en-tête (253 px) faisait commencer le premier article à 287 px sur 412 ; avec la disposition PC,
le fil commence à 24 px. Le panneau (506 px de contenu pour 362 visibles) défile en lui-même.

Fait : la règle de la disposition PC s'applique aussi à `(min-width:800px) and (orientation:landscape)`, avec des jetons
plus étroits de 800 à 1099 px (rail 72, fil 440, panneau 280, gouttière 16) ; l'encoche est prise en compte
(`safe-area-inset-left` sur le rail, le rembourrage du corps et le recentrage du toast et de la languette). En portrait,
rien ne change. Une fenêtre de bureau de 800 à 1099 px en paysage prend la même disposition. `docs/sw.js` : cache v144.

Contrôle : `test_version_pc` passe de 36 à 58 contrôles (1099 × 1400 en portrait et 799 × 360 restent en disposition
téléphone ; 800 × 360 et 915 × 412 au doigt : rien ne déborde, le panneau défile et sa dernière actu est atteignable, les
boutons du rail font 64 px). Vu échouer sur l'ancien code : 12 échecs sur 58. Non mesuré : l'écran du S26 en paysage (la
taille 915 × 412 est une simulation) et l'encoche réelle (`env(safe-area-inset-left)` vaut 0 dans le navigateur de test).

### Le paysage n'arrivait pas jusqu'à la page : manifeste verrouillé en portrait — 24/11/2026

Antoni, après la fusion de la #329 : « quand je mets mon téléphone en mode paysage ça change pas ». Cause trouvée en lisant
`docs/manifest.json` : `"orientation": "portrait"`. Installée sur l'écran d'accueil, l'app est verrouillée en portrait par
Android, et la règle `(min-width:800px) and (orientation:landscape)` n'a donc jamais eu l'occasion de s'appliquer. Mon erreur :
j'avais testé la taille de l'écran (915 × 412 simulée) et pas le verrou, que le navigateur de test ne simule pas ; j'aurais dû
lire le manifeste en proposant la fonction. Personne n'avait écrit pourquoi le portrait était imposé (rien dans README,
JOURNAL ni les tests).

Corrigé : `"orientation": "any"`. Deux contrôles dans `test_pipeline.py` (2427 → 2429 vérifications) : le manifeste ne verrouille
pas le portrait, et la page a bien la règle du paysage qu'il doit laisser passer ; vus échouer sur l'ancien manifeste. Cache
`docs/sw.js` v145. Non vérifié ici : Android ne relit le manifeste d'une application installée qu'à sa mise à jour de WebAPK
(un jour ou plus) ; le plus sûr est de désinstaller et de réinstaller l'app. Dans un onglet Chrome, la rotation marche déjà.

### Le panneau de droite ne lance plus l'actualisation — 24/11/2026

Antoni, après avoir réinstallé l'app (le paysage marche) : en faisant défiler le bloc de droite, avec le compteur, ça lance
l'actualisation de la page ; « il faudrait peut-être séparer les deux éléments ».

Cause, lue dans `surTouchStart` : le tirage pour actualiser part dès que la PAGE est en haut (`window.scrollY <= 0`), sans regarder
si le doigt est dans une zone qui défile en elle-même ; et le geste appelle `preventDefault()`, ce qui coupait en plus le
défilement du panneau. Reproduit avant de corriger, avec de vrais gestes tactiles à 915 × 412 : sur l'ancien code, un doigt vers le
bas dans le panneau ouvre la zone à 70 px, lance une actualisation, annule 13 mouvements du doigt et le panneau ne bouge pas
(94 → 94 px).

Corrigé sans séparer les deux éléments : le tirage ne démarre plus quand le doigt est dans une zone qui défile vraiment en hauteur
(`dansZoneDefilante` : `overflow-y` auto ou scroll ET `scrollHeight` plus grand que `clientHeight`). En portrait l'en-tête n'est pas
une zone défilante : le tirage y marche comme avant (mesuré : zone de 80 px, une actualisation). Le bouton ↻ du panneau reste
l'autre moyen d'actualiser. Cache `docs/sw.js` v146.

Erreur de parcours, rattrapée par le contrôle témoin avant la fusion : ma première version de la garde regardait seulement
`overflow-y`, et la rangée d'onglets (en `overflow:auto` pour son défilement horizontal) comptait alors comme une zone défilante :
tirer depuis elle n'actualisait plus. Le test du fil l'a montré (zone 0 px) ; la garde exige maintenant que la zone défile en hauteur.

Contrôle : `test_tirage_pas_dans_le_panneau` (7), vu échouer sur l'ancien code (2 échecs, ceux ci-dessus). Non vérifié : le S26 réel
(les gestes du test sont des gestes tactiles simulés).

### Paysage : le rail et la languette « Reprendre » — 24/11/2026

Antoni a demandé de vérifier le mode paysage visuellement (« tout est bon, il y a pas des trucs cassés ? »). Passé en revue
par captures à 915 × 412, tactile, dans les deux thèmes : fil, défilé, Actu majeure, chronologie Rockstar, toast, filtres,
compteur, stats, réglages. Aucun débordement (scrollWidth 915 pour 915, aucun élément au-delà de la droite), aucune erreur
JavaScript. Deux défauts que les 36 contrôles de disposition, verts, ne voyaient pas :

- **Le rail était trop étroit en paysage** : le libellé « Réglages » fait 57,6 px à 12 px et son bouton 55 px (rail de 72 px) :
  2,6 px de dépassement. Les captures du téléphone d'Antoni le montrent aussi (le fond du bouton plus étroit que le mot). Le
  rail passe à 80 px en paysage (bouton de 63 px) ; en PC, 84 px, le libellé tenait déjà.
- **La languette « Reprendre » flottait** à 16 px du bas, recouvrant le bouton d'une carte : elle était conçue pour être posée sur la
  barre du bas, qui n'existe plus avec le rail. Elle touche maintenant le bas de l'écran, centrée sur le fil. Le toast garde ses 16 px.

Mon erreur : les contrôles mesuraient des boîtes (largeurs, recouvrements, tuiles) et jamais le texte à l'intérieur ; la
planche l'a vu en deux minutes. Deux contrôles ajoutés à `test_version_pc` (58 → 68 contrôles) : chaque libellé du rail tient dans
son bouton, la languette touche le bas de l'écran et reste centrée sur le fil ; 7 échecs sur l'ancien code. Cache v147.

### Les onglets des réglages en carte — 24/11/2026

Antoni, sur ses captures en portrait et en paysage : « le truc en haut avec Apparence et tout ça, je trouve que c'est moche ». Mesuré
sur le vrai site : la barre était un rectangle plein de la couleur du fond (`rgb(244, 247, 250)`), de 71 px de haut, aux angles droits,
et les quatre onglets touchaient ses bords (marge 0 à gauche comme à droite : « Données » collait à droite) ; sur la photo de fond, c'était
une bande plate au milieu de cartes arrondies. Proposé en trois formes sur planche (A : une carte, B : pastilles flottantes, C : texte
souligné) ; Antoni a choisi A.

Fait : la barre prend la forme des autres cartes (angles `--r-md`, filet, ombre), reste PLEINE (`--bg-panel-plein`) parce qu'elle est
collée et que la page défile dessous, avec 6 px de marge autour des onglets ; les onglets inactifs n'ont plus de cadre, seul l'actif est
rempli. Les contraintes existantes sont gardées (`position:sticky; top:0`, collée à 52 px sous la ligne réduite en portrait) ; sur PC et en
paysage, où la ligne réduite n'existe plus, elle se colle à 8 px du haut. Cache v148.

Contrôle : `test_onglets_reglages_en_carte` (12, trois largeurs), vu échouer sur l'ancien code. Repéré en route et NON corrigé ici (un sujet
par PR) : l'aperçu « Couleurs » des réglages recopie l'en-tête, donc il montre en PC un titre « Dernières actus majeures » vide, et un
identifiant en double (`panneauMajeursListe`), à cause du panneau ajouté le 24/11 ; à corriger dans une PR à part.

### L'aperçu « Couleurs » ne recopie plus le bloc des actus majeures — 24/11/2026

Repéré en regardant la planche des onglets des réglages à 1280 px : l'aperçu « Couleurs » recopie l'en-tête (`construitMaquette`, `copie("header.console")`),
donc il recopiait aussi le bloc « Dernières actus majeures » ajouté le même jour pour la disposition PC, et montrait un titre vide.

Correction d'une erreur de ma part : l'entrée précédente (« Les onglets des réglages en carte ») et la description de la PR #333 parlaient aussi
d'« un identifiant en double (`panneauMajeursListe`) ». C'était faux : `construitMaquette` retire déjà tous les `id` de ses copies. Le contrôle le
prouve (0 identifiant dans l'aperçu, avant comme après). Je l'avais écrit sans le vérifier dans le code.

Corrigé : `.panneau-majeurs` rejoint `.frise-jalons` et `.compteur-sous` parmi ce que l'aperçu retire. Contrôle dans `test_version_pc` (68 → 69 :
l'aperçu recopie bien l'en-tête, sans le bloc, sans aucun identifiant), vu échouer sur l'ancien code (le bloc est recopié, titre compris). Cache v149.

### L'aperçu « Couleurs » : sa barre du bas ne s'empile plus à la verticale — 24/11/2026

Repéré sur la planche de Stats et de Réglages à 1920 px : dans l'aperçu « Couleurs » des réglages, la barre du bas copiée (Fil, Stats, Réglages)
s'empilait à la verticale. Cause : ma règle du rail de la disposition PC visait `.barre-bas`, et l'aperçu en recopie une avec la même classe ;
il dessine pourtant le téléphone, dont la barre est horizontale. Corrigé : les règles du rail visent `body > .barre-bas`, c'est-à-dire la seule vraie
barre. Contrôle dans `test_version_pc` (69 → 70 : la barre copiée reste horizontale, plus large que haute), vu échouer sur l'ancien code. Cache v150.

### Stats sur PC et en paysage : le panneau reste affiché — 24/11/2026

Demande d'Antoni (planche « Stats et Réglages en PC et en paysage », forme A choisie). Mesuré avant de coder, sur l'ancien code à 1280 px : dans Stats, l'en-tête
était masqué (`body.vue-stats header.console{display:none}`, voulu sur téléphone où la ligne réduite du haut prend le relais) ; la colonne de droite de la
grille restait vide et le contenu, calé à gauche, allait de 200 à 840 px : pas centré, avec 64 px de décalage du haut (`padding-top` du `.wrap`).

Corrigé dans le bloc de la disposition PC : l'en-tête reste affiché (`display:flex`) et le décalage du haut est annulé dans Stats. La grille est celle du fil : le contenu et le
panneau tiennent la même place d'une vue à l'autre (mesuré aux cinq largeurs : 96 contre 96, 130 contre 130, 110 contre 110, 200 contre 200, 520 contre 520). Le téléphone en
portrait est inchangé. Cache v151.

Contrôles ajoutés à `test_version_pc` (70 → 80, deux par largeur, cinq largeurs) : le panneau reste affiché dans Stats, dans l'écran, ses tuiles dans leur cadre ; la grille ne bouge pas
d'une vue à l'autre. Vus échouer sur l'ancien code (10 échecs : panneau à `none`, 0 px, décalage de 64 px).

Erreur de ma part, vue en CI sur la PR (« Contrôles rendus » rouge, alors que la suite locale était verte, 2754/2754) : `test_version_pc` injecte ses propres articles, et le
chargement du vrai fil, arrivé plus tard en CI, les remplaçait. Le panneau listait alors un vrai article (« GTA 6 : 39 millions de joueurs sur PS5… ») et une carte cherchée
par le test n'existait plus (« Cannot read properties of undefined (reading 'id') »). C'est le piège que CLAUDE.md décrit (les tests lisent le vrai fil) et que le nouveau
contrôle de Stats, plus long, a rendu visible. Reproduit avant de corriger : `checkFromBackend()` après l'injection fait passer `lastItems` de 1 à 300 articles ; le test bloque
maintenant le chargement du fil et des archives (deux routes), et `lastItems` reste à 1. 80/80, deux fois de suite.

### Réglages en PC et en paysage : menu à gauche, aperçu à droite — 24/11/2026

Choix d'Antoni (maquette, puis « aussi en paysage sur téléphone ») : dès 1100 px, et dès 800 px en paysage, les Réglages passent en trois colonnes : le menu des rubriques en colonne verticale
(180 px en PC avec icône et mot côte à côte, 84 px en paysage), les réglages au centre (560 px au plus : la page est plafonnée, sinon à 1920 px les cartes s'étiraient), et l'aperçu en direct
à droite (300 px en PC, 224 px en paysage), collé en haut. L'aperçu des couleurs est un seul élément, déplacé par script entre son groupe (portrait) et `#apercuDirect` (colonne de droite)
quand la fenêtre change de taille ; il se reconstruit après le déplacement, car sa taille dépend de la largeur de son conteneur. Il reste donc visible dans les quatre rubriques.
Mesuré : 1280 → menu 180, contenu 560, aperçu 300 ; 915 et 800 en paysage → menu 84, contenu 463 et 348, aperçu 224 ; aucun débordement horizontal ; portrait inchangé. Cache v152.

Contrôle ajouté, `test_reglages_menu_et_apercu_pc` (89 vérifications : sept largeurs, quatre rubriques, aperçu qui suit un réglage en direct, aperçu qui change de colonne avec la fenêtre,
portrait inchangé). Vu échouer sur l'ancien code (l'aperçu absent de la colonne, menu en barre, réglage non suivi).

### Polices servies par le site : vérifiées sur le S26 — 24/11/2026

Antoni a vérifié sur le S26 : chiffres du compte à rebours en JetBrains Mono, reste de la page en Inter, comme avant, et
les mêmes polices en mode avion. La section « 5 bis » de `RESTE-A-FAIRE.md` est close.

### Réglages en paysage : libellés du menu coupés et vide en haut — 24/11/2026

Antoni, sur le S26 couché : « il y a des bugs dans les paramètres ». Reproduit à 915 × 412 et 800 × 360 (planche + capture agrandie 3×). Deux défauts, tous deux de mon lot précédent :
1. Les libellés du menu (« Apparence », « Filtres », « Sources », « Données ») étaient coupés en bas. Cause : les onglets gardaient `flex:1 1 0` de la rangée du téléphone ; dans la colonne ils
   étaient écrasés à 48 px et le libellé, rétréci à 10 px de haut avec `overflow:hidden`, perdait le bas de ses lettres (mesuré : 10 px pour 15,6 px de texte). Maintenant `flex:none` : onglets de 54 px.
2. 64 px de marge au-dessus de la page, réservés à la barre fixe du téléphone, qui n'existe plus dans la disposition PC : 85 px de vide avant le titre, et le menu sortait de l'écran
   couché de 360 px (« Données » coupé). Maintenant 8 px ; le bas du menu est à 325 px sur 360.
Pourquoi mes contrôles ne l'avaient pas vu : ils mesuraient les boîtes des onglets, pas le texte dedans (le piège « on mesure la boîte, pas le texte » déjà noté pour le rail). Contrôle ajouté à
`test_reglages_menu_et_apercu_pc` (89 → 129) : aucun libellé du menu n'a `scrollHeight` > `clientHeight`, et le bas du menu reste dans l'écran. Le premier est vu échouer sur l'ancien code
(4 libellés coupés à chacune des largeurs paysage, 8 échecs) ; le second passe aussi sur l'ancien code, il ne prouve donc que l'absence de régression. Cache v153.

### Couleurs en jetons — 24/11/2026

Audit de la règle commune « Design » (couleurs par jetons, jamais en dur). L'audit du 21/11 annonçait une quinzaine de couleurs
écrites dans les règles ; le contrôle écrit pour ce lot en a trouvé **51** : neuf étiquettes pleines et leur texte blanc, le badge
« OFFICIEL », la pulsation du compte à rebours, six ombres, le voile des feuilles, les chiffres du cycle et leurs halos, l'éclair
de la fête, le noir de l'écran final et de la maquette, les jauges des Stats (avec leur variante claire), la pastille d'échec du
robot, le fond teinté « chaud » et le fond des photos. Elles deviennent des jetons (`--tag-*`, `--sur-tag`, `--badge-officiel`,
`--pulse-rouge*`, `--ombre-*`, `--voile`, `--chiffre-*`, `--halo-*`, `--noir-fixe`, `--jauge-*`, `--run-echec`, `--rouge-chaud`,
`--photo-base`…), **mêmes valeurs** ; les jauges claires passent d'une règle à part à un jeton redéfini par le thème clair.
Contrôle `test_aucune_couleur_en_dur_dans_la_page` : il lit les déclarations (pas les sélecteurs : `#feed` n'est pas une
couleur) et écarte trois cas, raison écrite : les jetons, la valeur initiale d'un `@property` (CSS l'exige littérale), les
masques (`#000` n'y est qu'une opacité). Vu échouer sur l'ancien code (51 relevés). Trois contrôles existants lisaient les
couleurs littérales (badge, jauges, paires fixes) : ils lisent désormais la règle et la valeur du jeton ; celui des paires
fixes exige 10 paires au lieu de 2 et mesure les mêmes ratios (4,70 à 10,48:1). `docs/sw.js` : v153 → v154 (main était passé en v153 entre-temps, #339).

### Messages d'erreur : dire quoi faire — 24/11/2026

Revue de la règle commune « Design » (un message d'erreur dit ce qui s'est passé et comment corriger). Les sept raisons d'un
import refusé (« Ce fichier n'est pas du JSON lisible. »…), les deux toasts « le stockage de l'appareil a refusé l'écriture »
et l'échec d'enregistrement du jeton constataient sans dire quoi faire. Ils prennent la forme « constat : action » (« choisis
le fichier créé par « Exporter » de GTA6 Watch. », « libère de la place, puis réessaie. » ; une sauvegarde plus récente :
recharger la page). Les « indisponible » qui portent un bouton « Réessayer » et le journal (outil technique) restent tels
quels. Contrôle `test_les_messages_derreur_disent_quoi_faire` (vu échouer sur les anciens textes). Repéré, non corrigé :
`sauveReglages` ne montre pas son échec à l'écran (noté dans `RESTE-A-FAIRE.md`). `docs/sw.js` : v154 → v155.

### Un réglage refusé par le stockage se voit — 25/11/2026

Repéré pendant la revue des messages d'erreur. `storageSet()` ne lève jamais d'erreur, il rend `false` : les **dix** écritures
des réglages l'entouraient d'un `try/catch` qui ne se déclenchait donc jamais, y compris les deux qui prévoyaient un toast (vue
Rockstar, photo de fond) ; l'import d'une sauvegarde et la remise à zéro écrivaient sans regarder le résultat. Un stockage
plein faisait perdre les réglages au rechargement sans rien dire (règle commune « Robustesse »). Les douze passent désormais
par `sauveReglages()`, qui teste le retour et montre « Réglage non enregistré… : libère de la place, puis réessaie. » une
fois tant que le stockage reste plein ; un enregistrement réussi réarme le signal (drapeau porté par la fonction, hissée :
pas de `let` lu avant sa déclaration). Contrôle navigateur `test_reglage_non_enregistre_se_voit` (stockage plein simulé :
vu échouer sur l'ancien code, 1/3) ; `test_pipeline` vérifie que les réglages ne s'écrivent plus qu'à cet endroit.
`docs/sw.js` : v155 → v156.

### Règles communes mises à jour — 25/11/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 864f26d), par la propagation automatique.

### Mention « Fait par AntoniMan31/Claude Code » et version — 25/11/2026

Règle commune « Interface » écrite le même jour (choix d'Antoni). Le groupe « À propos » de l'onglet Données porte
« Fait par AntoniMan31/Claude Code · version a1b2c3d du 25/11/2026 ». Le site est publié depuis `main` sans étape de build :
rien ne peut écrire le commit dans la page à la mise en ligne. Choix d'Antoni : la page demande à l'API publique de GitHub le
dernier commit de `docs/index.html`, sans jeton, une seule fois, à l'ouverture de l'onglet Données (le robot, qui pousse toutes
les heures, ne touche pas ce fichier). La date est celle de ce commit, en heure de Paris ; la réponse est filtrée (un
identifiant hexadécimal, une date) ; hors ligne ou en erreur : « version inconnue ». Le nom du cache du service worker passe à v157. Contrôle
`test_mention_et_version` (fuseau du navigateur à New York pour prouver l'heure de Paris, jeton présent qui ne doit pas
partir, réponse en erreur) : vu échouer avant le code (4 échecs sur 6). Suites : pipeline 2437/2437, sources synchronisées,
audit sans erreur, navigateur 2892/2892 (`--workers 3`).
Vu sur la capture d'écran : la ligne collait au bouton « Informations » ; même écart que sous la marque (10 px), contrôles
de mise en page et de contraste rejoués (77/77).

### Signature : logo AM.31 aux couleurs de l'appli — 25/11/2026

Suite de la mention du même jour (choix d'Antoni : variante C d'une maquette, texte centré). Le groupe « À propos » des Données porte,
sous la marque, le logo AM.31 (34 px de haut), « Fait par AntoniMan31/Claude Code » (le nom à l'accent) et « version a1b2c3d ·
jj/mm/aaaa » en petit. Le logo est en trois calques (contour, remplissage, reflets) que le CSS colore avec `--accent`, mêlé de noir ou de
blanc : il suit donc le cycle de couleurs par onglet et le thème. Les masques sont intégrés à la page comme le logo VI (une page, aucun
fichier de plus, hors ligne garanti) : 25 083 octets de plus, 713 314 → 738 397. Un double appui (vrai bouton de 48 px, `appuiLogoAm31`) alterne l'accent et
le bleu d'origine (`--logo-contour`, `--logo-remplissage`) ; rien n'est mémorisé, pas de lien GitHub (choix d'Antoni). Le double appui se
compte à la main (deux appuis de moins de 350 ms) : `dblclick` n'existe pas au clavier. `ligneVersion` devient `versionTexte`. Le nom du
cache du service worker passe à v158. Contrôle `test_mention_et_version` (22 contrôles) vu échouer avant le code (6 échecs, plus 2 pour
le titre). Le groupe « Version de l'app » des Réglages, qui ne contenait que « Recharger l'app », devient « Application » : la version est
dans « À propos » (choix d'Antoni). Le rayon du logo passe par l'échelle (`--r-md`, un contrôle du pipeline refusait 12 px en dur).

### Règles communes mises à jour — 25/11/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 8e4cde6), par la propagation automatique.

### Décodage Google News : le robot note la raison des échecs — 02/12/2026

Antoni : « pourquoi j'ai toujours des décodages Google News qui plantent à chaque mise à jour ? » (l'app affiche « N décodages Google News en échec », lue dans `decode_failures`). Mesuré sur les 12 derniers
passages (journaux du robot) : 95 à 187 liens à décoder par passage, 22 à 53 échecs, sauf un passage de 4 h à 1 échec sur 187 ; 2 à 13 lignes « 429 ». Aucun article perdu : un échec laisse le lien
sur `news.google.com`, retenté au passage suivant ; il en reste 10 sur 12 000 dans le fil. Depuis le conteneur, 1 lien sur 20 échoue (page 200 sans signature, aucun 429) : l'écart avec le robot
(un sur trois) pointe vers une limitation de l'adresse de GitHub, non démontrée. Les lignes « échec : not well-formed » du journal ne sont pas des décodages : ce sont des flux RSS au XML cassé.

Angle mort trouvé : googlenewsdecoder 0.2.2 rend le même message (« Failed to fetch data attributes ») pour un 429, un 5xx et une page sans signature, et le robot ne gardait rien. Changement : `decode_google_news_link`
passe par `GoogleDecoder` avec un crochet qui note les codes HTTP, et `cause_echec_decodage` classe chaque échec (`429`, `http_5xx`, `http_4xx`, `sans_signature`, `reseau`, `lien_invalide`, `autre`). Les nombres sont dans le journal
du passage et dans la nouvelle clé `decode_causes` de `feed.json`. Le comportement ne change pas : même lien rendu, mêmes pauses. Les raisons comptent aussi les décodages isolés (hors pré-décodage), donc leur somme
peut dépasser `decode_failures`.

Contrôle : `test_les_echecs_de_decodage_disent_pourquoi` (11 vérifications, sans réseau : faux décodeur, 429, 5xx, sans signature, exception). Vu échouer sur l'ancien code (`cause_echec_decodage` absent). Le contrôle du schéma de
`feed.json` tolère l'absence de `decode_causes` (« PAS_ENCORE_PUBLIEES ») : le robot écrit les fichiers `feed*.json`, la clé n'y entre qu'à son prochain passage ; à retirer ensuite (RESTE-A-FAIRE). Vérifié à la main sur 4 vrais liens :
le crochet n'altère pas le décodage (4 sur 4 résolus, aucune cause notée).

### Décodage Google News : deux fils au lieu de quatre, un 429 retenté une fois — 03/12/2026

Suite du lot du 02/12 : la raison des échecs est maintenant publiée (`decode_causes`). Sur les trois passages de 15 h, 16 h et 17 h (Paris) : 33, 36 et 37 échecs, **tous des 429** (aucune page sans
signature, aucune erreur réseau). Choix d'Antoni (« Go pour tout jusqu'à fusion ») : `DECODE_WORKERS` de 4 à 2, et une seule seconde tentative après une pause de 5 s pour les seuls 429, prise sous
le plafond global pour qu'aucun autre fil n'envoie de requête pendant l'attente. Les autres causes ne sont pas retentées. Coût : les passages durent 57 à 87 s (mesuré sur les trois derniers) pour un
plafond de 45 min ; deux fils au lieu de quatre rallongent la phase de décodage, la pause ajoute au plus quelques minutes si tous les liens étaient en 429, ce qui n'est pas le cas.

Limite dite à Antoni : rien ne garantit que deux fils suffisent, et le robot interroge aussi les pages des liens Google pour leurs miniatures (« og:image », déjà vues en 429), charge non touchée ici.
Effet à mesurer sur les passages suivants, contre 33 à 37 échecs (RESTE-A-FAIRE, 5 septies).

Contrôles : `test_un_429_est_retente_une_fois_et_le_debit_est_reduit` (8 vérifications, faux décodeur sans réseau : 429 puis succès, deux 429, page sans signature, 5xx, lien invalide, succès direct ; deux fils ;
pause prévue). Le contrôle du schéma de `feed.json` redevient strict : la tolérance temporaire de `decode_causes` est retirée, la clé étant publiée depuis 15 h le 02/12.

### Vérification des règles communes : écart noté sur l'heure de Paris — 03/12/2026

Antoni a demandé de vérifier le respect des règles communes (bloc mis à jour le 25/11). Conformes : `CLAUDE.md` identique à `main`, identité de commit, aucun secret ni `.env` suivi, aucune ressource tierce, pas d'emoji comme icône,
mention « Fait par AntoniMan31/Claude Code » et version présentes, tests de contraste, de zones tactiles, de couleurs en dur, d'icônes et de messages d'erreur présents, format des titres du JOURNAL respecté depuis le 16/11.
Deux écarts : (1) des heures affichées par l'app suivent le fuseau de l'appareil au lieu d'`Europe/Paris` (voir RESTE-A-FAIRE, 5 octies) ; choix d'Antoni : on laisse, son téléphone étant en France. (2) Les PR #338, #339, #351 et #352 ont été ouvertes
« prêtes » au lieu de brouillon (fusionnées sur son « go », sans effet) : désormais brouillon à l'ouverture, « prête » juste avant la fusion. Non vérifié : couverture complète de « animations coupées » et de « focus visible ».

### Règles communes mises à jour — 03/12/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 456a10f), par la propagation automatique.

### Audit UI/UX, lot A : zones tactiles des cases à cocher et du « ? » — 03/12/2026

Audit demandé par Antoni (standards Material 3, Android et web.dev), lot A accepté. **Erreur de ma part dans l'audit** : j'avais écrit que `.sources-btn` et `.aide` avaient une zone d'environ 32 px, mesurée avec `elementFromPoint` ;
la sonde s'arrêtait au premier voisin et sous-estimait. Remesuré avec la géométrie des pseudo-éléments (la méthode du dépôt) : `.sources-btn`, `.densite-btn` 34 × 46, `.aide` 34 × 46, bouton ↻ 46 × 46. Le vrai défaut, trouvé par de vrais appuis
à 390 px : les cases à cocher de Réglages (13 px, libellé de 16 px de haut) ne basculaient pas pour un appui à 16 px au-dessus de la case.

Corrigé : (1) la ligne d'une case est entièrement tactile (le libellé porte un `::after` sur toute la ligne) et fait 48 px de haut sur écran tactile (`pointer:coarse`), sans pseudo-élément qui déborderait sur la ligne voisine (8 px d'écart) ;
(2) la zone du « ? » passe à 48 × 48 : le bloc de référence d'un pseudo-élément est l'intérieur de la bordure (22 px et non 24), l'ancien commentaire annonçait 48 pour 46 réels. Cache v159.

**Non corrigé, dit à Antoni** : `.sources-btn` et `.densite-btn` (34 × 46), côte à côte à 8 px : porter leur largeur à 48 px ferait se chevaucher leurs zones ; il faudrait écarter les deux boutons (changement de mise en page, à proposer).
`.icon-btn` fait 46 × 46 (le bloc de référence est aussi l'intérieur de la bordure, 32 px et non 34 : `inset:-7px` donne 46 et non 48).

Contrôle ajouté : `test_cases_a_cocher_et_aide_zone_tactile` (36 vérifications, appuis tactiles réels à 390 × 844 et 915 × 412 : sur la case, 22 px au-dessus, sur le libellé 22 px en dessous ; ligne d'au moins 48 px ;
zone du « ? » de 48 × 48). Vu échouer sur l'ancien code (26 échecs).

### Audit UI/UX, lot B : lien d'évitement et nom du champ de recherche — 03/12/2026

Lot B accepté par Antoni. **Deuxième erreur de mon audit** : j'avais écrit que le fil passait de `h1` à `h3` sans `h2`. Faux : les trois `h3` que ma sonde voyait étaient ceux de l'aperçu des couleurs (la maquette, copie du fil) ; le fil de la page
n'était pas chargé dans le conteneur (le proxy bloque github.io). Le code est correct : `h1` de la marque, `h2.day-label` par jour, `h3.card-title` par article. Le changement « titres de cartes en h2 » est donc retiré du lot.

Fait : (1) le champ de recherche porte `aria-label="Filtrer le fil par mot-clé"`, `inputmode="search"`, `enterkeyhint="search"`, `autocomplete="off"` (il n'avait qu'un `placeholder`) ; il reste `type="text"` : `type="search"` aurait ajouté la croix native du navigateur à côté
de celle de l'app ; (2) un lien « Aller au contenu », premier arrêt du Tab, hors écran tant qu'il n'a pas le focus, 48 px de haut au focus, qui envoie le focus sur `main` (qui devient `id="contenu" tabindex="-1"`). Un gestionnaire plutôt qu'une ancre `#contenu` : le fragment
d'adresse ne doit pas bouger dans une appli installée. Cache v160.

Contrôle repris : `test_structure_et_annonces` cherchait la chaîne exacte `<main>` ; il cherche maintenant l'ouverture avec ou sans attributs (même exigence : un seul repère `main`). Contrôle ajouté : `test_lien_d_evitement_et_noms_accessibles` (20 vérifications :
vrai Tab puis Entrée à 390 × 844 et 1280 × 720, lien hors écran puis visible et de 48 px, nom du champ, aucun contrôle sans nom accessible sur le fil et les quatre rubriques de Réglages). Vu échouer sur l'ancien code (12 échecs). Première version de la sonde de noms
fausse sur les boutons repliés (`innerText` vide) : elle lit aussi `textContent`.

### Audit UI/UX, lot D : identifiant, langue et catégories du manifeste — 03/12/2026

Lot D accepté par Antoni. **Troisième erreur de mon audit, rattrapée avant de coder** : j'avais proposé `"id": "./index.html"` en disant qu'il « garde l'identité actuelle, car c'est l'identifiant par défaut ». Lu dans la doc MDN (Web app manifest › id) : un `id` relatif est
résolu par rapport à l'ORIGINE de `start_url`, pas à son dossier. `"./index.html"` aurait donné https://antoniman31.github.io/index.html au lieu de https://antoniman31.github.io/gta6-backend/index.html : un autre identifiant, donc une autre appli aux yeux du navigateur,
et l'app déjà installée sur le S26 aurait été traitée comme une inconnue. Écrit : `"id": "/gta6-backend/index.html"`, qui redonne exactement l'adresse de `start_url` (l'identifiant par défaut), plus `"lang": "fr"` et `"categories": ["news", "games"]`.
Les `screenshots` et les `shortcuts` ne sont pas ajoutés (captures à fournir par Antoni ; raccourcis non demandés).

Contrôle ajouté : `test_manifeste_identite_et_metadonnees` (5 vérifications) : résolution façon navigateur de `start_url` et de `id` sur l'adresse publique du site (la constante du robot Discord), l'identifiant doit être identique à `start_url`, et la valeur piégée
`"./index.html"` doit donner autre chose (le contrôle sait dire non). Vu échouer sur l'ancien code (manifeste sans `id`). Pas de suite navigateur : rien de visuel. `sw.js` ne met pas le manifeste en cache, pas de bump.

### Règles communes mises à jour — 03/12/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 563dd74), par la propagation automatique.

### Audit UI/UX, lot F : survol, défilement sous les barres, contrastes forcés — 03/12/2026

Lot F accepté par Antoni. Trois changements dans `docs/index.html` :
1. **Survol** : les 17 règles `:hover` de la feuille (mesuré : 17, pas 18 : l'une portait deux sélecteurs) sont sous `@media (hover:hover)`. Sur un écran tactile le navigateur n'annonce pas de survol, il ne reste donc plus collé après un appui ; sur PC (souris) rien ne change.
2. **Défilement sous les barres collées** : `scroll-padding-top` de 60 px (barre du haut fixe de 53 px mesurée), de 128 px dans Réglages (barre 52 px + carte des onglets de 68 px mesurée, soit 120 px), de 16 px sur PC où rien n'est collé en haut du contenu.
   Vérifié par un vrai `focus()` : une case à 100 px du haut, sous la carte des onglets qui finit à 120 px, reste cachée sur l'ancien code et remonte au-dessus de 120 px avec le correctif.
3. **Contrastes forcés** (`forced-colors: active`) : mesuré avec l'émulation de Playwright, l'onglet actif de Réglages était noir sur noir, identique aux autres : on ne voyait plus ce qui est sélectionné. Les éléments à `aria-pressed="true"`,
   `button.active` et `.tab.active` prennent maintenant `Highlight` / `HighlightText` (couleurs système). Capture avant/après relue : onglet « Apparence », « Système » et barre du bas visibles.

Contrôle ajouté : `test_defilement_survol_et_contrastes_forces` (9 vérifications). Vu échouer sur l'ancien code (5 échecs). **Erreur de ma part en l'écrivant** : la première version comparait les fonds de l'onglet actif et d'un voisin par chaîne de caractères ;
sur l'ancien code « noir opaque » et « transparent » sont deux chaînes pour un même rendu, le contrôle passait à tort. Il compare maintenant le fond de l'élément au fond VISIBLE derrière lui (premier ancêtre opaque). Cache v161.

### Audit UI/UX, lot E (1/2) : tailles de texte en rem, par jetons — 03/12/2026

Lot E accepté par Antoni (« Tout de suite », corrections dans la même PR). Première des deux PR : la conversion, sans effet visible à la taille par défaut. **Mesuré** : 142 `font-size` en px et 6 raccourcis `font:` en px (148 avec ceux du JS et des styles en ligne), 13 valeurs
(9, 11, 12, 13, 14, 15, 16, 18, 20, 22, 26, 30, 44 px). Chacune devient un jeton (`--fs-3xs` à `--fs-6xl`, de 0,5625 rem à 2,75 rem) défini dans le premier `:root`, et toutes les occurrences l'utilisent : 1 rem = 16 px, donc rendu identique.
**Vérifié** : 643 textes comparés entre l'ancien et le nouveau code à 320, 390 et 1280 px (fil et quatre rubriques de Réglages) : mêmes tailles (les 18 « différences » du relevé étaient les secondes du compte à rebours qui avançaient entre deux relevés).
Pas de changement de logique ; les 5 `style="font-size:…"` en ligne et la boîte d'erreur du JS passent aussi aux jetons.

Quatre contrôles existants lisaient des tailles en px (champ de saisie à 16 px minimum, rien sous 10 px, rôles typographiques des cartes et de la barre du bas) : ils lisent maintenant la page dont les jetons sont résolus en px (`resoudre_polices`),
même exigence qu'avant. Contrôles ajoutés : `test_tailles_de_texte_en_rem` (5 vérifications : aucun px de police, jetons définis et utilisés, entiers en px, sans doublon) et `test_le_texte_suit_la_taille_de_base` (10 vérifications : à `html{font-size:200%}` chaque texte visible du fil et des quatre
rubriques de Réglages double, élément par élément, à 390 et 1280 px). Vus échouer sur l'ancien code (148 px restants ; 10 échecs sur 10). Cache v162.

**Limite dite à Antoni** : sur Chrome Android, le réglage de taille de police du système agrandit déjà le texte écrit en px ; le bénéfice sur son S26 est donc incertain, à vérifier avec la taille de police du téléphone au maximum. Le gain est sûr pour un
navigateur qui règle la taille de base (réglage de Firefox, Samsung Internet selon la version). La seconde PR mesure ce qui se casse à 200 % (texte coupé, débordements).

### Règles communes mises à jour — 03/12/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 3b64bd5), par la propagation automatique.

### Règles communes mises à jour — 03/12/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 654227d), par la propagation automatique.

### Audit UI/UX, lot E (2/2) : à 200 % de texte, rien ne se perd — 03/12/2026

Suite de la conversion en rem (#360). Mesuré à 390 px quand la taille de base double (`html{font-size:200%}`), captures relues : tuiles du compteur et libellés qui se touchent (« joursheures »), onglets de Stats qui se chevauchent, onglets de Réglages tronqués
(« Appa… »), bouton « Sombre » coupé, « +14 j » de la barre du haut coupé, « n affichés · n non lus » et « Prochain jalon » tronqués, nom de source hors de l'écran, boutons « Enregistrer » et « Oublier » qui débordent, ligne « Personnaliser » qui élargissait la page à 485 px.
À 150 % presque tout tenait ; à 100 % rien ne change.

**Piège de mesure, deux fois** : (1) mon premier détecteur ne voyait presque rien, parce qu'à 200 % la page de Réglages › Apparence faisait 485 px de large et que `innerWidth` suivait (le navigateur mobile élargit sa fenêtre pour tout montrer) : « rien ne dépasse innerWidth » passait à tort ;
la largeur de référence est maintenant celle du contexte. (2) Un détecteur de textes qui se chevauchent comptait le contenu qui défile sous la barre du bas fixe : exclu.

**Corrigé** (bloc « GRAND TEXTE » de `docs/index.html`, placé après les règles de base) : rangées d'onglets de Stats et de Réglages qui passent à la ligne seulement quand le texte ne tient plus (`flex:1 1 0` gardé, donc largeurs égales à la taille normale, plus `min-width:max-content`) ; boutons du thème, des
préréglages et de la liste des sources (conteneur `@container` en em : côte à côte à la taille normale, l'un sous l'autre quand le texte grandit) ; ligne « Personnaliser » et ligne « n affichés » qui reviennent à la ligne ; nom de source de carte qui revient à la ligne ; libellés denses (tuiles du compteur, frise des jalons,
préréglages, barre du haut) plafonnés à une part de la largeur (vw), toujours AU-DESSUS de leur taille normale à 320 px (3,8 vw = 12,2 px, etc.).

**Vérifié, rien ne change à la taille normale** : 470 boîtes comparées entre l'ancien et le nouveau code, fil, Stats et quatre rubriques de Réglages : 390 px identiques (une seule différence, la ligne de version qui dépend du réseau), 412 px identiques, 320 px : écarts de 1 px sur les onglets de Réglages
(le libellé « Apparence » n'est plus raccourci). Deux premières versions de mes règles changeaient le rendu à 320 px (libellé de la frise réduit à 11,5 px par un plafond de 3,6 vw ; boutons de la liste des sources qui passaient sur deux rangées) : mesurées par cette comparaison, corrigées.

**Contrôle ajouté** : `test_texte_agrandi_sans_perte` (12 vérifications : fil avec quatre articles fabriqués, Stats, quatre rubriques de Réglages, à 390 et 320 px ; comparé à la même page à 100 % : ni défilement horizontal, ni élément hors de l'écran, ni texte coupé, tronqué ou en recouvrant un autre, ni boutons qui se chevauchent, ni texte qui sort de sa boîte).
Vu échouer sur l'ancien code : 12 vues sur 12, dont +95 px et +164 px de défilement horizontal dans Réglages. Deux dépassements tolérés, écrits avec leur mesure : la pastille de catégorie (2 px) et l'intitulé d'un réglage dont le bouton « ? » mord sur le remplissage de la carte (12 px au plus). Cache v163.

**Non fait** : le rendu à d'autres largeurs (412 px à 200 % n'est pas testé), le mode paysage et PC à 200 %, la vue Stats avec de vraies données (le fil du proxy est bloqué ici). Et la limite déjà dite : sur Chrome Android, le réglage de police du système agrandit peut-être déjà le texte en px ; à vérifier sur le S26.

### Audit UI/UX, lot C : zones sûres en paysage (`viewport-fit=cover`) — 03/12/2026

Lot C accepté par Antoni, **en brouillon pour son test sur le S26** (pas de fusion avant son « go »). Constat de l'audit, remesuré : `env(safe-area-inset-*)` est lu à 11 endroits mais vaut toujours 0 sans `viewport-fit=cover` ; `safe-area-inset-right` n'était lu nulle part.
Changement : `viewport-fit=cover` dans la balise viewport, et dans le bloc PC/paysage `body{padding-right:calc(16px + env(safe-area-inset-right))}`.

**Erreur de ma part, rattrapée en mesurant** : ma première version écrivait `padding-right:env(safe-area-inset-right)`, qui REMPLAÇAIT la marge normale de 16 px (mesuré : 0 px sans encoche, le contenu collé au bord droit). Corrigée en `16px + inset` : avec une encoche de 48 px à droite, le contenu s'arrête à 851 px sur 915 (zone interdite dès 867) ;
à gauche, le rail la gérait déjà (premier élément à 56 px pour 48 d'encoche) ; sans encoche rien ne bouge (899 px, comme avant).

Contrôle ajouté : `test_zones_sures_en_paysage` (7 vérifications) avec l'émulation des zones sûres de Chromium (`Emulation.setSafeAreaInsetsOverride`, 915 × 412 : encoche à droite, à gauche, aucune). Vu échouer sur l'ancien code (4 échecs). **Limite** : c'est une émulation, pas le S26 ; Chrome Android peut aussi ne pas
donner d'inset du tout à une appli installée selon l'appareil. Les barres fixes du téléphone en portrait ne sont pas touchées (les zones sûres gauche et droite y valent 0). Vérifié aussi, pour la règle commune du 03/12 : le logo AM.31 de l'« À propos » est un bouton de 130 × 48 px. Cache v164.

### Test du plafond : il ne dépend plus de la date du jour — 10/12/2026

Constaté en préparant le lot suivant, dans un conteneur neuf : `test_pipeline.py` échouait sur `main`, avant tout changement, à un seul contrôle : « cap_items sans argument applique bien la visée (9000 gardés) ». Cause : `test_plafond_suit_le_volume` date son fil de référence au 19/11/2026,
mais son dernier contrôle appelle `cap_items` SANS `max_size`, qui lit alors l'HEURE RÉELLE (`taille_historique_visee` sans `maintenant`). Passé 14 jours (MAX_HISTORY_DAYS) après le 19/11, les articles fabriqués tombent hors de la fenêtre, le débit vu s'effondre et la visée retombe au plancher :
le code était juste, c'est le test qui vieillissait. Il était vert le 03/12 (CI de #351 à #364 verte), rouge à la date du 10/12. Même famille que la réparation du 21/11 (« les contrôles du compteur tournaient à l'heure réelle »).

Correction : le fil de ce seul contrôle est daté d'AUJOURD'HUI (`fil(1000, depuis=datetime.now(...))`), les autres gardent la date fixe (ils passent `maintenant` explicitement). Vu échouer avant (rouge à la date du jour), vert après ; indépendant de la date par construction. **Non vérifié** : le test à une autre date, je ne sais pas figer l'horloge ici.

### Meta description pour les moteurs de recherche — 11/12/2026

Lighthouse local (mobile, 12.8.2, 10/12/2026) : SEO 90, seul échec « le document n'a pas de meta description » (la page n'avait que `og:description`). Ajout, dans le `<head>` sous `theme-color` : `<meta name="description">`, MÊME texte que l'aperçu de lien (« Actualités, compte à rebours et alertes sur GTA VI, en direct, à l'heure de Paris. », 83 caractères), déjà validé : je n'ai
pas inventé de texte. Invisible sur la page. Mesuré : 338 boîtes comparées avant/après à 390 et 320 px, 339 à 412 px, aucune différence. Contrôle ajouté : `test_meta_description` (3 vérifications : une seule balise, 50 à 160 caractères, parle du site sans balise ni gabarit) ; vu échouer sur l'ancien code (3 échecs). Cache v165. Pas de suite navigateur locale (rien de visuel, la CI la lance).

**Limite** : je n'ai pas mesuré le gain réel (le score SEO passerait de 90 à 100 d'après Lighthouse, à confirmer sur PageSpeed après déploiement). Un conteneur neuf a demandé de réinstaller les paquets du projet (`requirements*.txt`, versions fixées), avec l'accord d'Antoni.

### Noms accessibles : l'étiquette contient le texte affiché — 11/12/2026

Lighthouse local (10/12/2026), échec « label-content-name-mismatch » (WCAG 2.5.3 « Étiquette dans le nom ») sur trois boutons : `#statsBtn` (texte « Stats », `aria-label` « Statistiques du fil »), `#navReglages` (« Réglages » / « Paramètres »), `#countdown` (chiffres et unités affichés, `aria-label` sans les chiffres). Avec la commande vocale d'Android,
dire « Stats » ou « Réglages » n'atteignait pas ces boutons. Changements : « Stats : statistiques du fil » et « Réglages : paramètres » (le texte affiché en premier, la précision gardée ; les `title` ne bougent pas, un test s'en sert) ; le compteur : `ecritCompteur` construit le nom depuis les tuiles du DOM (« 22 jours 01 heures 18 min 18 sec — depuis la sortie · J+22 : +22 j — ouvrir le détail »),
donc il suit le jeu de tuiles (5, 6, « 1 an ») ; l'en-tête et la fenêtre portent le MÊME nom (un contrôle « jumeaux » l'exige, et il passe).

**Risque évoqué avant de coder, levé** : le nom du compteur change chaque seconde ; un lecteur d'écran pourrait le relire en boucle. Constat dans le code : il était déjà réécrit en place à chaque seconde sur le bouton lui-même, sans zone `aria-live` : un lecteur le lit au focus, pas à chaque changement. Rien n'est ajouté de ce côté.
Mesuré : 338 boîtes comparées avant/après à 390 et 320 px, 339 à 412 px, aucune différence à l'écran.

Contrôle ajouté : `test_le_nom_contient_le_texte_affiche` (12 vérifications : fil, Stats et les quatre rubriques de Réglages, à 390 et 320 px ; tout bouton, lien ou résumé dont le texte affiché a deux lettres ou chiffres a un nom accessible qui le contient). Vu échouer sur l'ancien code : il relève exactement les trois boutons de Lighthouse. **Deux erreurs de ma part en l'écrivant** : (1) je
recollais les enfants avec une espace, « GTA6 » et « _WATCH » (deux éléments collés à l'écran) devenaient « gta6 _watch » : faux positif sur la barre du haut ; (2) puis `innerText` séparait encore ces deux éléments ; la comparaison se fait donc sans aucune espace. Cache v166.

**Non vérifié** : le comportement réel avec TalkBack et la commande vocale d'Android (non testables ici) ; à essayer sur le S26 : dire « Stats », « Réglages ».

**Rattrapé par la suite complète** : ma première version du nom du compteur retirait le texte compact de la ligne réduite (« +22 j ») ; cinq contrôles « chiffres de 26 px, bouton nommé pour les lecteurs d'écran » (3009 verts sur 3014) l'ont refusé. Remis, après le texte affiché ; la suite complète est rejouée.

### Robot : la publication reconnaît un envoi arrivé malgré une coupure réseau — 18/12/2026

Signalé par Antoni : « le robot a planté ». Journal du passage de 19 h 58 UTC (déclenché par le cron de secours) lu : à 20 h 06, `github.com` a refusé les connexions pendant environ 30 s (« Failed to connect to github.com port 443 after 8 ms », « Connection reset by peer », « TLS connection was non-properly terminated »). Un `git push` a ABOUTI côté GitHub
(commit `5ee1749`, 20 h 06 : 8 fichiers, c'est bien la publication du passage) mais le robot n'a vu que l'erreur réseau. Comme la récupération de l'état distant (`git fetch ... || true`) échouait aussi, la boucle a fait un `reset --hard` sur un origin/main PÉRIMÉ (`6c9114a`), refait des commits qui ne différaient que par l'horodatage,
et fini en « Échec de publication après 5 tentatives » : passage rouge et alerte Discord de panne pour un fil déjà en ligne. Aucune donnée perdue : le passage de 20 h 00 (en file, `concurrency` sans annulation) a pris le relais.

Changement, dans l'étape « Publier le résultat » seulement (le workflow a d'autres boucles de ce genre, non touchées) : (1) chaque commit qu'on tente d'envoyer est noté ; (2) après un échec, la récupération de l'état distant est essayée 3 fois, et SI ELLE RÉUSSIT on regarde si un des commits notés est sur origin/main (`git merge-base --is-ancestor`) : alors terminé au vert,
« Publication déjà arrivée » ; (3) si la récupération échoue toujours, on NE touche PAS au dépôt local (plus de `reset` sur un état périmé) et on réessaie ; (4) dernière vérification de 20 s avant de déclarer l'échec ; (5) « PAUSE_PUBLICATION » multiplie les pauses (1 en production, 0 dans le test). Le chemin « le distant a avancé » (fusion `merge_feed.py`) est inchangé.

Contrôle ajouté : `test_la_publication_du_robot_reconnait_un_envoi_arrive` (6 vérifications). Il EXTRAIT l'étape du workflow telle qu'elle est écrite et la FAIT TOURNER (`bash -e`) dans un dépôt de test, avec un faux `git` qui rejoue les coupures. Scénarios : envoi arrivé mais réponse perdue puis récupération en panne deux fois (vert), idem sur toute la première tentative (vert, sans
toucher au dépôt), envoi arrivé mais récupération en panne jusqu'au bout (échec honnête, commit du passage conservé), réseau coupé de bout en bout (échec, distant intact), cas normal (vert). Vu échouer sur l'ancien bloc : 4 scénarios sur 6. **Première version de mon faux `git` trop gentille** : son « envoi perdu » mettait à jour la référence locale origin/main, ce que le vrai client ne fait pas
quand il voit une erreur ; le scénario « jusqu'au bout » passait donc à tort sur l'ancien bloc. Corrigé (la référence est restaurée), les 4 scénarios discriminent.

**Non vérifié** : un vrai passage sur GitHub Actions (le workflow tourne au prochain passage horaire après la fusion ; à regarder dans le journal : cherche « Publication réussie (tentative 1) »). Le chemin de fusion n'est pas rejoué par le test.

**À part, mesuré ce jour et non traité** : depuis le passage de 11 h le 18/12, le robot décode 500 à 650 liens Google par passage (0 à 170 le 03/12) et retire ~590 entrées « périmées » du cache à chaque passage ; la collecte dure ~430 s au lieu de ~177 s. Aucun commit humain depuis le 11/12 : ce n'est pas un changement de code ; la cause n'est pas trouvée (non vérifiable d'ici). Mes 2 fils de décodage (au lieu de 4) allongent cette durée.

### Robot : le journal dit ce que l'élagage retire des liens décodés — 18/12/2026

Mesuré le 18/12/2026 sur 13 passages (journaux du robot) : depuis le passage de 11 h, 500 à 650 liens Google décodés par passage (0 à 170 le 03/12) et, à chaque passage, presque autant d'entrées de cache « périmé(s) retiré(s) » (624/618, 595/587, 526/524…) ; collecte de ~430 s au lieu de ~177 s. Aucun commit humain depuis le 11/12. Mesures en lecture seule, **qui n'expliquent pas** la boucle :
les liens des flux Google News sont STABLES d'une lecture à l'autre (100/100 identiques à 60 s d'écart, 3 flux) ; 87 à 98 % des entrées d'un flux sont déjà dans le cache, les absentes sont des articles de 0 à 2 jours ; dans l'état publié, 0 entrée du cache est à retirer ; la vraie collecte rejouée sur « guides EN » donne 92 articles pertinents, 5 décodés, 5 absents du fil publié (récents), sans écart.
Le rejeu d'un seul flux ne reproduit pas les ~600 décodages ; rejouer un passage complet coûterait ~600 requêtes à Google, non fait.

Changement (diagnostic seulement, aucun changement de comportement) : `bilan_decodages` sépare, parmi les liens décodés CE passage (absents du cache de départ, pris après la reprise des `source_link`), ceux que l'élagage retire parce que leur article n'est pas dans le fil ; `lignes_bilan_decodages` en fait une ligne de journal :
« Décodages de ce passage : N lien(s) résolu(s), dont M écarté(s) à l'élagage — domaines : … » puis jusqu'à 3 exemples. **À lire après 2 ou 3 passages** pour trancher : si M ≈ N, la boucle est confirmée (des liens décodés puis retirés aussitôt, donc re-décodés) et le domaine dit quels articles.

Contrôle ajouté : `test_le_bilan_des_decodages_dit_ce_que_l_elagage_retire` (6 vérifications : fonction pure sur des caches fabriqués, domaines et exemples des seuls retirés, aucune ligne quand rien n'est décodé, et `main()` prend l'instantané AVANT l'élagage et imprime le bilan). Vu échouer sur l'ancien code (fonctions absentes). **Non vérifié** : un vrai passage (la ligne apparaîtra au premier passage après la fusion).

### Heure de Paris partout dans l'app — 18/12/2026

Demandé par Antoni (« Mettre l'heure de Paris partout », puis « Go pour tt jusqu'à fusion »). La règle commune veut que toute date ou heure affichée, écrite ou calculée le soit en `Europe/Paris`. Écart relevé à l'audit du 03/12 : onze affichages (`toLocale…String` sans fuseau) et six calculs (`getHours`, `getDate`, `getFullYear`…) suivaient le fuseau de l'APPAREIL.

Changement (`docs/index.html`, `sw.js` v167) : un jeu de formateurs `Intl.DateTimeFormat` en `Europe/Paris`, créés une seule fois (`formateurParis`, `heureSecondeParis`, `heureMinuteParis`, `dateHeureParis`, `jourMoisLongParis`, `dateCourteParis`, `composantesParis`, `anneeParis`, `instantParis`), qui remplacent tous les sites : heures du journal et de sa copie, « dernière vérif », « généré le », date d'export, heures des cartes et du chrono, GitHub Actions. Les calculs passent en jours civils de Paris comptés en UTC (`dayBucket`, `dodosAvant`) ou en heure murale de Paris reconstruite sur deux passes (`ajouteUnMois`) : aucun ne dépend plus d'une division par 24 h ni du fuseau de l'appareil. Une date illisible rend « » (Intl lève une erreur là où `toLocale…String` rendait « Invalid Date ») ; `dayBucket` garde « Plus ancien » / « Date inconnue ».

Contrôle ajouté : `test_l_heure_de_paris_partout` (41 vérifications, navigateur) : mêmes instants dans quatre fuseaux d'appareil (Paris, New York, Tokyo, Kiritimati +14 h), comparés à un oracle Python `zoneinfo` autour des deux changements d'heure de 2027, à minuit de Paris et pour le jour de la sortie, et au texte de l'ancien format à Paris (le rendu ne bouge pas d'un caractère). Rejoué contre le code d'avant (`git archive origin/main`, horloge au 18/12/2026 à 23 h 30 UTC) : `heureCourte` rendait 15 h 15 sous New York et 05 h 15 sous Tokyo au lieu de 21 h 15, « Hier » devenait « Aujourd'hui », et « dans un mois » se décalait d'une heure ; le contrôle complet échoue d'ailleurs d'entrée sur les nouvelles fonctions absentes.

Non vérifié sur l'appareil réel : l'écran du S26 n'a pas changé (le texte est identique quand l'appareil est à Paris, c'est ce que le test compare), mais je n'ai pas regardé l'appli installée avec un autre fuseau.

### Cache de décodage : on garde les vieux liens que Google resert — 19/12/2026

Constat (journal du robot, #369) : sur cinq passages du 19/12 (3 h à 7 h, Paris), 534 à 650 liens Google décodés par passage, dont 530 à 647 retirés aussitôt du cache par l'élagage ; passages de 385 à 436 s (177 s le 03/12 pour 0 à 170 liens). Le même journal dit « 604 article(s) refusé(s) à l'entrée : plus anciens que le plancher » : c'est la même masse. Mécanisme : Google resert chaque heure de vieux articles, le robot les décode (le statut officiel, qui protège du plancher, dépend du lien décodé), le plancher de rétention les refuse ensuite, l'élagage les oublie, et ça recommence.

Erreur de ma part, corrigée : le commentaire d'`elague_cache_decodage` affirmait que le refus du plancher tombe AVANT le décodage ; c'est l'inverse. J'avais aussi soupçonné un écart entre le lien décodé brut et sa forme canonique : faux (les liens écartés sont déjà canoniques, 0 des 8068 entrées du cache ne l'est pas).

Changement : `elague_cache_decodage(cache, items, vus=())` garde aussi les entrées dont le lien brut a été montré par un flux ce passage ; `fetch_feeds` tient la liste (`_LIENS_VUS`, remplie par `predecode_links`, remise à zéro au départ de `main`). Le cache reste borné par ce que les flux renvoient réellement. Le commentaire faux est réécrit.

Contrôle ajouté : `test_le_cache_de_decodage_garde_les_vieux_liens_que_google_resert` (6 vérifications : faux décodeur, vieux lien gardé, lien disparu retiré, aucun redécodage au passage suivant, compatibilité à deux arguments, câblage de `main`). Gain non mesuré : à lire sur les premiers passages après la fusion (« Décodages de ce passage » et la durée « Terminé en … »).

### Frise des jalons jusqu'à un an, en chapelet, et feuille « Jalons » — 19/12/2026

Demandé par Antoni (« augmenter les jalons de sortie jusqu'à 1 an, propose des visuels »), puis visuel choisi : **C2** (chapelet, trait continu) ; « quand on appuie dessus, une fenêtre s'ouvre, c'est C4 » ; jalons J+1, J+7, J+30, J+100 et 1 an ; plus un message Discord par jalon (à part, une autre PR).

Mesure qui a imposé la forme : la barre fait 254 px à 320 px d'écran ; sur une échelle linéaire d'un an, J+1, J+7 et J+30 tiendraient dans 21 px pour des étiquettes de 34 à 44 px. D'où cinq pastilles à intervalles égaux. Erreur de ma part, mesurée puis corrigée dans les maquettes : j'avais annoncé que cinq jalons tenaient avec « J+365 ✓ » ; à 320 px « J+100 ✓ » et le dernier se touchaient (2 px dans l'app réelle). Le dernier jalon s'écrit « 1 an » et le « ✓ » est retiré des étiquettes (pastille pleine + étiquette grasse : jamais la couleur seule) ; écart minimal mesuré ensuite : 16 px à 320 px, 30 px à 390 px.

Changement (`docs/index.html`, `sw.js` v168) : `JALONS_APRES = [1, 7, 30, 100, 365]` ; `friseJalons` produit un chapelet dans un vrai `<button>` de 48 px au moins (55 px mesurés, 43 avant) dont le nom reprend tout le texte affiché, dit combien de jalons sont passés et ce que fait l'appui ; le trait avance dans l'étape en cours (arrondi au dixième de pour cent, aucune réécriture pendant cinq secondes de compteur : mesuré avec un observateur de mutations) ; la frise se retire d'elle-même une semaine après J+365. Texte agrandi : sous 15 em de boîte, seule l'étiquette du prochain jalon reste. La feuille « Jalons » reprend le gabarit et la gestion du clavier de la feuille du compteur : jour en cours, compte à rebours du prochain jalon à la seconde, une ligne par jalon avec date et heure exacte en heure de Paris. Le texte de la case des Réglages est mis à jour.

Contrôle réécrit : `test_frise_des_jalons` (de l'ancienne frise : positions à 3, 23 et 100 % qui n'ont plus de sens, volontairement). Nouveaux contrôles : vrai bouton, zone tactile, cinq pastilles, trait attendu à huit dates, fin de vie, pastille pleine ou anneau, cycle, zéro mutation, feuille (ouverture, texte, dates, compte à rebours, trois façons de fermer, focus rendu), géométrie de 320 à 430 px (étiquettes séparées de 8 px au moins). Rejoué contre le code d'avant : les contrôles du bouton, des pastilles, de la zone tactile et du nom échouent.

Non vérifié sur l'appareil réel : le rendu sur le S26 (320 et 390 px), l'appui qui ouvre la feuille, le texte agrandi au maximum.


### Message Discord à J+100 et à un an — 19/12/2026

Demandé par Antoni (idée 5 de la frise : « un message Discord à chaque jalon »). Le calendrier des jalons du robot (`calendrier_jalons`) compte deux jalons de plus, après la sortie : `a100` (J+100, 27/02/2027) et `a365` (un an, 19/11/2027), à 9 h heure de Paris du jour civil, comme J-N de l'autre côté. Chacun part une fois, avec la tolérance de 90 minutes. J+1, J+7 et J+30 n'ont pas de message : ils étaient déjà passés à la livraison et ne seraient jamais partis.

Changements : `jalons_dus` laisse passer le type « apres » après la sortie (il écartait tout sauf « sorti ») ; `jalon_precedent` écrit « la sortie » au lieu de « GTA VI est sorti » pour le bilan de J+100 ; `send_jalons` dit « GTA VI est sorti » (pas « sort ») et titre « GTA VI : J+100 ». Les identifiants nouveaux sont connus de `jalons_envoyes_lus`, donc l'état déjà écrit dans feed.json ne change pas.

Contrôle ancien invariant réécrit, volontairement : « le dernier jalon est « sorti » » n'est plus vrai ; il porte maintenant sur les jalons d'avant J+100. Nouveaux contrôles : dates et heure (9 h, hiver), tolérance, une seule fois, bilan depuis la sortie et depuis J+100, état assaini, texte du message.

Non vérifié en vrai : aucun message n'est parti dans le salon (le premier tombe le 27/02/2027).

### Frise des jalons : ligne de texte et trait recentrés — 19/12/2026

Deux défauts de ma frise en chapelet (#372), vus par Antoni sur son S26 : « pourquoi c'pas centré » puis « entre les points et la ligne c'pas centré ».

1. La ligne « Prochain jalon : J+100, dans 70 j » était alignée à gauche : à 390 px son centre tombait à 128 px quand celui de la frise est à 195 px (67 px de décalage ; 31 à 45 px à 320 px). `text-align:center` sur `.fj-texte`.
2. Le trait passait 1,5 px sous le centre des pastilles (trait à 9 px du haut, centre des pastilles à 2 + 7 = 9 px, soit un centre de trait à 10,5 px). `top:7.5px`.

Mon erreur : les contrôles de #372 mesuraient les étiquettes, pas le centre de la ligne de texte ni l'alignement vertical du trait. Deux contrôles ajoutés, de 320 à 430 px et aux cinq étapes : centre du texte à 1,5 px au plus du centre de la frise, trait à 0,5 px au plus du centre des pastilles. Rejoués sur l'ancien code : ils échouent (écarts mesurés 31 à 45 px et 1,50 px), et passent sur le nouveau.

Non vérifié sur l'appareil réel : le rendu sur le S26. `sw.js` passe à v169.

### La ligne d'échec d'un flux dit ce que le serveur a répondu — 19/12/2026

Lecture du journal du robot de 19 h (heure de Paris, premier passage avec httpx 0.29.0, certifi 2026.11.20 et charset-normalizer 3.5.3) : passage vert, 99 s de traitement, 11 nouveaux articles, publication réussie à la première tentative, aucune erreur SSL ni exception. 17 flux affichent à chaque passage « échec : not well-formed (invalid token) » à la même position (ligne 2, colonne 252) ; 14 sont repris dans le même passage et 12 rattrapés.

Erreur de ma part : j'avais annoncé qu'il fallait « ajouter le nom du flux » à cette ligne. Faux : le nom figure déjà dans l'en-tête `[Nom du flux] récupération...` qui la précède. Ce qui manquait, c'était ce que le serveur avait répondu.

Changement (journal seulement, comportement du robot inchangé) : `detail_reponse` ajoute à la ligne « échec : » le code HTTP, le type et la taille du contenu, par exemple « (HTTP 429, text/html, 312 octets) ». feedparser ne garde pas le corps de la réponse : pas d'extrait du texte reçu, contrairement à ce que j'avais proposé. Nouveau contrôle : `test_la_ligne_d_echec_dit_ce_que_le_serveur_a_repondu`.

Non vérifié en vrai : la ligne telle qu'elle apparaîtra dans le journal du prochain passage.

### La version affichée ne vient plus de GitHub — 21/12/2026

Audit du 21/12/2026 : l'onglet Données demandait le dernier commit à api.github.com. GitHub Pages publie `docs/` par Jekyll (lu dans le journal du dernier build) : `docs/version.json`, avec son en-tête vide, y est rempli à chaque publication avec le commit publié et la date du build. La page lit ce fichier et rien d'autre ; s'il manque ou n'est pas rempli, « version inconnue ».

Ce que ça change : le commit affiché est celui de la publication, donc souvent celui du robot, et non plus le dernier commit qui a touché la page. Essayé en local avec Jekyll 3.10.0, la version de GitHub Pages : le fichier est rempli, tous les autres fichiers de `docs/` sortent identiques. À confirmer sur le site publié.

### Icônes arrondies, dernières petites cibles et texte de 9 px — 21/12/2026

Audit du 21/12/2026, points 2 à 5.
- Les 33 icônes passent des Material Icons « Outlined » aux Material Symbols arrondies (règle commune). Graisse 500 : comparées côte à côte, les 400 paraissaient nettement plus maigres que les anciennes. L'étoile « mis de côté » et le triangle d'alerte restent pleins.
- « Voir les chiffres » des statistiques : 32 px, passe à 48 px.
- La légende des puces des Réglages passe de 9 à 11 px ; aucune n'est tronquée à 320 ni à 390 px. Le jeton `--fs-3xs` disparaît : plus rien ne descend sous 11 px.
- Erreur de l'audit : le bouton « Recharger » du bandeau était annoncé à 30 px d'après la feuille de style ; mesuré, il en fait déjà 48. Rien à corriger, un contrôle le garde.

### Liste « À faire par Antoni » — 21/12/2026

Demandée par Antoni : ses actions étaient éparpillées dans `RESTE-A-FAIRE.md`. Elles sont en tête du fichier, les plus utiles d'abord.

### Règles communes mises à jour — 27/12/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit ee8accc), par la propagation automatique.

### Plus de dessins en caractères dans les documents — 27/12/2026

Demande d'Antoni (règle commune : jamais d'ASCII). Les schémas sont en Mermaid, que GitHub affiche en image, les arborescences en listes. Les anciennes entrées de ce journal restent telles quelles.

### Journal du Geek : les deux flux directs retirés — 29/12/2026

Demande d'Antoni. `jdg-natif` (tag « gta-6 ») et `jdg-site` (flux natif) répondaient HTTP 403 sur les 30 passages du robot lus ce soir-là. La recherche Google News « Journal du Geek » reste. Leurs articles déjà publiés passent sous ce nom (`SOURCES_RENOMMEES`). Les journaux de santé les citent jusqu'au passage suivant du robot : le contrôle des données tolère ces deux identifiants, déclarés dans `SOURCES_RETIREES`, et eux seuls.

### Décodage Google News : un coupe-circuit sur les 429 — 29/12/2026

Au passage de 23 h, 74 liens sur 74 ont reçu un 429, seconde tentative comprise. Après 10 liens d'affilée en 429, le robot ne décode plus jusqu'au passage suivant. Dans le test, 74 liens en 429 donnent 20 requêtes au lieu de 148. Les 29 passages lus avant la panne avaient 5 échecs au plus. Les liens sautés ne comptent ni comme tentatives ni comme échecs, l'alerte Discord part toujours à partir de 10. Rien ne prouve que Google débloque plus vite ; on évite d'insister.

### GTA6 Times et les deux flux Reddit retirés — 29/12/2026

Demande d'Antoni. `gta6times` : adresse introuvable (DNS) depuis le 28/12 à 01 h 02. `reddit-leaks` et `reddit-gta6-suivi` : muettes depuis le 21/11, aucun passage réussi sur les 190 des 7 derniers jours. Il ne reste aucune source Reddit. Les articles de GTA6 Times déjà publiés restent sous leur nom (`NOMS_CONSERVES`), sans doute avec des liens morts. Le code de rotation Reddit reste en place, inactif.

### Coupe-circuit : un message, pas une alerte — 29/12/2026

Demande d'Antoni, choix sur maquette textuelle. Quand le coupe-circuit 429 s'ouvre, l'app affiche « Google News limite le robot : N liens repris au prochain passage » sans couleur d'alerte, au lieu de « N décodages en échec ». `feed.json` porte `decode_paused`. L'alerte Discord « à l'arrêt » n'attend qu'un second passage coupé de suite ; une panne sans coupe-circuit reste signalée tout de suite.

### Test « mur du jour J » : fuseau de Paris imposé — 30/12/2026

Deux contrôles échouaient entre 00 h et 01 h à Paris, aussi sur `main` : les articles fabriqués à « 22 h aujourd'hui » prenaient l'heure du navigateur, en UTC. Horloge figée à 00 h 30, l'ancien test échoue (9/11) et le nouveau passe (11/11).

### Retrait du code Reddit — 30/12/2026

Sans source Reddit depuis le 29/12, la rotation entre les deux flux, le statut « en attente » et l'agent réservé à reddit.com ne servaient plus. Retirés du robot, avec `test_rotation_reddit`, un contrôle « au repos n'est pas un rétablissement » et la dérogation de recherche de `reddit-gta6-suivi` : la suite passe de 2525 à 2443 vérifications (les contrôles rejoués en boucle comptent pour beaucoup). La page garde son libellé « au repos », que le robot ne produit plus. Si une source Reddit revient, l'agent honnête et la rotation sont dans l'historique Git.

### Tolérance `decode_paused` vidée — 30/12/2026

Le robot publie la clé depuis le passage du 30/12 : la liste « PAS_ENCORE_PUBLIEES » est vide et son absence redevient une erreur. Les renommages « Journal du Geek » restent : les archives portent encore 35 articles sous les anciens noms (mesuré le 30/12).

### Zones tactiles de 48 px : derniers contrôles — 30/12/2026

Mesurés sous 48 px : actualiser (46 × 46), « mode compact » et « par source » (34 × 46), la ligne des sources (38 de haut), le champ du jeton (34). Les deux boutons du comptage passent à 48 de large (les icônes s’écartent), actualiser passe de 44 à 46 px, les autres gagnent en hauteur. Nouveau test : 0/10 sur l'ancien code, 10/10 sur le nouveau. Pas vérifié sur le S26.

### Texte à 200 % en paysage et sur PC — 30/12/2026

Mesuré à 915 et 1280 px : chiffres du compteur et étiquettes de la frise superposés, « Prochain jalon » tronqué, libellés du rail coupés. Les tuiles passent à la ligne, le rail suit la taille du texte et la frise ne garde que l'étiquette du prochain jalon. Cette dernière règle existait depuis le 03/12 mais ne se déclenchait jamais : un bouton ne sert pas de conteneur de requête, la mesure se fait maintenant sur une enveloppe. Nouveau test : 0/8 sur l'ancien code. Pas vérifié sur un vrai PC.

### Règles communes mises à jour — 31/12/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 8e29dc6), par la propagation automatique.

### Règles communes mises à jour — 31/12/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 6b69281), par la propagation automatique.

### Règles communes mises à jour — 31/12/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit f2010d7), par la propagation automatique.

### Règles communes mises à jour — 31/12/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 38eb022), par la propagation automatique.

### Règles communes mises à jour — 31/12/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit a8da7ca), par la propagation automatique.

### Règles communes mises à jour — 31/12/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit aa58eae), par la propagation automatique.

### Règles communes mises à jour — 31/12/2026

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 53cb549), par la propagation automatique.

### Essais passés dans Notion — 31/12/2026

Demande d'Antoni (« Fais la PR de doc »), périmètre choisi : seulement les doublons. Les essais repris en cases à cocher dans les six
tâches « À tester » de la fiche Notion « GTA6 Watch » quittent `RESTE-A-FAIRE.md` : la liste « À faire par Antoni » du 21/12, et les
lignes sur les zones tactiles, le zoom, l'encoche, Tab sur PC, la frise, le message J+100 et le coupe-circuit. La ligne du lot C, qui
annonçait encore une PR en brouillon, est corrigée (#364, fusionnée le 03/12/2026). Les anciens essais de novembre restent dans le
fichier. Aucun code touché.

### Règles communes mises à jour — 01/01/2027

Bloc commun de `CLAUDE.md` aligné sur `regles-communes` (BLOC.md, commit 34a7f45), par la propagation automatique.
