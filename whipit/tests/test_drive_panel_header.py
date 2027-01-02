from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("PyQt6")
from PyQt6.QtGui import QColor, QImage
from PyQt6.QtWidgets import QApplication

from whipit.ripping.identify import DiscInspectionResult
from whipit.ui.gui.drive_panel import DrivePanel
from whipit.ui.gui.widgets.drive_panel_header import DrivePanelHeader


def _make_image(path: Path, width: int = 80, height: int = 80, color: str = "#3399FF") -> Path:
    img = QImage(width, height, QImage.Format.Format_ARGB32)
    img.fill(QColor(color))
    assert img.save(str(path), "PNG")
    return path


def test_drive_panel_header_backdrop_blur_cache_and_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ = QApplication.instance() or QApplication([])
    header = DrivePanelHeader()
    header.resize(640, 220)
    assert header.has_backdrop is False

    art = _make_image(tmp_path / "cover.png")
    build_calls = 0
    import whipit.ui.gui.widgets.drive_panel_header as hdr_mod

    orig_build = hdr_mod._build_backdrop_image

    def spy_build(p: Path):
        nonlocal build_calls
        build_calls += 1
        return orig_build(p)

    monkeypatch.setattr(hdr_mod, "_build_backdrop_image", spy_build)

    header.set_backdrop_art(art, sync=True)
    assert header.has_backdrop is True
    assert build_calls == 1

    # Same file + mtime hits cache without re-blurring
    header.set_backdrop_art(art, sync=True)
    assert build_calls == 1

    # Repaint at multiple sizes succeeds cleanly
    grabbed = header.grab()
    assert not grabbed.isNull()
    header.resize(900, 260)
    assert not header.grab().isNull()

    # Clear removes active backdrop
    header.set_backdrop_art(None)
    assert header.has_backdrop is False
    header.close()
    header.deleteLater()


def test_drive_panel_header_fails_open_on_missing_or_corrupt_art(tmp_path: Path) -> None:
    _ = QApplication.instance() or QApplication([])
    header = DrivePanelHeader()
    header.resize(500, 180)

    header.set_backdrop_art(tmp_path / "does_not_exist.png", sync=True)
    assert header.has_backdrop is False

    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_bytes(b"not a real image")
    header.set_backdrop_art(corrupt, sync=True)
    assert header.has_backdrop is False

    header.set_backdrop_art(tmp_path, sync=True)
    assert header.has_backdrop is False
    assert not header.grab().isNull()
    header.close()
    header.deleteLater()


def test_drive_panel_header_async_discards_stale_result(tmp_path: Path) -> None:
    _ = QApplication.instance() or QApplication([])
    header = DrivePanelHeader()
    art = _make_image(tmp_path / "cover.png")

    stale_gen = header._generation
    header.set_backdrop_art(None)
    stale_img = QImage(32, 32, QImage.Format.Format_RGBA8888)
    stale_img.fill(QColor("#FF0000"))

    header._on_backdrop_ready(stale_gen, (str(art), 1), stale_img)
    assert header.has_backdrop is False
    header.close()
    header.deleteLater()


def test_drive_panel_backdrop_lifecycle_hooks(tmp_path: Path) -> None:
    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")
    calls: list[object] = []

    orig_set = panel.header_banner.set_backdrop_art

    def spy_set(art_path, *, sync: bool = False):
        calls.append(Path(art_path) if art_path is not None else None)
        return orig_set(art_path, sync=True)

    panel.header_banner.set_backdrop_art = spy_set  # type: ignore[method-assign]

    art_dl = _make_image(tmp_path / "downloaded.png", color="#2266CC")
    art_user = _make_image(tmp_path / "user.png", color="#CC6622")
    mbid = "bd6df540-a985-49a4-bde0-4a63e1c382a0"

    panel.session.mbid = mbid
    panel._on_cover_art_found(mbid, str(art_dl))
    assert calls[-1] == art_dl
    assert panel.header_banner.has_backdrop is True

    # Failed probe after user art is selected must not clear backdrop
    panel._apply_user_cover_art(art_user, "user.png")
    assert calls[-1] == art_user
    panel._on_cover_art_failed(mbid)
    assert panel.header_banner.has_backdrop is True

    # Failed manual identify must preserve user art backdrop
    panel._on_identify_finished(
        DiscInspectionResult(success=False, error_message="Timeout (120s) while inspecting disc in /dev/sr0."),
        silent=True,
    )
    assert panel.header_banner.has_backdrop is True

    # Reset restores downloaded art backdrop
    panel._reset_cover_art()
    assert calls[-1] == art_dl

    # Clearing disc state wipes backdrop
    panel._reset_disc_state(clear_user_art=True)
    assert calls[-1] is None
    assert panel.header_banner.has_backdrop is False

    # Inherited cover art updates backdrop
    panel.inherit_cover_art(art_dl, from_desc="Disc 1")
    assert calls[-1] == art_dl
    assert panel.header_banner.has_backdrop is True

    panel.close()
    panel.deleteLater()


def test_release_combo_ignores_wheel_and_locks_during_rip() -> None:
    from PyQt6.QtCore import QPoint, QPointF, Qt
    from PyQt6.QtGui import QWheelEvent

    from whipit.models import ReleaseOption

    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")
    try:
        rel1 = ReleaseOption(mbid="11111111-1111-1111-1111-111111111111", artist="Artist", title="Album A")
        rel2 = ReleaseOption(mbid="22222222-2222-2222-2222-222222222222", artist="Artist", title="Album B")
        panel.session.matching_releases = [rel1, rel2]
        panel.session.select_release(rel1)
        panel.release_combo.blockSignals(True)
        panel.release_combo.addItem("Album A")
        panel.release_combo.addItem("Album B")
        panel.release_combo.setCurrentIndex(0)
        panel.release_combo.blockSignals(False)

        wheel = QWheelEvent(
            QPointF(10, 10),
            QPointF(10, 10),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        panel.release_combo.wheelEvent(wheel)
        assert wheel.isAccepted() is False
        assert panel.release_combo.currentIndex() == 0
        assert panel.session.mbid == rel1.mbid

        class RunningWorker:
            def isRunning(self) -> bool:
                return True

        panel._set_controls_running(True)
        assert panel.release_combo.isEnabled() is False

        panel.worker = RunningWorker()  # type: ignore[assignment]
        panel._on_release_combo_changed(1)
        assert panel.session.mbid == rel1.mbid

        panel.worker = None
        panel._set_controls_running(False)
        assert panel.release_combo.isEnabled() is True
    finally:
        panel.worker = None
        panel.close()
        panel.deleteLater()
