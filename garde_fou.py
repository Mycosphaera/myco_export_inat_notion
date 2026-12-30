"""Le garde-fou de l'import : une récolte qui a déjà sa fiche n'en reçoit pas une deuxième (audit du 2026-12-26 au 29 : 681 fiches en trop).

Deux trous le rendaient possible. L'import ne regardait « déjà dans Notion » qu'au moment de la recherche : relancé, il recréait tout. Et il ne
reconnaissait une fiche que par son adresse iNaturalist : une récolte déjà entrée par Flickr lui était invisible (quatre doublons sur cinq).

Juste avant de créer une fiche, on demande donc à Notion, en direct :
  1. l'adresse iNaturalist ;
  2. le même numéro de récolte, confirmé par la date (à un jour près) ou par la personne : 66 numéros servent à deux récoltes ;
  3. la même photo, sur les fiches de la même personne au même jour.
Au moindre doute, rien n'est créé : la récolte va dans une liste « à regarder », avec les liens des deux côtés.

⚠️ Les zéros d'un numéro comptent : chez un même collecteur, HL0076 (2008) et HL076 (2020) sont deux récoltes.
⚠️ Les textes ne sont jamais comparés : la phrase du lieu se répète d'une récolte à l'autre, elle ne prouve rien.
"""

from __future__ import annotations

import io
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

import requests
from PIL import Image

import enricher

CREER, DEJA_LA, A_REGARDER, PAS_VERIFIEE = "créer", "déjà là", "à regarder", "pas vérifiée"
DATE_DOUTEUSE = "date douteuse"      # posé par l'import, d'après `dates_recolte` : aucune fiche ne ressemble, mais on ne sait pas quel jour écrire

MEME_IMAGE = 40      # bits d'écart sur 256 : deux copies d'une même photo sont en dessous, deux photos différentes vers 128 (53 021 photos comparées)
LOIN = 45            # jours : au-delà, une date mal tapée n'explique plus l'écart à elle seule
MAX_PHOTOS = 10


class Panne(Exception):
    """Notion ou une photo n'a pas répondu : on ne sait pas, donc on ne crée pas."""


# ---------------------------------------------------------------------------
# 1. Les numéros de récolte
# ---------------------------------------------------------------------------

# Les préfixes personnels relevés dans « No° fongarium » (2026-12-26). Dans un texte, seul un préfixe connu fait un numéro : « FSL01 » est une
# station. Dans la case, tout code seul en est un, ce qui couvre un nouveau membre.
PREFIXES = {"DFMS", "UDES", "MTTP", "HRL", "JML", "RPL", "JJL", "JLF", "MTT", "PAT", "MCN", "MRD", "EDD", "ANT", "HJN", "EJT", "BFF", "BOY",
            "MYX", "YL", "CG", "HL", "FG", "JC", "KB", "GB", "DC", "AA", "AF", "IP", "DF", "GF", "SB", "GC", "GS", "AL", "GG", "DM", "JL", "FT", "CM"}

_ETIQUETTE = (r"(?:mqcoll|n[°ºo]s?|num[ée]ros?|code|collection|r[ée]coltes?|sp[ée]cimen|fongarium|fungarium|herbier|voucher|de|du|la|"
              r"pers|personnel|photo|obs|ma|r[ée]f)")          # pas de « # » ici : il est déjà un séparateur, et le compter deux fois fige la lecture d'une ligne de « #### »
