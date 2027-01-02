"""Regression tests for the redesigned DrivePanel layout hierarchy and header controls."""

from __future__ import annotations

from typing import Optional

import pytest
from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLayout, QSizePolicy, QVBoxLayout, QWidget

from whipit.ui.gui.drive_panel import DrivePanel, _format_completion_message
from whipit.ui.gui.styles import COLOR_ACCENT_RED, VERIFICATION_BADGE_ACCURATE
from whipit.ui.gui.widgets import DrivePanelHeader


def _find_direct_layout(root: QLayout, target: QWidget) -> Optional[QLayout]:
    for idx in range(root.count()):
        item = root.itemAt(idx)
        if item is None:
            continue
        if item.widget() is target:
            return root
        sub = item.layout()
        if sub is not None:
            found = _find_direct_layout(sub, target)
            if found is not None:
                return found
    return None


def _layout_contains_widget(layout: QLayout, target: QWidget) -> bool:
    for idx in range(layout.count()):
        item = layout.itemAt(idx)
        if item is None:
            continue
        if item.widget() is target:
            return True
        sub = item.layout()
        if sub is not None and _layout_contains_widget(sub, target):
            return True
    return False


def test_drive_panel_top_level_layout_order() -> None:
    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")
    main_layout = panel.layout()
    assert isinstance(main_layout, QVBoxLayout)
    assert main_layout.count() == 6

    header_item = main_layout.itemAt(0)
    pipeline_item = main_layout.itemAt(1)
    progress_item = main_layout.itemAt(2)
    tracks_item = main_layout.itemAt(3)
    controls_item = main_layout.itemAt(4)
    overrides_item = main_layout.itemAt(5)

    assert isinstance(header_item.widget(), DrivePanelHeader)
    pipeline_w = pipeline_item.widget()
    assert isinstance(pipeline_w, QFrame) and pipeline_w.objectName() == "pipelineFrame"

    progress_w = progress_item.widget()
    assert type(progress_w) is QWidget and progress_w.objectName() == "progressGroup"

    tracks_w = tracks_item.widget()
    assert type(tracks_w) is QWidget and tracks_w.objectName() == "albumTracksGroup"
    assert main_layout.stretch(3) == 1

    controls_layout = controls_item.layout()
    assert isinstance(controls_layout, QHBoxLayout)
    for btn in (panel.identify_btn, panel.start_btn, panel.eject_btn, panel.cancel_btn):
        assert _layout_contains_widget(controls_layout, btn)

    overrides_layout = overrides_item.layout()
    assert isinstance(overrides_layout, QHBoxLayout)
    for chk in (panel.keep_going_chk, panel.raw_rescue_chk, panel.unknown_chk, panel.overwrite_chk):
        assert _layout_contains_widget(overrides_layout, chk)


def test_drive_panel_header_condensed_and_drive_info_repositioned() -> None:
    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")

    for widget in (
        panel.interface_badge,
        panel.speed_badge,
        panel.cache_badge,
        panel.offset_badge,
        panel.disc_status_badge,
        panel.calibrate_btn,
        panel.drive_info_lbl,
    ):
        assert panel.header_banner.isAncestorOf(widget)

    assert not hasattr(panel, "settings_btn")
    assert panel.calibrate_btn.objectName() == "calibrateBtn"
    assert panel.calibrate_btn.text() == ""
    assert not panel.calibrate_btn.icon().isNull()

    meta_layout = _find_direct_layout(panel.header_banner.layout(), panel.external_links_lbl)
    assert meta_layout is not None
    assert _find_direct_layout(panel.header_banner.layout(), panel.drive_info_lbl) is meta_layout
    assert meta_layout.indexOf(panel.drive_info_lbl) > meta_layout.indexOf(panel.external_links_lbl)

    panel.set_device("/dev/sr0")
    txt = panel.drive_info_lbl.text()
    assert COLOR_ACCENT_RED in txt
    assert "/dev/sr0" in txt

    panel.set_device("/dev/sr0<b>")
    assert "&lt;b&gt;" in panel.drive_info_lbl.text()

    panel.set_device(None)
    assert panel.drive_info_lbl.text() == "No optical drive assigned"


