"""Regression tests for Phase 5 GUI prompt dispatching, thread lifecycle, session metadata, and close handling."""

from __future__ import annotations

from pathlib import Path

import pytest

from whipit.models import ReleaseOption
from whipit.ripping.calibration import CalibrationAction


def test_dispatch_modal_prompt_handles_reload_cdr_unknown_and_purge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication, QInputDialog, QMessageBox

    from whipit.ui.gui.drive_panel import DrivePanel

    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")

    monkeypatch.setattr("whipit.ui.gui.drive_panel.prompt_wait_for_reload_dialog", lambda p, d, m: True)
    assert panel._dispatch_modal_prompt("wait_for_user_reload", ("/dev/sr0", "Insert CD")) is True

    monkeypatch.setattr(QMessageBox, "exec", lambda self: int(QMessageBox.StandardButton.Yes))
    assert panel._dispatch_modal_prompt("prompt_cdr_detected", "/dev/sr0") is True
    assert panel._dispatch_modal_prompt("prompt_unknown_disc", None) is True
    assert panel._dispatch_modal_prompt("confirm_install_dependencies", (["flac"], "apt install flac", "apt")) is True
    assert panel._dispatch_modal_prompt("confirm_purge_stage", (Path("/tmp/stage"), 3)) is True

    monkeypatch.setattr(QInputDialog, "getItem", lambda *a, **kw: ("/dev/sr1 (DRIVE_1)", True))
    assert (
        panel._dispatch_modal_prompt("select_loaded_drive", [("/dev/sr0", "DRIVE_0"), ("/dev/sr1", "DRIVE_1")])
        == "/dev/sr1"
    )

    monkeypatch.setattr(QInputDialog, "getItem", lambda *a, **kw: ("8x (Moderate)", True))
    assert panel._dispatch_modal_prompt("prompt_extraction_speed", None) == 8


def test_prompt_calibration_retry_dialog_forwards_error_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication, QDialog, QLabel

    from whipit.ui.gui.dialogs import prompt_calibration_retry_dialog

    _ = QApplication.instance() or QApplication([])
    captured_labels: list[str] = []
    orig_exec = QDialog.exec

    def spy_exec(self: QDialog) -> int:
        for lbl in self.findChildren(QLabel):
            captured_labels.append(lbl.text())
        return int(QDialog.DialogCode.Accepted)

    assert orig_exec is not None
    monkeypatch.setattr(QDialog, "exec", spy_exec)
    choice = prompt_calibration_retry_dialog(None, "/dev/sr0", error_reason="Specific drive read error")
    assert choice.action == CalibrationAction.MANUAL_OFFSET
    assert any("Specific drive read error" in txt for txt in captured_labels)


def test_eject_drive_preserves_detached_worker_cleanup_on_identify_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PyQt6")
    from PyQt6.QtCore import QObject, pyqtSignal
    from PyQt6.QtWidgets import QApplication

    from whipit.ui.gui.drive_panel import DrivePanel

    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")

    class FakeIdentifyWorker(QObject):
        line_received = pyqtSignal(str)
        inspection_completed = pyqtSignal(object)
        finished = pyqtSignal()

        def __init__(self) -> None:
            super().__init__()
            self.cancelled = False

        def cancel(self) -> None:
            self.cancelled = True

        def isRunning(self) -> bool:
            return False

    fake = FakeIdentifyWorker()
    detached_cleaned = []
    fake.line_received.connect(panel.log_emitted.emit)
    fake.finished.connect(panel._clear_identify_worker)
    fake.finished.connect(lambda: detached_cleaned.append(True))
    panel.identify_worker = fake  # type: ignore[assignment]

    panel.eject_drive()
    assert fake.cancelled is True
    assert panel.identify_worker is None
    fake.finished.emit()
    assert detached_cleaned == [True]


