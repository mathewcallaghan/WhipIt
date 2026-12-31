from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from whipit.models import WorkflowResult
from whipit.ripping.engine import RippingEngine
from whipit.ripping.raw import RawExtractionResult, RawSectorExtractor
from whipit.ripping.whipper import PreExtractionEvent, TrackProgressEvent, WhipperEvent, WhipperResult
from whipit.ui.base import ExtractionErrorAction, ExtractionErrorChoice, LogLevel, NullInteractionAdapter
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

    events: list[tuple[str, object]] = []

    class DummyRawResult:
        success = True
        cancelled = False
        stalled = False
        error_message = None

    class MockRawExtractor:
        def __init__(self, device_path: str, speed: int | None = None, **kwargs: object) -> None:
            events.append(("init_raw", (device_path, speed)))

        def run_raw_extraction(self, stage_dir: Path, **kwargs: object) -> DummyRawResult:
            events.append(("run_raw", self_dev := "/dev/sr0"))
            _ = self_dev
            (stage_dir / "01.flac").write_bytes(b"fLaC")
            return DummyRawResult()

    monkeypatch.setattr("whipit.ripping.engine.drive_has_disc", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.ripping.engine.reset_optical_drive", lambda dev: (events.append(("reset", dev)), True)[1])
    monkeypatch.setattr("whipit.ripping.engine.release_drive_locks", lambda dev: events.append(("release", dev)))
    monkeypatch.setattr("whipit.ripping.engine.disable_usb_autosuspend", lambda dev: events.append(("usb", dev)))
    monkeypatch.setattr("whipit.ripping.engine.unmount_cdda_device", lambda dev: events.append(("unmount", dev)))
    monkeypatch.setattr(
        "whipit.ripping.engine.wait_for_disc_ready",
        lambda dev, **kw: (events.append(("wait_ready", dev)), True)[1],
    )
    monkeypatch.setattr("whipit.ripping.engine.RawSectorExtractor", MockRawExtractor)

    engine = RippingEngine(cache_dir=cache_dir, stage_dir=stage_dir, device_path="/dev/sr0", speed=16)
    res = engine.run_extraction(raw_rescue=True)
    assert res.success is True
    assert res.raw_fallback is True
    assert ("init_raw", ("/dev/sr0", 4)) in events
    run_idx = next(i for i, ev in enumerate(events) if ev[0] == "run_raw")
    pre_ops = [ev[0] for ev in events[:run_idx]]
    assert pre_ops.index("reset") < pre_ops.index("wait_ready")
    assert "release" in pre_ops
    assert "usb" in pre_ops
    assert "unmount" in pre_ops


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


def test_raw_extractor_splits_cr_delimited_progress_without_newlines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_bin = tmp_path / "bin"
    tmp_bin.mkdir()
    ack_file = tmp_path / "ack_received"
    fake_cdrdao = tmp_bin / "cdrdao"
    fake_cdrdao.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys, time\n"
        "sys.stdout.buffer.write(b'Reading TOC 56 %\\r')\n"
        "sys.stdout.buffer.flush()\n"
        "deadline = time.monotonic() + 3.0\n"
        f"ack = pathlib.Path({str(ack_file)!r})\n"
        "while not ack.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "sys.stdout.buffer.write(b'Reading track 01 100 %\\rDone\\n')\n"
        "sys.stdout.buffer.flush()\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    fake_cdrdao.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_bin}:{os.environ.get('PATH', '')}")

    emitted: list[str] = []

    def on_out(line: str) -> None:
        emitted.append(line)
        if "Reading TOC 56 %" in line:
            ack_file.write_text("ok", encoding="utf-8")

    stage_dir = tmp_path / "stage_cr"
    extractor = RawSectorExtractor("/dev/sr0", output_callback=on_out, stall_timeout_seconds=5.0)
    res = extractor.run_raw_extraction(stage_dir)

    assert res.success is False
    assert ack_file.exists()
    assert any("Reading TOC 56 %" in ln for ln in emitted)
    assert any("Reading track 01 100 %" in ln for ln in emitted)
    assert any("Done" in ln for ln in emitted)


def test_raw_extractor_heartbeat_and_stall_timeout_resets_drive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_bin = tmp_path / "bin"
    tmp_bin.mkdir()
    fake_cdrdao = tmp_bin / "cdrdao"
    fake_cdrdao.write_text(
        f"#!{sys.executable}\n"
        "import time\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )
    fake_cdrdao.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_bin}:{os.environ.get('PATH', '')}")

    resets: list[str] = []
    locks: list[str] = []
    monkeypatch.setattr("whipit.ripping.raw.reset_optical_drive", lambda dev: (resets.append(dev), True)[1])
    monkeypatch.setattr("whipit.ripping.raw.release_drive_locks", lambda dev: locks.append(dev))

    emitted: list[str] = []
    extractor = RawSectorExtractor(
        "/dev/sr0",
        output_callback=emitted.append,
        stall_timeout_seconds=0.45,
        heartbeat_interval_seconds=0.12,
    )
    res = extractor.run_raw_extraction(tmp_path / "stage_stall")

    assert res.success is False
    assert res.stalled is True
    assert res.error_message is not None and "stalled" in res.error_message.lower()
    assert any("[RawSectorExtractor] Waiting for drive sector response on /dev/sr0" in ln for ln in emitted)
    assert resets == ["/dev/sr0"]
    assert locks == ["/dev/sr0"]


