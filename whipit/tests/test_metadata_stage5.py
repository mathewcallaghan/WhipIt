from __future__ import annotations

from pathlib import Path

from PyQt6.QtWidgets import QApplication, QLineEdit

from whipit.config import UserPreferences, load_preferences
from whipit.models import ReleaseOption, TrackInfo
from whipit.ripping.identify import DiscInspectionResult
from whipit.ui.gui.dialogs import PreferencesDialog
from whipit.ui.gui.drive_panel import DrivePanel
from whipit.ui.gui.session import ActiveSession


def test_active_session_preserves_multiprovider_provenance() -> None:
    session = ActiveSession()
    insp = DiscInspectionResult(
        success=True,
        artist="Portishead",
        title="Dummy",
        tracks_count=2,
        mb_lookup_url="https://musicbrainz.org/cdtoc/attach?id=abc",
        source_provider="cdtext",
        external_id="subcode",
        barcode="0724352110421",
        label="Go! Beat",
        track_isrcs={1: "GBAYE9400001"},
        tracks=[TrackInfo(number=1, title="Mysterons", isrc="GBAYE9400001")],
    )
    session.set_from_inspection(insp)
    assert session.mbid is None
    assert session.source_provider == "cdtext"
    assert session.track_isrcs == {1: "GBAYE9400001"}

    meta = session.to_album_metadata()
    assert meta.musicbrainz_id is None
    assert meta.source_provider == "cdtext"
    assert meta.barcode == "0724352110421"
    assert meta.label == "Go! Beat"
    assert meta.track_isrcs == {1: "GBAYE9400001"}


def test_preferences_dialog_saves_provider_order_and_masked_tokens(temp_env: dict[str, Path]) -> None:
    _ = QApplication.instance() or QApplication([])
    dlg = PreferencesDialog()
    assert dlg.discogs_token_edit.echoMode() == QLineEdit.EchoMode.Password
    assert dlg.acoustid_key_edit.echoMode() == QLineEdit.EchoMode.Password

    idx = dlg.provider_order_combo.findData(["discogs", "musicbrainz", "cdtext"])
    assert idx >= 0
    dlg.provider_order_combo.setCurrentIndex(idx)
    dlg.discogs_enrich_chk.setChecked(False)
    dlg.acoustid_chk.setChecked(False)
    dlg.discogs_token_edit.setText("tok-test-discogs")
    dlg.acoustid_key_edit.setText("key-test-acoustid")
    dlg._on_save()

    loaded = load_preferences()
    assert loaded.metadata_providers == ["discogs", "musicbrainz", "cdtext"]
    assert loaded.enable_discogs_enrichment is False
    assert loaded.enable_acoustid_fallback is False
    assert loaded.discogs_token == "tok-test-discogs"
    assert loaded.acoustid_api_key == "key-test-acoustid"

    dlg2 = PreferencesDialog(prefs=UserPreferences(metadata_providers=["cdtext", "musicbrainz"]))
    assert dlg2.provider_order_combo.currentData() == ["cdtext", "musicbrainz"]


def test_drive_panel_renders_fallback_provider_badge_and_submission_note() -> None:
    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")
    rel1 = ReleaseOption(
        mbid="discogs:987654",
        source_provider="discogs",
        external_id="987654",
        artist="Massive Attack",
        title="Mezzanine",
        country="UK",
        cat_no="WBRLP4",
        label="Virgin",
        barcode="724384559922",
        tracks=[TrackInfo(number=1, title="Angel", duration="06:19")],
    )
    rel2 = ReleaseOption(
        mbid="cdtext:subcode",
        source_provider="cdtext",
        external_id="subcode",
        artist="Massive Attack",
        title="Mezzanine",
        tracks=[TrackInfo(number=1, title="Angel")],
    )
    insp = DiscInspectionResult(
        success=True,
        artist="Massive Attack",
        title="Mezzanine",
        tracks_count=1,
        duration="06:19",
        mb_lookup_url="https://musicbrainz.org/cdtoc/attach?id=xyz",
        discogs_url="https://www.discogs.com/release/987654",
        source_provider="discogs",
        external_id="987654",
        label="Virgin",
        barcode="724384559922",
        cat_no="WBRLP4",
        discogs_release_id="987654",
        matching_releases=[rel1, rel2],
        tracks=rel1.tracks,
    )
    panel._on_identify_finished(insp, silent=True)

    assert panel.unknown_chk.isChecked() is True
    assert not panel.uncataloged_badge.isHidden()
    assert "Discogs Metadata" in panel.uncataloged_badge.text()
    assert not panel.release_combo_row.isHidden()
    assert "Discogs" in panel.release_combo.itemText(0)
    assert "CD-TEXT" in panel.release_combo.itemText(1)
    assert "Add this Disc to MusicBrainz" in panel.external_links_lbl.text()

    panel.copy_musicbrainz_note()
    cb = QApplication.clipboard()
    assert cb is not None
    note = cb.text()
    assert "DISCOGS" in note
    assert "01. Angel (06:19)" in note
    assert "724384559922" in note
