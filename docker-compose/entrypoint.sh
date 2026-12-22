#!/bin/sh
set -eu
fail() { echo "Erreur : $1" >&2; exit 1; }

[ -w "$PHOTOS" ] || fail "$PHOTOS absent ou non accessible en écriture (il doit être dans PICTURES ; vérifier aussi PUID et PGID)"
[ -S "$WAYLAND_DISPLAY" ] || fail "écran Wayland introuvable : lancer depuis une session graphique"
[ -d /dev/bus/usb ] || fail "USB inaccessible"

exec "$@"
