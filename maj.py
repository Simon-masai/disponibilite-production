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
ATTENTES = [15, 30, 60]  # secondes entre deux tentatives

# type RTE -> filière affichée
FILIERE = {
    "NUCLEAR": "nucleaire", "SOLAR": "solaire",
    "HYDRO_RUN_OF_RIVER_AND_POUNDAGE": "hydraulique",
    "HYDRO_WATER_RESERVOIR": "hydraulique", "HYDRO_PUMPED_STORAGE": "hydraulique",
    "WIND_ONSHORE": "eolien", "WIND_OFFSHORE": "eolien",
    "FOSSIL_GAS": "gaz", "FOSSIL_OIL": "fioul", "FOSSIL_HARD_COAL": "charbon",
    "BIOMASS": "biomasse", "WASTE": "biomasse",
}
# Pour ces types, la capacité ni produite ni en panne dépend de la météo.
METEO = {"SOLAR", "WIND_ONSHORE", "WIND_OFFSHORE", "HYDRO_RUN_OF_RIVER_AND_POUNDAGE"}

# Valeurs de secours (MW) si l'API des capacités installées ne répond pas.
# Totaux relevés sur la page RTE le 31/12/2026 ; répartition hydraulique approximative.
SECOURS = {
    "nucleaire": {"NUCLEAR": 63000}, "solaire": {"SOLAR": 33100},
    "hydraulique": {"HYDRO_RUN_OF_RIVER_AND_POUNDAGE": 10900,
                    "HYDRO_WATER_RESERVOIR": 10400, "HYDRO_PUMPED_STORAGE": 5000},
    "eolien": {"WIND_ONSHORE": 26100}, "gaz": {"FOSSIL_GAS": 12300},
    "fioul": {"FOSSIL_OIL": 2600}, "charbon": {"FOSSIL_HARD_COAL": 1800},
    "biomasse": {"BIOMASS": 1400},
}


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
    ok = [s for s in sites
          if any(n == m or n.startswith(m + " ") for m in s["motifs"])]
    meme = [s for s in ok if s["filiere"] == filiere]
    return meme[0] if meme else None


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
def choisir_heure(types, unites, maintenant):
    """Dernière heure terminée pour laquelle les deux jeux de données sont complets."""
    nt, nu = defaultdict(int), defaultdict(int)
    for v in types.values():
        for h in v:
            nt[h] += 1
    for u in unites.values():
        for h in u["valeurs"]:
            nu[h] += 1
    if not nt or not nu:
        raise ErreurRTE("Aucune donnée de production reçue.")
    seuil_t, seuil_u = max(nt.values()) * 0.8, max(nu.values()) * 0.8
    bonnes = [h for h in nt
              if h + timedelta(hours=1) <= maintenant and h in types.get("NUCLEAR", {})
              and nt[h] >= seuil_t and nu[h] >= seuil_u]
    if not bonnes:
        raise ErreurRTE("Aucune heure complète dans les données de production.")
    return max(bonnes)


def indisponibilites(messages, t):
    """Une ligne par moyen de production : MW indisponibles à l'instant t."""
    actifs = {}
    for m in messages:
        if (m.get("event_status") or m.get("status")) == "DISMISSED":
            continue
        mw = 0
        for v in m.get("values") or []:
            d, f = date(v.get("start_date")), date(v.get("end_date"))
            if d and d <= t and (f is None or f > t):
                mw = max(mw, v.get("unavailable_capacity") or 0)
        if mw <= 0:
            continue
        cap = m.get("affected_asset_or_unit_installed_capacity")
        ligne = {
            "unite": m.get("affected_asset_or_unit_name") or "?",
            "eic": m.get("affected_asset_or_unit_eic_code") or "",
            "niveau": m.get("affected_asset_or_unit_type") or "",
            "type_rte": m.get("fuel_type") or "OTHER",
            "mw": min(mw, cap) if cap else mw, "capacite": cap,
            "programme": str(m.get("unavailability_type", "")).startswith("PLANNED"),
            "cause": m.get("reason") or "",
            "debut": m.get("start_date"), "fin": m.get("end_date"),
        }
        cle = (ligne["eic"], ligne["niveau"], ligne["unite"])
        # deux messages sur la même unité : on garde le plus pénalisant, sans additionner
        if cle not in actifs or ligne["mw"] > actifs[cle]["mw"]:
            actifs[cle] = ligne
    return list(actifs.values())


