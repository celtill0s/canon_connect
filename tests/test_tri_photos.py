"""python3 tests/test_tri_photos.py"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.pop("PICTURES", None)  # défini dans Docker : les tests utilisent /tmp
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import tri_photos as tri
from PyQt6.QtCore import QPoint, QRect, Qt
from PyQt6.QtGui import QColor, QImage, QPainter
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox, QTreeView


class FakeCamera:
    def __init__(self, files):
        self.data = files

    def files(self):
        return [("/DCIM", n) for n in self.data]

    def info(self, folder, name):
        return len(self.data[name]), 1_700_000_000

    def download(self, folder, name, path):
        path.write_bytes(self.data[name][:3] if name == "COUPE.CR3" else self.data[name])


def nothing(*_):
    pass


def tree(root):
    return {f"{p.parts[-3]}/{p.name}" for p in root.glob("*/*/*")}


def test_import(root):
    journal, dest = root / "journal", root / "Voyage"
    dest.mkdir()

    def run(folder):
        return tri.import_photos(camera, tri.new_files(camera, journal, nothing), folder, journal, nothing)

    camera = FakeCamera({"A.JPG": b"jpg", "A.CR3": b"raw", "V.MP4": b"video", "COUPE.CR3": b"incomplet"})
    count, refused = run(dest)
    assert count == 3 and len(refused) == 1
    assert tree(dest) == {"JPG/A.JPG", "CR3/A.CR3", "MP4/V.MP4"}
    next(dest.glob("JPG/*/A.JPG")).unlink()  # jetée au tri : ne doit pas revenir
    del camera.data["COUPE.CR3"]
    assert tri.new_files(camera, journal, nothing) == []  # même pour un autre dossier d'import
    camera.data["A.CR3"] = b"autre photo"  # même nom, autre contenu : ne rien écraser
    count, refused = run(dest)
    assert count == 0 and len(refused) == 1
    assert next(dest.glob("CR3/*/A.CR3")).read_bytes() == b"raw"


def test_run_import(root):
    dest = root / "Voyage"
    dest.mkdir()
    camera = FakeCamera({"A.JPG": b"jpg"})
    camera.close = nothing
    with (mock.patch.object(tri, "connect", lambda: camera),
          mock.patch.object(QMessageBox, "information") as unplug,
          mock.patch.object(tri, "choose_folder", side_effect=[None, dest]) as choose):
        assert tri.run_import(root)[0] is None and not tree(dest)  # annulé : rien n'est copié
        assert tri.run_import(root)[0] == dest and tree(dest) == {"JPG/A.JPG"}
        assert tri.run_import(root)[0] is None and choose.call_count == 2  # rien de nouveau : pas de question
        assert unplug.call_count == 1 and "débrancher" in unplug.call_args[0][2]  # seulement après une copie
    camera.data["COUPE.CR3"] = b"incomplet"
    with (mock.patch.object(tri, "connect", lambda: camera), mock.patch.object(tri, "choose_folder", return_value=dest),
          mock.patch.object(QMessageBox, "information") as unplug, mock.patch.object(QMessageBox, "warning") as warning):
        tri.run_import(root)
    message = warning.call_args[0][2]
    assert "COUPE.CR3" in message and "débrancher" in message and not unplug.called  # une seule fenêtre


def draw(path, shapes, shift=0, when=1_700_000_000):
    image = QImage(1200, 800, QImage.Format.Format_RGB32)
    image.fill(QColor(90, 140, 200))
    painter = QPainter(image)
    for x, y, w, h, colour in shapes:
        painter.fillRect(QRect(x + shift, y, w, h), QColor(colour))
    painter.end()
    path.parent.mkdir(parents=True, exist_ok=True)
    assert image.save(str(path), "JPG")
    os.utime(path, (when, when))


HOUSE = [(0, 500, 1300, 300, "#306030"), (300, 250, 350, 300, "#a04030"), (800, 100, 150, 450, "#402010")]
SEA = [(0, 0, 1300, 200, "#f0d090"), (0, 400, 600, 400, "#103060"), (700, 300, 400, 100, "#ffffff")]


def marked(window):
    return [f for g in window.groups for photo in g if photo[0] in window.rejected for f in photo]


def test_browser(root):
    draw(root / "Bateau/JPG/A.JPG", HOUSE)
    draw(root / "Bateau/JPG/B.JPG", SEA)
    draw(root / "Japon/2026/A.JPG", SEA)
    draw(root / "trash/JPG/Z.JPG", SEA)
    (root / "Bateau/RAW").mkdir()
    for name in ("A.CR3", "A.xmp", "SEUL.CR3"):
        (root / "Bateau/RAW" / name).write_bytes(b"raw")
    window = tri.Browser(root, root)
    window.show()
    assert len(window.shown) == 4  # A + RAW, B, SEUL, Japon/A ; trash est ignoré
    boat = window.tree.topLevelItem(0).child(0)
    assert boat.text(0) == "Bateau  (3)"
    window.tree.setCurrentItem(boat)
    assert [p[0].name for p in window.shown] == ["A.JPG", "B.JPG", "SEUL.CR3"]
    window.load_visible()
    window.pool.submit(int).result()
    end = time.time() + 5
    while time.time() < end and not window.grid.item(1).data(tri.Qt.ItemDataRole.UserRole):
        QApplication.processEvents()
    assert window.grid.item(1).data(tri.Qt.ItemDataRole.UserRole)
    window.toggle()
    window.toggle_view()
    assert window.view.path.name == "A.JPG" and not window.view.badge.isHidden()
    window.step(1)
    assert window.view.path.name == "B.JPG" and window.view.badge.isHidden()
    window.back()
    if len(sys.argv) > 1:
        window.grab().save(sys.argv[1].replace(".png", "-dossiers.png"))
    with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
        window.discard()
    assert (root / "Bateau/JPG/A.JPG").exists() and window.rejected
    with (mock.patch.object(QMessageBox, "information"),
          mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes)):
        window.discard()
    assert {str(p.relative_to(root / "trash")) for p in (root / "trash/Bateau").rglob("*.*")} == {
        "Bateau/JPG/A.JPG", "Bateau/RAW/A.CR3", "Bateau/RAW/A.xmp"}
    assert (root / "Japon/2026/A.JPG").exists() and window.folder().name == "Bateau"
    assert [p[0].name for p in window.shown] == ["B.JPG", "SEUL.CR3"]
    window.close()


def test_pairs(root):
    for name in ("JPG/A.JPG", "CR3/A.CR3", "JPG/B.JPG", "CR3/C.CR3", "vrac/D.JPG", "vrac/D.CR3", "autre/A.JPG"):
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_bytes(b"x")
    found = [{str(f.relative_to(root)) for f in photo} for photo in tri.scan(root)]
    for expected in ({"JPG/A.JPG", "CR3/A.CR3"}, {"JPG/B.JPG"}, {"CR3/C.CR3"}, {"vrac/D.JPG", "vrac/D.CR3"},
                     {"autre/A.JPG"}):  # même nom dans un autre dossier : autre photo
        assert expected in found
    assert len(found) == 5
    alone = [p for p in tri.scan(root) if len(p) == 1 and p[0].name in ("B.JPG", "C.CR3")]
    with (mock.patch.object(QMessageBox, "information"),
          mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes)):
        assert tri.discard(None, root, alone) == []
    assert len(list((root / "trash").rglob("*.*"))) == 2 and len(tri.scan(root)) == 3


def test_tab(root):
    for name in ("Bateau/JPG/A.JPG", "Japon/B.JPG"):
        draw(root / name, SEA)
    window = tri.Browser(root, root)
    window.show()
    window.activateWindow()
    QApplication.processEvents()

    QTest.keyClick(window, tri.Qt.Key.Key_Space)
    assert len(window.rejected) == 1 and "1 marquée(s)" in window.title.text()
    QTest.keyClick(window, tri.Qt.Key.Key_Space)
    assert not window.rejected

    def press(key, modifier=tri.Qt.KeyboardModifier.NoModifier):
        QTest.keyClick(QApplication.focusWidget() or window, key, modifier)
        return window.folder().name

    order = [root.name, "Bateau", "JPG", "Japon"]
    assert [press(tri.Qt.Key.Key_Tab) for _ in range(4)] == [*order[1:], order[0]]
    assert press(tri.Qt.Key.Key_Backtab, tri.Qt.KeyboardModifier.ShiftModifier) == "Japon"
    window.toggle_view()
    press(tri.Qt.Key.Key_Tab)
    assert window.pages.currentWidget() is window.view and window.view.path.name == "A.JPG"
    window.close()


def test_rename(root):
    photos = root / "Photos"
    for name in ("Voyage/JPG/20261205/A.JPG", "Voyage/CR3/20261205/A.CR3", "Voyage/JPG/20261206/B.JPG"):
        (photos / name).parent.mkdir(parents=True, exist_ok=True)
        (photos / name).write_bytes(b"x")
    (photos / "Voyage" / tri.SEEN).write_text("JPG/20261205/A.JPG\nJPG/20261206/B.JPG\n")
    window = tri.Browser(photos, photos / "Voyage", photos)
    window.show()
    window.toggle()  # marque A

    def rename(folder, name):
        items = window.tree.findItems("", tri.Qt.MatchFlag.MatchContains | tri.Qt.MatchFlag.MatchRecursive)
        window.tree.setCurrentItem(next(i for i in items if i.text(0).startswith(folder + " ")))
        with (mock.patch.object(tri.QInputDialog, "getText", return_value=(name, True)),
              mock.patch.object(QMessageBox, "warning") as warning):
            window.rename()
        return not warning.called

    trip = photos / "Voyage"
    assert rename("20261205", "Kyoto")
    assert files(trip) - {tri.SEEN} == {"Kyoto/JPG/A.JPG", "Kyoto/CR3/A.CR3", "JPG/20261206/B.JPG"}
    assert not (trip / "CR3").exists() and (trip / "JPG").exists()  # dossiers vides retirés
    assert window.folder() == trip / "Kyoto" and len(window.shown[0]) == 2
    assert window.rejected == {trip / "Kyoto/JPG/A.JPG"}
    for folder, name in (("20261206", "Kyoto"), ("20261206", "a/b"), ("20261206", "trash"), ("20261206", ""),
                         ("JPG", "x")):
        assert not rename(folder, name)
    assert (trip / "JPG/20261206/B.JPG").exists()
    assert rename("20261206", "20261206") and (trip / "20261206/JPG/B.JPG").exists()  # même nom : restructure
    assert rename("Voyage", "Japon 2026")  # dossier ouvert lui-même
    assert window.top == photos / "Japon 2026" and len(window.photos) == 2
    window.rejected.clear()
    window.close()
    window = tri.Browser(photos, photos, photos)
    assert not rename("Photos", "Autre") and photos.exists()
    window.close()


def exif(when, order="<"):
    """Bloc TIFF : IFD0 -> sous-bloc EXIF -> DateTimeOriginal."""
    pack = tri.struct.pack
    return ((b"II" if order == "<" else b"MM") + pack(order + "HI", 42, 8)
            + pack(order + "HHHIII", 1, 0x8769, 4, 1, 26, 0)
            + pack(order + "HHHIII", 1, 0x9003, 2, 20, 44, 0) + when.encode() + b"\0")


def test_dates(root):
    def photo(name, when, order="<"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((b"ftypcrx CMT2" if path.suffix == ".CR3" else b"\xff\xd8\xff\xe1..Exif\0\0") + exif(when, order))
        return path

    assert tri.taken(photo("x.JPG", "2026:12:05 02:51:27", ">")) == "2026:12:05 02:51:27"
    assert tri.taken(photo("x.JPG", "0000:00:00 00:00:00")) is None
    (root / "x.JPG").write_bytes(b"\xff\xd8Exif\0\0II")
    assert tri.taken(root / "x.JPG") is None
    (root / "x.JPG").unlink()
    photo("V/JPG/1/A.JPG", "2026:12:01 10:00:00")
    photo("V/CR3/1/OLD.CR3", "2025:12:31 10:00:00")  # RAW seul, année d'avant : le plus ancien
    photo("V/JPG/2/B.JPG", "2026:11:30 10:00:00")
    photo("V/trash/JPG/Z.JPG", "2020:01:01 10:00:00")  # jeté : ne compte pas
    main = root / "main"
    target, _ = tri.gather(root, [root / "V/JPG/1", root / "V/JPG/2"], "Kyoto", main)
    assert target == root / "V/20251231_Kyoto"
    assert tri.rename_folder(root, target, target.name, main) == (target, {})  # déjà daté : rien à faire
    target, _ = tri.rename_folder(root, target, "01012000_Nara", main)  # date refaite, pas doublée
    assert target == root / "V/20251231_Nara" and (target / "JPG/A.JPG").exists()
    # Import dans un nouveau dossier, puis dans le même : daté une seule fois.
    def fake_import(camera, files, dest, journal, progress):
        photo(f"{dest.relative_to(root)}/JPG/20261201/N{len(list(dest.rglob('*.JPG')))}.JPG", "2026:12:01 10:00:00")
        return 1, []
    (root / "Nouveau").mkdir()
    with (mock.patch.object(tri, "connect"), mock.patch.object(tri, "import_photos", fake_import),
          mock.patch.object(QMessageBox, "information"),
          mock.patch.object(tri, "new_files", return_value=[("", "N.JPG", 1, 0, "k")]),
          mock.patch.object(tri, "choose_folder", side_effect=[root / "Nouveau", root / "V"])):
        assert tri.run_import(root)[0] == root / "20261201_Nouveau"
        assert tri.run_import(root)[0] == root / "V"  # dossier existant : nom inchangé


def test_reload(root):
    (root / "A.JPG").write_bytes(b"x")
    window = tri.Browser(root, root, root)
    (root / "B.JPG").write_bytes(b"x")
    window.reload()
    assert len(window.shown) == 2
    window.close()


def files(root):
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


def test_merge(root):
    def reset(*names):
        for p in sorted(root.rglob("*"), reverse=True):
            p.rmdir() if p.is_dir() else p.unlink()
        for name in names:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(name)

    def merge(a, b, name):
        return tri.gather(root, [root / a, root / b], name, root)

    def refused(a, b, name):
        before = {f: (root / f).read_text() for f in files(root)}
        try:
            merge(a, b, name)
        except ValueError:
            assert before == {f: (root / f).read_text() for f in files(root)}  # rien n'a bougé
            return True
        return False

    # Deux jours, dont un sans CR3 au départ, une vidéo et un réglage.
    reset("V/JPG/1/A.JPG", "V/JPG/2/B.JPG", "V/CR3/2/B.CR3", "V/CR3/2/B.xmp", "V/MP4/2/F.MP4", "V/JPG/3/C.JPG")
    target, _ = merge("V/JPG/1", "V/JPG/2", "Kyoto")
    assert target == root / "V/Kyoto"
    assert files(root) == {"V/Kyoto/JPG/A.JPG", "V/Kyoto/JPG/B.JPG", "V/Kyoto/CR3/B.CR3", "V/Kyoto/CR3/B.xmp",
                           "V/Kyoto/MP4/F.MP4", "V/JPG/3/C.JPG"}
    assert (root / "V/Kyoto/CR3/B.CR3").read_text() == "V/CR3/2/B.CR3"
    assert not (root / "V/JPG/1").exists() and not (root / "V/CR3").exists()
    # Même nom de photo : refus, même si un seul côté se recoupe (mauvaise paire sinon).
    reset("V/JPG/1/A.JPG", "V/JPG/2/A.JPG")
    assert refused("V/JPG/1", "V/JPG/2", "x")
    reset("V/JPG/1/A.JPG", "V/CR3/2/A.CR3")
    assert refused("V/JPG/1", "V/CR3/2", "x")
    # Dossiers entiers, en gardant le nom du second : anciens noms et sous-dossiers par jour disparaissent.
    reset("V1/JPG/1/A.JPG", "V1/RAW/1/A.CR3", "V1/notes.txt", "V2/JPG/1/B.JPG", "V2/JPG/C.JPG", "V2/VIDEO/F.MP4",
          "V2/D.JPG", "Autre/D.JPG")
    (root / "V1" / tri.SEEN).write_text("JPG/1/A.JPG\n")
    merge("V1", "V2", "V2")
    assert files(root) == {"V2/JPG/A.JPG", "V2/CR3/A.CR3", "V2/JPG/B.JPG", "V2/JPG/C.JPG", "V2/JPG/D.JPG",
                           "V2/MP4/F.MP4", "V2/notes.txt", "Autre/D.JPG"}
    assert not (root / "V2/VIDEO").exists()
    # Les photos déjà jetées restent dans trash, même si elles portent le même nom.
    reset("V1/JPG/A.JPG", "V1/trash/JPG/Z.JPG", "V2/JPG/B.JPG", "V2/trash/JPG/Z.JPG")
    merge("V1", "V2", "V3")
    assert files(root) == {"V3/JPG/A.JPG", "V3/JPG/B.JPG", "V3/trash/V1/JPG/Z.JPG", "V3/trash/V2/JPG/Z.JPG"}
    reset("V2/JPG/1/B.JPG", "V2/JPG/3/C.JPG", "Autre/D.JPG")
    for a, b, name in (("V2", "V2/JPG/1", "x"), ("V2", "V2", "x"), ("V2/JPG", "Autre", "x"), ("V2", "Autre", "trash"),
                       ("V2/JPG/1", "V2/JPG/3", "JPG")):
        assert refused(a, b, name)
    reset("V/JPG/1/A.JPG", "V/JPG/2/B.JPG", "V/JPG/3/C.JPG")
    (root / "V/3").mkdir()
    assert refused("V/JPG/1", "V/JPG/2", "3")  # nom déjà pris
    # Trois dossiers d'un coup ; un doublon entre le 2e et le 3e bloque tout.
    trio = [root / f"V/JPG/{i}" for i in "123"]
    reset("V/JPG/1/A.JPG", "V/JPG/2/B.JPG", "V/JPG/3/B.JPG")
    before = files(root)
    try:
        tri.gather(root, trio, "x", root)
        raise AssertionError("doublon accepté")
    except ValueError:
        assert files(root) == before
    reset("V/JPG/1/A.JPG", "V/JPG/2/B.JPG", "V/JPG/3/C.JPG", "V/CR3/3/C.CR3")
    tri.gather(root, trio, "x", root)
    assert files(root) == {"V/x/JPG/A.JPG", "V/x/JPG/B.JPG", "V/x/JPG/C.JPG", "V/x/CR3/C.CR3"}
    reset("V/JPG/1/A.JPG", "V/JPG/2/B.JPG", "V/JPG/3/C.JPG")
    # Panne au milieu : tout revient en place.
    real, calls = Path.rename, []

    def broken(self, target):
        calls.append(self)
        if len(calls) == 2:
            raise OSError(28, "disque plein")
        return real(self, target)

    with mock.patch.object(Path, "rename", broken):
        assert refused("V/JPG/1", "V/JPG/2", "x")


def test_merge_window(root):
    for name in ("V/JPG/1/A.JPG", "V/CR3/1/A.CR3", "V/JPG/2/B.JPG", "V/CR3/2/B.CR3"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(b"x")
    window = tri.Browser(root, root / "V", root)
    window.show()
    window.next_folder(2)
    assert window.folder() == root / "V/CR3/1" and list(window.mergeable(window.folder())) == ["2"]
    window.toggle()

    def accept():
        dialog = QApplication.activeModalWidget()
        button = next(b for b in dialog.findChildren(tri.QPushButton) if b.text() == "Fusionner")
        name = dialog.findChild(tri.QLineEdit)
        assert name.text() == "" and not button.isEnabled()  # nom à choisir
        name.setText("Kyoto")
        assert not button.isEnabled()
        dialog.findChild(tri.QListWidget).item(0).setCheckState(tri.Qt.CheckState.Checked)
        assert button.isEnabled()
        if len(sys.argv) > 1:
            dialog.grab().save(sys.argv[1].replace(".png", "-fusion.png"))
        dialog.accept()

    tri.QTimer.singleShot(200, accept)
    window.merge()
    assert files(root) == {f"V/Kyoto/{side}/{n}" for side, n in (
        ("JPG", "A.JPG"), ("CR3", "A.CR3"), ("JPG", "B.JPG"), ("CR3", "B.CR3"))}
    assert window.folder() == root / "V/Kyoto" and [len(p) for p in window.shown] == [2, 2]
    assert window.rejected == {root / "V/Kyoto/JPG/A.JPG"}
    menu = window.findChild(tri.QMenuBar).actions()[0].menu()
    texts = [a.text() for a in menu.actions()]
    assert "Renommer le dossier\tR" in texts and "Fusionner avec d'autres dossiers\tM" in texts
    if len(sys.argv) > 1:
        menu.popup(window.mapToGlobal(window.rect().topLeft()))
        QApplication.processEvents()
        menu.grab().save(sys.argv[1].replace(".png", "-options.png"))
        menu.close()
        window.grab().save(sys.argv[1].replace(".png", "-barre.png"))
    window.rejected.clear()
    window.close()


def test_open_subfolder(root):
    """Ouvrir seulement Bateau/JPG : le CR3 de Bateau/RAW part quand même."""
    photos = root / "Photos"
    for name in ("Photos/Bateau/JPG/A.JPG", "Photos/Bateau/RAW/A.CR3", "Photos/Japon/B.JPG",
                 "Ailleurs/JPG/20261222/C.JPG", "Ailleurs/CR3/20261222/C.CR3"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(b"x")
    for name in ("JPG/D.JPG", "CR3/D.CR3"):
        (photos / "Voyage" / name).parent.mkdir(parents=True)
        (photos / "Voyage" / name).write_bytes(b"x")
    for folder, base, opened, names in (
            (photos / "Bateau/JPG", photos, photos / "Bateau", {"A.JPG", "A.CR3"}),
            (photos / "Voyage", photos, photos / "Voyage", {"D.JPG", "D.CR3"}),
            (root / "Ailleurs/JPG/20261222", root / "Ailleurs", root / "Ailleurs", {"C.JPG", "C.CR3"})):
        assert tri.scan_root(folder, photos) == base
        window = tri.Browser(base, folder)
        window.show()
        assert len(window.photos) == 1 and window.folder() == folder
        window.toggle()
        with (mock.patch.object(QMessageBox, "information"),
              mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes)):
            window.discard()
        assert {f.name for f in (opened / "trash").rglob("*.*")} == names and not window.shown
        assert not (photos / "trash").exists()
        window.close()
    assert (photos / "Japon/B.JPG").exists()
    assert tri.scan_root(root / "Vacances", photos) == root / "Vacances"


def test_choose_folder(root):
    (root / "Bateau").mkdir()

    def drive(action):
        dialog = QApplication.activeModalWidget()
        if len(sys.argv) > 1:
            dialog.grab().save(sys.argv[1].replace(".png", "-choix.png"))
        action(dialog)

    def click_first_and_open(dialog):
        view = dialog.findChild(QTreeView, "treeView")
        first = view.visualRect(view.model().index(0, 0, view.rootIndex()))
        QTest.mouseClick(view.viewport(), tri.Qt.MouseButton.LeftButton, pos=first.center())
        dialog.accept()

    for action, expected in ((lambda d: d.accept(), root), (lambda d: d.reject(), None),
                             (click_first_and_open, root / "Bateau"),
                             (lambda d: d.done(2), "retry"), (lambda d: d.done(3), "clean")):
        tri.QTimer.singleShot(200, lambda: drive(action))
        assert tri.choose_folder(root, root, "Quel dossier ouvrir ?", "Aucun appareil prêt.", "Ouvrir", True) == expected


def test_clean_camera(root):
    data = {"A.JPG": b"aa", "A.CR3": b"raw", "GEO.JPG": b"avant", "JETE.JPG": b"jete", "NEUF.JPG": b"neuf",
            "VERROU.JPG": b"v"}
    camera = FakeCamera(dict(data))
    camera.close = nothing

    def delete(folder, name):
        if name == "VERROU.JPG":
            raise tri.CameraError("protégé")
        del camera.data[name]
    camera.delete = delete
    (root / tri.IMPORTED).write_text("".join(f"{f[4]}\n" for f in tri.camera_files(camera, nothing) if f[1] != "NEUF.JPG"))
    for name, content in (("V/JPG/A.JPG", b"aa"), ("V/CR3/A.CR3", b"raw"), ("V/JPG/GEO.JPG", b"apres geotag"),
                          ("V/JPG/GEO.JPG_original", b"avant"), ("V/JPG/VERROU.JPG", b"v"),
                          ("trash/JETE.JPG", b"jete"), ("V/JPG/NEUF.JPG", b"neuf")):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(content)
    before = files(root)

    def clean(button):
        def click():
            box = QApplication.activeModalWidget()
            if len(sys.argv) > 1 and button == "Annuler":
                box.grab().save(sys.argv[1].replace(".png", "-appareil.png"))
            next(b for b in box.buttons() if b.text().startswith(button)).click()
        with (mock.patch.object(tri, "connect", lambda: camera), mock.patch.object(QMessageBox, "warning") as warning):
            wait = tri.QTimer()
            wait.timeout.connect(lambda: isinstance(QApplication.activeModalWidget(), QMessageBox) and click())
            wait.start(50)
            status = tri.clean_camera(root)
            wait.stop()
        return status, warning.call_count

    assert clean("Annuler") == ("Rien n'a été supprimé de l'appareil.", 0) and camera.data == data
    # Présentes sur le PC seulement ; la photo protégée est signalée.
    assert clean("Supprimer les 4 ") == ("3 fichier(s) supprimé(s) de l'appareil.", 1)
    assert set(camera.data) == {"JETE.JPG", "NEUF.JPG", "VERROU.JPG"}
    clean("Tout supprimer (2)")
    assert set(camera.data) == {"NEUF.JPG", "VERROU.JPG"}  # jamais importée : gardée
    assert files(root) == before  # rien ne change sur le PC
    # Autre photo sous le même nom : refus.
    changed, refused = [], []
    tri.delete_files(camera, [("/DCIM", "NEUF.JPG", 99, 0, "")], changed, refused, nothing)
    assert not changed and refused and "NEUF.JPG" in camera.data


def test_docker_limit(root):
    """Hors de PICTURES, le dossier est refusé et la question reposée."""
    (root / "Pictures").mkdir()

    def refuse(*_):
        tri.QTimer.singleShot(200, lambda: QApplication.activeModalWidget().reject())

    with (mock.patch.dict(os.environ, PICTURES=str(root / "Pictures")),
          mock.patch.object(QMessageBox, "warning", side_effect=refuse) as warning):
        tri.QTimer.singleShot(200, lambda: QApplication.activeModalWidget().accept())
        assert tri.choose_folder(root, root, "", "", "Ouvrir") is None and warning.call_count == 1


def test_main(root):
    """Appareil, puis choix du dossier, puis fenêtre ; « Rechercher l'appareil » recommence."""
    steps = []
    imports = iter([(None, "absent"), (root / "Voyage", "importé")])
    choices = iter(["retry", root])
    with (mock.patch.object(sys, "argv", ["tri-photos", str(root)]), mock.patch.dict(os.environ, SANS_IMPORT=""),
          mock.patch.object(tri, "QApplication"),
          mock.patch.object(tri, "run_import", lambda r: steps.append("appareil") or next(imports)),
          mock.patch.object(tri, "sort_new", lambda a, dest, r: steps.append(f"tri {dest.name}") or True),
          mock.patch.object(tri, "choose_folder", lambda r, start, title, status, *a, **k: steps.append(status) or next(choices)),
          mock.patch.object(tri, "Browser"), mock.patch.object(tri, "show", lambda a, w: steps.append("fenêtre"))):
        tri.main()
    assert steps == ["appareil", "absent", "appareil", "tri Voyage", "importé", "fenêtre"]


