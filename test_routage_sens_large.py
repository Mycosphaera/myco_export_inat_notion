"""Tests du routage vers le « s.l. » — purs, sans réseau (les appels Notion sont remplacés).

La règle (décision de Mathias du 2026-11-23, « par prudence on route vers le s.l. ») : une récolte qui tombe sur une
fiche « espèce vraie » — par son identifiant iNaturalist ou par son nom — va à la fiche « s.l. » vers laquelle pointe
la relation « Sens large » ; sans cette relation (ou sans la colonne), rien ne change. Ce que ces tests gardent fermé :
le routage vaut pour tous les niveaux de résolution, le chargement de la Mycoliste lit la relation (et charge tout
quand le schéma est illisible, plutôt que de perdre le routage en silence), et l'écriture de la relation « Espèce »
porte bien la fiche « s.l. ». Lance : `pytest test_routage_sens_large.py` OU `python test_routage_sens_large.py`.
"""

import enricher

STRICT, SL, AUTRE = "page-strict", "page-sl", "page-autre"
CARTE = {STRICT: SL}


def _cherche(nom, taxon_id=None, sens_large=CARTE, **cartes):
    return enricher.chercher_espece(nom, {"species_map": {"une autre": AUTRE}, "sens_large_map": sens_large, **cartes}, taxon_id)


def test_le_routage_vaut_par_l_identifiant():
    assert _cherche("Scutellinia scutellata", 49137, taxon_id_map={49137: STRICT}).page_id == SL


def test_le_routage_vaut_par_le_nom_et_par_l_ancien_nom():
    especes = {"scutellinia scutellata": STRICT}
    assert _cherche("Scutellinia scutellata", species_map=especes).page_id == SL
    assert _cherche("Scutellinia cf. scutellata", species_map=especes).page_id == SL
    # un ancien nom seul se propose, il ne se relie plus — mais la fiche proposée est bien la « s.l. »
    vetus = _cherche("Scutellinia vetus", old_names_map={"scutellinia vetus": [STRICT]})
    assert vetus.page_id is None and vetus.propositions == (SL,)


def test_sans_relation_rien_ne_change():
    assert _cherche("Amanita muscaria", species_map={"amanita muscaria": AUTRE}).page_id == AUTRE
    assert _cherche("Scutellinia scutellata", sens_large=None, species_map={"scutellinia scutellata": STRICT}).page_id == STRICT
    assert _cherche("Inconnue").page_id is None


def test_la_relation_se_lit_et_une_double_cible_ne_route_pas():
    assert enricher.sens_large_de({"Sens large": {"relation": [{"id": SL}]}}) == SL
    assert enricher.sens_large_de({"Sens large": {"relation": [{"id": SL}, {"id": AUTRE}]}}) is None
    assert enricher.sens_large_de({"Sens large": {"relation": []}}) is None and enricher.sens_large_de({}) is None


def _charger(schema, pages):
    """`build_lookup_maps` avec la Mycoliste seule, Notion remplacé. → (cartes, filter_properties demandés)."""
    demandes = []
    gardes = (enricher._query_db_all, enricher._schema_mycoliste)
    enricher._schema_mycoliste = lambda token, db_id, session=None: schema
    enricher._query_db_all = lambda token, db_id, session=None, filter_properties=None: demandes.append(filter_properties) or pages
    try:
        return enricher.build_lookup_maps("jeton", {"mycoliste": "M"}), demandes
    finally:
        enricher._query_db_all, enricher._schema_mycoliste = gardes


SCHEMA = {"Sens large": {"id": "mJkf", "type": "relation"}, "Statut nomenclatural": {"id": "st%3A", "type": "select"}}


def _page(pid, titre, sens_large=(), statut=None, nom_colonne="Sens large"):
    props = {"Nom latin": {"id": "title", "type": "title", "title": [{"plain_text": titre}]}}
    if sens_large:
        props[nom_colonne] = {"id": "mJkf", "type": "relation", "relation": [{"id": c} for c in sens_large]}
    if statut:
        props["Statut nomenclatural"] = {"id": "st%3A", "type": "select", "select": {"name": statut}}
    return {"id": pid, "properties": props}


PAGES = [_page(STRICT, "Scutellinia scutellata", [SL]), _page(SL, "Scutellinia scutellata s.l.")]


