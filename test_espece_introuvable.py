"""Une espèce que la Mycoliste n'a pas ne laisse plus la case « Espèce » vide en silence (audit du 2026-12-29 : 859 fiches).

Trois points : le dire à celui qui importe, proposer un ancien nom au lieu de le relier, rattraper une fiche vide à partir
de ce qu'iNaturalist dit aujourd'hui. Purs, sans réseau : Notion et iNaturalist sont remplacés par des doublures.
Lance : `pytest test_espece_introuvable.py` OU `python test_espece_introuvable.py`.
"""
from contextlib import contextmanager

import enricher

MOUNCEAE, MUSCARIA, TREMELLOSA, FROSTII, FROSTII_SL = "p-mounceae", "p-muscaria", "p-tremellosa", "p-frostii", "p-frostii-sl"
STATION = "p-station"


def _cartes(**plus):
    """Une petite Mycoliste : numéro 1 = Amanita muscaria, 2 = Phlebia tremellosa (ancien nom Merulius tremellosus)…"""
    noms = {MUSCARIA: ("Amanita muscaria", 1), TREMELLOSA: ("Phlebia tremellosa", 2), MOUNCEAE: ("Fomitopsis mounceae", 3),
            FROSTII: ("Butyriboletus frostii", 4), FROSTII_SL: ("Butyriboletus frostii s.l.", None)}
    return {"species_map": {n.lower(): p for p, (n, _) in noms.items()},
            "taxon_id_map": {t: p for p, (_, t) in noms.items() if t},
            "fiches_map": {p: {"nom": n, "taxon_id": t} for p, (n, t) in noms.items()},
            "old_names_map": {"merulius tremellosus": [TREMELLOSA], "fomitopsis pinicola": [MOUNCEAE],
                              "boletus frostii": [FROSTII, FROSTII_SL]},
            "sens_large_map": {FROSTII: FROSTII_SL}, "station_map": {"FSL01": STATION}, **plus}


class _Rep:
    def __init__(self, code=200, corps=None, entetes=None):
        self.status_code, self._corps, self.headers, self.text = code, corps, entetes or {}, "refusé"

    def json(self):
        return self._corps


@contextmanager
def _remplace(**doublures):
    gardes = {k: getattr(enricher, k) for k in doublures}
    for k, v in doublures.items():
        setattr(enricher, k, v)
    try:
        yield
    finally:
        for k, v in gardes.items():
            setattr(enricher, k, v)


def _importer(nom, notes="", taxon_id=None, cartes=None, ecriture=200):
    """Un import. → (réussi, message, rapport, colonnes écrites)."""
    ecrit, rapport = {}, {}

    def ecrire(token, page_id, props, session=None):
        if isinstance(ecriture, Exception):
            raise ecriture
        if ecriture == 200:
            ecrit.update(props)
        return _Rep(ecriture)

    with _remplace(_notion_patch_with_retry=ecrire):
        try:
            ok, msg = enricher.resolve_and_update_relations("obs", nom, notes, cartes or _cartes(), "jeton", taxon_id=taxon_id, rapport=rapport)
        except RuntimeError as e:
            ok, msg = None, str(e)
    return ok, msg, rapport, ecrit


# ── 1. Le dire à celui qui importe ───────────────────────────────────────────

def test_une_espece_introuvable_est_dite_sans_code_terrain():
    # cas mesuré n° 1 : la réponse était (False, "Rien à résoudre"), que l'écran ignorait
    ok, msg, rapport, ecrit = _importer("Agaricus inventus", "une récolte")
    assert ok is False and ecrit == {} and msg != "Rien à résoudre" and "Agaricus inventus" in msg
    assert rapport["cas"] == enricher.CAS_INTROUVABLE and rapport["nom"] == "Agaricus inventus" and rapport["propositions"] == []


def test_une_espece_introuvable_est_dite_meme_quand_la_station_est_trouvee():
    # cas mesuré n° 2 : la réponse était True, rien ne distinguait cette fiche d'une réussite
    ok, _, rapport, ecrit = _importer("Agaricus inventus", "*FSL01 une récolte")
    assert ok is True and list(ecrit) == [enricher.PROP_STATION]
    assert rapport["cas"] == enricher.CAS_INTROUVABLE


