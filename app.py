import streamlit as st
import pandas as pd
import requests
from pyinaturalist import get_observations, get_places_autocomplete, get_taxa_autocomplete
from notion_client import Client
from notion_client.errors import APIResponseError
from datetime import date, timedelta
from labels import generate_label_pdf
from database import get_user_by_email, create_user_profile, update_user_profile, get_taken_fongarium_prefixes
from inat_validation import validate_inat_username, resolve_inat_identity, looks_like_invalid_inat_username, resolve_search_user_id
from fongarium import suggest_fongarium_prefix, compute_next_fongarium, is_unknown_select_option_error

import dataclasses
import re
import time
import random
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote
import csv_cleaner
import enricher
import dates_recolte
import garde_fou


# --- SECRETS MANAGEMENT ---
def _get_notion_secret(*keys):
    """
    Lookup d'une clé secret dans st.secrets["notion"] OU à la racine.
    Permet d'utiliser soit [notion]\\ntoken="...", soit NOTION_TOKEN="..." à la racine
    (utile pour Streamlit Cloud qui supporte les deux conventions).
    """
    try:
        section = st.secrets.get("notion", {})
    except Exception:
        section = {}
    for k in keys:
        if k in section and section[k]:
            return section[k]
    for k in keys:
        try:
            if k in st.secrets and st.secrets[k]:
                return st.secrets[k]
        except Exception:
            continue
    return None


def _format_notion_db_id(db_id):
    """
    Nettoie et formate un ID Notion au format UUID standard (8-4-4-4-12).

    Retourne None si db_id est falsy, n'est pas une string, ou ne peut pas
    être nettoyé en 32 caractères hexadécimaux — ce qui permet au caller
    d'afficher un message d'erreur clair plutôt que de laisser re.sub() planter
    avec un TypeError quand les secrets Streamlit ne sont pas chargés.
    """
    if not db_id or not isinstance(db_id, str):
        return None
    cleaned = re.sub(r'[^a-fA-F0-9]', '', db_id)
    if len(cleaned) == 32:
        return f"{cleaned[:8]}-{cleaned[8:12]}-{cleaned[12:16]}-{cleaned[16:20]}-{cleaned[20:]}"
    # Fallback historique : laisser passer la valeur nettoyée même si pas 32 chars
    # (l'API Notion renverra une erreur 400 plus parlante côté serveur).
    return cleaned or None


try:
    NOTION_TOKEN = _get_notion_secret("token", "NOTION_TOKEN")
    DATABASE_ID  = _get_notion_secret("database_id", "DATABASE_ID")

    # IDs des BDs Notion supplémentaires (Mycoliste, Stations, Habitats, Substrats,
    # Plantes du Québec, Projets, Portail du mycologue). Chargés depuis la config
    # plutôt que hardcodés : le projet est open source, chaque déploiement aura
    # son propre workspace Notion.
    NOTION_DB_IDS = {
        "mycoliste":  _get_notion_secret("mycoliste_db_id",  "MYCOLISTE_DB_ID")  or "",
        "stations":   _get_notion_secret("stations_db_id",   "STATIONS_DB_ID")   or "",
        "habitats":   _get_notion_secret("habitats_db_id",   "HABITATS_DB_ID")   or "",
        "substrats":  _get_notion_secret("substrats_db_id",  "SUBSTRATS_DB_ID")  or "",
        "vegetation": _get_notion_secret("vegetation_db_id", "VEGETATION_DB_ID") or "",
        "projets":    _get_notion_secret("projets_db_id",    "PROJETS_DB_ID")    or "",
    }
    PORTAIL_MYCOLOGUE_DB_ID = _get_notion_secret(
        "portail_mycologue_db_id", "PORTAIL_MYCOLOGUE_DB_ID",
    ) or ""

    has_secrets = bool(NOTION_TOKEN and DATABASE_ID)
except Exception:
    has_secrets = False
    NOTION_TOKEN = None
    DATABASE_ID = None
    NOTION_DB_IDS = {}
    PORTAIL_MYCOLOGUE_DB_ID = ""

# --- PAGE CONFIGURATION ---
st.set_page_config(page_title="Portail Myco", layout="wide")

# --- 2. GESTION DE LA SESSION ---
if 'authenticated' not in st.session_state:
    st.session_state.authenticated = False
if 'username' not in st.session_state:
    st.session_state.username = ""
if 'user_info' not in st.session_state:
    st.session_state.user_info = {} # To store full profile
if 'props_schema' not in st.session_state:
    st.session_state.props_schema = {}
if 'enricher_maps' not in st.session_state:
    st.session_state.enricher_maps = None

@st.cache_data(ttl=600, show_spinner="Chargement du schéma Notion...")
def fetch_notion_schema(token, db_id):
    """
    Récupère le schéma (propriétés) de la base de données Notion.
    
    Args:
        token (str): Token Notion.
        db_id (str): ID de la base.
        
    Returns:
        dict: Dictionnaire des propriétés de la base.
    """
    if not token or not db_id:
        return {}
    
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json"
    }
    
    api_url_db = f"https://api.notion.com/v1/databases/{db_id}"
    try:
        resp = requests.get(api_url_db, headers=headers, timeout=10)
        if resp.status_code == 200:
            return resp.json().get("properties", {})
        else:
            print(f"Notion Schema Error {resp.status_code}: {resp.text}")
            return {}
    except Exception as e:
        print(f"Notion Schema Exception: {e}")
        return {}

@st.cache_data(ttl=300, show_spinner="Vérification des doublons sur Notion...")
def _cached_check_notion_duplicates(ids_tuple, token, db_id, url_property_name):
    """
    Vérifie quels IDs iNaturalist parmi la liste fournie existent déjà dans Notion, en utilisant l'URL.
    Fait des requêtes par paquets de 100 en parallèle pour optimiser la performance.
    """

    existing_ids = set()
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json"
    }
    api_url = f"https://api.notion.com/v1/databases/{db_id}/query"
    
    def query_chunk(chunk):
        chunk_existing = set()
        payload = {
            "filter": {
                "or": [
                    {
                        "property": url_property_name,
                        "url": {
                            "contains": str(obs_id)
                        }
                    } for obs_id in chunk
                ]
            }
        }
        
        try:
            with requests.Session() as session:
                session.headers.update(headers)
                has_more = True
                while has_more:
                    last_resp = None
                    for attempt in range(5):
                        try:
                            resp = session.post(api_url, json=payload, timeout=60)
                            last_resp = resp
                            if resp.status_code == 200:
                                break
                            if resp.status_code == 429 or 500 <= resp.status_code < 600:
                                retry_after = resp.headers.get("Retry-After")
                                wait = float(retry_after) if retry_after else (2 ** attempt + random.random())
                                time.sleep(wait)
                                continue
                            break
                        except requests.RequestException:
                            if attempt < 4:
                                time.sleep(2 ** attempt + random.random())
                                continue
                            break

                    if last_resp and last_resp.status_code == 200:
                        data = last_resp.json()
                        for r in data.get("results", []):
                            url_val = r.get("properties", {}).get(url_property_name, {}).get("url")
                            if url_val:
                                match = re.search(r'/(\d+)', url_val)
                                if match:
                                    chunk_existing.add(match.group(1))
                        
                        has_more = data.get("has_more", False)
                        if has_more:
                            payload["start_cursor"] = data.get("next_cursor")
                    else:
                        if last_resp is not None:
                            last_resp.raise_for_status()
                        raise RuntimeError("Échec de la requête Notion après plusieurs tentatives.")
        except Exception as e:
            raise e
        return chunk_existing

    # Notion limits 'or' filters to 100 conditions.
    chunks = [ids_tuple[i:i+100] for i in range(0, len(ids_tuple), 100)]
    
    with ThreadPoolExecutor(max_workers=min(len(chunks), 8)) as executor:
        futures = [executor.submit(query_chunk, c) for c in chunks]
        for fut in as_completed(futures):
            existing_ids.update(fut.result())
            
    return existing_ids


@st.cache_data(ttl=3600, show_spinner="Chargement des référentiels taxonomiques...")
def cached_build_lookup_maps(token):
    """Charge et met en cache les référentiels Mycoliste, Stations, etc.

    Les IDs des BDs Notion sont passés depuis la config (st.secrets) plutôt
    que hardcodés — voir NOTION_DB_IDS plus haut.
    """
    return enricher.build_lookup_maps(token, db_ids=NOTION_DB_IDS)


def get_existing_notion_ids(ids, token, db_id, props_schema=None):
    """
    Vérifie quels IDs iNaturalist parmi la liste fournie existent déjà dans Notion, en utilisant l'URL.
    """
    if not ids or not token or not db_id:
        return set()
    
    url_property_name = None
    if props_schema:
        # On cherche une propriété de type 'url' dont le nom contient 'inaturalist'
        url_property_name = next((k for k, v in props_schema.items() 
                                 if v.get("type") == "url" 
                                 and "inaturalist" in k.lower()), None)
    
    if not url_property_name:
        # Si aucune propriété URL valide n'est trouvée, on lève une exception pour stopper l'import
        raise RuntimeError("Impossible de vérifier les doublons : la colonne 'URL iNaturalist' est introuvable ou n'est pas de type URL dans Notion.")
    
    # Convert to tuple for caching
    all_existing_ids = _cached_check_notion_duplicates(tuple(ids), token, db_id, url_property_name)
        
    # Return only the IDs that were actually in our requested list
    return all_existing_ids.intersection(set(ids))


def get_notion_mycologists():
    """
    Récupère la liste des options de la propriété 'Mycologue' dans la base Notion.

    Returns:
        list: Une liste triée des noms de mycologues disponibles.
    """
    try:
        if not has_secrets: return []
        props = fetch_notion_schema(NOTION_TOKEN, DATABASE_ID)

        # On cherche la colonne "Mycologue" (Select ou Multi-select)
        # On utilise une recherche insensible à la casse pour plus de robustesse
        myco_key = next((k for k in props if "mycologue" in k.lower()), "Mycologue")
        myco_prop = props.get(myco_key, {})
        options = []

        if myco_prop.get("type") == "select":
            options = [opt["name"] for opt in myco_prop.get("select", {}).get("options", [])]
        elif myco_prop.get("type") == "multi_select":
            options = [opt["name"] for opt in myco_prop.get("multi_select", {}).get("options", [])]

        return sorted(options)
    except Exception as e:
        print(f"Erreur Retrieve Notion Schema: {e}")
        return []


@st.cache_data(ttl=3600, show_spinner="Chargement des mycologues du Portail Notion...")
def fetch_portail_pages(token):
    """
    Charge toutes les pages de la BD "Portail du mycologue" sur Notion.

    Retour : liste de dicts triée par Nom complet, chacun avec :
      - page_id       : str (UUID Notion)
      - nom_complet   : str (titre de la page)
      - inat_login    : str (champ "Inaturalist (nom d'utilisateur)" ou "")
      - inat_user_id  : str (champ "iNaturalist ID" numérique ou "") — ancre de recherche
      - alias         : str (champ "Alias dans la BD Observations" ou "")
      - label         : str (texte affichable, ex: "Mathias Rocheleau-Duplain (iNat: mycosystema)")

    Utilisé pour :
      1. Le dropdown de sélection à la création de profil Streamlit
      2. Le popup de migration pour les utilisateurs existants
      3. Le lookup futur par login iNat pour les imports admin (autre user)
    """
    if not token or not PORTAIL_MYCOLOGUE_DB_ID:
        return []

    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }
    url = f"https://api.notion.com/v1/databases/{PORTAIL_MYCOLOGUE_DB_ID}/query"
    results = []
    cursor = None

    try:
        while True:
            body = {"page_size": 100}
            if cursor:
                body["start_cursor"] = cursor
            resp = requests.post(url, headers=headers, json=body, timeout=60)
            if resp.status_code != 200:
                print(f"[Portail] HTTP {resp.status_code}: {resp.text[:200]}")
                break
            data = resp.json()
            for p in data.get("results", []):
                props = p.get("properties", {})
                # Nom complet (title)
                nom = ""
                for v in props.values():
                    if v.get("type") == "title" and v.get("title"):
                        nom = v["title"][0].get("plain_text", "").strip()
                        break
                # iNat username (rich_text)
                inat = ""
                inat_prop = props.get("Inaturalist (nom d'utilisateur)", {})
                if inat_prop.get("type") == "rich_text" and inat_prop.get("rich_text"):
                    inat = inat_prop["rich_text"][0].get("plain_text", "").strip()
                # Alias (rich_text)
                alias = ""
                alias_prop = props.get("Alias dans la BD Observations", {})
                if alias_prop.get("type") == "rich_text" and alias_prop.get("rich_text"):
                    alias = alias_prop["rich_text"][0].get("plain_text", "").strip()
                # iNat ID numérique (rich_text) — ancre de jointure la PLUS robuste :
                # utilisé comme `user_id` de recherche, un ID numérique ne renvoie
                # jamais de 422 (contrairement à un login/courriel mal formé).
                inat_uid = ""
                uid_prop = props.get("iNaturalist ID", {})
                if uid_prop.get("type") == "rich_text" and uid_prop.get("rich_text"):
                    inat_uid = uid_prop["rich_text"][0].get("plain_text", "").strip()
                if not nom:
                    continue
                label = nom
                if inat:
                    label += f" (iNat: {inat})"
                elif alias and alias != nom:
                    label += f" (alias: {alias})"
                results.append({
                    "page_id": p["id"],
                    "nom_complet": nom,
                    "inat_login": inat,
                    "inat_user_id": inat_uid,
                    "alias": alias,
                    "label": label,
                })
            if not data.get("has_more"):
                break
            cursor = data.get("next_cursor")
    except Exception as e:
        print(f"[Portail] Erreur fetch_portail_pages: {e}")
        return []

    results.sort(key=lambda r: r["nom_complet"].lower())
    return results


def create_portail_page(token, nom_complet, inat_login="", inat_user_id="", email="", alias=""):
    """Crée une page dans la BD « Portail du mycologue » Notion (onboarding
    self-service). Retourne ``(page_id, None)`` si OK, sinon ``(None, message_fr)``.

    Ne fait PAS de dédup : l'appelant DOIT avoir vérifié l'absence d'une page avec
    ce login iNat (via `fetch_portail_pages`) pour ne pas polluer la BD. Noms de
    propriétés = ceux EXACTS de la BD (vérifiés) ; page minimale — les autres
    champs (Cercles, Statut…) sont enrichis plus tard par l'admin.
    """
    if not token or not PORTAIL_MYCOLOGUE_DB_ID:
        return None, "Configuration Notion manquante (PORTAIL_MYCOLOGUE_DB_ID)."
    nom = (nom_complet or "").strip()
    if not nom:
        return None, "Nom complet requis pour créer la page."
    props = {"Nom complet": {"title": [{"text": {"content": nom}}]}}
    if inat_login:
        props["Inaturalist (nom d'utilisateur)"] = {"rich_text": [{"text": {"content": inat_login}}]}
    if inat_user_id:
        props["iNaturalist ID"] = {"rich_text": [{"text": {"content": str(inat_user_id)}}]}
    if alias:
        props["Alias dans la BD Observations"] = {"rich_text": [{"text": {"content": alias}}]}
    if email:
        props["Email"] = {"email": email}
    try:
        resp = requests.post(
            "https://api.notion.com/v1/pages",
            headers={
                "Authorization": f"Bearer {token}",
                "Notion-Version": "2022-06-28",
                "Content-Type": "application/json",
            },
            json={"parent": {"database_id": PORTAIL_MYCOLOGUE_DB_ID}, "properties": props},
            timeout=30,
        )
        if resp.status_code in (200, 201):
            return resp.json().get("id"), None
        return None, f"Notion HTTP {resp.status_code} : {resp.text[:200]}"
    except Exception as e:
        return None, f"Erreur réseau Notion : {e}"


def find_portail_page_by_inat(token, inat_login):
    """
    Recherche une page Portail du mycologue par login iNat (insensible à la casse).
    Retourne le dict de la page ou None.
    Utilise le cache de fetch_portail_pages().
    """
    if not inat_login:
        return None
    target = inat_login.lower().strip()
    for p in fetch_portail_pages(token):
        if p["inat_login"].lower() == target:
            return p
    return None


# Suffixes taxonomiques fongiques au-dessus du genre — détection auto de
# l'État d'identification à l'import.
_HIGHER_RANK_SUFFIXES = (
    "aceae",      # famille (ex: Boletaceae)
    "ales",       # ordre (ex: Boletales)
    "mycetes",    # classe (ex: Agaricomycetes)
    "mycetidae",  # sous-classe (ex: Agaricomycetidae)
    "mycotina",   # sous-phylum (ex: Pucciniomycotina)
    "mycota",     # phylum (ex: Basidiomycota)
)


def auto_etat_identification(taxon_name: str) -> str:
    """
    Détecte automatiquement l'`État d'identification` à partir du nom scientifique.

    Règles :
      - Suffixe famille/ordre/classe/phylum (-aceae, -ales, -mycetes, etc.)
          → "Groupe identifié"
      - Genre seul (1 mot sans suffixe supérieur) ou "Genre sp." / "Genre spp."
          → "Genre identifié"
      - Genre + épithète spécifique (même avec cf. / aff.)
          → "Identifié"
      - Vide / inconnu
          → "Non identifié"

    Exemples :
      "Cronartium ribicola"   → "Identifié"
      "Russula cf. emetica"   → "Identifié"
      "Boletus sp."           → "Genre identifié"
      "Russula"               → "Genre identifié"
      "Boletaceae"            → "Groupe identifié"
      "Agaricomycetes"        → "Groupe identifié"
      ""                      → "Non identifié"
    """
    if not taxon_name or not taxon_name.strip():
        return "Non identifié"

    parts = [p for p in taxon_name.strip().split() if p]
    if not parts:
        return "Non identifié"

    first = parts[0]
    # 1. Rang supérieur au genre (suffixe standardisé)
    if any(first.lower().endswith(suf) for suf in _HIGHER_RANK_SUFFIXES):
        return "Groupe identifié"

    # 2. Genre seul
    if len(parts) == 1:
        return "Genre identifié"

    # 3. "Genus sp." / "Genus spp." → genre seul aussi
    second = parts[1].lower().rstrip(".")
    if second in ("sp", "spp"):
        return "Genre identifié"

    # 4. Sinon : Genus + epithète (cf./aff. tolérés, l'épithète est présente)
    return "Identifié"


def _set_selected_users(users):
    """Met à jour selected_users et synchronise le widget st.pills ('user_pills')."""
    cleaned = list(users)
    st.session_state.selected_users = cleaned
    if cleaned:
        st.session_state["user_pills"] = list(cleaned)
    else:
        st.session_state.pop("user_pills", None)


def _add_search_user():
    """Callback du bouton ➕ : valide et ajoute un utilisateur iNat au filtre."""
    typed_user = (st.session_state.get("new_search_user") or "").strip()
    if not typed_user:
        return
    valid_user, add_err = validate_inat_username(typed_user)
    if add_err:
        st.session_state.search_user_feedback = ("error", add_err)
        return
    st.session_state.new_search_user = ""
    if valid_user in st.session_state.selected_users:
        st.session_state.search_user_feedback = ("duplicate", valid_user)
        return
    _set_selected_users([*st.session_state.selected_users, valid_user])
    st.session_state.search_user_feedback = ("added", valid_user)


def _sync_search_user_pills():
    """Callback de st.pills : propage un retrait d'utilisateur vers selected_users."""
    current_selection = list(st.session_state.get("user_pills") or [])
    if current_selection != st.session_state.selected_users:
        _set_selected_users(current_selection)


def _reset_observation_search():
    """Callback du bouton Réinitialiser : remet les filtres et résultats à zéro."""
    st.session_state.search_results = []
    st.session_state.custom_dates = []
    _set_selected_users([])
    st.session_state.new_search_user = ""
    st.session_state.selection_states = {}


