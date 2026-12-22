# canon_connect

Importe les photos d'un appareil Canon sous KDE ou GNOME, les range et aide à choisir parmi les photos similaires.

1. Les nouveaux fichiers sont copiés dans `JPG/`, `CR3/` et `video/`, puis par jour. Rien n'est supprimé sur l'appareil.
2. Une fenêtre propose le tri en deux étapes, avec zoom à 100 % : d'abord les photos similaires, puis toutes les autres.
3. À la fin, après confirmation, les photos rejetées vont dans `trash/`, dans le dossier des photos, avec leur jumeau RAW. À vider soi-même.

Écrit en Python avec PyQt6 et `libgphoto2`. Ni digiKam ni ExifTool.

```
src/tri_photos.py      le programme
tests/                 les tests
docker-compose/        lancement avec Docker
install.sh             installation sans Docker
```

## Avec Docker

Il faut une session graphique Wayland (par défaut sur Ubuntu et Kubuntu récents). L'appareil doit être allumé et branché.

```bash
cd docker-compose
docker compose up --build                       # photos dans ~/Pictures/Photos
PHOTOS=/autre/dossier docker compose up --build
```

La fenêtre s'ouvre sur le bureau. Le dossier des photos doit déjà exister ; on peut fixer `PHOTOS` dans un fichier `docker-compose/.env`.
Si l'identifiant utilisateur n'est pas 1000, ajouter `PUID` et `PGID` (voir `id`).

Sous GNOME, éjecter d'abord l'appareil dans Fichiers, sans le débrancher : le conteneur ne peut pas le faire.

## Sans Docker

Ubuntu ou Kubuntu 24.04 minimum (PyQt6 n'est pas dans les dépôts de 22.04).

```bash
./install.sh /chemin/vers/les/photos   # défaut : ~/Pictures/Canon
```

L'installateur détecte le bureau (GNOME, sinon KDE par défaut) et indique le paquet à ajouter s'il en manque un.
Relancer `install.sh` en cas de changement de bureau.
Ne pas déplacer ce dossier ensuite : `~/.local/bin/tri-photos` est un lien vers lui.

## Utilisation

Brancher l'appareil, puis choisir « Importer et trier les photos » :

- KDE : dans la notification de branchement.
- GNOME : dans la notification si elle le propose, sinon dans le menu des applications. L'appareil est démonté automatiquement de Fichiers.

Ou : `tri-photos DOSSIER`.

S'il est en veille, appuyer à mi-course sur le déclencheur, puis « Réessayer ».

| Touche | Action |
|---|---|
| ← → | changer de photo |
| C | comparer jusqu'à 4 photos côte à côte, zoom synchronisé |
| Molette, glisser | zoomer, se déplacer |
| F | plein écran (Échap pour sortir) |
| Espace | garder / jeter |
| S | garder seulement celle-ci (photos similaires) |
| T | tout jeter dans ce groupe (second appui : tout garder) |
| Z ou double-clic | zoom 100 % |
| Entrée / P | groupe suivant / précédent |

S'il n'y a rien de nouveau à importer, ou sans appareil (bouton « Ouvrir mes photos »), le dossier des photos s'ouvre avec ses
sous-dossiers : `Entrée` ou double-clic pour voir en grand, `Espace` pour marquer, `Suppr` pour déplacer les photos marquées dans `trash/`.
Le JPG et le CR3 d'une même photo partent ensemble, avec leurs réglages `.xmp` ; un fichier sans jumeau part seul.

Pour trier un dossier déjà importé (contenant `JPG/` et `CR3/`) sans l'appareil : `SANS_IMPORT=1 tri-photos DOSSIER`,
ou `SANS_IMPORT=1 PHOTOS=DOSSIER docker compose up`.

Sous GNOME, les HEIC et les RAW sans JPG sont importés mais peuvent manquer au tri, faute de module pour les afficher.

Pour regrouper plus ou moins largement, régler `SIMILAR` en haut de `src/tri_photos.py`.

## Test

```bash
python3 tests/test_tri_photos.py
cd docker-compose && docker compose run --rm -e QT_QPA_PLATFORM=offscreen tri-photos python3 /app/tests/test_tri_photos.py
```