def test_une_espece_reliee_laisse_le_rapport_vide():
    for nom, numero in (("Amanita muscaria", None), ("Nom inconnu ici", 1), ("Amanita muscaria var. guessowii", None)):
        ok, _, rapport, ecrit = _importer(nom, taxon_id=numero)
        assert ok and rapport == {} and ecrit[enricher.PROP_ESPECE] == {"relation": [{"id": MUSCARIA}]}, nom


def test_une_mycoliste_non_chargee_ne_fait_pas_passer_les_especes_pour_absentes():
    _, _, rapport, _ = _importer("Amanita muscaria", cartes={"species_map": {}, "taxon_id_map": {}, "_errors": ["Mycoliste: 503"]})
    assert rapport["cas"] == enricher.CAS_A_REPRENDRE


def test_une_ecriture_refusee_ou_en_panne_est_dite():
    for ecriture in (400, RuntimeError("Échec après 5 tentatives")):
        ok, _, rapport, _ = _importer("Amanita muscaria", ecriture=ecriture)
        assert not ok and rapport["cas"] == enricher.CAS_A_REPRENDRE, ecriture


def test_une_observation_sans_identification_n_est_pas_un_nom_a_ajouter():
    for nom in ("Inconnu", "", None):
        assert _importer(nom)[2]["cas"] == enricher.CAS_SANS_NOM, nom


def test_la_liste_montree_donne_chaque_nom_et_le_lien_de_chaque_fiche():
    rapports = [{**_importer(n)[2], "url": u} for n, u in (("Agaricus inventus", "https://n/1"), ("Agaricus inventus", "https://n/2"),
                                                          ("Merulius tremellosus", "https://n/3"), ("Boletus [x]", "https://n/4"))]
    md = enricher.markdown_sans_espece(rapports)
    assert "**Noms absents de la Mycoliste** (3)" in md
    assert md.count("Agaricus inventus") == 1 and "[fiche 1](https://n/1), [fiche 2](https://n/2)" in md
    assert "[Phlebia tremellosa](https://app.notion.com/p/ptremellosa)" in md and "[fiche](https://n/3)" in md
    assert "Boletus \\[x\\]" in md
    assert enricher.markdown_sans_espece([]) == ""
    doute = {"nom": "x", "cas": enricher.CAS_A_CONFIRMER, "phrase": "le titre dit Boletus [y]", "propositions": [], "url": "https://n/5"}
    assert "le titre dit Boletus \\[y\\]" in enricher.markdown_sans_espece([doute])


# ── 2. Les anciens noms ──────────────────────────────────────────────────────

def test_les_anciens_noms_separes_par_une_barre_sont_lus():
    assert enricher.couper_anciens_noms("Collybia nuda / Clitocybe nuda, Tricholoma nudum ; Lepista nuda /") == \
        ["collybia nuda", "clitocybe nuda", "tricholoma nudum", "lepista nuda"]
    assert enricher.couper_anciens_noms("") == []


def test_le_chargement_garde_toutes_les_fiches_d_un_meme_ancien_nom():
    # 75 anciens noms visent plusieurs taxons (mesuré le 2026-12-29) : la dernière fiche lue effaçait les autres
    def page(pid, nom, anciens, numero):
        return {"id": pid, "properties": {"Nom latin": {"type": "title", "title": [{"plain_text": nom}]},
                                          "Ancien(s) Nom": {"type": "rich_text", "rich_text": [{"plain_text": anciens}]},
                                          enricher.PROP_TAXON_ID: {"type": "number", "number": numero}}}
    pages = [page("a", "Cyanosporus livens", "Postia caesia / Oligoporus caesius", 7), page("b", "Cyanosporus simulans", "Postia caesia", 8)]
    with _remplace(_query_db_all=lambda *a, **k: pages, _schema_mycoliste=lambda *a, **k: {}):
        m = enricher.build_lookup_maps("jeton", {"mycoliste": "M"})
    assert m["old_names_map"] == {"postia caesia": ["a", "b"], "oligoporus caesius": ["a"]}
    assert m["fiches_map"]["b"] == {"nom": "Cyanosporus simulans", "taxon_id": 8}


