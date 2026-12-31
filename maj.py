#!/usr/bin/env python3
"""Interroge les API RTE et écrit site/data.json, lu par la page web.

Aucune bibliothèque à installer. Identifiants lus dans les variables
d'environnement RTE_CLIENT_ID et RTE_CLIENT_SECRET.
"""
import base64
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = os.environ.get("RTE_BASE_URL", "https://digital.iservices.rte-france.com")
PARIS = ZoneInfo("Europe/Paris")
ICI = Path(__file__).resolve().parent
VERSION_ETAT = 1
ATTENTES = [15, 30, 60]  # secondes entre deux tentatives

# type RTE -> filière affichée
FILIERE = {
    "NUCLEAR": "nucleaire", "SOLAR": "solaire",
    "HYDRO_RUN_OF_RIVER_AND_POUNDAGE": "hydraulique",
    "HYDRO_WATER_RESERVOIR": "hydraulique", "HYDRO_PUMPED_STORAGE": "hydraulique",
    "WIND_ONSHORE": "eolien", "WIND_OFFSHORE": "eolien",
    "FOSSIL_GAS": "gaz", "FOSSIL_OIL": "fioul", "FOSSIL_HARD_COAL": "charbon",
    "BIOMASS": "biomasse", "WASTE": "biomasse", "MARINE": "hydraulique",
    "ENERGY_STORAGE": "stockage", "OTHER": "stockage",
}
# Anciens noms ou unités fermées encore présents dans les listes RTE.
IGNORES = {"AMFARD14", "AMFARD15", "PROVENCE 5"}
# Pour ces types, la capacité ni produite ni en panne dépend de la météo.
METEO = {"SOLAR", "WIND_ONSHORE", "WIND_OFFSHORE", "HYDRO_RUN_OF_RIVER_AND_POUNDAGE", "MARINE"}

# Capacités nationales : registre national des installations, publié chaque trimestre
# par ODRÉ (open data de RTE). Métropole hors Corse, installations en service.
REGISTRE = os.environ.get(
    "REGISTRE_URL",
    "https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/"
    "registre-national-installation-production-stockage-electricite-agrege")
REGIONS = ("11", "24", "27", "28", "32", "44", "52", "53", "75", "76", "84", "93")

# Valeurs de secours (MW) si le registre ne répond pas : registre au 30/09/2026.
SECOURS = {
    "nucleaire": {"NUCLEAR": 62990}, "solaire": {"SOLAR": 35604},
    "eolien": {"WIND_ONSHORE": 24838, "WIND_OFFSHORE": 2564},
    "gaz": {"FOSSIL_GAS": 12553}, "fioul": {"FOSSIL_OIL": 2565},
    "charbon": {"FOSSIL_HARD_COAL": 1811},
    "biomasse": {"BIOMASS": 1586, "WASTE": 1102},
}

# Capacités hydrauliques (MW) utilisées par la carte RTE, relevées le 31/12/2026.
# Valeurs fixes, à revoir environ une fois par an.
HYDRO_RTE = {"HYDRO_RUN_OF_RIVER_AND_POUNDAGE": 11446, "MARINE": 243,
             "HYDRO_WATER_RESERVOIR": 9580, "HYDRO_PUMPED_STORAGE": 5049}
STOCKAGE_EAU = ("HYDRO_WATER_RESERVOIR", "HYDRO_PUMPED_STORAGE")
SEUIL_POMPAGE = 10  # MW : en dessous, simple consommation propre de la centrale


class ErreurRTE(Exception):
    pass


