"""Une récolte qui a déjà sa fiche n'en reçoit pas une deuxième (audit du 2026-12-29 : 681 fiches en trop).

Sans réseau : une petite base Notion en mémoire applique vraiment le filtre envoyé, et l'import (`import_worker`, lu dans app.py) y écrit.
Lance : `pytest test_garde_fou.py` OU `python test_garde_fou.py`.
"""
import ast
import dataclasses
import io
import itertools
import random
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote

from PIL import Image

import dates_recolte
import enricher
import garde_fou as g

APP = (Path(__file__).parent / "app.py").read_text(encoding="utf-8")
ANA = {"id": 1, "login": "ana_morel", "name": "Ana Morel"}
LUC = {"id": 2, "login": "luc_cepe", "name": "Luc Cèpe"}
JOUR = date(2008, 7, 12)

# ── Une petite base Notion ───────────────────────────────────────────────────

_TYPES = {"URL Inaturalist": ("O%5BMU", "url"), "Date": ("%7B%3FwE", "date"), "Mycologue": ("%3DcrV", "select"), "No° fongarium": ("%60H%40X", "rich_text"),
          "Description rapide": ("yQuG", "rich_text"), "URL Photo": ("ZNey", "url"), "Photo macro": ("%3CU%3BI", "files"), "Titre": ("title", "title"),
          "Espèce": ("MSG%3E", "relation"), "Obs iNat liées": ("fB%3ED", "rich_text")}
SCHEMA = {n: {"id": i, "type": t, t: {}} for n, (i, t) in _TYPES.items()}
SCHEMA["Mycologue"]["select"] = {"options": [{"name": n} for n in ("Ana Morel", "Luc Cèpe", "Rose Girolle")]}


class Rep:
    def __init__(self, code=200, corps=None, contenu=b""):
        self.status_code, self._corps, self.content, self.headers = code, corps, contenu, {}

    def json(self):
        return self._corps


class Base:
    """La base Observations : elle répond aux questions du garde-fou et reçoit les fiches de l'import."""

    def __init__(self, *fiches, pannes=0):
        self.fiches, self.pannes, self.questions, self.pages = [], pannes, 0, self
        for f in fiches:
            self.ajouter(**f)

    def ajouter(self, titre="", url=None, jour=JOUR, qui="Ana Morel", numero="", texte="", photo=None, espece=(), liees=""):
        self.create({}, {"Titre": {"title": [{"text": {"content": titre}}]}, "URL Inaturalist": {"url": url},
                         "Date": {"date": {"start": jour.isoformat()} if jour else None}, "Mycologue": {"select": {"name": qui} if qui else None},
                         "No° fongarium": {"rich_text": [{"text": {"content": numero}}]}, "Description rapide": {"rich_text": [{"text": {"content": texte}}]},
                         "Obs iNat liées": {"rich_text": [{"text": {"content": liees}}]}, "URL Photo": {"url": photo},
                         "Espèce": {"relation": [{"id": e} for e in espece]}})

    def create(self, parent, properties, children=None):
        page = {"id": f"00000000-0000-0000-0000-{len(self.fiches):012d}", "url": "https://www.notion.so/x", "properties": {}}
        for nom, (_, t) in _TYPES.items():
            v = (properties.get(nom) or {}).get(t)
            page["properties"][nom] = {"type": t, t: [{**x, "plain_text": x["text"]["content"]} for x in v or []] if t in ("title", "rich_text") else v}
        self.fiches.append(page)
        return page

    def update(self, page_id, properties):
        pass

    def post(self, adresse, headers=None, json=None, timeout=None):
        self.questions += 1
        if self.pannes:
            self.pannes -= 1
            return Rep(503)
        return Rep(200, {"results": [p for p in self.fiches if self._repond(p["properties"], json["filter"])], "has_more": False})

    def _repond(self, props, f):
        if "or" in f:
            return any(self._repond(props, x) for x in f["or"])
        if "and" in f:
            return all(self._repond(props, x) for x in f["and"])
        case = props[f["property"]]
        v, (sens, x) = case[case["type"]], next(iter(f[case["type"]].items()))      # un type de filtre qui n'est pas celui de la colonne échoue
        if case["type"] == "rich_text":
            v = "".join(m["plain_text"] for m in v)
        if sens == "is_empty":
            return not v
        if case["type"] == "date":
            j = ((v or {}).get("start") or "")[:10]
            return bool(j) and (j >= x if sens == "on_or_after" else j <= x)
        return {"contains": lambda: x.lower() in (v or "").lower(), "equals": lambda: (v or {}).get("name") == x}[sens]()


