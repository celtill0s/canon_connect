# canon_connect

Importe les photos d'un appareil Canon sous KDE, les range par type et garde les paires JPG/RAW cohérentes pendant le tri.

1. [Rapid Photo Downloader](https://damonlynch.net/rapid/) copie les fichiers dans `jpg/`, `cr3/` et `video/`, puis par jour.
2. [digiKam](https://www.digikam.org/) s'ouvre pour chercher les doublons et photos similaires.
3. À la fermeture de digiKam, si le JPG ou le RAW d'une paire a été supprimé, `tri-photos` propose de mettre l'autre à la corbeille.

Un RAW sans JPG (ou l'inverse) au moment de l'import n'est jamais touché. Rien n'est supprimé sur l'appareil.

## Installation

```bash
sudo apt install rapid-photo-downloader digikam kdialog libglib2.0-bin
./install.sh /chemin/vers/les/photos   # défaut : ~/Pictures/Canon
```

Ne pas déplacer ce dossier ensuite : `~/.local/bin/tri-photos` est un lien vers lui.

## Utilisation

Brancher l'appareil, puis choisir « Importer et trier les photos » dans la notification KDE. On peut aussi lancer `tri-photos`.
Fermer Dolphin s'il affiche l'appareil : il peut bloquer l'accès USB.

Au premier lancement de digiKam, choisir le dossier des photos comme collection. Chercher les doublons dans `jpg/` seulement, sinon les paires JPG/RAW ressortent comme doublons.

## Test

```bash
./tri-photos --test
```
