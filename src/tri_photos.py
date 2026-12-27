#!/usr/bin/env python3
"""Importe les photos d'un appareil, les range en JPG/CR3/MP4, puis ouvre une
fenêtre pour les trier. Demande ensuite quel dossier ouvrir. JPG et RAW jumeaux partent ensemble.
Usage : tri-photos DOSSIER (SANS_IMPORT=1 pour trier sans l'appareil)"""
import ctypes as C
import os
import shutil
import re
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path

from PyQt6.QtCore import QEventLoop, QPointF, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import (QColor, QFont, QIcon, QImage, QImageIOHandler, QImageReader, QKeySequence, QPainter,
                         QPainterPath, QPixmap, QShortcut, QTransform)
from PyQt6.QtWidgets import (QApplication, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QFrame,
                             QGraphicsColorizeEffect, QGraphicsScene, QGraphicsView, QGridLayout, QHBoxLayout, QInputDialog, QLabel,
                             QLineEdit, QListWidget, QListWidgetItem, QMenuBar, QMessageBox, QProgressDialog, QPushButton,
                             QSizePolicy, QSlider, QSplitter, QStackedWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)
try:
    from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer
except ImportError:  # paquet à part : sans lui, tout marche sauf la lecture des vidéos
    QMediaPlayer = None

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

    def delete(self, folder, name):
        self.call("gp_camera_file_delete", self.camera, folder.encode(), os.fsencode(name), self.context)


# --- Fichiers ---

def kind(path):
    ext = Path(path).suffix[1:].lower()
    return "CR3" if ext in RAW else "JPG" if ext in JPG else "MP4" if ext in VIDEO else "autres"


def read_lines(path):
    return set(path.read_text().splitlines()) if path.exists() else set()


def camera_files(camera, progress):
    """Fichiers de l'appareil : [(dossier, nom, taille, date, clé du journal)]."""
    files = list(camera.files())
    result = []
    for i, (folder, name) in enumerate(files):
        progress(i, len(files))
        size, mtime = camera.info(folder, name)
        result.append((folder, name, size, mtime, f"{folder}/{name}|{size}|{mtime}"))
    return result


def new_files(camera, journal, progress):
    """Fichiers de l'appareil absents du journal."""
    # Sans ce journal, les photos jetées au tri reviendraient au branchement suivant.
    done = read_lines(journal)
    return [f for f in camera_files(camera, progress) if f[4] not in done]


def imported_files(camera, photos, progress):
    """Fichiers de l'appareil déjà importés : (retrouvés dans photos, introuvables). Les autres sont ignorés."""
    done = read_lines(photos / IMPORTED)
    on_pc = set()
    for folder, dirs, names in os.walk(photos):
        dirs[:] = [d for d in dirs if d != "trash"]
        # A.JPG_original : l'original, quand ExifTool a modifié A.JPG
        on_pc |= {(n.removesuffix("_original"), Path(folder, n).lstat().st_size) for n in names}
    found, missing = [], []
    for f in camera_files(camera, progress):
        if f[4] in done:
            (found if (f[1], f[2]) in on_pc else missing).append(f)
    return found, missing


def delete_files(camera, files, deleted, refused, progress):
    """Supprime files de l'appareil. Remplit deleted et refused, lisibles même après une annulation."""
    for i, (folder, name, size, mtime, _) in enumerate(files):
        progress(i, len(files))
        try:
            if camera.info(folder, name) != (size, mtime):  # carte changée entre-temps
                raise CameraError("ce n'est plus le même fichier")
            camera.delete(folder, name)
            deleted.append(name)
        except CameraError as e:
            refused.append(f"{name} : {e}")


def import_photos(camera, files, root, journal, progress):
    """Copie files dans root. Renvoie (nombre importé, fichiers refusés)."""
    count, refused = 0, []
    for i, (folder, name, size, mtime, key) in enumerate(files):
        progress(i, len(files))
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
        with journal.open("a") as f:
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


def video_thumbnail(path):
    """Miniature JPEG que Canon place au début de ses MP4 ; image vide pour les autres vidéos."""
    with path.open("rb") as f:
        _, _, data = f.read(262144).partition(b"CNDA")
    return QImage.fromData(data)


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
    """Groupes de photos similaires, et toutes les photos analysées. Une photo est [jpg, raw]."""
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


TWIN_NAMES = ("jpg", "raw", "cr3", "mp4", "video")  # dossiers par type, anciens noms compris


def place(folder, root):
    """Identique pour deux dossiers jumeaux : Bateau/JPG et Bateau/RAW."""
    return tuple("*" if d.lower() in TWIN_NAMES else d for d in folder.relative_to(root).parts)


def moved(path, renamed):
    """path après les renommages {ancien dossier: nouveau dossier}."""
    for old, new in renamed.items():
        if path == old or old in path.parents:
            return new / path.relative_to(old)
    return path


def subfolders(root):
    for parent, dirs, _ in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d != "trash" and not d.startswith("."))
        yield from (Path(parent, d) for d in dirs)


def twin_folders(root, folder):
    """folder, puis ses jumeaux : JPG/x et CR3/x."""
    if folder == root:
        return [folder]
    return [folder] + [d for d in subfolders(root) if d != folder and place(d, root) == place(folder, root)]


def check_names(folders, name, photos):
    for folder in folders:
        if folder == photos or folder in photos.parents:
            raise ValueError("Le dossier principal du programme ne peut être ni renommé ni fusionné ici.")
        if folder.name.lower() in TWIN_NAMES:
            raise ValueError("Les dossiers JPG, CR3 et MP4 gardent leur nom : il sert à relier les paires.")
    if not name or "/" in name or name.startswith(".") or name.lower() in (*TWIN_NAMES, "trash"):
        raise ValueError(f"Nom impossible : « {name} ».")


def move_all(moves):
    """Renomme chaque (ancien, nouveau). En cas d'erreur, remet tout en place."""
    done = []
    try:
        for old, new in moves:
            if new.exists():
                raise FileExistsError(17, f"{new.name} existe déjà")
            new.parent.mkdir(parents=True, exist_ok=True)
            old.rename(new)
            done.append((old, new))
    except OSError as e:
        for old, new in reversed(done):
            new.rename(old)
        raise ValueError(f"Déplacement impossible : {e.strerror}. Rien n'a été changé.") from e