# ── Des photos, et des observations iNaturalist ──────────────────────────────

def _image(graine, qualite=90, taille=240):
    """Une photo : la même graine donne la même scène, la qualité et la taille changent d'une copie à l'autre."""
    hasard = random.Random(graine)
    petite = Image.new("L", (12, 12))
    petite.putdata([hasard.randrange(256) for _ in range(144)])
    octets = io.BytesIO()
    petite.resize((taille, taille), Image.BICUBIC).save(octets, "JPEG", quality=qualite)
    return octets.getvalue()


@contextmanager
def _photos(**par_numero):
    """Le site de photos : {numéro de la photo: ses octets, ou None si la lecture échoue}."""
    def telecharger(adresse, **params):
        n = next((k for k in par_numero if k[1:] in adresse), None)
        if n is None:
            return None
        if par_numero[n] is None:
            raise g.Panne("une photo n'a pas pu être lue")
        return Rep(contenu=par_numero[n])
    vrai, g._telecharger = g._telecharger, telecharger
    g._EMPREINTES.clear()
    try:
        yield
    finally:
        g._telecharger = vrai
        g._EMPREINTES.clear()


def _obs(numero_inat=500, nom="Russula paludosa", jour=JOUR, qui=ANA, texte="", etiquettes=(), photo=None, champs=()):
    return {"id": numero_inat, "uri": f"https://www.inaturalist.org/observations/{numero_inat}", "user": qui, "taxon": {"id": 9, "name": nom},
            "observed_on": datetime(jour.year, jour.month, jour.day), "time_observed_at": None, "description": texte, "tags": list(etiquettes),
            "photos": [{"id": photo, "url": f"https://inaturalist-open-data.s3.amazonaws.com/photos/{photo}/square.jpg"}] if photo else [],
            "ofvs": [{"name": n, "value": v} for n, v in champs]}


def _garde(base, **plus):
    return g.GardeFou("jeton", "db", SCHEMA, session=base, registre=plus.pop("registre", None) or g.Registre(), **plus)


def _verdict(base, obs, **plus):
    garde = _garde(base, **plus)
    return garde.verifier(g.depuis_inaturalist(obs, options=garde.col.options))


@contextmanager
def _sans_attente():
    dormir, time.sleep = time.sleep, lambda s: None
    try:
        yield
    finally:
        time.sleep = dormir


# ── L'import lui-même, lu dans app.py ────────────────────────────────────────

def _import_worker():
    noeud = next(n for n in ast.walk(ast.parse(APP)) if isinstance(n, ast.FunctionDef) and n.name == "import_worker")
    espace = {"dataclasses": dataclasses, "dates_recolte": dates_recolte, "time": time, "random": random, "quote": quote, "enricher": enricher, "garde_fou": g, "NOTION_TOKEN": "jeton",
              "auto_etat_identification": lambda nom: "", "APIResponseError": type("APIResponseError", (Exception,), {}), "print": lambda *a, **k: None}
    exec(compile(ast.Module([noeud], []), "app.py", "exec"), espace)
    return espace["import_worker"]


