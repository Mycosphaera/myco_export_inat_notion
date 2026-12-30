"""
enricher.py — Résolution automatique des relations Notion après import iNat.

Remplace les automations natives Notion pour :
  - Espèce (Mycoliste lookup par nom scientifique)
  - Station d'inventaire (code dans Description rapide → Stations DB)
  - Habitat général / Substrat (codes terrain → BDs Habitats / Substrats)
  - Végétation / Hôte - substrat (codes plantes → BD Plantes)
  - Fongarium checkbox (détection du mot "coll" dans Description rapide)

Convention de codes dans le champ Notes iNat (= Description rapide après import) :
  *FSL01          → Station d'inventaire (et Projet déduit du préfixe alphabétique)
  #coll / *coll   → Fongarium (checkbox) — les DEUX préfixes sont acceptés
  !MIX            → Habitat général (via "Code terrain" de la BD Habitats)
  $BOM            → Substrat (via "Code terrain" de la BD Substrats)
  #BOJ            → Végétation (via "code_plante" de la BD Plantes)
  ##BOJ           → Hôte - substrat (via "code_plante" de la BD Plantes)
  #Acer_saccharum → Végétation (rétrocompat : nom latin avec underscore)
  Bouleau jaune   → Végétation (texte libre — match exact contre nom fr/lat/en de la BD)

Note : le préfixe `@` n'est pas utilisable — iNaturalist l'interprète comme une
mention d'utilisateur (autocomplétion), ce qui déclenche du bruit et peut lier
l'observation au mauvais compte. Le `*` (asterisk) remplace donc `#` pour les
stations afin que `#` soit libéré pour les plantes (codes courts plus nombreux).

Les maps sont construites dynamiquement depuis Notion au démarrage de session —
aucune modification de code requise quand une nouvelle station ou un nouveau code est créé.
"""

import math
import re
import time
import random
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import NamedTuple

NOTION_VERSION = "2022-06-28"

# Les IDs des bases de données Notion sont fournis par l'appelant (app.py) qui
# les charge depuis `.streamlit/secrets.toml` (clé [notion]). Cela permet de
# déployer ce code en open source sans embarquer la configuration spécifique
# d'un workspace Notion donné.
#
# Clés attendues dans le dict `db_ids` passé à `build_lookup_maps()` :
#   mycoliste, stations, habitats, substrats, vegetation, projets
#
# Un ID manquant ou vide pour une clé donnée fait skipper le chargement de
# cette BD avec un message dans `_errors` plutôt que de crasher l'app.

# Noms des propriétés Notion dans la DB Observations (à ajuster si renommés)
PROP_ESPECE          = "Espèce"
PROP_STATION         = "Station d'inventaire"
PROP_HABITAT         = "Habitat général"
PROP_SUBSTRAT        = "Substrat"
PROP_VEGETATION      = "Végétation"
PROP_HOTE_SUBSTRAT   = "Hôte - substrat"
PROP_FONGARIUM_CHECK = "Fongarium"
PROP_TAXON_ID        = "Inat Taxon ID"
PROP_PROJET          = "Projet d'inventaire"
PROP_URL_INAT        = "URL Inaturalist"
# Identifiants stables de deux colonnes de la base Observations : ils priment sur le nom.
ID_URL_INAT          = "O%5BMU"
ID_ESPECE            = "MSG%3E"

# Dans la Mycoliste : la relation d'une fiche « espèce vraie » vers sa fiche « s.l. » de MycoQuébec (décision de
# Mathias du 2026-11-23 : « Donc comme ça on a les deux » ; « par prudence on route vers le s.l. »). Une récolte qui
# tombe sur une fiche portant cette relation va à la fiche « s.l. » ; sans la colonne, rien ne change.
PROP_SENS_LARGE      = "Sens large"
ID_SENS_LARGE        = "mJkf"     # identifiant stable de la colonne, créée le 2026-11-24 : il prime sur le nom
PROP_STATUT_NOM      = "Statut nomenclatural"
ID_STATUT_NOM        = "II~F"     # identifiant stable de « Statut nomenclatural » (mesuré le 2026-11-24)


# ---------------------------------------------------------------------------
# Helpers bas niveau
# ---------------------------------------------------------------------------

def _headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


def _query_db_all(
    token: str,
    db_id: str,
    session: requests.Session | None = None,
    filter_properties: list[str] | None = None,
    _fallback_attempted: bool = False,
) -> list:
    """Requête paginée sur une DB Notion — retourne toutes les pages avec retry robuste.

    Si `filter_properties` est fourni et que l'API renvoie 400 (typiquement
    parce qu'un property ID encodé est devenu obsolète après recréation de
    propriété côté Notion), la fonction se rappelle elle-même UNE fois sans
    `filter_properties` pour récupérer toutes les propriétés. Cela évite de
    casser silencieusement le chargement quand Notion recycle des IDs.

    Param interne `_fallback_attempted` : évite la récursion infinie.
    """
    results = []
    cursor = None

    # URL avec filtrage de propriétés si spécifié
    url = f"https://api.notion.com/v1/databases/{db_id}/query"
    if filter_properties:
        params = "&".join([f"filter_properties={p}" for p in filter_properties])
        url = f"{url}?{params}"

    requester = session if session else requests
    
    while True:
        body = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
            
        # Retry loop for the POST request
        last_resp = None
        for attempt in range(5):
            try:
                # Increased timeout to 60s for stability with large Notion databases
                resp = requester.post(url, headers=_headers(token), json=body, timeout=60)
                last_resp = resp
                
                # Success
                if resp.status_code == 200:
                    break
                    
                # Retry on 429 (Rate Limit) or 5xx (Server Error)
                if resp.status_code == 429 or 500 <= resp.status_code < 600:
                    # Exponential backoff + jitter
                    retry_after = resp.headers.get("Retry-After")
                    try:
                        wait = float(retry_after) if retry_after else (2 ** attempt + random.random())
                    except (ValueError, TypeError):
                        wait = 2 ** attempt + random.random()
                    time.sleep(wait)
                    continue
                
                # Other errors: raise immediately
                resp.raise_for_status()
                
            except requests.exceptions.HTTPError as e:
                if e.response is not None:
                    status = e.response.status_code
                    # 400 + filter_properties actif → IDs probablement obsolètes.
                    # Fallback : re-tente UNE fois sans filter_properties.
                    if (
                        status == 400
                        and filter_properties
                        and not _fallback_attempted
                    ):
                        body = (e.response.text or "")[:200]
                        print(
                            f"[Notion] DB {db_id[:8]}... : HTTP 400 avec filter_properties "
                            f"(IDs probablement obsolètes). Re-tentative sans filter_properties.\n"
                            f"  Réponse Notion : {body}"
                        )
                        return _query_db_all(
                            token, db_id, session=session,
                            filter_properties=None, _fallback_attempted=True,
                        )
                    # 4xx (sauf 429) → re-raise, mais log d'abord pour faciliter le debug
                    if 400 <= status < 500 and status != 429:
                        body = (e.response.text or "")[:300]
                        print(
                            f"[Notion] HTTPError {status} for {url}\n"
                            f"  Body: {body}"
                        )
                        raise
                if attempt < 4:
                    time.sleep(2 ** attempt + random.random())
                    continue
                raise
            except requests.exceptions.RequestException as e:
                # Retry on network errors
                if attempt < 4:
                    time.sleep(2 ** attempt + random.random())
                    continue
                raise
        
        if last_resp is None or last_resp.status_code != 200:
            if last_resp:
                last_resp.raise_for_status()
            raise Exception("Impossible de contacter l'API Notion après plusieurs tentatives.")
            
        data = last_resp.json()
        batch_size = len(data.get("results", []))
        results.extend(data.get("results", []))
        
        # Log progress to terminal
        print(f"  [Notion] DB {db_id[:8]}... : {len(results)} pages récupérées...")
        
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
        
    return results


def _get_title(props: dict) -> str:
    """Extrait le texte du champ title d'une page Notion."""
    for v in props.values():
        if v.get("type") == "title" and v.get("title"):
            return v["title"][0].get("plain_text", "").strip()
    return ""


def _get_rich_text(prop: dict) -> str:
    """Extrait la valeur d'un champ rich_text Notion."""
    if prop and prop.get("type") == "rich_text" and prop.get("rich_text"):
        return prop["rich_text"][0].get("plain_text", "").strip()
    return ""


def extract_taxon_id_from_props(props: dict) -> int | None:
    """Extrait l'ID de taxon iNat depuis les propriétés Notion."""
    prop = props.get(PROP_TAXON_ID, {})
    if prop.get("type") == "number" and prop.get("number") is not None:
        try:
            return int(prop["number"])
        except (ValueError, TypeError):
            return None
    return None


