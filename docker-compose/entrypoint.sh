#!/bin/sh
set -eu
fail() { echo "Erreur : $1" >&2; exit 1; }

[ -w /photos ] || fail "dossier des photos non accessible en écriture (vérifier PHOTOS, PUID et PGID)"
[ -S "$WAYLAND_DISPLAY" ] || fail "écran Wayland introuvable : lancer depuis une session graphique"
[ -d /dev/bus/usb ] || fail "USB inaccessible"

exec "$@"