def _importer(base, *lot, garde=None, notion=None, voisines=None, schema=SCHEMA, description=None):
    """Importe un lot, comme le bouton. → [(réussite, erreur, retenue)]"""
    garde, worker = garde or _garde(base), _import_worker()
    return [worker({"Taxon": o["taxon"]["name"], "ID": str(o["id"]), "No° Fongarium": "", "Description": o["description"] if description is None else description,
                    "_is_new": True}, o, "", "", "db", schema, notion or base, "No° fongarium", garde, voisines or dates_recolte.Voisines(lot)) for o in lot]


# ── Les cas demandés ─────────────────────────────────────────────────────────

def test_une_vraie_recolte_neuve_passe():
    base = Base({"titre": "Amanita fulva", "numero": "HL0030", "url": "https://www.inaturalist.org/observations/7"})
    ((reussite, erreur, retenue),) = _importer(base, _obs(texte="HL0031", nom="Russula paludosa"))
    assert reussite and not erreur and retenue is None and len(base.fiches) == 2


def test_un_import_relance_ne_cree_rien():
    """Deux passages à sept minutes : le tableau à l'écran dit encore « nouvelle », Notion dit le contraire."""
    base, lot = Base(), [_obs(1), _obs(2, nom="Amanita fulva")]
    _importer(base, *lot)
    assert len(base.fiches) == 2
    relance = _importer(base, *lot)                                         # un registre neuf : seule la question en direct protège
    assert len(base.fiches) == 2 and [r.statut for _, _, r in relance] == [g.DEJA_LA] * 2
    assert relance[0][2].fiches[0]["raisons"] == ["même observation iNaturalist"]
    # une adresse collée à la main, avec sa majuscule, sur une fiche dont ni la date ni la personne ne suivent
    collee = Base({"titre": "Amanita fulva", "jour": date(2020, 1, 1), "qui": "Rose Girolle", "url": "https://www.iNaturalist.org/observations/500"})
    assert _verdict(collee, _obs(500)).statut == g.DEJA_LA


def test_une_recolte_entree_par_flickr_est_reconnue_a_son_numero():
    flickr = {"titre": "Russula paludosa", "texte": "Québec, 12 juillet 2008\nHL0026"}      # ni adresse iNaturalist, ni case « No° fongarium »
    for ecrit in ({"texte": "HL0026"}, {"etiquettes": ["HL0026 Russula paludosa"]}, {"champs": [("Voucher Number", "HL 0026")]}, {"texte": "0026"}):
        v = _verdict(Base(flickr), _obs(**ecrit))
        assert v.statut == g.DEJA_LA and v.fiches[0]["sans_lien"], ecrit
    assert _verdict(Base({**flickr, "texte": "", "numero": "HL0026"}), _obs(texte="HL0026", jour=date(2008, 7, 13))).statut == g.DEJA_LA
    # le même jour suffit, même si la fiche est au nom d'un autre : on regarde
    assert _verdict(Base({**flickr, "qui": "Rose Girolle"}), _obs(texte="HL0026")).statut == g.A_REGARDER


def test_un_numero_reutilise_ne_prouve_rien_seul():
    ailleurs = {"titre": "Amanita fulva", "numero": "JL0026", "qui": "Rose Girolle", "jour": date(2019, 9, 1)}
    assert _verdict(Base(ailleurs), _obs(texte="JL0026")).statut == g.CREER                 # ni la date ni la personne
    lui = {**ailleurs, "qui": "Ana Morel"}
    v = _verdict(Base(lui), _obs(texte="JL0026"))                                           # la même personne, onze ans plus tard
    assert v.statut == g.A_REGARDER and "dates à 4068 jours d'écart" in v.fiches[0]["raisons"]