_CODE = r"([A-Za-z]{2,6})[\s#:.-]{0,2}(\d{1,12})((?:-\d{1,3}){0,2})([A-Za-z])?"
_RX_SEUL = re.compile(rf"^\W*(?:{_ETIQUETTE}[\s.:#=,-]*)*{_CODE}\W*$", re.IGNORECASE)      # « MQCOLL-HL0400 », « No de fongarium : pat0902 »
_RX_ESPECE = re.compile(rf"^\W*esp[èe]ce\s*:.{{3,90}}?\b{_CODE}\W*$", re.IGNORECASE)        # « Espèce : Heyderia abietis pat0423 »
_RX_ETIQUETTE = re.compile(rf"^\W*(?:mqcoll\W*)?{_CODE}\s+(?=[A-Za-z])", re.IGNORECASE)            # l'étiquette « HL0026 Russula rubrotinctus »
_RX_NU = re.compile(r"^\W*(\d{3,6})\W*$")                                                   # « 0718 », écrit sans son préfixe
_RX_CHAMP_NUMERO = re.compile(r"voucher|record ?number|f[ou]ngarium|collect\w*(?: field)? (?:number|no)\b|collection (?:number|no)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Numeros:
    surs: frozenset = frozenset()         # « HL0076 », zéros gardés
    possibles: frozenset = frozenset()    # un code au préfixe inconnu, lu dans un texte : il ne vaut que s'il est dans la case de l'autre fiche
    nus: frozenset = frozenset()          # « 0718 »


def _morceaux(texte) -> list[str]:
    """Les lignes d'un texte. Un numéro n'est celui de la récolte que s'il est seul dans la sienne : « même site que HRL4173 » est une citation."""
    texte = re.sub(r"\[Texte Flickr[^\]]*\]", "\n", str(texte or ""))
    return [m.strip() for m in re.split(r"[|\r\n]+|<[^>]*>", texte) if m.strip()]


def _code(prefixe: str, chiffres: str, suite: str, lettre: str | None) -> str:
    return prefixe.upper() + chiffres + "".join(f"-{int(x)}" for x in suite.split("-") if x) + (lettre or "").lower()


def lire_numeros(cases=(), textes=(), etiquettes=()) -> Numeros:
    surs, possibles, nus = set(), set(), set()
    for case in cases:
        seuls = [m for m in re.split(r"[,;|\r\n]+", str(case or "")) if m.strip()]
        for m in seuls:                                   # faute de numéro, l'import met toutes les étiquettes iNaturalist dans la case
            if x := _RX_SEUL.match(m):
                (surs if len(seuls) == 1 or x[1].upper() in PREFIXES else possibles).add(_code(*x.groups()))
            elif x := _RX_NU.match(m):
                nus.add(x[1])
    for m in map(str, etiquettes):
        if (x := _RX_ETIQUETTE.match(m)) and x[1].upper() in PREFIXES and len(x[2]) > 1:
            surs.add(_code(*x.groups()))
    for m in (m for t in (*textes, *etiquettes) for m in _morceaux(t)):
        x = (_RX_SEUL.match(m) if len(m) < 70 else None) or (_RX_ESPECE.match(m) if len(m) < 130 else None)
        if x and len(x[2]) > 1:
            (surs if x[1].upper() in PREFIXES else possibles).add(_code(*x.groups()))
        elif x := _RX_NU.match(m):
            nus.add(x[1])
    return Numeros(frozenset(surs), frozenset(possibles - surs), frozenset(n for n in nus if not re.fullmatch(r"19\d\d|20[0-3]\d", n)))


def _decouper(code: str) -> tuple[str, str, str]:
    return re.match(r"([A-Z]+)(\d+)(.*)", code).groups()


def _est_un_jour(code: str) -> bool:
    """« PAT280916 » est le code d'une sortie (28 septembre 2016) : toutes les récoltes du jour le portent."""
    _, n, suite = _decouper(code)
    if len(n) != 6 or suite:
        return False
    return any(1 <= int(j) <= 31 and 1 <= int(m) <= 12 for j, m in ((n[:2], n[2:4]), (n[4:], n[2:4])))


def comparer_numeros(a: Numeros, b: Numeros) -> tuple[str, str]:
    """→ (« même », « nu », « presque », « contraire » ou « », ce qu'on peut en dire)."""
    communs = {c for c in (a.surs & (b.surs | b.possibles)) | (b.surs & a.possibles) if not _est_un_jour(c)}
    if communs:
        return "même", "même numéro " + ", ".join(sorted(communs))
    A, B = ([_decouper(c) for c in sorted(x.surs) if not _est_un_jour(c)] for x in (a, b))
    nus = (a.nus & (b.nus | {n for _, n, _ in B})) | (b.nus & {n for _, n, _ in A})
    if nus:
        return "nu", "même numéro, écrit sans préfixe : " + ", ".join(sorted(nus))
    memes = [(x, y) for x in A for y in B if x[0] == y[0]]
    for x, y in memes:
        if int(x[1]) == int(y[1]) and (x[2] == y[2] or not (x[2] and y[2])):       # HL2305a et HL2305b : deux récoltes, c'est écrit exprès
            return "presque", f"numéros presque pareils ({''.join(x)} et {''.join(y)})"
    return ("contraire", f"numéros différents ({''.join(memes[0][0])} et {''.join(memes[0][1])})") if memes else ("", "")


# ---------------------------------------------------------------------------
# 2. Une récolte, vue d'un côté ou de l'autre
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Recolte:
    """Ce qui identifie une récolte : une observation à importer, ou une fiche de la base."""
    url: str = ""
    inat: int | None = None
    liees: frozenset = frozenset()        # les autres observations iNaturalist du même spécimen (« Obs iNat liées »)
    jour: date | None = None
    personnes: frozenset = frozenset()
    personne_connue: bool = True          # faux : aucun nom de l'observateur n'est dans la base, donc on ne peut pas dire « quelqu'un d'autre »
    nom: str = ""
    especes: frozenset = frozenset()      # fiches de la Mycoliste
    numeros: Numeros = Numeros()
    photos: tuple = ()


def _simple(texte) -> str:
    sans_accent = "".join(c for c in unicodedata.normalize("NFKD", str(texte or "")) if not unicodedata.combining(c))
    return " ".join(sans_accent.lower().split())


def _jour(valeur) -> date | None:
    try:
        return date.fromisoformat(str(valeur or "")[:10])
    except ValueError:
        return None


def _numeros_inat(texte) -> list[int]:
    return [int(n) for n in re.findall(r"inaturalist\.[a-z.]+/observations/(\d+)", str(texte or ""), re.IGNORECASE)]


def _photos(adresses) -> tuple:
    """(« i12345 » ou « f12345 », adresse) : la même photo garde sa clé d'une taille à l'autre."""
    P = {}
    for u in map(str, adresses):
        if m := re.search(r"/photos/(\d+)/", u):
            P.setdefault("i" + m[1], u)
        elif m := re.search(r"staticflickr\.com/\S*?/(\d+)_", u):
            P.setdefault("f" + m[1], u)
    return tuple(P.items())[:MAX_PHOTOS]


def noms_au_portail(obs: dict, pages: list[dict]) -> list[str]:
    """Les noms de l'observateur dans la base, d'après sa page du Portail du mycologue (cf. app.fetch_portail_pages)."""
    qui = obs.get("user") or {}
    login, numero = (qui.get("login") or "").lower(), str(qui.get("id") or "")
    return [n for p in pages if login and p["inat_login"].lower() == login or numero and p["inat_user_id"] == numero
            for n in (p["nom_complet"], p["alias"]) if n]


def depuis_inaturalist(obs: dict, numero_choisi="", description="", noms=(), options=(), especes=()) -> Recolte:
    """L'observation à importer. `noms` : les noms de l'observateur dans la base ; `options` : les choix de la colonne « Mycologue »."""
    qui = obs.get("user") or {}
    personnes = {_simple(n) for n in (*noms, qui.get("name"), qui.get("login")) if n}
    champs = [x.get("value") for x in obs.get("ofvs") or [] if _RX_CHAMP_NUMERO.search(x.get("name") or "")]
    etiquettes = [t.get("tag") if isinstance(t, dict) else t for t in obs.get("tags") or []]
    return Recolte(
        url=obs.get("uri") or f"https://www.inaturalist.org/observations/{obs['id']}", inat=int(obs["id"]),
        jour=_jour(obs.get("time_observed_at") or obs.get("observed_on")),
        personnes=frozenset(personnes), personne_connue=bool(personnes & {_simple(o) for o in options}),
        nom=(obs.get("taxon") or {}).get("name") or "", especes=frozenset(e for e in especes if e),
        numeros=lire_numeros([numero_choisi, *champs], [obs.get("description"), description], etiquettes),
        photos=_photos(p.get("url") for p in obs.get("photos") or []),
    )


class Colonnes:
    """Les colonnes de la base Observations, trouvées par leur identifiant stable, sinon par leur nom."""
    VOULUES = {  # clé : (identifiant, nom, indispensable)
        "url": (enricher.ID_URL_INAT, enricher.PROP_URL_INAT, True), "date": ("%7B%3FwE", "Date", True),
        "mycologue": ("%3DcrV", "Mycologue", True), "numero": ("%60H%40X", "No° fongarium", True),
        "texte": ("yQuG", "Description rapide", True), "photo": ("ZNey", "URL Photo", True), "macro": ("%3CU%3BI", "Photo macro", True),
        "titre": ("title", "Titre", True), "espece": (enricher.ID_ESPECE, enricher.PROP_ESPECE, False), "micro": ("lndJ", "Photo micro", False),
        "liees": ("fB%3ED", "Obs iNat liées", False), "voucher": ("bb%3E%5D", "Voucher number", False),
        "collecte": ("%3BW%3F%7D", "Collector Field Number", False), "champ": ("D%3Dsp", "field:collection number", False),
    }
    NUMEROS = ("numero", "voucher", "collecte", "champ")

    def __init__(self, schema: dict):
        schema = schema or {}
        par_id = {v.get("id"): k for k, v in schema.items()}
        self.nom = {c: par_id.get(i) or (n if n in schema else None) for c, (i, n, _) in self.VOULUES.items()}
        self.absentes = [n for c, (_, n, exige) in self.VOULUES.items() if exige and not self.nom[c]]
        self.ids = [schema[n]["id"] for n in self.nom.values() if n]
        mycologue = schema.get(self.nom["mycologue"]) or {}
        self.options = [o["name"] for o in (mycologue.get(mycologue.get("type")) or {}).get("options") or []]


def depuis_notion(page: dict, col: Colonnes) -> Recolte:
    def valeur(cle):
        p = (page.get("properties") or {}).get(col.nom[cle]) or {}
        v = p.get(p.get("type"))
        if p.get("type") in ("title", "rich_text"):
            return "".join(x.get("plain_text", "") for x in v or [])
        if p.get("type") == "files":
            return [(x.get("external") or x.get("file") or {}).get("url") or "" for x in v or []]
        return v

    adresse = _numeros_inat(valeur("url"))
    return Recolte(
        url=enricher.lien_fiche(page["id"]), inat=adresse[0] if adresse else None, liees=frozenset(_numeros_inat(valeur("liees"))),
        jour=_jour((valeur("date") or {}).get("start")), personnes=frozenset(filter(None, [_simple((valeur("mycologue") or {}).get("name"))])),
        nom=valeur("titre") or "", especes=frozenset(x["id"] for x in valeur("espece") or []),
        numeros=lire_numeros([valeur(c) for c in col.NUMEROS], [valeur("texte"), valeur("titre")]),
        photos=_photos([valeur("photo") or "", *(valeur("macro") or []), *(valeur("micro") or [])]),
    )


# ---------------------------------------------------------------------------
# 3. Est-ce la même récolte ?
# ---------------------------------------------------------------------------

def _comparer_personnes(o: Recolte, f: Recolte) -> str:
    if o.personnes & f.personnes:
        return "même"
    return "autre" if o.personne_connue and f.personnes else "inconnue"


def _comparer_noms(o: Recolte, f: Recolte) -> str:
    """« espèce », « genre », « genre seul » (l'un des deux s'arrête au genre), « autre », ou « ? » quand un nom manque."""
    if o.especes & f.especes:
        return "espèce"
    a, b = enricher._binome(o.nom), enricher._binome(f.nom)
    if a and a == b:
        return "espèce"
    if enricher._meme_epithete(o.nom, f.nom):          # Peziza badia et Legaliana badia : l'espèce a changé de genre, rien ne se contredit
        return "genre"
    x, y = (_simple(r.nom).split() or ["inconnu"] for r in (o, f))
    if "inconnu" in (x[0], y[0]):
        return "?"
    return "autre" if x[0] != y[0] else "genre seul" if 1 in (len(x), len(y)) else "genre"


def _ecart(o: Recolte, f: Recolte) -> int | None:
    return abs((o.jour - f.jour).days) if o.jour and f.jour else None


def photos_a_comparer(o: Recolte, f: Recolte) -> bool:
    """La même personne (ou une personne inconnue), le même jour ; ou le même numéro, quand la date ou le nom ne suit pas."""
    e = _ecart(o, f)
    meme_jour = e is not None and e <= 1 and _comparer_personnes(o, f) != "autre"
    return bool(o.photos and f.photos) and (meme_jour or comparer_numeros(o.numeros, f.numeros)[0] == "même")


def rapprocher(o: Recolte, f: Recolte, distance: int | None = None) -> tuple[str, list[str]]:
    """→ (DEJA_LA, A_REGARDER ou CREER, les raisons). `distance` : l'écart entre leurs deux photos les plus proches ; None si rien à comparer."""
    if o.inat and f.inat == o.inat:
        return DEJA_LA, ["même observation iNaturalist"]
    if o.inat and o.inat in f.liees:
        return DEJA_LA, ["déjà citée dans « Obs iNat liées » de la fiche"]

    numero, dit = comparer_numeros(o.numeros, f.numeros)
    qui, nom, ecart = _comparer_personnes(o, f), _comparer_noms(o, f), _ecart(o, f)
    meme_jour, meme_image = ecart is not None and ecart <= 1, distance is not None and distance <= MEME_IMAGE
    preuves = [x for x in (dit if numero in ("même", "nu", "presque") else "", "même photo" if meme_image else "", "même jour" if meme_jour else "",
                           "même personne" if qui == "même" else "", "même espèce" if nom == "espèce" else "") if x]
    noms = f"deux noms ({o.nom} et {f.nom})"
    reserves = ["la fiche porte déjà une autre observation iNaturalist"] if f.inat else []

    if numero == "même":
        if not (meme_jour or qui == "même" or meme_image):
            if ecart is not None and qui == "autre":
                return CREER, []                          # un numéro qui a servi à deux récoltes : seul, il ne prouve rien
            return A_REGARDER, preuves + ["ni la date ni la personne ne le confirment"]
        if not meme_image:
            if ecart is not None and (ecart > LOIN or ecart > 1 and nom != "espèce"):
                reserves.append(f"dates à {ecart} jours d'écart")
            if nom == "autre":
                reserves.append(noms)
            if qui == "autre":
                reserves.append("deux personnes")
        return (A_REGARDER if reserves else DEJA_LA), preuves + reserves

    if meme_image and meme_jour and qui != "autre":
        if nom == "autre":
            reserves.append(noms + " : deux organismes sur la même photo ?")
        if numero == "contraire":
            reserves.append(dit)
        if qui == "inconnue":
            reserves.append("personne à confirmer")
        return (A_REGARDER if reserves else DEJA_LA), preuves + reserves

    if numero == "nu" and (qui == "même" or qui == "inconnue" and meme_jour):
        if nom == "autre" and ecart is not None and ecart > LOIN:
            return CREER, []                              # « 0235 » en 2008 et en 2023, deux espèces : tout contredit un numéro sans préfixe
        if not meme_jour:
            reserves.append("dates à confirmer" if ecart is None else f"dates à {ecart} jours d'écart")
        if nom == "autre":
            reserves.append(noms)
        return (A_REGARDER if reserves or qui == "inconnue" else DEJA_LA), preuves + reserves
    if numero == "presque" and meme_jour and qui != "autre":
        return A_REGARDER, preuves + reserves
    if meme_jour and qui == "même" and nom in ("espèce", "genre seul") and numero != "contraire" and not f.inat:
        return A_REGARDER, preuves + (["même genre"] if nom == "genre seul" else []) + ["ni numéro ni photo ne tranche"]
    return CREER, []


# ---------------------------------------------------------------------------
# 4. L'empreinte des photos (jamais les photos elles-mêmes : elles sont à leurs auteurs)
# ---------------------------------------------------------------------------

_B58 = "123456789abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ"
FLICKR_OEMBED = "https://www.flickr.com/services/oembed/"
_EMPREINTES: dict[str, int | None] = {}   # gardées tant que l'application tourne ; None : photo retirée ou privée


def _lien_court_flickr(photo_id: str) -> str:
    n, court = int(photo_id), ""
    while n:
        n, r = divmod(n, 58)
        court = _B58[r] + court
    return f"https://flic.kr/p/{court}"


def _telecharger(adresse: str, **params):
    """La réponse, ou None si la photo n'existe plus ou est privée."""
    for essai in range(3):
        try:
            r = requests.get(adresse, params=params or None, timeout=20)
            if r.status_code == 200:
                return r
            if r.status_code in (401, 403, 404, 410):
                return None
        except requests.RequestException:
            pass
        if essai < 2:
            time.sleep(1 + essai)
    raise Panne("une photo n'a pas pu être lue")


def _vignette(cle: str, adresse: str):
    """La vignette de 240 points, assez pour l'empreinte."""
    if cle[0] == "i":
        return _telecharger(re.sub(r"/(?:original|large|medium|small|square)\.", "/small.", adresse))
    m = re.search(r"^(.*/\d+_[0-9a-f]+)(?:_([a-z0-9]+))?\.\w+$", adresse)
    if m and m[2] in (None, "b", "c", "z", "w", "n", "m") and (r := _telecharger(m[1] + "_m.jpg")):
        return r
    # Flickr protège sa version originale par un autre code : l'adresse de la vignette se demande.
    r = _telecharger(FLICKR_OEMBED, url=_lien_court_flickr(cle[1:]), format="json")
    grande = (r.json() if r else {}).get("url") or ""
    return _telecharger(re.sub(r"(?:_[a-z0-9])?\.jpg$", "_m.jpg", grande)) if "staticflickr" in grande else None


def dhash(octets: bytes) -> int:
    """256 bits : chaque point est-il plus clair que son voisin de droite ? Deux copies recompressées gardent presque la même réponse."""
    image = Image.open(io.BytesIO(octets)).convert("L").resize((17, 16), Image.LANCZOS)
    v = 0
    for y in range(16):
        for x in range(16):
            v = (v << 1) | (image.getpixel((x, y)) > image.getpixel((x + 1, y)))
    return v


def empreinte(photo: tuple) -> int | None:
    cle, adresse = photo
    if cle not in _EMPREINTES:
        r = _vignette(cle, adresse)
        v = dhash(r.content) if r else None
        _EMPREINTES[cle] = v if v is not None and v.bit_count() > 25 else None     # une image presque unie ressemble à toutes les autres
    return _EMPREINTES[cle]


def distance_photos(o: Recolte, f: Recolte) -> int | None:
    if set(dict(o.photos)) & set(dict(f.photos)):
        return 0
    with ThreadPoolExecutor(max_workers=4) as fils:
        A, B = ([e for e in fils.map(empreinte, r.photos) if e is not None] for r in (o, f))
    return min(((a ^ b).bit_count() for a in A for b in B), default=None)


# ---------------------------------------------------------------------------
# 5. Ce que ce serveur vient de créer
# ---------------------------------------------------------------------------

class Registre:
    """Les récoltes en cours de création, ou créées à l'instant. Notion met quelques secondes à les montrer dans une recherche, et l'import en
    traite deux à la fois : sans ce registre, un double clic ou deux observations du même numéro passeraient ensemble."""
    EN_COURS, APRES = 900, 120            # secondes ; passé ce délai, Notion fait foi (une fiche mise à la corbeille se réimporte)

    def __init__(self):
        self._verrou, self._entrees = threading.Lock(), {}

    def entrer(self, recolte: Recolte) -> tuple[object, list[Recolte]]:
        with self._verrou:
            t = time.monotonic()
            self._entrees = {k: x for k, x in self._entrees.items() if x[1] > t}
            autres, jeton = [r for r, _ in self._entrees.values()], object()
            self._entrees[jeton] = (recolte, t + self.EN_COURS)
            return jeton, autres

    def sortir(self, jeton, fiche: str = ""):
        """`fiche` : l'adresse de la fiche créée ; vide si rien n'a été créé, et la place se libère."""
        with self._verrou:
            recolte, _ = self._entrees.pop(jeton, (None, 0))
            if fiche and recolte:
                self._entrees[jeton] = (replace(recolte, url=fiche), time.monotonic() + self.APRES)


REGISTRE = Registre()


# ---------------------------------------------------------------------------
# 6. Le garde-fou
# ---------------------------------------------------------------------------

@dataclass
class Verdict:
    statut: str
    recolte: Recolte
    fiches: list = field(default_factory=list)      # [{"cle", "url", "nom", "raisons", "sans_lien", "son_adresse"}]
    phrase: str = ""
    fiche_creee: str = ""


class GardeFou:
    def __init__(self, token: str, db_id: str, schema: dict, session=None, registre: Registre = REGISTRE, deja_vues: dict | None = None):
        """`deja_vues` : {numéro de l'observation: les clés des fiches qu'un humain a regardées, et qui sont d'autres récoltes}."""
        self.token, self.db_id, self.session, self.registre = token, db_id, session or requests, registre
        self.col, self.deja_vues = Colonnes(schema), deja_vues or {}

    # -- demander à Notion ---------------------------------------------------

    def filtre(self, o: Recolte) -> dict:
        """Tout en une question : l'adresse, les numéros, et les fiches du même jour. Jamais plus étroite que `rapprocher` : une fiche que
        Notion ne rend pas ne peut pas être reconnue."""
        nom = self.col.nom
        ou = [{"property": nom["url"], "url": {"contains": str(o.inat)}}]
        if nom["liees"]:
            ou.append({"property": nom["liees"], "rich_text": {"contains": str(o.inat)}})

        def contient(cle, texte):
            return {"property": nom[cle], "rich_text": {"contains": texte}}

        cases = [c for c in self.col.NUMEROS if nom[c]]
        for code in [*sorted(o.numeros.surs), *sorted(o.numeros.possibles)][:5]:
            p, n, _ = _decouper(code)          # un code au préfixe inconnu (la station FSL01) ne se cherche pas dans les textes : il y est partout
            ou += [contient(c, p + sep + n) for c in cases + ["texte"] * (code in o.numeros.surs) for sep in ("", " ", "-")]
        for qui in (x for x in self.col.options if _simple(x) in o.personnes):
            lui = {"property": nom["mycologue"], "select": {"equals": qui}}
            chiffres = {n for _, n, _ in map(_decouper, o.numeros.surs)} | o.numeros.nus
            for n in sorted(x for x in chiffres if len(x) > 2)[:5]:
                ou += [{"and": [lui, contient(c, n)]} for c in ("numero", "texte")]      # le même numéro, écrit sans son préfixe
        if o.jour:         # toutes les fiches du jour (29 en médiane, 241 au plus) : 356 fiches n'ont pas de mycologue, la règle tranchera
            ou.append({"and": self._autour(o.jour)})
        return {"or": ou}

    def _autour(self, jour: date) -> list[dict]:
        return [{"property": self.col.nom["date"], "date": {sens: (jour + timedelta(days=d)).isoformat()}}
                for sens, d in (("on_or_after", -1), ("on_or_before", 1))]

    def candidates(self, o: Recolte) -> list[Recolte]:
        if self.col.absentes:
            raise Panne("colonne introuvable dans la base : " + ", ".join(self.col.absentes))
        adresse = f"https://api.notion.com/v1/databases/{self.db_id}/query?" + "&".join(f"filter_properties={i}" for i in self.col.ids)
        corps, pages = {"page_size": 100, "filter": self.filtre(o)}, []
        while True:
            rep = self._demander(adresse, corps)
            pages += rep.get("results") or []
            if not rep.get("has_more"):
                return [depuis_notion(p, self.col) for p in pages]
            corps = {**corps, "start_cursor": rep["next_cursor"]}

    def _demander(self, adresse: str, corps: dict) -> dict:
        dit = ""
        for essai in range(5):
            attente = 2 ** essai
            try:
                r = self.session.post(adresse, headers=enricher._headers(self.token), json=corps, timeout=60)
                if r.status_code == 200:
                    return r.json()
                dit = f"code {r.status_code}"
                if r.status_code != 429 and r.status_code < 500:
                    break
                attente = enricher._delai_reprise(r.headers.get("Retry-After"), essai)
            except requests.RequestException as e:
                dit = type(e).__name__
            if essai < 4:
                time.sleep(attente)
        raise Panne(f"Notion n'a pas répondu ({dit})")

    # -- décider -------------------------------------------------------------

    def verifier(self, o: Recolte, recentes=()) -> Verdict:
        try:
            fiches = self.candidates(o)
        except Panne as e:
            return Verdict(PAS_VERIFIEE, o, phrase=str(e))
        connues, vues = {f.inat for f in fiches}, self.deja_vues.get(o.inat) or ()
        trouvees, panne = {DEJA_LA: [], A_REGARDER: []}, ""
        for f in [*fiches, *(r for r in recentes if r.inat not in connues)]:
            cle, son_adresse = f.inat or f.url, o.inat in (f.inat, *f.liees)
            if cle in vues and not son_adresse:
                continue
            statut, raisons = rapprocher(o, f)
            if statut != DEJA_LA and photos_a_comparer(o, f):
                try:
                    statut, raisons = rapprocher(o, f, distance_photos(o, f))
                except Panne as e:
                    panne = str(e)
            if statut != CREER:
                trouvees[statut].append({"cle": cle, "url": f.url, "nom": f.nom, "raisons": raisons, "sans_lien": not f.inat, "son_adresse": son_adresse})
        for statut in (DEJA_LA, A_REGARDER):
            if trouvees[statut]:
                return Verdict(statut, o, trouvees[statut])
        return Verdict(PAS_VERIFIEE, o, phrase=panne) if panne else Verdict(CREER, o)

    @contextmanager
    def passage(self, o: Recolte):
        """Vérifie, puis garde la place pendant la création. L'appelant pose `verdict.fiche_creee` dès que Notion a rendu la fiche."""
        jeton, recentes = self.registre.entrer(o)
        verdict = None
        try:
            verdict = self.verifier(o, recentes)
            yield verdict
        finally:
            self.registre.sortir(jeton, verdict.fiche_creee if verdict else "")


# ---------------------------------------------------------------------------
# 7. Ce qu'on montre à la fin de l'import
# ---------------------------------------------------------------------------

TITRES = {
    A_REGARDER: "🔎 À regarder : est-ce la même récolte ?",
    DATE_DOUTEUSE: "📅 Date à vérifier : quel jour a-t-elle été récoltée ?",
    DEJA_LA: "✅ Déjà dans la base",
    PAS_VERIFIEE: "⏳ Pas vérifiées : relance l'import plus tard",
}


def bilan(retenues: list[Verdict]) -> str:
    """Les récoltes pour lesquelles rien n'a été créé : pourquoi, et les liens des deux côtés."""
    md, blocs = enricher._md, []
    for statut, titre in TITRES.items():
        lignes = []
        for v in sorted((v for v in retenues if v.statut == statut), key=lambda v: _simple(v.recolte.nom)):
            o = v.recolte
            ligne = f"- **{md(o.nom or 'Sans nom')}**{f' ({o.jour})' if o.jour else ''} · [observation iNaturalist]({o.url})"
            for f in v.fiches:
                ou = "observation du même import" if "inaturalist" in f["url"] else "fiche Notion"
                ligne += f"\n  - [{ou} : {md(f['nom'] or 'sans titre')}]({f['url']}) · {md(', '.join(f['raisons']))}"
                if statut == DEJA_LA and f["sans_lien"]:
                    ligne += ". Cette fiche n'a pas son adresse iNaturalist : tu peux l'y coller"
            lignes.append(ligne + (f" · {md(v.phrase)}" if v.phrase else ""))
        if lignes:
            blocs.append("\n".join([f"**{titre}** ({len(lignes)})", "", *lignes]))
    return "\n\n".join(blocs)
