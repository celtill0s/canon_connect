#!/usr/bin/env python3
"""Importe les photos d'un appareil, les range en JPG/CR3/video, puis ouvre une
fenêtre pour choisir parmi les photos similaires. JPG et RAW jumeaux partent ensemble.
Usage : tri-photos DOSSIER (SANS_IMPORT=1 pour trier sans l'appareil)"""
import ctypes as C
import os
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from PyQt6.QtCore import QEventLoop, QPointF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QImageIOHandler, QImageReader, QKeySequence, QPainter, QPixmap, QShortcut
from PyQt6.QtWidgets import (QApplication, QFrame, QGraphicsScene, QGraphicsView, QGridLayout, QHBoxLayout, QLabel,
                             QListWidget, QListWidgetItem, QMessageBox, QProgressDialog, QPushButton, QVBoxLayout,
                             QWidget)

RAW = {"cr3", "cr2", "crw", "dng", "nef", "arw", "raf", "orf", "rw2"}
JPG = {"jpg", "jpeg", "hif", "heic"}
VIDEO = {"mp4", "mov", "crm"}
IMPORTED = ".tri-photos-importes"
SEEN = ".tri-photos-vus"
PAGE = 20  # photos non similaires affichées à la fois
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
    return "CR3" if ext in RAW else "JPG" if ext in JPG else "video" if ext in VIDEO else "autres"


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
    for folder in ("JPG", "CR3"):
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


def review_groups(root, progress):
    """[(similaires ?, photos)] : étape 1, tous les groupes similaires ; étape 2, les autres photos.
    Une photo est [jpg, raw]."""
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
            result += [(True, g["photos"]) for g in groups if len(g["photos"]) > 1]
            others = [g["photos"][0] for g in groups if len(g["photos"]) == 1]
            result += [(False, others[i:i + PAGE]) for i in range(0, len(others), PAGE)]
    result.sort(key=lambda group: not group[0])  # tri stable : l'ordre des jours est gardé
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


STYLE = """
QWidget { background: #181818; color: #e6e6e6; font-size: 14px; }
QPushButton { background: #303030; border: 1px solid #484848; border-radius: 6px; padding: 9px 12px; }
QPushButton:disabled { color: #707070; }
QPushButton:hover { background: #404040; }
QPushButton:checked { background: #1f5f99; }
QPushButton#reject { background: #7a2424; }
QPushButton#next { background: #1f6b3a; }
QListWidget { border: none; }
QListWidget::item { padding: 4px; border-radius: 6px; }
QListWidget::item:selected { background: #1f5f99; color: white; }
"""