def test_les_zeros_d_un_numero_comptent():
    assert g.lire_numeros(["HL0076"]).surs == {"HL0076"} and g.lire_numeros(["HL076"]).surs == {"HL076"}
    ancienne = {"titre": "Boletus edulis", "numero": "HL0076", "jour": date(2008, 7, 18)}
    assert _verdict(Base(ancienne), _obs(texte="HL076", jour=date(2020, 7, 18))).statut == g.CREER
    assert _verdict(Base(ancienne), _obs(texte="HL0076", nom="Boletus edulis", jour=date(2008, 7, 18))).statut == g.DEJA_LA
    # le même jour, un zéro de moins peut être une faute de frappe : on regarde
    assert _verdict(Base(ancienne), _obs(texte="HL076", nom="Boletus edulis", jour=date(2008, 7, 18))).statut == g.A_REGARDER


def test_la_meme_photo_sans_numero():
    fiche = {"titre": "Russula paludosa", "photo": "https://live.staticflickr.com/65535/777001_abc123_b.jpg"}
    with _photos(i888001=_image("scène"), f777001=_image("scène", qualite=55, taille=200)):
        v = _verdict(Base(fiche), _obs(photo=888001))
        assert v.statut == g.DEJA_LA and "même photo" in v.fiches[0]["raisons"]
        assert _verdict(Base({**fiche, "jour": date(2008, 8, 30)}), _obs(photo=888001)).statut == g.CREER       # un autre jour : pas comparée
        assert _verdict(Base({**fiche, "titre": "Mycena haematopus"}), _obs(photo=888001)).statut == g.A_REGARDER   # deux organismes ?
    with _photos(i888001=_image("scène"), f777001=_image("autre scène")):
        assert _verdict(Base({**fiche, "titre": "Mycena haematopus"}), _obs(photo=888001)).statut == g.CREER
    with _photos(i888001=None, f777001=None):                      # d'un autre jour, les photos ne sont même pas demandées
        assert _verdict(Base({**fiche, "numero": "HL0099", "jour": date(2011, 8, 30)}), _obs(photo=888001, texte="HL099")).statut == g.CREER


def test_une_phrase_de_lieu_commune_ne_prouve_rien():
    lieu = "Sous sapins et épinettes, bord du sentier, parc du Grand Lac, secteur de la rivière"
    fiche = {"titre": "Amanita fulva", "qui": "Luc Cèpe", "texte": lieu}
    ((reussite, _, retenue),) = _importer(base := Base(fiche), _obs(qui=LUC, texte=lieu))
    assert reussite and retenue is None and len(base.fiches) == 2


# ── Le doute ─────────────────────────────────────────────────────────────────

def test_meme_jour_meme_espece_sans_numero_se_regarde():
    fiche = {"titre": "Russula paludosa"}
    v = _verdict(Base(fiche), _obs())
    assert v.statut == g.A_REGARDER and v.fiches[0]["raisons"][-1] == "ni numéro ni photo ne tranche"
    assert _verdict(Base({**fiche, "titre": "Russula"}), _obs()).statut == g.A_REGARDER                       # l'un des deux s'arrête au genre
    for autre in ({"titre": "Russula aeruginea"}, {"url": "https://www.inaturalist.org/observations/7"}, {"qui": "Rose Girolle"},
                  {"jour": date(2008, 7, 20)}, {"numero": "HL0031"}):
        assert _verdict(Base({**fiche, **autre}), _obs(texte="HL0030")).statut == g.CREER, autre


def test_une_fiche_qui_porte_une_autre_observation_se_regarde():
    base = Base({"titre": "Russula paludosa", "numero": "HL0026", "url": "https://www.inaturalist.org/observations/7"})
    ((reussite, _, retenue),) = _importer(base, _obs(texte="HL0026"))
    assert reussite is None and retenue.statut == g.A_REGARDER and len(base.fiches) == 1


def test_une_observation_deja_citee_ne_se_force_pas():
    """« Obs iNat liées » dit déjà que c'est la même récolte : l'écran ne la propose pas, et l'avoir cochée n'y change rien."""
    citee = Base({"titre": "Russula paludosa", "url": "https://www.inaturalist.org/observations/7", "liees": "https://www.inaturalist.org/observations/500"})
    v, autre = _verdict(citee, _obs()), _verdict(citee, _obs(501))
    assert v.statut == g.DEJA_LA and _verdict(citee, _obs(), deja_vues={500: {7}}).statut == g.DEJA_LA
    a_voir = _verdict(Base({"titre": "Russula paludosa"}), _obs(502))
    affectation = next(n for n in ast.walk(ast.parse(APP)) if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "a_trancher")
    assert list(eval(ast.unparse(affectation.value), {"retenues": [v, a_voir, autre]})) == [502]


