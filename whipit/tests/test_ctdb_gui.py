from __future__ import annotations

from pathlib import Path

from PyQt6.QtWidgets import QApplication

from whipit.config import UserPreferences, load_preferences
from whipit.models import (
    DeviceInfo,
    JobManifest,
    PathLayout,
    TrackInfo,
    WorkflowState,
)
from whipit.ripping.whipper import CTDBRepairEvent
from whipit.ui.gui.dialogs import PreferencesDialog
from whipit.ui.gui.drive_panel import DrivePanel
from whipit.ui.gui.widgets.sector_heatmap import (
    SEG_CLEAN,
    SEG_REPAIRED,
    SEG_STALL,
    SectorHealthHeatmap,
)
from whipit.ui.gui.widgets.track_table import (
    STATUS_ACCURIP,
    STATUS_CTDB_REPAIRED,
    STATUS_DONE,
    TrackTableWidget,
)


def test_preferences_dialog_ctdb_toggle(temp_env: dict[str, Path]) -> None:
    _ = QApplication.instance() or QApplication([])
    dlg = PreferencesDialog(prefs=UserPreferences(enable_ctdb_repair=True))
    assert dlg.ctdb_chk.isChecked() is True
    dlg.ctdb_chk.setChecked(False)
    dlg._on_save()
    assert dlg.saved_preferences is not None
    assert dlg.saved_preferences.enable_ctdb_repair is False
    assert load_preferences().enable_ctdb_repair is False


def test_sector_heatmap_ctdb_repaired_segments() -> None:
    _ = QApplication.instance() or QApplication([])
    hm = SectorHealthHeatmap(num_segments=20)
    hm.record_progress(track=1, total_tracks=2, percent=100.0)
    hm.record_progress(track=2, total_tracks=2, percent=50.0)
    hm.record_stall(track_number=2)
    assert SEG_STALL in hm.segments

    hm.mark_ctdb_repaired([(2, 50.0)], total_tracks=2)
    assert hm.repaired_count() == 1
    assert SEG_REPAIRED in hm.segments
    assert "CTDB repaired" in hm.toolTip()

    hm.mark_complete()
    assert hm.repaired_count() == 1
    assert hm.counts()[1] > 0
    assert SEG_CLEAN in hm.segments


def test_track_table_ctdb_repaired_status_preserved_on_finalize() -> None:
    _ = QApplication.instance() or QApplication([])
    table = TrackTableWidget()
    table.populate_tracks([TrackInfo(number=1, title="One"), TrackInfo(number=2, title="Two")])
    table.mark_track_ctdb_repaired(2, sectors_fixed=4)
    assert table.item(1, table._status_col).text() == STATUS_CTDB_REPAIRED

    table.finalize_statuses(success=True, all_accurate=True)
    assert table.item(0, table._status_col).text() == STATUS_ACCURIP
    assert table.item(1, table._status_col).text() == STATUS_CTDB_REPAIRED

    table.reset_statuses()
    table.mark_track_ctdb_repaired(1, sectors_fixed=2)
    table.finalize_statuses(success=True, all_accurate=False)
    assert table.item(0, table._status_col).text() == STATUS_CTDB_REPAIRED
    assert table.item(1, table._status_col).text() == STATUS_DONE


def test_drive_panel_renders_ctdb_repair_event_and_manifest_state(temp_env: dict[str, Path]) -> None:
    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")
    panel.session.tracks = [TrackInfo(number=1, title="One"), TrackInfo(number=2, title="Two")]
    panel._populate_track_table(panel.session.tracks)
    panel.sector_heatmap.record_progress(1, 2, 100.0)
    panel.sector_heatmap.record_stall(2)

    panel._on_whipper_event(
        CTDBRepairEvent(
            checked=True,
            verified=True,
            repaired=True,
            sectors_fixed=3,
            samples_fixed=1764,
            repaired_tracks=(2,),
            repaired_positions=((2, 40.0),),
            confidence=9,
            message="Repaired 3 sectors",
        )
    )
    assert panel.verification_lbl.isHidden() is False
    assert panel.verification_lbl.text() == "✓ CTDB: 3 Sectors Fixed (Bit-Perfect)"
    assert panel.sector_heatmap.repaired_count() == 1
    assert panel.track_table.item(1, panel.track_table._status_col).text() == STATUS_CTDB_REPAIRED

    out = temp_env["output"]
    cache = temp_env["cache"] / "whipit"
    cache.mkdir(parents=True, exist_ok=True)
    job_id = "test-gui-ctdb-state"
    manifest = JobManifest(
        job_id=job_id,
        device=DeviceInfo(path="/dev/sr0", hardware_id="TEST"),
        paths=PathLayout(
            output_root=out,
            whipper_stage=cache / f"stage_{job_id}",
            candidate_stage=out / f".whipit-stage.{job_id}",
        ),
    )
    manifest.verification.ctdb_checked = True
    manifest.verification.ctdb_verified = True
    manifest.verification.ctdb_repaired = False
    manifest.verification.ctdb_confidence = 7
    panel._on_state_changed(WorkflowState.CANDIDATE_VERIFIED, manifest)
    assert panel.verification_lbl.text() == "✓ CTDB: Verified (Bit-Perfect)"

    # Failed repair explains unrepairable status and all-or-nothing guarantee
    manifest.verification.ctdb_verified = False
    manifest.verification.ctdb_error_message = (
        "Sector damage exceeds CTDB parity correction limit (scratch too severe)."
    )
    panel._on_state_changed(WorkflowState.CANDIDATE_VERIFIED, manifest)
    assert "CTDB: Damage exceeds parity limit" in panel.verification_lbl.text()
    assert "All-or-nothing guarantee" in panel.verification_lbl.toolTip()
    assert not hasattr(panel, "ctdb_diag_link_lbl")
