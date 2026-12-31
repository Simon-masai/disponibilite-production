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
    "hydraulique": {"HYDRO_RUN_OF_RIVER_AND_POUNDAGE": 11854,
                    "HYDRO_WATER_RESERVOIR": 8820, "HYDRO_PUMPED_STORAGE": 5060},
    "eolien": {"WIND_ONSHORE": 24838, "WIND_OFFSHORE": 2564},
    "gaz": {"FOSSIL_GAS": 12553}, "fioul": {"FOSSIL_OIL": 2565},
    "charbon": {"FOSSIL_HARD_COAL": 1811},
    "biomasse": {"BIOMASS": 1586, "WASTE": 1102},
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


def repartir(cap, prod, indispo, meteo):
    """Découpe une capacité en quatre parts dont la somme vaut la capacité."""
    prod = max(prod, 0)
    cap = max(cap, prod)
    indispo = min(max(indispo, 0), cap - prod)
    reste = cap - prod - indispo
    r = {"capacite": cap, "production": prod, "utilisable": 0 if meteo else reste,
         "meteo": reste if meteo else 0, "indisponible": indispo}
    return {k: round(v) for k, v in r.items()}


def construire(types_brut, unites_brut, messages_de, registre, date_registre, cap_unites,
               sites, maintenant):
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
    cap, secours = capacites(registre)

    # --- par filière
    filieres = {}
    for f, sous in cap.items():
        def produit(k):
            p = types.get(k, {}).get(t, 0)
            if k == "HYDRO_RUN_OF_RIVER_AND_POUNDAGE":   # le registre y inclut le marémoteur
                p += max(types.get("MARINE", {}).get(t, 0), 0)
            return p

        parts = [repartir(c, produit(k),
                          total_sans_doublon([l for l in pannes if l["type_rte"] == k]),
                          k in METEO)
                 for k, c in sous.items()]
        filieres[f] = {k: sum(p[k] for p in parts) for k in
                       ("capacite", "production", "utilisable", "meteo", "indisponible")}

    # --- par centrale
    cap_sites, typ_cap, hors_cap = capacites_centrales(cap_unites, sites, maintenant)
    prod, lignes, typ = defaultdict(float), defaultdict(list), dict(typ_cap)
    vus, hors = set(cap_sites), {}
    for u in unites.values():
        if t not in u["valeurs"]:
            continue
        s = trouver_site(sites, u["nom"], FILIERE.get(u["type"]))
        if s is None:
            if normaliser(u["nom"]) not in IGNORES:
                hors[normaliser(u["nom"])] = {
                    "nom": u["nom"], "filiere": FILIERE.get(u["type"], "autre"),
                    "production": round(u["valeurs"][t])}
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
        ls = sorted(lignes[n], key=lambda l: -l["mw"])
        carte.append({"nom": n, "filiere": s["filiere"], "zone": s.get("zone"), "lat": s["lat"], "lon": s["lon"],
                      "capacite_rte": n in cap_sites,
                      "charge": round(-prod[n]) if s["filiere"] == "stockage"
                      and prod.get(n, 0) < -1 else 0,
                      **(repartir(cap_sites.get(n, s["mw"]), prod[n], total_sans_doublon(ls),
                                  typ[n] in METEO) if n in prod else
                         repartir_sans_production(cap_sites.get(n, s["mw"]),
                                                  total_sans_doublon(ls))),
                      "arrets": [{k: l[k] for k in ("unite", "mw", "programme", "cause",
                                                    "debut", "fin")} for l in ls]})
    return {
        "heure": t.astimezone(PARIS).isoformat(), "calcule": maintenant.isoformat(),
        "capacites_secours": secours, "date_registre": date_registre, "filieres": filieres, "sites": carte,
        "hors_carte": sorted(hors.values(), key=lambda h: h["nom"]),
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
    try:
        cap = lire(token, "generation_installed_capacities/v1/capacities_per_production_unit")
    except ErreurRTE as e:
        print(f"  Attention : {e}")
        cap = []
    try:
        registre, date_registre = lire_registre()
    except ErreurRTE as e:
        print(f"  Attention : {e}")
        registre, date_registre = [], ""

    def messages_de(t):
        z = "%Y-%m-%dT%H:%M:%SZ"
        return lire(token, "unavailability_additional_information/v7/generation_unavailabilities",
                    {"date_type": "EVENT_DATE", "start_date": t.strftime(z),
                     "end_date": (t + timedelta(hours=1)).strftime(z), "last_version": "true"})

    sites = json.loads((ICI / "sites.json").read_text(encoding="utf-8"))
    res = construire(types, unites, messages_de, registre, date_registre, cap, sites, maintenant)
    sortie = ICI / "site"
    sortie.mkdir(exist_ok=True)
    (sortie / "data.json").write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    (sortie / "index.html").write_text((ICI / "index.html").read_text(encoding="utf-8"),
                                       encoding="utf-8")
    print(f"Terminé : heure {res['heure']}, {len(res['sites'])} centrales sur la carte, "
          f"{len(res['hors_carte'])} unités non placées")
    for h in res["hors_carte"][:40]:
        print(f"  non placée : {h['nom']} ({h['filiere']})")


if __name__ == "__main__":
    try:
        main()
    except ErreurRTE as e:
        sys.exit(f"ERREUR : {e}")
