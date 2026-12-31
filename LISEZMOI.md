# Disponibilité des moyens de production en France

Page web actualisée toutes les 15 minutes à partir des API RTE. La période affichée est la dernière heure complète publiée par RTE.

| Fichier | Rôle |
|---|---|
| `maj.py` | Interroge RTE et calcule les chiffres |
| `sites.json` | Liste des centrales : nom, filière, capacité de secours (MW), position, début du nom utilisé par RTE (`motifs`) |
| `index.html` | La page web |
| `.github/workflows/maj.yml` | Lance la mise à jour toutes les 15 minutes |

## Réglages
- Secrets à créer dans GitHub : `RTE_CLIENT_ID` et `RTE_CLIENT_SECRET`. Ne les écrivez jamais dans un fichier.
- Fréquence : ligne `cron` de `maj.yml` (heure UTC).
- Ajouter une centrale : copiez une ligne de `sites.json`. Le journal de la mise à jour liste les unités « non placées » avec leur nom exact.

## Appels aux API
- **Production** : tant que la dernière heure n'est pas complète, nouvel essai à chaque lancement ; ensuite, plus d'appel jusqu'à l'heure suivante.
- **Arrêts** : à chaque lancement.
- **Capacités** : une fois par jour.
- `etat.json`, publié avec la page, garde ces données d'un lancement à l'autre. Il ne contient aucun identifiant.

## Méthode
- **En production** : puissance moyenne de la dernière heure complète (API Actual Generation).
- **Indisponible** : arrêts déclarés, au prorata des minutes d'arrêt dans l'heure (API Unavailability Additional Information, v7). Exemple : 152 MW pendant 50 minutes = 127 MW.
- **Reste de la capacité** : « non utilisable » pour le solaire et l'éolien, « utilisable » pour le nucléaire, le gaz, le fioul, le charbon et les bioénergies (bois, biogaz, déchets).
- **Hydraulique** : utilisable = lacs et STEP - leurs arrêts - leur production - pompage. Non utilisable = tout le reste. Formule déduite des données de la carte RTE et vérifiée le 31/12/2026 à 10 h et 11 h ; RTE ne la publie pas. Capacités fixes dans `HYDRO_RTE` (`maj.py`), à revoir une fois par an.
- **Total national** : comme RTE, production nette du pompage.
- **Capacité par centrale** : API Generation Installed Capacities (unités de plus de 100 MW) ; à défaut, celle de `sites.json`.
- **Capacité nationale** : registre national des installations (ODRÉ, trimestriel), métropole hors Corse, sauf pour l'hydraulique. L'API Generation Installed Capacities ne convient pas ici : elle exclut les obligations d'achat et les installations de moins de 1 MW.
- **Production non publiée** : centrale dont RTE ne diffuse que la capacité ou les arrêts (surtout hydraulique).
- **Couverture** : liste vérifiée le 31/12/2026 avec les 179 unités de RTE. Deux sont ignorées (`IGNORES` dans `maj.py`) : AMFARD15 (ancien nom) et PROVENCE 5 (charbon, arrêtée).
- **Zones hydrauliques** : les 9 zones de la carte RTE. Le rattachement de chaque centrale (`zone` dans `sites.json`) est déduit de sa position ; RTE ne publie pas cette liste.
- **Batteries** : affichées par site, hors totaux nationaux.

Source des données : RTE et ODRÉ (Licence Ouverte v2.0). Fond de carte : IGN, Licence ouverte. Positions des centrales : principalement powerplantmatching (PyPSA, CC BY 4.0), complétées ; la page écarte légèrement les points qui se recouvrent.