# ---------------------------------------------------------------- appels API
def appel(url, entetes, donnees=None, nom=""):
    """Renvoie (json, en-têtes). Réessaie en cas de refus passager."""
    for essai in range(len(ATTENTES) + 1):
        attente = ATTENTES[essai] if essai < len(ATTENTES) else None
        try:
            req = urllib.request.Request(url, data=donnees, headers=entetes)
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read().decode("utf-8")), r.headers
        except urllib.error.HTTPError as e:
            corps = e.read().decode("utf-8", "replace")[:400]
            if e.code in (403, 408, 429, 500, 502, 503, 504, 509) and attente:
                pause = e.headers.get("Retry-After", "")
                pause = min(int(pause), 300) if pause.isdigit() else attente
                print(f"  {nom} : code {e.code}, nouvel essai dans {pause} s")
                time.sleep(pause)
                continue
            aide = {
                401: "identifiants refusés : vérifiez les secrets RTE_CLIENT_ID et RTE_CLIENT_SECRET",
                403: "votre application n'est pas abonnée à cette API sur le portail RTE",
                429: "trop d'appels : attendez une heure",
            }.get(e.code, "")
            raise ErreurRTE(f"{nom} : code {e.code}. {aide} {corps}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attente:
                print(f"  {nom} : connexion impossible, nouvel essai dans {attente} s")
                time.sleep(attente)
                continue
            raise ErreurRTE(f"{nom} : connexion impossible ({e})") from None


def obtenir_token():
    ident = os.environ.get("RTE_CLIENT_ID", "").strip()
    secret = os.environ.get("RTE_CLIENT_SECRET", "").strip()
    if not ident or not secret:
        raise ErreurRTE("Les secrets RTE_CLIENT_ID et RTE_CLIENT_SECRET sont absents.")
    cle = base64.b64encode(f"{ident}:{secret}".encode()).decode()
    rep, _ = appel(f"{BASE}/token/oauth/",
                   {"Authorization": f"Basic {cle}",
                    "Content-Type": "application/x-www-form-urlencoded"},
                   b"grant_type=client_credentials", "Token")
    return rep["access_token"]


def lire(token, chemin, params=None):
    """Lit une ressource en suivant les pages (code 206 + continuation_token)."""
    nom = chemin.rsplit("/", 1)[-1]
    url = f"{BASE}/open_api/{chemin}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    entetes = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    lignes, suite, vus = [], None, set()
    while True:
        h = dict(entetes, **({"continuation_token": suite} if suite else {}))
        rep, tetes = appel(url, h, nom=nom)
        if not isinstance(rep.get(nom), list):
            raise ErreurRTE(f"{nom} : réponse inattendue, champs reçus : {list(rep)[:8]}")
        lignes += rep[nom]
        suite = tetes.get("continuation_token") or rep.get("continuation_token")
        if not suite or suite in vus:
            break
        vus.add(suite)
        if len(vus) > 15:
            raise ErreurRTE(f"{nom} : trop de pages")
    print(f"  {nom} : {len(lignes)} éléments")
    return lignes


# ------------------------------------------------------------------- outils
def date(txt):
    if not txt:
        return None
    d = datetime.fromisoformat(txt.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def normaliser(nom):
    n = unicodedata.normalize("NFD", nom or "").encode("ascii", "ignore").decode().upper()
    n = re.sub(r"\(.*?\)", " ", n)
    n = re.sub(r"[^A-Z0-9]+", " ", n).strip()
    n = re.sub(r"\bSAINTE\b", "STE", n)
    return re.sub(r"\bSAINT\b", "ST", n)


def trouver_site(sites, nom, filiere):
    n = normaliser(nom)
    ok = [(len(m), i) for i, s in enumerate(sites) if s["filiere"] == filiere
          for m in s["motifs"] if n == m or n.startswith(m + " ")]
    return sites[max(ok)[1]] if ok else None   # le nom le plus précis l'emporte


def par_heure(valeurs):
    """{début d'heure UTC: moyenne des valeurs de cette heure}"""
    h = defaultdict(list)
    for v in valeurs or []:
        if v.get("value") is None:
            continue
        d = date(v["start_date"]).astimezone(timezone.utc)
        h[d.replace(minute=0, second=0, microsecond=0)].append(float(v["value"]))
    return {k: sum(x) / len(x) for k, x in h.items()}


# ------------------------------------------------------------------ calculs
def lire_production(token, maintenant):
    """Production de la dernière heure complète : {heure, types, unites}, ou None."""
    minuit = maintenant.astimezone(PARIS).replace(hour=0, minute=0, second=0, microsecond=0)
    # de hier 0 h à demain 0 h : RTE exige des journées entières
    jours = {"start_date": (minuit - timedelta(days=1)).isoformat(),
             "end_date": (minuit + timedelta(days=1)).isoformat()}
    types, unites = defaultdict(dict), {}
    for s in lire(token, "actual_generation/v1/actual_generations_per_production_type", jours):
        types[s["production_type"]].update(par_heure(s["values"]))
    for s in lire(token, "actual_generation/v1/actual_generations_per_unit", jours):
        u = s["unit"]
        e = unites.setdefault(u["eic_code"], {"nom": u["name"],
                              "type": u.get("production_type") or "OTHER", "valeurs": {}})
        e["valeurs"].update(par_heure(s["values"]))
    # L'heure n'est retenue que si les deux flux sont complets.
    nt, nu = defaultdict(int), defaultdict(int)
    for v in types.values():
        for h in v:
            nt[h] += 1
    for u in unites.values():
        for h in u["valeurs"]:
            nu[h] += 1
    if not nt or not nu:
        return None
    bonnes = [h for h in nt
              if h + timedelta(hours=1) <= maintenant and h in types.get("NUCLEAR", {})
              and nt[h] >= 0.9 * max(nt.values()) and nu[h] >= 0.95 * max(nu.values())]
    if not bonnes:
        return None
    t = max(bonnes)
    return {"heure": t.isoformat(), "types": {k: v[t] for k, v in types.items() if t in v},
            "unites": [{"nom": u["nom"], "type": u["type"], "mw": u["valeurs"][t]}
                       for u in unites.values() if t in u["valeurs"]]}


def indisponibilites(messages, t):
    """Une ligne par moyen de production, avec la puissance d'arrêt moyenne sur l'heure :
    moyenne = MW indisponibles x minutes d'arrêt dans l'heure / 60."""
    t1 = t + timedelta(hours=1)
    unites = {}
    for m in messages:
        if (m.get("event_status") or m.get("status")) == "DISMISSED":
            continue
        cap = m.get("affected_asset_or_unit_installed_capacity")
        morceaux = []
        for v in m.get("values") or []:
            d, f, mw = date(v.get("start_date")), date(v.get("end_date")), v.get("unavailable_capacity") or 0
            if not d or mw <= 0:
                continue
            d, f = max(d, t), min(f or t1, t1)
            if d < f:
                morceaux.append((d, f, min(mw, cap) if cap else mw))
        if not morceaux:
            continue
        cle = (m.get("affected_asset_or_unit_eic_code") or "",
               m.get("affected_asset_or_unit_type") or "",
               m.get("affected_asset_or_unit_name") or "?")
        u = unites.setdefault(cle, {"morceaux": [], "messages": []})
        u["morceaux"] += morceaux
        u["messages"].append((max(x[2] for x in morceaux), m))
    lignes = []
    for (eic, niveau, nom), u in unites.items():
        # plusieurs messages au même moment sur la même unité : on garde le plus
        # pénalisant, sans les additionner
        bornes = sorted({x for d, f, _ in u["morceaux"] for x in (d, f)})
        energie = secondes = 0
        for d, f in zip(bornes, bornes[1:]):
            mw = max((x[2] for x in u["morceaux"] if x[0] <= d and x[1] >= f), default=0)
            energie += mw * (f - d).total_seconds()
            secondes += (f - d).total_seconds() if mw else 0
        mw, m = max(u["messages"], key=lambda x: x[0])
        lignes.append({
            "unite": nom, "eic": eic, "niveau": niveau, "type_rte": m.get("fuel_type") or "OTHER",
            "mw": round(mw), "moyenne": energie / 3600, "minutes": round(secondes / 60),
            "programme": str(m.get("unavailability_type", "")).startswith("PLANNED"),
            "cause": m.get("reason") or "", "debut": m.get("start_date"), "fin": m.get("end_date"),
        })
    return lignes


def total_sans_doublon(lignes):
    """Somme des MW moyens sans compter deux fois une centrale et ses groupes."""
    par_nom = defaultdict(lambda: defaultdict(float))
    for l in lignes:
        par_nom[normaliser(l["unite"])][l["niveau"]] += l["moyenne"]
    noms = {n: max(v.values()) for n, v in par_nom.items()}
    centrales = defaultdict(lambda: [0.0, 0.0])
    for n, mw in noms.items():
        racine = re.sub(r"( (TG|TV)?\d+)$", "", n)
        centrales[racine][0 if racine == n else 1] += mw
    return sum(max(c) for c in centrales.values())


def lire_registre():
    """Lit le registre national. Renvoie (lignes agrégées, date du registre)."""
    regions = ",".join(f'"{r}"' for r in REGIONS)
    params = {"select": "filiere,technologie,combustible,sum(puismaxinstallee) as kw",
              "group_by": "filiere,technologie,combustible", "limit": 1000,
              "where": '(regime is null or regime="En service") and '
                       f"(coderegion is null or coderegion in ({regions}))"}
    entetes = {"Accept": "application/json"}
    rep, _ = appel(f"{REGISTRE}/records?{urllib.parse.urlencode(params)}", entetes,
                   nom="Registre national")
    lignes = rep.get("results") or []
    if len(lignes) < rep.get("total_count", 0):
        raise ErreurRTE("Registre national : réponse incomplète")
    print(f"  Registre national : {len(lignes)} catégories")
    quand = ""
    try:
        fiche, _ = appel(REGISTRE, entetes, nom="Date du registre")
        titre = ((fiche.get("metas") or {}).get("default") or {}).get("title") or ""
        quand = (re.search(r"\d{2}/\d{2}/\d{4}", titre) or [""])[0]
    except ErreurRTE as e:
        print(f"  Attention : {e}")
    return lignes, quand


def type_du_registre(l):
    """Catégorie du registre -> type de production RTE (None si non affiché)."""
    f, t, c = (l.get(k) or "" for k in ("filiere", "technologie", "combustible"))
    if f == "Hydraulique":
        return {"Lac": "HYDRO_WATER_RESERVOIR", "Pompage turbinage": "HYDRO_PUMPED_STORAGE"
                }.get(t, "HYDRO_RUN_OF_RIVER_AND_POUNDAGE")
    if f == "Energies Marines":
        return "HYDRO_RUN_OF_RIVER_AND_POUNDAGE"
    if f == "Eolien":
        return "WIND_OFFSHORE" if t.startswith("En mer") else "WIND_ONSHORE"
    if f == "Bioénergies":
        return "WASTE" if c.startswith("Déchets") else "BIOMASS"
    if f == "Thermique non renouvelable":
        return {"Gaz": "FOSSIL_GAS", "Fioul": "FOSSIL_OIL", "Charbon": "FOSSIL_HARD_COAL"}.get(c)
    return {"Nucléaire": "NUCLEAR", "Solaire": "SOLAR"}.get(f)


def capacites(lignes):
    """Capacité installée (MW) par filière et par type, d'après le registre."""
    recu = defaultdict(lambda: defaultdict(float))
    for l in lignes:
        t = type_du_registre(l)
        if t and l.get("kw"):
            recu[FILIERE[t]][t] += l["kw"] / 1000
    resultat, secours = {}, []
    for f, ref in SECOURS.items():
        attendu, lu = sum(ref.values()), sum(recu[f].values())
        if lu >= 0.5 * attendu and set(recu[f]) >= set(ref):
            resultat[f] = dict(recu[f])
        else:
            resultat[f] = ref
            secours.append(f)
        print(f"  Capacité {f} : {sum(resultat[f].values()) / 1000:.1f} GW"
              + (" (secours)" if f in secours else ""))
    resultat["hydraulique"] = HYDRO_RTE
    print(f"  Capacité hydraulique : {sum(HYDRO_RTE.values()) / 1000:.1f} GW (carte RTE)")
    return resultat, secours


def capacites_centrales(lignes, sites, maintenant):
    """Capacité par centrale d'après RTE : {nom du site: MW}, {site: type}, non placées."""
    unites = {}
    for l in lignes:
        base = {**l, **(l.get("production_unit") or {})}
        vals = base.get("values")
        vals = [vals] if isinstance(vals, dict) else vals or [{}]
        for v in vals:
            r = {**base, **v}
            mw = r.get("installed_capacity", r.get("value"))
            nom = r.get("name") or ""
            if not isinstance(mw, (int, float)) or not nom:
                continue
            debut, fin = date(l.get("start_date")), date(l.get("end_date"))
            debut = debut or datetime(2000, 1, 1, tzinfo=timezone.utc)
            if debut > maintenant or (fin and fin <= maintenant):
                continue
            cle = r.get("code_eic") or r.get("eic_code") or nom
            if cle not in unites or debut >= unites[cle][0]:
                unites[cle] = (debut, nom, r.get("type") or r.get("production_type"), mw)
    total, typ_site, hors = defaultdict(float), {}, []
    for _, nom, typ, mw in unites.values():
        s = trouver_site(sites, nom, FILIERE.get(typ))
        if s:
            total[s["nom"]] += mw
            typ_site[s["nom"]] = typ
        elif normaliser(nom) not in IGNORES:
            hors.append({"nom": nom, "filiere": FILIERE.get(typ, "autre"), "production": None})
    resultat = {}
    for s in sites:
        mw = total.get(s["nom"], 0)
        if not mw:
            continue
        if not 0.2 <= mw / s["mw"] <= 4:
            print(f"  Capacité ignorée car incohérente : {s['nom']}, {mw:.0f} MW")
            continue
        resultat[s["nom"]] = mw
        if abs(mw - s["mw"]) > 0.05 * s["mw"]:
            print(f"  Capacité RTE retenue pour {s['nom']} : {mw:.0f} MW (liste : {s['mw']} MW)")
    print(f"  Capacités lues chez RTE : {len(unites)} unités, {len(resultat)} centrales placées, "
          f"{len(hors)} unités non placées")
    return resultat, typ_site, hors


def repartir_sans_production(cap, indispo):
    """RTE ne publie pas la production de cette centrale : on ne l'invente pas."""
    indispo = min(max(indispo, 0), cap)
    return {"capacite": round(cap), "production": None, "utilisable": 0, "meteo": 0,
            "indisponible": round(indispo), "inconnu": round(cap - indispo)}


def repartir_step(cap, prod, indispo):
    """STEP : la puissance qui pompe ne peut pas produire en même temps."""
    r = repartir(cap, prod, indispo, False)
    pompe = min(round(-prod), r["utilisable"]) if prod < -SEUIL_POMPAGE else 0
    return {**r, "utilisable": r["utilisable"] - pompe, "meteo": pompe}


def repartir_hydraulique(prods, indispos):
    """Formule déduite des données de la carte RTE (vérifiée à 10 h et 11 h le 31/12/2026) :
    utilisable = lacs et STEP - arrêts - production - pompage ; non utilisable = le reste."""
    pompage = max(-prods.get("HYDRO_PUMPED_STORAGE", 0), 0)
    prod = {k: max(prods.get(k, 0), 0) for k in HYDRO_RTE}
    cap, ind = sum(HYDRO_RTE.values()), sum(indispos.values())
    utilisable = max(sum(HYDRO_RTE[k] - indispos.get(k, 0) - prod[k] for k in STOCKAGE_EAU)
                     - pompage, 0)
    r = {"capacite": cap, "production": sum(prod.values()), "utilisable": utilisable,
         "meteo": max(cap - sum(prod.values()) - ind - utilisable, 0),
         "indisponible": ind, "pompage": pompage}
    return {k: round(v) for k, v in r.items()}


def repartir(cap, prod, indispo, meteo):
    """Découpe une capacité en quatre parts dont la somme vaut la capacité."""
    prod = max(prod, 0)   # peut dépasser un peu la capacité officielle, qui reste affichée
    indispo = min(max(indispo, 0), max(cap - prod, 0))
    reste = max(cap - prod - indispo, 0)
    r = {"capacite": cap, "production": prod, "utilisable": 0 if meteo else reste,
         "meteo": reste if meteo else 0, "indisponible": indispo}
    return {k: round(v) for k, v in r.items()}


def construire(production, messages, registre, date_registre, cap_unites, sites, maintenant):
    t = date(production["heure"])
    types, unites = production["types"], production["unites"]
    pannes = indisponibilites(messages, t)
    cap, secours = capacites(registre)

    # --- par filière
    filieres = {}
    for f, sous in cap.items():
        if f == "hydraulique":
            filieres[f] = repartir_hydraulique(
                {k: types.get(k, 0) for k in sous},
                {k: total_sans_doublon([l for l in pannes if l["type_rte"] == k]) for k in sous})
            continue
        parts = [repartir(c, types.get(k, 0),
                          total_sans_doublon([l for l in pannes if l["type_rte"] == k]),
                          k in METEO)
                 for k, c in sous.items()]
        filieres[f] = {k: sum(p[k] for p in parts) for k in
                       ("capacite", "production", "utilisable", "meteo", "indisponible")}

    # --- total national, comme RTE : production nette du pompage, déchets compris
    national = {"capacite": sum(f["capacite"] for f in filieres.values()),
                "production": round(sum(v for k, v in types.items()
                                        if FILIERE.get(k, "stockage") != "stockage"))}
    for k in ("utilisable", "indisponible"):
        national[k] = sum(f[k] for f in filieres.values())
    national["meteo"] = max(national["capacite"] - national["production"]
                            - national["utilisable"] - national["indisponible"], 0)
    print("  Total national : " + ", ".join(f"{k} {v / 1000:.1f} GW" for k, v in national.items()))

    # --- par centrale
    cap_sites, typ_cap, hors_cap = capacites_centrales(cap_unites, sites, maintenant)
    prod, lignes, typ = defaultdict(float), defaultdict(list), dict(typ_cap)
    vus, hors = set(cap_sites), {}
    for u in unites:
        s = trouver_site(sites, u["nom"], FILIERE.get(u["type"]))
        if s is None:
            if normaliser(u["nom"]) not in IGNORES:
                hors[normaliser(u["nom"])] = {
                    "nom": u["nom"], "filiere": FILIERE.get(u["type"], "autre"),
                    "production": round(u["mw"])}
            continue
        vus.add(s["nom"])
        typ[s["nom"]] = u["type"]
        prod[s["nom"]] += u["mw"]
    for l in pannes:
        s = trouver_site(sites, l["unite"], FILIERE.get(l["type_rte"]))
        if s:
            vus.add(s["nom"])
            typ.setdefault(s["nom"], l["type_rte"])
            lignes[s["nom"]].append(l)
        else:
            hors.setdefault(normaliser(l["unite"]), {
                "nom": l["unite"], "filiere": FILIERE.get(l["type_rte"], "autre"),
                "production": None})
    for h in hors_cap:
        hors.setdefault(normaliser(h["nom"]), h)
    carte = []
    for s in sites:
        n = s["nom"]
        if n not in vus:
            continue
        ls = sorted(lignes[n], key=lambda l: -l["moyenne"])
        step = typ[n] == "HYDRO_PUMPED_STORAGE"
        capa, arret = cap_sites.get(n, s["mw"]), total_sans_doublon(ls)
        if n not in prod:
            parts = repartir_sans_production(capa, arret)
        elif step:
            parts = repartir_step(capa, prod[n], arret)
        else:
            parts = repartir(capa, prod[n], arret, typ[n] in METEO)
        carte.append({"nom": n, "filiere": s["filiere"], "zone": s.get("zone"), "lat": s["lat"], "lon": s["lon"],
                      "capacite_rte": n in cap_sites,
                      "charge": round(-prod[n]) if (step and prod.get(n, 0) < -SEUIL_POMPAGE)
                      or (s["filiere"] == "stockage" and prod.get(n, 0) < -1) else 0,
                      **parts,
                      "arrets": [{**{k: l[k] for k in ("unite", "mw", "minutes", "programme",
                                                       "cause", "debut", "fin")},
                                  "moyenne": round(l["moyenne"])} for l in ls]})
    return {
        "heure": t.astimezone(PARIS).isoformat(), "calcule": maintenant.isoformat(),
        "capacites_secours": secours, "date_registre": date_registre, "national": national, "filieres": filieres,
        "sites": carte,
        "hors_carte": sorted(hors.values(), key=lambda h: h["nom"]),
    }


def lire_etat():
    """Relit ce que le lancement précédent a publié, pour ne pas tout redemander à RTE."""
    url = os.environ.get("ETAT_URL")
    if not url and "/" in os.environ.get("GITHUB_REPOSITORY", ""):
        compte, depot = os.environ["GITHUB_REPOSITORY"].split("/", 1)
        url = f"https://{compte.lower()}.github.io/{depot}/etat.json"
    if not url:
        return {}
    try:
        with urllib.request.urlopen(f"{url}?t={int(time.time())}", timeout=30) as r:
            etat = json.loads(r.read().decode("utf-8"))
        return etat if etat.get("version") == VERSION_ETAT else {}
    except (OSError, ValueError):
        print("  Pas d'état précédent : tout est relu")
        return {}


def main():
    maintenant = datetime.now(timezone.utc)
    derniere = maintenant.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    jour = maintenant.astimezone(PARIS).date().isoformat()
    etat = lire_etat()
    print("Connexion à RTE")
    token = obtenir_token()

    # --- production : relue seulement tant que la dernière heure n'est pas arrivée
    production = etat.get("production")
    if production and date(production["heure"]) >= derniere:
        print("  Production : heure déjà reçue, pas de nouvel appel")
    else:
        try:
            nouvelle = lire_production(token, maintenant)
        except ErreurRTE as e:
            if not production:
                raise
            print(f"  Attention : {e}")
            nouvelle = None
        if nouvelle and (not production or date(nouvelle["heure"]) > date(production["heure"])):
            production = nouvelle
        if not production:
            raise ErreurRTE("Aucune heure complète dans les données de production.")
        if date(production["heure"]) < derniere:
            print("  Production : dernière heure pas encore publiée par RTE, "
                  "la période précédente est conservée")

    # --- capacités : une fois par jour
    capa = etat.get("capacites") or {}
    if capa.get("jour") == jour and capa.get("centrales") and capa.get("registre"):
        print("  Capacités : déjà lues aujourd'hui")
    else:
        capa = {"jour": jour, "centrales": capa.get("centrales") or [],
                "registre": capa.get("registre") or [], "date_registre": capa.get("date_registre", "")}
        try:
            capa["centrales"] = lire(
                token, "generation_installed_capacities/v1/capacities_per_production_unit")
        except ErreurRTE as e:
            print(f"  Attention : {e}")
        try:
            capa["registre"], capa["date_registre"] = lire_registre()
        except ErreurRTE as e:
            print(f"  Attention : {e}")

    # --- arrêts : à chaque lancement, pour la période affichée
    t, z = date(production["heure"]), "%Y-%m-%dT%H:%M:%SZ"
    messages = lire(token, "unavailability_additional_information/v7/generation_unavailabilities",
                    {"date_type": "EVENT_DATE", "start_date": t.strftime(z),
                     "end_date": (t + timedelta(hours=1)).strftime(z), "last_version": "true"})

    sites = json.loads((ICI / "sites.json").read_text(encoding="utf-8"))
    res = construire(production, messages, capa["registre"], capa["date_registre"],
                     capa["centrales"], sites, maintenant)
    sortie = ICI / "site"
    sortie.mkdir(exist_ok=True)
    (sortie / "data.json").write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    (sortie / "etat.json").write_text(json.dumps(
        {"version": VERSION_ETAT, "production": production, "capacites": capa},
        ensure_ascii=False), encoding="utf-8")
    (sortie / "index.html").write_text((ICI / "index.html").read_text(encoding="utf-8"),
                                       encoding="utf-8")
    h = date(res["heure"]).astimezone(PARIS)
    print(f"Terminé : période {h:%d/%m/%Y} {h:%H} h - {(h + timedelta(hours=1)):%H} h, "
          f"{len(res['sites'])} centrales sur la carte, {len(res['hors_carte'])} unités non placées")
    for l in [a for s in res["sites"] for a in s["arrets"] if a["minutes"] < 60]:
        print(f"  arrêt partiel : {l['unite']}, {l['mw']} MW pendant {l['minutes']} min "
              f"= {l['moyenne']} MW en moyenne")
    for h in res["hors_carte"][:40]:
        print(f"  non placée : {h['nom']} ({h['filiere']})")


if __name__ == "__main__":
    try:
        main()
    except ErreurRTE as e:
        sys.exit(f"ERREUR : {e}")
