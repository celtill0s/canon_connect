#!/usr/bin/env python3
"""Importe les photos d'un appareil, les range en jpg/raw/video, puis ouvre une
fenêtre pour choisir parmi les photos similaires. JPG et RAW jumeaux partent ensemble.
Usage : tri-photos DOSSIER"""
import ctypes as C
import os
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from PyQt6.QtCore import QEventLoop, QSize, Qt, QTimer
from PyQt6.QtGui import QColor, QIcon, QImage, QImageReader, QKeySequence, QPainter, QPixmap, QShortcut
from PyQt6.QtWidgets import (QApplication, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMessageBox,
                             QProgressDialog, QPushButton, QScrollArea, QVBoxLayout, QWidget)

RAW = {"cr3", "cr2", "crw", "dng", "nef", "arw", "raf", "orf", "rw2"}
JPG = {"jpg", "jpeg", "hif", "heic"}
VIDEO = {"mp4", "mov", "crm"}
IMPORTED = ".tri-photos-importes"
SEEN = ".tri-photos-vus"
GNOME = "GNOME" in os.environ.get("XDG_CURRENT_DESKTOP", "")  # sinon KDE
# (écart maximal en secondes, bits différents admis sur 64), calibré sur 90 photos d'un R10
SIMILAR = ((3, 26), (30, 18), (float("inf"), 10))


# --- Appareil (libgphoto2, déjà installée avec KDE) ---

class CameraError(Exception):
    pass


class FileInfo(C.Structure):
    """CameraFileInfo de gphoto2-camera.h (preview, file, audio)."""
    _fields_ = [("preview", C.c_uint64 * 11),
                ("fields", C.c_int), ("status", C.c_int), ("size", C.c_uint64), ("type", C.c_char * 64),
                ("width", C.c_uint32), ("height", C.c_uint32), ("permissions", C.c_int), ("mtime", C.c_long),
                ("audio", C.c_uint64 * 10)]


class Camera:
    def __init__(self):
        self.lib = C.CDLL("libgphoto2.so.6")
        self.lib.gp_result_as_string.restype = C.c_char_p
        self.lib.gp_context_new.restype = C.c_void_p
        self.context = C.c_void_p(self.lib.gp_context_new())
        self.camera = C.c_void_p()
        self.call("gp_camera_new", C.byref(self.camera))

    def call(self, name, *args):
        code = getattr(self.lib, name)(*args)
        if code < 0:
            raise CameraError(self.lib.gp_result_as_string(code).decode())
        return code

    def open(self):
        self.call("gp_camera_init", self.camera, self.context)

    def close(self):
        self.lib.gp_camera_exit(self.camera, self.context)
        self.lib.gp_camera_unref(self.camera)

    def names(self, function, folder):
        found = C.c_void_p()
        self.call("gp_list_new", C.byref(found))
        try:
            self.call(function, self.camera, folder.encode(), found, self.context)
            name = C.c_char_p()
            result = []
            for i in range(self.call("gp_list_count", found)):
                self.call("gp_list_get_name", found, i, C.byref(name))
                result.append(os.fsdecode(name.value))
            return result
        finally:
            self.lib.gp_list_free(found)

    def files(self, folder="/"):
        for name in self.names("gp_camera_folder_list_files", folder):
            yield folder, name
        for name in self.names("gp_camera_folder_list_folders", folder):
            yield from self.files(f"{folder.rstrip('/')}/{name}")

    def info(self, folder, name):
        info = FileInfo()
        self.call("gp_camera_file_get_info", self.camera, folder.encode(), os.fsencode(name),
                  C.byref(info), self.context)
        # libgphoto2 lit l'heure du R10 comme de l'UTC : revenir à l'heure affichée par l'appareil (EXIF).
        clock = datetime.fromtimestamp(info.mtime, timezone.utc).replace(tzinfo=None)
        return info.size, int(clock.timestamp())

    def download(self, folder, name, path):
        # Écrit au fur et à mesure : une vidéo peut faire plusieurs Go. gp_file_unref ferme le descripteur.
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
        target = C.c_void_p()
        try:
            self.call("gp_file_new_from_fd", C.byref(target), fd)
        except CameraError:
            os.close(fd)
            raise
        try:
            self.call("gp_camera_file_get", self.camera, folder.encode(), os.fsencode(name), 1, target, self.context)
        finally:
            self.lib.gp_file_unref(target)


# --- Fichiers ---

def kind(path):
    ext = Path(path).suffix[1:].lower()
    return "raw" if ext in RAW else "jpg" if ext in JPG else "video" if ext in VIDEO else "autres"