def test_sort(root):
    draw(root / "JPG/20261222/A.JPG", HOUSE)
    draw(root / "JPG/20261222/B.JPG", HOUSE, 12)
    draw(root / "JPG/20261222/C.JPG", SEA, when=1_700_000_600)
    (root / "CR3/20261222").mkdir(parents=True)
    for name in ("A", "B", "C", "SEUL"):
        (root / f"CR3/20261222/{name}.CR3").write_bytes(b"raw")
    groups, reviewed = tri.review_groups(root, nothing)
    assert [[p[0].stem for p in g] for g in groups] == [["A", "B"]]  # C, sans doublon, n'est pas proposée
    window = tri.Sorter(root, groups, reviewed)
    window.show()
    window.reject_all()
    assert len(marked(window)) == 4
    window.reject_all()
    assert not marked(window)
    window.strip.setCurrentRow(1)
    window.keep_only()
    QApplication.processEvents()
    if len(sys.argv) > 1:
        window.grab().save(sys.argv[1])
    window.toggle_compare()
    window.zoom()
    QApplication.processEvents()
    left, right = window.views[:2]
    assert right.isVisible() and not window.views[2].isVisible()
    assert not left.fitted and not right.fitted  # zoom synchronisé
    assert abs(left.position()[0] - right.position()[0]) < 0.01
    if len(sys.argv) > 1:
        window.zoom()
        QApplication.processEvents()
        window.grab().save(sys.argv[1].replace(".png", "-comparer.png"))
        window.zoom()
    window.zoom()
    assert left.fitted and right.fitted
    window.toggle_compare()
    assert "terminer" in window.title.text()
    window.strip.setCurrentRow(1)
    assert window.shown() == [window.group[1]] and not right.isVisible()
    trashed = []
    with (mock.patch.object(tri, "trash", lambda _, files: trashed.extend(files) or []),
          mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No)):
        window.go(1)
        assert not trashed and not window.finished  # refus : rien ne part
    with (mock.patch.object(tri, "trash", lambda _, files: trashed.extend(files) or []),
          mock.patch.object(QMessageBox, "information") as summary,
          mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes)):
        window.go(1)
    assert "2 fichier(s) déplacé(s)" in summary.call_args.args[2]
    assert {f.name for f in trashed} == {"A.JPG", "A.CR3"}
    assert tri.review_groups(root, nothing) == ([], [])  # déjà trié : ne revient pas