def test_le_chargement_demande_la_relation_par_son_id_tel_quel():
    # Notion rend les identifiants DÉJÀ encodés (« NmF%3F », mesuré le 2026-11-24) : passés tels quels, jamais réencodés
    cartes, demandes = _charger({**SCHEMA, "Statut nomenclatural": {"id": "st%3A"}}, PAGES)
    assert cartes["sens_large_map"] == {STRICT: SL}
    assert "mJkf" in demandes[0] and "st%3A" in demandes[0] and "st%253A" not in demandes[0], demandes


def test_une_colonne_renommee_route_encore():
    # rename-proof (AGENTS.md § 7.2 du portail) : la colonne se retrouve par son identifiant, pas par son nom
    schema = {"Sens large (s.l.)": {"id": "mJkf", "type": "relation"}}
    pages = [_page(STRICT, "Scutellinia scutellata", [SL], nom_colonne="Sens large (s.l.)"), _page(SL, "S. s.l.")]
    cartes, demandes = _charger(schema, pages)
    assert cartes["sens_large_map"] == {STRICT: SL} and "mJkf" in demandes[0]


def test_un_schema_illisible_charge_tout_et_le_dit():
    cartes, demandes = _charger(enricher._SCHEMA_ILLISIBLE, PAGES)
    assert demandes[0] is None and cartes["sens_large_map"] == {STRICT: SL}
    assert any("schéma illisible" in e for e in cartes["_errors"])


def test_sans_la_colonne_la_carte_est_vide():
    cartes, demandes = _charger({}, [PAGES[1]])
    assert cartes["sens_large_map"] == {} and demandes[0] == ["title", "NmF%3F", "%3C~w%5C"]


def test_une_cible_morte_ou_double_ne_route_pas_et_le_dit():
    pages = [_page(STRICT, "Scutellinia scutellata", [SL]), _page(SL, "S. s.l. (fusionnée)", statut="Ancien nom"),
             _page("p-double", "Xus yus", [SL, "p-autre-sl"]), _page("p-orpheline", "Xus zus", ["page-archivee"]),
             _page("p-autre-sl", "Xus s.l.")]
    cartes, _ = _charger(SCHEMA, pages)
    assert cartes["sens_large_map"] == {}, cartes["sens_large_map"]
    avert = " ".join(cartes["_errors"])
    assert "p-double" in avert and "page-archivee" in avert and SL in avert


def test_la_relation_espece_ecrite_porte_la_fiche_sl():
    ecrit = {}

    class Rep:
        status_code, text = 200, ""

    gardee = enricher._notion_patch_with_retry
    enricher._notion_patch_with_retry = lambda token, page_id, props, session=None: ecrit.update(props) or Rep()
    try:
        cartes = {"species_map": {}, "taxon_id_map": {49137: STRICT}, "old_names_map": {}, "sens_large_map": CARTE}
        ok, _ = enricher.resolve_and_update_relations("obs-1", "Scutellinia scutellata", "", cartes, "jeton", taxon_id=49137)
    finally:
        enricher._notion_patch_with_retry = gardee
    assert ok and ecrit[enricher.PROP_ESPECE] == {"relation": [{"id": SL}]}, ecrit


S2 = "page-strict-2"
CARTE2 = {STRICT: SL, S2: SL}   # deux espèces vraies dans le même « s.l. »


def _resoudre(espece_actuelle, relue=None, taxon_id=49137, carte=CARTE):
    """`resolve_and_update_relations` d'une récolte, Notion remplacé. L'identifiant 49137 mène à la fiche espèce, 1 au
    « s.l. » directement (identification au niveau du complexe) ; `relue` : ce que rend la relecture de « Espèce »
    (None : la page ne se relit pas). → (fiche écrite dans « Espèce » ou None, message, nombre de relectures)."""
    ecrit, relectures = {}, []

    class Rep:
        status_code, text = 200, ""

    gardes = (enricher._notion_patch_with_retry, enricher._relation_espece_actuelle)
    enricher._notion_patch_with_retry = lambda token, page_id, props, session=None: ecrit.update(props) or Rep()
    enricher._relation_espece_actuelle = lambda token, page_id, session=None, nom=None: relectures.append(page_id) or relue
    try:
        cartes = {"species_map": {}, "taxon_id_map": {49137: STRICT, 1: SL}, "old_names_map": {}, "sens_large_map": carte}
        _, msg = enricher.resolve_and_update_relations("obs-1", "Scutellinia scutellata", "", cartes, "jeton",
                                                       taxon_id=taxon_id, espece_actuelle=espece_actuelle)
    finally:
        enricher._notion_patch_with_retry, enricher._relation_espece_actuelle = gardes
    rel = (ecrit.get(enricher.PROP_ESPECE) or {}).get("relation") or []
    return (rel[0]["id"] if rel else None), msg, len(relectures)