def read_lines(path):
    return set(path.read_text().splitlines()) if path.exists() else set()


def import_photos(camera, root, progress):
    """Copie les nouveaux fichiers. Renvoie (nombre importé, fichiers refusés)."""
    # Sans ce journal, les photos jetées au tri reviendraient au branchement suivant.
    done = read_lines(root / IMPORTED)
    count, refused = 0, []
    files = list(camera.files())
    for i, (folder, name) in enumerate(files):
        progress(i, len(files))
        size, mtime = camera.info(folder, name)
        key = f"{folder}/{name}|{size}|{mtime}"
        if key in done:
            continue
        dest = root / kind(name) / datetime.fromtimestamp(mtime).strftime("%Y%m%d") / name
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            part = dest.with_name(name + ".part")
            camera.download(folder, name, part)
            if part.stat().st_size != size:
                part.unlink()
                refused.append(f"{name} : copie incomplète")
                continue
            os.utime(part, (mtime, mtime))
            part.rename(dest)
            count += 1
        elif dest.stat().st_size != size:
            refused.append(f"{name} : un autre fichier du même nom existe dans {dest.parent.relative_to(root)}")
            continue
        with (root / IMPORTED).open("a") as f:
            f.write(key + "\n")
    return count, refused


def photos_by_day(root):
    """{jour: {nom sans extension: [jpg et/ou raw]}}, le JPG en premier."""
    days = {}
    for folder in ("jpg", "raw"):
        for p in sorted((root / folder).glob("*/*")):
            if kind(p) == folder:
                days.setdefault(p.parent.name, {}).setdefault(p.stem, []).append(p)
    return days


def load(path, size=None):
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    if size and reader.size().isValid():
        reader.setScaledSize(reader.size().scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio))
    return reader.read()


def fingerprint(path):
    """Empreinte dHash de 64 bits, ou None si l'image est illisible."""
    image = load(path, 128)
    if image.isNull():
        return None
    image = image.scaled(9, 8, transformMode=Qt.TransformationMode.SmoothTransformation)
    grey = [[image.pixelColor(x, y).lightness() for x in range(9)] for y in range(8)]
    return sum((row[x] > row[x + 1]) << (8 * y + x) for y, row in enumerate(grey) for x in range(8))


def alike(a, b):
    """a et b : (empreinte, date)."""
    allowed = next(bits for seconds, bits in SIMILAR if abs(a[1] - b[1]) <= seconds)
    return (a[0] ^ b[0]).bit_count() <= allowed


def similar_groups(root, progress):
    """Groupes de photos similaires d'un même jour, chaque photo étant [jpg, raw]."""
    seen = read_lines(root / SEEN)
    days = [list(day.values()) for day in photos_by_day(root).values()
            if any(str(f[0].relative_to(root)) not in seen for f in day.values())]
    total, done, result = sum(map(len, days)), 0, []
    with ThreadPoolExecutor(4) as pool:
        for day in days:
            groups = []
            for photo, mark in zip(day, pool.map(lambda f: fingerprint(f[0]), day)):
                progress(done, total)
                done += 1
                if mark is None:
                    continue
                current = (mark, photo[0].stat().st_mtime)
                for group in groups:
                    if alike(group["last"], current):
                        group["photos"].append(photo)
                        group["last"] = current
                        break
                else:
                    groups.append({"last": current, "photos": [photo]})
            result += [g["photos"] for g in groups if len(g["photos"]) > 1]
    return result, [str(f[0].relative_to(root)) for day in days for f in day]


def trash(root, files):
    """Déplace dans root/trash. Renvoie les fichiers refusés."""
    failed = []
    for f in files:
        dest = root / "trash" / f.relative_to(root)
        if dest.exists():  # ne rien écraser
            failed.append(f)
        elif f.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            f.rename(dest)
    return failed


# --- Fenêtre ---

class Cancelled(Exception):
    pass


def with_progress(text, work):
    """Exécute work(progress) hors du fil graphique, avec une barre de progression."""
    dialog = QProgressDialog(text, "Annuler", 0, 0)
    dialog.setWindowTitle("Tri photos")
    dialog.setMinimumDuration(0)
    dialog.setAutoReset(False)
    state = {"step": (0, 0)}

    def progress(done, total):
        if state.get("cancelled"):
            raise Cancelled
        state["step"] = (done, total)

    def run():
        try:
            state["result"] = work(progress)
        except BaseException as e:
            state["error"] = e

    def tick():
        state["cancelled"] = dialog.wasCanceled()
        if not thread.is_alive():
            loop.quit()
        elif not dialog.wasCanceled():
            done, total = state["step"]
            dialog.setMaximum(total)
            dialog.setValue(done)
            dialog.setLabelText(f"{text}\n{done} / {total}" if total else text)

    thread = threading.Thread(target=run)
    loop, timer = QEventLoop(), QTimer()
    timer.timeout.connect(tick)
    dialog.show()
    thread.start()
    timer.start(100)
    loop.exec()
    timer.stop()
    dialog.close()
    if "error" in state:
        raise state["error"]
    return state["result"]