def test_steps(root):
    for day, when in (("20261221", 1_700_000_000), ("20261222", 1_700_090_000)):
        draw(root / f"JPG/{day}/A.JPG", HOUSE, when=when)
        draw(root / f"JPG/{day}/B.JPG", HOUSE, 12, when=when)
        draw(root / f"JPG/{day}/C.JPG", SEA, when=when + 600)
    groups, _ = tri.review_groups(root, nothing)
    assert [[p[0].stem for p in g] for g in groups] == [["A", "B"], ["A", "B"]]  # un groupe par jour, sans C


def test_resize(root):
    photos = [[root / f"JPG/1/{i}.JPG"] for i in range(14)]
    for photo in photos:
        draw(photo[0], HOUSE)
    window = tri.Sorter(root, [photos, photos[:3]], [])
    window.show()
    window.resize(1900, 1000)
    window.strip.setCurrentRow(13)
    QTest.qWait(50)
    window.resize(700, 700)
    QTest.qWait(50)
    assert window.width() == 700  # le titre ne bloque pas la largeur
    strip = window.strip
    visible = strip.viewport().rect().adjusted(0, 0, 1, 0)  # Qt s'arrête à 1 pixel du bord
    assert visible.contains(strip.visualItemRect(strip.currentItem()))
    assert strip.verticalScrollBar().maximum() == 0
    window.go(1)
    QTest.qWait(50)
    window.toggle()  # « TERMINATED » élargit la vignette
    QTest.qWait(50)
    rects = [strip.visualItemRect(strip.item(i)) for i in range(3)]
    assert not rects[0].intersects(rects[1]) and not rects[1].intersects(rects[2])  # vignettes côte à côte
    window.toggle()
    window.toggle_compare()
    QTest.qWait(50)
    sizes = [view.size() for view in window.views[:3]]
    assert max(s.width() for s in sizes) - min(s.width() for s in sizes) <= 1
    assert max(s.height() for s in sizes) - min(s.height() for s in sizes) <= 1
    for maximized in (False, True):  # le plein écran rend la fenêtre comme avant
        window.showMaximized() if maximized else window.showNormal()
        window.toggle_fullscreen()
        assert window.isFullScreen()
        window.toggle_fullscreen()
        assert not window.isFullScreen() and window.isMaximized() == maximized
    window.close()


