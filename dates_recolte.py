"""La date de récolte d'une observation iNaturalist, contrôlée avant de créer sa fiche (mesuré le 2026-12-30 sur trois comptes, 7 423 observations).

iNaturalist prend la date du fichier photo. Elle est fausse quand la photo a été retouchée, ou versée sans date : chez un même photographe, 279
récoltes sur 1 445 portent une autre date que celle qu'il a écrite dans son texte.

  1. La ligne « Date : 7 septembre 2019 » du texte passe avant iNaturalist (règle de Mathias, 2026-12-23).
  2. Au moindre doute, rien n'est créé et la récolte est montrée : le texte cite un autre jour sans dire que c'est celui de la récolte, ou la date
     est à plus de 20 jours de celles des numéros voisins du même collecteur.
  3. La date choisie à l'écran par un humain passe avant tout.

⚠️ Les zéros d'un numéro comptent : HL0076 (2008) et HL076 (2020) sont dans deux suites, elles ne se jugent pas l'une l'autre.
"""

from __future__ import annotations

import bisect
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from garde_fou import _decouper, _est_un_jour, _jour, _simple, depuis_inaturalist

LOIN = 20            # jours d'écart avec les numéros voisins (mesures : voir `Voisines`)
VOISINS = 3          # de chaque côté
PORTEE = 25          # numéros : plus loin, deux récoltes ne disent plus rien l'une de l'autre
REPRISE = 300        # jours : la dernière récolte d'une suite suit les autres, parfois après un hiver, jamais bien plus tard (0 vraie date sur 519)

_MOIS = {m: i for i, noms in enumerate((
    "janvier janv january jan", "fevrier fevr fev february feb", "mars march mar", "avril avr april apr", "mai may", "juin june jun", "juillet juil july jul",
    "aout august aug", "septembre sept september sep", "octobre oct october", "novembre nov november", "decembre dec december"), 1) for m in noms.split()}
_M = "|".join(sorted(_MOIS, key=len, reverse=True))
_RX_DATES = (                                                             # lues dans un texte sans accents ni majuscules
    re.compile(rf"\b(?P<j>\d{{1,2}})\s?(?:er|e)?[\s-]+(?P<m>{_M})\b\.?,?[\s-]*(?P<a>(?:19|20)\d\d)\b"),
    re.compile(rf"\b(?P<m>{_M})\b\.?\s+(?P<j>\d{{1,2}})(?:st|nd|rd|th|er)?,?\s+(?P<a>(?:19|20)\d\d)\b"),
    re.compile(r"\b(?P<a>(?:19|20)\d\d)\s?[-./]\s?(?P<m>\d{1,2})\s?[-./]\s?(?P<j>\d{1,2})\b"),
)
_RX_LIGNE = re.compile(r"^\W*date(?:\s+de\s+(?:la\s+)?(?:recolte|cueillette))?\s*:\s*(.+)$")
_RX_JOUR_MOIS = re.compile(rf"\b(\d{{1,2}})\s?(?:er|e)?[\s-]+({_M})\b|\b({_M})\b\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b")      # « 14 septembre », sans année
_RX_EN_CHIFFRES = re.compile(r"\b(\d{1,2})\s?[-./]\s?(\d{1,2})\s?[-./]\s?((?:19|20)\d\d)\b")      # « 05/06/2024 » : mai ou juin, on ne sait pas
# Une fois la date effacée de sa ligne (« ¦ »), ce qui reste et ressemble à un autre jour…
_RX_AUTRE_JOUR = re.compile(rf"\b(?:{_M})\b|\b(?:19|20)\d\d\b|\b\d{{1,2}}\s?[-./]\s?\d{{1,2}}\b")
# … ou qui en fait une plage ou un à-peu-près : « 22 et ¦ », « ¦ au 23 », « vers le ¦ », « ¦ ? »
_LIEN = r"(?:[-/&,;+]|(?:au|a|et|ou|puis|to|and|or)\b)?"
_RX_PAS_SUR = re.compile(rf"(?<!\d)\d{{1,2}}(?:er)?[\s(,;]*{_LIEN}[\s(]*(?:le\s+)?¦|¦[\s(,;]*{_LIEN}\s*(?:le\s+)?\d{{1,2}}(?:er)?\b(?!\s?[a-z°:%])"
                         r"|(?:~|\b(?:vers|environ|env\.?|circa|ca\.?|avant|apres))\s*(?:le\s*)?¦|\?")
# ce qui précède une date qui n'est pas celle d'une récolte : une identification, une séquence, une note, une référence
_RX_AUTRE = re.compile(r"(comment|mise? a jour|\bmaj\b|modifi|confirm|identifi|\bdet\b|determin|sequen|consult|publi|en date du|depuis|accessed|position|\bno\.? ?\d+,)[^|]{0,60}$")