# --- 3. FONCTION DE LOGIN / PORTAIL ---
def login_page():
    """
    Affiche la page de connexion et de création de portail utilisateur.
    Gère l'authentification et l'initialisation de la session.
    """
    st.markdown("""
    <h1 style='text-align: center; color: #2E8B57;'>🍄 Portail Myco</h1>
    <p style='text-align: center;'>Identifiez-vous pour accéder à vos outils.</p>
    """, unsafe_allow_html=True)
    
    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        tab_login, tab_register = st.tabs(["🔑 Connexion", "✨ Créer mon portail"])
        
        # --- TAB CONNEXION (Step 0) ---
        with tab_login:
            with st.form("login_form"):
                email_input = st.text_input("Adresse Email").lower().strip()
                submit_login = st.form_submit_button("Accéder à mon espace")
                
                if submit_login:
                    user = get_user_by_email(email_input)
                    if user:
                        st.session_state.authenticated = True
                        st.session_state.user_info = user
                        st.session_state.username = user.get("notion_user_name", email_input)
                        st.session_state.inat_username = user.get("inat_username", "")
                        st.session_state.inat_user_id = user.get("inat_user_id", "") or ""

                        # Auto-fill filters right here on login!
                        if st.session_state.inat_username:
                            _set_selected_users([st.session_state.inat_username])
                        
                        st.success(f"Bienvenue, {st.session_state.username} !")
                        st.rerun()
                    else:
                        st.error("Email inconnu. Avez-vous créé votre portail ?")

        # --- TAB INSCRIPTION (Wizard) ---
        with tab_register:
            
            # Étape 1 : Vérification Email (Whitelist)
            if 'reg_step' not in st.session_state:
                st.session_state.reg_step = 1
            if 'reg_email' not in st.session_state:
                st.session_state.reg_email = ""

            if st.session_state.reg_step == 1:
                st.write("#### Étape 1 : Email")
                st.info("Entrez votre email pour commencer.")
                
                email_check = st.text_input("Votre Email", key="reg_email_input").lower().strip()
                
                if st.button("Continuer"):
                    if not email_check:
                        st.warning("Entrez un email.")
                    else:
                        st.session_state.reg_email = email_check
                        st.session_state.reg_step = 2
                        st.rerun()

            
            # Étape 2 : Création Profil
            elif st.session_state.reg_step == 2:
                st.write("#### Étape 2 : Création du Profil")
                st.success(f"✅ Email : {st.session_state.reg_email}")

                # Fetch Notion Mycologists List (Try, default to empty)
                myco_options = get_notion_mycologists()
                # Fetch Portail du mycologue pages (pour la relation Notion)
                portail_pages = fetch_portail_pages(NOTION_TOKEN) if has_secrets else []

                with st.form("create_profile_form"):
                    # Email est pré-rempli et verrouillé (puisque validé)
                    st.text_input("Votre Email", value=st.session_state.reg_email, disabled=True)

                    # Fallback Logic: Si la liste est vide (erreur ou pas de droits), on met un champ texte libre
                    if myco_options:
                        reg_notion_name = st.selectbox(
                            "Votre Nom (Mycologue) — dans la liste",
                            options=["— Choisir —"] + myco_options,
                        )
                        reg_new_name = st.text_input(
                            "…ou saisis ton nom s'il n'est PAS dans la liste (nouveau membre)",
                            placeholder="Prénom Nom",
                        )
                    else:
                        st.warning("⚠️ Impossible de charger la liste Notion (droits insuffisants ?). Entrez votre nom manuellement.")
                        reg_notion_name = st.text_input("Votre Nom (Mycologue)")
                        reg_new_name = ""

                    reg_inat = st.text_input(
                        "Votre Nom d'utilisateur iNaturalist",
                        help="Ton pseudo iNaturalist (le nom dans l'URL de ton "
                             "profil : inaturalist.org/people/TON-PSEUDO). "
                             "⚠️ Pas ton courriel — sinon les recherches iNat "
                             "échoueront.",
                    )

                    # Sélection de la page Portail du mycologue (OPTIONNELLE ici)
                    st.markdown("**Votre page Portail du mycologue** (optionnel)")
                    st.caption(
                        "Si ta page existe déjà, choisis-la. Sinon **laisse vide** — "
                        "tu pourras la créer en un clic juste après la connexion."
                    )
                    reg_portail_page_id = None
                    if portail_pages:
                        # On passe les dicts complets en options + format_func pour l'affichage —
                        # ainsi 2 pages avec un label identique restent des objets distincts
                        # et le retour de selectbox donne directement le bon page_id.
                        portail_options = [None] + portail_pages
                        portail_choice = st.selectbox(
                            "Sélectionne ta page",
                            options=portail_options,
                            format_func=lambda p: "— Sélectionne ta page —" if p is None else p["label"],
                            key="reg_portail_select",
                        )
                        if portail_choice is not None:
                            reg_portail_page_id = portail_choice["page_id"]
                    else:
                        st.warning(
                            "⚠️ Impossible de charger les pages du Portail Notion. "
                            "Tu pourras configurer cette liaison plus tard depuis ton profil."
                        )

                    if st.form_submit_button("Finaliser mon portail"):
                        # Nom : la saisie libre (nouveau membre) prime sur le choix
                        # dans la liste (« — Choisir — » = pas de sélection).
                        effective_name = (reg_new_name or "").strip()
                        if not effective_name and reg_notion_name and reg_notion_name != "— Choisir —":
                            effective_name = reg_notion_name.strip()

                        # Réconciliation d'identité : si une page Portail est réclamée,
                        # son pseudo + ID FONT AUTORITÉ ; sinon on valide la saisie.
                        page_login, page_uid = "", ""
                        if reg_portail_page_id and portail_choice:
                            page_login = (portail_choice.get("inat_login") or "").strip()
                            page_uid = (portail_choice.get("inat_user_id") or "").strip()
                        inat_uid_val = ""
                        if page_login:
                            inat_login, inat_err = page_login, None
                        elif page_uid:
                            inat_login, inat_err = "", None
                        else:
                            inat_login, inat_uid_val, inat_err = resolve_inat_identity(reg_inat)

                        if not effective_name:
                            st.warning("Entre ton nom (choisis dans la liste OU saisis-le).")
                        elif inat_err:
                            st.error(inat_err)
                        elif not inat_login and not page_uid:
                            st.warning("Entre ton pseudo iNaturalist.")
                        else:
                            # Page Portail OPTIONNELLE : si non choisie, l'utilisateur
                            # la créera/liera au gate juste après la connexion.
                            success = create_user_profile(
                                st.session_state.reg_email,
                                effective_name,
                                inat_login,
                                notion_portail_page_id=reg_portail_page_id,
                                inat_user_id=(page_uid or inat_uid_val),
                            )
                            if success:
                                st.balloons()
                                st.success("Portail créé ! Vous pouvez maintenant vous connecter.")
                                st.session_state.reg_step = 1 # Reset
                            else:
                                st.error("Erreur technique.")

                if st.button("Retour"):
                    st.session_state.reg_step = 1
                    st.rerun()

# --- 4. LE GARDIEN (GATEKEEPER) ---
if not st.session_state.authenticated:
    login_page()
    st.stop() # ⛔ ARRÊT IMMÉDIAT du script ici si pas connecté


def portail_setup_gate():
    """
    Bloque l'accès à l'app tant que l'utilisateur n'a pas configuré
    sa page Portail du mycologue (Notion). Migration progressive : tous les
    utilisateurs existants doivent passer par cet écran à leur prochaine connexion.
    """
    user_info = st.session_state.get("user_info", {}) or {}
    if user_info.get("notion_portail_page_id") and (user_info.get("fongarium_prefix") or "").strip():
        return  # page liée + préfixe défini → accès normal

    st.markdown("""
    <h2 style='text-align: center; color: #2E8B57;'>🔗 Complète ton profil</h2>
    <p style='text-align: center;'>
        Deux infos pour que tes imports soient bien rattachés :
        ta <strong>page Portail du mycologue</strong> (elle remplit la colonne
        <code>Mycologue (relation)</code> et récupère automatiquement ton pseudo
        + ton ID iNaturalist) et ton <strong>préfixe Fongarium</strong>.
    </p>
    <p style='text-align: center;'>Configuration unique.</p>
    """, unsafe_allow_html=True)

    portail_pages = fetch_portail_pages(NOTION_TOKEN) if has_secrets else []
    if not portail_pages:
        st.error(
            "⚠️ Impossible de charger les pages du Portail Notion. "
            "Vérifie ta connexion ou contacte l'admin."
        )
        st.stop()

    # Pré-sélection automatique : par page déjà liée (cas migration préfixe seul),
    # sinon par login iNat.
    default_idx = 0
    existing_page_id = user_info.get("notion_portail_page_id")
    inat_login = (user_info.get("inat_username") or "").lower().strip()
    if existing_page_id:
        for i, p in enumerate(portail_pages):
            if p["page_id"] == existing_page_id:
                default_idx = i + 1  # +1 car le placeholder est à l'index 0
                break
    if default_idx == 0 and inat_login:
        for i, p in enumerate(portail_pages):
            if p["inat_login"].lower() == inat_login:
                default_idx = i + 1
                break

    # Préfixe Fongarium : préfixes déjà pris (unicité) + suggestion d'après le nom.
    taken_prefixes = get_taken_fongarium_prefixes(exclude_user_id=user_info.get("id"))
    suggested_prefix = suggest_fongarium_prefix(
        user_info.get("notion_user_name") or "", taken_prefixes
    )

    # ── Réclamer une page existante OU en créer une (self-service). Le radio est
    #    HORS des formulaires (réactif) ; le mode « créer » rend son propre form
    #    puis st.stop() pour ne pas afficher le form de sélection en dessous. ──
    _mc1, _mc2, _mc3 = st.columns([1, 2, 1])
    with _mc2:
        gate_mode = st.radio(
            "As-tu déjà une page « Portail du mycologue » ?",
            options=["select", "create"],  # valeurs stables, découplées du libellé
            format_func=lambda v: (
                "📄 Oui — la sélectionner" if v == "select"
                else "➕ Non / je ne trouve pas mon nom — créer ma page"
            ),
            key="gate_mode",
        )

    if gate_mode == "create":
        _cc1, _cc2, _cc3 = st.columns([1, 2, 1])
        with _cc2:
            st.caption("On crée ta page en 3 champs, puis on la lie automatiquement à ton profil.")
            with st.form("portail_create_form"):
                create_pseudo = st.text_input(
                    "Ton pseudo iNaturalist",
                    value=(user_info.get("inat_username") or ""),
                    help="Le nom dans l'URL de ton profil iNat "
                         "(inaturalist.org/people/…). On récupère ton ID automatiquement.",
                )
                create_nom = st.text_input(
                    "Ton nom complet",
                    value=(user_info.get("notion_user_name") or ""),
                    placeholder="Prénom Nom",
                )
                create_prefix = st.text_input(
                    "Ton préfixe Fongarium",
                    value=suggested_prefix,
                    max_chars=8,
                    placeholder="ex: MRD",
                    help="Initiales de ton nom, UNIQUE entre membres.",
                )
                if suggested_prefix:
                    st.caption(f"💡 Suggestion : **{suggested_prefix}** (modifiable)")
                create_submit = st.form_submit_button("Créer ma page et continuer", type="primary")
                if create_submit:
                    nom_clean = (create_nom or "").strip()
                    prefix_clean = (create_prefix or "").strip().upper()
                    login, uid, id_err = resolve_inat_identity(create_pseudo)
                    dup = next(
                        (p for p in portail_pages
                         if login and (p.get("inat_login") or "").lower() == login.lower()),
                        None,
                    )
                    if not nom_clean:
                        st.warning("Entre ton nom complet.")
                    elif id_err:
                        st.error(id_err)
                    elif not prefix_clean:
                        st.warning("Entre ton préfixe Fongarium (ex: MRD).")
                    elif prefix_clean in taken_prefixes:
                        _alt = suggest_fongarium_prefix(nom_clean, taken_prefixes | {prefix_clean})
                        st.error(
                            f"⚠️ Le préfixe « {prefix_clean} » est déjà pris. "
                            + (f"Essaie **{_alt}**." if _alt else "Choisis-en un autre.")
                        )
                    elif dup:
                        st.warning(
                            f"Une page existe déjà pour « {login} » ({dup['nom_complet']}). "
                            "Repasse en « 📄 Oui — la sélectionner » pour la réclamer."
                        )
                    else:
                        uid_profile = user_info.get("id")
                        if not uid_profile:
                            st.error("Profil utilisateur incomplet.")
                            st.stop()
                        page_id, cerr = create_portail_page(
                            NOTION_TOKEN, nom_clean, inat_login=login,
                            inat_user_id=uid, email=user_info.get("auth_username", ""),
                            alias=nom_clean,
                        )
                        if cerr:
                            st.error(f"Création de la page échouée : {cerr}")
                        else:
                            updates = {
                                "notion_portail_page_id": page_id,
                                "fongarium_prefix": prefix_clean,
                                "inat_username": login,
                                "inat_user_id": uid,
                                "notion_user_name": nom_clean,
                            }
                            res = update_user_profile(uid_profile, updates)
                            if res is True:
                                st.session_state.user_info.update(updates)
                                st.session_state.username = nom_clean
                                st.session_state.inat_username = login
                                st.session_state.inat_user_id = uid
                                _set_selected_users([login])
                                st.success(f"✅ Page créée : {nom_clean} · {prefix_clean}")
                                st.rerun()
                            else:
                                st.error(f"Erreur lors de l'enregistrement : {res}")
        st.stop()

    col1, col2, col3 = st.columns([1, 2, 1])
    with col2:
        with st.form("portail_setup_form"):
            # On passe les dicts complets en options + format_func — évite la collision
            # si 2 pages partagent le même label (ex: deux mycologues prénommés "Véronique").
            options = [None] + portail_pages
            choice = st.selectbox(
                "Ta page Portail du mycologue",
                options=options,
                index=default_idx,
                format_func=lambda p: "— Sélectionne ta page —" if p is None else p["label"],
                key="setup_portail_select",
            )
            prefix_input = st.text_input(
                "Ton préfixe Fongarium",
                value=(user_info.get("fongarium_prefix") or suggested_prefix),
                max_chars=8,
                placeholder="ex: MRD",
                help=(
                    "Les INITIALES de ton nom, en majuscules — ex. « Mathias "
                    "Rocheleau-Duplain » → MRD. Il préfixe tes numéros de fongarium "
                    "(MRD0001…) et doit être UNIQUE (pas déjà pris par un autre membre)."
                ),
            )
            if suggested_prefix:
                st.caption(f"💡 Suggestion d'après ton nom : **{suggested_prefix}** (modifiable)")
            confirm = st.form_submit_button("Enregistrer et continuer", type="primary")
            if confirm:
                prefix_clean = (prefix_input or "").strip().upper()
                if choice is None:
                    st.warning("Sélectionne ta page Portail dans la liste avant de continuer.")
                elif not prefix_clean:
                    st.warning("Entre ton préfixe Fongarium (ex: MRD) pour continuer.")
                elif prefix_clean in taken_prefixes:
                    _alt = suggest_fongarium_prefix(
                        user_info.get("notion_user_name") or "", taken_prefixes | {prefix_clean}
                    )
                    st.error(
                        f"⚠️ Le préfixe « {prefix_clean} » est déjà utilisé par un autre "
                        "membre. " + (f"Essaie plutôt **{_alt}**." if _alt else "Choisis-en un autre.")
                    )
                else:
                    selected = choice
                    user_id = user_info.get("id")
                    if not user_id:
                        st.error("Profil utilisateur incomplet — impossible de mettre à jour.")
                        st.stop()
                    # Réconciliation d'identité : réclamer sa page backfille le
                    # pseudo iNat + l'ID numérique DEPUIS la BD curée (corrige les
                    # profils cassés type « courriel »). On n'écrase que si la page
                    # fournit la valeur.
                    gate_updates = {
                        "notion_portail_page_id": selected["page_id"],
                        "fongarium_prefix": prefix_clean,
                    }
                    page_login = (selected.get("inat_login") or "").strip()
                    page_uid = (selected.get("inat_user_id") or "").strip()
                    if page_login:
                        gate_updates["inat_username"] = page_login
                    if page_uid:
                        gate_updates["inat_user_id"] = page_uid
                    res = update_user_profile(user_id, gate_updates)
                    if res is True:
                        # Refresh user_info en mémoire pour éviter une re-boucle
                        st.session_state.user_info.update(gate_updates)
                        if page_login:
                            st.session_state.inat_username = page_login
                            _set_selected_users([page_login])
                        if page_uid:
                            st.session_state.inat_user_id = page_uid
                        st.success(f"✅ Profil complété : {selected['nom_complet']} · {prefix_clean}")
                        st.rerun()
                    else:
                        st.error(f"Erreur lors de l'enregistrement : {res}")

        st.caption(
            "Configuration unique, obligatoire — les infos de ta page Portail "
            "(pseudo + ID iNaturalist) pré-remplissent ton profil. À terme la "
            "colonne `Mycologue (select)` sera remplacée par la relation."
        )

    st.stop()  # Bloque tout ce qui suit tant que pas configuré


portail_setup_gate()

# =========================================================
# 🏰 BIENVENUE DANS LA CITADELLE (Ton App commence ici)
# =========================================================


# --- CALLBACKS ---
def sync_editor_changes():
    """
    Synchronise les modifications du data_editor vers le DataFrame principal.
    Gère la correspondance des indices dans les vues filtrées.
    """
    try:
        current_key = f"main_editor_{st.session_state.get('editor_key_version', 0)}"
        if current_key not in st.session_state:
            return

        edited_rows = st.session_state[current_key].get("edited_rows", {})
        added_rows = st.session_state[current_key].get("added_rows", [])
        deleted_rows = st.session_state[current_key].get("deleted_rows", [])
        
        view_indices = st.session_state.get("current_view_indices", [])
        
        if not edited_rows:
            return

        for row_idx_str, changes in edited_rows.items():
            row_pos = int(row_idx_str)
            if 0 <= row_pos < len(view_indices):
                real_index = view_indices[row_pos]
                # Update Master DF
                for col, value in changes.items():
                    st.session_state.main_import_df.at[real_index, col] = value
                    
    except Exception as e:
        print(f"Sync Error: {e}")

# --- HELPER FUNCTIONS ---
@st.dialog("🍄 Détails de l'observation")
def show_details(obs_data):
    """
    Affiche une fenêtre modale avec les détails complets d'une observation.
    
    Args:
        obs_data (dict): Les données de l'observation à afficher.
    """
    # Large Image
    if obs_data.get('Image'):
        st.image(obs_data['Image'].replace("small", "large"), use_container_width=True)
    
    # Metadata Links
    c1, c2 = st.columns(2)
    with c1:
        st.markdown(f"**Taxon:** {obs_data['Taxon']}")
        st.markdown(f"**Date:** {obs_data['Date']}")
    with c2:
        st.link_button("Voir sur iNaturalist", obs_data['URL iNat'])
        if obs_data.get('Photo URL'):
             st.link_button("Voir Photo HD", obs_data['Photo URL'])


    if obs_data.get('Description'):
        st.caption("Description:")
        st.write(obs_data['Description'])

@st.cache_data(ttl=300, show_spinner=False)
def count_user_notion_obs(token, db_id, target_user):
    """
    Compte les observations Notion filtrées par utilisateur.
    
    Args:
        token (str): Token d'intégration Notion.
        db_id (str): ID de la base de données.
        target_user (str): Nom du mycologue cible.
        
    Returns:
        int: Nombre total d'observations trouvées.
    """
    if not token or not db_id or not target_user: return 0
    
    url = f"https://api.notion.com/v1/databases/{db_id}/query?filter_properties=title"
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json"
    }
    
    # Payload: Filter by Mycologue
    # Optimisation: On ne récupère que l'ID pour aller plus vite (filter_properties)
    # Note: filter_properties réduit la payload reponse, mais on doit quand même paginer.
    payload = {
        "filter": {
            "property": "Mycologue",
            "select": {
                "equals": target_user
            }
        },
        "page_size": 100
    }
    
    total_count = 0
    has_more = True
    next_cursor = None
    
    try:
        with requests.Session() as session:
            session.headers.update(headers)
            while has_more:
                if next_cursor:
                    payload["start_cursor"] = next_cursor
                
                resp = session.post(url, json=payload, timeout=60)
                if resp.status_code != 200:
                    print(f"Error Counting: {resp.status_code} {resp.text}")
                    break

                data = resp.json()
                results = data.get("results", [])
                total_count += len(results)

                has_more = data.get("has_more", False)
                next_cursor = data.get("next_cursor")
            
    except requests.RequestException as e:
        print(f"Network/HTTP error counting Notion observations: {e}")
        return 0
    except Exception as e:
        print(f"Count Error: {e}")
        return 0
        
    return total_count

@st.cache_data(ttl=600, show_spinner=False)
def get_last_fongarium_number_v2(token, db_id, target_user, prefix, floor=0):
    """
    Récupère le dernier numéro de fongarium attribué pour un utilisateur.

    Args:
        token (str): Token d'intégration Notion.
        db_id (str): ID de la base de données.
        target_user (str): Nom du mycologue.
        prefix (str): Préfixe du code fongarium (ex: 'MRD').
        floor (int): Plancher = dernier n° déjà utilisé HORS app (0 si aucun). Le
            prochain n° ne descend jamais sous ce plancher — continuité pour un
            membre qui rejoint en cours de route avec une séquence externe.

    Returns:
        tuple: (dernier_code_trouvé, code_suivant_suggéré)
    """
    if not token or not db_id or not target_user or not prefix: return None, None

    url = f"https://api.notion.com/v1/databases/{db_id}/query"
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json"
    }

    prefix_clause = {
        "property": "No° fongarium", # Nom colonne Notion
        "rich_text": {
            "starts_with": prefix
        }
    }

    def _query(filter_clause):
        payload = {
            "filter": filter_clause,
            "sorts": [
                {
                    "property": "No° fongarium",
                    "direction": "descending" # On veut le plus grand
                }
            ],
            "page_size": 30 # On en prend 30 pour être sûr de sauter les XXXX
        }
        # Sort queries in Notion can be slow on large databases, increasing timeout to 60s
        return requests.post(url, headers=headers, json=payload, timeout=60)

    # Regex strict : Prefix + Digits only (e.g. MRD0015)
    # Case insensitive match for prefix, but digits at end
    regex_pattern = re.compile(fr"^{re.escape(prefix)}\d+$", re.IGNORECASE)

    try:
        resp = _query({
            "and": [
                {
                    "property": "Mycologue",
                    "select": {
                        "equals": target_user
                    }
                },
                prefix_clause,
            ]
        })
        if resp.status_code == 400:
            try:
                err_body = resp.json()
            except ValueError:
                err_body = None
            if is_unknown_select_option_error(resp.status_code, err_body, "Mycologue"):
                # Nouveau membre : son nom n'est pas encore une option du select
                # « Mycologue » (le 1er import la crée). Notion REFUSE alors le filtre
                # au lieu de rendre 0 ligne — ce n'est pas une panne, c'est « aucun n° ».
                # Garde-fou anti-doublon : on relit par préfixe SEUL, au cas où des
                # spécimens porteraient déjà ce préfixe sous un autre nom de mycologue.
                print(f"[fongarium] {target_user!r} absent des options Mycologue -> relecture par prefixe seul ({prefix!r})")
                resp = _query(prefix_clause)
        if resp.status_code != 200:
            print(f"Sort Error: {resp.text}")
            raise RuntimeError(f"Notion fetch failed: {resp.status_code} {resp.text}")
            
        data = resp.json()
        results = data.get("results", [])

        # Scan TOUS les résultats pour le vrai max NUMÉRIQUE (le tri Notion est
        # alphabétique → peut mal ordonner si le padding varie). Puis on applique
        # le plancher via compute_next_fongarium (jamais en arrière).
        notion_last_num = 0
        pad = 4
        for r in results:
            props = r["properties"]
            fong_val = constants_extract_text(props.get("No° fongarium", {})) \
                or constants_extract_text(props.get("No fongarium", {}))
            if fong_val and regex_pattern.match(fong_val.strip()):
                num_part_str = fong_val.strip()[len(prefix):]
                try:
                    n = int(num_part_str)
                except ValueError:
                    continue
                if n > notion_last_num:
                    notion_last_num = n
                    pad = len(num_part_str)

        return compute_next_fongarium(prefix, notion_last_num, floor, pad)

    except Exception as e:
        print(f"Fongarium Fetch Error: {e}")
        raise

