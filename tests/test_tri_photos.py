"""python3 tests/test_tri_photos.py"""
import os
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
from PyQt6.QtCore import QRect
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
    assert tree(dest) == {"JPG/A.JPG", "CR3/A.CR3", "video/V.MP4"}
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
          mock.patch.object(tri, "choose_folder", side_effect=[None, dest]) as choose):
        assert tri.run_import(root)[0] is None and not tree(dest)  # annulé : rien n'est copié
        assert tri.run_import(root)[0] == dest and tree(dest) == {"JPG/A.JPG"}
        assert tri.run_import(root)[0] is None and choose.call_count == 2  # rien de nouveau : pas de question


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
    return [f for _, g in window.groups for photo in g if photo[0] in window.rejected for f in photo]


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

    assert rename("20261205", "Kyoto")
    assert (photos / "Voyage/JPG/Kyoto/A.JPG").exists() and (photos / "Voyage/CR3/Kyoto/A.CR3").exists()
    assert window.folder() == photos / "Voyage/CR3/Kyoto" and len(window.shown[0]) == 2
    assert window.rejected == {photos / "Voyage/JPG/Kyoto/A.JPG"}
    assert tri.read_lines(photos / "Voyage" / tri.SEEN) == {"JPG/Kyoto/A.JPG", "JPG/20261206/B.JPG"}
    for folder, name in (("Kyoto", "20261206"), ("Kyoto", "a/b"), ("Kyoto", "trash"), ("Kyoto", ""), ("JPG", "x")):
        assert not rename(folder, name)
    assert (photos / "Voyage/JPG/Kyoto/A.JPG").exists()
    assert rename("Voyage", "Japon 2026")  # dossier ouvert lui-même
    assert window.top == photos / "Japon 2026" and len(window.photos) == 2
    window.rejected.clear()
    window.close()
    window = tri.Browser(photos, photos, photos)
    assert not rename("Photos", "Autre") and photos.exists()
    window.close()


def test_open_subfolder(root):
    """Ouvrir seulement Bateau/JPG : le CR3 de Bateau/RAW part quand même."""
    photos = root / "Photos"
    for name in ("Photos/Bateau/JPG/A.JPG", "Photos/Bateau/RAW/A.CR3", "Photos/Japon/B.JPG",
                 "Ailleurs/JPG/20261222/C.JPG", "Ailleurs/CR3/20261222/C.CR3"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(b"x")
    for folder, base, names in ((photos / "Bateau/JPG", photos, {"A.JPG", "A.CR3"}),
                                (root / "Ailleurs/JPG/20261222", root / "Ailleurs", {"C.JPG", "C.CR3"})):
        assert tri.scan_root(folder, photos) == base
        window = tri.Browser(base, folder)
        window.show()
        assert len(window.photos) == 1 and window.folder() == folder
        window.toggle()
        with (mock.patch.object(QMessageBox, "information"),
              mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes)):
            window.discard()
        assert {f.name for f in (base / "trash").rglob("*.*")} == names and not window.shown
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
                             (lambda d: d.done(2), "retry")):
        tri.QTimer.singleShot(200, lambda: drive(action))
        assert tri.choose_folder(root, root, "Quel dossier ouvrir ?", "Aucun appareil prêt.", "Ouvrir", True) == expected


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
    assert [(similar, [p[0].stem for p in g]) for similar, g in groups] == [(True, ["A", "B"]), (False, ["C"])]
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
    assert "Étape 1" in window.title.text() and "étape 2" in window.next.text()
    window.go(1)
    assert "Étape 2" in window.title.text() and "Terminer" in window.next.text()
    if len(sys.argv) > 1:
        QApplication.processEvents()
        window.grab().save(sys.argv[1].replace(".png", "-etape2.png"))
    window.keep_only()  # sans effet hors des photos similaires
    window.toggle()
    assert {f.name for f in marked(window)} == {"A.JPG", "A.CR3", "C.JPG", "C.CR3"}
    window.toggle()
    window.go(-1)
    window.strip.setCurrentRow(1)
    assert window.shown() == [window.group[1]] and not right.isVisible()
    window.go(1)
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
    assert [similar for similar, _ in groups] == [True, True, False, False]  # tous les doublons d'abord


def test_unreadable(root):
    good, bad = root / "JPG/1/A.JPG", root / "JPG/1/B.JPG"
    draw(good, HOUSE)
    bad.write_bytes(b"pas une image")
    window = tri.Sorter(root, [(True, [[good], [bad]])], [])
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
for test in (test_import, test_run_import, test_docker_limit, test_browser, test_pairs, test_tab,
             test_rename, test_open_subfolder, test_choose_folder, test_main,
             test_sort, test_steps, test_unreadable, test_trash):
    with tempfile.TemporaryDirectory() as tmp:
        test(Path(tmp))
test_alike()
test_struct()
test_progress()
print("OK")