@dataclass(frozen=True)
class Quand:
    jour: date | None = None          # la date à écrire dans la fiche
    photo: date | None = None         # celle d'iNaturalist
    source: str = "iNaturalist"       # ou « texte », ou « choisie »
    doute: str = ""                   # non vide : rien n'est créé, la récolte est montrée

    @property
    def corrigee(self) -> bool:
        return self.source != "iNaturalist" and self.jour != self.photo


def _dates(ligne: str) -> list[tuple[int, int, date]]:
    """Les dates complètes d'une ligne sans accents ni majuscules : (début, fin, date)."""
    trouvees = []
    for rx in _RX_DATES:
        for m in rx.finditer(ligne):
            try:
                trouvees.append((m.start(), m.end(), date(int(m["a"]), int(_MOIS.get(m["m"], m["m"])), int(m["j"]))))
            except ValueError:
                continue
    return sorted(set(trouvees))


def _jours_sans_annee(ligne: str) -> list[tuple[int, int, tuple[int, int]]]:
    """« 14 septembre » → (début, fin, (14, 9))."""
    return [(m.start(), m.end(), (int(m[1] or m[4]), _MOIS[m[2] or m[3]])) for m in _RX_JOUR_MOIS.finditer(ligne)]


def _effacer(ligne: str, dates) -> str:
    """La ligne sans ces dates, à la même longueur."""
    for debut, fin, _ in dates:
        ligne = ligne[:debut] + "¦" * (fin - debut) + ligne[fin:]
    return ligne


def _jour_unique(valeur: str, photo: date | None) -> date | None:
    """Le jour que donne la ligne « Date : ». Une plage ou une année absente se tranche seulement si la date d'iNaturalist y répond."""
    dates, complete = _dates(valeur), True
    if not dates and photo:
        dates, complete = [(a, b, photo if jm == (photo.day, photo.month) else jm) for a, b, jm in _jours_sans_annee(valeur)], False
    jours, reste = {j for _, _, j in dates}, _effacer(valeur, dates)
    if len(jours) != 1 or _RX_AUTRE_JOUR.search(reste):
        return None
    jour = jours.pop()
    return jour if jour == photo or complete and not _RX_PAS_SUR.search(reste) else None


def lire(obs: dict, choisies: dict | None = None) -> Quand:
    """La date de cette récolte, d'après elle seule. `choisies` : {numéro de l'observation: la date choisie par un humain, ou None pour « aucune »}."""
    photo, versee = _jour(obs.get("time_observed_at") or obs.get("observed_on")), _jour(obs.get("created_at"))
    if int(obs["id"]) in (choisies or {}):
        return Quand(choisies[int(obs["id"])], photo, "choisie")
    ecrites, libres, sans_annee, floue = set(), set(), set(), ""
    for brute in str(obs.get("description") or "").splitlines():
        ligne = re.sub("[\u2010-\u2015\u2212]", "-", _simple(brute))          # « 22–23 août » : tous les tirets sont le même
        if m := _RX_LIGNE.match(ligne):
            if jour := _jour_unique(m[1], photo):
                ecrites.add(jour)
            else:
                floue = f"sa ligne « {brute.strip()[:60]} » ne donne pas un jour unique"
        else:
            dates = _dates(ligne)
            libres |= {j for place, _, j in dates if not _RX_AUTRE.search(ligne[:place])}
            sans_annee |= {m.groups() for m in _RX_EN_CHIFFRES.finditer(ligne) if not _RX_AUTRE.search(ligne[:m.start()]) and not (
                photo and int(m[3]) == photo.year and {int(m[1]), int(m[2])} == {photo.day, photo.month})}
            sans_annee |= {jm for place, _, jm in _jours_sans_annee(_effacer(ligne, dates)) if not _RX_AUTRE.search(ligne[:place])}
    if floue or len(ecrites) > 1:
        return Quand(photo, photo, doute=floue or "son texte donne plusieurs dates de récolte")
    if ecrites:
        jour = ecrites.pop()
        if versee and (jour - versee).days > 1:
            return Quand(photo, photo, doute=f"son texte dit {jour}, après la mise en ligne ({versee})")
        if photo and (jour - photo).days > 1:
            return Quand(jour, photo, "texte", f"son texte dit {jour}, mais la photo est datée d'avant ({photo})")
        return Quand(jour, photo, "texte")
    if autres := libres - {photo}:
        cite = " et ".join(str(j) for j in sorted(autres)[:3])
        return Quand(min(autres) if len(libres) == 1 else photo, photo, "texte" if len(libres) == 1 else "iNaturalist",
                     f"son texte cite le {cite}, iNaturalist dit {photo or 'ne pas savoir'}")
    if photo and sans_annee - {(photo.day, photo.month)}:
        return Quand(photo, photo, doute=f"son texte cite un autre jour, sans l'année ou en chiffres ; iNaturalist dit {photo}")
    return Quand(photo, photo, doute="" if photo else "ni iNaturalist ni son texte ne donnent de date")