def test_calibration_disables_drive_controls_until_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PyQt6")
    from PyQt6.QtCore import QObject, pyqtSignal
    from PyQt6.QtWidgets import QApplication

    from whipit.ui.gui.drive_panel import DrivePanel

    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")
    panel.session.is_disc_loaded = True

    class DummyCalWorker(QObject):
        calibration_finished = pyqtSignal(bool, object, str)
        finished = pyqtSignal()

        def __init__(self, dev: str, adapter: object, parent: object = None) -> None:
            super().__init__()
            self.running = False

        def start(self) -> None:
            self.running = True

        def isRunning(self) -> bool:
            return self.running

    monkeypatch.setattr("whipit.ui.gui.main_window.CalibrationWorker", DummyCalWorker, raising=False)
    panel._on_calibrate_clicked()
    assert panel.start_btn.isEnabled() is False
    assert panel.identify_btn.isEnabled() is False
    assert panel.calibrate_btn.isEnabled() is False

    panel.calibrate_worker.running = False
    panel.calibrate_worker.calibration_finished.emit(True, 6, "OK")
    panel.calibrate_worker.finished.emit()
    assert panel.calibrate_btn.isEnabled() is True
    assert panel.identify_btn.isEnabled() is True
    assert panel.start_btn.isEnabled() is True


def test_active_session_to_album_metadata_preserves_country_and_cat_no() -> None:
    from whipit.ui.gui.session import ActiveSession

    session = ActiveSession()
    session.select_release(
        ReleaseOption(
            mbid="11111111-2222-3333-4444-555555555555",
            artist="Pink Floyd",
            title="Animals",
            country="UK",
            cat_no="SHVL 815",
            year="1977",
        )
    )
    meta = session.to_album_metadata()
    assert meta.country == "UK"
    assert meta.cat_no == "SHVL 815"
    assert meta.year == "1977"


def test_close_event_cancels_active_rip_without_duplicate_panel_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PyQt6")
    from PyQt6.QtGui import QCloseEvent
    from PyQt6.QtWidgets import QApplication, QMessageBox

    from whipit.ui.gui.main_window import MainWindow

    _ = QApplication.instance() or QApplication([])
    monkeypatch.setattr(MainWindow, "_trigger_drive_poll", lambda self: None)
    monkeypatch.setattr(MainWindow, "_startup_checks", lambda self: None)
    monkeypatch.setattr("whipit.ui.gui.main_window.get_drives_with_hardware_ids", lambda: [("/dev/sr0", "DRIVE_A")])

    win = MainWindow()
    try:
        panel = win.drive_panels["/dev/sr0"]
        calls = {"cancel": 0, "wait": 0, "prompts": 0}

        class RunningRipWorker:
            def isRunning(self) -> bool:
                return True

            def cancel(self) -> None:
                calls["cancel"] += 1

            def wait(self, msecs: int = 0) -> bool:
                calls["wait"] += 1
                return True

        panel.worker = RunningRipWorker()  # type: ignore[assignment]

        def mock_question(*a: object, **kw: object) -> QMessageBox.StandardButton:
            calls["prompts"] += 1
            return QMessageBox.StandardButton.Yes

        monkeypatch.setattr(QMessageBox, "question", mock_question)
        ev = QCloseEvent()
        win.closeEvent(ev)
        assert ev.isAccepted() is True
        assert calls["prompts"] == 1
        assert calls["cancel"] == 1
        assert calls["wait"] == 1
    finally:
        win.deleteLater()


def _install_mock_flac_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import re
    import subprocess
    import whipit.workflow  # noqa: F401

    def _track_num_from_path(p: object) -> str:
        m = re.match(r"^(\d+)", Path(str(p)).stem)
        return m.group(1).lstrip("0") or "1" if m else "1"

    def _mock_tracks_run(cmd: list[str], *a: object, **kw: object) -> subprocess.CompletedProcess[str]:
        t_num = _track_num_from_path(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, stdout=f"TRACKNUMBER={t_num}\n", stderr="")

    def _mock_read_tag(f: Path, tag: str) -> str | None:
        key = tag.upper()
        if key == "TRACKNUMBER":
            return _track_num_from_path(f)
        if key in ("ARTIST", "ALBUMARTIST"):
            return "Test Artist"
        if key == "ALBUM":
            return "Test Album"
        return None

    monkeypatch.setattr("whipit.validation.tracks.subprocess.run", _mock_tracks_run)
    for mod in ("whipit.workflow", "whipit.validation.flac"):
        monkeypatch.setattr(f"{mod}.read_flac_tag", _mock_read_tag)
        monkeypatch.setattr(f"{mod}.write_flac_tags", lambda f, tags: True)
        monkeypatch.setattr(f"{mod}.remove_flac_tags", lambda f, keys: True)
        monkeypatch.setattr(f"{mod}.get_flac_duration_seconds", lambda f: 180.0)
        monkeypatch.setattr(f"{mod}.flac_audio_sha256", lambda p: f"sha256_{Path(p).name}")