def test_un_import_normal_va_au_sl_sans_relire():
    ecrit, _, relectures = _resoudre(None)
    assert ecrit == SL and relectures == 0


def test_dans_un_lot_une_recolte_deja_rangee_dans_le_complexe_reste():
    # « IL POURRA ÊTRE CHANGÉ AVEC UNE PREUVE D'adn À POSTERIORI » (Mathias, 2026-11-23). Revue CodeRabbit du
    # 2026-11-24, puis relecteurs du 2026-11-30 : sur la fiche espèce, sur une AUTRE espèce vraie du même « s.l. »,
    # identifiée au niveau du complexe puis déplacée sur preuve ADN, déjà sur le « s.l. », corrigée pendant le lot :
    # rien n'est écrit dans « Espèce »
    for copie, relue, taxon, carte in (
        ([STRICT], None, 49137, CARTE),
        ([S2], None, 49137, CARTE2),
        ([STRICT], None, 1, CARTE),
        ([SL], None, 49137, CARTE),
        ([AUTRE], [STRICT], 49137, CARTE),
        ([], [S2], 1, CARTE2),
    ):
        ecrit, msg, _ = _resoudre(copie, relue, taxon, carte)
        assert ecrit is None, (copie, relue, taxon, ecrit, msg)


def test_une_copie_perimee_n_ecrase_rien():
    # relecteur du #149, 2026-11-30 : la copie du début montre la fiche espèce, la récolte a été remise sur le « s.l. »
    # (ou ailleurs) pendant le lot ; la fiche espèce n'est pas réécrite par-dessus, et rien n'est relu pour rien
    ecrit, _, relectures = _resoudre([STRICT], relue=[SL])
    assert ecrit is None and relectures == 0


def test_dans_un_lot_une_recolte_hors_du_complexe_va_au_sl_apres_relecture():
    for copie, relue in (([], []), ([AUTRE], [AUTRE])):
        ecrit, _, relectures = _resoudre(copie, relue)
        assert ecrit == SL and relectures == 1, (copie, ecrit, relectures)


def test_une_relecture_ratee_ne_touche_pas_a_l_espece():
    # revue CodeRabbit du 2026-11-29 : une observation qui ne se relit pas garde sa relation « Espèce » telle quelle
    ecrit, msg, relectures = _resoudre([], relue=None)
    assert ecrit is None and relectures == 1 and enricher.MOTIF_RELECTURE_RATEE in msg


def test_le_statut_se_lit_par_son_identifiant_meme_colonne_renommee():
    # revue CodeRabbit du 2026-11-29 : « Statut nomenclatural » renommé, une fiche « s.l. » devenue « Ancien nom »
    # reste reconnue comme morte
    schema = {"Sens large": {"id": "mJkf", "type": "relation"}, "Statut (renommé)": {"id": "II~F", "type": "select"}}
    sl_morte = {"id": SL, "properties": {"Nom latin": {"id": "title", "type": "title", "title": [{"plain_text": "S. s.l."}]},
                                         "Statut (renommé)": {"id": "II~F", "type": "select", "select": {"name": "Ancien nom"}}}}
    cartes, demandes = _charger(schema, [_page(STRICT, "Scutellinia scutellata", [SL]), sl_morte])
    assert cartes["sens_large_map"] == {} and "II~F" in demandes[0]


class _Rep:
    """Une réponse HTTP de Notion, juste assez pour la relecture."""

    def __init__(self, code, corps=None, entetes=None):
        self.status_code, self._corps, self.headers = code, corps or {}, entetes or {}

    def json(self):
        return self._corps

    def raise_for_status(self):
        if self.status_code >= 400:
            raise enricher.requests.exceptions.HTTPError(f"HTTP {self.status_code}")


