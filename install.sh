#!/bin/bash
# Usage : ./install.sh [dossier_des_photos]
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
dest=$(realpath -m "${1:-$HOME/Pictures/Canon}")
data="${XDG_DATA_HOME:-$HOME/.local/share}"

python3 -c 'import PyQt6.QtWidgets' 2>/dev/null ||
    { echo "Il manque PyQt6 : sudo apt install python3-pyqt6" >&2; exit 1; }
{ python3 -c 'import PyQt6.QtMultimedia' && command -v ffmpeg; } >/dev/null 2>&1 ||
    echo "Pour lire les vidéos : sudo apt install ffmpeg python3-pyqt6.qtmultimedia" >&2
python3 -c 'import ctypes; ctypes.CDLL("libgphoto2.so.6")' 2>/dev/null ||
    { echo "Il manque libgphoto2 : sudo apt install gphoto2" >&2; exit 1; }

mkdir -p "$HOME/.local/bin" "$dest"
ln -sfn "$here/src/tri_photos.py" "$HOME/.local/bin/tri-photos"
exec_line="Exec=\"$HOME/.local/bin/tri-photos\" \"$dest\""

case "${XDG_CURRENT_DESKTOP:-}" in
*GNOME*)
    # x-content/image-dcf : type que GNOME donne à un appareil photo branché.
    mkdir -p "$data/applications"
    cat > "$data/applications/tri-photos.desktop" <<END
[Desktop Entry]
Type=Application
Name=Importer et trier les photos
$exec_line
Icon=camera-photo
Categories=Graphics;Photography;
MimeType=x-content/image-dcf;
END
    if command -v update-desktop-database >/dev/null; then
        update-desktop-database "$data/applications"
    fi
    echo "Bureau GNOME : lanceur ajouté au menu des applications." ;;
*)  # KDE, et par défaut
    mkdir -p "$data/solid/actions"
    cat > "$data/solid/actions/tri-photos.desktop" <<END
[Desktop Entry]
X-KDE-Solid-Predicate=Camera.supportedDrivers == 'gphoto'
Type=Service
Actions=open;

[Desktop Action open]
$exec_line
Icon=camera-photo
Name=Importer et trier les photos
END
    echo "Bureau KDE : action ajoutée à la notification de branchement." ;;
esac
echo "Photos importées dans : $dest"
