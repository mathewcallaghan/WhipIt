from __future__ import annotations

from PyQt6.QtWidgets import QApplication

from whipit.ui.gui.dialogs import DebugLogHighlighter, DebugLogWindow, DiagnosticDialog
from whipit.ui.gui.styles import (
    COLOR_ACCENT_AMBER,
    COLOR_ACCENT_CYAN,
    COLOR_ACCENT_GREEN,
    COLOR_ACCENT_RED,
)


def _block_colors(doc, block_idx: int) -> list[tuple[str, str]]:
    blk = doc.findBlockByNumber(block_idx)
    txt = blk.text()
    return [
        (txt[r.start : r.start + r.length], r.format.foreground().color().name().upper())
        for r in blk.layout().formats()
    ]


def test_debug_log_window_highlighter_colors_tokens_and_preserves_plain_text() -> None:
    _ = QApplication.instance() or QApplication([])
    win = DebugLogWindow()
    assert isinstance(win._highlighter, DebugLogHighlighter)

    lines = [
        "2026-12-29 01:15:00.123 [DEBUG] [MainThread] [whipit.ui.gui.drive_panel]: [/dev/sr0] Status ok",
        "2026-12-29 01:15:01.000 [INFO] [RipWorker] [whipit.workflow]: [CTDB] Verified bit-perfect",
        "2026-12-29 01:15:02.000 [WARNING] [RipWorker] [whipit.ripping.whipper]: Retry stalled @ 4.0x",
        "2026-12-29 01:15:03.000 [ERROR] [MainThread] [whipit.recovery]: Publication failed",
    ]
    win.seed_lines(lines)
    assert win.text_edit.toPlainText() == "\n".join(lines) + "\n"

    doc = win.text_edit.document()
    dbg_spans = _block_colors(doc, 0)
    info_spans = _block_colors(doc, 1)
    warn_spans = _block_colors(doc, 2)
    err_spans = _block_colors(doc, 3)

    assert ("2026-12-29 01:15:00.123", "#888899") in dbg_spans
    assert ("/dev/sr0", COLOR_ACCENT_CYAN.upper()) in dbg_spans
    assert ("[INFO]", COLOR_ACCENT_CYAN.upper()) in info_spans
    assert ("[CTDB]", COLOR_ACCENT_CYAN.upper()) in info_spans
    assert ("Verified", COLOR_ACCENT_GREEN.upper()) in info_spans
    assert ("[WARNING]", COLOR_ACCENT_AMBER.upper()) in warn_spans
    assert ("Retry", COLOR_ACCENT_AMBER.upper()) in warn_spans
    assert ("[ERROR]", COLOR_ACCENT_RED.upper()) in err_spans
    assert ("failed", COLOR_ACCENT_RED.upper()) in err_spans


def test_diagnostic_dialog_debug_tab_uses_debug_highlighter() -> None:
    _ = QApplication.instance() or QApplication([])
    dlg = DiagnosticDialog(parent=None, selected_device=None)
    assert isinstance(dlg._debug_highlighter, DebugLogHighlighter)
    dlg.close()