def test_la_question_ramene_tout_ce_que_la_regle_retiendrait():
    """Une fiche que Notion ne rend pas ne peut pas être reconnue : 356 fiches n'ont pas de mycologue, d'autres sont au nom de quelqu'un d'autre."""
    numeros = [("", {}), ("HL0026", {"numero": "HL0026"}), ("HL0026", {"texte": "HL 0026"}), ("HL0026", {"numero": "0026"}), ("0026", {"texte": "HL-0026"}),
               ("0026", {"numero": "0026"}), ("HL0026", {"numero": "HL026"}), ("HL026", {"numero": "HL0026"}), ("ZZQ0026", {"numero": "ZZQ0026"})]
    jours = [JOUR, date(2008, 7, 13), date(2008, 7, 17), date(2010, 7, 17), None]
    oubliees = []
    for (ecrit, case), jour, qui_o, qui_f, url, titre in itertools.product(
            numeros, jours, (ANA, {"id": 9, "login": "zz", "name": ""}), ("Ana Morel", "Rose Girolle", None),
            (None, "https://www.inaturalist.org/observations/7"), ("Russula paludosa", "Mycena haematopus")):
        garde = _garde(Base({"titre": titre, "qui": qui_f, "jour": jour, "url": url, **case}))
        o = g.depuis_inaturalist(_obs(qui=qui_o, texte=ecrit, photo=1), options=garde.col.options)
        f = replace(g.depuis_notion(garde.session.fiches[0], garde.col), photos=(("f2", ""),))
        for distance in (None, 10) if g.photos_a_comparer(o, f) else (None,):
            if g.rapprocher(o, f, distance)[0] != g.CREER and not garde.candidates(o):
                oubliees.append((ecrit, case, jour, qui_o["login"], qui_f, url, titre, distance))
    assert not oubliees, (len(oubliees), oubliees[:3])


def test_une_ligne_de_diezes_ne_fige_pas_l_import():
    for ligne in ("#" * 24 + "a", "no " * 40 + "a", "de" * 60 + "!", "- # " * 30 + "a"):
        debut = time.monotonic()
        assert g.lire_numeros([], [ligne]) == g.Numeros()
        assert time.monotonic() - debut < 0.5, ligne
    assert g.lire_numeros([], ["#### No de fongarium : # HL0026 ####"]).surs == {"HL0026"}


def test_un_observateur_sous_un_autre_nom():
    fiche = {"titre": "Russula paludosa", "qui": "Rose Girolle", "texte": "0026"}
    rose = {"id": 3, "login": "rgirolle", "name": ""}
    obs = _obs(qui=rose, texte="0026")
    pages = [{"inat_login": "RGirolle", "inat_user_id": "", "nom_complet": "Rose Girolle", "alias": ""}]
    assert g.noms_au_portail(obs, pages) == ["Rose Girolle"] and g.noms_au_portail(_obs(), pages) == []
    garde = _garde(Base(fiche))
    assert garde.verifier(g.depuis_inaturalist(obs, noms=["Rose Girolle"], options=garde.col.options)).statut == g.DEJA_LA
    assert _verdict(Base(fiche), obs).statut == g.A_REGARDER       # inconnu de la base sous ce nom : la même récolte ? un humain tranche