@st.cache_data(ttl=300, show_spinner="Chargement Notion...")
def fetch_notion_data(token, db_id, notion_filter_and, max_fetch=50):
    """
    Récupère les données de la base Notion avec filtres et limite.
    
    Args:
        token (str): Token Notion.
        db_id (str): ID de la base.
        notion_filter_and (list): Clauses de filtrage Notion.
        max_fetch (int): Limite maximale de résultats.
        
    Returns:
        list: Liste des résultats de la requête Notion.
    """
    if not token or not db_id: return []
    
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json"
    }
    
    api_url_query = f"https://api.notion.com/v1/databases/{db_id}/query"
    
    # Use a session for connection pooling
    with requests.Session() as session:
        session.headers.update(headers)
        
        all_results = []
        has_more = True
        next_cursor = None

        # NOTE: Notion pagination is sequential (cursor-based).
        # We fetch pages one by one to respect the API design.
        while has_more and len(all_results) < max_fetch:
            page_size = min(100, max_fetch - len(all_results))
            query_payload = {
                "page_size": page_size,
                "sorts": [{"timestamp": "created_time", "direction": "descending"}]
            }
            
            if notion_filter_and:
                query_payload["filter"] = {"and": notion_filter_and}
                
            if next_cursor:
                query_payload["start_cursor"] = next_cursor
            
            try:
                resp_query = session.post(api_url_query, json=query_payload, timeout=60)
                resp_query.raise_for_status()
                
                data = resp_query.json()
                batch = data.get("results", [])
                all_results.extend(batch)
                
                has_more = data.get("has_more", False)
                next_cursor = data.get("next_cursor")
                
                if len(all_results) >= max_fetch:
                    break
            except Exception as e:
                print(f"Fetch Error: {e}")
                break
                
    return all_results[:max_fetch]

def constants_extract_text(prop_obj):
    """
    Extrait le texte brut d'une propriété Notion (Rich Text ou Titre).
    
    Args:
        prop_obj (dict): Objet propriété provenant de l'API Notion.
        
    Returns:
        str: Texte extrait ou chaîne vide.
    """
    # Helper to extract text from Rich Text property safely
    if not prop_obj: return ""
    rtype = prop_obj.get("type")
    if rtype == "rich_text":
        content = prop_obj.get("rich_text", [])
        if content:
            return content[0].get("text", {}).get("content", "")
    elif rtype == "title":
         content = prop_obj.get("title", [])
         if content:
            return content[0].get("text", {}).get("content", "")
    return ""


# --- STATE MANAGEMENT ---
if 'search_results' not in st.session_state:
    st.session_state.search_results = []
if 'show_selection' not in st.session_state:
    st.session_state.show_selection = False
if 'select_all' not in st.session_state:
    st.session_state.select_all = True # Default state
if 'custom_dates' not in st.session_state:
    st.session_state.custom_dates = []
if 'selection_states' not in st.session_state:
    st.session_state.selection_states = {} # Map ID -> bool
if 'selected_users' not in st.session_state:
    # Auto-fill from user_info if verified
    default_u = st.session_state.get("inat_username", "")
    _set_selected_users([default_u] if default_u else [])
    st.session_state.last_selected_index = None
if 'editor_key_version' not in st.session_state:
    st.session_state.editor_key_version = 0

# --- SECRETS MANAGEMENT ---
# (Moved to top of script)

# --- SUPABASE CLIENT ---
# Géré via database.py maintenant
supabase_client = None # Placeholder si le reste du code l'utilise encore, mais on devrait utiliser database.supabase
from database import supabase as supabase_client # Alias pour compatibilité rétroactive locale

# --- NOTION CLIENT ---
if NOTION_TOKEN:
    notion = Client(auth=NOTION_TOKEN, notion_version="2022-06-28")

# --- NAVIGATION SIDEBAR ---
with st.sidebar:
    st.header(f"👤 {st.session_state.username}")
    
    # Profile Photo (if available in schema)
    user_info = st.session_state.get('user_info', {})
    photo_url = user_info.get('photo_url')
    if photo_url: # Only if user added the column manually
        st.image(photo_url, width=100)
    
    nav_mode = st.radio("Navigation", ["📊 Tableau de Bord", "👤 Mon Profil", "ℹ️ Aide & Codes"], label_visibility="collapsed")
    
    st.divider()
    if st.button("Se déconnecter"):
        st.session_state.authenticated = False
        st.rerun()

    st.caption("v1.2 (Regex Match)")

# --- MAIN CONTENT SWITCHER ---

if nav_mode == "👤 Mon Profil":
    st.title("👤 Mon Profil")
    st.info("Gérez vos informations personnelles et vos liens.")
    
    # Fetch latest data from verified DB record
    u_data = st.session_state.user_info

    # ── Statut de routage : l'utilisateur VOIT que son compte est bien lié ──
    # 100 % depuis la session (instantané, 0 requête) ; les deep-links permettent
    # de vérifier d'un clic. Répond à « comment je sais que mon compte est routé ? ».
    _pid = (u_data.get("notion_portail_page_id") or "").strip()
    _inat = (u_data.get("inat_username") or "").strip()
    _iuid = (u_data.get("inat_user_id") or "").strip()
    _prefix = (u_data.get("fongarium_prefix") or "").strip()
    _floor = int(u_data.get("fongarium_start") or 0)
    with st.container(border=True):
        st.markdown("#### 🔗 Statut de ton compte")
        if _pid:
            st.markdown(
                "✅ **Page Portail du mycologue** : liée — "
                f"[Ouvrir sur Notion](https://notion.so/{_pid.replace('-', '')})"
            )
        else:
            st.markdown(
                "⚠️ **Page Portail du mycologue** : NON liée. Déconnecte-toi puis "
                "reconnecte-toi pour passer par l'étape de liaison / création."
            )
        if _inat and not looks_like_invalid_inat_username(_inat):
            _id_txt = (
                f" · ID numérique **{_iuid}**" if _iuid.isdigit()
                else " · ⚠️ ID numérique non capté (repli sur le pseudo)"
            )
            st.markdown(
                f"✅ **Compte iNaturalist** : @{_inat}{_id_txt} — "
                f"[Voir le profil](https://www.inaturalist.org/people/{_inat})"
            )
        else:
            st.markdown("⚠️ **Compte iNaturalist** : pseudo manquant ou invalide — corrige-le ci-dessous.")
        st.markdown(
            f"✅ **Préfixe Fongarium** : `{_prefix}`" if _prefix
            else "⚠️ **Préfixe Fongarium** : non défini — renseigne-le ci-dessous."
        )
        if _floor > 0:
            st.markdown(
                f"📍 **Continuité fongarium** : ton dernier n° hors app = **{_floor}**. "
                "Tes prochains numéros repartiront **au-dessus de ça** (ou du plus grand "
                "déjà enregistré dans l'app s'il est plus haut) — jamais en arrière."
            )
        if _pid and _inat and not looks_like_invalid_inat_username(_inat):
            st.caption(
                "→ Tout est en place : tes observations importées se rattachent à ta "
                "page via `Mycologue (relation)`, et tes recherches iNat passent par "
                "ton ID numérique (jamais de 422)."
            )

    with st.form("profile_update_form"):
        col_p1, col_p2 = st.columns(2)
        with col_p1:
            new_notion = st.text_input("Nom Notion", value=u_data.get("notion_user_name", ""), help="Utilisé pour pré-remplir les filtres Notion.")
            new_inat = st.text_input(
                "Utilisateur iNaturalist",
                value=u_data.get("inat_username", ""),
                help="Ton pseudo iNaturalist (nom dans l'URL de ton profil : "
                     "inaturalist.org/people/TON-PSEUDO). ⚠️ Pas ton courriel.",
            )
        
        with col_p2:
            # New Fields (Optional, might error if cols missing)
            new_prefix = st.text_input("Préfixe Fongarium", value=u_data.get("fongarium_prefix", ""), placeholder="ex: MRD", help="Initiales de ton nom (ex: « Mathias Rocheleau-Duplain » → MRD). Doit être UNIQUE entre membres.")
            new_fong_start = st.number_input(
                "Dernier n° de fongarium déjà utilisé (HORS app)",
                min_value=0, step=1,
                value=int(u_data.get("fongarium_start") or 0),
                help="Si tu arrives avec une numérotation existante (iNat, tes fichiers), "
                     "indique ton DERNIER n° utilisé (ex: 42) : la numérotation de l'app "
                     "continuera à partir de là (jamais en arrière). Laisse 0 sinon.",
            )
            new_photo = st.text_input("URL Photo de Profil", value=u_data.get("photo_url", ""), placeholder="https://...")
            new_bio = st.text_area("Bio / Description", value=u_data.get("bio", ""), placeholder="Mycologue passionné...")
            new_fb = st.text_input("Lien Facebook", value=u_data.get("social_fb", ""), placeholder="https://facebook.com/...")
            new_insta = st.text_input("Lien Instagram", value=u_data.get("social_insta", ""), placeholder="https://instagram.com/...")

        save_profile = st.form_submit_button("Enregistrer les modifications")
        
        if save_profile:
            # On ne valide le pseudo iNat que s'il a CHANGÉ : sinon l'édition des
            # autres champs (bio, photo, réseaux) serait bloquée quand l'API iNat
            # est lente/indisponible, et on ferait un appel réseau inutile. Un
            # pseudo invalide déjà stocké reste signalé par le bandeau du dashboard.
            # On stocke la casse officielle renvoyée par iNat.
            old_inat = (u_data.get("inat_username", "") or "").strip()
            pseudo_changed = (new_inat or "").strip() != old_inat
            inat_uid_val = ""
            if not pseudo_changed:
                inat_login, inat_err = old_inat, None
            else:
                inat_login, inat_uid_val, inat_err = resolve_inat_identity(new_inat)
            new_prefix_clean = (new_prefix or "").strip().upper()
            other_prefixes = (
                get_taken_fongarium_prefixes(exclude_user_id=u_data.get("id"))
                if new_prefix_clean else set()
            )
            if inat_err:
                st.error(inat_err)
            elif new_prefix_clean and new_prefix_clean in other_prefixes:
                _alt = suggest_fongarium_prefix(
                    new_notion or u_data.get("notion_user_name") or "",
                    other_prefixes | {new_prefix_clean},
                )
                st.error(
                    f"⚠️ Le préfixe « {new_prefix_clean} » est déjà utilisé par un "
                    "autre membre. " + (f"Essaie **{_alt}**." if _alt else "Choisis-en un autre.")
                )
            else:
                # Prepare updates
                updates = {
                    "notion_user_name": new_notion,
                    "inat_username": inat_login
                }
                # Pseudo changé manuellement → on ré-résout l'ID numérique du
                # NOUVEAU login (l'ancien pointait vers un autre compte). Vide si
                # non résolu → la recherche retombe sur le login validé.
                if pseudo_changed:
                    updates["inat_user_id"] = inat_uid_val or None
                # Try to add optional fields to update dict
                if new_prefix_clean:
                    updates["fongarium_prefix"] = new_prefix_clean
                # Plancher fongarium (dernier n° hors app) : 0 → NULL (pas de plancher).
                updates["fongarium_start"] = int(new_fong_start) if new_fong_start else None
                if new_photo: updates["photo_url"] = new_photo
                if new_bio:   updates["bio"] = new_bio
                if new_fb:    updates["social_fb"] = new_fb
                if new_insta: updates["social_insta"] = new_insta

                res = update_user_profile(u_data["id"], updates)
                if res is True:
                    st.success("Profil mis à jour ! Re-connectez vous pour voir tous les changements.")
                    # Update local session mostly for display
                    st.session_state.user_info.update(updates)
                    st.session_state.username = new_notion
                    st.session_state.inat_username = inat_login
                    if pseudo_changed:
                        st.session_state.inat_user_id = inat_uid_val or ""
                    # Recale le filtre « Personne » SANS écraser les collègues
                    # déjà sélectionnés : on remplace l'ancien pseudo par le
                    # nouveau (ou on l'ajoute), puis on dédoublonne (ordre gardé).
                    sel = list(st.session_state.get("selected_users", []) or [])
                    if old_inat and old_inat in sel:
                        sel = [inat_login if u == old_inat else u for u in sel]
                    elif inat_login and inat_login not in sel:
                        sel.append(inat_login)
                    deduped = []
                    for u in sel:
                        if u and u not in deduped:
                            deduped.append(u)
                    _set_selected_users(deduped)
                    st.rerun()
                else:
                    st.error(f"Erreur : {res}")
                    if "column" in str(res).lower() and "does not exist" in str(res).lower():
                        st.warning("⚠️ Il semble que votre base Supabase n'ait pas les colonnes pour la photo ou la bio.")
                        st.code("""ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS photo_url text;
ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS bio text;
ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS social_fb text;
ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS social_insta text;
ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS fongarium_prefix text;
""", language="sql")

elif nav_mode == "ℹ️ Aide & Codes":
    st.title("ℹ️ Aide & Codes")
    st.caption("Le parcours d'une observation, et les codes qui automatisent l'import vers Notion.")

    # ── 1. Workflow de bout en bout ──────────────────────────────────────
    st.subheader("🔄 Le parcours d'une observation")
    st.markdown(
        "1. **Terrain** — tu observes, photographies, notes. Dans le champ "
        "**Notes / Description** de l'observation iNaturalist, tu ajoutes tes "
        "**codes** (voir plus bas).\n"
        "2. **iNaturalist** — l'observation est publiée sur ton compte.\n"
        "3. **Import ici** — onglet *Recherche & Filtres* : tu retrouves tes "
        "observations (filtre par ton **pseudo iNat**, dates, groupe…) et tu les importes.\n"
        "4. **Enrichissement automatique** — à l'import, l'app lit tes codes et "
        "remplit les relations Notion : **Espèce, Station, Projet, Habitat, "
        "Substrat, Végétation, Fongarium**.\n"
        "5. **Notion** — l'observation arrive standardisée, reliée aux bonnes "
        "fiches. Zéro ressaisie."
    )
    st.info(
        "💡 Plus tes codes sont justes, moins il y a de « trous » à corriger "
        "après coup. Un **aperçu de contrôle** signale les codes non reconnus "
        "**avant** l'import (onglet Recherche)."
    )

    st.divider()

    # ── 2. Convention de codes ───────────────────────────────────────────
    st.subheader("🔤 La convention de codes")
    st.markdown(
        "Écris ces codes dans le champ **Notes / Description** de ton "
        "observation iNaturalist (séparés par des espaces) :"
    )
    st.dataframe(
        pd.DataFrame([
            {"Code": "*FSL01", "Effet": "Station d'inventaire (+ Projet déduit du préfixe, ex. FSL)"},
            {"Code": "#coll  ou  *coll", "Effet": "Coche « Fongarium » (spécimen récolté)"},
            {"Code": "!CODE", "Effet": "Habitat général (ex. !MIX)"},
            {"Code": "$CODE", "Effet": "Substrat (ex. $BOM)"},
            {"Code": "#CODE", "Effet": "Végétation / plante associée (ex. #BOJ)"},
            {"Code": "##CODE", "Effet": "Hôte-substrat : la plante sur/dans laquelle pousse le champignon"},
            {"Code": "Nom en clair", "Effet": "Végétation reconnue par son nom (fr / latin / anglais) — ex. Bouleau jaune"},
        ]),
        use_container_width=True, hide_index=True,
    )
    st.warning(
        "⚠️ **N'utilise jamais `@`** pour tes codes : iNaturalist le prend pour "
        "une mention d'utilisateur (ça peut lier ton observation au mauvais "
        "compte). C'est pourquoi les stations utilisent `*` et non `@`."
    )
    st.caption(
        "Exemple complet dans une note iNat : `*FSL01 #coll $BOM !MIX ##BOJ` → "
        "station FSL01 + projet FSL, coché Fongarium, substrat BOM (bois mort), "
        "habitat MIX (forêt mixte), hôte bouleau jaune."
    )

    st.divider()

    # ── 3. Référentiel VIVANT des codes (depuis Notion) ──────────────────
    st.subheader("📖 Référentiel des codes disponibles")
    st.caption("La liste réelle des codes reconnus, tirée directement de tes bases Notion.")

    if not NOTION_TOKEN:
        st.error("Token Notion non configuré — référentiel indisponible.")
    else:
        _c1, _c2 = st.columns([3, 1])
        with _c2:
            if st.button("🔄 Rafraîchir la liste"):
                cached_build_lookup_maps.clear()
                st.session_state.enricher_maps = cached_build_lookup_maps(NOTION_TOKEN)
                st.rerun()
        if not st.session_state.get("enricher_maps"):
            with st.spinner("Chargement des codes depuis Notion… (1-2 min la 1ʳᵉ fois, instantané ensuite)"):
                st.session_state.enricher_maps = cached_build_lookup_maps(NOTION_TOKEN)
        _maps = st.session_state.enricher_maps or {}

        _query = st.text_input(
            "🔎 Filtrer (code ou nom)", placeholder="ex. FSL, bouleau, conifère…"
        ).strip().lower()

        def _ref_rows(code_map, name_map):
            rows = []
            for _code in sorted(code_map or {}):
                _name = (name_map or {}).get(_code, "")
                if not _query or _query in _code.lower() or _query in str(_name).lower():
                    rows.append({"Code": _code, "Nom": _name})
            return rows

        _sections = [
            ("Stations d'inventaire", "*", _ref_rows(_maps.get("station_map"), _maps.get("station_names"))),
            ("Projets d'inventaire", "(préfixe de station)", _ref_rows(_maps.get("projet_map"), _maps.get("projet_names"))),
            ("Habitats", "!", _ref_rows(_maps.get("habitat_codes"), _maps.get("habitat_names"))),
            ("Substrats", "$", _ref_rows(_maps.get("substrat_codes"), _maps.get("substrat_names"))),
            ("Végétation (plantes)", "# ou ##", _ref_rows(_maps.get("vegetation_code_map"), _maps.get("vegetation_code_names"))),
        ]
        _any = False
        for _label, _prefix, _rows in _sections:
            if _rows:
                _any = True
                st.markdown(f"**{_label}** — préfixe `{_prefix}` · {len(_rows)} code(s)")
                st.dataframe(pd.DataFrame(_rows), use_container_width=True, hide_index=True)
        if not _any:
            st.info(
                "Aucun code ne correspond à ta recherche." if _query
                else "Aucun code chargé. Vérifie la config Notion ou clique « Rafraîchir la liste »."
            )
        _errs = _maps.get("_errors") or []
        if _errs:
            with st.expander("⚠️ Certaines bases n'ont pas pu être lues"):
                for _e in _errs:
                    st.caption(f"• {_e}")

