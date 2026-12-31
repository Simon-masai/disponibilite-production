# Disponibilité des moyens de production en France

Page web actualisée toutes les heures à partir des API RTE.

| Fichier | Rôle |
|---|---|
| `maj.py` | Interroge RTE et calcule les chiffres |
| `sites.json` | Liste des centrales : nom, filière, capacité de secours (MW), position, début du nom utilisé par RTE (`motifs`) |
| `index.html` | La page web |
| `.github/workflows/maj.yml` | Lance la mise à jour toutes les heures |

## Réglages
- Secrets à créer dans GitHub : `RTE_CLIENT_ID` et `RTE_CLIENT_SECRET`. Ne les écrivez jamais dans un fichier.
- Fréquence : ligne `cron` de `maj.yml` (heure UTC).
- Ajouter une centrale : copiez une ligne de `sites.json`. Le journal de la mise à jour liste les unités « non placées » avec leur nom exact.

## Méthode
- **En production** : puissance moyenne de la dernière heure complète (API Actual Generation).
- **Indisponible** : arrêts déclarés en cours à cette heure (API Unavailability Additional Information, v7).
- **Reste de la capacité** : « non utilisable » pour le solaire, l'éolien et l'hydraulique au fil de l'eau, « utilisable » pour les autres.
- **Capacité par centrale** : API Generation Installed Capacities (unités de plus de 100 MW) ; à défaut, celle de `sites.json`.
- **Capacité nationale** : même API ; à défaut, valeurs de référence relevées le 31/12/2026.

Source des données : RTE. Fond de carte : IGN, Licence ouverte. Positions des centrales : principalement powerplantmatching (PyPSA, CC BY 4.0), complétées ; DK6 et Donzère-Mondragon sont légèrement décalées pour rester lisibles à côté de Gravelines et du Tricastin.
