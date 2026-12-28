from whipit.diagnostics import generate_diagnostic_report


def test_diagnostic_report_structure(temp_env, monkeypatch):
    """Asserts that all essential report sections and headers are produced cleanly."""
    monkeypatch.setattr("whipit.diagnostics.find_optical_drives", lambda: ["/dev/sr0"])
    monkeypatch.setattr("whipit.diagnostics.get_drive_hardware_id", lambda dev: "TEST_DRIVE_MODEL")
    monkeypatch.setattr("whipit.diagnostics.is_usb_drive", lambda dev: True)
    monkeypatch.setattr("whipit.diagnostics.get_drive_max_speed", lambda dev: 48)
    monkeypatch.setattr("whipit.diagnostics.get_stored_drive_offset", lambda dev: 6)
    monkeypatch.setattr("whipit.diagnostics.get_whipper_defeats_cache", lambda dev: False)
    monkeypatch.setattr("whipit.diagnostics._can_read_device", lambda dev: (True, "Readable"))
    monkeypatch.setattr("whipit.diagnostics._check_user_groups", lambda: (True, "Member of 'cdrom' group"))

    report = generate_diagnostic_report(selected_device="/dev/sr0", check_network=False)

    assert "[System Environment]" in report
    assert "[Optical Drive & Hardware]" in report
    assert "[AccurateRip & Calibration]" in report
    assert "[Audio Toolchain]" in report
    assert "[Storage & Output Paths]" in report
    assert "[CUETools Database (CTDB)]" in report
    assert "[Online Services]" in report
    assert "GF(2^16) Repair Engine" in report
    assert "CTDB Parity Cache" in report

    assert "/dev/sr0" in report
    assert "TEST_DRIVE_MODEL" in report
    assert "USB External" in report
    assert "48x" in report
    assert "+6" in report
    assert "cd-paranoia backend" in report


def test_diagnostic_report_handles_missing_drive(monkeypatch):
    """Ensures report generation doesn't crash on headless systems with no optical drive."""
    monkeypatch.setattr("whipit.diagnostics.find_optical_drives", list)

    report = generate_diagnostic_report(selected_device=None, check_network=False)
    assert "[FAIL]" in report
    assert "No optical drive detected" in report


def test_diagnostic_report_offline_resilience(monkeypatch):
    """Ensures network timeouts are caught cleanly without raising exceptions."""
    def failing_fetch(*args, **kwargs):
        raise OSError("Simulated connection timeout")

    monkeypatch.setattr("whipit.diagnostics.fetch_bounded", failing_fetch)
    report = generate_diagnostic_report(selected_device=None, check_network=True)
    assert "Simulated connection timeout" in report


def test_knoppix_diagnostic_html_formatter_and_dialog(monkeypatch):
    import pytest

    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ui.gui.dialogs import DiagnosticDialog, _format_knoppix_diagnostic_html

    sample = (
        "======================================================================\n"
        "WhipIt System & Hardware Diagnostic Report (v2.6.7)\n"
        "[System Environment]\n"
        "• Operating System: Linux <Test> [OK]\n"
        "[Optical Drive & Hardware]\n"
        "• Detected Drives: None [FAIL]\n"
        "• Stored Read Offset: Unconfigured [WARN]\n"
        "• Note: Info line [INFO]\n"
    )
    rendered, ok_cnt, warn_cnt, fail_cnt = _format_knoppix_diagnostic_html(sample)
    assert ok_cnt == 1
    assert warn_cnt == 1
    assert fail_cnt == 1
    assert "&gt;&gt;&gt; [System Environment]" in rendered
    assert "&lt;Test&gt;" in rendered
    assert "[  OK  ]" in rendered
    assert "[ WARN ]" in rendered
    assert "[ FAIL ]" in rendered
    assert "[ INFO ]" in rendered

    _ = QApplication.instance() or QApplication([])
    monkeypatch.setattr("whipit.ui.gui.dialogs._DiagWorker.start", lambda self: None)
    dlg = DiagnosticDialog(parent=None, selected_device="/dev/sr0")
    try:
        assert dlg.text_box.objectName() == "diagnosticConsole"
        assert dlg.hud_lbl.objectName() == "diagnosticSummaryHud"
        dlg._on_report_ready(sample)
        assert dlg.hud_lbl.text() == "Checks: 1 Passed  |  1 Warnings  |  1 Failed"
        assert ">>> [System Environment]" in dlg.text_box.toPlainText()
        dlg._copy_to_clipboard()
        cb = QApplication.clipboard()
        if cb:
            assert cb.text() == sample
        assert "copied to clipboard" in dlg.hud_lbl.text()
    finally:
        dlg.deleteLater()