def _notion_patch_with_retry(token: str, page_id: str, properties: dict, session: requests.Session | None = None) -> requests.Response:
    """PATCH Notion avec retry exponentiel sur 429 et erreurs réseau."""
    url = f"https://api.notion.com/v1/pages/{page_id}"
    requester = session if session else requests
    
    last_resp = None
    for attempt in range(5):
        try:
            resp = requester.patch(url, headers=_headers(token), json={"properties": properties}, timeout=30)
            last_resp = resp
            if resp.status_code not in {429, 500, 502, 503, 504}:
                return resp
            
            retry_after = resp.headers.get("Retry-After")
            try:
                wait = float(retry_after) if retry_after else (2 ** attempt + random.random())
            except (ValueError, TypeError):
                wait = 2 ** attempt + random.random()
            time.sleep(wait)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, requests.exceptions.RequestException) as e:
            if attempt < 4:
                time.sleep(2 ** attempt + random.random())
                continue
            raise
            
    if last_resp:
        raise requests.exceptions.HTTPError(f"Échec après 5 tentatives (Status: {last_resp.status_code}): {last_resp.text}", response=last_resp)
    raise Exception("Échec PATCH après 5 tentatives pour cause d'erreurs réseau.")


# ---------------------------------------------------------------------------
# Normalisation des noms d'espèces
# ---------------------------------------------------------------------------

def _normalize(name: str) -> str:
    return name.lower().strip()


def _strip_infraspecific(name: str) -> str:
    """'Amanita muscaria var. muscaria' → 'Amanita muscaria'"""
    return re.sub(r'\s+(var\.|subsp\.|f\.|ssp\.|subvar\.)\s+\S+', '', name, flags=re.IGNORECASE).strip()


def couper_anciens_noms(texte: str) -> list[str]:
    """Les noms de la colonne « Ancien(s) Nom », normalisés. La Mycoliste les sépare par « , », « ; » ou « / » : 386
    taxons utilisent « / », soit 824 anciens noms que la coupe à la virgule ne voyait pas (mesuré le 2026-12-29)."""
    return [cle for part in re.split(r"[/,;]", texte or "") if (cle := _normalize(part))]


# ---------------------------------------------------------------------------
# 1. build_lookup_maps
# ---------------------------------------------------------------------------

_SCHEMA_ILLISIBLE = object()


def _schema_mycoliste(token: str, db_id: str, session: requests.Session | None = None):
    """Les colonnes de la Mycoliste ({nom: {id, type, ...}}), ou `_SCHEMA_ILLISIBLE` si Notion ne répond pas."""
    try:
        r = (session or requests).get(f"https://api.notion.com/v1/databases/{db_id}", headers=_headers(token), timeout=30)
        r.raise_for_status()
        return r.json().get("properties") or {}
    except Exception as e:  # noqa: BLE001
        print(f"[Notion] Schéma de la Mycoliste illisible ({e})")
        return _SCHEMA_ILLISIBLE


def _id_colonne(schema: dict, ident: str, nom: str) -> str | None:
    """L'identifiant d'une colonne, retrouvée par son identifiant stable, sinon par son nom (rename-proof, AGENTS.md
    § 7.2 du portail) ; None si elle n'existe pas. Notion rend les identifiants DÉJÀ encodés : jamais réencodés."""
    if ident and any((p or {}).get("id") == ident for p in schema.values()):
        return ident
    p = schema.get(nom)
    return p.get("id") if p else None


def _valeur(props: dict, ident: str | None, nom: str) -> dict:
    """La valeur d'une propriété de page, par son identifiant (chaque valeur porte son « id »), sinon par son nom."""
    if ident:
        for v in props.values():
            if isinstance(v, dict) and v.get("id") == ident:
                return v
    return props.get(nom) or {}


def cibles_sens_large(props: dict) -> list[str]:
    """Les fiches vers lesquelles pointe la relation « Sens large » d'une fiche (lue par son identifiant stable)."""
    return [r["id"] for r in (_valeur(props, ID_SENS_LARGE, PROP_SENS_LARGE).get("relation") or []) if r.get("id")]


def sens_large_de(props: dict) -> str | None:
    """La fiche « s.l. » d'une fiche « espèce vraie », ou None. Une seule cible exigée : deux « s.l. » pour une même
    espèce, c'est ambigu, la récolte n'est pas déplacée (et le chargement le signale)."""
    cibles = cibles_sens_large(props)
    return cibles[0] if len(cibles) == 1 else None


def statut_de(props: dict, ident: str | None = ID_STATUT_NOM) -> str:
    """Le « Statut nomenclatural » d'une fiche (« Ancien nom » pour une fiche absorbée par une fusion), ou ""."""
    return ((_valeur(props, ident, PROP_STATUT_NOM).get("select") or {}).get("name") or "")


def _delai_reprise(retry_after, essai: int) -> float:
    """L'attente avant un nouvel essai : `Retry-After` s'il est un nombre fini et positif, sinon un délai qui double
    (un « -1 », « nan » ou « inf » faisait lever `time.sleep` : relecteur du #41, 2026-11-30)."""
    try:
        attente = float(retry_after) if retry_after else None
    except (ValueError, TypeError):
        attente = None
    if attente is None or not math.isfinite(attente) or attente < 0:
        attente = 2 ** essai + random.random()
    return attente


MOTIF_RELECTURE_RATEE = "« Espèce » laissée telle quelle : l'observation ne s'est pas relue"


def _relation_espece_actuelle(token: str, page_id: str, session: requests.Session | None = None,
                              nom: str | None = PROP_ESPECE) -> list[str] | None:
    """La relation « Espèce » d'une observation, relue MAINTENANT ; None si la page ne se relit pas.

    Même reprise que l'écriture (`_notion_patch_with_retry`) : un 429 ou une panne passagère (5xx) attend
    (`Retry-After`, sinon un délai qui double), une coupure réseau aussi, 5 essais en tout ; un refus net (404, 403…)
    n'est pas retenté. Sans cela, un seul 429 pendant un lot laissait la récolte sans fiche (revue du 2026-11-30)."""
    if not nom:  # colonne « Espèce » introuvable : rien à relire, le diagnostic « Colonnes introuvables » suit
        return []
    requester = session or requests
    url = f"https://api.notion.com/v1/pages/{page_id}"
    motif = ""
    for essai in range(5):
        try:
            r = requester.get(url, headers=_headers(token), timeout=30)
        except requests.exceptions.RequestException as e:
            motif = str(e)
            if essai < 4:
                time.sleep(2 ** essai + random.random())
            continue
        if r.status_code in {429, 500, 502, 503, 504}:
            motif = f"HTTP {r.status_code}"
            if essai < 4:
                time.sleep(_delai_reprise(r.headers.get("Retry-After"), essai))
            continue
        try:
            r.raise_for_status()
            props = r.json().get("properties") or {}
        except Exception as e:  # noqa: BLE001
            motif = str(e)
            break
        return [x.get("id") for x in ((props.get(nom) or {}).get("relation") or []) if x.get("id")]
    print(f"[Notion] Observation {page_id} illisible avant l'écriture de « Espèce » ({motif})")
    return None


def vers_le_sens_large(pid: str | None, sens_large_map: dict | None) -> str | None:
    """La règle de routage (Mathias, 2026-11-23) : une récolte qui tombe sur une fiche « espèce vraie » va à sa fiche
    « s.l. » — l'utilisateur ne sait pas qu'il existe deux taxons. Sans relation, la fiche trouvée ne change pas.
    Une récolte déplacée ensuite sur la fiche espèce par une preuve ADN ne repasse pas par ici (rien ne la relit)."""
    if pid and sens_large_map:
        return sens_large_map.get(pid, pid)
    return pid


