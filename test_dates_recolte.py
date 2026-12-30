"""La date d'une fiche est celle de la récolte, pas celle du fichier photo (mesuré le 2026-12-30 : 279 dates fausses sur 1 445 chez un même compte).

Sans réseau : la même petite base Notion en mémoire que `test_garde_fou.py`. Lance : `pytest test_dates_recolte.py` OU `python test_dates_recolte.py`.
"""
import ast
from datetime import date, datetime, timedelta, timezone

import pandas as pd

import dates_recolte as d
import garde_fou as g
from test_garde_fou import ANA, APP, LUC, SCHEMA, Base, _garde, _importer, _obs

PHOTO = date(2025, 12, 11)
AVEC_COMMENTAIRE = {**SCHEMA, "Commentaire": {"id": "com", "type": "rich_text", "rich_text": {}}}


def _dit(texte, photo=PHOTO, versee=date(2025, 12, 20)):
    return d.lire({"id": 1, "observed_on": photo, "created_at": versee, "description": texte})


def _suite(*jours, premier=100, qui=ANA, versee=date(2026, 12, 1), prefixe="HL"):
    """Des récoltes numérotées à la suite : HL0100, HL0101…"""
    return [{**_obs(1000 + premier + i, jour=j, qui=qui, texte=f"{prefixe}{premier + i:04d}"), "created_at": versee} for i, j in enumerate(jours)]


def _juger(lot, rang, **plus):
    return d.Voisines(lot, **plus).dater(lot[rang])


# ── Ce que dit le texte ──────────────────────────────────────────────────────

def test_la_ligne_date_passe_avant_inaturalist():
    for texte, jour in {
        "Fongarium : pat2103\nDate : 17 septembre 2025\nHabitat : mousse": date(2025, 9, 17), "Date : 1er août 2024": date(2024, 8, 1),
        "DATE: 7 sept. 2019": date(2019, 9, 7), "Date de récolte : 2025-09-17": date(2025, 9, 17), "Date : September 17th, 2025": date(2025, 9, 17),
        "Date : 25 septembre 2024, journée pluvieuse": date(2024, 9, 25), "Date : 22 août 2020 - 14 h": date(2020, 8, 22),
        "Date : 22 août 2020 vers 14h30, après la pluie": date(2020, 8, 22), "Date : 2020-08-22 - 3 spécimens": date(2020, 8, 22), "Date de la cueillette : 3 août 2021": date(2021, 8, 3),
    }.items():
        q = _dit(texte)
        assert (q.jour, q.source, q.doute, q.corrigee) == (jour, "texte", "", True), texte
    assert "2025-09-17" in d.note(_dit("Date : 17 septembre 2025")) and "2025-12-11" in d.note(_dit("Date : 17 septembre 2025"))


def test_une_date_que_le_texte_confirme_ne_change_rien():
    for texte in ("Date : 11 décembre 2025", "Date : 11 décembre", "Date : 10 et 11 décembre 2025", "", None, "Habitat : mousse",
                  "Détermination confirmée le 3 mars 2026", "Séquence reçue le 2026-02-01", "Mise à jour : 4 janvier 2026", "vu le 11 décembre 2025", "vu le 11 décembre", "vu le 11/12/2025", "seen 12/11/2025", "ADN reçu, séquence du 3 mars"):
        q = _dit(texte)
        assert q.jour == PHOTO and not q.corrigee and not q.doute and d.note(q) == "", texte