def total_sans_doublon(lignes):
    """Somme des MW sans compter deux fois une centrale et ses groupes."""
    par_nom = defaultdict(lambda: defaultdict(float))
    for l in lignes:
        par_nom[normaliser(l["unite"])][l["niveau"]] += l["mw"]
    noms = {n: max(v.values()) for n, v in par_nom.items()}
    centrales = defaultdict(lambda: [0.0, 0.0])
    for n, mw in noms.items():
        racine = re.sub(r"( (TG|TV)?\d+)$", "", n)
        centrales[racine][0 if racine == n else 1] += mw
    return sum(max(c) for c in centrales.values())


def capacites(lignes, maintenant):
    """Capacité installée par type RTE, quelle que soit l'imbrication du JSON."""
    trouve = {}

    def parcourir(o, typ, debut):
        if isinstance(o, list):
            for x in o:
                parcourir(x, typ, debut)
        elif isinstance(o, dict):
            t2 = o.get("production_type") or o.get("type") or typ
            d2 = o.get("start_date") or debut
            for k in ("value", "installed_capacity"):
                if isinstance(o.get(k), (int, float)) and t2 in FILIERE:
                    d = date(d2) or datetime(2000, 1, 1, tzinfo=timezone.utc)
                    if d <= maintenant and (t2 not in trouve or d >= trouve[t2][0]):
                        trouve[t2] = (d, float(o[k]))
            for v in o.values():
                if isinstance(v, (list, dict)):
                    parcourir(v, t2, d2)

    parcourir(lignes, None, None)
    recu = defaultdict(dict)
    for t, (_, mw) in trouve.items():
        recu[FILIERE[t]][t] = mw
    resultat, secours = {}, []
    for f, ref in SECOURS.items():
        attendu, lu = sum(ref.values()), sum(recu[f].values())
        if 0.4 * attendu <= lu <= 2.5 * attendu:
            resultat[f] = recu[f]
        else:
            resultat[f] = ref
            secours.append(f)
    if secours:
        print("  Capacités de secours utilisées pour :", ", ".join(secours))
    return resultat, secours


def capacites_centrales(lignes, sites, maintenant):
    """Capacité par centrale d'après RTE. {nom du site: MW}"""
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
    total = defaultdict(float)
    for _, nom, typ, mw in unites.values():
        s = trouver_site(sites, nom, FILIERE.get(typ))
        if s:
            total[s["nom"]] += mw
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
    print(f"  Capacités par centrale lues chez RTE : {len(resultat)} sur {len(sites)}")
    return resultat


def repartir(cap, prod, indispo, meteo):
    """Découpe une capacité en quatre parts dont la somme vaut la capacité."""
    prod = max(prod, 0)
    cap = max(cap, prod)
    indispo = min(max(indispo, 0), cap - prod)
    reste = cap - prod - indispo
    r = {"capacite": cap, "production": prod, "utilisable": 0 if meteo else reste,
         "meteo": reste if meteo else 0, "indisponible": indispo}
    return {k: round(v) for k, v in r.items()}


