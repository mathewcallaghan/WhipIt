"""GUI tests for pre-emphasis session state, badges, dialog, and cross-thread prompt dispatch."""

from __future__ import annotations

import threading

import pytest

from whipit.models import TrackInfo
from whipit.ripping.identify import DiscInspectionResult


def test_active_session_pre_emphasis_lifecycle() -> None:
    from whipit.ui.gui.session import ActiveSession

    session = ActiveSession()
    uncat = DiscInspectionResult(
        success=False,
        tracks_count=5,
        has_pre_emphasis=True,
        pre_emphasis_tracks=[4, 2],
        pre_emphasis_source="Disc TOC / Subcode",
    )
    session.set_from_inspection(uncat)
    assert session.has_pre_emphasis is True
    assert session.pre_emphasis_tracks == [2, 4]
    assert session.pre_emphasis_source == "Disc TOC / Subcode"
    assert session.pre_emphasis_ignored is False

    meta = session.to_album_metadata()
    assert meta.pre_emphasis_tracks == [2, 4]
    assert meta.pre_emphasis_ignored is False

    session.pre_emphasis_ignored = True
    meta_ignored = session.to_album_metadata()
    assert meta_ignored.pre_emphasis_tracks == []
    assert meta_ignored.pre_emphasis_ignored is True

    session.reset()
    assert session.has_pre_emphasis is False
    assert session.pre_emphasis_tracks == []
    assert session.pre_emphasis_source is None
    assert session.pre_emphasis_ignored is False


def test_drive_panel_pre_emphasis_badge_prompt_and_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ui.gui.drive_panel import DrivePanel

    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")
    assert panel.pre_emphasis_badge.isHidden() is True

    prompts: list[tuple[list[int], str | None]] = []
    monkeypatch.setattr(
        "whipit.ui.gui.drive_panel.prompt_pre_emphasis_dialog",
        lambda parent, tracks, source=None: (prompts.append((tracks, source)), True)[1],
    )
    monkeypatch.setattr("whipit.ui.gui.drive_panel.show_message_dialog", lambda *a, **kw: None)

    res = DiscInspectionResult(
        success=False,
        tracks_count=3,
        mb_lookup_url="https://musicbrainz.org/cdtoc/attach?toc=1+3+100000",
        has_pre_emphasis=True,
        pre_emphasis_tracks=[1, 2],
        pre_emphasis_source="Disc TOC / Subcode",
    )

    # silent=True shows badge without popping modal
    panel._on_identify_finished(res, silent=True)
    assert panel.pre_emphasis_badge.isHidden() is False
    assert prompts == []

    # start_rip prompts once and forwards non-None initial_metadata even on unedited session
    panel.session.artist = "Unknown Artist"
    panel.session.title = "Unknown Album"
    panel.session.tracks = []
    spawned: list[dict[str, object]] = []

    class DummyRipWorker:
        def __init__(self, **kwargs: object) -> None:
            spawned.append(kwargs)
            self.workflow_finished = type("Sig", (), {"connect": lambda *a: None})()
            self.finished = type("Sig", (), {"connect": lambda *a: None})()

        def start(self) -> None:
            pass

        def isRunning(self) -> bool:
            return False

    monkeypatch.setattr("whipit.ui.gui.main_window.RipWorker", DummyRipWorker)
    monkeypatch.setattr("whipit.ui.gui.main_window._track_detached_worker", lambda w: w)

    panel.start_rip()
    assert prompts == [([1, 2], "Disc TOC / Subcode")]
    assert len(spawned) == 1
    assert spawned[0]["initial_metadata"] is not None
    assert spawned[0]["initial_metadata"].pre_emphasis_tracks == [1, 2]  # type: ignore[union-attr]

    # Multi-drive handoff preserves badge on target panel
    panel2 = DrivePanel(device="/dev/sr1")
    panel2.adopt_rip_on_switch(DummyRipWorker(), panel.adapter, panel.session, res, 0.0)
    assert panel2.pre_emphasis_badge.isHidden() is False

    # Eject clears badge
    panel2.is_extracting_audio = False
    panel2.worker = None
    panel2.eject_drive()
    assert panel2.pre_emphasis_badge.isHidden() is True