def test_un_texte_qui_ne_tranche_pas_se_montre():
    for texte, propose in {
        "Date : 22 et 23 août 2020": PHOTO, "Date : 24 août 202": PHOTO, "Date : 14 septembre": PHOTO,      # une plage, une année coupée, sans année
        "Date : 1 juin 2025\nDate : 3 juin 2025": PHOTO, "Date : 17 septembre 2027": PHOTO,                # deux dates, une date à venir
        "Trouvée le 17 septembre 2025 sous un pin": date(2025, 9, 17),                                     # une date sans dire de quoi
        "Date : 31 décembre 2025": PHOTO, "Date : 15 décembre 2025": date(2025, 12, 15),                   # après la mise en ligne, après la photo
        "Date : 31 février 2025": PHOTO,
        # une plage, écrite de toutes les façons
        "Date : 2020-08-22 au 23": PHOTO, "Date : 2020-08-22 - 23": PHOTO, "Date : 2020-08-22/23": PHOTO, "Date : 22–23 août 2020": PHOTO,
        "Date : 22 août 2020 ou 23": PHOTO, "Date : 22 août 2020 au 3 septembre": PHOTO, "Date : 11 décembre au 20 janvier": PHOTO,
        "Date : vers le 22 août 2020": PHOTO, "Date : 22 août 2020 ?": PHOTO,
        "Date : 17 septembre 2025, 18 septembre": PHOTO, "Date : 17 septembre 2025 à 18 septembre": PHOTO, "Date : 2020-08-22, 23": PHOTO,
        "Date : 5 (2015-03-03)": PHOTO, "Date : 17 septembre, photo 11 décembre 2025": PHOTO, "Date : 17/09/2025": PHOTO,
        # dans le texte libre, sans l'année ou en chiffres
        "Récoltée le 17 septembre, photo du 11 décembre 2025": PHOTO, "Trouvée le 17/09/2025": PHOTO, "Found on September 17": PHOTO,
        "Récoltée le 11/12/2020": PHOTO, "Récoltée le 12-11-2020": PHOTO,                                   # le jour et le mois d'iNaturalist, une autre année
        # deux dates, dont celle d'iNaturalist : elle ne tranche pas toute seule
        "Date : 17 septembre 2019 / photo 11 décembre 2025": PHOTO, "Date : 2019-09-17 au 2025-12-11": PHOTO,
        "Récoltée le 17 septembre 2019, photo du 11 décembre 2025": PHOTO,
    }.items():
        q = _dit(texte)
        assert q.doute and q.jour == propose, (texte, q)


def test_sans_aucune_date_se_montre():
    assert _dit("", photo=None).doute and _dit("", photo=None).jour is None
    q = _dit("Date : 13 mai 2022", photo=None)
    assert (q.jour, q.doute) == (date(2022, 5, 13), "") and "n'a pas de date" in d.note(q)


def test_un_jour_d_ecart_suit_le_texte():
    """La photo prise le lendemain, à la maison : 60 récoltes sur un seul compte."""
    assert _dit("Date : 10 décembre 2025").jour == date(2025, 12, 10) and _dit("Date : 12 décembre 2025").doute == ""


# ── Ce que disent les numéros voisins ────────────────────────────────────────

ETE = [date(2013, 8, 1) + timedelta(days=i) for i in range(9)]


def test_une_date_loin_de_ses_voisines_se_montre():
    lot = _suite(*ETE[:4], date(2026, 1, 14), *ETE[5:])
    q = _juger(lot, 4)
    assert "2026-01-14" in q.doute and "2013-08-02 au 2013-08-08" in q.doute
    assert not any(_juger(lot, i).doute for i in range(9) if i != 4)                 # la fausse n'accuse pas ses voisines
    assert _juger(_suite(*ETE[:4], ETE[4] + timedelta(days=10), *ETE[5:]), 4).doute == ""      # une petite sortie de l'ordre n'est pas une erreur


def test_une_fausse_date_n_en_excuse_pas_une_autre():
    faux = date(2026, 1, 14)
    assert all(_juger(_suite(*ETE[:4], faux, faux, *ETE[6:]), i).doute for i in (4, 5))
    # tout un lot daté du jour où il a été versé : les voisines du même versement ne témoignent pas
    lot = _suite(*ETE[:4], faux, faux, faux, *ETE[4:8])
    for o in lot[4:7]:
        o["created_at"] = faux
    assert all(_juger(lot, i).doute for i in (4, 5, 6)) and not any(_juger(lot, i).doute for i in (0, 1, 2, 3, 7, 8, 9, 10))


def test_la_premiere_et_la_derniere_sont_jugees_aussi():
    ete, faux = ETE[:8], date(2026, 1, 14)
    assert _juger(_suite(faux, *ete), 0).doute and _juger(_suite(*ete, faux), 8).doute
    assert _juger(_suite(*ete, ete[0] - timedelta(days=60)), 8).doute                                 # la dernière ne vient pas avant les autres
    # une nouvelle saison : la dernière arrive après l'hiver, la première a précédé l'hiver
    assert not _juger(_suite(*ete, date(2014, 5, 10)), 8).doute and not _juger(_suite(date(2012, 11, 1), *ete), 0).doute
    assert not any(_juger(_suite(*ete), i).doute for i in range(8)) and not _juger(_suite(*ete[:3], faux), 3).doute      # trois voisines : trop peu


