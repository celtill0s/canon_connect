# canon_connect

Importe les photos d'un appareil Canon sous KDE, les range et aide à choisir parmi les photos similaires.

1. Les nouveaux fichiers sont copiés dans `jpg/`, `raw/` et `video/`, puis par jour. Rien n'est supprimé sur l'appareil.
2. Une fenêtre montre chaque groupe de photos similaires d'un même jour, avec zoom à 100 %.
3. À la fin, après confirmation, les photos rejetées vont à la corbeille avec leur jumeau RAW.

Un seul fichier Python. Il utilise PyQt6 et `libgphoto2`, déjà présents sur Kubuntu. Ni digiKam ni ExifTool.

## Installation

```bash
./install.sh /chemin/vers/les/photos   # défaut : ~/Pictures/Canon
```

S'il manque quelque chose : `sudo apt install python3-pyqt6 libgphoto2-6t64`.
Ne pas déplacer ce dossier ensuite : `~/.local/bin/tri-photos` est un lien vers lui.

## Utilisation

Brancher l'appareil, puis choisir « Importer et trier les photos » dans la notification KDE. Ou : `tri-photos DOSSIER`.
S'il est en veille, appuyer à mi-course sur le déclencheur, puis « Réessayer ».

| Touche | Action |
|---|---|
| ← → | changer de photo |
| Espace | garder / jeter |
| S | garder seulement celle-ci |
| Z | zoom 100 % |
| Entrée / P | groupe suivant / précédent |

Pour regrouper plus ou moins largement, régler `SIMILAR` en haut de `tri-photos`.

## Test

```bash
python3 test_tri_photos.py
```