def test_terminated(root):
    photos = [[root / f"JPG/1/{name}.JPG"] for name in "AB"]
    for photo in photos:
        draw(photo[0], [])  # fond bleu uni
    window = tri.Sorter(root, [photos], [])
    window.show()
    QTest.qWait(50)
    view = window.views[0]

    def red(part):
        """Le rouge du bandeau est-il visible dans cette zone de la photo (fractions de sa taille) ?"""
        image, (x, y, w, h) = view.grab().toImage(), part
        area = QRect(int(x * image.width()), int(y * image.height()), int(w * image.width()), int(h * image.height()))
        return any(image.pixelColor(i, j) == QColor("#ed2015") for i in range(area.left(), area.right(), 3)
                   for j in range(area.top(), area.bottom(), 3))

    def grey():
        pixel = view.grab().toImage().pixelColor(view.width() // 2, view.height() // 4)
        return pixel.red() == pixel.green() == pixel.blue()

    everywhere, above, below = (0, 0, 1, 1), (0, 0, 1, .35), (0, .65, 1, .35)
    assert not red(everywhere) and not grey()
    window.toggle()
    for size in ((1300, 900), (700, 700)):  # le bandeau suit la taille de la fenêtre
        window.resize(*size)
        QTest.qWait(50)
        assert view.badge.size() == view.size()
        assert red((.1, .4, .2, .2)) and red((.7, .4, .2, .2)) and not red(above) and not red(below)
        assert grey()

    # Souris envoyée à la fenêtre, pas à la vue : le bandeau ne doit pas l'intercepter.
    handle, centre = window.windowHandle(), view.mapTo(window, view.rect().center())
    QTest.mouseDClick(handle, Qt.MouseButton.LeftButton, pos=centre)
    assert not view.fitted
    before = view.position()
    QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=centre)
    QTest.mouseMove(handle, centre + QPoint(60, 40))
    QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=centre + QPoint(60, 40))
    assert view.position() != before

    view.fit()
    window.strip.setCurrentRow(1)
    assert not red(everywhere)  # l'autre photo est gardée
    window.toggle_compare()
    QTest.qWait(50)
    assert [v.badge.isVisible() for v in window.views[:2]] == [True, False]
    window.strip.setCurrentRow(0)
    window.toggle()
    assert not red(everywhere) and not grey()  # gardée de nouveau : en couleurs
    window.close()