def test_diagnostic_dialog_debug_log_viewer_and_inplace_clear(temp_env, monkeypatch):
    import logging

    import pytest

    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.config import UserPreferences, get_log_dir
    from whipit.ui.gui.app import _configure_logging
    from whipit.ui.gui.dialogs import DiagnosticDialog

    _ = QApplication.instance() or QApplication([])
    monkeypatch.setattr("whipit.ui.gui.dialogs._DiagWorker.start", lambda self: None)

    log_dir = get_log_dir()
    debug_log = log_dir / "debug.log"

    # 1. Missing debug.log displays informative guidance
    dlg_empty = DiagnosticDialog(parent=None, selected_device="/dev/sr0")
    try:
        assert "No debug.log found" in dlg_empty.debug_text_box.toPlainText()
    finally:
        dlg_empty.deleteLater()

    # 2. Active RotatingFileHandler writes, viewer displays, and Clear truncates in-place
    try:
        _configure_logging(prefs=UserPreferences(debug_mode=True), reset_file=True)
        test_logger = logging.getLogger("whipit.test.viewer")
        test_logger.debug("initial-diagnostic-trace")

        dlg = DiagnosticDialog(parent=None, selected_device="/dev/sr0")
        try:
            assert "initial-diagnostic-trace" in dlg.debug_text_box.toPlainText()
            dlg._copy_debug_log()
            cb = QApplication.clipboard()
            if cb:
                assert "initial-diagnostic-trace" in cb.text()

            dlg._clear_debug_log()
            assert dlg.debug_hud_lbl.text() == "Debug log cleared."
            assert debug_log.exists()
            assert debug_log.stat().st_size == 0

            # Subsequent log entries still land in debug.log (open fd not unlinked)
            test_logger.debug("post-clear-trace")
            dlg._load_debug_log()
            assert "post-clear-trace" in dlg.debug_text_box.toPlainText()
        finally:
            dlg.deleteLater()
    finally:
        _configure_logging(prefs=UserPreferences(debug_mode=False))


def test_check_api_endpoint_user_agent_and_502_outage_message(monkeypatch):
    import urllib.error

    from whipit.diagnostics import _check_api_endpoint

    seen_headers = {}

    def mock_fetch_ok(url, headers, suffixes, max_bytes, timeout=10.0):
        seen_headers.update(headers)
        return b"{}"

    monkeypatch.setattr("whipit.diagnostics.fetch_bounded", mock_fetch_ok)
    ok, msg = _check_api_endpoint("https://musicbrainz.org/ws/2/discid/abc", ("musicbrainz.org",))
    assert ok is True
    assert msg == "Connected (HTTP 200)"
    assert "https://github.com/mathewcallaghan/WhipIt" in seen_headers["User-Agent"]

    def mock_fetch_502(url, headers, suffixes, max_bytes, timeout=10.0):
        raise urllib.error.HTTPError(url, 502, "Bad Gateway", {}, None)

    monkeypatch.setattr("whipit.diagnostics.fetch_bounded", mock_fetch_502)
    ok_502, msg_502 = _check_api_endpoint("https://musicbrainz.org/ws/2/discid/abc", ("musicbrainz.org",))
    assert ok_502 is False
    assert "HTTP 502" in msg_502