class Sorter(QWidget):
    def __init__(self, root, groups, reviewed):
        super().__init__()
        self.root, self.groups, self.reviewed = root, groups, reviewed
        self.index, self.rejected, self.full_size, self.finished = 0, set(), False, False
        self.picture = QImage()
        self.setWindowTitle("Tri photos")
        self.resize(1300, 900)

        self.title = QLabel()
        self.view = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.scroll = QScrollArea(widgetResizable=True, alignment=Qt.AlignmentFlag.AlignCenter)
        self.scroll.setWidget(self.view)
        self.strip = QListWidget(viewMode=QListWidget.ViewMode.IconMode, movement=QListWidget.Movement.Static,
                                 iconSize=QSize(180, 130))
        self.strip.setWrapping(False)
        self.strip.setFixedHeight(200)
        self.strip.currentRowChanged.connect(self.show_photo)
        self.strip.itemDoubleClicked.connect(lambda _: self.toggle())

        buttons = QHBoxLayout()
        for text, key, action in (("Précédent (P)", "P", lambda: self.go(-1)),
                                  ("Garder / jeter (Espace)", "Space", self.toggle),
                                  ("Garder seulement celle-ci (S)", "S", self.keep_only),
                                  ("Tout jeter (T)", "T", self.reject_all),
                                  ("Zoom 100 % (Z)", "Z", self.zoom),
                                  ("Groupe suivant (Entrée)", "Return", lambda: self.go(1))):
            button = QPushButton(text, focusPolicy=Qt.FocusPolicy.NoFocus)
            button.clicked.connect(action)
            QShortcut(QKeySequence(key), self, action)
            buttons.addWidget(button)
        QShortcut(QKeySequence("Enter"), self, lambda: self.go(1))

        layout = QVBoxLayout(self)
        layout.addWidget(self.title)
        layout.addWidget(self.scroll, 1)
        layout.addWidget(self.strip)
        layout.addLayout(buttons)
        self.show_group()

    @property
    def group(self):
        return self.groups[self.index]

    def show_group(self):
        self.strip.clear()
        for photo in self.group:
            item = QListWidgetItem(photo[0].stem + (" + RAW" if len(photo) > 1 else ""))
            item.setData(Qt.ItemDataRole.UserRole, QPixmap.fromImage(load(photo[0], 180)))
            self.strip.addItem(item)
        self.refresh()
        self.strip.setCurrentRow(0)
        self.strip.setFocus()

    def refresh(self):
        kept = 0
        for i, photo in enumerate(self.group):
            item = self.strip.item(i)
            pixmap = QPixmap(item.data(Qt.ItemDataRole.UserRole))
            name = photo[0].stem + (" + RAW" if len(photo) > 1 else "")
            if photo[0] in self.rejected:
                painter = QPainter(pixmap)
                painter.fillRect(pixmap.rect(), QColor(160, 0, 0, 150))
                painter.end()
                item.setText(f"JETER {name}")
            else:
                kept += 1
                item.setText(name)
            item.setIcon(QIcon(pixmap))
        self.title.setText(f"Groupe {self.index + 1} / {len(self.groups)} — {kept} gardée(s) sur "
                           f"{len(self.group)} — {len(self.rejected)} photo(s) à jeter au total")

    def show_photo(self, row):
        if row >= 0:
            self.picture = load(self.group[row][0])
            self.draw()

    def draw(self):
        if self.picture.isNull():
            self.view.setText("Image illisible")
            return
        pixmap = QPixmap.fromImage(self.picture)
        if not self.full_size:
            pixmap = pixmap.scaled(self.scroll.viewport().size(), Qt.AspectRatioMode.KeepAspectRatio,
                                   Qt.TransformationMode.SmoothTransformation)
        self.view.setMinimumSize(pixmap.size() if self.full_size else QSize(1, 1))
        self.view.setPixmap(pixmap)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self.full_size:
            QTimer.singleShot(0, self.draw)

    def zoom(self):
        self.full_size = not self.full_size
        self.draw()
        if self.full_size:
            QApplication.processEvents()
            for bar in (self.scroll.horizontalScrollBar(), self.scroll.verticalScrollBar()):
                bar.setValue(bar.maximum() // 2)

    def toggle(self):
        self.rejected ^= {self.group[self.strip.currentRow()][0]}
        self.refresh()

    def keep_only(self):
        chosen = self.group[self.strip.currentRow()][0]
        self.rejected |= {p[0] for p in self.group}
        self.rejected.discard(chosen)
        self.refresh()

    def reject_all(self):
        """Jette tout le groupe ; un second appui garde tout."""
        photos = {p[0] for p in self.group}
        self.rejected = self.rejected - photos if photos <= self.rejected else self.rejected | photos
        self.refresh()

    def go(self, step):
        if self.index + step == len(self.groups):
            self.finish()
        elif self.index + step >= 0:
            self.index += step
            self.show_group()

    def files_to_trash(self):
        return [f for g in self.groups for photo in g if photo[0] in self.rejected for f in photo]

    def finish(self):
        files = self.files_to_trash()
        if files and QMessageBox.question(
                self, "Tri photos", f"Jeter {len(self.rejected)} photo(s), "
                f"soit {len(files)} fichier(s) avec les RAW ?\n\nIls iront dans : "
                # Dans Docker, root vaut /photos : montrer le vrai dossier.
                f"{os.environ.get('PHOTOS_DIR', self.root)}/trash") != QMessageBox.StandardButton.Yes:
            return
        failed = trash(self.root, files)
        if failed:
            QMessageBox.warning(self, "Tri photos", "Non déplacés, déjà présents dans trash :\n" + "\n".join(map(str, failed[:20])))
        else:
            mark_seen(self.root, self.reviewed)
        self.finished = True
        self.close()

    def closeEvent(self, event):
        if not self.finished and self.rejected and QMessageBox.question(
                self, "Tri photos", "Quitter sans rien jeter ? Tes choix seront perdus."
                ) != QMessageBox.StandardButton.Yes:
            event.ignore()


def mark_seen(root, names):
    with (root / SEEN).open("a") as f:
        f.writelines(n + "\n" for n in sorted(set(names) - read_lines(root / SEEN)))


def release_camera():
    """GNOME monte l'appareil au branchement, ce qui bloque l'accès USB."""
    if shutil.which("gio"):
        subprocess.run(["gio", "mount", "--unmount-scheme", "gphoto2"], stderr=subprocess.DEVNULL, timeout=20)


def connect():
    """Appareil prêt, ou None pour trier sans importer."""
    while True:
        release_camera()
        camera = Camera()
        try:
            camera.open()
            return camera
        except CameraError as e:
            camera.close()
            box = QMessageBox(QMessageBox.Icon.Question, "Tri photos",
                              f"Appareil inaccessible : {e}.\nIl est peut-être en veille : appuie à mi-course sur le "
                              "déclencheur, puis réessaie.\n"
                              + ("Éjecte-le aussi dans Fichiers, sans le débrancher." if GNOME
                                 else "Ferme aussi Dolphin s'il l'affiche."))
            retry = box.addButton("Réessayer", QMessageBox.ButtonRole.AcceptRole)
            skip = box.addButton("Trier sans importer", QMessageBox.ButtonRole.ActionRole)
            box.addButton("Annuler", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() == skip:
                return None
            if box.clickedButton() != retry:
                raise Cancelled from e


def run_import(root):
    camera = connect()
    if camera is None:
        return
    try:
        count, refused = with_progress("Import des photos…", lambda p: import_photos(camera, root, p))
    finally:
        camera.close()
    if refused:
        QMessageBox.warning(None, "Tri photos", f"{count} fichier(s) importé(s), {len(refused)} refusé(s) :\n"
                            + "\n".join(refused[:20]))


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    root = Path(sys.argv[1]).resolve()
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    try:
        # Ne pas créer le dossier : un disque non monté ferait importer au mauvais endroit.
        if not root.is_dir():
            raise OSError(f"Dossier absent : {root}")
        run_import(root)
        groups, reviewed = with_progress("Recherche des photos similaires…", lambda p: similar_groups(root, p))
        if not groups:
            mark_seen(root, reviewed)
            QMessageBox.information(None, "Tri photos", "Terminé : aucune nouvelle photo similaire à trier.")
            return
        window = Sorter(root, groups, reviewed)
        window.show()
        app.setQuitOnLastWindowClosed(True)
        app.exec()
    except Cancelled:
        pass
    except (OSError, CameraError, subprocess.TimeoutExpired) as e:
        QMessageBox.critical(None, "Tri photos", f"Arrêt : {e}\nRelance pour reprendre.")
        sys.exit(1)


if __name__ == "__main__":
    main()