def test_un_ancien_nom_seul_est_propose_jamais_relie():
    # Fomitopsis pinicola (Europe) mène à F. mounceae, une autre espèce : relié en silence, c'était une erreur
    ok, _, rapport, ecrit = _importer("Fomitopsis pinicola")
    assert not ok and ecrit == {} and rapport["cas"] == enricher.CAS_A_CONFIRMER
    assert rapport["propositions"] == [{"nom": "Fomitopsis mounceae", "url": "https://app.notion.com/p/pmounceae"}]
    # l'ancien nom exact l'emporte sur l'espèce parente, et ne la relie pas non plus
    cartes = _cartes(old_names_map={"amanita muscaria var. alba": [MOUNCEAE]})
    assert _importer("Amanita muscaria var. alba", cartes=cartes)[3] == {}


def test_un_ancien_nom_confirme_par_le_numero_est_relie():
    assert _importer("Merulius tremellosus", taxon_id=2)[3][enricher.PROP_ESPECE] == {"relation": [{"id": TREMELLOSA}]}


def test_deux_fiches_du_meme_complexe_font_une_seule_proposition():
    assert enricher.chercher_espece("Boletus frostii", _cartes()).propositions == (FROSTII_SL,)


# ── 3. Le rattrapage ─────────────────────────────────────────────────────────

def _inat(nom, numero, rang="species", parents=()):
    return {"id": numero, "nom": nom, "rang": rang, "parents": list(parents)}


def test_le_rattrapage_relie_ce_que_rien_ne_contredit():
    for titre, inat, attendu in (
        ("Amanita muscaria", _inat("Amanita muscaria", 1), MUSCARIA),          # le titre et iNaturalist d'accord
        ("Merulius tremellosus", _inat("Phlebia tremellosa", 2), TREMELLOSA),  # le titre porte l'ancien nom
        ("Merulius tremellosus", _inat("Merulius tremellosus", 2), TREMELLOSA),  # ancien nom, confirmé par le numéro
        ("Inconnu", _inat("Amanita muscaria", 1), MUSCARIA),                   # précisé depuis l'import
        ("FG0042", _inat("Amanita muscaria", 1), MUSCARIA),
        ("Amanita sp.", _inat("Amanita muscaria", 1), MUSCARIA),
        ("", _inat("Amanita muscaria", 1), MUSCARIA),
        ("Butyriboletus frostii", _inat("Butyriboletus frostii", 4), FROSTII_SL),  # le routage « s.l. » tient
        ("Amanita muscaria", None, MUSCARIA),                                  # pas d'observation : le titre seul, nom exact
    ):
        r = enricher.chercher_pour_rattrapage(titre, _cartes(), inat)
        assert r.page_id == attendu, (titre, inat, r)


def test_le_rattrapage_propose_au_lieu_de_relier_au_moindre_doute():
    C = enricher.CAS_A_CONFIRMER
    for titre, inat, cas in (
        ("Phlebia tremellosa", _inat("Amanita muscaria", 1), C),               # le titre contredit iNaturalist
        ("Russula", _inat("Amanita muscaria", 1), C),                          # un autre genre
        ("Amanita cf. muscaria", _inat("Amanita muscaria", 1), C),             # un doute écrit
        ("Amanita aff. muscaria", None, C),
        ("Amanita muscaria?", None, C),
        ("Amanita muscaria?", _inat("Amanita muscaria", 1), C),               # … même quand iNaturalist est d'accord
        ("Amanita ?", _inat("Amanita muscaria", 1), C),
        ("Amanita muscaria", _inat("Amanita", 50, "genus"), C),                # iNaturalist est remonté au genre
        ("Amanita muscaria", _inat("", None, ""), C),                          # … ou ne dit plus rien
        ("Fomitopsis pinicola", _inat("Fomitopsis pinicola", 99), C),          # seulement par un ancien nom
        ("Fomitopsis pinicola", None, C),
        ("Amanita muscaria", _inat("Amanita muscaria", 77), C),                # même nom, autre numéro
        ("Russula emetica", _inat("Russula emetica", 1), C),                   # le lien ne tient qu'au numéro
        ("Inconnu", _inat("Amanita muscaria alba", 78, "variety"), C),         # la Mycoliste n'a que l'espèce
        ("Lactarius muscarius", _inat("Amanita muscaria", 1), C),              # même épithète, mais un autre genre
        ("Amanita × pantherina", _inat("Amanita muscaria", 1), C),             # un hybride n'est pas l'espèce
        ("Russula sp. 1", _inat("Amanita muscaria", 1), C),                    # un autre genre, suivi d'un numéro
        ("Amanita muscaria var. alba", _inat("Amanita muscaria", 1), C),       # le titre dit une variété qu'iNaturalist n'a pas
        ("Inconnu", _inat("Amanita", 50, "genus"), enricher.CAS_SANS_NOM),
        ("FG0042", None, enricher.CAS_SANS_NOM),
        ("Agaricus inventus", _inat("Agaricus inventus", 79), enricher.CAS_INTROUVABLE),
    ):
        r = enricher.chercher_pour_rattrapage(titre, _cartes(), inat)
        assert r.page_id is None and r.cas == cas and r.phrase, (titre, inat, r)