def test_drive_panel_progress_bars_fixed_height_and_grouping() -> None:
    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")

    for widget in (
        panel.hud_stats_lbl,
        panel.sector_heatmap,
        panel.rip_progress_bar,
        panel.opus_progress_bar,
        panel.opus_progress_lbl,
    ):
        assert panel.progress_group.isAncestorOf(widget)

    assert panel.rip_progress_bar.minimumHeight() == 22
    assert panel.rip_progress_bar.maximumHeight() == 22
    assert panel.opus_progress_bar.minimumHeight() == 22
    assert panel.opus_progress_bar.maximumHeight() == 22


def test_drive_panel_calibrate_button_icon_and_tooltip_states(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")

    monkeypatch.setattr("whipit.ui.gui.drive_panel.get_stored_drive_offset", lambda dev: None)
    panel._update_offset_display()
    assert panel.calibrate_btn.text() == ""
    assert not panel.calibrate_btn.icon().isNull()
    assert panel.calibrate_btn.accessibleName() == "Calibrate Drive"
    assert panel.calibrate_btn.toolTip() == "Calibrate optical drive read offset"

    monkeypatch.setattr("whipit.ui.gui.drive_panel.get_stored_drive_offset", lambda dev: 6)
    panel._update_offset_display()
    assert panel.calibrate_btn.text() == ""
    assert not panel.calibrate_btn.icon().isNull()
    assert panel.calibrate_btn.accessibleName() == "Recalibrate Drive"
    assert "+6" in panel.calibrate_btn.toolTip()

    clicked = 0

    def spy_calibrate() -> None:
        nonlocal clicked
        clicked += 1

    monkeypatch.setattr(panel, "_on_calibrate_clicked", spy_calibrate)
    panel.calibrate_btn.clicked.disconnect()
    panel.calibrate_btn.clicked.connect(spy_calibrate)
    panel.calibrate_btn.click()
    assert clicked == 1


def test_drive_panel_controls_running_state_after_reposition() -> None:
    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")

    panel._set_controls_running(True)
    assert not panel.identify_btn.isEnabled()
    assert not panel.start_btn.isEnabled()
    assert not panel.lookup_barcode_btn.isEnabled()
    assert not panel.edit_meta_btn.isEnabled()
    assert not panel.release_combo.isEnabled()
    assert panel.cancel_btn.isEnabled()

    panel._set_controls_running(False)
    assert panel.identify_btn.isEnabled()
    assert panel.start_btn.isEnabled()
    assert panel.lookup_barcode_btn.isEnabled()
    assert panel.edit_meta_btn.isEnabled()
    assert panel.release_combo.isEnabled()
    assert not panel.cancel_btn.isEnabled()


def test_format_completion_message_variants() -> None:
    assert (
        _format_completion_message(
            "Archive committed to /mnt/storage/flac/Artist - Album (Average speed: 12.5x)"
        )
        == "✓ Rip Complete: Artist - Album (Average speed: 12.5x)"
    )
    assert (
        _format_completion_message(
            "Archive committed to /mnt/storage/flac/Artist - Album (FLAC) (Average speed: 14.2x)"
        )
        == "✓ Rip Complete: Artist - Album (FLAC) (Average speed: 14.2x)"
    )
    assert (
        _format_completion_message("Archive committed to /mnt/storage/flac/Artist - Album/")
        == "✓ Rip Complete: Artist - Album"
    )
    assert (
        _format_completion_message(
            "Partial archive rescued and committed to /mnt/storage/flac/Artist - Album (Partial)"
        )
        == "✓ Partial Archive Rescued: Artist - Album (Partial)"
    )
    assert _format_completion_message("Archive committed to   ") == "Archive committed to   "
    assert _format_completion_message("Custom completion message") == "Custom completion message"


def test_workflow_finished_completion_notice_and_tooltip_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")

    full_msg = "Archive committed to /mnt/storage/flac/Artist - Album (Average speed: 12.5x)"
    panel._on_workflow_finished(True, full_msg)
    assert panel.phase_detail_lbl.text() == "✓ Rip Complete: Artist - Album (Average speed: 12.5x)"
    assert panel.phase_detail_lbl.toolTip() == full_msg

    partial_msg = "Partial archive rescued and committed to /mnt/storage/flac/Artist - Album (Partial)"
    panel._on_workflow_finished(True, partial_msg)
    assert panel.phase_detail_lbl.text() == "✓ Partial Archive Rescued: Artist - Album (Partial)"
    assert panel.phase_detail_lbl.toolTip() == partial_msg

    panel._on_workflow_finished(True, "Custom status")
    assert panel.phase_detail_lbl.text() == "Custom status"
    assert panel.phase_detail_lbl.toolTip() == ""

    panel.phase_detail_lbl.setToolTip(full_msg)
    panel._on_workflow_finished(False, "Workflow aborted")
    assert panel.phase_detail_lbl.text() == "Workflow aborted"
    assert panel.phase_detail_lbl.toolTip() == ""

    panel.phase_detail_lbl.setToolTip(full_msg)
    panel._reset_disc_state()
    assert panel.phase_detail_lbl.toolTip() == ""

    panel.phase_detail_lbl.setToolTip(full_msg)
    panel.release_rip_on_switch()
    assert panel.phase_detail_lbl.toolTip() == ""

    class _DummyIdentifyWorker(QObject):
        line_received = pyqtSignal(str)
        inspection_completed = pyqtSignal(object)
        finished = pyqtSignal()

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__()

        def isRunning(self) -> bool:
            return False

        def start(self) -> None:
            pass

    class _DummyRipWorker(QObject):
        workflow_finished = pyqtSignal(bool, str)
        finished = pyqtSignal()

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__()

        def isRunning(self) -> bool:
            return False

        def start(self) -> None:
            pass

    monkeypatch.setattr("whipit.ui.gui.drive_panel.get_missing_dependencies", lambda: [])
    monkeypatch.setattr("whipit.ui.gui.main_window.IdentifyWorker", _DummyIdentifyWorker)
    monkeypatch.setattr("whipit.ui.gui.main_window.RipWorker", _DummyRipWorker)

    panel.phase_detail_lbl.setToolTip(full_msg)
    panel.identify_disc(silent=True)
    assert panel.phase_detail_lbl.toolTip() == ""

    panel.phase_detail_lbl.setToolTip(full_msg)
    panel.start_rip()
    assert panel.phase_detail_lbl.toolTip() == ""


def test_drive_panel_verification_badge_hugs_text_width() -> None:
    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")
    panel.resize(1000, 760)

    assert not panel.verification_lbl.wordWrap()
    assert panel.verification_lbl.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Maximum
    assert panel.verification_lbl.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Fixed
    meta_layout = _find_direct_layout(panel.header_banner.layout(), panel.verification_lbl)
    assert meta_layout is not None
    idx = meta_layout.indexOf(panel.verification_lbl)
    assert idx >= 0
    item = meta_layout.itemAt(idx)
    assert item is not None
    assert bool(item.alignment() & Qt.AlignmentFlag.AlignLeft)

    panel.verification_lbl.setText("✓ AccurateRip: Verified (All tracks matched)")
    panel.verification_lbl.setStyleSheet(VERIFICATION_BADGE_ACCURATE)
    panel.verification_lbl.setVisible(True)
    panel.show()
    QApplication.processEvents()
    meta_width = meta_layout.geometry().width()
    assert meta_width > 0
    assert panel.verification_lbl.width() < meta_width
    assert panel.verification_lbl.height() >= panel.verification_lbl.sizeHint().height()
    panel.close()