def test_un_lot_verse_d_un_coup_ne_s_excuse_pas_lui_meme():
    """Au début, au milieu ou à la fin d'une suite : les fausses dates se confirment entre elles."""
    faux = date(2026, 1, 14)
    for combien, debut in ((2, 6), (2, 0), (3, 3), (4, 5), (4, 0)):
        lot = _suite(*ETE)
        for i in range(debut, debut + combien):
            lot[i].update(observed_on=datetime(2026, 1, 14), created_at=faux)
        assert [bool(_juger(lot, i).doute) for i in range(9)] == [debut <= i < debut + combien for i in range(9)], (combien, debut)


def test_des_voisines_versees_le_jour_meme_ne_font_pas_un_bord():
    """Au milieu d'une suite, la tolérance d'une nouvelle saison ne s'applique pas ; à une vraie reprise versée du téléphone, oui."""
    for rang, faux, meme_jour in ((6, date(2014, 5, 1), (7, 8)), (2, date(2012, 11, 1), (0, 1))):
        lot = _suite(*ETE)
        lot[rang].update(observed_on=faux, created_at=faux)
        for k in meme_jour:
            lot[k]["created_at"] = ETE[k]
        assert [bool(_juger(lot, i).doute) for i in range(9)] == [i == rang for i in range(9)], rang
    reprise = [date(2014, 5, 1 + i) for i in range(4)]
    lot = _suite(*ETE, *reprise)
    for k, jour in enumerate(reprise, 9):
        lot[k]["created_at"] = jour
    assert not any(_juger(lot, i).doute for i in range(13))


def test_les_voisines_se_taisent_quand_elles_ne_savent_pas():
    loin = date(2026, 1, 14)
    assert _juger(_suite(ETE[0], loin, ETE[2]), 1).doute == ""                                        # trop peu de voisines
    lot = _suite(*ETE[:4], premier=100) + _suite(loin, premier=400) + _suite(*ETE[4:8], premier=700)
    assert _juger(lot, 4).doute == ""                                                                # numéros trop éloignés
    assert _juger(_suite(*ETE[:4]) + _suite(loin, premier=104, qui=LUC) + _suite(*ETE[4:8], premier=105), 4).doute == ""      # un autre collecteur
    assert _juger(_suite(*ETE[:4]) + _suite(loin, premier=104, prefixe="PAT") + _suite(*ETE[4:8], premier=105), 4).doute == ""
    assert d.Voisines([]).dater(_obs(texte="HL0104")).doute == "" and d.Voisines(_suite(*ETE)).dater(_obs(texte="")).doute == ""


def test_les_zeros_separent_deux_suites():
    """HL0026 est de 2008, HL026 de 2012 : chacune a ses voisines."""
    vieille, neuve = _suite(*ETE, premier=20), _suite(*[j.replace(year=2020) for j in ETE], premier=20)
    for o in neuve:
        o["id"], o["description"] = o["id"] + 5000, o["description"].replace("HL00", "HL0")
    v = d.Voisines(vieille + neuve)
    assert len(v.suites) == 2 and not any(v.dater(o).doute for o in vieille + neuve)


def test_une_date_ecrite_n_est_pas_rejugee_par_les_voisines():
    lot = _suite(*ETE)
    lot[4]["description"] += "\nDate : 3 mai 2010"
    q = _juger(lot, 4)
    assert (q.jour, q.source) == (date(2010, 5, 3), "texte") and not q.doute


# ── L'import ─────────────────────────────────────────────────────────────────

def _commentaire(base, o, **plus):
    """Ce que l'import envoie à Notion pour cette récolte."""
    recu, vrai = {}, base.create

    def create(parent, properties, children=None):
        recu.update(properties)
        return vrai(parent, properties, children)
    base.create = create
    return _importer(base, o, schema=AVEC_COMMENTAIRE, **plus)[0], recu


def test_la_fiche_recoit_la_date_du_texte_et_le_dit():
    (reussite, erreur, retenue), recu = _commentaire(Base(), _obs(1, jour=PHOTO, texte="Date : 17 septembre 2025"))
    assert not erreur and retenue is None and recu["Date"] == {"date": {"start": "2025-09-17"}}
    assert recu["Commentaire"]["rich_text"][0]["text"]["content"] == reussite["date"] and "2025-12-11" in reussite["date"]


def test_l_heure_reste_quand_la_date_est_bonne():
    o = {**_obs(1, jour=PHOTO, texte="Date : 11 décembre 2025"), "time_observed_at": datetime(2025, 12, 11, 22, 30, tzinfo=timezone(timedelta(hours=-5)))}
    (reussite, _, _), recu = _commentaire(Base(), o)
    assert recu["Date"]["date"]["start"] == "2025-12-11T22:30:00-05:00" and "Commentaire" not in recu and reussite["date"] == ""