def test_l_accord_latin_ne_fait_pas_deux_noms():
    assert enricher._meme_epithete("Merulius tremellosus", "Phlebia tremellosa")
    assert enricher._meme_epithete("Boletus viridis", "Boletus viride") and not enricher._meme_epithete("Amanita alba", "Amanita alpina")
    # le numéro est exact et l'épithète est la même : le genre a changé, le lien tient sans ancien nom inscrit
    cartes = _cartes(old_names_map={})
    assert enricher.chercher_pour_rattrapage("Inconnu", cartes, _inat("Merulius tremellosus", 2)).page_id == TREMELLOSA
    # dans le même genre, le titre s'accorde ; entre deux genres sans ancien nom connu, il contredit
    assert enricher.chercher_pour_rattrapage("Phlebia tremellosus", cartes, _inat("Phlebia tremellosa", 2)).page_id == TREMELLOSA
    r = enricher.chercher_pour_rattrapage("Merulius tremellosus", cartes, _inat("Phlebia tremellosa", 2))
    assert r.page_id is None and r.propositions == (TREMELLOSA,)


def test_deux_varietes_de_la_meme_espece_se_contredisent():
    cartes = _cartes(taxon_id_map={10: "p-g"}, fiches_map={"p-g": {"nom": "Amanita muscaria var. guessowii", "taxon_id": 10}})
    inat = _inat("Amanita muscaria guessowii", 10, "variety")
    assert enricher.chercher_pour_rattrapage("Amanita muscaria var. alba", cartes, inat).cas == enricher.CAS_A_CONFIRMER
    # le numéro mène à une fiche qui porte une AUTRE variété : la Mycoliste est à vérifier, rien ne se relie
    assert enricher.chercher_pour_rattrapage("Inconnu", cartes, _inat("Amanita muscaria alba", 10, "variety")).cas == enricher.CAS_A_CONFIRMER
    for titre in ("Amanita muscaria var. guessowii", "Amanita muscaria"):   # la même, ou précisée depuis l'import
        assert enricher.chercher_pour_rattrapage(titre, cartes, inat).page_id == "p-g", titre


def test_inaturalist_remonte_au_genre_garde_les_pistes_et_les_pannes():
    genre = _inat("Merulius", 60, "genus")
    assert enricher.chercher_pour_rattrapage("Merulius tremellosus", _cartes(), genre).propositions == (TREMELLOSA,)
    assert enricher.chercher_pour_rattrapage("Merulius tremellosus", {}, genre).cas == enricher.CAS_A_REPRENDRE


def _fiche(pid, titre, numero=None, espece=(), **plus):
    return {"id": pid, "url": f"https://n/{pid}", "properties": {
        "Titre": {"type": "title", "title": [{"plain_text": titre}] if titre else []},
        "Adresse (renommée)": {"id": enricher.ID_URL_INAT, "type": "url",
                               "url": f"https://www.inaturalist.org/observations/{numero}" if numero else None},
        enricher.PROP_ESPECE: {"type": "relation", "relation": [{"id": e} for e in espece]}, **plus}}