def test_engine_raw_fallback_resets_drive_waits_ready_and_reprompts_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, object]] = []

    monkeypatch.setattr("whipit.ripping.engine.drive_has_disc", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.ripping.engine.reset_optical_drive", lambda dev: (calls.append(("reset", dev)), True)[1])
    monkeypatch.setattr("whipit.ripping.engine.release_drive_locks", lambda dev: calls.append(("release", dev)))
    monkeypatch.setattr("whipit.ripping.engine.disable_usb_autosuspend", lambda dev: calls.append(("usb", dev)))
    monkeypatch.setattr("whipit.ripping.engine.unmount_cdda_device", lambda dev: calls.append(("unmount", dev)))
    monkeypatch.setattr(
        "whipit.ripping.engine.wait_for_disc_ready",
        lambda dev, **kw: (calls.append(("wait_ready", dev)), True)[1],
    )
    monkeypatch.setattr("whipit.ripping.engine.store_whipper_defeats_cache", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.ripping.engine.repair_whipper_conf", lambda dev: None)
    monkeypatch.setattr("time.sleep", lambda s: None)

    whipper_runs = 0

    class FailingRunner:
        def __init__(self, cache_dir: Path, target_device: str, speed: int | None = None, **kw: object) -> None:
            self.target_device = target_device
            self.speed = speed
            self.max_retries = 10

        def cleanup_wrapper(self) -> None:
            pass

        def run_rip(self, *a: object, **kw: object) -> WhipperResult:
            nonlocal whipper_runs
            whipper_runs += 1
            return WhipperResult(
                1, "", "", tmp_path / "1.log", False, False, False, False, False,
                stalled=False, error_reason="Read error",
            )

    class StallingRawExtractor:
        def __init__(self, device_path: str, speed: int | None = None, **kw: object) -> None:
            calls.append(("raw_init", (device_path, speed)))

        def run_raw_extraction(self, stage_dir: Path, **kw: object) -> RawExtractionResult:
            calls.append(("raw_run", stage_dir))
            return RawExtractionResult(
                success=False,
                stalled=True,
                error_message="cdrdao raw extraction stalled waiting for optical drive.",
            )

    monkeypatch.setattr("whipit.ripping.engine.WhipperRunner", FailingRunner)
    monkeypatch.setattr("whipit.ripping.engine.RawSectorExtractor", StallingRawExtractor)

    prompts: list[tuple[str | None, bool]] = []
    errors: list[str] = []

    class FallbackThenAbortAdapter(NullInteractionAdapter):
        def on_log(self, level: LogLevel, message: str) -> None:
            if level == LogLevel.ERROR:
                errors.append(message)

        def prompt_extraction_error(
            self,
            device: str,
            available_drives: list[tuple[str, str]],
            error_reason: str | None = None,
            has_partial_tracks: bool = True,
            is_hardware_stall: bool = False,
            stalled_track: int | None = None,
        ) -> ExtractionErrorChoice:
            prompts.append((error_reason, is_hardware_stall))
            if len(prompts) == 1:
                return ExtractionErrorChoice(ExtractionErrorAction.RAW_SECTOR_FALLBACK)
            return ExtractionErrorChoice(ExtractionErrorAction.ABORT)

    engine = RippingEngine(
        cache_dir=tmp_path,
        stage_dir=tmp_path,
        device_path="/dev/sr0",
        speed=16,
        ui=FallbackThenAbortAdapter(),
    )
    res = engine.run_extraction()

    assert res.success is False
    assert whipper_runs == 1
    assert len(prompts) == 2
    assert prompts[1] == ("cdrdao raw extraction stalled waiting for optical drive.", True)
    assert any("Emergency raw sector recovery failed or stalled on /dev/sr0" in e for e in errors)
    raw_run_idx = next(i for i, c in enumerate(calls) if c[0] == "raw_run")
    pre_ops = [c[0] for c in calls[:raw_run_idx]]
    assert pre_ops.index("reset") < pre_ops.index("wait_ready")
    assert ("raw_init", ("/dev/sr0", 4)) in calls
    assert any(c[0] == "reset" for c in calls[raw_run_idx + 1 :])


def test_engine_raw_rescue_not_ready_after_reset_prompts_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_invoked: list[bool] = []

    class NeverCalledRawExtractor:
        def __init__(self, *a: object, **kw: object) -> None:
            raw_invoked.append(True)

        def run_raw_extraction(self, *a: object, **kw: object) -> RawExtractionResult:
            raw_invoked.append(True)
            return RawExtractionResult(success=True)

    monkeypatch.setattr("whipit.ripping.engine.drive_has_disc", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.ripping.engine.reset_optical_drive", lambda dev: True)
    monkeypatch.setattr("whipit.ripping.engine.release_drive_locks", lambda dev: None)
    monkeypatch.setattr("whipit.ripping.engine.disable_usb_autosuspend", lambda dev: None)
    monkeypatch.setattr("whipit.ripping.engine.unmount_cdda_device", lambda dev: None)
    monkeypatch.setattr("whipit.ripping.engine.wait_for_disc_ready", lambda dev, **kw: False)
    monkeypatch.setattr("whipit.ripping.engine.store_whipper_defeats_cache", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.ripping.engine.RawSectorExtractor", NeverCalledRawExtractor)

    prompts: list[tuple[str | None, bool]] = []
    errors: list[str] = []

    class AbortAdapter(NullInteractionAdapter):
        def on_log(self, level: LogLevel, message: str) -> None:
            if level == LogLevel.ERROR:
                errors.append(message)

        def prompt_extraction_error(
            self,
            device: str,
            available_drives: list[tuple[str, str]],
            error_reason: str | None = None,
            has_partial_tracks: bool = True,
            is_hardware_stall: bool = False,
            stalled_track: int | None = None,
        ) -> ExtractionErrorChoice:
            prompts.append((error_reason, is_hardware_stall))
            return ExtractionErrorChoice(ExtractionErrorAction.ABORT)

    engine = RippingEngine(
        cache_dir=tmp_path,
        stage_dir=tmp_path,
        device_path="/dev/sr0",
        ui=AbortAdapter(),
    )
    res = engine.run_extraction(raw_rescue=True)

    assert res.success is False
    assert raw_invoked == []
    assert len(prompts) == 1
    assert prompts[0][1] is True
    assert any("did not become ready" in e for e in errors)


def test_raw_extractor_emits_progress_events_debug_logs_and_drive_panel_console(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    tmp_bin = tmp_path / "bin"
    tmp_bin.mkdir()
    fake_cdrdao = tmp_bin / "cdrdao"
    fake_cdrdao.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys, time\n"
        "lines = [\n"
        "    b'Reading toc and track data...\\n',\n"
        "    b' 1      AUDIO   0      00:00:00(     0)     00:02:00(   150)\\n',\n"
        "    b'Copying audio tracks 1-1: start 00:00:00, length 00:02:00 to \"raw_recovery.bin\"...\\n',\n"
        "    b'Track 1...\\n',\n"
        "    b'00:01:00\\r',\n"
        "]\n"
        "for item in lines:\n"
        "    sys.stdout.buffer.write(item)\n"
        "    sys.stdout.buffer.flush()\n"
        "    time.sleep(0.05)\n"
        "pathlib.Path('raw_recovery.bin').write_bytes(b'\\x00' * (150 * 2352))\n"
        "pathlib.Path('raw_recovery.toc').write_text(\n"
        "    'CD_DA\\nTRACK AUDIO\\nFILE \"raw_recovery.bin\" 0 00:02:00\\n',\n"
        "    encoding='utf-8',\n"
        ")\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    fake_cdrdao.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.setattr("whipit.ripping.raw.RawSectorExtractor._encode_slice_to_flac", lambda *a, **kw: (a[4].write_bytes(b"fLaC"), True)[1])
    monkeypatch.setattr("whipit.ripping.raw.write_flac_tags", lambda *a, **kw: True)

    events: list[WhipperEvent] = []
    outputs: list[str] = []
    with caplog.at_level(logging.DEBUG, logger="whipit.ripping.raw"):
        extractor = RawSectorExtractor(
            "/dev/sr0",
            speed=4,
            output_callback=outputs.append,
            event_callback=events.append,
            stall_timeout_seconds=5.0,
        )
        res = extractor.run_raw_extraction(tmp_path / "stage_ev")

    assert res.success is True
    assert any(isinstance(e, PreExtractionEvent) and "Reading TOC" in e.phase for e in events)
    assert any(isinstance(e, TrackProgressEvent) and e.phase == "Raw Rescue" and e.current_track == 1 for e in events)
    assert any(isinstance(e, PreExtractionEvent) and "Encoding track 1" in e.phase for e in events)
    assert any("[RawSectorExtractor] Spawning cdrdao" in r.message for r in caplog.records)
    assert any(
        "'--paranoia-mode', '0'" in r.message and "'--rspeed', '4'" in r.message
        for r in caplog.records
    )
    assert any("[cdrdao /dev/sr0] Track 1..." in r.message for r in caplog.records)
    assert any("[RawSectorExtractor] Finished device=/dev/sr0 rc=0" in r.message for r in caplog.records)

    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")
    panel_logs: list[str] = []
    panel.log_emitted.connect(panel_logs.append)
    panel._on_whipper_output("[RawSectorExtractor] Waiting for drive sector response on /dev/sr0 (10s elapsed, wchan=blk_execute_rq)...\n")
    panel._on_whipper_output("Track 1...\n")
    assert any("Waiting for drive sector response" in msg for msg in panel_logs)
    assert any("Track 1..." in msg for msg in panel_logs)
    assert "Waiting for drive sector response" in panel.phase_detail_lbl.text()