def test_une_base_sans_commentaire_recoit_quand_meme_la_date():
    base = Base()
    ((reussite, erreur, _),) = _importer(base, _obs(1, jour=PHOTO, texte="Date : 17 septembre 2025"))
    assert reussite and not erreur and base.fiches[0]["properties"]["Date"]["date"]["start"] == "2025-09-17"


def test_une_date_douteuse_ne_cree_rien_puis_entre_une_fois_choisie():
    base, o = Base(), _obs(7, jour=PHOTO, texte="Date : 22 et 23 août 2020")
    ((reussite, erreur, retenue),) = _importer(base, o)
    assert not base.fiches and not reussite and not erreur and retenue.statut == g.DATE_DOUTEUSE
    texte = g.bilan([retenue])
    assert g.TITRES[g.DATE_DOUTEUSE] in texte and "22 et 23 août 2020" in texte and "observations/7" in texte
    # le tableau à l'écran : une ligne cochée, une qui ne l'est pas, une dont la case a été vidée
    lignes = pd.DataFrame([{"Garder": True, "ID": 7, "Date de récolte": "2020-08-23"}, {"Garder": False, "ID": 8, "Date de récolte": "2020-08-24"},
                           {"Garder": True, "ID": 9, "Date de récolte": None}])
    lignes["Date de récolte"] = pd.to_datetime(lignes["Date de récolte"])
    choisies = d.choix(lignes.to_dict("records"))
    assert choisies == {7: date(2020, 8, 23), 9: None}
    ((reussite, _, retenue),) = _importer(base, o, voisines=d.Voisines([o], choisies))
    assert reussite and retenue is None and base.fiches[0]["properties"]["Date"]["date"]["start"] == "2020-08-23"
    ((reussite, _, _),) = _importer(base, _obs(9, jour=PHOTO, texte="Date : 24 août 202"), voisines=d.Voisines([], choisies))
    assert reussite and base.fiches[1]["properties"]["Date"]["date"] is None


def test_la_date_du_texte_sert_aussi_a_reconnaitre_un_doublon():
    """La fiche entrée par Flickr porte le 17 septembre, iNaturalist dit le 11 décembre : même numéro, même récolte."""
    fiche = {"titre": "Russula paludosa", "numero": "PAT2103", "jour": date(2025, 9, 17)}
    base = Base(fiche)
    ((_, _, retenue),) = _importer(base, _obs(1, jour=PHOTO, texte="Fongarium : pat2103\nDate : 17 septembre 2025"))
    assert retenue.statut == g.DEJA_LA and len(base.fiches) == 1
    # une date douteuse n'empêche pas de reconnaître une fiche déjà là
    base = Base({**fiche, "url": "https://www.inaturalist.org/observations/1"})
    ((_, _, retenue),) = _importer(base, _obs(1, jour=PHOTO, texte="Date : 22 et 23 août 2020"))
    assert retenue.statut == g.DEJA_LA


def test_la_description_corrigee_a_l_ecran_compte():
    base, o = Base(), _obs(1, jour=PHOTO, texte="Date : 24 août 202")
    ((reussite, _, _),) = _importer(base, o, description="Date : 24 août 2025")
    assert reussite and base.fiches[0]["properties"]["Date"]["date"]["start"] == "2025-08-24"
    ((_, _, retenue),) = _importer(Base(), o, description="")                       # effacée du tableau : ce que l'auteur a écrit compte encore
    assert retenue.statut == g.DATE_DOUTEUSE


def test_l_app_date_chaque_fiche_et_montre_les_douteuses():
    arbre = ast.parse(APP)
    worker = next(n for n in ast.walk(arbre) if isinstance(n, ast.FunctionDef) and n.name == "import_worker")
    assert "voisines.dater" in ast.unparse(worker) and "dates_recolte.Voisines(obs_map.values(), st.session_state.get('dates_choisies'))" in ast.unparse(arbre)
    boutons = [n for n in ast.walk(arbre) if isinstance(n, ast.If) and "Importer vers Notion" in ast.unparse(n.test)]
    assert "dates_recolte.choix" in APP and "dates_recolte.choix" not in ast.unparse(boutons[0])


if __name__ == "__main__":
    for nom, essai in list(globals().items()):
        if nom.startswith("test_"):
            essai()
            print("ok", nom)