def build_lookup_maps(token: str, db_ids: dict | None = None) -> dict:
    """
    Charge les maps de résolution depuis Notion en parallèle.

    Args:
        token : Notion API token.
        db_ids : dict avec les IDs des BDs Notion sous les clés
            'mycoliste', 'stations', 'habitats', 'substrats', 'vegetation',
            'projets'. Chargé par l'appelant depuis la config — voir le
            commentaire en haut du module pour le format.

    Si `db_ids` est None/vide, retourne un dict avec uniquement des maps vides
    et un message dans `_errors` (n'aboie pas, ne crash pas).
    """
    if not db_ids:
        return {
            "species_map": {},
            "taxon_id_map": {},
            "old_names_map": {},
            "fiches_map": {},
            "sens_large_map": {},
            "station_map": {},
            "habitat_codes": {},
            "substrat_codes": {},
            "vegetation_map": {},
            "vegetation_code_map": {},
            "vegetation_fr_map": {},
            "vegetation_en_map": {},
            "projet_map": {},
            "station_names": {},
            "habitat_names": {},
            "substrat_names": {},
            "projet_names": {},
            "vegetation_code_names": {},
            "_errors": ["Configuration manquante : db_ids vide. Vérifie ton secrets.toml."],
        }

    maps: dict = {
        "species_map": {},
        "taxon_id_map": {},
        "old_names_map": {},      # {ancien nom: [fiches]} — proposé, jamais relié seul
        "fiches_map": {},         # {fiche: {"nom", "taxon_id"}} — pour nommer et contrôler une fiche trouvée
        "sens_large_map": {},     # {fiche espèce: sa fiche « s.l. »} (relation « Sens large »)
        "station_map": {},
        "habitat_codes": {},
        "substrat_codes": {},
        "vegetation_map": {},          # Nom latin (rétrocompat #Latin_name)
        "vegetation_code_map": {},     # code_plante (@CODE et @@CODE)
        "vegetation_fr_map": {},       # nom_vernaculaire_fr (bare-text)
        "vegetation_en_map": {},       # nom_vernaculaire_en (bare-text)
        "projet_map": {},
        # Noms lisibles {CODE: nom} — additif, pour le référentiel de codes in-app.
        "station_names": {},
        "habitat_names": {},
        "substrat_names": {},
        "projet_names": {},
        "vegetation_code_names": {},
        "_errors": []
    }

    def _load_mycoliste(session):
        db_id = db_ids.get("mycoliste")
        if not db_id:
            return {"error": "Mycoliste: ID manquant en config (clé `mycoliste_db_id`)"}
        print(f"[Notion] Chargement de Mycoliste ({db_id})...")
        start_t = time.time()
        try:
            # Optimisation : Mycoliste contient 4700+ taxons et est chargée à chaque session
            # (cache 1h). Récupérer toutes les propriétés ferait ~10× la bande passante pour
            # 50+ colonnes morphologiques inutilisées par enricher. On filtre donc sur 3 IDs :
            #   - title    : Nom Latin
            #   - NmF%3F   : Inat Taxon ID (= `NmF?` décodé)
            #   - %3C~w%5C : Ancien(s) Nom (= `<~w\` décodé)
            # Si Notion recycle ces IDs → _query_db_all fait automatiquement un fallback
            # sans filter_properties (cf. signature de _query_db_all).
            props_to_fetch = ["title", "NmF%3F", "%3C~w%5C"]
            # La relation « Sens large » et le statut, retrouvés dans le schéma par leur identifiant stable (le nom en
            # secours). Schéma illisible → toutes les propriétés, plutôt qu'un routage perdu en silence, et c'est dit.
            avertissements = []
            schema = _schema_mycoliste(token, db_id, session)
            if schema is _SCHEMA_ILLISIBLE:
                props_to_fetch, statut_id = None, ID_STATUT_NOM
                avertissements.append("Mycoliste : schéma illisible, toutes les colonnes chargées (plus lent)")
            else:
                sl_id = _id_colonne(schema, ID_SENS_LARGE, PROP_SENS_LARGE)
                statut_id = _id_colonne(schema, ID_STATUT_NOM, PROP_STATUT_NOM)
                props_to_fetch += [i for i in (sl_id, statut_id) if i]
            pages = _query_db_all(token, db_id, session=session, filter_properties=props_to_fetch)
            s_map, t_map, o_map, sl_map, fiches = {}, {}, {}, {}, {}
            vivantes, anciens, cibles = set(), set(), {}
            for p in pages:
                pid = p["id"]
                props = p["properties"]
                vivantes.add(pid)
                name = _get_title(props)
                if name: s_map[_normalize(name)] = pid
                tid = extract_taxon_id_from_props(props)
                if tid is not None: t_map[tid] = pid
                fiches[pid] = {"nom": name, "taxon_id": tid}
                old_name_raw = _get_rich_text(props.get("Ancien(s) Nom", {}))
                for cle in couper_anciens_noms(old_name_raw):
                    if pid not in o_map.setdefault(cle, []):
                        o_map[cle].append(pid)
                if statut_de(props, statut_id) == "Ancien nom":
                    anciens.add(pid)
                c = cibles_sens_large(props)
                if c: cibles[pid] = c
            # une cible ambiguë (deux « s.l. ») ou morte (archivée, « Ancien nom ») ne route pas : la récolte reste sur
            # la fiche trouvée, et c'est dit (revue du 2026-11-24)
            for pid, c in cibles.items():
                if len(c) > 1:
                    avertissements.append(f"Mycoliste : la fiche {pid} pointe vers {len(c)} fiches « s.l. » : pas de routage")
                elif c[0] not in vivantes or c[0] in anciens:
                    avertissements.append(f"Mycoliste : la fiche « s.l. » {c[0]} de {pid} est archivée ou « Ancien nom » : pas de routage")
                else:
                    sl_map[pid] = c[0]
            print(f"[Notion] Mycoliste chargée : {len(s_map)} taxons en {time.time()-start_t:.1f}s"
                  + (f", {len(sl_map)} fiche(s) routée(s) vers leur « s.l. »" if sl_map else ""))
            return {"species_map": s_map, "taxon_id_map": t_map, "old_names_map": o_map, "fiches_map": fiches, "sens_large_map": sl_map,
                    "_avertissements": avertissements}
        except Exception as e:
            print(f"[Notion] Erreur Mycoliste: {e}")
            return {"error": f"Mycoliste: {e}"}

    def _load_stations(session):
        db_id = db_ids.get("stations")
        if not db_id:
            return {"error": "Stations: ID manquant en config (clé `stations_db_id`)"}
        print("[Notion] Chargement des Stations...")
        start_t = time.time()
        try:
            # Pas de filter_properties : les property IDs Notion changent quand
            # la colonne est recréée. Robustesse > perf sur cette petite BD.
            pages = _query_db_all(token, db_id, session=session)
            st_map = {}
            st_names = {}
            for p in pages:
                props = p["properties"]
                title = _get_title(props)
                code = _get_rich_text(props.get("Code de la station", {}))
                if not code:
                    code = title.split()[0] if title else ""
                if code:
                    st_map[code.upper()] = p["id"]
                    st_names[code.upper()] = title or code
            print(f"[Notion] Stations chargées : {len(st_map)} en {time.time()-start_t:.1f}s")
            return {"station_map": st_map, "station_names": st_names}
        except Exception as e:
            print(f"[Notion] Erreur Stations: {e}")
            return {"error": f"Stations: {e}"}

    def _load_habitats(session):
        db_id = db_ids.get("habitats")
        if not db_id:
            return {"error": "Habitats: ID manquant en config (clé `habitats_db_id`)"}
        print("[Notion] Chargement des Habitats...")
        start_t = time.time()
        try:
            # Pas de filter_properties : robustesse face aux changements d'ID Notion.
            pages = _query_db_all(token, db_id, session=session)
            h_map = {}
            h_names = {}
            for p in pages:
                props = p["properties"]
                code = _get_rich_text(props.get("Code terrain", {}))
                if code:
                    h_map[code.upper()] = p["id"]
                    h_names[code.upper()] = _get_title(props) or code
            print(f"[Notion] Habitats chargés : {len(h_map)} en {time.time()-start_t:.1f}s")
            return {"habitat_codes": h_map, "habitat_names": h_names}
        except Exception as e:
            print(f"[Notion] Erreur Habitats: {e}")
            return {"error": f"Habitats: {e}"}

    def _load_substrats(session):
        db_id = db_ids.get("substrats")
        if not db_id:
            return {"error": "Substrats: ID manquant en config (clé `substrats_db_id`)"}
        print("[Notion] Chargement des Substrats...")
        start_t = time.time()
        try:
            # Pas de filter_properties : robustesse face aux changements d'ID Notion.
            pages = _query_db_all(token, db_id, session=session)
            su_map = {}
            su_names = {}
            for p in pages:
                props = p["properties"]
                code = _get_rich_text(props.get("Code terrain", {}))
                if code:
                    su_map[code.upper()] = p["id"]
                    su_names[code.upper()] = _get_title(props) or code
            print(f"[Notion] Substrats chargés : {len(su_map)} en {time.time()-start_t:.1f}s")
            return {"substrat_codes": su_map, "substrat_names": su_names}
        except Exception as e:
            print(f"[Notion] Erreur Substrats: {e}")
            return {"error": f"Substrats: {e}"}

    def _load_vegetation(session):
        db_id = db_ids.get("vegetation")
        if not db_id:
            return {"error": "Végétation: ID manquant en config (clé `vegetation_db_id`)"}
        print("[Notion] Chargement de la Végétation...")
        start_t = time.time()
        try:
            # Property IDs : title (Nom latin), hNJw (code_plante),
            #                oZxm (nom_vernaculaire_fr), %3AUtU (nom_vernaculaire_en),
            #                %5Esso (synonymes_fr — séparés par , ou ;)
            pages = _query_db_all(
                token, db_id, session=session,
                filter_properties=["title", "hNJw", "oZxm", "%3AUtU", "%5Esso"],
            )
            v_latin, v_code, v_fr, v_en = {}, {}, {}, {}
            v_code_names = {}
            for p in pages:
                props = p["properties"]
                pid = p["id"]
                # Nom latin (title)
                latin = _get_title(props)
                if latin:
                    v_latin[_normalize(latin)] = pid
                # code_plante (rich_text) — clé en majuscules pour comparaison @CODE
                code = _get_rich_text(props.get("code_plante", {}))
                if code:
                    v_code[code.upper()] = pid
                    # Toujours peupler le nom (repli sur le code si pas de latin)
                    # pour ne pas afficher un nom vide dans le référentiel.
                    v_code_names[code.upper()] = latin or code
                # nom_vernaculaire_fr — peut contenir plusieurs noms séparés par ; ou ,
                fr_raw = _get_rich_text(props.get("nom_vernaculaire_fr", {}))
                if fr_raw:
                    for part in re.split(r"[,;]", fr_raw):
                        part = part.strip()
                        if part:
                            v_fr[_normalize(part)] = pid
                # nom_vernaculaire_en — idem
                en_raw = _get_rich_text(props.get("nom_vernaculaire_en", {}))
                if en_raw:
                    for part in re.split(r"[,;]", en_raw):
                        part = part.strip()
                        if part:
                            v_en[_normalize(part)] = pid
                # synonymes_fr — alimente la même map fr (priorité au nom canonique
                # déjà inséré, mais on overwrite si plusieurs synonymes pointent ici —
                # acceptable car un synonyme unique pointe vers une seule espèce)
                syn_raw = _get_rich_text(props.get("synonymes_fr", {}))
                if syn_raw:
                    for part in re.split(r"[,;]", syn_raw):
                        part = part.strip()
                        if part:
                            v_fr[_normalize(part)] = pid
            print(
                f"[Notion] Végétation chargée : {len(v_latin)} latins, "
                f"{len(v_code)} codes, {len(v_fr)} fr, {len(v_en)} en "
                f"en {time.time()-start_t:.1f}s"
            )
            return {
                "vegetation_map": v_latin,
                "vegetation_code_map": v_code,
                "vegetation_fr_map": v_fr,
                "vegetation_en_map": v_en,
                "vegetation_code_names": v_code_names,
            }
        except Exception as e:
            print(f"[Notion] Erreur Végétation: {e}")
            return {"error": f"Végétation: {e}"}

    def _load_projets(session):
        db_id = db_ids.get("projets")
        if not db_id:
            return {"error": "Projets: ID manquant en config (clé `projets_db_id`)"}
        print("[Notion] Chargement des Projets d'inventaire...")
        start_t = time.time()
        try:
            pages = _query_db_all(token, db_id, session=session)
            p_map = {}
            p_names = {}
            for p in pages:
                props = p["properties"]
                # Champ "Code" : acronyme officiel (ex: FSL, RNFCT, LT)
                code = _get_rich_text(props.get("Code", {}))
                if code:
                    p_map[code.upper()] = p["id"]
                    p_names[code.upper()] = _get_title(props) or code
            print(f"[Notion] Projets chargés : {len(p_map)} en {time.time()-start_t:.1f}s")
            return {"projet_map": p_map, "projet_names": p_names}
        except Exception as e:
            print(f"[Notion] Erreur Projets: {e}")
            return {"error": f"Projets: {e}"}

    with requests.Session() as session:
        tasks = [
            _load_mycoliste,
            _load_stations,
            _load_habitats,
            _load_substrats,
            _load_vegetation,
            _load_projets,
        ]
        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = [executor.submit(t, session) for t in tasks]
            for fut in as_completed(futures):
                res = fut.result()
                maps["_errors"].extend(res.pop("_avertissements", []))
                if "error" in res:
                    maps["_errors"].append(res["error"])
                else:
                    maps.update(res)

    return maps


