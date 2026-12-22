#!/bin/bash
# Usage : ./install.sh [dossier_des_photos]
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
dest=$(realpath -m "${1:-$HOME/Pictures/Canon}")
actions="$HOME/.local/share/solid/actions"

python3 -c 'import ctypes, PyQt6.QtWidgets; ctypes.CDLL("libgphoto2.so.6")' ||
    { echo "Il manque PyQt6 ou libgphoto2 (voir README)" >&2; exit 1; }

mkdir -p "$HOME/.local/bin" "$actions" "$dest"
ln -sfn "$here/tri-photos" "$HOME/.local/bin/tri-photos"
cat > "$actions/tri-photos.desktop" <<END
[Desktop Entry]
X-KDE-Solid-Predicate=Camera.supportedDrivers == 'gphoto'
Type=Service
Actions=open;

[Desktop Action open]
Exec="$HOME/.local/bin/tri-photos" "$dest"
Icon=camera-photo
Name=Importer et trier les photos
END
echo "Photos importées dans : $dest"