def test_prompt_pre_emphasis_dialog_terminology_and_buttons(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication, QDialog, QLabel, QPushButton

    from whipit.ui.gui.dialogs import prompt_pre_emphasis_dialog

    _ = QApplication.instance() or QApplication([])

    forbidden = (
        "--keep-going",
        "(-U)",
        "--cdr",
        "--fast-toc",
        "--paranoia-mode",
        "cd-paranoia",
        "cdrdao",
        "whipper",
    )

    captured_texts: list[str] = []

    def spy_continue(self: QDialog) -> int:
        captured_texts.append(self.windowTitle())
        for lbl in self.findChildren(QLabel):
            captured_texts.extend([lbl.text(), lbl.toolTip()])
        btn = next(b for b in self.findChildren(QPushButton) if "Continue & Tag Files" in b.text())
        btn.click()
        return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(QDialog, "exec", spy_continue)
    assert prompt_pre_emphasis_dialog(None, [1, 2, 3], source="Disc TOC / Subcode") is True
    joined = " ".join(captured_texts).lower()
    for tok in forbidden:
        assert tok.lower() not in joined
    assert "pre_emphasis=1" in joined
    assert "foobar2000" in joined

    def spy_ignore(self: QDialog) -> int:
        btn = next(b for b in self.findChildren(QPushButton) if "Ignore Flag" in b.text())
        btn.click()
        return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(QDialog, "exec", spy_ignore)
    assert prompt_pre_emphasis_dialog(None, [2], source="CUE") is False

    monkeypatch.setattr(QDialog, "exec", lambda self: int(QDialog.DialogCode.Rejected))
    assert prompt_pre_emphasis_dialog(None, [2]) is True


def test_gui_adapter_and_dispatch_modal_prompt_pre_emphasis(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ui.gui.adapter import GuiInteractionAdapter
    from whipit.ui.gui.drive_panel import DrivePanel

    _ = QApplication.instance() or QApplication([])

    adapter = GuiInteractionAdapter()
    adapter.signaler.prompt_requested.connect(lambda req: req.resolve(False))
    res: list[bool] = []
    t = threading.Thread(target=lambda: res.append(adapter.prompt_pre_emphasis([1, 4], source="CUE")))
    t.start()
    while t.is_alive():
        QApplication.processEvents()
        t.join(timeout=0.02)
    assert res == [False]

    # Shutdown defaults to True (never silently drop archival flag)
    adapter2 = GuiInteractionAdapter()
    unblocked: list[bool] = []
    t2 = threading.Thread(target=lambda: unblocked.append(adapter2.prompt_pre_emphasis([1])))
    t2.start()
    while not adapter2._active_requests:
        threading.Event().wait(0.01)
    adapter2.shutdown()
    t2.join(timeout=2.0)
    assert unblocked == [True]

    panel = DrivePanel(device="/dev/sr0")
    monkeypatch.setattr("whipit.ui.gui.drive_panel.prompt_pre_emphasis_dialog", lambda *a, **kw: True)
    assert panel._dispatch_modal_prompt("prompt_pre_emphasis", ([1, 3], "Rip Log")) is True
    assert panel.session.has_pre_emphasis is True
    assert panel.session.pre_emphasis_tracks == [1, 3]
    assert panel.pre_emphasis_badge.isHidden() is False

    monkeypatch.setattr("whipit.ui.gui.drive_panel.prompt_pre_emphasis_dialog", lambda *a, **kw: False)
    assert panel._dispatch_modal_prompt("prompt_pre_emphasis", ([1, 3], "Rip Log")) is False
    assert panel.session.pre_emphasis_ignored is True
    assert panel.pre_emphasis_badge.isHidden() is True
    _ = TrackInfo(number=1, title="Keep Import Used")