# ---------------------------------------------------------------------------
# 2. parse_description_codes
# ---------------------------------------------------------------------------

def _extract_station_prefix(station_code: str) -> str | None:
    """
    Extrait le préfixe alphabétique d'un code station.
    Ex: 'FSL01' → 'FSL', 'LT02' → 'LT', 'RNFCT01' → 'RNFCT', 'MRD-P01' → 'MRD'
    """
    m = re.match(r'^([A-Za-z]+)', station_code)
    return m.group(1).upper() if m else None


# Caractères de ponctuation à retirer aux extrémités des tokens texte libre
_PUNCT_RE = re.compile(r'^[\s.,;:!?()\[\]"\'«»]+|[\s.,;:!?()\[\]"\'«»]+$')


def _strip_punct(token: str) -> str:
    """Enlève la ponctuation aux extrémités d'un token."""
    return _PUNCT_RE.sub("", token)


def _scan_bare_plant_names(
    bare_tokens: list[str],
    latin_map: dict,
    fr_map: dict,
    en_map: dict,
    max_ngram: int = 4,
) -> list[str]:
    """
    Scan greedy longest-first des noms de plantes (latin/fr/en) dans une liste
    de tokens texte libre. Match exact requis contre la BD.

    Retourne une liste de page_ids uniques (ordre de première occurrence).
    """
    if not bare_tokens or not (latin_map or fr_map or en_map):
        return []

    matched_ids: list[str] = []
    consumed = [False] * len(bare_tokens)
    n_tokens = len(bare_tokens)

    # Greedy : du n-gramme le plus long au plus court
    for n in range(min(max_ngram, n_tokens), 0, -1):
        for i in range(n_tokens - n + 1):
            if any(consumed[j] for j in range(i, i + n)):
                continue
            phrase = " ".join(bare_tokens[i:i + n])
            key = _normalize(phrase)
            if not key:
                continue
            pid = latin_map.get(key) or fr_map.get(key) or en_map.get(key)
            if pid:
                if pid not in matched_ids:
                    matched_ids.append(pid)
                for j in range(i, i + n):
                    consumed[j] = True

    return matched_ids


def parse_description_codes(
    description: str,
    station_map: dict,
    habitat_codes: dict,
    substrat_codes: dict,
    vegetation_map: dict | None = None,
    projet_map: dict | None = None,
    vegetation_code_map: dict | None = None,
    vegetation_fr_map: dict | None = None,
    vegetation_en_map: dict | None = None,
) -> dict:
    """
    Extrait les codes terrain depuis Description rapide selon la convention :

      *FSL01          → Station d'inventaire (+ projet déduit du préfixe alpha)
      #coll / *coll   → Fongarium (checkbox) — les deux préfixes acceptés
      !MIX            → Habitat général (via "Code terrain")
      $BOM            → Substrat (via "Code terrain")
      #BOJ            → Végétation (via code_plante)
      ##BOJ           → Hôte - substrat (via code_plante)
      #Acer_saccharum → Végétation (rétrocompat nom latin avec underscore)
      Bouleau jaune   → Végétation (texte libre — match exact contre nom fr/lat/en)

    `@` n'est PAS utilisé : iNaturalist l'interprète comme une mention
    d'utilisateur (autocomplétion sur les noms de membres iNat), ce qui crée
    du bruit et peut lier l'observation au mauvais compte.

    Insensible à la casse pour les codes préfixés. Le texte libre est scanné
    en greedy longest-first jusqu'à 4 mots consécutifs.

    Retourne :
      {
        "station_code"           : str | None,
        "projet_page_id"         : str | None,
        "has_coll"               : bool,
        "habitat_page_ids"       : list[str],
        "substrat_page_ids"      : list[str],
        "vegetation_page_ids"    : list[str],
        "hote_substrat_page_ids" : list[str],
      }
    """
    result = {
        "station_code": None,
        "projet_page_id": None,
        "has_coll": False,
        "habitat_page_ids": [],
        "substrat_page_ids": [],
        "vegetation_page_ids": [],
        "hote_substrat_page_ids": [],
    }

    if not description:
        return result

    vegetation_code_map = vegetation_code_map or {}
    vegetation_fr_map = vegetation_fr_map or {}
    vegetation_en_map = vegetation_en_map or {}
    vegetation_map = vegetation_map or {}
    habitat_codes = habitat_codes or {}
    substrat_codes = substrat_codes or {}
    station_map = station_map or {}

    bare_tokens: list[str] = []

    for raw in description.split():
        if not raw:
            continue
        # *XXX → Station d'inventaire (+ Projet déduit du préfixe alpha).
        # Cas spécial : *coll est accepté comme SYNONYME de #coll (Fongarium) —
        # certains membres tapent * au lieu de #. On tolère les deux.
        if raw.startswith("*"):
            code = _strip_punct(raw[1:]).upper()
            if code == "COLL":
                result["has_coll"] = True
            elif code and code in station_map:
                result["station_code"] = code
                result["projet_page_id"] = None
                if projet_map:
                    prefix = _extract_station_prefix(code)
                    if prefix and prefix in projet_map:
                        result["projet_page_id"] = projet_map[prefix]
            continue

        # ##XXX → Hôte - substrat (lookup via code_plante) — tester AVANT #
        if raw.startswith("##"):
            code = _strip_punct(raw[2:]).upper()
            if code and code in vegetation_code_map:
                pid = vegetation_code_map[code]
                if pid not in result["hote_substrat_page_ids"]:
                    result["hote_substrat_page_ids"].append(pid)
            continue

        # !CODE → Habitat général
        if raw.startswith("!"):
            code = _strip_punct(raw[1:]).upper()
            if code and code in habitat_codes:
                pid = habitat_codes[code]
                if pid not in result["habitat_page_ids"]:
                    result["habitat_page_ids"].append(pid)
            continue

        # $CODE → Substrat
        if raw.startswith("$"):
            code = _strip_punct(raw[1:]).upper()
            if code and code in substrat_codes:
                pid = substrat_codes[code]
                if pid not in result["substrat_page_ids"]:
                    result["substrat_page_ids"].append(pid)
            continue

        # #XXX → Fongarium (#coll) ou Végétation (code_plante puis rétrocompat latin)
        if raw.startswith("#"):
            code = _strip_punct(raw[1:]).upper()
            if not code:
                continue
            if code == "COLL":
                result["has_coll"] = True
            elif code in vegetation_code_map:
                pid = vegetation_code_map[code]
                if pid not in result["vegetation_page_ids"]:
                    result["vegetation_page_ids"].append(pid)
            else:
                # Rétrocompat : #Acer_saccharum → match nom latin
                latin_key = code.replace("_", " ").lower()
                if latin_key in vegetation_map:
                    pid = vegetation_map[latin_key]
                    if pid not in result["vegetation_page_ids"]:
                        result["vegetation_page_ids"].append(pid)
            continue

        # Aucun préfixe → texte libre, candidat au matching de nom de plante
        cleaned = _strip_punct(raw)
        if cleaned:
            bare_tokens.append(cleaned)

    # Scan greedy du texte libre pour les noms de plantes (latin/fr/en)
    bare_matches = _scan_bare_plant_names(
        bare_tokens, vegetation_map, vegetation_fr_map, vegetation_en_map
    )
    for pid in bare_matches:
        if pid not in result["vegetation_page_ids"]:
            result["vegetation_page_ids"].append(pid)

    return result