def update_seen(renamed):
    """Sans cela, les photos déjà triées seraient proposées à nouveau."""
    for base in {parent for old in renamed for parent in old.parents}:
        if (base / SEEN).exists():
            paths = (moved(base / n, renamed) for n in read_lines(base / SEEN))
            lines = {str(p.relative_to(base)) for p in paths if base in p.parents}
            (base / SEEN).write_text("".join(f"{n}\n" for n in sorted(lines)))


def taken(photo):
    """Date de prise de vue EXIF, « AAAA:MM:JJ HH:MM:SS » à l'heure de l'appareil, ou None."""
    try:
        with photo.open("rb") as f:
            data = f.read(262144)
        mark = b"CMT2" if kind(photo) == "CR3" else b"Exif\0\0"  # bloc TIFF juste après
        data = data[data.index(mark) + len(mark):]
        order = {b"II": "<", b"MM": ">"}[data[:2]]

        def tags(at):
            count, = struct.unpack_from(order + "H", data, at)
            entries = (struct.unpack_from(order + "HHII", data, at + 2 + 12 * i) for i in range(count))
            return {tag: value for tag, _, _, value in entries}

        found = tags(struct.unpack_from(order + "I", data, 4)[0])
        if 0x9003 not in found:  # DateTimeOriginal, rangé dans le sous-bloc EXIF d'un JPG
            found = tags(found[0x8769])
        text = data[found[0x9003]:][:19].decode("ascii")
        datetime.strptime(text, "%Y:%m:%d %H:%M:%S")
        return text
    except (OSError, ValueError, KeyError, struct.error):
        return None


def dated_name(folders, name):
    """AAAAMMJJ_name, d'après la photo la plus ancienne. Sans date EXIF, name reste tel quel."""
    dates = [d for folder in folders for photo in scan(folder) for f in photo
             if kind(f) != "MP4" and (d := taken(f))]
    if not dates:
        return name
    day = min(dates)[:10].replace(":", "")
    return name if name == day else f"{day}_{re.sub(r'^[0-9]{8}_(?=.)', '', name)}"


def type_index(root, folder):
    """Position du premier dossier JPG/CR3/MP4 dans le chemin, ou None."""
    return next((i for i, d in enumerate(folder.relative_to(root).parts) if d.lower() in TWIN_NAMES), None)


def rename_folder(root, folder, name, photos):
    """Renomme folder. Un dossier rangé sous JPG, CR3 ou MP4 devient name/JPG, name/CR3, name/MP4.
    Renvoie (nouveau dossier, {ancien: nouveau}), ou lève ValueError sans rien changer."""
    if folder != root and type_index(root, folder) is not None:
        return gather(root, [folder], name, photos)
    check_names([folder], name, photos)
    target = folder.with_name(dated_name([folder], name))
    if target == folder:
        return folder, {}
    if target.exists():
        raise ValueError(f"Existe déjà : {target}")
    renamed = {folder: target}
    move_all(renamed.items())
    update_seen(renamed)
    return target, renamed


def gather(root, folders, name, photos):
    """Réunit folders, avec leurs jumeaux, dans name/JPG, name/CR3 et name/MP4.
    Renvoie (nouveau dossier, {ancien: nouveau}), ou lève ValueError sans rien changer."""
    check_names(folders, name, photos)
    groups = [twin_folders(root, folder) for folder in folders]
    for one, other in combinations(groups, 2):
        for a in one:
            for b in other:
                if a == b or a in b.parents or b in a.parents:
                    raise ValueError("Certains de ces dossiers sont déjà liés ou contenus l'un dans l'autre.")
    sources = [folder for group in groups for folder in group]
    name = dated_name(sources, name)
    index = type_index(root, folders[0])
    if index is None:
        target = folders[0].with_name(name)
    else:  # Voyage/JPG/20261205 devient Voyage/name
        target = root.joinpath(*folders[0].relative_to(root).parts[:index], name)
    if target.exists() and target not in sources:
        raise ValueError(f"Existe déjà : {target}")

    moves, state = {}, []
    origins = {}  # nom de photo -> photos d'origine : une seule, sinon mauvaise paire
    for source in sources:
        found = []
        for f in [Path(folder, n) for folder, _, names in os.walk(source) for n in names]:
            parts = f.relative_to(source).parts
            if "trash" in parts[:-1]:  # déjà jeté : ne pas le remettre parmi les photos
                moves[f] = target.joinpath("trash", source.name, *(d for d in parts if d != "trash"))
            else:
                found.append(f)
        for f in sorted(found, key=lambda f: kind(f) != "CR3"):  # A.xmp suit A.CR3 plutôt que A.JPG
            if kind(f) != "autres":
                for g in [f, *companions(f)]:
                    moves.setdefault(g, target / kind(f) / g.name)
                if kind(f) != "MP4":
                    origins.setdefault(f.stem, set()).add(place(f.parent, root))
        for f in found:
            if f.name == SEEN:
                state.append(f)
            elif f not in moves:
                moves[f] = target / f.relative_to(source)
    mixed = sorted(stem for stem, places in origins.items() if len(places) > 1)
    if mixed:
        raise ValueError(f"{len(mixed)} photo(s) portent le même nom dans plusieurs dossiers "
                         f"({', '.join(mixed[:5])}). Refusé pour ne rien écraser ni mélanger.")
    if len(set(moves.values())) < len(moves):
        raise ValueError("Des fichiers portent le même nom dans plusieurs dossiers. Refusé pour ne rien écraser.")

    move_all([(old, new) for old, new in moves.items() if old != new])
    for f in state:  # historique de tri par jour : sans objet dans la nouvelle structure
        f.unlink()
    for source in sources:
        for folder in [f for f, _, _ in os.walk(source, topdown=False)] + [source.parent]:
            if folder != source.parent or folder.name.lower() in TWIN_NAMES:
                try:
                    os.rmdir(folder)  # n'efface que les dossiers vides
                except OSError:
                    pass
    return target, {**moves, **{source: target for source in sources}}


def scan(root):
    """Toutes les photos et vidéos sous root, hors trash : [[jpg, raw] ou [fichier]], triées par chemin."""
    groups = {}
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d != "trash" and not d.startswith(".")]
        folder = Path(folder)
        # Bateau/JPG/A.JPG et Bateau/RAW/A.CR3 sont la même photo.
        where = place(folder, root)
        for name in names:
            if kind(name) != "autres" and not name.startswith("."):
                groups.setdefault((where, Path(name).stem, kind(name) == "MP4"), []).append(folder / name)
    photos = []
    for files in groups.values():
        files.sort(key=lambda f: (kind(f) != "JPG", str(f)))
        if [kind(f) for f in files] == ["JPG", "CR3"]:
            photos.append(files)
        else:  # seul, ou jumeau ambigu : ne rien lier
            photos += [[f] for f in files]
    return sorted(photos, key=lambda photo: str(photo[0]))