class PhotoView(QGraphicsView):
    """Une photo : molette pour zoomer, glisser pour se déplacer, double-clic pour 100 %."""
    selected = pyqtSignal()
    moved = pyqtSignal()

    def __init__(self):
        super().__init__(frameShape=QFrame.Shape.NoFrame, focusPolicy=Qt.FocusPolicy.NoFocus,
                         dragMode=QGraphicsView.DragMode.ScrollHandDrag,
                         renderHints=QPainter.RenderHint.SmoothPixmapTransform)
        for set_policy in (self.setHorizontalScrollBarPolicy, self.setVerticalScrollBarPolicy):
            set_policy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setScene(QGraphicsScene(self))
        self.path, self.item, self.fitted, self.sharp = None, None, True, False
        self.badge = QLabel("JETÉE", self)
        self.badge.setStyleSheet("background: #b02020; color: white; font-weight: bold; padding: 6px 12px;")
        self.badge.move(12, 12)

    def show_photo(self, path):
        if path == self.path:
            return
        self.path, self.item, self.sharp = path, None, False
        self.scene().clear()
        reader = QImageReader(str(path))
        size = reader.size()
        if reader.transformation().value & QImageIOHandler.Transformation.TransformationRotate90.value:
            size.transpose()
        pixmap = QPixmap.fromImage(load(path, 2560))  # aperçu rapide ; pleine définition au zoom
        if pixmap.isNull():
            self.scene().addText("Image illisible").setDefaultTextColor(QColor("white"))
            return
        self.item = self.scene().addPixmap(pixmap)
        self.item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self.item.setScale(size.width() / pixmap.width() if size.isValid() else 1)
        self.setSceneRect(self.item.sceneBoundingRect())
        self.fit()

    def fit(self):
        self.fitted = True
        self.fitInView(self.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def fit_scale(self):
        area, view = self.sceneRect(), self.viewport().size()
        return min(view.width() / max(1, area.width()), view.height() / max(1, area.height()))

    def set_scale(self, scale):
        if scale <= self.fit_scale() * 1.01:
            self.fit()
            return
        self.fitted = False
        if self.item and not self.sharp:
            self.sharp = True
            image = load(self.path)
            if not image.isNull():
                self.item.setPixmap(QPixmap.fromImage(image))
                self.item.setScale(self.sceneRect().width() / image.width())
        factor = scale / self.transform().m11()
        self.scale(factor, factor)

    def position(self):
        """(zoom par rapport à l'image entière, centre en fraction de l'image)."""
        area, centre = self.sceneRect(), self.mapToScene(self.viewport().rect().center())
        return (1 if self.fitted else self.transform().m11() / self.fit_scale(),
                centre.x() / max(1, area.width()), centre.y() / max(1, area.height()))

    def set_position(self, position):
        zoom, x, y = position
        self.set_scale(zoom * self.fit_scale())
        if not self.fitted:
            self.centerOn(QPointF(x * self.sceneRect().width(), y * self.sceneRect().height()))

    def toggle_full_size(self):
        if self.fitted:
            self.set_scale(1 / self.devicePixelRatioF())
        else:
            self.fit()
        self.moved.emit()

    def wheelEvent(self, event):
        steps = event.angleDelta().y() / 120
        if steps:
            self.set_scale(min(self.transform().m11() * 1.25 ** steps, 4))
            self.moved.emit()

    def mousePressEvent(self, event):
        self.selected.emit()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        if event.buttons() & Qt.MouseButton.LeftButton and not self.fitted:
            self.moved.emit()

    def mouseDoubleClickEvent(self, event):
        self.toggle_full_size()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.fitted:
            self.fit()


class Sorter(QWidget):
    def __init__(self, root, groups, reviewed):
        super().__init__()
        self.root, self.groups, self.reviewed = root, groups, reviewed
        self.index, self.rejected, self.finished = 0, set(), False
        self.setWindowTitle("Tri photos")
        self.setStyleSheet(STYLE)
        self.resize(1300, 900)

        self.title = QLabel()
        self.views = [PhotoView() for _ in range(4)]
        grid = QGridLayout(spacing=6)
        for i, view in enumerate(self.views):
            view.hide()
            view.selected.connect(lambda i=i: self.strip.setCurrentRow(self.first_shown() + i))
            view.moved.connect(lambda view=view: self.follow(view))
            grid.addWidget(view, i // 2, i % 2)
        self.strip = QListWidget(viewMode=QListWidget.ViewMode.IconMode, movement=QListWidget.Movement.Static,
                                 iconSize=QSize(150, 100))
        self.strip.setWrapping(False)
        self.strip.setFixedHeight(155)
        self.strip.currentRowChanged.connect(self.show_photos)

        buttons = QHBoxLayout()
        for name, text, key, action in (
                ("previous", "◀ Précédent (P)", "P", lambda: self.go(-1)),
                ("compare", "Comparer (C)", "C", self.toggle_compare),
                ("zoom", "Zoom 100 % (Z)", "Z", self.zoom),
                ("fullscreen", "Plein écran (F)", "F", self.toggle_fullscreen),
                ("only", "Garder seulement celle-ci (S)", "S", self.keep_only),
                ("reject", "Garder / jeter (Espace)", "Space", self.toggle),
                ("reject", "Tout jeter (T)", "T", self.reject_all),
                ("next", "Groupe suivant (Entrée) ▶", "Return", lambda: self.go(1))):
            button = QPushButton(text, objectName=name, focusPolicy=Qt.FocusPolicy.NoFocus)
            button.clicked.connect(lambda _, action=action: action())
            QShortcut(QKeySequence(key), self, action)
            buttons.addWidget(button)
            if name == "compare":
                button.setCheckable(True)
                self.compare = button
            if name == "only":
                self.only = button
            if name == "next":
                self.next = button
        QShortcut(QKeySequence("Enter"), self, lambda: self.go(1))
        QShortcut(QKeySequence("Escape"), self, lambda: self.isFullScreen() and self.toggle_fullscreen())
        self.compare.clicked.disconnect()
        self.compare.toggled.connect(lambda _: self.show_photos())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.addWidget(self.title)
        layout.addLayout(grid, 1)
        layout.addWidget(self.strip)
        layout.addLayout(buttons)
        self.show_group()

    @property
    def group(self):
        return self.groups[self.index][1]

    def show_group(self):
        self.strip.blockSignals(True)
        self.strip.clear()
        for photo in self.group:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, QPixmap.fromImage(load(photo[0], 150)))
            self.strip.addItem(item)
        self.strip.setCurrentRow(0)
        self.strip.blockSignals(False)
        self.strip.setFocus()
        similar = self.groups[self.index][0]
        self.only.setEnabled(similar)
        if self.index + 1 == len(self.groups):
            self.next.setText("Terminer (Entrée) ✔")
        elif similar and not self.groups[self.index + 1][0]:
            self.next.setText("Passer à l'étape 2 (Entrée) ▶")
        else:
            self.next.setText("Groupe suivant (Entrée) ▶")
        for view in self.views:  # nouveau groupe : revenir à la photo entière
            view.fit()
        self.show_photos()

    def first_shown(self):
        row = max(0, self.strip.currentRow())
        return row // 4 * 4 if self.compare.isChecked() else row

    def shown(self):
        count = 4 if self.compare.isChecked() else 1
        return self.group[self.first_shown():self.first_shown() + count]

    def show_photos(self, _=None):
        photos = self.shown()
        position = self.views[0].position()  # garder le même zoom d'une photo à l'autre
        for i, view in enumerate(self.views):
            view.setVisible(i < len(photos))
        self.layout().activate()
        for view, photo in zip(self.views, photos):
            if view.path != photo[0]:
                view.show_photo(photo[0])
            view.set_position(position)
        self.refresh()

    def refresh(self):
        for i, photo in enumerate(self.group):
            item = self.strip.item(i)
            pixmap = QPixmap(item.data(Qt.ItemDataRole.UserRole))
            if photo[0] in self.rejected:
                painter = QPainter(pixmap)
                painter.fillRect(pixmap.rect(), QColor(160, 0, 0, 150))
                painter.end()
            item.setText(("JETÉE " if photo[0] in self.rejected else "") + photo[0].stem)
            icon = QIcon(pixmap)
            icon.addPixmap(pixmap, QIcon.Mode.Selected)  # pas de voile bleu sur la photo choisie
            item.setIcon(icon)
        current = self.group[max(0, self.strip.currentRow())]
        for view, photo in zip(self.views, self.shown()):
            view.badge.setVisible(photo[0] in self.rejected)
            border = "#3d9be9" if self.compare.isChecked() and photo is current else "#181818"
            view.setStyleSheet(f"PhotoView {{ border: 3px solid {border}; }}")
        kept = sum(p[0] not in self.rejected for p in self.group)
        taken = datetime.fromtimestamp(current[0].stat().st_mtime).strftime("%d/%m/%Y %H:%M:%S")
        similar = self.groups[self.index][0]
        first = sum(s for s, _ in self.groups)  # nombre de groupes de l'étape 1
        step, number, total = (("Étape 1 : doublons", self.index + 1, first) if similar else
                               ("Étape 2 : autres photos", self.index + 1 - first, len(self.groups) - first))
        self.title.setText(f"<b>{step}, groupe {number} / {total}</b> &nbsp;·&nbsp; {current[0].stem}"
                           f"{' + RAW' if len(current) > 1 else ''} &nbsp;·&nbsp; {taken} &nbsp;·&nbsp; "
                           f"{kept} gardée(s) sur {len(self.group)} &nbsp;·&nbsp; {len(self.rejected)} à jeter au total")

    def follow(self, source):
        for view in self.views:
            if view is not source and view.isVisible():
                view.set_position(source.position())

    def toggle_compare(self):
        self.compare.toggle()

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.showMaximized()
        else:
            self.showFullScreen()

    def zoom(self):
        self.views[self.strip.currentRow() - self.first_shown()].toggle_full_size()

    def toggle(self):
        self.rejected ^= {self.group[self.strip.currentRow()][0]}
        self.refresh()

    def keep_only(self):
        if not self.groups[self.index][0]:
            return  # photos différentes : une seule touche jetterait toutes les autres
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
        return [f for _, g in self.groups for photo in g if photo[0] in self.rejected for f in photo]

    def finish(self):
        files = self.files_to_trash()
        # Dans Docker, root vaut /photos : montrer le vrai dossier.
        folder = f"{os.environ.get('PHOTOS_DIR', self.root)}/trash"
        if files and QMessageBox.question(
                self, "Tri photos", f"Jeter {len(self.rejected)} photo(s), soit {len(files)} fichier(s) avec les RAW ?"
                f"\n\nIls iront dans : {folder}") != QMessageBox.StandardButton.Yes:
            return
        failed = trash(self.root, files)
        summary = f"Tri terminé : {len(files) - len(failed)} fichier(s) déplacé(s) dans {folder}"
        if failed:
            summary += (f"\n{len(failed)} non déplacé(s), déjà présent(s) dans trash :\n"
                        + "\n".join(str(f.relative_to(self.root)) for f in failed[:20]))
        else:
            mark_seen(self.root, self.reviewed)
        print(summary)
        QMessageBox.information(self, "Tri photos", summary)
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
        if os.environ.get("SANS_IMPORT") != "1":
            run_import(root)
        groups, reviewed = with_progress("Analyse des photos…", lambda p: review_groups(root, p))
        if not groups:
            mark_seen(root, reviewed)
            print("Terminé : aucune nouvelle photo à trier.")
            QMessageBox.information(None, "Tri photos", "Terminé : aucune nouvelle photo à trier.")
            return
        window = Sorter(root, groups, reviewed)
        window.showMaximized()
        app.setQuitOnLastWindowClosed(True)
        app.exec()
    except Cancelled:
        pass
    except (OSError, CameraError, subprocess.TimeoutExpired) as e:
        QMessageBox.critical(None, "Tri photos", f"Arrêt : {e}\nRelance pour reprendre.")
        sys.exit(1)


if __name__ == "__main__":
    main()