# ---------------------------------------------------------------------------
# 2b. lint_description_codes — validation NON destructive (aperçu avant import)
# ---------------------------------------------------------------------------

def lint_description_codes(description: str, maps: dict | None = None) -> dict:
    """Analyse les codes d'une description SANS rien écrire — pour prévenir
    l'utilisateur AVANT l'import.

    Contrairement à `parse_description_codes` (qui ignore silencieusement un code
    introuvable), cette fonction distingue les codes RECONNUS des codes ÉCRITS
    mais NON reconnus (faute de frappe, station inexistante…) — la source n°1 de
    « trous » de données. Elle signale aussi l'usage de `@` (piège : iNat le lit
    comme une mention d'utilisateur).

    Le texte libre (noms de plantes en clair) n'est PAS linté : son matching est
    optionnel/greedy, on ne veut pas crier au loup sur de la prose descriptive.

    Retourne :
      {
        "recognized":   [ {"token", "type", "name"} … ],
        "unrecognized": [ {"token", "type"} … ],
        "at_warnings":  [ "@xxx" … ],
        "has_issues":   bool,   # True si unrecognized ou at_warnings
      }
    """
    result = {
        "recognized": [],
        "unrecognized": [],
        "at_warnings": [],
        "has_issues": False,
    }
    # Robustesse : une Description non-textuelle (ex. NaN pandas venant d'un
    # DataFrame) ne doit pas atteindre .split() plus bas → on la traite comme
    # « rien à linter ».
    if not isinstance(description, str) or not description:
        return result

    maps = maps or {}
    station_map         = maps.get("station_map", {}) or {}
    habitat_codes       = maps.get("habitat_codes", {}) or {}
    substrat_codes      = maps.get("substrat_codes", {}) or {}
    vegetation_code_map = maps.get("vegetation_code_map", {}) or {}
    vegetation_map      = maps.get("vegetation_map", {}) or {}
    station_names       = maps.get("station_names", {}) or {}
    habitat_names       = maps.get("habitat_names", {}) or {}
    substrat_names      = maps.get("substrat_names", {}) or {}
    veg_code_names      = maps.get("vegetation_code_names", {}) or {}

    def _ok(token, type_, name):
        result["recognized"].append({"token": token, "type": type_, "name": name or ""})

    def _bad(token, type_):
        result["unrecognized"].append({"token": token, "type": type_})

    for raw in description.split():
        if not raw:
            continue

        # @ : piège iNat (mention d'utilisateur) — jamais un code valide chez nous
        if raw.startswith("@"):
            result["at_warnings"].append(raw)
            continue

        # * : Station (ou *coll = Fongarium)
        if raw.startswith("*"):
            code = _strip_punct(raw[1:]).upper()
            if not code:
                continue
            if code == "COLL":
                _ok(raw, "fongarium", "Fongarium (collection)")
            elif code in station_map:
                _ok(raw, "station", station_names.get(code, code))
            else:
                _bad(raw, "station")
            continue

        # ## : Hôte-substrat (tester AVANT #)
        if raw.startswith("##"):
            code = _strip_punct(raw[2:]).upper()
            if not code:
                continue
            if code in vegetation_code_map:
                _ok(raw, "hôte-substrat", veg_code_names.get(code, code))
            else:
                _bad(raw, "hôte-substrat")
            continue

        # ! : Habitat général
        if raw.startswith("!"):
            code = _strip_punct(raw[1:]).upper()
            if not code:
                continue
            if code in habitat_codes:
                _ok(raw, "habitat", habitat_names.get(code, code))
            else:
                _bad(raw, "habitat")
            continue

        # $ : Substrat
        if raw.startswith("$"):
            code = _strip_punct(raw[1:]).upper()
            if not code:
                continue
            if code in substrat_codes:
                _ok(raw, "substrat", substrat_names.get(code, code))
            else:
                _bad(raw, "substrat")
            continue

        # # : Fongarium (#coll) ou Plante (code_plante, puis nom latin rétrocompat)
        if raw.startswith("#"):
            code = _strip_punct(raw[1:]).upper()
            if not code:
                continue
            if code == "COLL":
                _ok(raw, "fongarium", "Fongarium (collection)")
            elif code in vegetation_code_map:
                _ok(raw, "plante", veg_code_names.get(code, code))
            elif code.replace("_", " ").lower() in vegetation_map:
                _ok(raw, "plante", code.replace("_", " "))
            else:
                _bad(raw, "plante")
            continue

        # Sinon : texte libre → non linté (voir docstring).

    result["has_issues"] = bool(result["unrecognized"] or result["at_warnings"])
    return result


# ---------------------------------------------------------------------------
# 3. L'espèce : la trouver, ou dire pourquoi la case reste vide
# ---------------------------------------------------------------------------
# Jusqu'au 2026-12-29, un nom absent de la Mycoliste laissait « Espèce » vide sans avertir personne (859 fiches). Toute
# recherche qui ne relie rien porte maintenant son motif, rangé dans un de ces quatre cas.

CAS_INTROUVABLE = "introuvable"
CAS_A_CONFIRMER = "à confirmer"
CAS_SANS_NOM    = "sans nom d'espèce"
CAS_A_REPRENDRE = "à reprendre"

TITRES_DES_CAS = {
    CAS_INTROUVABLE: "Noms absents de la Mycoliste",
    CAS_A_CONFIRMER: "À confirmer par toi : une fiche est proposée, rien n'a été relié",
    CAS_SANS_NOM:    "Pas de nom d'espèce",
    CAS_A_REPRENDRE: "À reprendre : l'espèce n'a pas pu être cherchée ou enregistrée",
}


class Recherche(NamedTuple):
    """Ce que la Mycoliste répond pour un nom : une fiche à relier (`page_id`), ou un `cas` et sa `phrase`."""
    page_id: str | None = None            # la fiche à écrire, après le routage « s.l. »
    voie: str = ""                        # « numéro », « nom » ou « espèce parente » : par où la fiche a été trouvée
    fiche: str | None = None              # la fiche trouvée, avant le routage « s.l. »
    cas: str = ""
    phrase: str = ""
    propositions: tuple[str, ...] = ()    # des fiches possibles, à confirmer par un humain


# Réponse d'un appelant qui ne veut pas qu'on touche à « Espèce » : la fiche en porte une, et une mention à protéger.
ESPECE_A_GARDER = Recherche(voie="à garder")


def _noms_essayes(taxon_name: str) -> list[str]:
    """Le nom tel quel, puis sans son rang infraspécifique (« var. guessowii »), puis genre + espèce sans « cf. »."""
    cle = _normalize(taxon_name)
    sans_rang = _normalize(_strip_infraspecific(taxon_name))
    mots = [m for m in sans_rang.split() if m not in ("cf.", "aff.", "sp.", "spp.")]
    return list(dict.fromkeys([cle, sans_rang] + ([f"{mots[0]} {mots[1]}"] if len(mots) >= 2 else [])))