def _rattraper(pages, inat, sans_reponse=(), relue=(), filtre=True):
    """→ (résultat, {fiche: espèce écrite}, numéros demandés à iNaturalist)."""
    ecrit, demandes = {}, []

    def ecrire(token, page_id, props, session=None):
        ecrit[page_id] = props[enricher.PROP_ESPECE]["relation"][0]["id"]
        return _Rep()

    with _remplace(_query_db_all=lambda *a, **k: pages, _notion_patch_with_retry=ecrire,
                   _relation_espece_actuelle=lambda *a, **k: relue if relue is None else list(relue),
                   taxons_inat_du_jour=lambda n, s=None: demandes.extend(n) or (inat, set(sans_reponse))):
        return enricher.batch_resolve("jeton", "base", _cartes(), filter_unresolved=filtre), ecrit, demandes


def test_le_lot_part_de_ce_qu_inaturalist_dit_aujourd_hui():
    pages = [_fiche("a", "Inconnu", 11), _fiche("b", "", 12), _fiche("c", "Agaricus inventus", 13), _fiche("d", "Amanita muscaria")]
    inat = {11: _inat("Amanita muscaria", 1), 12: _inat("Phlebia tremellosa", 2), 13: _inat("Agaricus inventus", 79)}
    r, ecrit, demandes = _rattraper(pages, inat)
    assert ecrit == {"a": MUSCARIA, "b": TREMELLOSA, "d": MUSCARIA} and sorted(demandes) == [11, 12, 13]
    assert r["reliees"] == 3 and [(x["nom"], x["cas"], x["url"]) for x in r["sans_espece"]] == \
        [("Agaricus inventus", enricher.CAS_INTROUVABLE, "https://n/c")]


def test_le_lot_montre_le_nom_qu_il_a_cherche():
    pages = [_fiche("a", "Amanita muscaria", 11), _fiche("b", "Inconnu", 12)]
    r, _, _ = _rattraper(pages, {11: _inat("Amanita", 50, "genus"), 12: _inat("Amanita", 50, "genus")})
    assert [x["nom"] for x in r["sans_espece"]] == ["Amanita muscaria", "Amanita"]


def test_une_panne_d_inaturalist_ne_retombe_pas_sur_le_titre():
    # le titre seul relierait, mais on ne sait pas ce qu'iNaturalist dit : la fiche est à reprendre
    r, ecrit, _ = _rattraper([_fiche("a", "Amanita muscaria", 11)], {}, sans_reponse=[11])
    assert ecrit == {} and [x["cas"] for x in r["sans_espece"]] == [enricher.CAS_A_REPRENDRE]
    # une observation SUPPRIMÉE (réponse reçue, numéro absent) : le titre décide
    assert _rattraper([_fiche("a", "Amanita muscaria", 11)], {})[1] == {"a": MUSCARIA}


def test_une_mention_de_nouvelle_espece_n_est_jamais_effacee():
    # écrire « Espèce » déclenche l'automatisation Notion qui remplace la mention par « Espèce connue » (24 fiches)
    for mention, ecrite in (("Nouvelle espèce - Qc", False), ("Espèce rare", False), ("Données insuffisantes", True), ("Espèce connue", True)):
        page = _fiche("a", "Amanita muscaria", 11, **{"Nouveauté": {"type": "select", "select": {"name": mention}}})
        r, ecrit, _ = _rattraper([page], {11: _inat("Amanita muscaria", 1)})
        assert bool(ecrit) is ecrite, mention
        if not ecrite:
            assert mention in r["sans_espece"][0]["phrase"] and r["sans_espece"][0]["propositions"][0]["nom"] == "Amanita muscaria"


def test_le_mode_force_ne_reecrit_pas_une_mention_a_proteger():
    # une fiche qui a déjà son espèce ET « Nouvelle espèce » : la réécrire relancerait l'automatisation Notion
    mention = {"Nouveauté": {"type": "select", "select": {"name": "Nouvelle espèce - Qc"}}}
    r, ecrit, _ = _rattraper([_fiche("a", "Phlebia tremellosa", 11, espece=[MUSCARIA], **mention)], {}, filtre=False)
    assert ecrit == {} and r["sans_espece"] == [] and r["errors"] == []