def test_partial_rip_missing_middle_track_without_cue_or_log_stages_successfully(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies a 5-track partial rip missing track 3 without CUE/log infers expected_tracks=5 and stages."""
    import threading
    from dataclasses import dataclass

    from whipit.models import AlbumMetadata
    from whipit.services.extraction_service import ExtractionService
    from whipit.services.stage_metadata_service import StageMetadataService
    from whipit.ui.base import NullInteractionAdapter

    _install_mock_flac_env(monkeypatch)

    whipper_stage = temp_env["cache"] / "stage_missing_mid"
    whipper_stage.mkdir(parents=True, exist_ok=True)
    candidate_stage = temp_env["output"] / ".whipit-stage.missing_mid"

    @dataclass
    class _FakeRipRes:
        success: bool = True
        partial: bool = True
        device_path: str = "/dev/sr0"
        effective_offset: int = 6
        speed: int = 8
        cancelled: bool = False
        elapsed_seconds: float = 20.0
        average_speed_x: float = 12.0

    class _FakeEngine:
        def __init__(self, **kwargs: object) -> None:
            self.stage_dir = Path(str(kwargs["stage_dir"]))

        def run_extraction(self, **kwargs: object) -> _FakeRipRes:
            for t_num in (1, 2, 4, 5):
                (self.stage_dir / f"{t_num:02d}.flac").write_bytes(f"FLAC_{t_num}".encode("ascii"))
            return _FakeRipRes()

    monkeypatch.setattr("whipit.workflow.RippingEngine", _FakeEngine)

    res = ExtractionService(engine_factory=_FakeEngine).extract_and_validate(
        device_path="/dev/sr0",
        speed=8,
        effective_offset=6,
        release_id=None,
        whipper_stage=whipper_stage,
        cache_dir=temp_env["cache"],
        full_log_path=None,
        auto_eject=False,
        keep_going=True,
        unknown_disc=True,
        current_metadata=AlbumMetadata(artist="Test Artist", album="Test Album"),
        ui=NullInteractionAdapter(),
        cancel_event=threading.Event(),
    )

    assert res.success is True
    assert res.partial is True
    assert res.expected_tracks == 5
    assert res.missing_tracks == [3]

    staging_res = StageMetadataService().stage_candidate(
        content_dir=res.content_dir,
        candidate_stage=candidate_stage,
        candidate_stage_opus=None,
        generate_opus=False,
        expected_tracks=res.expected_tracks,
        flac_files=res.flac_files,
        is_partial=res.partial,
        metadata=res.metadata,
        raw_tag_artist=res.raw_tag_artist,
        raw_tag_album=res.raw_tag_album,
        user_art=None,
        ui=NullInteractionAdapter(),
    )

    assert staging_res.success is True
    assert (candidate_stage / ".staged-ok").exists()
    assert len(staging_res.flac_files) == 4


def test_partial_rip_missing_trailing_track_with_exec_log_ignores_stub_cue(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies a 5-track partial rip missing track 5 uses whipper_exec.log rather than the 4-track stub CUE."""
    import threading
    from dataclasses import dataclass

    from whipit.models import AlbumMetadata
    from whipit.services.extraction_service import ExtractionService
    from whipit.services.stage_metadata_service import StageMetadataService
    from whipit.ui.base import NullInteractionAdapter

    _install_mock_flac_env(monkeypatch)

    whipper_stage = temp_env["cache"] / "stage_missing_tail"
    whipper_stage.mkdir(parents=True, exist_ok=True)
    candidate_stage = temp_env["output"] / ".whipit-stage.missing_tail"

    @dataclass
    class _FakeRipRes:
        success: bool = True
        partial: bool = True
        device_path: str = "/dev/sr0"
        effective_offset: int = 6
        speed: int = 8
        cancelled: bool = False
        elapsed_seconds: float = 20.0
        average_speed_x: float = 12.0

    class _FakeEngine:
        def __init__(self, **kwargs: object) -> None:
            self.stage_dir = Path(str(kwargs["stage_dir"]))

        def run_extraction(self, **kwargs: object) -> _FakeRipRes:
            for t_num in (1, 2, 3, 4):
                (self.stage_dir / f"{t_num:02d}.flac").write_bytes(f"FLAC_{t_num}".encode("ascii"))
            (self.stage_dir / "whipper_exec.log").write_text(
                "Reading track 4 of 5: 80 %\n",
                encoding="utf-8",
            )
            return _FakeRipRes()

    monkeypatch.setattr("whipit.workflow.RippingEngine", _FakeEngine)

    res = ExtractionService(engine_factory=_FakeEngine).extract_and_validate(
        device_path="/dev/sr0",
        speed=8,
        effective_offset=6,
        release_id=None,
        whipper_stage=whipper_stage,
        cache_dir=temp_env["cache"],
        full_log_path=None,
        auto_eject=False,
        keep_going=True,
        unknown_disc=True,
        current_metadata=AlbumMetadata(artist="Test Artist", album="Test Album"),
        ui=NullInteractionAdapter(),
        cancel_event=threading.Event(),
    )

    assert res.success is True
    assert res.partial is True
    assert res.expected_tracks == 5
    assert res.missing_tracks == [5]

    staging_res = StageMetadataService().stage_candidate(
        content_dir=res.content_dir,
        candidate_stage=candidate_stage,
        candidate_stage_opus=None,
        generate_opus=False,
        expected_tracks=res.expected_tracks,
        flac_files=res.flac_files,
        is_partial=res.partial,
        metadata=res.metadata,
        raw_tag_artist=res.raw_tag_artist,
        raw_tag_album=res.raw_tag_album,
        user_art=None,
        ui=NullInteractionAdapter(),
    )

    assert staging_res.success is True
    assert (candidate_stage / ".staged-ok").exists()


def test_cleanup_aborted_session_preserves_whipper_stage_when_staged_ok_missing(
    sample_manifest,
    temp_env: dict[str, Path],
) -> None:
    """Verifies cleanup_aborted_session preserves whipper_stage and discards unverified candidate_stage."""
    from whipit.recovery import RecoveryCoordinator
    from whipit.state_store import ManifestStore
    from whipit.ui.base import NullInteractionAdapter

    store = ManifestStore()
    cache_disc = sample_manifest.paths.whipper_stage / "disc"
    cache_disc.mkdir(parents=True, exist_ok=True)
    (cache_disc / "01.flac").write_bytes(b"RAW_CACHE_FLAC")

    stage_flac = sample_manifest.paths.candidate_stage / "flac"
    stage_flac.mkdir(parents=True, exist_ok=True)
    (stage_flac / "01.flac").write_bytes(b"STRANDED_UNVERIFIED_FLAC")

    assert RecoveryCoordinator.has_staged_flacs(sample_manifest.paths.candidate_stage) is False

    RecoveryCoordinator.cleanup_aborted_session(
        manifest=sample_manifest,
        store=store,
        whipper_stage=sample_manifest.paths.whipper_stage,
        candidate_stage=sample_manifest.paths.candidate_stage,
        candidate_stage_opus=sample_manifest.paths.candidate_stage_opus,
        ui=NullInteractionAdapter(),
        job_id=sample_manifest.job_id,
    )

    assert sample_manifest.paths.whipper_stage.exists()
    assert (cache_disc / "01.flac").exists()
    assert not sample_manifest.paths.candidate_stage.exists()

    (sample_manifest.paths.candidate_stage / ".staged-ok").mkdir(parents=True, exist_ok=True)
    (sample_manifest.paths.candidate_stage / ".staged-ok").rmdir()
    stage_flac.mkdir(parents=True, exist_ok=True)
    (stage_flac / "01.flac").write_bytes(b"VERIFIED_FLAC")
    (sample_manifest.paths.candidate_stage / ".staged-ok").write_text("01.flac\thash\n", encoding="utf-8")
    assert RecoveryCoordinator.has_staged_flacs(sample_manifest.paths.candidate_stage) is True