def test_video(root):
    clip = root / "V/MP4/MVI_1.MP4"
    clip.parent.mkdir(parents=True)
    thumbnail = root / "V/JPG/A.JPG"
    draw(thumbnail, HOUSE)
    clip.write_bytes(b"....CNDA" + thumbnail.read_bytes())
    assert not tri.video_thumbnail(clip).isNull()  # miniature des MP4 Canon
    assert [[f.name for f in photo] for photo in tri.scan(root)] == [["A.JPG"], ["MVI_1.MP4"]]
    if not tri.QMediaPlayer or not shutil.which("ffmpeg"):
        print("Lecture vidéo non testée : ffmpeg ou QtMultimedia absent")
        window = tri.Browser(root, root)
        window.show()
        window.step(1)
        window.toggle_view()  # un message, pas de plantage
        assert window.view.player is None
        window.close()
        return
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=640x360:r=25:d=3", "-c:v", "mpeg4",
                    str(clip)], check=True)
    window = tri.Browser(root, root)
    window.show()
    window.step(1)
    window.toggle_view()
    view = window.view

    def wait(condition):
        end = time.monotonic() + 10
        while not condition():
            assert time.monotonic() < end
            QTest.qWait(10)

    wait(lambda: view.shown_at > 200)
    assert view.item and view.sceneRect().width() > view.sceneRect().height() and not view.slider.isHidden()
    window.toggle()
    assert not view.badge.isHidden()
    window.toggle()
    view.pause()
    QTest.qWait(100)
    paused = view.shown_at
    QTest.qWait(200)
    assert view.shown_at == paused
    for ms in (2000, 0):  # saut en avant, puis en arrière
        view.slider.setValue(ms)
        wait(lambda: abs(view.shown_at - ms) < 100)
    view.slider.setValue(2800)
    view.pause()
    wait(lambda: view.player.position() >= view.player.duration() or view.shown_at == 0)
    view.pause()  # à la fin : repart du début
    wait(lambda: view.shown_at < 1000)
    process = view.frames.process
    window.step(-1)  # photo voisine : ffmpeg s'arrête
    assert view.player is None and view.slider.isHidden()
    wait(lambda: process.poll() is not None)
    window.step(1)
    assert view.player
    window.toggle_view()  # retour aux vignettes : plus de son
    assert view.player is None
    window.close()