class _Session:
    """Rend les réponses dans l'ordre (une exception est levée) et compte les appels."""

    def __init__(self, *reponses):
        self.reponses, self.appels = list(reponses), 0

    def get(self, url, headers=None, timeout=None):
        self.appels += 1
        r = self.reponses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _relire(*reponses, nom=enricher.PROP_ESPECE):
    """`_relation_espece_actuelle` face à ces réponses, sans attendre → (relation relue, appels, attentes demandées)."""
    session, garde, attentes = _Session(*reponses), enricher.time.sleep, []
    enricher.time.sleep = attentes.append
    try:
        return enricher._relation_espece_actuelle("jeton", "obs-1", session, nom), session.appels, attentes
    finally:
        enricher.time.sleep = garde


PAGE_RELUE = _Rep(200, {"properties": {enricher.PROP_ESPECE: {"relation": [{"id": STRICT}]}}})


def test_la_relecture_reessaie_comme_l_ecriture():
    # revue du 2026-11-30 (claude[bot] sur #41) : un 429 ou une panne passagère ne laisse pas la récolte sans fiche ;
    # un refus net n'est pas retenté, une panne qui dure finit par rendre None
    assert _relire(_Rep(429, entetes={"Retry-After": "0"}), _Rep(503), PAGE_RELUE)[:2] == ([STRICT], 3)
    assert _relire(enricher.requests.exceptions.Timeout("lent"), PAGE_RELUE)[:2] == ([STRICT], 2)
    assert _relire(*[_Rep(503)] * 5)[:2] == (None, 5)
    assert _relire(_Rep(404), PAGE_RELUE)[:2] == (None, 1)


def test_la_relecture_suit_retry_after_et_ecarte_une_valeur_aberrante():
    # relecteur du #41, 2026-11-30 : « Retry-After » est suivi ; négatif, NaN, infini ou du texte → délai qui double
    assert _relire(_Rep(429, entetes={"Retry-After": "7"}), PAGE_RELUE)[2] == [7.0]
    for valeur in ("-1", "nan", "inf", "abc"):
        relue, appels, attentes = _relire(_Rep(429, entetes={"Retry-After": valeur}), PAGE_RELUE)
        assert relue == [STRICT] and appels == 2 and 1 <= attentes[0] < 2, (valeur, attentes)


def test_sans_colonne_espece_rien_n_est_relu():
    # relecteur du #149, 2026-11-30 : colonne « Espèce » introuvable → aucune requête
    assert _relire(nom=None)[:2] == ([], 0)


def _lot(description="", espece=(), filtre=True, relue=None, ecriture=200):
    """`batch_resolve` sur une récolte de l'espèce 49137, Notion remplacé ; `espece` : sa relation au début du lot,
    `relue` : ce que rend la relecture, `ecriture` : le code HTTP de l'écriture, ou l'exception qu'elle lève.
    → (résultat du lot, propriétés écrites, nombre de relectures)."""
    ecrit, relectures = {}, []

    class Rep:
        status_code, text = (ecriture if isinstance(ecriture, int) else 200), "refusé"

    def ecrire(token, page_id, props, session=None):
        if isinstance(ecriture, Exception):
            raise ecriture
        if ecriture == 200:
            ecrit.update(props)
        return Rep()

    page = {"id": "obs-1", "properties": {
        "Nom": {"type": "title", "title": [{"plain_text": "Scutellinia scutellata"}]},
        "Description rapide": {"type": "rich_text", "rich_text": [{"plain_text": description}] if description else []},
        enricher.PROP_TAXON_ID: {"type": "number", "number": 49137},
        enricher.PROP_ESPECE: {"type": "relation", "relation": [{"id": e} for e in espece]}}}
    gardes = (enricher._query_db_all, enricher._notion_patch_with_retry, enricher._relation_espece_actuelle)
    enricher._query_db_all = lambda *a, **k: [page]
    enricher._notion_patch_with_retry = ecrire
    enricher._relation_espece_actuelle = lambda *a, **k: relectures.append(1) or relue
    try:
        cartes = {"species_map": {}, "taxon_id_map": {49137: STRICT}, "old_names_map": {}, "sens_large_map": CARTE,
                  "fiches_map": {STRICT: {"nom": "Scutellinia scutellata", "taxon_id": 49137}}}
        resultat = enricher.batch_resolve("jeton", "base-obs", cartes, filter_unresolved=filtre)
    finally:
        enricher._query_db_all, enricher._notion_patch_with_retry, enricher._relation_espece_actuelle = gardes
    return resultat, ecrit, len(relectures)