def test_ce_qui_n_est_pas_un_numero_de_recolte():
    n = g.lire_numeros([], ["Même site que HRL4173\n*FSL01\nPAT280916\n2024"])
    assert n.surs == {"PAT280916"} and n.possibles == {"FSL01"} and not n.nus
    assert g.comparer_numeros(n, n)[0] == ""                       # le code d'une sortie, une station : toutes les récoltes du jour les portent
    assert g.comparer_numeros(g.lire_numeros(["HL2305a"]), g.lire_numeros(["HL2305b"]))[0] == "contraire"


# ── Ne pas savoir, c'est ne pas créer ────────────────────────────────────────

def test_sans_reponse_rien_n_est_cree():
    with _sans_attente():
        base = Base(pannes=5)
        ((reussite, _, retenue),) = _importer(base, _obs())
        assert reussite is None and retenue.statut == g.PAS_VERIFIEE and not base.fiches and base.questions == 5
        assert _importer(Base(pannes=2), _obs())[0][0]             # une panne passagère : on redemande
    sans_colonne = g.GardeFou("jeton", "db", {k: v for k, v in SCHEMA.items() if k != "No° fongarium"}, session=Base(), registre=g.Registre())
    assert "No° fongarium" in sans_colonne.verifier(g.depuis_inaturalist(_obs())).phrase
    fiche = {"titre": "Mycena haematopus", "photo": "https://live.staticflickr.com/65535/777001_abc123_b.jpg"}
    with _photos(i888001=_image("scène"), f777001=None):
        assert _verdict(Base(fiche), _obs(photo=888001)).statut == g.PAS_VERIFIEE


def test_deux_clics_ou_deux_observations_en_meme_temps():
    """Notion ne montre pas tout de suite une fiche neuve : le registre du serveur couvre ce délai."""
    aveugle, registre = Base(), g.Registre()
    garde = _garde(aveugle, registre=registre)
    o, jumelle = (g.depuis_inaturalist(_obs(i, texte="HL0026"), options=garde.col.options) for i in (500, 501))
    with garde.passage(o) as premier:
        assert premier.statut == g.CREER
        with garde.passage(o) as second:                           # double clic, pendant la création
            assert second.statut == g.DEJA_LA
        premier.fiche_creee = "https://app.notion.com/p/1"
    with garde.passage(jumelle) as v:                              # la même récolte, versée deux fois sur iNaturalist
        assert v.statut == g.A_REGARDER and v.fiches[0]["url"] == "https://app.notion.com/p/1"
    garde = _garde(aveugle)
    (un, _, _), (deux, _, retenue) = _importer(aveugle, _obs(), _obs(), garde=garde, notion=Base())       # par l'import : la fiche créée est notée
    assert un and deux is None and retenue.statut == g.DEJA_LA
    autre = g.Registre()
    try:
        with _garde(aveugle, registre=autre).passage(o):
            raise RuntimeError("Notion a refusé la fiche")
    except RuntimeError:
        pass
    with _garde(aveugle, registre=autre).passage(o) as v:
        assert v.statut == g.CREER                                 # rien n'a été créé : la place est libre


def test_une_creation_refusee_se_dit_et_se_reprend():
    class Refus(Base):
        def create(self, *a, **k):
            raise RuntimeError("refusé")
    base = Base()
    garde = _garde(base)
    ((reussite, erreur, retenue),) = _importer(base, _obs(), garde=garde, notion=Refus())
    assert reussite is None and "refusé" in erreur and retenue is None
    assert _importer(base, _obs(), garde=garde)[0][0]


def test_ce_qu_un_humain_a_regarde_peut_entrer():
    base = Base({"titre": "Russula paludosa"}, {"titre": "Russula paludosa"})
    v = _verdict(base, _obs())
    assert v.statut == g.A_REGARDER and len(v.fiches) == 2
    vues = {500: {f["cle"] for f in v.fiches}}
    assert _verdict(base, _obs(), deja_vues=vues).statut == g.CREER
    assert _verdict(base, _obs(), deja_vues={500: {v.fiches[0]["cle"]}}).statut == g.A_REGARDER      # l'autre fiche n'a pas été regardée
    assert _verdict(base, _obs(501), deja_vues=vues).statut == g.A_REGARDER
    base.ajouter("Russula paludosa", url="https://www.inaturalist.org/observations/500")
    assert _verdict(base, _obs(), deja_vues={500: vues[500] | {500}}).statut == g.DEJA_LA             # sa propre adresse l'emporte toujours