def _suite(obs: dict):
    """((collecteur, préfixe, nombre de chiffres), numéro) ; None si l'observation n'a pas un numéro de récolte unique."""
    codes = [c for c in depuis_inaturalist(obs).numeros.surs if not _est_un_jour(c)]
    if len(codes) != 1:
        return None
    prefixe, chiffres, _ = _decouper(codes[0])
    return ((obs.get("user") or {}).get("login"), prefixe, len(chiffres)), int(chiffres)


class Voisines:
    """Les dates des numéros voisins, parmi les observations chargées à l'écran. Avec trop peu de voisines, elles ne jugent pas.

    Une voisine datée du jour où elle a été versée ne témoigne que faute de mieux : c'est justement l'erreur qu'on cherche. Et une seule voisine
    loin des autres est écartée : sans cela, une fausse date en excuse une autre.

    Mesuré sur les 556 dates qu'une étiquette d'herbier confirme : 555 passent. Remplacées par le jour du versement : 477 vues sur 485, et les 8
    autres n'ont pas assez de voisines.

    La première et la dernière d'une suite n'ont de voisines que d'un côté : arriver après toutes les autres est normal pour la dernière."""

    def __init__(self, observations, choisies: dict | None = None):
        self.choisies, self.suites = choisies or {}, defaultdict(list)
        for obs in observations:
            quand, place = lire(obs, self.choisies), _suite(obs)
            versee = _jour(obs.get("created_at"))
            du_versement = quand.source == "iNaturalist" and quand.jour and versee and abs((quand.jour - versee).days) <= 1
            if place and quand.jour and not quand.doute:
                self.suites[place[0]].append((place[1], quand.jour, not du_versement))
        for dates in self.suites.values():
            dates.sort()

    @staticmethod
    def _debut(suite, n) -> int:
        return bisect.bisect_left(suite, (n,))

    def ecart(self, obs: dict, jour: date) -> tuple[int, date, date] | None:
        """(jours hors de la période des voisines, son début, sa fin). Jamais son propre numéro : il ne se confirme pas lui-même."""
        if not (place := _suite(obs)):
            return None
        suite, n = self.suites.get(place[0], []), place[1]
        cotes = suite[self._debut(suite, n - PORTEE):self._debut(suite, n)], suite[self._debut(suite, n + 1):self._debut(suite, n + PORTEE + 1)]
        for tous in (False, True):
            avant, apres = ([d for _, d, sure in cote if sure or tous] for cote in cotes)
            combien = VOISINS if avant and apres else 2 * VOISINS
            autour = sorted(avant[-combien:] + apres[:combien])
            if len(autour) > VOISINS:
                break
        else:
            return None
        if len(autour) > VOISINS + 1:
            milieu = autour[len(autour) // 2]
            isolee = max(autour[0], autour[-1], key=lambda d: abs((d - milieu).days))
            if abs((isolee - milieu).days) > LOIN:
                autour.remove(isolee)
        debut, fin = autour[0], autour[-1]
        trop_tot, trop_tard = (debut - jour).days, (jour - fin).days
        # Une reprise de saison, au bord d'une suite. Pas si les numéros du côté vide, même datés de leur versement, disent le contraire.
        proches = [min((d for _, d, _ in cote), default=jour) for cote in (cotes[0][-VOISINS:], cotes[1][:VOISINS])]
        if (not avant and trop_tot <= REPRISE and (proches[0] - jour).days <= LOIN
                or not apres and trop_tard <= REPRISE and (jour - proches[1]).days <= LOIN):
            return max(0, trop_tard if not avant else trop_tot), debut, fin
        return max(0, trop_tot, trop_tard), debut, fin

    def dater(self, obs: dict) -> Quand:
        quand = lire(obs, self.choisies)
        if quand.doute or quand.source != "iNaturalist" or not quand.jour:
            return quand                                # une date écrite ou choisie par quelqu'un n'est pas rejugée
        hors = self.ecart(obs, quand.jour)
        if hors and hors[0] > LOIN:
            periode = str(hors[1]) if hors[1] == hors[2] else f"{hors[1]} au {hors[2]}"
            return Quand(quand.jour, quand.photo, doute=f"iNaturalist dit {quand.jour}, mais les numéros voisins sont du {periode}")
        return quand


def note(quand: Quand) -> str:
    """Ce que la fiche garde d'une date qui n'est pas celle d'iNaturalist."""
    if not quand.corrigee:
        return ""
    origine = "écrite dans le texte de l'observation" if quand.source == "texte" else "choisie à l'import"
    return f"Date de récolte : {quand.jour or 'aucune'}, {origine}. iNaturalist " + (f"dit {quand.photo}." if quand.photo else "n'a pas de date.")


def choix(lignes) -> dict:
    """Les lignes cochées du tableau « Date à vérifier » → {numéro de l'observation: sa date, ou None si la case est vide}."""
    return {int(x["ID"]): _jour(x["Date de récolte"]) for x in lignes if x["Garder"]}