def test_le_lot_garde_les_recoltes_a_reprendre():
    # revue CodeRabbit du 2026-11-30 : la page et son motif restent dans le résultat du lot, que rien d'autre ne soit
    # écrit (« Rien à résoudre » perdait le motif) ou qu'un code terrain le soit (la page passait pour réussie)
    for description, ecrit_attendu in (("", {}), ("#coll", {enricher.PROP_FONGARIUM_CHECK: {"checkbox": True}})):
        resultat, ecrit, _ = _lot(description)
        assert ecrit == ecrit_attendu, (description, ecrit)
        assert len(resultat["errors"]) == 1, (description, resultat)
        assert "obs-1" in resultat["errors"][0] and enricher.MOTIF_RELECTURE_RATEE in resultat["errors"][0]


def test_le_motif_survit_a_un_echec_d_ecriture():
    # relecteurs du #41 et du #149, 2026-11-30 : relecture ratée, PUIS écriture des codes terrain refusée (400) ou en
    # panne (exception) : la page reste à reprendre, une seule fois, avec le motif
    for ecriture in (400, RuntimeError("Échec après 5 tentatives")):
        resultat, _, _ = _lot("#coll", ecriture=ecriture)
        assert len(resultat["errors"]) == 1, (ecriture, resultat)
        assert enricher.MOTIF_RELECTURE_RATEE in resultat["errors"][0], (ecriture, resultat)


def test_le_lot_force_part_de_la_relation_de_chaque_page():
    # relecteur du #41, 2026-11-30 : le mode forcé passe bien à chaque page sa relation lue au début
    resultat, ecrit, relectures = _lot(espece=[STRICT], filtre=False)
    assert ecrit == {} and relectures == 0 and resultat["errors"] == [], (ecrit, relectures, resultat)
    resultat, ecrit, relectures = _lot(espece=[AUTRE], filtre=False, relue=[AUTRE])
    assert ecrit == {enricher.PROP_ESPECE: {"relation": [{"id": SL}]}} and relectures == 1, (ecrit, relectures)
    assert _lot(espece=[STRICT], filtre=True)[0]["total"] == 0  # le mode filtré ne voit pas une page déjà rangée


def test_un_schema_illisible_lit_le_statut_par_son_identifiant():
    # relecteur du #41, 2026-11-30 : sans schéma, le statut d'une colonne renommée se lit encore par son identifiant
    sl_morte = {"id": SL, "properties": {"Nom latin": {"id": "title", "type": "title", "title": [{"plain_text": "S. s.l."}]},
                                         "Statut (renommé)": {"id": "II~F", "type": "select", "select": {"name": "Ancien nom"}}}}
    cartes, demandes = _charger(enricher._SCHEMA_ILLISIBLE, [_page(STRICT, "Scutellinia scutellata", [SL]), sl_morte])
    assert demandes[0] is None and cartes["sens_large_map"] == {}, cartes["sens_large_map"]


def test_l_adresse_envoyee_porte_les_identifiants_tels_quels():
    # revue CodeRabbit du 2026-11-24 : vérifier l'adresse réellement envoyée, pas seulement la liste demandée
    adresses = []

    class Rep:
        status_code = 200

        def json(self):
            return {"results": [], "has_more": False}

        def raise_for_status(self):
            pass

    class Session:
        def post(self, url, *a, **k):
            adresses.append(url)
            return Rep()

    enricher._query_db_all("jeton", "M", session=Session(), filter_properties=["title", "NmF%3F", "mJkf", "II~F"])
    assert "filter_properties=NmF%3F" in adresses[0] and "filter_properties=mJkf" in adresses[0] and "filter_properties=II~F" in adresses[0]
    assert "%253F" not in adresses[0], adresses[0]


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