def scan_root(folder, photos):
    """Dossier à analyser pour trouver les jumeaux de folder."""
    if folder == photos or photos in folder.parents:
        return photos
    for parent in reversed([folder, *folder.parents]):  # ouvrir X/JPG doit trouver X/CR3
        if parent.name.lower() in TWIN_NAMES:
            return parent.parent
    return folder


def trash_root(root, folder):
    """Où créer trash : dans folder, le dossier ouvert. Pour X/JPG, dans X, qui contient aussi le jumeau X/CR3."""
    index = type_index(root, folder)
    return folder if index is None else root.joinpath(*folder.relative_to(root).parts[:index])


def companions(file):
    """Réglages .xmp et sauvegardes ExifTool, qui suivent leur photo."""
    names = (file.with_suffix(".xmp"), Path(f"{file}.xmp"), Path(f"{file}_original"))
    return [f for f in names if f.exists()]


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
QPushButton:hover { background: #404040; }
QMenuBar { background: #262626; }
QMenuBar::item { padding: 6px 12px; }
QMenuBar::item:selected, QMenu::item:selected { background: #1f5f99; }
QMenu { background: #262626; border: 1px solid #484848; }
QMenu::item { padding: 7px 24px; }
QLineEdit, QComboBox { background: #262626; border: 1px solid #484848; padding: 6px; }
QListWidget, QTreeWidget { border: none; }
QTreeWidget::item { padding: 5px; }
QTreeWidget::item:selected { background: #1f5f99; color: white; }
QListWidget::indicator { width: 16px; height: 16px; border: 1px solid #888; }
QListWidget::indicator:checked { background: #3d9be9; }
QPushButton:disabled { color: #707070; }
QListWidget::item { padding: 4px; border-radius: 6px; }
QListWidget::item:selected { background: #1f5f99; color: white; }
"""


def discard(parent, root, photos):
    """Déplace dans trash après confirmation. Renvoie les fichiers refusés, ou None si annulé."""
    files = list(dict.fromkeys(f for photo in photos for main in photo for f in [main, *companions(main)]))
    folder = root / "trash"
    if files and QMessageBox.question(
            parent, "Tri photos", f"Jeter {len(photos)} photo(s), soit {len(files)} fichier(s) avec les RAW ?"
            f"\n\nIls iront dans : {folder}") != QMessageBox.StandardButton.Yes:
        return None
    failed = trash(root, files)
    summary = f"Terminé : {len(files) - len(failed)} fichier(s) déplacé(s) dans {folder}"
    if failed:
        summary += (f"\n{len(failed)} non déplacé(s), déjà présent(s) dans trash :\n"
                    + "\n".join(str(f.relative_to(root)) for f in failed[:20]))
    print(summary)
    QMessageBox.information(parent, "Tri photos", summary)
    return failed


def options_menu(window, entries):
    """Menu « Options » : pose les raccourcis et les liste. entries : (texte, touches affichées, touches, action)."""
    bar = QMenuBar(window)
    bar.setNativeMenuBar(False)
    menu = bar.addMenu("Options (O)")
    for text, shown, keys, action in entries:
        item = menu.addAction(f"{text}\t{shown}")  # après la tabulation : simple affichage
        if action:
            item.triggered.connect(lambda _, action=action: action())
        else:
            item.setEnabled(False)
        for key in keys:
            QShortcut(QKeySequence(key), window, action)
    QShortcut(QKeySequence("O"), window, lambda: bar.setActiveAction(menu.menuAction()))
    window.layout().setMenuBar(bar)


class Terminated(QWidget):
    """Bandeau rouge « TERMINATED » en travers de la photo, comme sur l'ordinateur de Syndrome (Les Indestructibles)."""
    def __init__(self, view):
        super().__init__(view)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)  # zoom et glisser restent possibles

    def paintEvent(self, event):
        view = self.parent()
        photo = view.mapFromScene(view.sceneRect()).boundingRect().translated(view.viewport().pos())
        photo &= view.viewport().geometry()  # photo zoomée : la partie visible
        font = QFont("DejaVu Sans")  # la seule police de l'image Docker
        font.setPixelSize(100)
        font.setBold(True)
        text = QPainterPath()
        text.addText(0, 0, font, "TERMINATED")
        text = QTransform.fromScale(1.35, 1).map(text)  # lettres larges, comme dans le film
        box = text.boundingRect()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(photo.x() + photo.width() / 2, photo.y() + photo.height() / 2)
        scale = 0.94 * photo.width() / box.width()
        painter.scale(scale, scale)
        painter.translate(-box.center())
        margin = box.width() * 0.03 / 0.94
        painter.fillRect(box.adjusted(-margin, -margin * 0.8, margin, margin * 0.8), QColor("#ed2015"))
        painter.fillPath(text, QColor("white"))


class VideoFrames:
    """Images d'une vidéo à partir de start (ms), décodées et réduites par ffmpeg dans un autre processus."""
    RATE = 25

    def __init__(self, path, start):
        self.ready, self.room = deque(), threading.Semaphore(8)  # au plus 8 images d'avance
        self.started = self.ended = self.closed = False
        self.process = subprocess.Popen(
            ["ffmpeg", "-v", "quiet", "-nostdin", "-ss", str(start / 1000), "-i", str(path), "-map", "0:v:0",
             "-vf", "scale=1920:1920:force_original_aspect_ratio=decrease:flags=fast_bilinear",
             "-r", str(self.RATE), "-c:v", "bmp", "-pix_fmt", "bgra", "-f", "image2pipe", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, pipesize=1 << 20)
        threading.Thread(target=self.read, args=(start,), daemon=True).start()

    def read(self, start):
        number, pipe = 0, self.process.stdout
        while len(head := pipe.read(6)) == 6:  # en-tête BMP : « BM », puis la taille
            image = QImage.fromData(head + pipe.read(int.from_bytes(head[2:], "little") - 6), "BMP")
            self.room.acquire()
            if self.closed:
                break
            self.ready.append((start + number * 1000 // self.RATE, image))
            self.started = True
            number += 1
        self.started = self.ended = True
        pipe.close()
        self.process.wait()

    def close(self):
        self.closed = True
        self.process.kill()
        self.room.release()  # débloque read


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
        self.badge = Terminated(self)
        self.player, self.frames, self.shown_at, self.heard = None, None, 0, (0, 0)  # vidéo affichée
        self.clock = QTimer(self, timeout=self.show_frame)
        self.slider = QSlider(Qt.Orientation.Horizontal, self, focusPolicy=Qt.FocusPolicy.NoFocus, pageStep=5000)
        self.slider.setAccessibleName("Position dans la vidéo")
        self.slider.valueChanged.connect(lambda ms: self.player and self.player.setPosition(ms))
        self.slider.hide()

    def show_photo(self, path):
        if path == self.path:
            return
        self.close_video()
        self.path, self.item, self.sharp = path, None, False
        self.scene().clear()
        if kind(path) == "MP4":
            self.play(path)
            return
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

    def play(self, path):
        if not QMediaPlayer or not shutil.which("ffmpeg"):
            self.message("Lecture impossible : installer ffmpeg et python3-pyqt6.qtmultimedia")
            return
        self.sharp = True  # pas de pleine définition à charger au zoom
        # Qt joue le son et donne l'heure ; ffmpeg fournit les images : Qt seul saccade en 4K sans GPU.
        self.player = QMediaPlayer(self)
        self.player.setAudioOutput(QAudioOutput(self.player))
        self.player.durationChanged.connect(self.slider.setMaximum)
        self.player.positionChanged.connect(self.set_time)
        self.player.errorOccurred.connect(lambda _, text: self.message(f"Vidéo illisible : {text}"))
        self.slider.show()
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.frames, self.heard = VideoFrames(path, 0), (0, time.monotonic())
        self.player.play()
        self.clock.start(15)

    def show_frame(self):
        """Affiche l'image due à l'instant du son ; relance ffmpeg après un saut."""
        now, image = self.player.position(), None
        if now != self.heard[0]:
            self.heard = now, time.monotonic()
        elif self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            # Qt ne donne l'heure que 20 fois par seconde : compléter, sans dépasser si le son s'arrête.
            now += min(100, int(1000 * (time.monotonic() - self.heard[1])))
        while self.frames.ready and self.frames.ready[0][0] <= now:
            self.shown_at, image = self.frames.ready.popleft()
            self.frames.room.release()
        if image:
            pixmap = QPixmap.fromImage(image)
            if self.item:
                self.item.setPixmap(pixmap)
            else:
                self.item = self.scene().addPixmap(pixmap)
                self.item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
                self.setSceneRect(self.item.boundingRect())
                self.fit()
        elif self.frames.started and (now < self.shown_at - 100 or not self.frames.ended and now > self.shown_at + 1000):
            self.frames.close()
            self.frames, self.shown_at = VideoFrames(self.path, now), now

    def message(self, text):
        self.scene().addText(text).setDefaultTextColor(QColor("white"))
        self.setSceneRect(self.scene().itemsBoundingRect())
        self.fit()

    def set_time(self, ms):
        if not self.slider.isSliderDown():
            self.slider.blockSignals(True)  # suivre la lecture sans la déplacer
            self.slider.setValue(ms)
            self.slider.blockSignals(False)

    def pause(self):
        if self.player:
            playing = self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
            if 0 < self.player.duration() <= self.player.position():  # finie : reprendre au début
                self.player.setPosition(0)
                playing = False
            self.player.pause() if playing else self.player.play()

    def close_video(self):
        if self.player:
            player, self.player, self.path = self.player, None, None  # path : relire si on y revient
            self.clock.stop()
            self.frames.close()
            self.shown_at = 0
            player.stop()
            player.deleteLater()
            self.slider.hide()

    def hideEvent(self, event):
        super().hideEvent(event)
        self.close_video()

    def set_rejected(self, rejected):
        """Photo jetée : en noir et blanc, sous le bandeau. Vidéo : bandeau seul, l'effet la ralentirait."""
        self.badge.setVisible(rejected)
        if self.item and not self.player:
            self.item.setGraphicsEffect(QGraphicsColorizeEffect(color=QColor("black")) if rejected else None)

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
        self.badge.resize(self.size())
        self.slider.setGeometry(12, self.height() - 36, self.width() - 24, 28)
        if self.fitted:
            self.fit()


class Sorter(QWidget):
    def __init__(self, root, groups, reviewed, trash_root=None):
        super().__init__()
        self.trash_root = trash_root or root
        self.root, self.groups, self.reviewed = root, groups, reviewed
        self.index, self.rejected, self.finished, self.compare = 0, set(), False, False
        self.setWindowTitle("Tri photos")
        self.setStyleSheet(STYLE)
        self.resize(1300, 900)

        self.title = QLabel(wordWrap=True)  # sinon sa longueur empêche de rétrécir la fenêtre
        self.views = [PhotoView() for _ in range(4)]
        grid = QGridLayout(spacing=6)
        for i, view in enumerate(self.views):
            view.hide()
            view.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)  # cases égales
            view.selected.connect(lambda i=i: self.strip.setCurrentRow(self.first_shown() + i))
            view.moved.connect(lambda view=view: self.follow(view))
            grid.addWidget(view, i // 2, i % 2)
        self.strip = QListWidget(viewMode=QListWidget.ViewMode.IconMode, movement=QListWidget.Movement.Static,
                                 iconSize=QSize(150, 100))
        self.strip.setWrapping(False)
        self.strip.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.strip.setFixedHeight(170)  # vignette, nom et barre horizontale
        self.strip.currentRowChanged.connect(self.show_photos)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.addWidget(self.title)
        layout.addLayout(grid, 1)
        layout.addWidget(self.strip)
        options_menu(self, (
            ("Groupe suivant", "Entrée", ("Return", "Enter"), lambda: self.go(1)),
            ("Groupe précédent", "P", ("P",), lambda: self.go(-1)),
            ("Photo précédente / suivante", "← →", (), None),
            ("Garder / jeter la photo", "Espace", ("Space",), self.toggle),
            ("Garder seulement celle-ci", "S", ("S",), self.keep_only),
            ("Tout jeter / tout garder dans le groupe", "T", ("T",), self.reject_all),
            ("Comparer jusqu'à 4 photos", "C", ("C",), self.toggle_compare),
            ("Zoom 100 %", "Z ou double-clic", ("Z",), self.zoom),
            ("Zoomer, se déplacer", "Molette, glisser", (), None),
            ("Plein écran", "F", ("F",), self.toggle_fullscreen),
            ("Quitter le plein écran", "Échap", ("Escape",),
             lambda: self.isFullScreen() and self.toggle_fullscreen())))
        self.show_group()

    @property
    def group(self):
        return self.groups[self.index]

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
        for view in self.views:  # nouveau groupe : revenir à la photo entière
            view.fit()
        self.show_photos()

    def first_shown(self):
        row = max(0, self.strip.currentRow())
        return row // 4 * 4 if self.compare else row

    def shown(self):
        count = 4 if self.compare else 1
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
            item.setText(("TERMINATED " if photo[0] in self.rejected else "") + photo[0].stem)
            icon = QIcon(pixmap)
            icon.addPixmap(pixmap, QIcon.Mode.Selected)  # pas de voile bleu sur la photo choisie
            item.setIcon(icon)
        self.strip.doItemsLayout()  # Qt garde sinon les places calculées sans image : vignettes superposées
        current = self.group[max(0, self.strip.currentRow())]
        for view, photo in zip(self.views, self.shown()):
            view.set_rejected(photo[0] in self.rejected)
            border = "#3d9be9" if self.compare and photo is current else "#181818"
            view.setStyleSheet(f"PhotoView {{ border: 3px solid {border}; }}")
        kept = sum(p[0] not in self.rejected for p in self.group)
        taken = datetime.fromtimestamp(current[0].stat().st_mtime).strftime("%d/%m/%Y %H:%M:%S")
        after = "terminer" if self.index + 1 == len(self.groups) else "groupe suivant"
        self.title.setText(f"<b>Doublons, groupe {self.index + 1} / {len(self.groups)}</b> &nbsp;·&nbsp; {current[0].stem}"
                           f"{' + RAW' if len(current) > 1 else ''} &nbsp;·&nbsp; {taken} &nbsp;·&nbsp; "
                           f"{kept} gardée(s) sur {len(self.group)} &nbsp;·&nbsp; {len(self.rejected)} à jeter au total &nbsp;·&nbsp; "
                           f"<b>Entrée : {after}</b>")

    def follow(self, source):
        for view in self.views:
            if view is not source and view.isVisible():
                view.set_position(source.position())

    def toggle_compare(self):
        self.compare = not self.compare
        self.show_photos()

    def toggle_fullscreen(self):
        self.setWindowState(self.windowState() ^ Qt.WindowState.WindowFullScreen)  # garde l'état agrandi ou non

    def zoom(self):
        self.views[self.strip.currentRow() - self.first_shown()].toggle_full_size()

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

    def finish(self):
        photos = [photo for g in self.groups for photo in g if photo[0] in self.rejected]
        failed = discard(self, self.trash_root, photos)
        if failed is None:
            return
        if not failed:
            mark_seen(self.root, self.reviewed)
        self.finished = True
        self.close()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        QTimer.singleShot(0, lambda: self.strip.scrollToItem(self.strip.currentItem()))  # après la mise en page

    def closeEvent(self, event):
        if not self.finished and self.rejected and QMessageBox.question(
                self, "Tri photos", "Quitter sans rien jeter ? Tes choix seront perdus."
                ) != QMessageBox.StandardButton.Yes:
            event.ignore()


class Browser(QWidget):
    """Dossiers à gauche, vignettes ou photo en grand à droite."""
    loaded = pyqtSignal(int, str, QImage)

    def __init__(self, root, top, main=None):
        """top : dossier affiché ; root : plus large, pour trouver les jumeaux ; main : dossier principal."""
        super().__init__()
        self.main = main or root
        self.root, self.top, self.rejected = root, top, set()
        self.rescan()
        self.shown, self.wanted, self.generation = [], set(), 0
        self.pool = ThreadPoolExecutor(4)
        self.loaded.connect(self.set_thumbnail)
        self.setWindowTitle("Mes photos")
        self.setStyleSheet(STYLE)
        self.resize(1300, 900)

        self.title = QLabel()
        self.tree = QTreeWidget(headerHidden=True)
        self.tree.currentItemChanged.connect(lambda item, _: item and self.open_folder())
        self.grid = QListWidget(viewMode=QListWidget.ViewMode.IconMode, movement=QListWidget.Movement.Static,
                                resizeMode=QListWidget.ResizeMode.Adjust, iconSize=QSize(200, 140),
                                selectionMode=QListWidget.SelectionMode.ExtendedSelection)
        self.grid.setGridSize(QSize(220, 180))
        self.grid.setUniformItemSizes(True)
        self.grid.itemDoubleClicked.connect(lambda _: self.toggle_view())
        self.grid.currentRowChanged.connect(self.show_current)
        self.grid.verticalScrollBar().valueChanged.connect(lambda _: self.load_visible())
        self.view = PhotoView()
        self.pages = QStackedWidget()
        self.pages.addWidget(self.grid)
        self.pages.addWidget(self.view)
        splitter = QSplitter()
        splitter.addWidget(self.tree)
        splitter.addWidget(self.pages)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([280, 1020])

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 8)
        layout.addWidget(self.title)
        layout.addWidget(splitter, 1)
        options_menu(self, (
            ("Photo précédente", "←", ("Left",), lambda: self.step(-1)),
            ("Photo suivante", "→", ("Right",), lambda: self.step(1)),
            ("Voir en grand / vignettes", "Entrée ou double-clic", ("Return", "Enter"), self.toggle_view),
            ("Vidéo : lecture / pause", "P", ("P",), self.view.pause),
            ("Zoom 100 % (en grand)", "Z", ("Z",), self.zoom),
            ("Zoomer, se déplacer (en grand)", "Molette, glisser", (), None),
            ("Actualiser", "F5", ("F5",), self.reload),
            ("Plein écran", "F", ("F",), self.toggle_fullscreen),
            ("Retour", "Échap", ("Escape",), self.back),
            ("Dossier suivant", "Tab", ("Tab",), lambda: self.next_folder(1)),
            ("Dossier précédent", "Maj+Tab", ("Shift+Tab",), lambda: self.next_folder(-1)),
            ("Renommer le dossier", "R", ("R",), self.rename),
            ("Fusionner avec d'autres dossiers", "M", ("M",), self.merge),
            ("Garder / jeter la sélection", "Espace", ("Space",), self.toggle),
            ("Sélectionner plusieurs photos", "Ctrl ou Maj + clic", (), None),
            ("Déplacer les photos marquées dans trash", "Suppr", ("Delete",), self.discard)))
        self.fill_tree(top)

    def rescan(self):
        self.photos = [p for p in scan(self.root) if any(self.top in f.parents for f in p)]

    def fill_tree(self, selected):
        counts = {self.top: 0}
        for photo in self.photos:
            for folder in {d for f in photo for d in f.parents if d == self.top or self.top in d.parents}:
                counts[folder] = counts.get(folder, 0) + 1
        self.tree.blockSignals(True)
        self.tree.clear()
        items = {}
        for folder in sorted(counts):
            item = QTreeWidgetItem([f"{folder.name}  ({counts[folder]})"])
            item.setData(0, Qt.ItemDataRole.UserRole, str(folder))
            items[folder] = item
            if folder == self.top:
                self.tree.addTopLevelItem(item)
            else:
                items[folder.parent].addChild(item)
        self.tree.expandToDepth(1)
        while selected not in items:  # dossier vidé : remonter
            selected = selected.parent
        self.tree.setCurrentItem(items[selected])
        self.tree.blockSignals(False)
        self.open_folder()

    def folder(self):
        return Path(self.tree.currentItem().data(0, Qt.ItemDataRole.UserRole))

    def rename(self):
        folder = self.folder()
        label = "La date de la plus ancienne photo sera ajoutée devant.\nNouveau nom"
        if type_index(self.root, folder) is not None:
            label += " (les photos iront dans nom/JPG, nom/CR3 et nom/MP4)"
        name, accepted = QInputDialog.getText(self, "Renommer le dossier", label + " :", text=folder.name)
        name = name.strip()
        # Même nom accepté : cela suffit à ajouter la date, ou à passer à la structure nom/JPG, nom/CR3, nom/MP4.
        if not accepted:
            return
        try:
            target, renamed = rename_folder(self.root, folder, name, self.main)
        except ValueError as e:
            QMessageBox.warning(self, "Renommer le dossier", str(e))
            return
        self.follow_folders(renamed, target)

    def mergeable(self, folder):
        """{nom affiché: dossier} fusionnable avec folder, sans répéter les jumeaux JPG/CR3."""
        own, result = place(folder, self.root), {}
        for d in subfolders(self.top):
            where = place(d, self.root)
            if (d.name.lower() not in TWIN_NAMES and where != own
                    and where[:len(own)] != own and own[:len(where)] != where):
                shown = [part for part in place(d, self.top) if part != "*"]
                result.setdefault(" / ".join(shown), d)
        return result

    def merge(self):
        folder = self.folder()
        choices = self.mergeable(folder)
        if folder.name.lower() in TWIN_NAMES or folder == self.top or not choices:
            QMessageBox.warning(self, "Fusionner", "Sélectionne à gauche un sous-dossier à fusionner, autre que JPG, "
                                "CR3 ou MP4. Il faut au moins deux sous-dossiers.")
            return
        dialog = QDialog(self, windowTitle="Fusionner des dossiers")
        others, name = QListWidget(), QLineEdit(placeholderText="obligatoire")
        for text in choices:
            item = QListWidgetItem(text)
            item.setCheckState(Qt.CheckState.Unchecked)
            others.addItem(item)
        buttons = QDialogButtonBox()
        merge = buttons.addButton("Fusionner", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("Annuler", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)

        def checked():
            items = (others.item(i) for i in range(others.count()))
            return [choices[item.text()] for item in items if item.checkState() == Qt.CheckState.Checked]

        def update():
            merge.setEnabled(bool(checked() and name.text().strip()))

        others.itemChanged.connect(update)
        name.textChanged.connect(update)
        update()
        form = QFormLayout(dialog)
        form.addRow("Fusionner :", QLabel(folder.name))
        form.addRow("avec (cocher) :", others)
        form.addRow("Nom du dossier final :", name)
        form.addRow(QLabel("Résultat : nom/JPG, nom/CR3 et nom/MP4, sans sous-dossiers par jour.\n"
                           "La date de la plus ancienne photo sera ajoutée devant le nom.\n"
                           "La fusion ne peut pas être annulée."))
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            target, renamed = gather(self.root, [folder, *checked()], name.text().strip(), self.main)
        except ValueError as e:
            QMessageBox.warning(self, "Fusionner", str(e))
            return
        self.follow_folders(renamed, target)

    def follow_folders(self, renamed, selected):
        """Met la fenêtre à jour après un renommage ou une fusion."""
        self.root, self.top = moved(self.root, renamed), moved(self.top, renamed)
        if self.top != selected and self.top not in selected.parents:
            self.top = selected.parent  # sorti du dossier ouvert : élargir la vue
        self.rejected = {moved(p, renamed) for p in self.rejected}
        self.rescan()
        self.fill_tree(selected)

    def reload(self):
        self.rescan()
        self.rejected &= {p[0] for p in self.photos}
        self.view.path = None  # relire aussi la photo en grand
        self.fill_tree(self.folder())

    def next_folder(self, step):
        """Dossier suivant dans l'ordre de l'arbre, en boucle, en gardant la vue en grand."""
        items = self.tree.findItems("", Qt.MatchFlag.MatchContains | Qt.MatchFlag.MatchRecursive)
        big = self.pages.currentWidget() is self.view
        self.tree.setCurrentItem(items[(items.index(self.tree.currentItem()) + step) % len(items)])
        if big:
            self.toggle_view()

    def open_folder(self, row=0):
        folder = self.folder()
        self.generation += 1  # ignorer les vignettes du dossier précédent encore en route
        self.wanted.clear()
        self.shown = [p for p in self.photos if any(folder in f.parents for f in p)]
        self.grid.blockSignals(True)
        self.grid.clear()
        blank = QPixmap(200, 140)
        blank.fill(QColor("#262626"))
        for photo in self.shown:
            item = QListWidgetItem(QIcon(blank), "")
            item.setToolTip(" + ".join(str(f.relative_to(self.root)) for f in photo))
            self.grid.addItem(item)
        self.grid.setCurrentRow(min(row, len(self.shown) - 1))
        self.grid.blockSignals(False)
        self.pages.setCurrentWidget(self.grid)
        self.refresh()
        QTimer.singleShot(0, self.load_visible)

    def load_visible(self):
        """Ne charge que les vignettes à l'écran : un dossier peut contenir des milliers de photos."""
        area = self.grid.viewport().rect()
        for row in range(len(self.shown)):
            if row not in self.wanted and area.intersects(self.grid.visualItemRect(self.grid.item(row))):
                self.wanted.add(row)
                self.pool.submit(self.load_thumbnail, self.generation, self.shown[row][0])

    def load_thumbnail(self, generation, path):
        if generation == self.generation:
            image = video_thumbnail(path) if kind(path) == "MP4" else load(path, 200)
            self.loaded.emit(generation, str(path), image)

    def set_thumbnail(self, generation, path, image):
        if generation != self.generation or image.isNull():
            return
        row = next(i for i, photo in enumerate(self.shown) if str(photo[0]) == path)
        self.grid.item(row).setData(Qt.ItemDataRole.UserRole, QPixmap.fromImage(image))
        self.refresh([row])

    def refresh(self, rows=None):
        for row in range(len(self.shown)) if rows is None else rows:
            item, photo = self.grid.item(row), self.shown[row]
            rejected = photo[0] in self.rejected
            item.setText(("TERMINATED " if rejected else "") + ("▶ " if kind(photo[0]) == "MP4" else "")
                         + photo[0].stem + (" + RAW" if len(photo) > 1 else ""))
            pixmap = item.data(Qt.ItemDataRole.UserRole)
            if pixmap:
                pixmap = QPixmap(pixmap)
                if rejected:
                    painter = QPainter(pixmap)
                    painter.fillRect(pixmap.rect(), QColor(160, 0, 0, 150))
                    painter.end()
                icon = QIcon(pixmap)
                icon.addPixmap(pixmap, QIcon.Mode.Selected)
                item.setIcon(icon)
        row = self.grid.currentRow()
        current = f" &nbsp;·&nbsp; {self.shown[row][0].relative_to(self.root)}" if row >= 0 else ""
        marked = f" &nbsp;·&nbsp; <b>{len(self.rejected)} marquée(s), Suppr : les jeter</b>" if self.rejected else ""
        self.title.setText(f"<b>{len(self.shown)} photo(s)</b>{current}{marked}")
        self.view.set_rejected(row >= 0 and self.shown[row][0] in self.rejected)

    def show_current(self, _=None):
        row = self.grid.currentRow()
        if row >= 0 and self.pages.currentWidget() is self.view:
            self.view.show_photo(self.shown[row][0])
        self.refresh([])

    def step(self, step):
        row = self.grid.currentRow() + step
        if 0 <= row < len(self.shown):
            self.grid.setCurrentRow(row)

    def toggle_view(self):
        if self.pages.currentWidget() is self.view:
            self.pages.setCurrentWidget(self.grid)
            self.grid.scrollToItem(self.grid.currentItem())
            self.grid.setFocus()
        elif self.grid.currentRow() >= 0:
            self.pages.setCurrentWidget(self.view)
            self.show_current()

    def back(self):
        if self.pages.currentWidget() is self.view:
            self.toggle_view()
        elif self.isFullScreen():
            self.toggle_fullscreen()

    def zoom(self):
        if self.pages.currentWidget() is self.view:
            self.view.toggle_full_size()

    def toggle_fullscreen(self):
        self.setWindowState(self.windowState() ^ Qt.WindowState.WindowFullScreen)  # garde l'état agrandi ou non

    def toggle(self):
        """Marque la photo en grand, ou toutes les vignettes sélectionnées."""
        if self.pages.currentWidget() is self.view:
            rows = [self.grid.currentRow()]
        else:
            rows = [self.grid.row(item) for item in self.grid.selectedItems()]
        chosen = {self.shown[row][0] for row in rows if row >= 0}
        self.rejected = self.rejected - chosen if chosen <= self.rejected else self.rejected | chosen
        self.refresh(rows)

    def discard(self):
        photos = [p for p in self.photos if p[0] in self.rejected]
        if not photos or discard(self, trash_root(self.root, self.top), photos) is None:
            return
        self.rejected = set()
        self.rescan()
        row, folder = self.grid.currentRow(), self.folder()
        self.fill_tree(folder)
        if self.folder() == folder:
            self.open_folder(row)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        QTimer.singleShot(0, self.load_visible)

    def closeEvent(self, event):
        if self.rejected and QMessageBox.question(
                self, "Tri photos", f"Quitter sans supprimer les {len(self.rejected)} photo(s) marquée(s) ?"
                ) != QMessageBox.StandardButton.Yes:
            event.ignore()
            return
        self.generation += 1
        self.shown = []  # plus aucune vignette à charger
        self.pool.shutdown(wait=True, cancel_futures=True)


def mark_seen(root, names):
    with (root / SEEN).open("a") as f:
        f.writelines(n + "\n" for n in sorted(set(names) - read_lines(root / SEEN)))


def release_camera():
    """GNOME monte l'appareil au branchement, ce qui bloque l'accès USB."""
    if shutil.which("gio"):
        subprocess.run(["gio", "mount", "--unmount-scheme", "gphoto2"], stderr=subprocess.DEVNULL, timeout=20)


def connect():
    release_camera()
    camera = Camera()
    try:
        camera.open()
        return camera
    except CameraError:
        camera.close()
        raise


def choose_folder(photos, start, title, status, accept, retry=False):
    """Dossier choisi, "retry" pour rechercher l'appareil, "clean" pour le vider, ou None si annulé."""
    # Boîte de Qt et non celle du bureau : même aspect dans Docker, et place pour l'état de l'appareil.
    dialog = QFileDialog(None, title, str(start))
    dialog.setStyleSheet(STYLE)
    dialog.setOptions(QFileDialog.Option.DontUseNativeDialog | QFileDialog.Option.ShowDirsOnly)
    dialog.setFileMode(QFileDialog.FileMode.Directory)
    dialog.setSidebarUrls([QUrl.fromLocalFile(str(p)) for p in (photos, photos.parent)])
    for label, text in ((QFileDialog.DialogLabel.Accept, accept), (QFileDialog.DialogLabel.Reject, "Annuler"),
                        (QFileDialog.DialogLabel.FileName, "Dossier :"), (QFileDialog.DialogLabel.LookIn, "Dans :")):
        dialog.setLabelText(label, text)
    for kind_of_widget, name in ((QLabel, "fileTypeLabel"), (QComboBox, "fileTypeCombo")):
        dialog.findChild(kind_of_widget, name).hide()
    dialog.resize(900, 600)
    row = QHBoxLayout()
    row.addWidget(QLabel(status, wordWrap=True), 1)
    if retry:
        button = QPushButton("Rechercher l'appareil")
        button.clicked.connect(lambda: dialog.done(2))
        row.addWidget(button)
        button = QPushButton("Supprimer de l'appareil…")
        button.clicked.connect(lambda: dialog.done(3))
        row.addWidget(button)
    grid = dialog.layout()
    grid.addLayout(row, grid.rowCount(), 0, 1, grid.columnCount())
    while True:
        result = dialog.exec()
        if result in (2, 3):
            return "retry" if result == 2 else "clean"
        if result != QDialog.DialogCode.Accepted:
            return None
        folder = Path(dialog.selectedFiles()[0])
        # Dans Docker, tout ce qui est hors de PICTURES disparaît avec le conteneur.
        limit = os.environ.get("PICTURES")
        if not limit or folder == Path(limit) or Path(limit) in folder.parents:
            return folder
        QMessageBox.warning(dialog, "Tri photos", f"Choisis un dossier dans {limit}.")


def run_import(photos):
    """Importe les nouveautés. Renvoie (dossier d'import ou None, état à afficher)."""
    journal = photos / IMPORTED
    advice = "éjecte-le dans Fichiers, sans le débrancher" if GNOME else "ferme Dolphin s'il l'affiche"
    try:
        camera = connect()
        try:
            files = with_progress("Recherche de nouvelles photos…", lambda p: new_files(camera, journal, p))
        finally:
            camera.close()
        if not files:
            return None, "Appareil trouvé : aucune nouvelle photo."
        size = sum(f[2] for f in files) / 1e9
        dest = choose_folder(photos, photos, "Où importer les photos ?",
                             f"{len(files)} nouveau(x) fichier(s) sur l'appareil ({size:.1f} Go).", "Importer ici")
        if dest is None:
            return None, f"Import annulé : {len(files)} nouveau(x) fichier(s) restent sur l'appareil."
        fresh = dest != photos and not (dest.exists() and any(dest.iterdir()))
        camera = connect()  # rouvert : il a pu se mettre en veille pendant le choix
    except CameraError as e:
        return None, (f"Aucun appareil prêt ({e}). S'il est branché : appuie à mi-course sur le déclencheur "
                      f"pour le réveiller, et {advice}.")
    try:
        count, refused = with_progress("Import des photos…",
                                       lambda p: import_photos(camera, files, dest, journal, p))
    finally:
        camera.close()
    if refused:
        QMessageBox.warning(None, "Tri photos", f"{count} fichier(s) importé(s), {len(refused)} refusé(s) :\n"
                            + "\n".join(refused[:20]) + "\n\nTu peux débrancher l'appareil.")
    else:
        QMessageBox.information(None, "Tri photos", f"Import terminé : {count} fichier(s) importé(s).\n"
                                "Tu peux débrancher l'appareil.")
    if fresh and count:  # nouveau dossier : même règle de nom qu'au renommage
        try:
            dest, _ = rename_folder(dest.parent, dest, dest.name, photos)
        except ValueError as e:
            QMessageBox.warning(None, "Tri photos", f"La date n'a pas été ajoutée au nom du dossier. {e}")
    return dest, f"{count} fichier(s) importé(s) dans {dest}."


def clean_camera(photos):
    """Supprime de l'appareil des photos déjà importées, après confirmation. Renvoie l'état à afficher."""
    deleted, refused = [], []
    try:
        camera = connect()
        try:
            found, missing = with_progress("Lecture de l'appareil…", lambda p: imported_files(camera, photos, p))
        finally:
            camera.close()
        if not found and not missing:
            return "Aucune photo déjà importée sur l'appareil : rien à supprimer."
        box = QMessageBox(QMessageBox.Icon.Warning, "Supprimer de l'appareil",
                          f"{len(found)} fichier(s) de l'appareil sont aussi dans {photos}.\n"
                          f"{len(missing)} autre(s) ont été importé(s) mais n'y sont plus : jetés, ou rangés ailleurs.\n\n"
                          "La suppression sur l'appareil est définitive. Les photos jamais importées ne sont pas touchées.")
        safe = box.addButton(f"Supprimer les {len(found)} présents sur le PC",
                             QMessageBox.ButtonRole.DestructiveRole) if found else None
        every = box.addButton(f"Tout supprimer ({len(found) + len(missing)})",
                              QMessageBox.ButtonRole.DestructiveRole) if missing else None
        cancel = box.addButton("Annuler", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        if box.clickedButton() not in [b for b in (safe, every) if b]:
            return "Rien n'a été supprimé de l'appareil."
        files = found + missing if box.clickedButton() is every else found
        camera = connect()  # rouvert : il a pu se mettre en veille pendant le choix
        try:
            with_progress("Suppression sur l'appareil…",
                          lambda p: delete_files(camera, files, deleted, refused, p))
        finally:
            camera.close()
    except Cancelled:
        pass
    except CameraError as e:
        return f"Appareil non prêt ({e}). {len(deleted)} fichier(s) supprimé(s) de l'appareil."
    if refused:
        QMessageBox.warning(None, "Tri photos", f"{len(refused)} fichier(s) non supprimé(s) de l'appareil :\n"
                            + "\n".join(refused[:20]))
    return f"{len(deleted)} fichier(s) supprimé(s) de l'appareil."


def show(app, window):
    window.showMaximized()
    app.setQuitOnLastWindowClosed(True)
    app.exec()
    app.setQuitOnLastWindowClosed(False)


def sort_new(app, root, photos):
    """Trie les doublons parmi les photos de root pas encore vues. Renvoie False si la fenêtre est fermée avant la fin."""
    groups, reviewed = with_progress("Analyse des photos…", lambda p: review_groups(root, p))
    if not groups:
        mark_seen(root, reviewed)
        return True
    window = Sorter(root, groups, reviewed, trash_root(scan_root(root, photos), root))
    show(app, window)
    return window.finished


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
        if os.environ.get("SANS_IMPORT") == "1":
            if sort_new(app, root, root):
                show(app, Browser(root, root))
            return
        folder = "retry"
        while folder in ("retry", "clean"):
            if folder == "clean":
                status = clean_camera(root)
            else:
                dest, status = run_import(root)
                if dest and not sort_new(app, dest, root):
                    return
            folder = choose_folder(root, dest or root, "Quel dossier ouvrir ?", status, "Ouvrir", retry=True)
        if folder:
            show(app, Browser(scan_root(folder, root), folder, root))
    except Cancelled:
        pass
    except (OSError, CameraError, subprocess.TimeoutExpired) as e:
        QMessageBox.critical(None, "Tri photos", f"Arrêt : {e}\nRelance pour reprendre.")
        sys.exit(1)


if __name__ == "__main__":
    main()