def test_unreadable(root):
    good, bad = root / "JPG/1/A.JPG", root / "JPG/1/B.JPG"
    draw(good, HOUSE)
    bad.write_bytes(b"pas une image")
    window = tri.Sorter(root, [[[good], [bad]]], [])
    window.show()
    window.toggle_compare()
    window.zoom()
    window.strip.setCurrentRow(1)
    window.zoom()
    window.finished = True
    window.close()


def test_trash(root):
    photo = root / "CR3/20261222/A.CR3"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(b"raw")
    assert tri.trash(root, [photo]) == []
    moved = root / "trash/CR3/20261222/A.CR3"
    assert not photo.exists() and moved.read_bytes() == b"raw"
    photo.write_bytes(b"autre")
    assert tri.trash(root, [photo]) == [photo]  # ne rien écraser
    assert moved.read_bytes() == b"raw" and photo.exists()
    assert tri.photos_by_day(root) == {"20261222": {"A": [photo]}}  # trash n'est pas trié


def test_alike():
    far = (1 << 20) - 1  # 20 bits d'écart
    assert tri.alike((0, 100), (far, 102))  # rafale
    assert not tri.alike((0, 100), (far, 120))
    assert tri.alike((0, 100), (0b111, 9999))  # doublon éloigné


def test_struct():
    # Valeurs de sizeof/offsetof sur gphoto2-camera.h 2.5.33, amd64
    assert (tri.C.sizeof(tri.FileInfo), tri.FileInfo.size.offset, tri.FileInfo.mtime.offset) == (272, 96, 184)


def test_progress():
    assert tri.with_progress("x", lambda p: p(1, 2) or 42) == 42
    try:
        tri.with_progress("x", lambda p: 1 / 0)
    except ZeroDivisionError:
        return
    raise AssertionError("erreur perdue")


app = QApplication([])
app.setQuitOnLastWindowClosed(False)
for test in (test_import, test_run_import, test_clean_camera, test_docker_limit, test_browser, test_pairs, test_tab,
             test_rename, test_dates, test_reload, test_merge, test_merge_window, test_open_subfolder, test_choose_folder, test_main,
             test_sort, test_steps, test_resize, test_terminated, test_video, test_unreadable, test_trash):
    with tempfile.TemporaryDirectory() as tmp:
        test(Path(tmp))
test_alike()
test_struct()
test_progress()
print("OK")