def chercher_espece(taxon_name: str, maps: dict, taxon_id: int | None = None) -> Recherche:
    """
    La fiche de la Mycoliste d'une récolte, du plus sûr au moins sûr :

      1. numéro de taxon iNaturalist  → ignore les synonymes
      2. nom actuel exact             "Amanita muscaria"
      3. ancien nom exact             "Rozites caperatus" → PROPOSÉ, jamais relié
      4. espèce parente               "Amanita muscaria var. guessowii" → "Amanita muscaria"
                                      "Russula cf. emetica" → "Russula emetica"

    La colonne « Ancien(s) Nom » mêle les vrais synonymes et les noms appliqués ici à tort (12 paires sur 25, mesuré le
    2026-09-08) : *Fomitopsis pinicola* y mène à *F. mounceae*, une autre espèce. Un ancien nom seul se propose donc.
    La fiche trouvée passe ensuite par le routage « s.l. » (`vers_le_sens_large`).
    """
    species_map   = maps.get("species_map") or {}
    taxon_id_map  = maps.get("taxon_id_map") or {}
    old_names_map = maps.get("old_names_map") or {}
    sl_map        = maps.get("sens_large_map")

    if not species_map and not taxon_id_map:
        # sans ce cas, une Mycoliste non chargée ferait passer toutes les espèces pour absentes
        return Recherche(cas=CAS_A_REPRENDRE, phrase="la Mycoliste ne s'est pas chargée, l'espèce n'a pas été cherchée")

    def _relier(pid: str, voie: str) -> Recherche:
        return Recherche(page_id=vers_le_sens_large(pid, sl_map), voie=voie, fiche=pid)

    if taxon_id is not None and (pid := taxon_id_map.get(int(taxon_id))):
        return _relier(pid, "numéro")
    if _normalize(taxon_name or "") in ("", "inconnu"):
        return Recherche(cas=CAS_SANS_NOM, phrase="l'observation n'a pas d'identification")

    for i, cle in enumerate(_noms_essayes(taxon_name)):
        if cle in species_map:
            return _relier(species_map[cle], "nom" if i == 0 else "espèce parente")
        if old_names_map.get(cle):
            fiches = dict.fromkeys(vers_le_sens_large(p, sl_map) for p in old_names_map[cle])
            return Recherche(cas=CAS_A_CONFIRMER, propositions=tuple(fiches),
                             phrase="la Mycoliste ne connaît ce nom que comme ancien nom")
    return Recherche(cas=CAS_INTROUVABLE, phrase="ce nom n'est pas dans la Mycoliste")


def lien_fiche(page_id: str) -> str:
    return f"https://app.notion.com/p/{page_id.replace('-', '')}"


def decrire_recherche(nom: str, r: Recherche, maps: dict) -> dict:
    """Le motif d'une case « Espèce » restée vide, prêt à montrer (que du texte : il passe dans l'état du portail)."""
    fiches = maps.get("fiches_map") or {}
    return {"nom": nom or "(sans titre)", "cas": r.cas, "phrase": r.phrase,
            "propositions": [{"nom": (fiches.get(p) or {}).get("nom") or "une fiche de la Mycoliste", "url": lien_fiche(p)}
                             for p in r.propositions]}


def panne_espece(nom: str, detail: str) -> dict:
    """Le motif d'une case restée vide parce que la recherche ou l'écriture n'a pas eu lieu."""
    return decrire_recherche(nom, Recherche(cas=CAS_A_REPRENDRE, phrase=detail), {})


def _md(texte: str) -> str:
    return re.sub(r"([\\`*_\[\]<>])", r"\\\1", texte)


def markdown_sans_espece(sans_espece: list[dict]) -> str:
    """La liste à montrer après un import ou un rattrapage : par cas, un nom par ligne, le lien de chaque fiche."""
    blocs = []
    for cas, titre in TITRES_DES_CAS.items():
        noms: dict[tuple, list] = {}
        for x in sans_espece:
            if x["cas"] == cas:
                pistes = " ou ".join(f"[{_md(p['nom'])}]({p['url']})" for p in x["propositions"])
                noms.setdefault((x["nom"], x["phrase"], pistes), []).append(x.get("url") or "")
        if noms:
            lignes = [f"**{titre}** ({sum(map(len, noms.values()))})", ""]
            for (nom, phrase, pistes), urls in sorted(noms.items(), key=lambda z: z[0][0].lower()):
                liens = ", ".join(f"[fiche{f' {i}' if len(urls) > 1 else ''}]({u})" if u else "fiche sans lien"
                                  for i, u in enumerate(urls, 1))
                lignes.append(f"- **{_md(nom)}** : {_md(phrase)}{f' (peut-être {pistes})' if pistes else ''} · {liens}")
            blocs.append("\n".join(lignes))
    return "\n\n".join(blocs)


# ---------------------------------------------------------------------------
# 3b. Rattraper une fiche déjà dans Notion : ce qu'iNaturalist dit aujourd'hui, puis le titre
# ---------------------------------------------------------------------------

INAT_OBSERVATIONS = "https://api.inaturalist.org/v1/observations"
INAT_PAR_LOT      = 200   # le plus grand lot que l'API accepte
RANGS_D_ESPECE    = {"species", "hybrid", "subspecies", "variety", "form", "infrahybrid"}
_DOUTE_RE         = re.compile(r"\?|/|\b(cf|aff)\b", re.IGNORECASE)


def numero_inat_de(props: dict) -> int | None:
    """Le numéro de l'observation iNaturalist d'une fiche, lu dans son adresse (« URL Inaturalist »)."""
    m = re.search(r"inaturalist\.[a-z.]+/observations/(\d+)", _valeur(props, ID_URL_INAT, PROP_URL_INAT).get("url") or "")
    return int(m.group(1)) if m else None


def taxons_inat_du_jour(numeros: list[int], session: requests.Session | None = None) -> tuple[dict, set]:
    """Le taxon que chaque observation porte AUJOURD'HUI sur iNaturalist (lecture publique, par lots de 200).

    → ({numéro: {"id", "nom", "rang", "parents"}}, {numéros sans réponse}). Une observation sans identification a un nom
    vide ; une observation supprimée n'est ni dans l'un ni dans l'autre. Un lot qui échoue après 5 essais n'est jamais
    confondu avec des observations supprimées : ses fiches sont à reprendre."""
    requester, taxons, sans_reponse = session or requests, {}, set()
    numeros = sorted(set(numeros))
    for debut in range(0, len(numeros), INAT_PAR_LOT):
        lot = numeros[debut:debut + INAT_PAR_LOT]
        if debut:
            time.sleep(1)   # iNaturalist demande une requête par seconde au plus
        resultats = None
        for essai in range(5):
            try:
                r = requester.get(INAT_OBSERVATIONS, params={"id": ",".join(map(str, lot)), "per_page": INAT_PAR_LOT}, timeout=60)
                if r.status_code == 200:
                    resultats = r.json()["results"]
                    break
                motif, attente = f"HTTP {r.status_code}", _delai_reprise(r.headers.get("Retry-After"), essai)
                if r.status_code != 429 and r.status_code < 500:
                    print(f"[iNat] Lot de {len(lot)} observations refusé ({motif})")
                    break
            except (requests.exceptions.RequestException, ValueError, KeyError) as e:
                motif, attente = str(e), _delai_reprise(None, essai)
            print(f"[iNat] Lot de {len(lot)} observations, essai {essai + 1}/5 : {motif}")
            if essai < 4:
                time.sleep(attente)
        if resultats is None:
            sans_reponse.update(lot)
            continue
        for o in resultats:
            t = o.get("taxon") or {}
            taxons[o["id"]] = {"id": t.get("id"), "nom": t.get("name") or "", "rang": t.get("rank") or "",
                               "parents": t.get("ancestor_ids") or []}
    return taxons, sans_reponse


def _binome(nom: str) -> tuple[str, str] | None:
    """(genre, épithète) d'un nom d'espèce, sans « cf. », « aff. », « ? » ni « × » ; None pour un genre, un numéro, « Inconnu »."""
    mots = [m for m in re.sub("[?×]", " ", _normalize(nom)).split() if m not in ("cf.", "aff.", "cf", "aff")]
    ok = len(mots) >= 2 and re.fullmatch(r"[a-zë-]{3,}", mots[0]) and re.fullmatch(r"[a-zë-]{3,}", mots[1]) and mots[1] != "spp"
    return (mots[0], mots[1]) if ok else None


def _meme_epithete(a: str, b: str) -> bool:
    """« Merulius tremellosus » et « Phlebia tremellosa » : la même épithète, à l'accord latin près."""
    x, y = (re.sub(r"(us|um|a|is|e)$", "", n[1]) if (n := _binome(nom)) else None for nom in (a, b))
    return x is not None and x == y


def _variete(nom: str) -> str:
    """Ce qui suit l'espèce, sans son rang : « guessowii » pour « Amanita muscaria var. guessowii », "" pour une espèce."""
    suite = _normalize(nom).split()[2:] if _binome(nom) else []
    return " ".join(m for m in suite if re.fullmatch(r"[a-zë-]{3,}", m) and m not in ("var", "subsp", "ssp", "subvar", "forma"))


def mention_a_proteger(props: dict) -> str:
    """« Nouvelle espèce - Qc », « Espèce rare »… : écrire « Espèce » déclenche l'automatisation Notion qui remplace cette
    mention par « Espèce connue ». Cherchée dans toutes les colonnes à choix, donc à l'abri d'une colonne renommée."""
    for v in props.values():
        nom = ((v.get("select") or {}) if isinstance(v, dict) else {}).get("name") or ""
        if re.search(r"nouvelle esp[èe]ce|esp[èe]ce rare", nom, re.IGNORECASE):
            return nom
    return ""