def test_gui_adapter_debug_logging_from_background_thread(caplog) -> None:
    import logging
    import threading

    import pytest

    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.models import ReleaseOption, TrackInfo
    from whipit.ui.gui.adapter import GuiInteractionAdapter, _summarize_payload

    _ = QApplication.instance() or QApplication([])

    class BrokenRepr:
        def __repr__(self) -> str:
            raise RuntimeError("boom repr")

    assert "unrepresentable BrokenRepr" in _summarize_payload(BrokenRepr())
    releases = [
        ReleaseOption(
            mbid="11111111-2222-3333-4444-555555555555",
            title="Album",
            tracks=[TrackInfo(number=i, title=f"Track {i}") for i in range(1, 15)],
        )
    ]
    summary = _summarize_payload(releases)
    assert "1 ReleaseOption(s)" in summary
    assert "Track 14" not in summary

    adapter = GuiInteractionAdapter()
    adapter.signaler.prompt_requested.connect(lambda req: req.resolve(True))

    results: list[bool] = []
    with caplog.at_level(logging.DEBUG, logger="whipit.ui.gui.adapter"):
        t = threading.Thread(target=lambda: results.append(adapter.prompt_unknown_disc()))
        t.start()
        while t.is_alive():
            QApplication.processEvents()
            t.join(timeout=0.02)
        adapter.shutdown()

    assert results == [True]
    messages = [r.message for r in caplog.records]
    assert any("Prompting UI via main thread" in m and "prompt_unknown_disc" in m for m in messages)
    assert any("UI prompt resolved with response=True" in m for m in messages)
    assert any("GuiInteractionAdapter shutdown completed" in m for m in messages)


def test_whipper_runner_debug_logging_for_stall_and_cmd(tmp_path, monkeypatch, caplog) -> None:
    import logging
    import os
    import sys

    from whipit.ripping.whipper import WhipperRunner

    tmp_bin = tmp_path / "bin"
    tmp_bin.mkdir()
    (tmp_bin / "cd-paranoia").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tmp_bin / "cd-paranoia").chmod(0o755)
    fake_whipper = tmp_bin / "whipper"
    fake_whipper.write_text(
        f"#!{sys.executable}\n"
        "import time\n"
        "print('INFO:whipper.command.cd:ripping track 2 of 5: 02. Track.flac', flush=True)\n"
        "time.sleep(5)\n",
        encoding="utf-8",
    )
    fake_whipper.chmod(0o755)

    monkeypatch.setenv("PATH", f"{tmp_bin}:{os.environ.get('PATH', '')}")
    monkeypatch.setattr("whipit.ripping.whipper.release_drive_locks", lambda dev: None)

    runner = WhipperRunner(
        tmp_path / "cache",
        target_device="/dev/sr0",
        stall_warn_seconds=0.15,
        stall_timeout_seconds=0.45,
        output_callback=lambda _line: None,
    )
    stage_dir = tmp_path / "stage"

    with caplog.at_level(logging.DEBUG, logger="whipit.ripping.whipper"):
        res = runner.run_rip(stage_dir)

    assert res.stalled is True
    msgs = [r.message for r in caplog.records]
    assert any("Spawning whipper:" in m and "/dev/sr0" in m for m in msgs)
    assert any("[whipper /dev/sr0]" in m and "ripping track 2 of 5" in m for m in msgs)
    assert any("Stall warning threshold reached" in m for m in msgs)
    assert any("Stall timeout reached" in m for m in msgs)


def test_load_debug_log_tail_handles_large_files_and_invalid_utf8(tmp_path) -> None:
    import pytest

    pytest.importorskip("PyQt6")
    from whipit.ui.gui.dialogs import DiagnosticDialog

    log_path = tmp_path / "debug.log"
    head_line = b"OLD_HEADER_LINE\n"
    filler = (b"2026-12-13 12:00:00.000 [DEBUG] [Main] [test]: trace line payload\n") * 12_000
    invalid_utf8_tail = b"LAST_LINE_INVALID_\xff\xfe_END\n"
    log_path.write_bytes(head_line + filler + invalid_utf8_tail)

    text, size, truncated = DiagnosticDialog.load_debug_log_tail(log_path, max_bytes=500_000)
    assert truncated is True
    assert size > 500_000
    assert "OLD_HEADER_LINE" not in text
    assert "Showing tail (~500 KB)" in text
    assert "LAST_LINE_INVALID_\ufffd\ufffd_END" in text


