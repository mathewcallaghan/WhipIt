from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from whipit.models import WorkflowResult
from whipit.ripping.engine import RippingEngine
from whipit.ui.gui.drive_panel import DrivePanel
from whipit.workflow import RipWorkflowCoordinator


def test_drive_panel_raw_rescue_checkbox_and_reset(temp_env: dict[str, Path]) -> None:
    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")
    assert hasattr(panel, "raw_rescue_chk")
    assert panel.raw_rescue_chk.text() == "Raw Rescue"
    assert panel.raw_rescue_chk.isChecked() is False

    panel.raw_rescue_chk.setChecked(True)
    panel._reset_disc_state()
    assert panel.raw_rescue_chk.isChecked() is False


def test_start_rip_passes_raw_rescue_to_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")
    panel.session.is_disc_loaded = True

    captured_worker_args: dict[str, object] = {}

    class DummyWorker:
        def __init__(self, **kwargs: object) -> None:
            captured_worker_args.update(kwargs)
            from PyQt6.QtCore import QObject, pyqtSignal

            class Sig(QObject):
                workflow_finished = pyqtSignal(bool, str)
                finished = pyqtSignal()

            self._sig = Sig()
            self.workflow_finished = self._sig.workflow_finished
            self.finished = self._sig.finished

        def start(self) -> None:
            pass

        def isRunning(self) -> bool:
            return False

    monkeypatch.setattr("whipit.ui.gui.drive_panel._get_override", lambda name, default: DummyWorker if name == "RipWorker" else default)
    monkeypatch.setattr("whipit.ui.gui.drive_panel.get_missing_dependencies", lambda: [])

    panel.raw_rescue_chk.setChecked(True)
    panel.start_rip()
    assert captured_worker_args.get("raw_rescue") is True

    panel.raw_rescue_chk.setChecked(False)
    panel.start_rip()
    assert captured_worker_args.get("raw_rescue") is False


def test_ripping_engine_raw_rescue_invokes_raw_extractor_directly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stage_dir = tmp_path / "stage"
    cache_dir = tmp_path / "cache"
    stage_dir.mkdir()
    cache_dir.mkdir()

    raw_calls: list[str] = []

    class DummyRawResult:
        success = True
        cancelled = False
        stalled = False
        error_message = None

    class MockRawExtractor:
        def __init__(self, device_path: str, **kwargs: object) -> None:
            raw_calls.append(device_path)

        def run_raw_extraction(self, stage_dir: Path, **kwargs: object) -> DummyRawResult:
            (stage_dir / "01.flac").write_bytes(b"fLaC")
            return DummyRawResult()

    monkeypatch.setattr("whipit.ripping.engine.drive_has_disc", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.ripping.engine.unmount_cdda_device", lambda *a: None)
    monkeypatch.setattr("whipit.ripping.engine.RawSectorExtractor", MockRawExtractor)

    engine = RippingEngine(cache_dir=cache_dir, stage_dir=stage_dir, device_path="/dev/sr0")
    res = engine.run_extraction(raw_rescue=True)
    assert res.success is True
    assert res.raw_fallback is True
    assert raw_calls == ["/dev/sr0"]


def test_coordinator_forwards_raw_rescue(temp_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    coord = RipWorkflowCoordinator(device="/dev/sr0", generate_opus=False)

    seen_raw_rescue: list[bool] = []

    class MockEngine:
        def __init__(self, *a: object, **kw: object) -> None:
            pass

        def run_extraction(self, **kwargs: object) -> object:
            seen_raw_rescue.append(bool(kwargs.get("raw_rescue")))
            from whipit.ripping.engine import ExtractionResult
            (coord.whipper_stage / "01.flac").write_bytes(b"fLaC")
            return ExtractionResult(
                success=True,
                partial=False,
                device_path="/dev/sr0",
                effective_offset=0,
                speed=4,
                raw_fallback=True,
            )

    monkeypatch.setattr("whipit.workflow.unmount_cdda_device", lambda *a: None)
    monkeypatch.setattr("whipit.workflow.disable_usb_autosuspend", lambda *a: None)
    monkeypatch.setattr("whipit.workflow.RippingEngine", MockEngine)
    monkeypatch.setattr("whipit.workflow.read_flac_tag", lambda f, t: "1" if t == "TRACKNUMBER" else None)
    monkeypatch.setattr("whipit.workflow.get_flac_duration_seconds", lambda f: 10.0)
    monkeypatch.setattr("whipit.workflow.validate_track_sequence", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.verify_release_candidate", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.compare_trees", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.flac_audio_sha256", lambda f: "sha1")
    monkeypatch.setattr("whipit.workflow.apply_replaygain", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.verify_flac_integrity", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.notify_rip_success", lambda **kw: None)

    res = coord.run_workflow(raw_rescue=True)
    assert res == WorkflowResult.SUCCESS
    assert seen_raw_rescue == [True]