def chercher_pour_rattrapage(titre: str, maps: dict, inat: dict | None = None, taxon_id: int | None = None) -> Recherche:
    """L'espèce d'une fiche restée vide. Relie seulement par le numéro ou le nom exact, et seulement si rien ne contredit ;
    tout le reste est proposé. `inat` : ce que l'observation porte aujourd'hui (None : pas d'observation, ou supprimée ;
    le titre décide alors seul). `taxon_id` : le numéro de taxon inscrit sur la fiche, utile sans observation."""
    fiches, anciens = maps.get("fiches_map") or {}, maps.get("old_names_map") or {}

    def _confirmer(phrase: str, *cibles: str | None) -> Recherche:
        return Recherche(cas=CAS_A_CONFIRMER, phrase=phrase, propositions=tuple(dict.fromkeys(c for c in cibles if c)))

    def _connait(fiche: str, nom: str) -> bool:
        """La fiche porte-t-elle ce nom : le sien, la même épithète, ou un de ses anciens noms ?"""
        sien = (fiches.get(fiche) or {}).get("nom") or ""
        autre_variete = _variete(sien) and _variete(nom) and _variete(sien) != _variete(nom)
        return _normalize(sien) == _normalize(nom) or (_meme_epithete(sien, nom) and not autre_variete) \
            or fiche in anciens.get(_normalize(nom), ())

    def _titre_d_accord(fiche: str, nom: str) -> bool:
        """Le titre dit-il la même espèce ? Plus strict que `_connait` : une épithète partagée ne suffit pas entre deux
        genres (« Lactarius rubescens » n'est pas « Amanita rubescens »), il faut le même genre ou un ancien nom connu. Et
        une variété écrite dans le titre doit se retrouver dans l'autre nom."""
        sien = (fiches.get(fiche) or {}).get("nom") or ""
        if _variete(titre) and _variete(titre) not in (_variete(nom), _variete(sien)):
            return fiche in anciens.get(_normalize(titre), ())
        return fiche in anciens.get(_normalize(titre), ()) or any(
            _binome(titre)[0] == (_binome(x) or ("",))[0] and _meme_epithete(titre, x) for x in (nom, sien))

    if inat is not None and inat["rang"] not in RANGS_D_ESPECE:
        dit = f"iNaturalist s'arrête aujourd'hui à {inat['nom']}" if inat["nom"] else "iNaturalist ne donne aucun nom aujourd'hui"
        if _binome(titre):
            r = chercher_espece(titre, maps)
            return r if r.cas == CAS_A_REPRENDRE else _confirmer(f"le titre dit une espèce, mais {dit}", r.page_id, *r.propositions)
        return Recherche(cas=CAS_SANS_NOM, phrase=dit)
    if inat is None and not _binome(titre):
        return Recherche(cas=CAS_SANS_NOM, phrase="le titre ne nomme pas une espèce")

    nom, numero = (inat["nom"], inat["id"]) if inat is not None else (titre.replace("?", " ").strip(), taxon_id)
    r = chercher_espece(nom, maps, numero)
    if not r.page_id:
        return r
    fiche = fiches.get(r.fiche) or {}
    if r.voie == "espèce parente":
        return _confirmer("la Mycoliste n'a que l'espèce, pas ce nom exact", r.page_id)
    if r.voie == "numéro" and not _connait(r.fiche, nom):
        return _confirmer("le lien ne tient qu'au numéro iNaturalist, les noms diffèrent", r.page_id)
    if r.voie == "nom" and numero is not None and fiche.get("taxon_id") not in (None, numero):
        return _confirmer("même nom, mais la fiche porte un autre numéro iNaturalist", r.page_id)
    if _DOUTE_RE.search(fiche.get("nom") or "") and not _DOUTE_RE.search(nom):
        return _confirmer("la fiche trouvée est un « aff. » ou un « cf. »", r.page_id)
    if inat is None:
        return _confirmer("un doute est écrit dans le titre", r.page_id) if _DOUTE_RE.search(titre) else r

    # iNaturalist nomme une espèce : le titre dit-il autre chose ?
    if _normalize(titre) == _normalize(nom):
        return r
    if _DOUTE_RE.search(titre):
        return _confirmer("un doute est écrit dans le titre", r.page_id)
    if _binome(titre):
        if not _titre_d_accord(r.fiche, nom):
            return _confirmer(f"le titre dit {titre}, iNaturalist dit aujourd'hui {nom}", r.page_id)
        return r
    # « Russula », « Russula sp. 1 », « Paludosinae » : le premier mot suffit à dire un autre genre ou une autre section.
    mot = (_normalize(titre).split() or [""])[0]
    plus_haut = (maps.get("species_map") or {}).get(mot)
    if re.fullmatch(r"[a-zë-]{4,}", mot) and mot not in ("inconnu", "inconnue", "fungi", "life", nom.lower().split()[0]) \
            and (fiches.get(plus_haut) or {}).get("taxon_id") not in inat["parents"]:
        return _confirmer(f"le titre dit {titre}, iNaturalist dit aujourd'hui {nom}", r.page_id)
    return r


# ---------------------------------------------------------------------------
# 4. resolve_and_update_relations
# ---------------------------------------------------------------------------

def resolve_and_update_relations(
    page_id: str,
    taxon_name: str,
    description: str,
    maps: dict,
    token: str,
    db_props_schema: dict | None = None,
    taxon_id: int | None = None,
    session: requests.Session | None = None,
    *,
    espece_actuelle: list | None = None,
    recherche: Recherche | None = None,
    rapport: dict | None = None,
) -> tuple[bool, str]:
    """
    Résout les relations pour une observation Notion et met à jour la page.

    Paramètres :
      page_id         — ID de la page Notion à mettre à jour
      taxon_name      — Nom scientifique iNat (ex : "Amanita muscaria")
      description     — Contenu du champ Description rapide (= Notes iNat)
      maps            — Résultat de build_lookup_maps()
      token           — Token Notion
      db_props_schema — Schéma des propriétés Notion (pour détecter le nom exact du checkbox Fongarium)
      taxon_id        — ID numérique iNat du taxon (obs['taxon']['id']) — match prioritaire
      recherche       — Résultat déjà décidé par l'appelant (`batch_resolve`) ; sinon `chercher_espece()`
      rapport         — Dict vide fourni par l'appelant : reçoit le motif (`decrire_recherche`) si « Espèce » n'est pas
                        posée, quoi que réponde la fonction ; reste vide si elle l'est. `success` ne le dit pas : il
                        est vrai dès qu'une station ou un habitat a été écrit.

    Retourne (success: bool, message: str).
    """
    station_map         = maps.get("station_map", {})
    habitat_codes       = maps.get("habitat_codes", {})
    substrat_codes      = maps.get("substrat_codes", {})
    vegetation_map      = maps.get("vegetation_map", {})
    vegetation_code_map = maps.get("vegetation_code_map", {})
    vegetation_fr_map   = maps.get("vegetation_fr_map", {})
    vegetation_en_map   = maps.get("vegetation_en_map", {})
    projet_map          = maps.get("projet_map", {})

    parsed = parse_description_codes(
        description, station_map, habitat_codes, substrat_codes,
        vegetation_map, projet_map,
        vegetation_code_map, vegetation_fr_map, vegetation_en_map,
    )
    rapport = rapport if rapport is not None else {}
    trouvee = recherche if recherche is not None else chercher_espece(taxon_name, maps, taxon_id)
    species_id = trouvee.page_id
    # Une récolte déjà rangée sur une fiche espèce de ce « s.l. » y reste — déplacée à la main sur preuve ADN (« IL
    # POURRA ÊTRE CHANGÉ AVEC UNE PREUVE D'adn À POSTERIORI », Mathias, 2026-11-23), qu'elle soit arrivée là par le
    # routage, depuis une autre espèce du même complexe ou depuis une identification au niveau du complexe.
    # Dans un lot (`batch_resolve` passe `espece_actuelle`, lue au DÉBUT du lot), on n'écrit jamais ce que cette copie
    # montre déjà en place : une copie périmée n'écrase donc rien. Sinon la relation est relue juste avant l'écriture ;
    # la fenêtre se réduit sans disparaître, l'API de Notion n'a pas d'écriture conditionnelle. Relecture ratée →
    # « Espèce » n'est pas touchée. (Revues du 2026-11-24, du 2026-11-29 et relecteurs du 2026-11-30.)
    sl_map = maps.get("sens_large_map") or {}
    ne_pas_toucher_espece = False   # la relecture a échoué
    espece_gardee = trouvee is ESPECE_A_GARDER   # ou déjà sur la fiche visée, ou sur une fiche espèce de ce « s.l. »

    def _deja_rangee(courant: list) -> bool:
        return species_id in courant or any(sl_map.get(x) == species_id for x in courant)

    # Une fiche vide au début du lot est relue aussi, « s.l. » ou non : quelqu'un a pu la remplir pendant le lot.
    if espece_actuelle is not None and species_id and (not espece_actuelle or species_id in sl_map.values()):
        if _deja_rangee(espece_actuelle):
            espece_gardee = True
        else:
            relue = _relation_espece_actuelle(token, page_id, session, PROP_ESPECE)
            if relue is None:
                ne_pas_toucher_espece = True
            elif _deja_rangee(relue) or (relue and not espece_actuelle):
                espece_gardee = True

    props: dict = {}
    log: list   = []

    # Espèce
    if ne_pas_toucher_espece:
        log.append(f"{MOTIF_RELECTURE_RATEE} ({taxon_name})")
        rapport.update(panne_espece(taxon_name, "l'observation ne s'est pas relue, rien n'a été écrit"))
    elif espece_gardee:
        log.append(f"Espèce gardée : la fiche en porte déjà une ({taxon_name})")
    elif species_id:
        props[PROP_ESPECE] = {"relation": [{"id": species_id}]}
        log.append(f"Espèce→{taxon_name}")
    else:
        log.append(f"Espèce laissée vide ({taxon_name}) : {trouvee.phrase}")
        rapport.update(decrire_recherche(taxon_name, trouvee, maps))

    # Station d'inventaire
    if parsed["station_code"]:
        sid = station_map.get(parsed["station_code"])
        if sid:
            props[PROP_STATION] = {"relation": [{"id": sid}]}
            log.append(f"Station→{parsed['station_code']}")
        else:
            log.append(f"Station non trouvée ({parsed['station_code']})")

    # Projet d'inventaire (déduit du préfixe de la station)
    if parsed.get("projet_page_id"):
        props[PROP_PROJET] = {"relation": [{"id": parsed["projet_page_id"]}]}
        prefix = _extract_station_prefix(parsed["station_code"]) if parsed["station_code"] else "?"
        log.append(f"Projet→{prefix}")

    # Fongarium checkbox ("coll")
    if parsed["has_coll"]:
        fong_key = PROP_FONGARIUM_CHECK
        if db_props_schema:
            # Détection dynamique du nom exact (au cas où renommé)
            fong_key = next(
                (k for k, v in db_props_schema.items() if "fongarium" in k.lower() and v.get("type") == "checkbox"),
                PROP_FONGARIUM_CHECK,
            )
        props[fong_key] = {"checkbox": True}
        log.append("Fongarium→✓")

    # Habitat général
    if parsed["habitat_page_ids"]:
        props[PROP_HABITAT] = {"relation": [{"id": hid} for hid in parsed["habitat_page_ids"]]}
        log.append(f"Habitat→{len(parsed['habitat_page_ids'])} lié(s)")

    # Substrat
    if parsed["substrat_page_ids"]:
        props[PROP_SUBSTRAT] = {"relation": [{"id": sid} for sid in parsed["substrat_page_ids"]]}
        log.append(f"Substrat→{len(parsed['substrat_page_ids'])} lié(s)")

    # Végétation
    if parsed["vegetation_page_ids"]:
        props[PROP_VEGETATION] = {"relation": [{"id": vid} for vid in parsed["vegetation_page_ids"]]}
        log.append(f"Végétation→{len(parsed['vegetation_page_ids'])} liée(s)")

    # Hôte - substrat (préfixe ##CODE)
    if parsed["hote_substrat_page_ids"]:
        props[PROP_HOTE_SUBSTRAT] = {"relation": [{"id": hid} for hid in parsed["hote_substrat_page_ids"]]}
        log.append(f"Hôte-substrat→{len(parsed['hote_substrat_page_ids'])} lié(s)")

    if not props:
        if not espece_gardee:
            # Le motif reste dans la réponse : relecture ratée (le lot range la page parmi celles à reprendre) ou espèce
            # introuvable. « Rien à résoudre » le perdait, et l'écran ignorait cette réponse.
            return False, " | ".join(log)
        return False, "Rien à résoudre"

    try:
        resp = _notion_patch_with_retry(token, page_id, props, session=session)
    except Exception as e:
        if species_id and not espece_gardee:
            rapport.update(panne_espece(taxon_name, "l'écriture dans Notion a échoué"))
        if ne_pas_toucher_espece:  # le motif de la relecture ratée ne se perd pas dans l'exception (relecteurs, 2026-11-30)
            raise RuntimeError(f"{e} | {MOTIF_RELECTURE_RATEE} ({taxon_name})") from e
        raise
    if resp.status_code == 200:
        return True, " | ".join(log)
    if species_id and not espece_gardee:
        rapport.update(panne_espece(taxon_name, f"Notion a refusé l'écriture (HTTP {resp.status_code})"))
    echec = f"HTTP {resp.status_code}: {resp.text[:300]}"
    if ne_pas_toucher_espece:
        echec += f" | {MOTIF_RELECTURE_RATEE} ({taxon_name})"
    return False, echec