def test_une_colonne_espece_renommee_ne_fait_pas_croire_la_fiche_vide():
    page = _fiche("a", "Amanita muscaria", 11)
    page["properties"]["Taxon (renommé)"] = {"id": enricher.ID_ESPECE, "type": "relation", "relation": [{"id": MOUNCEAE}]}
    del page["properties"][enricher.PROP_ESPECE]
    r, ecrit, demandes = _rattraper([page], {11: _inat("Amanita muscaria", 1)})
    assert r["total"] == 0 and ecrit == {} and demandes == []


def test_une_fiche_remplie_pendant_le_lot_n_est_pas_ecrasee():
    inat = {11: _inat("Amanita muscaria", 1)}
    r, ecrit, _ = _rattraper([_fiche("a", "Amanita muscaria", 11)], inat, relue=[MOUNCEAE])
    assert ecrit == {} and r["reliees"] == 0 and r["sans_espece"] == []
    # relecture ratée : rien d'écrit, et c'est dit
    r, ecrit, _ = _rattraper([_fiche("a", "Amanita muscaria", 11)], inat, relue=None)
    assert ecrit == {} and [x["cas"] for x in r["sans_espece"]] == [enricher.CAS_A_REPRENDRE] and len(r["errors"]) == 1


def test_le_mode_force_ne_demande_rien_a_inaturalist_pour_une_fiche_deja_reliee():
    r, ecrit, demandes = _rattraper([_fiche("a", "Phlebia tremellosa", 11, espece=[TREMELLOSA])], {}, filtre=False)
    assert demandes == [] and ecrit == {"a": TREMELLOSA} and r["sans_espece"] == []


class _Inat:
    """iNaturalist : rend les réponses dans l'ordre et garde les lots demandés."""

    def __init__(self, *reponses):
        self.reponses, self.lots, self.entetes = list(reponses), [], []

    def get(self, url, params=None, headers=None, timeout=None):
        self.lots.append(params["id"].split(","))
        self.entetes.append(headers)
        r = self.reponses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _demander(numeros, *reponses):
    s, attentes = _Inat(*reponses), []
    garde, enricher.time.sleep = enricher.time.sleep, attentes.append
    try:
        return enricher.taxons_inat_du_jour(numeros, s), s, attentes
    finally:
        enricher.time.sleep = garde


def test_la_lecture_d_inaturalist_par_lots():
    obs = [{"id": 5, "taxon": {"id": 1, "name": "Amanita muscaria", "rank": "species", "ancestor_ids": [50, 1]}}, {"id": 6, "taxon": None}]
    (taxons, muets), s, _ = _demander([5, 6, 7, 5], _Rep(200, {"results": obs}))
    assert taxons == {5: _inat("Amanita muscaria", 1, parents=[50, 1]), 6: _inat("", None, "")} and muets == set()
    assert s.lots == [["5", "6", "7"]] and s.entetes == [None]   # aucun jeton Notion n'accompagne l'appel
    vide = _Rep(200, {"results": []})
    _, s, _ = _demander(list(range(1, 402)), vide, vide, vide)
    assert [len(x) for x in s.lots] == [200, 200, 1]
    assert _demander([])[1].lots == []


def test_la_lecture_d_inaturalist_reessaie_puis_le_dit():
    bon = _Rep(200, {"results": [{"id": 5, "taxon": {"id": 1, "name": "Amanita muscaria", "rank": "species"}}]})
    (taxons, muets), _, attentes = _demander([5], _Rep(429, entetes={"Retry-After": "7"}), enricher.requests.exceptions.Timeout("lent"), bon)
    assert list(taxons) == [5] and muets == set() and attentes[0] == 7.0
    assert _demander([5], *[_Rep(503)] * 5)[0] == ({}, {5})
    (taxons, muets), s, _ = _demander([5], _Rep(422), bon)
    assert taxons == {} and muets == {5} and len(s.lots) == 1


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