# ── Ce que Mathias voit ──────────────────────────────────────────────────────

def test_le_bilan_donne_les_liens_des_deux_cotes():
    a_voir = _verdict(Base({"titre": "Russula paludosa"}), _obs(500))
    la = _verdict(Base({"titre": "Russula paludosa", "numero": "HL0026"}), _obs(501, texte="HL0026"))
    date_douteuse = g.Verdict(g.DATE_DOUTEUSE, g.depuis_inaturalist(_obs(503)), phrase="son texte donne plusieurs dates")
    texte = g.bilan([la, a_voir, date_douteuse, g.Verdict(g.PAS_VERIFIEE, g.depuis_inaturalist(_obs(502)), phrase="Notion n'a pas répondu (code 503)")])
    assert [t in texte for t in g.TITRES.values()] == [True] * 4 and texte.index("À regarder") < texte.index("Déjà dans la base")
    for lien in ("https://www.inaturalist.org/observations/500", "https://www.inaturalist.org/observations/501", a_voir.fiches[0]["url"], "code 503"):
        assert lien in texte
    assert texte.count("tu peux l'y coller") == 1 and g.bilan([]) == ""


def test_l_app_ne_cree_une_fiche_que_derriere_le_garde_fou():
    arbre = ast.parse(APP)
    cree = lambda n: [x for x in ast.walk(n) if isinstance(x, ast.Attribute) and x.attr == "create" and getattr(x.value, "attr", "") == "pages"]
    derriere = [n for n in ast.walk(arbre) if isinstance(n, ast.With) and "garde.passage" in ast.unparse(n.items[0])]
    assert len(cree(arbre)) == 1 and len(derriere) == 1 and len(cree(derriere[0])) == 1
    boutons = [n for n in ast.walk(arbre) if isinstance(n, ast.If) and "Importer vers Notion" in ast.unparse(n.test)]
    assert "garde_fou.bilan" in APP and "garde_fou.bilan" not in ast.unparse(boutons[0])     # hors du bouton : un clic ailleurs ne l'efface pas


# ── Les photos ───────────────────────────────────────────────────────────────

def test_la_vignette_flickr_d_une_version_originale_se_demande():
    """16 984 fiches pointent la version originale (_o) : Flickr la protège par un autre code, la vignette ne se devine pas."""
    demandes = []

    def telecharger(adresse, **params):
        demandes.append((adresse, params.get("url")))
        return Rep(corps={"url": "https://live.staticflickr.com/1/777001_vrai_b.jpg"}, contenu=_image("scène"))
    vrai, g._telecharger = g._telecharger, telecharger
    g._EMPREINTES.clear()
    try:
        assert g.empreinte(("f777001", "https://live.staticflickr.com/1/777001_5ec4e7_o.jpg")) == g.dhash(_image("scène"))
        assert demandes == [(g.FLICKR_OEMBED, "https://flic.kr/p/4YYz"), ("https://live.staticflickr.com/1/777001_vrai_m.jpg", None)]
        g.empreinte(("f777001", "peu importe"))
        assert len(demandes) == 2                                  # une photo ne se lit qu'une fois
    finally:
        g._telecharger = vrai
        g._EMPREINTES.clear()


# ── Runner autonome (sans pytest) ────────────────────────────────────────────

if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failures = 0
    for t in tests:
        try:
            t()
            print(f"  [OK]   {t.__name__}")
        except AssertionError as e:
            failures += 1
            print(f"  [FAIL] {t.__name__} -- {e!r}")
    print(f"\n{len(tests) - failures}/{len(tests)} tests OK")
    raise SystemExit(1 if failures else 0)