def test_worker_debug_logging_records_lifecycle_and_exceptions(monkeypatch, caplog) -> None:
    import logging

    import pytest

    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ui.gui.worker import IdentifyWorker

    _ = QApplication.instance() or QApplication([])
    monkeypatch.setattr("whipit.ui.gui.worker.release_drive_locks", lambda dev: None)
    monkeypatch.setattr(
        "whipit.ui.gui.worker.inspect_disc",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("Simulated probe failure")),
    )

    worker = IdentifyWorker("/dev/sr0")
    emitted = []
    worker.inspection_completed.connect(emitted.append)

    with caplog.at_level(logging.DEBUG, logger="whipit.ui.gui.worker"):
        worker.run()

    assert len(emitted) == 1
    assert emitted[0].success is False
    msgs = [r.message for r in caplog.records]
    assert any("IdentifyWorker starting" in m for m in msgs)
    assert any("IdentifyWorker failed on /dev/sr0" in m for m in msgs)
    assert any("IdentifyWorker finished" in m for m in msgs)


def test_ctdb_diagnostics_self_test_and_endpoint(temp_env, monkeypatch) -> None:
    import importlib
    import urllib.error

    from whipit.config import get_cache_dir
    from whipit.diagnostics import _check_ctdb_endpoint, _check_ctdb_gf16_self_test
    from whipit.models import NetworkTransientError
    from whipit.repair import gf16

    ok_gf, msg_gf = _check_ctdb_gf16_self_test()
    assert ok_gf is True
    assert "2/2 simulated errors corrected" in msg_gf

    monkeypatch.setattr(gf16, "np", None)
    ok_no_np, msg_no_np = _check_ctdb_gf16_self_test()
    assert ok_no_np is False
    assert "numpy" in msg_no_np.lower()
    monkeypatch.undo()

    monkeypatch.setattr("whipit.net.ctdb._fetch_ctdb_data", lambda *a, **kw: b"<ctdb/>")
    assert _check_ctdb_endpoint() == (True, "Connected (HTTP 200)")

    def _raise_404(*a, **kw):
        err = urllib.error.HTTPError("http://db.cuetools.net/lookup2.php", 404, "Not Found", {}, None)
        raise NetworkTransientError("CTDB fetch failed: HTTP Error 404") from err

    monkeypatch.setattr("whipit.net.ctdb._fetch_ctdb_data", _raise_404)
    assert _check_ctdb_endpoint() == (True, "Reachable (HTTP 404)")

    def _raise_502(*a, **kw):
        err = urllib.error.HTTPError("http://db.cuetools.net/lookup2.php", 502, "Bad Gateway", {}, None)
        raise NetworkTransientError("CTDB fetch failed: HTTP Error 502") from err

    monkeypatch.setattr("whipit.net.ctdb._fetch_ctdb_data", _raise_502)
    ok_502, msg_502 = _check_ctdb_endpoint()
    assert ok_502 is False
    assert "HTTP 502" in msg_502

    def _raise_oversize(*a, **kw):
        raise ValueError("Response exceeds size limit")

    monkeypatch.setattr("whipit.net.ctdb._fetch_ctdb_data", _raise_oversize)
    assert _check_ctdb_endpoint() == (True, "Connected (Response received)")

    ctdb_cache = get_cache_dir() / "ctdb"
    ctdb_cache.mkdir(parents=True, exist_ok=True)
    (ctdb_cache / "sample.ctdb").write_bytes(b"DATA")

    monkeypatch.setattr("whipit.diagnostics.fetch_bounded", lambda *a, **kw: b"{}")
    monkeypatch.setattr("whipit.net.ctdb._fetch_ctdb_data", lambda *a, **kw: b"<ctdb/>")
    report = generate_diagnostic_report(selected_device=None, check_network=True)
    assert "Cached: 1 file(s)" in report
    assert "CUETools Database (CTDB): Connected (HTTP 200) [OK]" in report

    orig_import = importlib.import_module

    def _missing_defused(name: str, package: str | None = None):
        if name == "defusedxml":
            raise ImportError("No module named 'defusedxml'")
        return orig_import(name, package)

    monkeypatch.setattr("whipit.diagnostics.importlib.import_module", _missing_defused)
    report_missing = generate_diagnostic_report(selected_device=None, check_network=False)
    assert "defusedxml: Not installed (required for CTDB repair) [WARN]" in report_missing
