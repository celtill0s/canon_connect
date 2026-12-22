#!/bin/bash
# Usage : ./install.sh [dossier_des_photos]
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
dest=$(realpath -m "${1:-$HOME/Pictures/Canon}")
conf="$HOME/.config/Rapid Photo Downloader/Rapid Photo Downloader.conf"
actions="$HOME/.local/share/solid/actions"

for cmd in rapid-photo-downloader digikam kdialog gio; do
    command -v "$cmd" >/dev/null || echo "Manquant : $cmd (voir README)" >&2
done

mkdir -p "$HOME/.local/bin" "$actions" "$(dirname "$conf")"
ln -sfn "$here/tri-photos" "$HOME/.local/bin/tri-photos"

cat > "$actions/tri-photos.desktop" <<END
[Desktop Entry]
X-KDE-Solid-Predicate=Camera.supportedDrivers == 'gphoto'
Type=Service
Actions=open;

[Desktop Action open]
Exec=$HOME/.local/bin/tri-photos
Icon=camera-photo
Name=Importer et trier les photos
END

if [ -e "$conf" ]; then
    echo "Réglages Rapid Photo Downloader existants conservés : $conf"
else
    mkdir -p "$dest/video"
    cat > "$conf" <<END
[Automation]
auto_exit=true

[Rename]
photo_download_folder=$dest
photo_subfolder=Filename, Extension, lowercase, /, , , Date time, Image date, YYYYMMDD
video_download_folder=$dest/video
video_subfolder=Date time, Video date, YYYYMMDD
END
    echo "Photos importées dans : $dest"
fi