def construire(types_brut, unites_brut, messages_de, cap_brut, cap_unites, sites, maintenant):
    types = defaultdict(dict)
    for s in types_brut:
        types[s["production_type"]].update(par_heure(s["values"]))
    unites = {}
    for s in unites_brut:
        u = s["unit"]
        e = unites.setdefault(u["eic_code"], {"nom": u["name"],
                              "type": u.get("production_type") or "OTHER", "valeurs": {}})
        e["valeurs"].update(par_heure(s["values"]))
    t = choisir_heure(types, unites, maintenant)
    pannes = indisponibilites(messages_de(t), t)
    cap, secours = capacites(cap_brut, maintenant)

    # --- par filière
    filieres = {}
    for f, sous in cap.items():
        tous = set(sous) | {k for k, v in FILIERE.items() if v == f}
        parts = []
        for k in tous:
            c = sous.get(k, 0)
            p = types.get(k, {}).get(t, 0)
            i = total_sans_doublon([l for l in pannes if l["type_rte"] == k])
            if k not in sous and f in secours:   # capacité connue seulement en total
                continue
            parts.append(repartir(c, p, i, k in METEO))
        if f in secours and f != "hydraulique":
            ks = [k for k, v in FILIERE.items() if v == f]
            parts = [repartir(sum(sous.values()),
                              sum(max(types.get(k, {}).get(t, 0), 0) for k in ks),
                              total_sans_doublon([l for l in pannes if l["type_rte"] in ks]),
                              ks[0] in METEO)]
        filieres[f] = {k: sum(p[k] for p in parts) for k in
                       ("capacite", "production", "utilisable", "meteo", "indisponible")}

    # --- par centrale
    cap_sites = capacites_centrales(cap_unites, sites, maintenant)
    prod, lignes, typ, vus, hors = defaultdict(float), defaultdict(list), {}, set(), []
    for u in unites.values():
        if t not in u["valeurs"]:
            continue
        s = trouver_site(sites, u["nom"], FILIERE.get(u["type"]))
        if s is None:
            hors.append({"nom": u["nom"], "filiere": FILIERE.get(u["type"], "autre"),
                         "production": round(u["valeurs"][t])})
            continue
        vus.add(s["nom"])
        typ[s["nom"]] = u["type"]
        prod[s["nom"]] += u["valeurs"][t]
    for l in pannes:
        s = trouver_site(sites, l["unite"], FILIERE.get(l["type_rte"]))
        if s:
            vus.add(s["nom"])
            typ.setdefault(s["nom"], l["type_rte"])
            lignes[s["nom"]].append(l)
    carte = []
    for s in sites:
        n = s["nom"]
        if n not in vus:
            continue
        ls = sorted(lignes[n], key=lambda l: -l["mw"])
        carte.append({"nom": n, "filiere": s["filiere"], "lat": s["lat"], "lon": s["lon"],
                      "capacite_rte": n in cap_sites,
                      **repartir(cap_sites.get(n, s["mw"]), prod[n], total_sans_doublon(ls), typ[n] in METEO),
                      "arrets": [{k: l[k] for k in ("unite", "mw", "programme", "cause",
                                                    "debut", "fin")} for l in ls]})
    return {
        "heure": t.astimezone(PARIS).isoformat(), "calcule": maintenant.isoformat(),
        "capacites_secours": secours, "filieres": filieres, "sites": carte,
        "hors_carte": sorted(hors, key=lambda h: -h["production"]),
    }


def main():
    maintenant = datetime.now(timezone.utc)
    minuit = maintenant.astimezone(PARIS).replace(hour=0, minute=0, second=0, microsecond=0)
    # de hier 0 h à demain 0 h : RTE exige des journées entières
    jours = {"start_date": (minuit - timedelta(days=1)).isoformat(),
             "end_date": (minuit + timedelta(days=1)).isoformat()}
    print("Connexion à RTE")
    token = obtenir_token()
    types = lire(token, "actual_generation/v1/actual_generations_per_production_type", jours)
    unites = lire(token, "actual_generation/v1/actual_generations_per_unit", jours)
    capa = []
    for ressource in ("capacities_per_production_type", "capacities_per_production_unit"):
        try:
            capa.append(lire(token, f"generation_installed_capacities/v1/{ressource}"))
        except ErreurRTE as e:
            print(f"  Attention : {e}")
            capa.append([])

    def messages_de(t):
        z = "%Y-%m-%dT%H:%M:%SZ"
        return lire(token, "unavailability_additional_information/v7/generation_unavailabilities",
                    {"date_type": "EVENT_DATE", "start_date": t.strftime(z),
                     "end_date": (t + timedelta(hours=1)).strftime(z), "last_version": "true"})

    sites = json.loads((ICI / "sites.json").read_text(encoding="utf-8"))
    res = construire(types, unites, messages_de, *capa, sites, maintenant)
    sortie = ICI / "site"
    sortie.mkdir(exist_ok=True)
    (sortie / "data.json").write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    (sortie / "index.html").write_text((ICI / "index.html").read_text(encoding="utf-8"),
                                       encoding="utf-8")
    print(f"Terminé : heure {res['heure']}, {len(res['sites'])} centrales sur la carte, "
          f"{len(res['hors_carte'])} unités non placées")
    for h in res["hors_carte"][:40]:
        print(f"  non placée : {h['nom']} ({h['filiere']}, {h['production']} MW)")


if __name__ == "__main__":
    try:
        main()
    except ErreurRTE as e:
        sys.exit(f"ERREUR : {e}")