elif nav_mode == "📊 Tableau de Bord":
    # --- HEADER / DASHBOARD ---
    st.markdown("""
    <div class="brand-container">
        <p class="brand-tag">MYCOSPHAERA</p>
        <h1 class="main-title">iNat Sync</h1>
        <p class="subtitle">Gestionnaire d'observations & passerelle Notion</p>
    </div>
    """, unsafe_allow_html=True)

    # --- ALERTE PSEUDO iNAT MANQUANT / INVALIDE ---
    # Capte aussi les profils DÉJÀ cassés (ex. un courriel stocké avant l'ajout
    # de la validation à l'inscription) : sans pseudo valide, toute recherche
    # iNaturalist échoue en 422. Heuristique sans réseau (pas d'appel API ici).
    # On ne prévient PAS si un ID numérique valide est présent : la recherche
    # passe alors par l'ID (jamais de 422), le pseudo textuel devient accessoire.
    _inat_uid_ok = (st.session_state.get("inat_user_id") or "").strip().isdigit()
    if looks_like_invalid_inat_username(st.session_state.get("inat_username", "")) and not _inat_uid_ok:
        st.warning(
            "**Ton pseudo iNaturalist n'est pas configuré (ou semble invalide).** "
            "Les recherches iNaturalist échoueront tant que ce n'est pas corrigé.\n\n"
            "👉 Ouvre **« 👤 Mon Profil »** (menu de gauche) et entre ton "
            "**pseudo iNaturalist** — le nom dans l'URL de ton profil "
            "(`inaturalist.org/people/TON-PSEUDO`), **pas ton courriel**.",
            icon="⚠️",
        )

    # --- DASHBOARD STATS ---
    if st.session_state.authenticated:
        # Pre-fetch Notion schema for dynamic key detection if not already present
        if not st.session_state.get('props_schema') and has_secrets:
            st.session_state['props_schema'] = fetch_notion_schema(NOTION_TOKEN, DATABASE_ID)
            
        st_col1, st_col2, st_col3 = st.columns(3)
        
        # Stat 1: iNat Total
        with st_col1:
            try:
                # Quick fetch single ID
                # We prioritize logged in user
                target_user = resolve_search_user_id(
                    st.session_state.get("inat_user_id"),
                    st.session_state.inat_username,
                ) or "mycosphaera"
                # API Call with per_page=0 just to get total_results, filtering for Fungi and Protozoa
                stat_api = get_observations(user_id=target_user, per_page=0, iconic_taxa=['Fungi', 'Protozoa'])
                total_inat = stat_api.get("total_results", 0)
                st.metric(label=f"Obs. Myco/Mixos ({target_user})", value=total_inat, help="Total cumulé des Fungi et Protozoaires (Myxomycètes) sur iNaturalist")
            except Exception:
                st.metric(label="Obs. Myco/Mixos", value="--")

        # Stat 2: Notion (Count)
        with st_col2:
            if has_secrets:
                # Use cached function
                # We use the specific notion name stored in session
                myco_name = st.session_state.username
                if myco_name:
                    with st.spinner("Calcul..."):
                        n_count = count_user_notion_obs(NOTION_TOKEN, DATABASE_ID, myco_name)
                    st.metric(label=f"Notion ({myco_name})", value=n_count)
                else:
                    st.metric(label="Notion", value="--", help="Nom d'utilisateur non défini")
            else:
                st.metric(label="Notion", value="Déconnecté", delta_color="inverse")
        
        # Stat 3: User Role / Status -> Last Fongarium
        with st_col3:
             # Logic: Get prefix from session. If set, query Notion.
             user_info = st.session_state.get('user_info', {})
             prefix = user_info.get("fongarium_prefix")
             
             if prefix:
                 # Lecture Notion tolérante : une erreur (429/timeout/filtre) ne doit
                 # JAMAIS crasher le tableau de bord — on dégrade en « -- ».
                 try:
                     last_fong, next_fong = get_last_fongarium_number_v2(NOTION_TOKEN, DATABASE_ID, st.session_state.username, prefix, floor=int((st.session_state.get("user_info") or {}).get("fongarium_start") or 0))
                     fong_ok = True
                 except Exception as e:
                     print(f"[fongarium] dashboard: échec lecture Notion (user={st.session_state.username!r}, prefix={prefix!r}): {e}")
                     last_fong, next_fong, fong_ok = None, None, False
                 if not fong_ok:
                     st.metric(label="Fongarium", value="--", help="Lecture Notion momentanément indisponible — réessaie plus tard.")
                 elif last_fong:
                     delta_msg = f"Suivant: {next_fong}" if next_fong else "Suivant: +1"
                     st.metric(label="Fongarium (Dernier)", value=last_fong, delta=delta_msg)
                 else:
                     st.metric(label="Fongarium", value="Aucun", delta=f"Premier: {prefix}0001", help=f"Aucune entrée trouvée avec le préfixe {prefix} — le premier numéro sera {prefix}0001")
             else:
                 st.metric(label="Fongarium", value="Non configuré", help="Configurez votre préfixe dans 'Mon Profil'")
            
        st.divider()

    # --- INTERFACE (Tabs) ---
    tab1, tab2, tab3, tab4, tab5, tab6 = st.tabs(["🔎 Recherche & Filtres (iNat Style)", "🔢 Par Liste d'IDs", "🏷️ Étiquettes", "📚 Explorer Notion", "🧹 Nettoyeur CSV", "🛠️ Maintenance des relations"])
    params = {}
    run_search = False
    import_list = [] # Will hold IDs or Obs to import
    
    with tab3:        
        # Check if we have selected observations
        # We need "visible_obs" accessible here, but currently it's computed later in the script (lines 550+).
        # OR we rely on st.session_state.selection_states AND st.session_state.search_results.
        
        selected_ids = [oid for oid, is_sel in st.session_state.selection_states.items() if is_sel]
        
        if not st.session_state.search_results:
             st.info("💡 Faites d'abord une recherche pour sélectionner des observations.")
        elif not selected_ids:
             st.warning("⚠️ Aucune observation sélectionnée. Cochez des cases dans l'onglet Résultats.")
        else:
             # Match IDs to actual Obs objects
             # Optimization: Create a dict map
             obs_map = {o['id']: o for o in st.session_state.search_results}
             
             # Filter only those present in search results (safety)
             valid_ids = [oid for oid in selected_ids if oid in obs_map]
             selected_obs_objects = [obs_map[oid] for oid in valid_ids]
             
             count = len(selected_obs_objects)
             st.success(f"✅ {count} observation(s) prête(s) pour l'impression.")

             with st.form("label_config"):
                 c_lbl_1, c_lbl_2 = st.columns(2)
                 title_input = c_lbl_1.text_input("Titre de l'étiquette", value="Fongarium Personnel")
                 include_coords = c_lbl_2.checkbox("Inclure Coordonnées GPS", value=True)
                 
                 submitted = st.form_submit_button("Générer PDF 📄", type="primary")
                 
             if submitted:
                  # Prepare Options
                  label_options = {
                      "title": title_input,
                      "include_coords": include_coords
                  }
                  
                  try:
                      with st.spinner("Génération..."):
                          pdf_data = generate_label_pdf(selected_obs_objects, label_options)
                      
                      st.balloons()
                      st.success("PDF Généré avec succès !")
                      st.download_button(
                          label="📥 Télécharger le PDF",
                          data=pdf_data,
                          file_name="etiquettes_inat.pdf",
                          mime="application/pdf"
                      )
                  except Exception as e:
                      st.error(f"Erreur lors de la génération : {e}")

    with tab4:
        with st.container(border=True):
            st.markdown("### 📚 Explorateur de Base de Données Notion")
            st.caption("Visualisez les dernières entrées de votre base Notion et générez des étiquettes directement.")
            
            c_notion_cols = st.columns([3, 1])
            if c_notion_cols[1].button("🔄 Actualiser Notion", type="primary"):
                st.rerun()
    
            if st.checkbox("🐞 Debug Notion"):
                 st.write(f"Notion Lib: {notion}")
                 st.write(f"Methods: {dir(notion.databases)}")
                 try:
                     dbg_schema = notion.databases.retrieve(DATABASE_ID)
                     st.json(dbg_schema["properties"])
                 except Exception as e:
                     st.error(f"Debug Error: {e}")
    
            # Fetch from Notion using direct HTTP to avoid library version issues
            if NOTION_TOKEN and DATABASE_ID:
                import requests # Ensure requests is imported
                
                headers = {
                    "Authorization": f"Bearer {NOTION_TOKEN}",
                    "Notion-Version": "2022-06-28", # Stable version
                    "Content-Type": "application/json"
                }
                
                try:
                    # 1. Fetch Schema (Cached)
                    props_schema = fetch_notion_schema(NOTION_TOKEN, DATABASE_ID)
                    st.session_state['props_schema'] = props_schema
                    
                    if not props_schema:
                        st.error("Impossible de récupérer le schéma de la base de données Notion.")
    
                    # Extract Select Options
                    myco_options = []
                    # Robust property finding
                    myco_key = next((k for k in props_schema if "mycologue" in k.lower()), "Mycologue")
                    if myco_key in props_schema and props_schema[myco_key]["type"] == "select":
                        myco_options = [opt["name"] for opt in props_schema[myco_key]["select"]["options"]]
                    
                    projet_options = []
                    projet_key = next((k for k in props_schema if "projet" in k.lower() or "inventaire" in k.lower()), "Projet d'inventaire")
                    
                    if projet_key in props_schema and props_schema[projet_key]["type"] == "select":
                         projet_options = [opt["name"] for opt in props_schema[projet_key]["select"]["options"]]
                    
                    # 2. Filter Bar
                    with st.expander("🔍 Filtres Notion Avancés", expanded=True):
                        f_col1, f_col2, f_col3 = st.columns(3)
                        
                        # Mycologue
                        sel_myco = f_col1.selectbox(f"Mycologue ({myco_key})", ["Tous"] + myco_options)
                        
                        # Projet
                        # Check Select OR Multi-Select OR Relation
                        projet_map = {} # Name -> ID (for relations)
                        
                        if projet_key in props_schema:
                            p_conf = props_schema[projet_key]
                            p_type = p_conf["type"]
                            
                            if p_type == "select":
                                projet_options = [opt["name"] for opt in p_conf["select"]["options"]]
                            elif p_type == "multi_select":
                                projet_options = [opt["name"] for opt in p_conf["multi_select"]["options"]]
                            elif p_type == "relation":
                                # It's a relation! We need to fetch the related database.
                                try:
                                    rel_db_id = p_conf["relation"]["database_id"]
                                    # Query the related DB to get Names (Titles)
                                    # Only need Title and ID.
                                    url_rel = f"https://api.notion.com/v1/databases/{rel_db_id}/query"
                                    # Fetch all (or first 100)
                                    resp_rel = requests.post(url_rel, headers=headers, json={"page_size": 100}, timeout=15)
                                    
                                    if resp_rel.status_code == 200:
                                        results_rel = resp_rel.json().get("results", [])
                                        # Extract titles
                                        for r in results_rel:
                                            r_props = r["properties"]
                                            # Find Title prop
                                            title_txt = "Sans titre"
                                            for k, v in r_props.items():
                                                if v["type"] == "title" and v["title"]:
                                                    title_txt = v["title"][0]["text"]["content"]
                                                    break
                                            if title_txt:
                                                projet_options.append(title_txt)
                                                projet_map[title_txt] = r["id"] # Store ID for filter
                                        
                                        projet_options = sorted(list(set(projet_options)))
                                    elif resp_rel.status_code == 404:
                                         st.warning(f"⚠️ **Accès refusé** à la base de données liée 'Projets' (ID: {rel_db_id}).\n\n"
                                                    "L'intégration 'iNat Sync' doit être invitée sur cette base de données aussi (via le menu 'Connections' sur la page Notion des projets).")
                                    else:
                                         st.error(f"Erreur chargement projets: {resp_rel.status_code} {resp_rel.text}")
                                except Exception as e:
                                    st.warning(f"Exception chargement projets: {e}")
    
                        if projet_options:
                            sel_proj = f_col2.selectbox(f"Projet ({projet_key})", ["Tous"] + projet_options)
                        else:
                            sel_proj = f_col2.text_input(f"Projet ({projet_key})", placeholder="Recherche textuelle...")
                            
                        # Date Logic (Year / Month / Specific Range)
                        # We keep the old specific date input for precision, but add Year/Month for "Archives" style
                        
                        st.caption("Filtres Temporels")
                        ft_col1, ft_col2 = st.columns(2)
                        
                        # Generate Years (Current back to 2010)
                        import datetime
                        current_year = datetime.date.today().year
                        years_opt = [str(y) for y in range(current_year, 2009, -1)]
                        
                        sel_years = ft_col1.multiselect("Années", years_opt, placeholder="Toutes")
                        
                        months_map = {
                            "Janvier": 1, "Février": 2, "Mars": 3, "Avril": 4, "Mai": 5, "Juin": 6,
                            "Juillet": 7, "Août": 8, "Septembre": 9, "Octobre": 10, "Novembre": 11, "Décembre": 12
                        }
                        sel_months = ft_col2.multiselect("Mois", list(months_map.keys()), placeholder="Tous")
                        
                        # Specific Period (Fallback if no years selected? Or AND?)
                        # Let's keep it separate as "Specific Range"
                        with st.expander("📅 Date précise (Période)", expanded=False):
                            sel_date = st.date_input("Sélectionner une période", value=[], help="Laissez vide pour utiliser les filtres Années/Mois ci-dessus.")
    
                    f_col4, f_col5 = st.columns(2)
                    
                    # iNat ID
                    # Prioritize "URL Inaturalist", then "No Inat.", then "INAT"
                    inat_candidates = ["URL Inaturalist", "No Inat.", "INAT", "No Inat"]
                    inat_col_name = "URL Inaturalist"
                    found_inat = False
                    for cand in inat_candidates:
                        if cand in props_schema:
                            inat_col_name = cand
                            found_inat = True
                            break
                    if not found_inat:
                         inat_col_name = next((k for k, v in props_schema.items() if ("inat" in k.lower() or "url" in k.lower()) and v["type"] != "checkbox"), "URL Inaturalist")
                    
                    sel_inat_id = f_col4.text_input(f"ID iNaturalist (via {inat_col_name})", placeholder="ex: 123456")
                    
                    # Fongarium
                    fong_candidates = ["No° fongarium", "No fongarium", "Numéro fongarium", "Code fongarium"]
                    fong_col_name = "No° fongarium"
                    found_fong = False
                    for cand in fong_candidates:
                        if cand in props_schema:
                            fong_col_name = cand
                            found_fong = True
                            break
                    if not found_fong:
                         fong_col_name = next((k for k,v in props_schema.items() if "fongarium" in k.lower() and v["type"] not in ["checkbox", "formula"]), "No° fongarium")
                    
                    sel_fong = f_col5.text_input(f"No° Fongarium (via {fong_col_name})", placeholder="ex: MYCO-01")
                    
                    # Limit Selector
                    st.divider()
                    l_col1, l_col2 = st.columns([1, 4])
                    limit_opts = [50, 100, 200, 500, "Tout (Lent)"]
                    sel_limit = l_col1.selectbox("Nombre de résultats", limit_opts, index=0)
                    
                    # Calculate numeric limit
                    max_fetch = 50
                    if isinstance(sel_limit, int): max_fetch = sel_limit
                    else: max_fetch = 999999 # Unlimited
                    
                    # 3. Build Filter Payload
                    notion_filter = {"and": []}
                    
                    # Mycologue
                    if sel_myco != "Tous":
                        notion_filter["and"].append({"property": myco_key, "select": {"equals": sel_myco}})
                    
                    # Projet
                    if sel_proj and sel_proj != "Tous":
                        if projet_options:
                             p_type = props_schema[projet_key]["type"]
                             if p_type == "select":
                                 notion_filter["and"].append({"property": projet_key, "select": {"equals": sel_proj}})
                             elif p_type == "multi_select":
                                 notion_filter["and"].append({"property": projet_key, "multi_select": {"contains": sel_proj}})
                             elif p_type == "relation":
                                 if sel_proj in projet_map:
                                     rel_id = projet_map[sel_proj]
                                     notion_filter["and"].append({"property": projet_key, "relation": {"contains": rel_id}})
                        elif projet_key in props_schema:
                             # Text Fallback
                             p_type = props_schema[projet_key]["type"]
                             if p_type == "select":
                                  notion_filter["and"].append({"property": projet_key, "select": {"equals": sel_proj}})
                             elif p_type == "multi_select":
                                  notion_filter["and"].append({"property": projet_key, "multi_select": {"contains": sel_proj}})
                             elif p_type == "rich_text":
                                  notion_filter["and"].append({"property": projet_key, "rich_text": {"contains": sel_proj}})
    
                    # Date Logic
                    # 1. Specific Date (Priority)
                    if sel_date:
                        if len(sel_date) == 1:
                             notion_filter["and"].append({"property": "Date", "date": {"equals": sel_date[0].isoformat()}})
                        elif len(sel_date) == 2:
                             start_d, end_d = sel_date
                             if start_d > end_d: start_d, end_d = end_d, start_d
                             notion_filter["and"].append({
                                 "and": [
                                     {"property": "Date", "date": {"on_or_after": start_d.isoformat()}},
                                     {"property": "Date", "date": {"on_or_before": end_d.isoformat()}}
                                 ]
                             })
                    # 2. Years (API Optimization)
                    elif sel_years:
                        # Construct an OR group for each year selected
                        # (Date >= YYYY-01-01 AND Date <= YYYY-12-31)
                        year_or_group = {"or": []}
                        for y in sel_years:
                            year_or_group["or"].append({
                                "and": [
                                    {"property": "Date", "date": {"on_or_after": f"{y}-01-01"}},
                                    {"property": "Date", "date": {"on_or_before": f"{y}-12-31"}}
                                ]
                            })
                        notion_filter["and"].append(year_or_group)
                    
                    # iNat ID (Multi)
                    if sel_inat_id:
                         id_tokens = [t.strip() for t in sel_inat_id.replace(","," ").split() if t.strip()]
                         if id_tokens:
                             type_inat = props_schema.get(inat_col_name, {}).get("type", "url")
                             or_clause = {"or": []}
                             for t in id_tokens:
                                 if type_inat == "url":
                                      or_clause["or"].append({"property": inat_col_name, "url": {"contains": t}})
                                 elif type_inat == "number":
                                      try:
                                          val = int(t)
                                          or_clause["or"].append({"property": inat_col_name, "number": {"equals": val}})
                                      except: pass
                                 else:
                                      or_clause["or"].append({"property": inat_col_name, "rich_text": {"contains": t}})
                             if or_clause["or"]:
                                 notion_filter["and"].append(or_clause)
    
                    # Fongarium (Multi)
                    if sel_fong:
                        fong_tokens = [t.strip() for t in sel_fong.replace(","," ").split() if t.strip()]
                        if fong_tokens:
                            or_clause = {"or": []}
                            for t in fong_tokens:
                                or_clause["or"].append({"property": fong_col_name, "rich_text": {"contains": t}})
                            if or_clause["or"]:
                                 notion_filter["and"].append(or_clause)
    
                    # Query Loop (Optimized via Cache)
                    # We need to handle the "Month Filter" logic which is Python-side.
                    # To purely cache the extensive API call, we just fetch by Date/Year/ID/Matches
                    # And apply Month filter after (fast).
                    
                    # We pass 'notion_filter["and"]' which is a list of clauses.
                    all_results_raw = fetch_notion_data(NOTION_TOKEN, DATABASE_ID, notion_filter["and"], max_fetch)
                    
                    # POST-PROCESSING: Month Filter (Python Side)
                    all_results = []
                    if sel_months and not sel_date:
                         target_month_nums = [months_map[m] for m in sel_months]
                         for p in all_results_raw:
                            d_str = ""
                            if "Date" in p["properties"] and p["properties"]["Date"]["date"]:
                                d_str = p["properties"]["Date"]["date"]["start"]
                            
                            if d_str:
                                try:
                                    m_num = int(d_str.split("-")[1])
                                    if m_num in target_month_nums:
                                        all_results.append(p)
                                except: pass
                            else:
                                 pass
                    else:
                        all_results = all_results_raw
                    
                    
                    rows_notion = []
                    # Process results... (Use all_results)
                    results = all_results # Mapping variable
                        
                    for p in results:
                        props = p["properties"]
                        
                        # Helpers to extract text safely
                        def get_prop_text(p_dict):
                            """
                            Extrait le texte d'un dictionnaire de propriété Notion selon son type.
                            
                            Args:
                                p_dict (dict): Dictionnaire de la propriété.
                                
                            Returns:
                                str: Contenu textuel de la propriété.
                            """
                            if not p_dict: return ""
                            ptype = p_dict["type"]
                            if ptype == "title" and p_dict["title"]:
                                return p_dict["title"][0]["text"]["content"]
                            if ptype == "rich_text" and p_dict["rich_text"]:
                                return p_dict["rich_text"][0]["text"]["content"]
                            if ptype == "select" and p_dict["select"]:
                                return p_dict["select"]["name"]
                            if ptype == "date" and p_dict["date"]:
                                return p_dict["date"]["start"]
                            if ptype == "url":
                                return p_dict["url"]
                            if ptype == "number":
                                return str(p_dict["number"])
                            if ptype == "formula":
                                # Handle Formula (String or Number)
                                f_val = p_dict["formula"]
                                if f_val["type"] == "string": return f_val["string"]
                                if f_val["type"] == "number": return str(f_val["number"])
                            return ""
    
                        # Mapping based on fuzzy keys found earlier + Standard "Date"
                        taxon = "Inconnu"
                        # Find Title Prop
                        title_key = next((k for k,v in props.items() if v["type"] == "title"), "Titre")
                        if title_key in props: taxon = get_prop_text(props[title_key]) or "Sans Titre"
                        
                        date_obs = "Inconnue"
                        if "Date" in props: date_obs = get_prop_text(props["Date"])
                        
                        place = "Inconnu"
                        # Look for "Repère" or "Lieu"
                        place_key = next((k for k in props if "repère" in k.lower() or "lieu" in k.lower()), "Repère")
                        if place_key in props: place = get_prop_text(props[place_key])
                        
                        user = ""
                        if myco_key in props: user = get_prop_text(props[myco_key])
                        
                        # Extra Fields Extraction
                        # 1. Project (Projet d'inventaire)
                        project = ""
                        if projet_key in props: project = get_prop_text(props[projet_key])
                        
                        # 2. Fongarium
                        fongarium = ""
                        if fong_col_name in props: fongarium = get_prop_text(props[fong_col_name])
                        
                        # 3. iNat ID (Formatted)
                        # Try to find "No Inat." or candidates
                        inat_id_val = ""
                        # We already have 'inat_col_name' from the filter section logic
                        # But strictly speaking 'inat_col_name' might be the URL column used for searching.
                        # User specifically wants "No Inat." (Formula).
                        # Let's try to find a formula column named variants of "No Inat"
                        nid_key = next((k for k,v in props.items() if ("no" in k.lower() and "inat" in k.lower()) and v["type"] == "formula"), "")
                        
                        if nid_key and nid_key in props:
                            inat_id_val = get_prop_text(props[nid_key])
                        elif inat_col_name in props and props[inat_col_name]["type"] == "formula":
                            # If the filter column itself was the formula
                            inat_id_val = get_prop_text(props[inat_col_name])
                        
                        # 4. Habitat (Relation)
                        raw_habitat = []
                        hab_key = next((k for k in props if "habitat" in k.lower()), "Habitat")
                        if hab_key in props and props[hab_key]["type"] == "relation":
                            raw_habitat = [r["id"] for r in props[hab_key]["relation"]]
                            
                        # 5. Substrate (Relation)
                        raw_substrate = []
                        sub_key = next((k for k in props if "substra" in k.lower()), "Substrat")
                        if sub_key in props and props[sub_key]["type"] == "relation":
                                raw_substrate = [r["id"] for r in props[sub_key]["relation"]]
    
                        # 6. GPS (Lat/Long)
                        # Prioritize explicit "sexadécimal" columns as requested
                        lat_key = "Latitude (sexadécimal)"
                        if lat_key not in props:
                            lat_key = next((k for k in props if "lat" in k.lower() and "re" not in k.lower()), "Latitude")
                            
                        lng_key = "Longitude (sexadécimal)"
                        if lng_key not in props:
                                lng_key = next((k for k in props if "long" in k.lower()), "Longitude")
                        
                        gps_val = ""
                        lat_val = ""
                        lng_val = ""
                        
                        if lat_key in props: lat_val = get_prop_text(props[lat_key])
                        if lng_key in props: lng_val = get_prop_text(props[lng_key])
                        
                        if lat_val and lng_val:
                            gps_val = f"{lat_val}, {lng_val}"
    
                        notion_id = p["id"]
                        page_url = p["url"]
                        
                        rows_notion.append({
                            "id": notion_id,
                            "Taxon": taxon,
                            "ID iNaturalist": inat_id_val,
                            "Date": date_obs,
                            "Lieu": place,
                            "Mycologue": user,
                            "custom_url": page_url,
                            "Projet": project,
                            "Fongarium": fongarium,
                            "raw_habitat": raw_habitat,
                            "raw_substrate": raw_substrate,
                            "GPS": gps_val
                        })
                    
                    if rows_notion:
                        df_notion = pd.DataFrame(rows_notion)
                        # Add Selection Column
                        df_notion.insert(0, "Imprimer", False)
                        
                        st.write(f"**{len(rows_notion)} résultats trouvés.**")
                        
                        # Data Editor for Selection
                        edited_df = st.data_editor(
                            df_notion,
                            column_config={
                                "Imprimer": st.column_config.CheckboxColumn("🖨️", help="Cochez pour générer une étiquette", default=False),
                                "custom_url": st.column_config.LinkColumn("Lien Notion"),
                                "id": None # Hide ID
                            },
                            key="notion_editor_req",
                            hide_index=True,
                            use_container_width=True,
                            disabled=["Taxon", "Date", "Lieu", "Mycologue", "custom_url"]
                        )
                        
                        # Process Selection
                        selected_rows = edited_df[edited_df["Imprimer"]]
                        
                        if not selected_rows.empty:
                            st.divider()
                            st.markdown("#### 🖨️ Impression")
                            
                            obs_for_labels = []
                            
                            # Cache for Relation Names to avoid repeated API calls
                            relation_cache = {}
                            
                            def get_relation_name(page_id):
                                """
                                Récupère le nom (titre) d'une page liée par relation.
                                Utilise un cache local pour éviter les appels API redondants.
                                
                                Args:
                                    page_id (str): ID de la page Notion cible.
                                    
                                Returns:
                                    str: Titre de la page ou 'Inconnu'/'Erreur'.
                                """
                                if not page_id: return ""
                                if page_id in relation_cache: return relation_cache[page_id]
                                
                                try:
                                    r_url = f"https://api.notion.com/v1/pages/{page_id}"
                                    r_resp = requests.get(r_url, headers=headers, timeout=15)
                                    if r_resp.status_code == 200:
                                        r_props = r_resp.json().get("properties", {})
                                        # Try to find Name/Title
                                        # Usually standard title property
                                        for k, v in r_props.items():
                                            if v["type"] == "title" and v["title"]:
                                                name = v["title"][0]["text"]["content"]
                                                relation_cache[page_id] = name
                                                return name
                                    return "Inconnu"
                                except Exception as e:
                                    print(f"Error fetching relation name for {page_id}: {e}")
                                    return "Erreur"
    
                            # Progress bar for resolving relations if many selected
                            resolve_prog = st.empty()
                            
                            c_gen_1, c_gen_2 = st.columns(2)
                            n_title = c_gen_1.text_input("Titre Étiquette", value="Fongarium (Notion)", key="notion_lbl_title_req")
                            
                            if st.button(f"Générer PDF ({len(selected_rows)})", type="primary", key="btn_notion_pdf_req"):
                                try:
                                    with st.spinner("Préparation des données (Résolution des relations Notion)..."):
                                        # 1. Collect all unique relation IDs to resolve
                                        ids_to_resolve = set()
                                        for _, row in selected_rows.iterrows():
                                            for col in ["raw_habitat", "raw_substrate"]:
                                                val = row.get(col)
                                                if isinstance(val, list):
                                                    ids_to_resolve.update(val)
                                        
                                        # 2. Pre-fetch them in parallel (skipping those already in cache)
                                        to_fetch = [uid for uid in ids_to_resolve if uid not in relation_cache]
                                        if to_fetch:
                                            with ThreadPoolExecutor(max_workers=5) as executor:
                                                futs = {executor.submit(get_relation_name, uid): uid for uid in to_fetch}
                                                for fut in as_completed(futs):
                                                    uid = futs[fut]
                                                    try:
                                                        fut.result()
                                                    except Exception as e:
                                                        print(f"Error fetching relation name for {uid}: {e}")
                                                        # Internal error handling in get_relation_name usually returns 'Erreur'
                                                        # but we log the unexpected exception here just in case.

                                        # 3. Main processing loop (now extremely fast as it hits the cache)
                                        for idx, row in selected_rows.iterrows():
                                             # Resolve Relations here
                                             hab_name = ""
                                             if row.get("raw_habitat"):
                                                 ids = row["raw_habitat"]
                                                 if isinstance(ids, list) and ids:
                                                     names = [relation_cache.get(uid, "Inconnu") for uid in ids]
                                                     hab_name = ", ".join(filter(None, names))
                                             
                                             sub_name = ""
                                             if row.get("raw_substrate"):
                                                 ids = row["raw_substrate"]
                                                 if isinstance(ids, list) and ids:
                                                     names = [relation_cache.get(uid, "Inconnu") for uid in ids]
                                                     sub_name = ", ".join(filter(None, names))
     
                                             obs = {
                                                 "id": row["id"],
                                                 "taxon": {"name": row["Taxon"]},
                                                 "observed_on_string": row["Date"],
                                                 "place_guess": row["Lieu"],
                                                 "user": {"name": row["Mycologue"]},
                                                 "custom_url": row["custom_url"],
                                                 "project": row.get("Projet", ""),
                                                 "fongarium_no": row.get("Fongarium", ""),
                                                 "habitat": hab_name,
                                                 "substrate": sub_name,
                                                 "ID iNaturalist": row.get("ID iNaturalist", ""),
                                                 "GPS": row.get("GPS", "")
                                             }
                                             obs_for_labels.append(obs)
                                    
                                    opts = {"title": n_title, "include_coords": False}
                                    pdf_bytes = generate_label_pdf(obs_for_labels, opts)
                                    st.session_state['notion_pdf'] = pdf_bytes
                                    st.success("PDF prêt !")
                                except Exception as ex:
                                    st.error(f"Erreur PDF: {ex}")
                            
                            if 'notion_pdf' in st.session_state:
                                 st.download_button("📥 Télécharger", st.session_state['notion_pdf'], "etiquettes_notion.pdf", "application/pdf")
    
                    else:
                        st.info("Aucun résultat pour cette recherche.")
                except Exception as e:
                     st.error(f"Erreur Notion Load: {e}")
            else:
                 st.warning("Veuillez configurer les secrets Notion.")
    
    
    
    with tab1:
        with st.container(border=True):
            st.markdown("### 🌪️ Filtres de Recherche")
            col_filters_1, col_filters_2, col_filters_3 = st.columns([1, 1, 1])
    
            with col_filters_1:
                st.markdown("**👤 Personne & Projet**")
                # User Selection with Validation
                c_usr_input, c_usr_add = st.columns([3, 1])
                c_usr_input.text_input(
                    "Ajouter un utilisateur",
                    key="new_search_user",
                    placeholder="Nom d'utilisateur",
                    label_visibility="collapsed",
                )
                c_usr_add.button("➕", help="Ajouter l'utilisateur", on_click=_add_search_user)

                feedback = st.session_state.pop("search_user_feedback", None)
                if feedback:
                    level, msg = feedback
                    if level == "error":
                        st.error(msg)
                    elif level == "duplicate":
                        st.warning(f"Déjà ajouté : {msg}")
                    else:
                        st.success(f"Ajouté : {msg}")
    
                # Display Selected Users
                if st.session_state.selected_users:
                    st.caption("Utilisateurs sélectionnés (Cliquez pour retirer) :")
                    st.pills(
                        "Users",
                        options=st.session_state.selected_users,
                        default=st.session_state.selected_users,
                        selection_mode="multi",
                        label_visibility="collapsed",
                        key="user_pills",
                        on_change=_sync_search_user_pills,
                    )
                else:
                    if st.session_state.inat_username and not st.session_state.selected_users:
                         st.info("Aucun filtre utilisateur (Tout le monde)")
    
                # Compatibility with downstream logic
                # function will join st.session_state.selected_users
                
                 # --- TAXON SEARCH ENGINE ---
                # --- TAXON SEARCH ENGINE ---
                st.markdown("**🍄 Groupe Taxonomique**")
                
                # 1. ICONIC TAXA DEFINITION (Maps to User Screenshot)
                # ID Source: https://www.inaturalist.org/pages/api+reference#get-taxa
                ICONIC_TAXA = {
                    "Oiseaux 🐦": 3,
                    "Amphibiens 🐸": 20978,
                    "Reptiles 🐍": 26036,
                    "Mammifères 🐀": 40151,
                    "Poissons 🐟": 47178, # Actinopterygii (Ray-finned fishes) - broadly "fish"
                    "Mollusques 🐌": 47115,
                    "Arachnides 🕷️": 47119,
                    "Insectes 🐞": 47158,
                    "Plantes 🌿": 47126,
                    "Champignons 🍄": 47170,
                    "Protozoaires 🦠": 47686,
                    "Inconnu ❓": "unknown" 
                }
                
                # Options for pills
                pill_options = list(ICONIC_TAXA.keys())
                
                # Default to Fungi
                default_selection = ["Champignons 🍄"]
                
                # Selection (Multi)
                selected_icons = st.pills(
                    "Groupe",
                    options=pill_options,
                    default=default_selection,
                    selection_mode="multi",
                    label_visibility="collapsed",
                    key="taxon_pills"
                )
                
                # Determine Base ID from Pills
                taxon_id = None
                if selected_icons:
                    ids = []
                    for icon in selected_icons:
                        tid = ICONIC_TAXA.get(icon)
                        if tid and tid != "unknown":
                            ids.append(str(tid))
                    
                    if ids:
                        taxon_id = ",".join(ids) # iNat API accepts comma separated IDs
                
                # 2. OPTIONAL: Specific Text Override
                with st.expander("🔍 Recherche précise (Espèce/Genre)"):
                    taxon_query = st.text_input("Nom scientifique ou commun", placeholder="ex: Canis lupus")
                    if taxon_query:
                        try:
                            taxa = get_taxa_autocomplete(q=taxon_query, per_page=10)
                            if taxa['results']:
                                taxon_options = {f"{t['name']} ({t.get('preferred_common_name', 'No common name')})": t['id'] for t in taxa['results']}
                                selected_taxon_name = st.selectbox("Sélectionner:", options=taxon_options.keys())
                                # OVERRIDE Pill ID
                                taxon_id = taxon_options[selected_taxon_name]
                                st.success(f"Filtre actif : {selected_taxon_name} (ID: {taxon_id})")
                            else:
                                st.warning("Aucun taxon trouvé.")
                        except Exception as e:
                            st.error(f"Erreur recherche: {e}")
                    elif not taxon_id:
                        st.caption("Filtre actuel : Aucun (Tout afficher)")
                    else:
                        st.caption(f"Filtre actuel : {selected_icons} (IDs: {taxon_id})")
    
            with col_filters_2:
                st.markdown("**🌍 Lieu**")
                place_query = st.text_input("Chercher un lieu (Ville, Province...)", placeholder="ex: Québec")
                selected_place_id = None
                
                if place_query:
                    try:
                        places = get_places_autocomplete(q=place_query, per_page=10)
                        if places['results']:
                            place_options = {f"{p['display_name']} ({p.get('place_type_name', 'Type inconnu')})": p['id'] for p in places['results']}
                            selected_name = st.selectbox("📍 Sélectionner le lieu exact :", options=place_options.keys())
                            selected_place_id = place_options[selected_name]
                            st.success(f"Lieu sélectionné : ID {selected_place_id}")
                        else:
                            st.warning("Aucun lieu trouvé.")
                    except Exception as e:
                        st.error(f"Erreur recherche lieu: {e}")
                else:
                    st.info("Laissez vide pour le monde entier.")
    
            with col_filters_3:
                # Quick Date Presets
                st.markdown("**📅 Date d'observation**")
                c_q1, c_q2, c_q3, c_q4 = st.columns(4)
                today = date.today()
                
                if c_q1.button("Auj.", type="secondary", use_container_width=True, help="Aujourd'hui"):
                    st.session_state.d_start = today
                    st.session_state.d_end = today
                    st.rerun()
                    
                if c_q2.button("Sem.", type="secondary", use_container_width=True, help="7 derniers jours"):
                    st.session_state.d_start = today - timedelta(days=6)
                    st.session_state.d_end = today
                    st.rerun()
    
                if c_q3.button("2 Sem.", type="secondary", use_container_width=True, help="14 derniers jours"):
                    st.session_state.d_start = today - timedelta(days=13)
                    st.session_state.d_end = today
                    st.rerun()
                    
                if c_q4.button("Mois", type="secondary", use_container_width=True, help="Depuis le 1er du mois"):
                    start_month = today.replace(day=1)
                    st.session_state.d_start = start_month
                    st.session_state.d_end = today
                    st.rerun()
    
                date_mode = st.radio("Type de date", ["Période", "Date exacte", "Multi-dates", "Tout"], index=0, key="date_mode_radio")
                
                d1, d2 = None, None
                
                if date_mode == "Date exacte":
                    the_date = st.date_input("Date", value=date.today())
                    d1, d2 = the_date, the_date
                    
                elif date_mode == "Période":
                    c_start, c_end = st.columns(2)
                    # Use keys to allow button updates
                    d1 = c_start.date_input("Du", value=date(2024, 1, 1), key="d_start")
                    d2 = c_end.date_input("Au", value=today, key="d_end")
                    
                elif date_mode == "Multi-dates":
                    c_add, c_btn = st.columns([2, 1])
                    new_date = c_add.date_input("Ajouter une date", value=date.today(), label_visibility="collapsed")
                    if c_btn.button("Ajouter", use_container_width=True):
                        if new_date not in st.session_state.custom_dates:
                            st.session_state.custom_dates.append(new_date)
                            st.session_state.custom_dates.sort()
                    
                    if st.session_state.custom_dates:
                        st.caption("Dates sélectionnées :")
                        # Display simply
                        for i, d in enumerate(st.session_state.custom_dates):
                            c_date, c_del = st.columns([4, 1])
                            c_date.code(d.strftime("%Y-%m-%d"))
                            if c_del.button("❌", key=f"del_{i}", help="Supprimer cette date"):
                                st.session_state.custom_dates.pop(i)
                                # No rerun needed, button already triggers it
                                pass
                        
                        if st.button("🗑️ Effacer tout", type="secondary"):
                            st.session_state.custom_dates = []
                            st.rerun()
                    else:
                        st.info("Aucune date ajoutée.")
    
    
    
    
            st.divider()
    
            # Limit Selection
            c_search, c_limit = st.columns([3, 1])
            # Changed label to distinguish from table filter
            # Changed default to "Tout" (Index 5) per user request for "observations réelles"
            limit_option = c_limit.selectbox("Max à récupérer (iNat)", [50, 100, 200, 500, 1000, "Tout (Attention !)"], index=5)
            
            st.button("🔄 Réinitialiser la recherche", type="secondary", on_click=_reset_observation_search)
    
            if c_search.button("🔎 Lancer la recherche", type="primary", use_container_width=True):
                user_list = list(st.session_state.selected_users)
                typed_new_user = (st.session_state.get("new_search_user") or "").strip()
                if typed_new_user:
                    valid_user, add_err = validate_inat_username(typed_new_user)
                    if add_err:
                        st.error(add_err)
                        st.stop()
                    if valid_user not in user_list:
                        user_list.append(valid_user)
                        _set_selected_users(user_list)
    
                # Determine Limit
                fetch_limit = 50
                if isinstance(limit_option, int):
                    fetch_limit = limit_option
                else:
                    fetch_limit = 10000 # "Tout" -> large number
                    
                # Pour l'utilisateur courant, on remplace son login par son ID iNat
                # NUMÉRIQUE quand on l'a (jamais de 422). Les autres entrées (comptes
                # de collègues ajoutés par un admin) gardent leur login validé.
                _cur_login = (st.session_state.get("inat_username") or "").strip().lower()
                _cur_uid = resolve_search_user_id(
                    st.session_state.get("inat_user_id"), st.session_state.get("inat_username")
                )
                if _cur_uid.isdigit() and _cur_login:
                    user_list = [
                        _cur_uid if (u or "").strip().lower() == _cur_login else u
                        for u in user_list
                    ]

                # Garde-fou : un pseudo manifestement invalide (courriel, espace)
                # dans le filtre « Personne » ferait échouer la requête iNat en 422.
                # On bloque AVANT l'appel réseau pour éviter l'erreur cryptique.
                bad_users = [u for u in user_list if looks_like_invalid_inat_username(u)]
                if bad_users:
                    st.error(
                        "Pseudo iNaturalist invalide dans le filtre « Personne » : "
                        f"{', '.join(bad_users)}. Corrige-le dans « 👤 Mon Profil » "
                        "(ton pseudo iNat, pas ton courriel) ou retire-le de la liste."
                    )
                else:
                    params = {
                        "d1": d1,
                        "d2": d2,
                        "taxon_id": taxon_id,
                        "place_id": selected_place_id,
                        "per_page": 200 # Request max allowed per page
                    }
                    if user_list:
                        params["user_id"] = user_list
                    run_search = True

    with tab2:
        with st.container(border=True):
            ids_input = st.text_area("IDs (séparés par virgules ou sauts de ligne)")
            if st.button("🔎 Rechercher IDs", type="primary"):
                # Replace newlines with commas, then split
                normalized_input = ids_input.replace('\n', ',')
                id_list = [x.strip() for x in normalized_input.split(',') if x.strip().isdigit()]
                if id_list:
                    params = {"id": id_list}
                    fetch_limit = len(id_list) # Use list length as limit
                    run_search = True
    
    # --- SEARCH EXECUTION ---
    if run_search:
        with st.spinner("Recherche sur iNaturalist..."):
            try:
                collected = []
                total_available = 0
                
                if date_mode == "Multi-dates" and st.session_state.custom_dates:
                     # Logic for multi-date (complex total)
                     # We sum up totals? Or just show what we have.
                     for d in st.session_state.custom_dates:
                        p = params.copy()
                        p['on'] = d 
                        p.pop('d1', None); p.pop('d2', None)
                        
                        # Fetch batch
                        p['page'] = 1
                        p['per_page'] = min(200, fetch_limit)
                        resp = get_observations(**p)
                        total_available += resp.get('total_results', 0)
                        
                        # Pagination logic (simplified for multi-date: just grab up to limit per date?)
                        # User asked for "Absolute result". 
                        # If I sum total_results of all dates, that is correct.
                        # Start with first batch
                        batch = resp['results']
                        collected.extend(batch)
                        
                        # Add more pages if needed? (Skipping for brevity/speed unless requested)
                        # If fetch_limit > 200, we might need loop.
                        while len(batch) == 200 and len(collected) < fetch_limit:
                            p['page'] += 1
                            batch = get_observations(**p)['results']
                            collected.extend(batch)
                            if not batch: break
                else:
                     # Standard Search (Single flow)
                     page = 1
                     while len(collected) < fetch_limit:
                         remaining = fetch_limit - len(collected)
                         p_size = min(200, remaining)
                         params['page'] = page
                         params['per_page'] = p_size
                         
                         resp = get_observations(**params)
                         if page == 1:
                             total_available = resp.get('total_results', 0)
                             
                         batch = resp['results']
                         if not batch: break
                         
                         collected.extend(batch)
                         if len(batch) < p_size: break
                         page += 1
                
                results = collected
                
                # Remove potential duplicates based on ID
                seen_ids = set()
                unique_results = []
                for r in results:
                    if r['id'] not in seen_ids:
                        unique_results.append(r)
                        seen_ids.add(r['id'])
                
                # Automatic Sort
                unique_results.sort(
                    key=lambda x: x.get('time_observed_at').isoformat() if x.get('time_observed_at') else "0000-00-00", 
                    reverse=True
                )
                
                st.session_state.search_results = unique_results
                # Init selection state: Default All True
                st.session_state.selection_states = {r['id']: True for r in unique_results}
                
                # --- UNIFIED DATAFRAME INIT ---
                # Create the master DF for the new unified editor
                # Columns: [Import?] [ID] [Taxon] [Date] [Lieu] [Mycologue] [Collection?] [No° Fongarium] [Link]
                
                ids_to_check = [str(r['id']) for r in unique_results]
                current_schema = st.session_state.get('props_schema', {})
                dedup_check_failed = False
                try:
                    existing_ids = get_existing_notion_ids(ids_to_check, NOTION_TOKEN, DATABASE_ID, props_schema=current_schema)
                except (requests.RequestException, RuntimeError) as e:
                    # Le pre-check peut timeout sur de gros volumes. Plutôt que bloquer l'import
                    # complètement, on dégrade : on prévient l'utilisateur que les doublons n'ont
                    # pas été vérifiés et on décoche tout par défaut pour forcer une décision
                    # consciente case-par-case.
                    # Capture ciblée :
                    #   - requests.RequestException : Timeout, ConnectionError, HTTPError remontés
                    #     par _cached_check_notion_duplicates après l'épuisement des retries
                    #   - RuntimeError : "Échec après plusieurs tentatives" + "colonne URL iNat
                    #     introuvable" (cf. get_existing_notion_ids et _cached_check_notion_duplicates)
                    # Toute autre exception remonte volontairement pour ne pas masquer un bug.
                    dedup_check_failed = True
                    existing_ids = set()
                    st.warning(
                        f"⚠️ **Vérification des doublons côté Notion impossible cette fois.** "
                        f"Cause probable : timeout sur un trop gros volume d'IDs à vérifier (réduis "
                        f"« Max à récupérer » pour de meilleurs résultats).\n\n"
                        f"**Tu peux quand même importer**, mais sache que toutes les cases « Importer? » "
                        f"sont décochées par défaut — coche manuellement les observations que tu "
                        f"sais ne pas avoir déjà importées. Si tu importes un duplicat, il apparaîtra "
                        f"comme une 2ème page dans Notion (à supprimer manuellement).\n\n"
                        f"Détails technique : {e}"
                    )
                
                u_data = []
                for r in unique_results:
                    # Helper for Date extraction
                    d_val = r.get('time_observed_at')
                    date_str = str(d_val)[:10] if d_val else (str(r.get('observed_on') or "")[:10] or "Inconnue")
                    
                    # Helper for User
                    user_name = r.get('user', {}).get('login') or "Inconnu"
                    
                    # Helper for Link
                    # We can't put a functional link column easily in basic data_editor without using LinkColumn config.
                    # We will store the full URL and format it in column_config.
                    
                    # Helper for Tags
                    tags = r.get('tags', []) 
                    tag_list = []
                    if tags:
                        for t in tags:
                            if isinstance(t, dict): tag_list.append(t.get('tag', ''))
                            elif isinstance(t, str): tag_list.append(t)
                            else: tag_list.append(str(t))
                    tag_str = ", ".join(tag_list)
                    
                    # Helper for GPS
                    loc = r.get('location')
                    gps_txt = ""
                    if loc:
                         try:
                             # location is often "lat,lon" string or [lat, lon]
                             if isinstance(loc, str): gps_txt = loc
                             elif isinstance(loc, list): gps_txt = f"{loc[0]}, {loc[1]}"
                         except: gps_txt = "Oui"
                    
                    # Helper for Description
                    desc = r.get('description', '') or ""
                    
                    obs_url = r.get('uri') or f"https://www.inaturalist.org/observations/{r['id']}"
                    obs_id_str = str(r['id'])
                    is_new = obs_id_str not in existing_ids

                    # Si le pre-check a échoué, on ne sait pas — coche par défaut à False
                    # pour forcer une décision manuelle, et marque "?" au lieu de 🟢/🔴.
                    if dedup_check_failed:
                        default_import = False
                        statut = "⚠️ Non vérifié"
                    else:
                        default_import = is_new
                        statut = "🔴 Oui" if not is_new else "🟢 Non"

                    u_data.append({
                        "Import?": default_import,
                        "Déjà importé": statut,
                        "ID": str(r['id']),
                        "Taxon": r.get('taxon', {}).get('name') or "Inconnu",
                        "Date": date_str,
                        "Lieu": r.get('place_guess') or "Inconnu",
                        "Mycologue": user_name,
                        "Tags": tag_str,
                        "GPS": gps_txt,
                        "Description": desc,
                        "Collection": False,
                        "No° Fongarium": "",
                        "Identificateur": "",
                        "Lien": obs_url,
                        "_is_new": is_new  # Technical column for robust filtering
                    })
                
                st.session_state.main_import_df = pd.DataFrame(u_data)
                st.session_state.editor_key_version = 0 # Reset editor key
                
                st.session_state.total_results_count = total_available # NEW: Store total
                
                st.session_state.show_selection = True
                if not unique_results:
                    st.warning("Aucune observation trouvée.")
            except Exception as e:
                # Un 422 sur /observations vient quasi toujours d'un `user_id`
                # invalide (courriel/pseudo inexistant). On traduit l'erreur brute
                # en message actionnable plutôt que d'afficher le HTTP 422 cru.
                err_txt = str(e)
                if "422" in err_txt or "Unprocessable" in err_txt:
                    st.error(
                        "La recherche a échoué (**422**) — c'est presque toujours un "
                        "**pseudo iNaturalist invalide** dans le filtre « Personne » "
                        "(souvent un courriel à la place du pseudo). Vérifie-le dans "
                        "« 👤 Mon Profil ». Détail technique : " + err_txt
                    )
                else:
                    st.error(f"Erreur iNaturalist : {e}")
                st.session_state.search_results = []
                st.session_state.main_import_df = pd.DataFrame() # Empty fallback
    
    
    
    # --- UNIFIED TABLE INTERFACE ---
    # Wrapped in @st.fragment so that button clicks (cocher, appliquer, restaurer…)
    # trigger only a fragment rerun — scroll position is preserved between actions.
    @st.fragment
    def _render_table_section():
        if 'main_import_df' not in st.session_state or st.session_state.main_import_df.empty:
            return
        st.divider()
        
        # 1. FILTERS & CONTROLS
        c_title, c_stats = st.columns([2, 2])
        
        # Calculate unique dates for filter
        df_main = st.session_state.main_import_df
        all_dates = sorted(df_main['Date'].unique().tolist(), reverse=True)
        
        # Limit Options
        limit_options = [50, 100, 200, "Tout"]
        
        with c_title:
            total_avail = st.session_state.get('total_results_count', len(df_main))
            st.subheader(f"📋 Aperçu d'importation (Inaturalist) ({total_avail} obs trouvées)")

        # ── Aperçu de contrôle des codes (linter avant import) ───────────
        # Signale les codes écrits dans les notes iNat mais NON reconnus, pour
        # corriger AVANT d'importer (sinon = relations non liées = « trous »).
        _lint_maps = st.session_state.get("enricher_maps")
        if _lint_maps:
            # Itération colonne-par-colonne (zip) plutôt qu'iterrows() — plus léger
            # à chaque rerun ; lint_description_codes tolère les valeurs non-texte.
            _n = len(df_main)
            _ids   = df_main["ID"]          if "ID" in df_main.columns          else [""] * _n
            _taxa  = df_main["Taxon"]       if "Taxon" in df_main.columns       else [""] * _n
            _descs = df_main["Description"] if "Description" in df_main.columns else [""] * _n
            _bad_rows = []
            _total_ok = 0
            for _id, _taxon, _desc in zip(_ids, _taxa, _descs):
                _lr = enricher.lint_description_codes(_desc, _lint_maps)
                _total_ok += len(_lr["recognized"])
                if _lr["has_issues"]:
                    _bad_rows.append({
                        "ID": _id,
                        "Taxon": _taxon,
                        "Codes non reconnus": ", ".join(u["token"] for u in _lr["unrecognized"]),
                        "@ à éviter": ", ".join(_lr["at_warnings"]),
                    })
            if _bad_rows:
                st.warning(
                    f"⚠️ **{len(_bad_rows)} observation(s)** ont des codes non reconnus "
                    f"(ou un `@`). Corrige les notes iNat **avant** l'import pour éviter "
                    f"des trous (Espèce / Station / Substrat non liés)."
                )
                with st.expander(f"Voir le détail des codes à corriger ({len(_bad_rows)})"):
                    st.dataframe(pd.DataFrame(_bad_rows), use_container_width=True, hide_index=True)
                    st.caption("La liste complète des codes valides est dans « ℹ️ Aide & Codes ».")
            elif _total_ok:
                st.success(f"✅ Codes des notes iNat : tous reconnus ({_total_ok}).")
            # Aucun code utilisé → on reste silencieux (rien à vérifier).
        elif NOTION_TOKEN:
            _lc1, _lc2 = st.columns([3, 1])
            _lc1.caption("🔎 Vérification des codes désactivée (référentiels non chargés).")
            if _lc2.button("Activer la vérification"):
                with st.spinner("Chargement des référentiels…"):
                    st.session_state.enricher_maps = cached_build_lookup_maps(NOTION_TOKEN)
                st.rerun()

        # Filter Widgets
        col_date, col_hide, col_limit = st.columns([3, 1, 1])
        
        # Date Filter (Pills)
        selected_dates = col_date.pills(
            "Filtrer par date",
            options=all_dates,
            selection_mode="multi",
            default=[]
        )
        
        # Hide Imported
        hide_imported = col_hide.checkbox("Cacher importés", value=False)
        
        # Limit Filter
        # Default to "Tout" (Index 3) to show all fetched results immediately
        selected_limit = col_limit.selectbox("Afficher", options=limit_options, index=3)
        
        # Apply Filters
        df_filtered = df_main.copy()
        if selected_dates:
            df_filtered = df_filtered[df_filtered['Date'].isin(selected_dates)]
        
        if hide_imported:
            df_filtered = df_filtered[df_filtered['_is_new']]
        
        # Slice for Display (Limit)
        if selected_limit != "Tout":
             df_display = df_filtered.head(int(selected_limit))
        else:
             df_display = df_filtered
    
        # Update Stats Display
        total_available = st.session_state.get('total_results_count', '?')
        
        # Calculate Selection stats on VISIBLE rows
        selection_count = df_display['Import?'].sum()
        visible_count = len(df_display)
        
        # Styled display
        c_stats.markdown(
            f"""
            <div style="display: flex; gap: 15px; font-size: 0.9em; align-items: center;">
                <div>📥 <b>Extrait:</b> {len(df_main)} / {total_available} (Total)</div>
                <div>👁️ <b>Affiché:</b> {visible_count}</div>
                <div style="color: {'green' if selection_count > 0 else 'red'};">
                    ✅ <b>Sélectionné (Import):</b> {selection_count} / {visible_count}
                </div>
            </div>
            """, 
            unsafe_allow_html=True
        )
    
        # 2. BULK ACTIONS
        col_bulk_l, col_bulk_r = st.columns([1, 1])
        if col_bulk_l.button("✅ Tout cocher (Visible)", help="Coche 'Importer' pour toutes les lignes affichées"):
            # Update Master DF based on Visible Indices
            visible_indices = df_display.index
            st.session_state.main_import_df.loc[visible_indices, "Import?"] = True
            st.session_state.editor_key_version = st.session_state.get('editor_key_version', 0) + 1
            st.rerun(scope="fragment")
            
        if col_bulk_r.button("🚫 Tout décocher (Visible)", help="Décoche 'Importer' pour toutes les lignes affichées"):
            visible_indices = df_display.index
            st.session_state.main_import_df.loc[visible_indices, "Import?"] = False
            st.session_state.editor_key_version = st.session_state.get('editor_key_version', 0) + 1
            st.rerun(scope="fragment")
    
        # --- MAGIC BUTTON (Unified) ---
        col_magic, col_space = st.columns([1, 2])
        if col_magic.button("🪄 Générer les numéros", help="Remplit 'No° Fongarium' pour les lignes cochées 'Collection' (visible uniquement)"):
             # 1. SYNC STATE FIRST (Capture pending edits from widget before action)
             current_key = f"main_editor_{st.session_state.get('editor_key_version', 0)}"
             editor_state = st.session_state.get(current_key, {})
             edited_rows = editor_state.get("edited_rows", {})
             print(f"[DEBUG] Magic button — edited_rows: {edited_rows}")

             # Apply edits (Collection checkbox mainly) BEFORE logic
             # CRITICAL: If we filter, 0-based index in editor refers to 0-th row of df_display.
             # We must map 0 -> df_display.index[0].
             
             user_info = st.session_state.get('user_info', {})
             prefix = user_info.get("fongarium_prefix")
             
             # Fallback Sync: Manually apply edits just in case callback missed
             # This handles cases where on_change didn't fire or view indices were stale
             for row_idx_str, changes in edited_rows.items():
                  try:
                      row_pos = int(row_idx_str)
                      if row_pos < len(df_display):
                          real_index = df_display.index[row_pos]
                          for col, val in changes.items():
                              st.session_state.main_import_df.at[real_index, col] = val
                  except Exception as e:
                      pass
    
             # DEBUG: Check count
             count_coll = st.session_state.main_import_df.loc[df_display.index, "Collection"].sum()
             # st.write(f"DEBUG: 'Collection' checked count: {count_coll}")
             
             if count_coll == 0:
                 st.warning("Aucune ligne cochée 'Collection'. Veuillez cocher la case Collection.")
    
             # Check how many are collected
             # count_coll = st.session_state.main_import_df.loc[df_display.index, "Collection"].sum()
             # st.write(f"Collection Count in Scope: {count_coll}")
             if not prefix: 
                 st.error("Configurez votre préfixe dans 'Mon Profil' !")
             else:
                with st.spinner("Calcul..."):
                     fong_read_ok = True
                     try:
                         last_f, next_start = get_last_fongarium_number_v2(NOTION_TOKEN, DATABASE_ID, st.session_state.username, prefix, floor=int((st.session_state.get("user_info") or {}).get("fongarium_start") or 0))
                     except Exception as e:
                         fong_read_ok = False
                         print(f"[fongarium] import: échec lecture Notion (user={st.session_state.username!r}, prefix={prefix!r}): {e}")
                         # Pas de st.stop() : dans ce fragment, il effaçait aussi le tableau
                         # des observations affiché plus bas. On refuse seulement d'attribuer.
                         st.error("Lecture Notion du dernier n° de fongarium impossible pour l'instant — réessaie dans un moment (aucun numéro attribué, pour éviter un doublon).")

                if fong_read_ok:
                     if not next_start:
                         next_start = f"{prefix}0001"
                     
                     import re
                     match = re.search(r"(\d+)$", next_start)
                     if match:
                         current_num = int(match.group(1))
                         num_len = len(match.group(1))
                         current_prefix = next_start[:match.start()]
                     else:
                         current_num = 1
                         num_len = 4
                         current_prefix = prefix
    
                     processed_count = 0
                     # Iterate on visible indices
                     target_indices = df_display.index
                     
                     for idx in target_indices:
                         row = st.session_state.main_import_df.loc[idx]
                         if row["Collection"] and not row["No° Fongarium"]:
                             code = f"{current_prefix}{current_num:0{num_len}d}"
                             st.session_state.main_import_df.at[idx, "No° Fongarium"] = code
                             current_num += 1
                             processed_count += 1
                     
                     st.success(f"{processed_count} numéros générés !")
                     st.session_state.editor_key_version = st.session_state.get('editor_key_version', 0) + 1
                     st.rerun(scope="fragment")
    
        # --- BULK IDENTIFICATEUR PICKER ---
        # Permet d'appliquer en masse un identificateur à toutes les obs cochées Import?
        # Économise du clic-par-clic post-import dans Notion.
        st.markdown("##### 🧑‍🔬 Identificateur")
        myco_list_for_picker = get_notion_mycologists() or []
        col_ident_pick, col_ident_btn = st.columns([3, 1])
        with col_ident_pick:
            bulk_ident = st.selectbox(
                "Choisir un mycologue à appliquer aux observations cochées (Import?)",
                options=[""] + myco_list_for_picker,
                key="bulk_ident_select",
            )
        with col_ident_btn:
            st.markdown("&nbsp;", unsafe_allow_html=True)  # vertical alignment
            if st.button("Appliquer", key="bulk_ident_apply", use_container_width=True):
                if bulk_ident:
                    sync_editor_changes()
                    mask = st.session_state.main_import_df["Import?"].eq(True).fillna(False)
                    n_updated = int(mask.sum())
                    if n_updated > 0:
                        st.session_state.main_import_df.loc[mask, "Identificateur"] = bulk_ident
                        st.session_state.editor_key_version = st.session_state.get("editor_key_version", 0) + 1
                        st.success(f"✅ « {bulk_ident} » appliqué à {n_updated} observation(s).")
                        st.rerun(scope="fragment")
                    else:
                        st.warning("Aucune observation cochée Import? — coche-en d'abord.")
                else:
                    st.info("Sélectionne un mycologue dans la liste avant d'appliquer.")
        st.caption(
            "Tu peux aussi taper un nom libre directement dans la colonne Identificateur "
            "du tableau ci-dessous, ligne par ligne."
        )

        # --- BOUTON RESTAURER DESCRIPTIONS ---
        # Permet de récupérer la description originale iNat pour les obs où l'utilisateur
        # a effacé / modifié par erreur. Lit depuis st.session_state.search_results (cache
        # iNat de la dernière recherche), pas depuis Notion.
        st.markdown("##### 📝 Description")
        col_restore_lbl, col_restore_btn = st.columns([3, 1])
        with col_restore_lbl:
            st.caption(
                "La colonne Description est éditable directement dans le tableau ci-dessous — "
                "ajoute ou corrige tes codes (*FSL01, #BOJ, !MIX, $BOM, #coll, etc.) avant l'import. "
                "Le bouton ci-contre restaure le contenu original iNat pour toutes les obs cochées Import?."
            )
        with col_restore_btn:
            st.markdown("&nbsp;", unsafe_allow_html=True)
            if st.button("Restaurer depuis iNat", key="restore_descriptions", use_container_width=True):
                sync_editor_changes()
                inat_by_id = {str(o.get("id")): o for o in (st.session_state.get("search_results") or [])}
                df = st.session_state.main_import_df
                mask = df["Import?"].eq(True).fillna(False)
                n_restored = 0
                for idx in df.index[mask]:
                    obs_id_str = str(df.at[idx, "ID"])
                    inat_obs = inat_by_id.get(obs_id_str)
                    if inat_obs is None:
                        continue
                    original_desc = inat_obs.get("description") or ""
                    if df.at[idx, "Description"] != original_desc:
                        df.at[idx, "Description"] = original_desc
                        n_restored += 1
                if n_restored > 0:
                    st.session_state.editor_key_version = st.session_state.get("editor_key_version", 0) + 1
                    st.success(f"✅ Description restaurée pour {n_restored} observation(s) cochée(s).")
                    st.rerun(scope="fragment")
                elif not mask.any():
                    st.warning("Aucune observation cochée Import? — coche-en d'abord.")
                else:
                    st.info("Toutes les descriptions des obs cochées sont déjà identiques à iNat.")

        # --- AJOUT EN LOT — DESCRIPTION ---
        # Permet d'ajouter un code (station, taxon, habitat…) en tête ou en fin
        # de la description de toutes les observations cochées Import? en une seule action.
        st.markdown("##### 🏷️ Ajout en lot — Description")
        col_bulk_desc, col_bulk_pre, col_bulk_app = st.columns([3, 1, 1])
        with col_bulk_desc:
            bulk_desc_token = st.text_input(
                "Code ou texte à ajouter aux obs cochées (Import?)",
                placeholder="ex: *FSL01  #BOJ  !MIX  $BOM  #coll …",
                key="bulk_desc_token_input",
            )
        with col_bulk_pre:
            st.markdown("&nbsp;", unsafe_allow_html=True)
            if st.button("⬆ En tête", key="bulk_desc_prepend", use_container_width=True):
                token = (bulk_desc_token or "").strip()
                if token:
                    sync_editor_changes()
                    mask = st.session_state.main_import_df["Import?"].eq(True).fillna(False)
                    n = int(mask.sum())
                    if n > 0:
                        def _prepend_desc(val, _tok=token):
                            s = val if isinstance(val, str) else ""
                            return (_tok + " " + s).strip() if s else _tok
                        st.session_state.main_import_df.loc[mask, "Description"] = (
                            st.session_state.main_import_df.loc[mask, "Description"].apply(_prepend_desc)
                        )
                        st.session_state.editor_key_version = st.session_state.get("editor_key_version", 0) + 1
                        st.success(f"✅ « {token} » ajouté en tête de {n} observation(s).")
                        st.rerun()
                    else:
                        st.warning("Aucune observation cochée Import? — coche-en d'abord.")
                else:
                    st.info("Saisis un code avant d'appliquer.")
        with col_bulk_app:
            st.markdown("&nbsp;", unsafe_allow_html=True)
            if st.button("⬇ En fin", key="bulk_desc_append", use_container_width=True):
                token = (bulk_desc_token or "").strip()
                if token:
                    sync_editor_changes()
                    mask = st.session_state.main_import_df["Import?"].eq(True).fillna(False)
                    n = int(mask.sum())
                    if n > 0:
                        def _append_desc(val, _tok=token):
                            s = val if isinstance(val, str) else ""
                            return (s + " " + _tok).strip() if s else _tok
                        st.session_state.main_import_df.loc[mask, "Description"] = (
                            st.session_state.main_import_df.loc[mask, "Description"].apply(_append_desc)
                        )
                        st.session_state.editor_key_version = st.session_state.get("editor_key_version", 0) + 1
                        st.success(f"✅ « {token} » ajouté en fin de {n} observation(s).")
                        st.rerun()
                    else:
                        st.warning("Aucune observation cochée Import? — coche-en d'abord.")
                else:
                    st.info("Saisis un code avant d'appliquer.")
        st.caption(
            "S'applique à toutes les obs cochées Import? — y compris celles masquées par les filtres de date / limite."
        )

        # --- DATA EDITOR ---
        if 'editor_key_version' not in st.session_state: st.session_state.editor_key_version = 0
        
        # We must reset the dataframe to be displayed to reflect updates from buttons/generations
        # Re-calc df_display from fresh master state
        df_filtered_fresh = st.session_state.main_import_df.copy()
        if selected_dates:
             df_filtered_fresh = df_filtered_fresh[df_filtered_fresh['Date'].isin(selected_dates)]
        if hide_imported:
             df_filtered_fresh = df_filtered_fresh[df_filtered_fresh['_is_new']]
        if selected_limit != "Tout":
             df_display_fresh = df_filtered_fresh.head(int(selected_limit))
        else:
             df_display_fresh = df_filtered_fresh
             
        # Store indices for callback to reference
        st.session_state.current_view_indices = df_display_fresh.index
             
        edited_df = st.data_editor(
            df_display_fresh,
            key=f"main_editor_{st.session_state.editor_key_version}",
            on_change=sync_editor_changes,
            use_container_width=True,
            hide_index=True,
            column_config={
                "Import?": st.column_config.CheckboxColumn("Importer?", width="small", default=True),
                "Déjà importé": st.column_config.TextColumn("Statut", disabled=True, width="small"),
                "_is_new": None, # Hide technical column
                "ID": st.column_config.TextColumn("ID", disabled=True, width="small"),
                "Taxon": st.column_config.TextColumn("Taxon", disabled=True),
                "Date": st.column_config.TextColumn("Date", disabled=True, width="small"),
                "Lieu": st.column_config.TextColumn("Lieu", disabled=True),
                "Mycologue": st.column_config.TextColumn("User", disabled=True, width="medium"),
                "Tags": st.column_config.TextColumn("Tags", disabled=True, width="medium"),
                "GPS": st.column_config.TextColumn("GPS", disabled=True, width="medium"),
                "Description": st.column_config.TextColumn(
                    "Description",
                    width="large",
                    help=(
                        "Description iNat (copie du champ Notes). Éditable : tu peux ajouter "
                        "ou corriger les codes (*FSL01, #BOJ, !MIX, $BOM, #coll, etc.) "
                        "juste avant l'import sans modifier l'obs côté iNat. "
                        "Bouton « Restaurer depuis iNat » si tu as effacé par erreur."
                    ),
                ),
                "Collection": st.column_config.CheckboxColumn("Collection?", default=False, width="small"),
                "No° Fongarium": st.column_config.TextColumn("No° Fongarium", width="medium"),
                "Identificateur": st.column_config.TextColumn(
                    "Identificateur",
                    width="medium",
                    help=(
                        "Mycologue ayant confirmé l'identification. Tape librement OU "
                        "applique en masse via le sélecteur juste au-dessus du tableau."
                    ),
                ),
                "Lien": st.column_config.LinkColumn("Lien", display_text="Ouvrir", width="small")
            },
            disabled=["ID", "Taxon", "Date", "Lieu", "Mycologue", "Tags", "GPS", "Lien", "Déjà importé"]
        )
        
        # CRITICAL: SYNC EDITS BACK TO MASTER
        # `edited_df` contains the state of the editor. 
        # Because we are filtering, `edited_df` is a subset. 
        # We must update `main_import_df` using the indices from `edited_df`.
        # Since `df_display` preserved the original indices, `edited_df` (which is returned by data_editor) 
        # SHOULD preserve them IF we don't mess it up. 
        # Wait, `edited_df` is a Pandas DataFrame returning the data in the editor.
        # If the input had an index, the output HAS THE SAME INDEX.
        # So we can just use `update`.
        
    
    
        # --- IMPORT BUTTON ---
        col_dup, col_imp = st.columns([1, 1])
        
        # We need to map `main_import_df` (Master) where Import?=True for the final action
        if col_imp.button("📤 Importer vers Notion", type="primary"):
            sync_editor_changes()
            # Filter Master, not just visible
            master_df = st.session_state.main_import_df
            to_import_df = master_df[master_df["Import?"].eq(True).fillna(False)]
            
            if to_import_df.empty:
                st.warning("Aucune observation cochée pour l'import.")
            elif NOTION_TOKEN and DATABASE_ID:
                # Resolve Notion Fongarium Column Name (Dynamic)
                import_props_schema = st.session_state.get('props_schema', {})
                
                fong_col_imp_name = "No° fongarium"
                
                if import_props_schema:
                    fong_candidates = ["No° fongarium", "No fongarium", "Numéro fongarium", "Code fongarium"]
                    found = False
                    for cand in fong_candidates:
                        if cand in import_props_schema:
                            fong_col_imp_name = cand
                            found = True
                            break
                    
                    if not found:
                         fong_col_imp_name = next((k for k,v in import_props_schema.items() if "fongarium" in k.lower() and v["type"] not in ["checkbox", "formula"]), "No° fongarium")
                
                progress_bar = st.progress(0)
                status_text = st.empty()
                
                # Map back to full objects for details not in table (like Photos, Desc, raw Coords)
                # We assume search_results is still available and parallel.
                # Ideally we should have stored everything in DF, but Objects/Lists in DF are tricky in Editor.
                # So looking up by ID in search_results is safer.
                obs_map = {str(obs['id']): obs for obs in st.session_state.search_results}
                
                # Containers for logs
                success_log = []
                error_log = []
                retenues = []        # les récoltes pour lesquelles rien n'a été créé (garde_fou.Verdict)
                
                # --- WORKER FUNCTION FOR MULTI-THREADING ---
                def import_worker(row, obs_obj, current_inat, real_name_notion, fmt_db_id, db_props_schema, notion_instance, fong_col_name, garde, voisines, enricher_maps=None, session=None, current_user_portail_page_id=None, noms_observateur=()):
                    """
                    Import a single iNaturalist observation into the configured Notion database as a new page.

                    Parameters:
                        row (Mapping): A row from the import dataframe containing at least "Taxon", "ID", and "No° Fongarium".
                        obs_obj (Mapping): The full iNaturalist observation object used to populate Notion properties (user, dates, photos, location, description, uri, tags, etc.).
                        current_inat (str | None): Current iNaturalist username for the authenticated user; used to map to a Notion display name when matching the observation's user.
                        real_name_notion (str | None): The display name to set in the Notion "Mycologue" select property when current_inat matches the observation's user.
                        fmt_db_id (str): Notion database ID where the new page will be created.
                        db_props_schema (dict): Notion database properties schema for dynamic key detection.
                        notion_instance (Client): Authenticated Notion Client instance.
                        fong_col_name (str): The name of the Notion property for Fongarium code.
                        garde (garde_fou.GardeFou): Checks, live and right before the creation, that the harvest has no page yet.
                        voisines (dates_recolte.Voisines): The dates of the observations loaded on screen, to judge the date of this one.
                        noms_observateur (Iterable[str]): The observer's names in the "Portail du mycologue" (full name, alias).
                        current_user_portail_page_id (str | None): Notion page ID of the current user's "Portail du mycologue" entry. When the observation's iNat user matches the current Streamlit user, this is used to populate the "Mycologue (relation)" column.

                    Returns:
                        tuple:
                            - success (dict | None): If successful, a dict with keys "name" (scientific name), "id" (iNaturalist observation id), "url" (Notion page url) and "sans_espece" (why the "Espèce" relation stayed empty, cf. enricher.decrire_recherche; empty dict when it is set); otherwise None.
                            - error_or_warning (str | None): If the import failed, an error message; if the import succeeded but QR code update failed, a warning message; otherwise None.
                            - retenue (garde_fou.Verdict | None): Why nothing was created (page already there, doubt, or Notion did not answer); otherwise None.

                    Side effects:
                        - Creates a new page in Notion with mapped properties, optional photo children blocks, and attempts to update QR code file properties.
                    """
                    sci_name = row["Taxon"]
                    obs_id = str(row["ID"])
                    _t_worker_start = time.time()
                    warnings_obs = []

                    # --- DOUBLE SECURITY ---
                    if not row.get("_is_new", True):
                        return None, "⚠️ Importation ignorée (déjà présent sur Notion)", None
                    
                    try:
                        # --- DATA EXTRACTION & MAPPING ---
                        inat_login = obs_obj.get('user', {}).get('login') or "Inconnu"
                        user_name = inat_login
                        is_self_import = bool(current_inat) and inat_login.lower() == current_inat.lower()
                        if is_self_import:
                            if real_name_notion:
                                user_name = real_name_notion

                        observed_on = obs_obj.get('time_observed_at')
                        if not observed_on:
                            obs_date_raw = obs_obj.get('observed_on')
                            if obs_date_raw:
                                date_iso = obs_date_raw.isoformat() if hasattr(obs_date_raw, 'isoformat') else str(obs_date_raw)
                            else:
                                date_iso = None
                        else:
                            date_iso = observed_on.isoformat()
                        
                        obs_url = obs_obj.get('uri')
                        tags = obs_obj.get('tags', []) 
                        tag_string = ""
                        if tags:
                            extracted_tags = []
                            for t in tags:
                                if isinstance(t, dict): extracted_tags.append(t.get('tag', ''))
                                elif isinstance(t, str): extracted_tags.append(t)
                                else: extracted_tags.append(str(t))
                            tag_string = ", ".join(filter(None, extracted_tags))

                        fong_code = row["No° Fongarium"]
                        photos = obs_obj.get('photos', [])
                        photo_files_payload = []
                        for p in photos:
                            photo_files_payload.append({
                                "name": f"iNat {p['id']}",
                                "type": "external",
                                "external": {"url": p['url'].replace("square", "original")}
                            })

                        children = []
                        if photos:
                            children.append({"object": "block", "type": "heading_3", "heading_3": {"rich_text": [{"text": {"content": "Galerie Photo"}}]}})
                            for p in photos:
                                children.append({
                                    "object": "block", 
                                    "type": "image", 
                                    "image": {"type": "external", "external": {"url": p['url'].replace("square", "large")}}
                                })

                        # Construct Props
                        props = {
                            "Titre": {"title": [{"text": {"content": sci_name}}]}
                        }
                        if date_iso: props["Date"] = {"date": {"start": date_iso}}
                        if user_name: props["Mycologue"] = {"select": {"name": user_name}}
                        # Mycologue (relation) — uniquement pour self-import et si page_id configuré
                        if is_self_import and current_user_portail_page_id:
                            # Détecter dynamiquement le nom exact dans le schéma de la BD.
                            # Si aucune colonne relation Mycologue n'existe, on skip plutôt
                            # que de défauter sur un nom hardcodé qui ferait rejeter la page
                            # par Notion (400 "is not a property that exists").
                            relation_key = next(
                                (k for k, v in db_props_schema.items()
                                 if "mycologue" in k.lower() and "relation" in k.lower() and v.get("type") == "relation"),
                                None,
                            )
                            if relation_key:
                                props[relation_key] = {"relation": [{"id": current_user_portail_page_id}]}

                        # Identificateur (select) — alimenté par le sélecteur bulk ou la colonne éditable.
                        # Détection dynamique du nom exact pour gérer les variantes de casse.
                        ident_value = (row.get("Identificateur") or "").strip()
                        if ident_value:
                            ident_key = next(
                                (k for k, v in db_props_schema.items()
                                 if k.lower() == "identificateur" and v.get("type") == "select"),
                                None,
                            )
                            if ident_key:
                                props[ident_key] = {"select": {"name": ident_value}}

                        # État d'identification (status) — auto-détecté depuis le nom scientifique.
                        # Évite à l'utilisateur de cliquer manuellement après chaque import.
                        etat_value = auto_etat_identification(sci_name)
                        if etat_value:
                            etat_key = next(
                                (k for k, v in db_props_schema.items()
                                 if "identification" in k.lower() and "tat" in k.lower() and v.get("type") == "status"),
                                None,
                            )
                            if etat_key:
                                props[etat_key] = {"status": {"name": etat_value}}

                        if obs_url: props["URL Inaturalist"] = {"url": obs_url}
                        if photo_files_payload: props["Photo macro"] = {"files": photo_files_payload}
                        
                        if fong_code:
                            props[fong_col_name] = {"rich_text": [{"text": {"content": str(fong_code)}}]}
                        elif tag_string:
                            props[fong_col_name] = {"rich_text": [{"text": {"content": tag_string}}]}
                            
                        # Set Fongarium checkbox if Collection is selected
                        if row.get("Collection"):
                            fong_checkbox_key = next((k for k, v in db_props_schema.items() if "fongarium" in k.lower() and v["type"] == "checkbox"), None)
                            
                            # Fallback if the user named it exactly 'Fongarium'
                            if not fong_checkbox_key and "Fongarium" in db_props_schema:
                                fong_checkbox_key = "Fongarium"
                            
                            if fong_checkbox_key:
                                if db_props_schema.get(fong_checkbox_key, {}).get("type") == "checkbox":
                                    props[fong_checkbox_key] = {"checkbox": True}
                                else:
                                    print(f"Warning: Property '{fong_checkbox_key}' found but is not a checkbox type.")
                        
                        # iNat Taxon ID
                        inat_taxon_id = (obs_obj.get("taxon") or {}).get("id")
                        if inat_taxon_id:
                            taxon_id_key = next((k for k, v in db_props_schema.items() if "taxon" in k.lower() and "id" in k.lower() and v["type"] == "number"), None)
                            if not taxon_id_key and "Inat Taxon ID" in db_props_schema:
                                taxon_id_key = "Inat Taxon ID"
                            
                            if taxon_id_key:
                                props[taxon_id_key] = {"number": int(inat_taxon_id)}

                        # Description : la version éditée dans le tableau prime — permet d'ajouter
                        # ou corriger les codes (*FSL01, #BOJ, !MIX, $BOM, etc.) juste avant l'import
                        # sans devoir modifier l'obs côté iNat. Si l'utilisateur a effacé volontairement,
                        # on respecte (utiliser le bouton « Restaurer depuis iNat » pour récupérer).
                        description = (row.get("Description") or "").strip()
                        if description:
                            props["Description rapide"] = {"rich_text": [{"text": {"content": description[:2000]}}]}
                        
                        place_guess = obs_obj.get('place_guess', '')
                        if place_guess: props["Repère"] = {"rich_text": [{"text": {"content": place_guess}}]}
                        
                        coords = obs_obj.get('location')
                        if coords:
                            try:
                                lat_val = None
                                lng_val = None
                                if isinstance(coords, str):
                                    parts = coords.split(',')
                                    if len(parts) >= 2:
                                        lat_val = parts[0].strip()
                                        lng_val = parts[1].strip()
                                elif isinstance(coords, list) and len(coords) >= 2:
                                    lat_val = str(coords[0])
                                    lng_val = str(coords[1])
                                
                                if lat_val and lng_val:
                                    lat_key = "Latitude (sexadécimal)"
                                    if lat_key not in db_props_schema:
                                        lat_key = next((k for k in db_props_schema if "lat" in k.lower() and "re" not in k.lower()), "Latitude")
                                        
                                    lng_key = "Longitude (sexadécimal)"
                                    if lng_key not in db_props_schema:
                                        lng_key = next((k for k in db_props_schema if "long" in k.lower()), "Longitude")

                                    if lat_key in db_props_schema:
                                        if db_props_schema[lat_key]["type"] == "number":
                                            props[lat_key] = {"number": float(lat_val)}
                                        else:
                                            props[lat_key] = {"rich_text": [{"text": {"content": str(lat_val)}}]}
                                    else:
                                        props["Latitude (sexadécimal)"] = {"rich_text": [{"text": {"content": str(lat_val)}}]}

                                    if lng_key in db_props_schema:
                                        if db_props_schema[lng_key]["type"] == "number":
                                            props[lng_key] = {"number": float(lng_val)}
                                        else:
                                            props[lng_key] = {"rich_text": [{"text": {"content": str(lng_val)}}]}
                                    else:
                                        props["Longitude (sexadécimal)"] = {"rich_text": [{"text": {"content": str(lng_val)}}]}

                            except Exception as coord_err:
                                print(f"Coord parse warning for {obs_id}: {coord_err}")

                        # --- QUALITE DES COORDONNEES (2026-09-13) ---
                        # La provenance n'est pas la qualite : « ca vient d'iNaturalist » ne
                        # prouve pas un releve de terrain. On signe le point avec le rayon
                        # que l'observation porte deja. Ce bloc etait le seul angle mort de
                        # ce fichier — la voie Flickr fait deja ce raisonnement
                        # (_is_gps_suspect dans flickr_fetcher.py).
                        try:
                            from qualite_coordonnees import proprietes_notion
                            props.update(proprietes_notion(obs_obj, db_props_schema))
                        except Exception as qc_err:
                            # Ne JAMAIS faire echouer un import pour une signature de
                            # qualite : la colonne reste vide, ce qui est honnete, et
                            # l'audit la rattrapera.
                            print(f"Qualite coord warning for {obs_id}: {qc_err}")

                        # --- SEND TO NOTION WITH RETRY ---
                        def call_notion_with_retry(func, **kwargs):
                            max_retries = 5
                            for attempt in range(max_retries):
                                try:
                                    return func(**kwargs)
                                except APIResponseError as e:
                                    # Status 429 is Rate Limit
                                    if e.status == 429:
                                        if attempt == max_retries - 1:
                                            raise e
                                        
                                        # Use Retry-After header if available, otherwise exponential backoff
                                        retry_after = e.headers.get("Retry-After")
                                        try:
                                            wait_time = float(retry_after) if retry_after else (2 ** attempt) + random.uniform(0, 1)
                                        except ValueError:
                                            wait_time = (2 ** attempt) + random.uniform(0, 1)
                                            
                                        time.sleep(wait_time)
                                    else:
                                        raise e
                                except Exception as e:
                                    # For broad network errors, we might still want a basic retry?
                                    # But let's follow the recommendation to check specifically for APIResponseError.
                                    raise e

                        # --- DATE DE RÉCOLTE : celle du texte passe avant celle d'iNaturalist (2026-12-30 : 279 dates fausses sur un seul compte) ---
                        quand = voisines.dater({**obs_obj, "description": description or obs_obj.get("description")})
                        if quand.corrigee:
                            props["Date"] = {"date": {"start": quand.jour.isoformat()} if quand.jour else None}
                            if (db_props_schema.get("Commentaire") or {}).get("type") == "rich_text":
                                props["Commentaire"] = {"rich_text": [{"text": {"content": dates_recolte.note(quand)}}]}

                        # --- GARDE-FOU : cette récolte a-t-elle déjà sa fiche ? (audit du 2026-12-29 : 681 fiches en double) ---
                        espece = enricher.chercher_espece(sci_name, enricher_maps, inat_taxon_id) if enricher_maps else None
                        recolte = garde_fou.depuis_inaturalist(
                            obs_obj, fong_code, description, noms=(*noms_observateur, user_name), options=garde.col.options,
                            especes=(espece.page_id, espece.fiche) if espece else (),
                        )
                        recolte = dataclasses.replace(recolte, jour=quand.jour)
                        with garde.passage(recolte) as verdict:
                            if verdict.statut == garde_fou.CREER and quand.doute:
                                verdict.statut, verdict.phrase = garde_fou.DATE_DOUTEUSE, quand.doute
                            if verdict.statut != garde_fou.CREER:
                                return None, None, verdict
                            _t_create_start = time.time()
                            new_page = call_notion_with_retry(
                                notion_instance.pages.create,
                                parent={"database_id": fmt_db_id, "type": "database_id"},
                                properties=props,
                                children=children
                            )
                            verdict.fiche_creee = enricher.lien_fiche(new_page["id"])
                        _t_create_elapsed = time.time() - _t_create_start
                        print(f"[TIMING] obs_id={obs_id} step=pages.create took={_t_create_elapsed:.2f}s")

                        p_url = new_page.get('url')
                        page_id = new_page.get('id')
                        
                        # QR Codes
                        if page_id:
                            qr_props = {}
                            # Detect keys dynamically
                            qr_notion_key = next((k for k in db_props_schema if "qr" in k.lower() and "notion" in k.lower()), "Code QR (Notion)")
                            qr_inat_key = next((k for k in db_props_schema if "qr" in k.lower() and "inat" in k.lower()), "Code QR (Inat)")

                            if p_url:
                                encoded_p_url = quote(p_url, safe='')
                                qr_api_url = f"https://api.qrserver.com/v1/create-qr-code/?size=200x200&data={encoded_p_url}"
                                qr_props[qr_notion_key] = {"files": [{"name": "notion_qr.png", "type": "external", "external": {"url": qr_api_url}}]}
                            
                            if obs_url:
                                encoded_obs_url = quote(obs_url, safe='')
                                inat_qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=200x200&data={encoded_obs_url}"
                                qr_props[qr_inat_key] = {"files": [{"name": "inat_qr.png", "type": "external", "external": {"url": inat_qr_url}}]}

                            if qr_props:
                                try:
                                    _t_qr_start = time.time()
                                    call_notion_with_retry(notion_instance.pages.update, page_id=page_id, properties=qr_props)
                                    _t_qr_elapsed = time.time() - _t_qr_start
                                    print(f"[TIMING] obs_id={obs_id} step=qr_codes_patch took={_t_qr_elapsed:.2f}s")
                                except Exception as qr_err:
                                    # Non bloquant : s'arrêter ici laissait l'espèce et la station vides sans le dire.
                                    warnings_obs.append(f"⚠️ Importation réussie mais échec de la mise à jour des QR Codes pour {sci_name} (ID: {obs_id}). Erreur : {qr_err!s}")

                        # --- ENRICHISSEMENT RELATIONS ---
                        sans_espece = {}
                        if not enricher_maps:
                            sans_espece = enricher.panne_espece(sci_name, "la Mycoliste ne s'est pas chargée, l'espèce n'a pas été cherchée")
                        elif page_id:
                            try:
                                inat_taxon_id = (obs_obj.get("taxon") or {}).get("id")
                                _t_enrich_start = time.time()
                                ok_enrich, msg_enrich = enricher.resolve_and_update_relations(
                                    page_id,
                                    sci_name,
                                    description or "",
                                    enricher_maps,
                                    NOTION_TOKEN,
                                    db_props_schema,
                                    taxon_id=inat_taxon_id,
                                    session=session,
                                    rapport=sans_espece,
                                )
                                _t_enrich_elapsed = time.time() - _t_enrich_start
                                print(f"[TIMING] obs_id={obs_id} step=enricher_relations took={_t_enrich_elapsed:.2f}s")
                                # Une espèce non reliée a sa propre liste (sans_espece) : ici, seulement les échecs d'écriture.
                                if not ok_enrich and "HTTP" in msg_enrich:
                                    warnings_obs.append(f"⚠️ Importation réussie mais enrichissement partiel pour {sci_name} (ID: {obs_id}) : {msg_enrich}")
                            except Exception as enrich_err:
                                # Log as a warning but don't fail the whole import for this observation
                                print(f"Erreur enrichissement pour {sci_name}: {enrich_err}")
                                warnings_obs.append(f"⚠️ Importation réussie mais échec de l'enrichissement taxonomique pour {sci_name} (ID: {obs_id}). Erreur : {enrich_err!s}")
                                sans_espece = sans_espece or enricher.panne_espece(sci_name, "l'enrichissement a échoué")

                        _t_worker_total = time.time() - _t_worker_start
                        print(f"[TIMING] obs_id={obs_id} step=WORKER_TOTAL took={_t_worker_total:.2f}s")
                        return ({"name": sci_name, "id": obs_id, "url": p_url, "sans_espece": sans_espece, "date": dates_recolte.note(quand)},
                                " · ".join(warnings_obs) or None, None)

                    except Exception as e:
                        _t_worker_total = time.time() - _t_worker_start
                        print(f"[TIMING] obs_id={obs_id} step=WORKER_TOTAL took={_t_worker_total:.2f}s status=ERROR")
                        return (None, f"{sci_name} (ID: {obs_id}) : {e!s}", None)

                # --- CHARGEMENT DES MAPS D'ENRICHISSEMENT (Cache 1h) ---
                if NOTION_TOKEN:
                    _t_maps_start = time.time()
                    st.session_state.enricher_maps = cached_build_lookup_maps(NOTION_TOKEN)
                    _t_maps_elapsed = time.time() - _t_maps_start
                    _cache_status = "HIT" if _t_maps_elapsed < 0.5 else "MISS"
                    print(f"[TIMING] cached_build_lookup_maps took={_t_maps_elapsed:.2f}s cache_{_cache_status}")
                    errs = st.session_state.enricher_maps.get("_errors", [])
                    if errs:
                        st.warning(f"⚠️ Référentiels partiellement chargés : {', '.join(errs)}")

                # --- EXECUTION WITH THREADPOOL ---
                futures = []

                current_inat_val = st.session_state.get('inat_username', "")
                real_name_val = st.session_state.get('username', "")
                current_portail_page_id = (st.session_state.get('user_info') or {}).get('notion_portail_page_id')

                # Filet de sécurité : ne pas importer si le user n'a pas configuré sa page Portail.
                # En théorie le portail_setup_gate() bloque déjà l'accès — c'est une double protection.
                if not current_portail_page_id:
                    st.error(
                        "Tu n'as pas encore lié ta page Portail du mycologue. "
                        "Va dans ton profil pour la configurer avant d'importer."
                    )
                    st.stop()

                # Pre-calculate formatted Database ID once
                formatted_db_id = _format_notion_db_id(DATABASE_ID)
                if not formatted_db_id:
                    st.error(
                        "⚠️ Configuration Notion indisponible (DATABASE_ID non chargé). "
                        "Rafraîchis la page complètement (Ctrl+Shift+R) et réessaie. "
                        "Si le problème persiste, contacte Mathias."
                    )
                    st.stop()

                garde = garde_fou.GardeFou(
                    NOTION_TOKEN, formatted_db_id, import_props_schema or fetch_notion_schema(NOTION_TOKEN, DATABASE_ID),
                    deja_vues=st.session_state.get("recoltes_vues"),
                )
                pages_du_portail = fetch_portail_pages(NOTION_TOKEN)
                voisines = dates_recolte.Voisines(obs_map.values(), st.session_state.get("dates_choisies"))

                with requests.Session() as s:
                    with ThreadPoolExecutor(max_workers=2) as executor:
                        for _, row in to_import_df.iterrows():
                            obs_id = str(row["ID"])
                            obs = obs_map.get(obs_id)
                            if not obs:
                                error_log.append(f"{row['Taxon']} (ID: {obs_id}) : Données iNat introuvables (obs_map)")
                                continue

                            futures.append(executor.submit(
                                import_worker, row, obs, current_inat_val, real_name_val,
                                formatted_db_id, import_props_schema, notion, fong_col_imp_name, garde, voisines,
                                st.session_state.enricher_maps, session=s,
                                current_user_portail_page_id=current_portail_page_id,
                                noms_observateur=garde_fou.noms_au_portail(obs, pages_du_portail),
                            ))

                        total_tasks = len(futures)
                        if total_tasks > 0:
                            for i, future in enumerate(as_completed(futures)):
                                try:
                                    success_item, error_msg, retenue = future.result()
                                    if success_item:
                                        success_log.append(success_item)
                                    if retenue:
                                        retenues.append(retenue)
                                    if error_msg:
                                        error_log.append(error_msg)
                                except Exception as fut_err:
                                    error_log.append(f"Erreur système durant l'import : {fut_err!s}")
                                
                                progress_bar.progress((i + 1) / total_tasks)
                                status_text.text(f"Traitement en cours... ({i+1}/{total_tasks})")
                        else:
                            progress_bar.progress(1.0)
                            status_text.text("Aucune observation valide à importer.")
                
                status_text.empty()
                st.session_state.recoltes_retenues = retenues      # montrées plus bas, hors du bouton : la liste reste à l'écran
                
                # --- FINAL REPORT ---
                if error_log:
                    st.error(f"⚠️ Terminé avec {len(error_log)} erreurs.")
                    with st.expander("Voir les erreurs"):
                        for err in error_log:
                            st.write(f"- {err}")
                
                if success_log:
                    # Les numéros viennent d'entrer dans Notion : le « dernier n° » mis en
                    # cache (10 min) est périmé. Sans ce vidage, un 2e lot généré dans la
                    # foulée repartirait de l'ancien dernier n° → doublons de fongarium.
                    get_last_fongarium_number_v2.clear()
                    st.success(f"✅ {len(success_log)} observations importées avec succès !")
                    with st.expander("📋 Voir la liste des imports réussis", expanded=True):
                        # Display as a clean Markdown list with links
                        for s in success_log:
                            url_md = f"[Ouvrir]({s['url']})" if s['url'] else "N/A"
                            st.markdown(f"- **{s['name']}** (ID: {s['id']}) — {url_md}")
                
                dates_du_texte = [s for s in success_log if s["date"]]
                if dates_du_texte:
                    st.info(f"📅 {len(dates_du_texte)} fiche(s) dont la date n'est pas celle d'iNaturalist.")
                    with st.expander("Voir ces fiches"):
                        st.markdown("\n".join(f"- [{enricher._md(s['name'])}]({s['url']}) · {s['date']}" for s in dates_du_texte))

                # Les fiches importées dont la case « Espèce » est restée vide : sans cette liste, personne ne le savait.
                sans_espece_log = [{**s["sans_espece"], "url": s["url"]} for s in success_log if s["sans_espece"]]
                if sans_espece_log:
                    st.warning(f"🍄 {len(sans_espece_log)} fiche(s) importée(s) avec la case « Espèce » vide.")
                    with st.expander("Voir ces fiches, et pourquoi", expanded=True):
                        st.markdown(enricher.markdown_sans_espece(sans_espece_log))

                if success_log and not error_log and not sans_espece_log and not retenues:
                    st.balloons()

        # --- RÉCOLTES RETENUES PAR LE GARDE-FOU AU DERNIER IMPORT ---
        retenues = st.session_state.get("recoltes_retenues")
        if retenues:
            st.warning(f"🔎 {len(retenues)} récolte(s) retenue(s) au dernier import : rien n'a été créé pour elles.")
            with st.expander("Voir ces récoltes, et pourquoi", expanded=True):
                st.markdown(garde_fou.bilan(retenues))
                a_trancher = {v.recolte.inat: v for v in retenues if v.fiches and not any(f["son_adresse"] for f in v.fiches)}
                if a_trancher:
                    choix = st.multiselect(
                        "Celles que tu as regardées et qui sont bien d'autres récoltes", list(a_trancher),
                        format_func=lambda i: f"{a_trancher[i].recolte.nom} ({i})",
                    )
                    if st.button("Ce sont d'autres récoltes", disabled=not choix):
                        vues = st.session_state.setdefault("recoltes_vues", {})
                        for i in choix:
                            vues.setdefault(i, set()).update(f["cle"] for f in a_trancher[i].fiches)
                        st.success("C'est noté. Clique de nouveau sur « Importer vers Notion » : elles seront créées.")
                a_dater = [v for v in retenues if v.statut == garde_fou.DATE_DOUTEUSE]
                if a_dater:
                    st.markdown("**Leur date de récolte** : corrige-la au besoin, puis coche. Une case vide crée la fiche sans date.")
                    lignes = pd.DataFrame([{"Garder": False, "Récolte": v.recolte.nom, "Date de récolte": v.recolte.jour, "Pourquoi": v.phrase,
                                            "Observation": v.recolte.url, "ID": v.recolte.inat} for v in a_dater])
                    lignes["Date de récolte"] = pd.to_datetime(lignes["Date de récolte"])
                    dites = st.data_editor(
                        lignes, hide_index=True, disabled=["Récolte", "Pourquoi", "Observation", "ID"],
                        key=f"dates_{hash(tuple(lignes['ID']))}",
                        column_config={"Garder": st.column_config.CheckboxColumn(width="small"),
                                       "Date de récolte": st.column_config.DateColumn(format="YYYY-MM-DD"),
                                       "Observation": st.column_config.LinkColumn(display_text="Ouvrir")},
                    )
                    if st.button("Garder ces dates", disabled=not dites["Garder"].any()):
                        st.session_state.setdefault("dates_choisies", {}).update(dates_recolte.choix(dites.to_dict("records")))
                        st.success("C'est noté. Clique de nouveau sur « Importer vers Notion » : elles seront créées avec ces dates.")

    # Appel du fragment — chaque action dans le tableau ne recharge que cette section,
    # ce qui préserve la position du scroll dans la page.
    _render_table_section()

    with tab5:
        st.header("🧹 Nettoyeur CSV pour Notion")
        st.markdown(
            "Cet outil permet de nettoyer les exports CSV provenant de Notion (ex: suppression des URLs dans les titres "
            "liés, formatage rigoureux) avant de les réimporter ailleurs ou de les utiliser dans d'autres outils."
        )

        uploaded_file = st.file_uploader("📥 Charger un fichier CSV (Export Notion)", type=["csv"])

        if uploaded_file is not None:
            with st.spinner("Analyse du fichier..."):
                df, error_msg = csv_cleaner.parse_csv(uploaded_file)
            
            if df is not None:
                st.success(f"Fichier chargé avec succès ! ({len(df)} lignes)")
                
                # Analyze artifacts
                analysis = csv_cleaner.analyze_dataframe(df)
                
                # Detect GPS
                lat_col, lng_col = csv_cleaner.detect_coordinate_columns(df)
                
                # Layout
                col_art, col_gps = st.columns(2)
                
                with col_art:
                    st.subheader("🕵️ Artefacts détectés")
                    if analysis["totalArtifacts"] > 0:
                        st.warning(f"{analysis['totalArtifacts']} artefacts (liens Notion cachés) trouvés.")
                        # Show which columns
                        cols_with_artifacts = [c for c in analysis["columns"] if c["artifactCount"] > 0]
                        for c in cols_with_artifacts:
                            with st.expander(f"Colonne : {c['columnName']} ({c['artifactCount']} artefacts)"):
                                st.write("**Exemples de nettoyage :**")
                                for i in range(len(c["samplesBefore"])):
                                    st.text(f"❌ {c['samplesBefore'][i]}\n✅ {c['samplesAfter'][i]}")
                    else:
                        st.info("Aucun artefact Notion détecté dans les cellules.")
                
                with col_gps:
                    st.subheader("🌍 Coordonnées GPS")
                    if lat_col and lng_col:
                        st.success(f"Colonnes détectées automatiquement :\n- Latitude: `{lat_col}`\n- Longitude: `{lng_col}`")
                    else:
                        st.info("Impossible de détecter automatiquement les colonnes Latitude/Longitude. Vérifiez que les valeurs sont valides.")
                
                st.divider()
                st.subheader("⚙️ Options de nettoyage et d'export")
                
                # Columns to clean
                cols_to_clean_options = [c["columnName"] for c in analysis["columns"] if c["artifactCount"] > 0]
                selected_cols_to_clean = st.multiselect(
                    "1. Colonnes à nettoyer (suppressions de liens Notion)", 
                    options=cols_to_clean_options,
                    default=cols_to_clean_options
                )
                
                # Reorder and select columns
                all_columns = df.columns.tolist()
                ordered_cols = st.multiselect(
                    "2. Réorganiser et/ou exclure des colonnes",
                    options=all_columns,
                    default=all_columns,
                    help="Modifiez l'ordre ou retirez les colonnes dont vous n'avez pas besoin."
                )
                
                # Rename the file
                file_name_input = st.text_input("3. Nom du fichier d'export", value="notion_cleaned_export.csv")
                if not file_name_input.endswith(".csv"):
                    file_name_input += ".csv"
                
                st.divider()
                st.subheader("🔍 Aperçu du résultat prêt à l'export")
                
                # Compute clean dataframe immediately
                cleaned_df = csv_cleaner.clean_dataframe(df, selected_cols_to_clean)
                
                # Apply column reordering/filtering based on the multiselect
                if ordered_cols:
                    # Defensive check: ensure the column actually exists
                    valid_cols = [c for c in ordered_cols if c in cleaned_df.columns]
                    cleaned_df = cleaned_df[valid_cols]
                
                st.dataframe(cleaned_df.head(10))
                
                # Generate CSV data
                csv_data = cleaned_df.to_csv(index=False, sep=";").encode('utf-8-sig')
                
                # The download button is rendered directly (outside of any st.button)
                st.download_button(
                    label="📥 Télécharger le CSV",
                    data=csv_data,
                    file_name=file_name_input,
                    mime="text/csv",
                    type="primary"
                )
            else:
                st.error(f"Erreur lors de la lecture du fichier CSV : {error_msg}")

    with tab6:
        st.header("🛠️ Maintenance & Réparation des relations")
        st.info(
            "**Note :** Le mapping des relations (Espèce, Station, Habitat) est déjà effectué automatiquement lors de l'importation classique. "
            "Cet outil est uniquement destiné à **réparer** ou **enrichir rétroactivement** des observations déjà présentes dans Notion."
        )
        st.markdown(
            "Il analyse les observations Notion et tente de lier les pages correspondantes dans les bases Mycoliste, Stations, Habitats et Substrats. "
            "Pour une fiche sans espèce, il part du nom et du numéro que l'observation porte **aujourd'hui** sur iNaturalist, puis du titre. "
            "Il relie seulement ce qui est certain, et te propose le reste : un ancien nom, un doute, un titre qui contredit iNaturalist."
        )

        if not NOTION_TOKEN:
            st.error("Token Notion non configuré.")
        else:
            # Chargement / rechargement des maps
            col_maps, col_reset = st.columns([3, 1])
            with col_maps:
                if st.session_state.enricher_maps:
                    maps = st.session_state.enricher_maps
                    n_species  = len(maps.get("species_map", {}))
                    n_stations = len(maps.get("station_map", {}))
                    n_habitats = len(maps.get("habitat_codes", {}))
                    n_substrats = len(maps.get("substrat_codes", {}))
                    st.success(
                        f"Référentiels chargés — "
                        f"{n_species} taxons · {n_stations} stations · "
                        f"{n_habitats} habitats · {n_substrats} substrats"
                    )
                else:
                    st.info("Référentiels non encore chargés (ils se chargent automatiquement au premier import).")

            with col_reset:
                if st.button("🔄 Forcer le rafraîchissement"):
                    cached_build_lookup_maps.clear()
                    st.session_state.enricher_maps = cached_build_lookup_maps(NOTION_TOKEN)
                    st.success("Référentiels rechargés !")
                    st.rerun()

            st.divider()

            # Options de résolution
            filter_unresolved = st.checkbox(
                "Traiter uniquement les observations sans relation Espèce",
                value=True,
                help="Décocher pour forcer la résolution sur toutes les observations (plus long)."
            )

            if st.button("▶️ Lancer la résolution", type="primary"):
                st.session_state.enricher_maps = cached_build_lookup_maps(NOTION_TOKEN)

                maps = st.session_state.enricher_maps
                props_schema = st.session_state.get("props_schema", {})

                progress_bar = st.progress(0)
                status_text  = st.empty()

                def _progress(current, total):
                    progress_bar.progress(current / total if total else 1)
                    status_text.text(f"Traitement… {current}/{total}")

                fmt_obs_id = _format_notion_db_id(DATABASE_ID)
                if not fmt_obs_id:
                    st.error(
                        "⚠️ Configuration Notion indisponible (DATABASE_ID non chargé). "
                        "Rafraîchis la page complètement (Ctrl+Shift+R) et réessaie."
                    )
                    st.stop()

                with st.spinner("Résolution en cours…"):
                    try:
                        result = enricher.batch_resolve(
                            NOTION_TOKEN,
                            fmt_obs_id,
                            maps,
                            db_props_schema=props_schema,
                            filter_unresolved=filter_unresolved,
                            progress_callback=_progress,
                        )
                    except Exception as e:
                        status_text.empty()
                        progress_bar.empty()
                        st.error(f"Une erreur fatale est survenue pendant la résolution: {e!s}")
                        # If processLogger is not defined here, we just use print
                        print(f"Fatal error in batch_resolve: {e!s}")
                        st.stop()

                status_text.empty()
                progress_bar.progress(1.0)

                st.success(
                    f"✅ {result['success']} observations enrichies sur {result['total']} traitées "
                    f"({result['skipped']} ignorées) · {result['reliees']} case(s) « Espèce » remplie(s)."
                )

                if result["sans_espece"]:
                    st.warning(f"🍄 {len(result['sans_espece'])} fiche(s) gardent la case « Espèce » vide.")
                    with st.expander("Voir ces fiches, et pourquoi"):
                        st.markdown(enricher.markdown_sans_espece(result["sans_espece"]))

                if result["errors"]:
                    with st.expander(f"⚠️ {len(result['errors'])} erreurs / non résolus"):
                        for err in result["errors"]:
                            st.write(f"- {err}")