# ---------------------------------------------------------------------------
# 5. batch_resolve — résolution rétroactive sur un lot d'observations Notion
# ---------------------------------------------------------------------------

def batch_resolve(
    token: str,
    obs_db_id: str,
    maps: dict,
    db_props_schema: dict | None = None,
    filter_unresolved: bool = True,
    progress_callback=None,
) -> dict:
    """
    Résout les relations pour toutes les observations d'une DB Notion.

    Si filter_unresolved=True, ne traite que les pages sans relation Espèce.
    progress_callback(current, total) — appelé après chaque page traitée.

    Une page sans espèce part du taxon que son observation iNaturalist porte AUJOURD'HUI, puis du titre
    (`chercher_pour_rattrapage`) ; une mention « Nouvelle espèce » ou « Espèce rare » n'est jamais écrasée. En mode
    forcé, une page qui a déjà une espèce suit son titre, comme avant.

    Retourne { "success": int, "skipped": int, "errors": list[str], "total": int, "reliees": int, "sans_espece": list }.
    « reliees » compte les cases « Espèce » remplies ; « sans_espece » garde chaque page restée vide, avec son motif, son
    lien et les fiches proposées (cf. `markdown_sans_espece`).
    « errors » garde aussi, avec leur identifiant, les pages dont « Espèce » n'a pas été écrite faute d'avoir pu
    relire l'observation : à reprendre.
    """
    success = 0
    skipped = 0
    errors  = []
    reliees = 0
    sans_espece = []

    with requests.Session() as session:
        # Re-fetch pages using the session if we need to query the whole DB
        pages = _query_db_all(token, obs_db_id, session=session)

        def _espece_de(page: dict) -> list:
            return [r.get("id") for r in _valeur(page["properties"], ID_ESPECE, PROP_ESPECE).get("relation") or []]

        if filter_unresolved:
            pages = [p for p in pages if not _espece_de(p)]

        numeros = {p["id"]: n for p in pages if not _espece_de(p) and (n := numero_inat_de(p["properties"]))}
        inat, sans_reponse = taxons_inat_du_jour(list(numeros.values()), session)

        total = len(pages)
        for i, page in enumerate(pages):
            page_id = page["id"]
            props   = page["properties"]

            taxon_name = titre = _get_title(props)
            description = _get_rich_text(props.get("Description rapide", {}))
            taxon_id = extract_taxon_id_from_props(props)
            espece, recherche, rapport = _espece_de(page), None, {}
            mention = mention_a_proteger(props)

            if not espece:
                numero = numeros.get(page_id)
                if numero in sans_reponse:
                    recherche = Recherche(cas=CAS_A_REPRENDRE, phrase="iNaturalist n'a pas répondu")
                else:
                    du_jour = inat.get(numero)
                    # le nom montré est celui qu'on a cherché : le titre, si iNaturalist ne nomme pas une espèce
                    if du_jour and du_jour["nom"] and not (_binome(titre) and du_jour["rang"] not in RANGS_D_ESPECE):
                        taxon_name = du_jour["nom"]
                    recherche = chercher_pour_rattrapage(titre, maps, du_jour, taxon_id)
                if recherche.page_id and mention:
                    recherche = Recherche(cas=CAS_A_CONFIRMER, propositions=(recherche.page_id,),
                                          phrase=f"la fiche porte « {mention} », que l'automatisation Notion effacerait")
            elif not titre:
                skipped += 1
                if progress_callback:
                    progress_callback(i + 1, total)
                continue
            elif mention:
                recherche = ESPECE_A_GARDER

            try:
                ok, msg = resolve_and_update_relations(
                    page_id, taxon_name, description, maps, token, db_props_schema,
                    taxon_id=taxon_id, session=session, espece_actuelle=espece,
                    recherche=recherche, rapport=rapport,
                )
                if MOTIF_RELECTURE_RATEE in msg:
                    # réussie ou non pour le reste, sa fiche n'est pas posée : elle est à reprendre
                    errors.append(f"Page {page_id} — à reprendre : {msg}")
                if ok:
                    success += 1
                else:
                    if "HTTP" in msg and MOTIF_RELECTURE_RATEE not in msg:
                        errors.append(f"Page {page_id}: {msg}")
                    skipped += 1
            except Exception as e:
                errors.append(f"Page {page_id} (Exception): {e}")
                skipped += 1
                rapport = rapport or panne_espece(taxon_name, "la page n'a pas pu être traitée")

            if not espece:
                if rapport:
                    sans_espece.append({**rapport, "url": page.get("url") or lien_fiche(page_id)})
                elif ok and msg.startswith("Espèce→"):   # et non une espèce posée par quelqu'un pendant le lot
                    reliees += 1

            if progress_callback:
                progress_callback(i + 1, total)

    return {
        "success": success, 
        "skipped": skipped, 
        "errors": errors, 
        "total": success + skipped,
        "reliees": reliees,
        "sans_espece": sans_espece,
    }
