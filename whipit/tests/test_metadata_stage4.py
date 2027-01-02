from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from whipit.bootstrap import OPTIONAL_TOOLS, detect_package_manager
from whipit.config import UserPreferences
from whipit.metadata.base import ProviderLookupResult, ProviderRateLimiter
from whipit.metadata.providers import AcoustIDProvider, DiscogsProvider, extract_discogs_release_id
from whipit.models import AlbumMetadata, JobManifest, ReleaseOption, TrackInfo
from whipit.services.metadata_aggregator_service import AggregatedMetadataResult, MetadataAggregatorService
from whipit.services.stage_metadata_service import StageMetadataService
from whipit.state_store import ManifestStore
from whipit.transaction import ArchiveTransactionManager
from whipit.ui.base import NullInteractionAdapter


def test_bootstrap_registers_fpcalc_optional_tool() -> None:
    assert "fpcalc" in OPTIONAL_TOOLS
    pm = detect_package_manager()
    if pm is not None:
        pkg_map = pm["pkg_map"]
        assert isinstance(pkg_map, dict)
        assert "fpcalc" in pkg_map


def test_acoustid_provider_and_post_rip_aggregator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mbid = "11111111-2222-3333-4444-555555555555"
    f1 = tmp_path / "01.flac"
    f1.write_bytes(b"fLaC-mock")

    monkeypatch.setattr(
        "whipit.metadata.providers.acoustid_provider.shutil.which",
        lambda cmd: "/usr/bin/fpcalc" if cmd == "fpcalc" else None,
    )

    def mock_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"duration": 210, "fingerprint": "AQADtM..."}),
            stderr="",
        )

    monkeypatch.setattr("whipit.metadata.providers.acoustid_provider.subprocess.run", mock_run)

    def mock_acoustid_fetch(url: str, **kw: object) -> bytes:
        return json.dumps(
            {
                "status": "ok",
                "results": [
                    {
                        "score": 0.96,
                        "recordings": [
                            {
                                "title": "Fingerprint Track",
                                "artists": [{"name": "Fingerprint Artist"}],
                                "releasegroups": [
                                    {"title": "Fingerprint Album", "releases": [{"id": mbid}]}
                                ],
                            }
                        ],
                    }
                ],
            }
        ).encode("utf-8")

    def mock_mb_fetch(url: str, **kw: object) -> bytes:
        return json.dumps(
            {
                "id": mbid,
                "title": "Official Album",
                "artist-credit": [{"name": "Official Artist", "joinphrase": ""}],
                "media": [
                    {
                        "position": 1,
                        "tracks": [
                            {
                                "position": 1,
                                "title": "Official Track 1",
                                "length": 210000,
                                "recording": {"isrcs": ["USRC17607839"]},
                            }
                        ],
                    }
                ],
            }
        ).encode("utf-8")

    monkeypatch.setattr("whipit.metadata.providers.acoustid_provider.fetch_bounded", mock_acoustid_fetch)
    monkeypatch.setattr("whipit.metadata.providers.musicbrainz_provider.fetch_bounded", mock_mb_fetch)

    provider = AcoustIDProvider(api_key="acoustid-test-key", rate_limiter=ProviderRateLimiter(0.0))
    assert provider.is_configured() is True

    prefs = UserPreferences(enable_acoustid_fallback=True, acoustid_api_key="acoustid-test-key")
    updated = MetadataAggregatorService(prefs=prefs).resolve_post_rip_acoustid([f1], AlbumMetadata())
    assert updated is not None
    assert updated.source_provider == "acoustid"
    assert updated.artist == "Official Artist"
    assert updated.album == "Official Album"
    assert updated.musicbrainz_id == mbid
    assert updated.custom_track_titles == {1: "Official Track 1"}
    assert updated.track_isrcs == {1: "USRC17607839"}


def test_stage_metadata_writes_multiprovider_tags_cue_isrc_catalog_and_discogs_art(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content_dir = tmp_path / "whipper"
    content_dir.mkdir()
    t1 = content_dir / "01.flac"
    t1.write_bytes(b"FLAC1")
    cue = content_dir / "album.cue"
    cue.write_text(
        'PERFORMER "Unknown Artist"\nTITLE "Unknown Album"\n'
        'FILE "01.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n',
        encoding="utf-8",
    )

    written: dict[str, dict[str, str]] = {}
    tag_store = {"01.flac": {"TRACKNUMBER": "1", "TITLE": "Track 01", "ARTIST": "Artist", "ALBUM": "Album"}}

    def fn_read(p: Path, k: str) -> str | None:
        return tag_store.get(p.name, {}).get(k.upper())

    def fn_write(p: Path, d: dict[str, str]) -> bool:
        written.setdefault(p.name, {}).update(d)
        return True

    def fn_remove(p: Path, keys: object) -> bool:
        return True

    def fn_sha(p: Path) -> str:
        return "sha256-ok"

    def fn_vrc(*a: object, **kw: object) -> tuple[bool, list[str]]:
        return True, []

    def fn_ct(*a: object, **kw: object) -> bool:
        return True

    for mod_name in ("whipit.validation.flac", "whipit.workflow"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            if hasattr(mod, "read_flac_tag"):
                monkeypatch.setattr(mod, "read_flac_tag", fn_read)
            if hasattr(mod, "write_flac_tags"):
                monkeypatch.setattr(mod, "write_flac_tags", fn_write)
            if hasattr(mod, "remove_flac_tags"):
                monkeypatch.setattr(mod, "remove_flac_tags", fn_remove)
            if hasattr(mod, "flac_audio_sha256"):
                monkeypatch.setattr(mod, "flac_audio_sha256", fn_sha)
    for mod_name in ("whipit.validation.integrity", "whipit.workflow"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            if hasattr(mod, "verify_release_candidate"):
                monkeypatch.setattr(mod, "verify_release_candidate", fn_vrc)
            if hasattr(mod, "compare_trees"):
                monkeypatch.setattr(mod, "compare_trees", fn_ct)

    monkeypatch.setattr(
        "whipit.services.stage_metadata_service.read_cached_json",
        lambda ns, key: {"images": [{"type": "primary", "uri": "https://i.discogs.com/front.jpg"}]}
        if key == "987654"
        else None,
    )
    fake_jpg = b"\xff\xd8\xff\xe0" + b"DISCOGS_ART"
    monkeypatch.setattr("whipit.services.stage_metadata_service.fetch_bounded", lambda *a, **kw: fake_jpg)

    meta = AlbumMetadata(
        artist="Artist",
        album="Album",
        source_provider="discogs",
        barcode="0724352110421",
        cat_no="WBRLP4",
        label="Virgin",
        discogs_release_id="987654",
        track_isrcs={1: "GBAYE9800123"},
        custom_track_titles={1: "Angel"},
    )
    cand_stage = tmp_path / "cand"
    res = StageMetadataService().stage_candidate(
        content_dir=content_dir,
        candidate_stage=cand_stage,
        candidate_stage_opus=None,
        generate_opus=False,
        expected_tracks=1,
        flac_files=[t1],
        is_partial=False,
        metadata=meta,
        raw_tag_artist="Artist",
        raw_tag_album="Album",
        user_art=None,
        ui=NullInteractionAdapter(),
    )
    assert res.success is True
    assert res.cover_art is not None and res.cover_art.read_bytes() == fake_jpg

    tags = written["01.flac"]
    assert tags["METADATA_SOURCE"] == "discogs"
    assert tags["BARCODE"] == "0724352110421"
    assert tags["CATALOGNUMBER"] == "WBRLP4"
    assert tags["LABEL"] == "Virgin"
    assert tags["DISCOGS_RELEASE_ID"] == "987654"
    assert tags["ISRC"] == "GBAYE9800123"

    cue_text = (cand_stage / "flac" / "album.cue").read_text(encoding="utf-8")
    assert "CATALOG 0724352110421" in cue_text
    assert "ISRC GBAYE9800123" in cue_text


def test_transaction_detects_different_discogs_release_downgrade(
    sample_manifest: JobManifest,
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    final_flac = sample_manifest.paths.final_flac_dir
    assert final_flac is not None
    final_flac.mkdir(parents=True, exist_ok=True)
    (final_flac / "01.flac").write_bytes(b"OLD")

    sample_manifest.metadata.musicbrainz_id = None
    sample_manifest.metadata.discogs_release_id = "222222"

    monkeypatch.setattr(
        "whipit.transaction.read_flac_tag",
        lambda p, k: "111111" if k.upper() == "DISCOGS_RELEASE_ID" else None,
    )
    tx = ArchiveTransactionManager(sample_manifest, ManifestStore())
    is_dg, warning = tx._detect_downgrade(final_flac)
    assert is_dg is True
    assert warning is not None and "Discogs release" in warning


def test_extract_discogs_release_id_patterns() -> None:
    assert extract_discogs_release_id("https://www.discogs.com/release/987654") == "987654"
    assert extract_discogs_release_id("http://discogs.com/release/987654-Massive-Attack-Mezzanine") == "987654"
    assert extract_discogs_release_id("https://www.discogs.com/it/release/987654-Title?ev=item-vc") == "987654"
    assert extract_discogs_release_id("discogs.com/release/987654") == "987654"
    assert extract_discogs_release_id("www.discogs.com/release/987654/") == "987654"
    assert extract_discogs_release_id("discogs:987654") == "987654"
    assert extract_discogs_release_id("DISCOGS: 987654") == "987654"
    assert extract_discogs_release_id("r987654") == "987654"
    assert extract_discogs_release_id("R987654") == "987654"
    assert extract_discogs_release_id("[r987654]") == "987654"

    assert extract_discogs_release_id(None) is None
    assert extract_discogs_release_id("") is None
    assert extract_discogs_release_id("   ") is None
    assert extract_discogs_release_id("987654") is None
    assert extract_discogs_release_id("724384559922") is None
    assert extract_discogs_release_id("WBRCD4") is None
    assert extract_discogs_release_id("R-1234") is None
    assert extract_discogs_release_id("https://www.discogs.com/master/987654") is None
    assert extract_discogs_release_id("https://www.discogs.com/search/?q=release/987654") is None
    assert extract_discogs_release_id("https://evil-discogs.com/release/987654") is None
    assert extract_discogs_release_id("r1234567890123") is None


def test_aggregator_resolve_by_discogs_release_id_and_url(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_if_called(*a: object, **kw: object) -> ProviderLookupResult:
        raise AssertionError("Barcode search should not run for direct Discogs Release ID queries")

    monkeypatch.setattr("whipit.metadata.providers.musicbrainz_provider.MusicBrainzProvider.fetch_by_barcode", fail_if_called)
    monkeypatch.setattr(DiscogsProvider, "fetch_by_barcode", fail_if_called)

    seen_ids: list[str] = []

    def mock_fetch_release(
        self: DiscogsProvider,
        release_id: str,
        *,
        expected_tracks: int | None = None,
        timeout: float = 10.0,
        cancel_event: object = None,
    ) -> ProviderLookupResult:
        seen_ids.append(release_id)
        return ProviderLookupResult(
            provider_id="discogs",
            success=True,
            releases=[
                ReleaseOption(
                    mbid=f"discogs:{release_id}",
                    source_provider="discogs",
                    external_id=release_id,
                    artist="Massive Attack",
                    title="Mezzanine (Made in Germany)",
                    disc_number=1,
                    total_discs=2,
                    tracks=[
                        TrackInfo(number=1, title="Angel", duration="06:19"),
                        TrackInfo(number=2, title="Risingson", duration="04:58"),
                    ],
                )
            ],
        )

    monkeypatch.setattr(DiscogsProvider, "fetch_by_release_id", mock_fetch_release)

    prefs = UserPreferences(metadata_providers=["musicbrainz", "discogs"], discogs_token="tok-secret-dg")
    res = MetadataAggregatorService(prefs=prefs).resolve_by_barcode(
        "https://www.discogs.com/release/987654-Massive-Attack-Mezzanine",
        expected_tracks=2,
        occupied_disc_numbers={1},
    )
    assert seen_ids == ["987654"]
    assert res.source_provider == "discogs"
    assert res.checked_providers == ["discogs"]
    assert len(res.releases) == 1
    assert res.releases[0].external_id == "987654"
    assert res.releases[0].title == "Mezzanine"
    assert res.releases[0].disc_number == 2

    prefs_no_tok = UserPreferences(metadata_providers=["musicbrainz", "discogs"], discogs_token=None)
    res_unconf = MetadataAggregatorService(prefs=prefs_no_tok).resolve_by_barcode("[r987654]")
    assert res_unconf.releases == []
    assert res_unconf.checked_providers == []
    assert res_unconf.skipped_providers == {"discogs": "API token not configured"}
    assert any("token" in w.lower() for w in res_unconf.warnings)

    monkeypatch.setattr(
        DiscogsProvider,
        "fetch_by_release_id",
        lambda self, rid, **kw: ProviderLookupResult(
            provider_id="discogs",
            success=False,
            unavailable=True,
            error_message="Request failed with tok-secret-dg",
        ),
    )
    res_err = MetadataAggregatorService(prefs=prefs).resolve_by_barcode("discogs:987654")
    assert res_err.releases == []
    assert res_err.checked_providers == ["discogs"]
    assert "discogs" in res_err.failed_providers
    assert "tok-secret-dg" not in res_err.failed_providers["discogs"]
    assert "***REDACTED***" in res_err.failed_providers["discogs"]


def test_drive_panel_barcode_lookup_discogs_release_id_and_missing_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PyQt6.QtWidgets import QApplication
    from whipit.ui.gui.drive_panel import DrivePanel

    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr0")

    tip = panel.lookup_barcode_btn.toolTip().lower()
    assert "barcode" in tip and "discogs" in tip and "release id" in tip

    rel = ReleaseOption(
        mbid="discogs:987654",
        source_provider="discogs",
        external_id="987654",
        artist="Massive Attack",
        title="Mezzanine",
        year="1998",
        tracks=[
            TrackInfo(number=1, title="Angel", duration="06:19"),
            TrackInfo(number=2, title="Risingson", duration="04:58"),
        ],
    )
    agg = AggregatedMetadataResult(
        releases=[rel],
        source_provider="discogs",
        checked_providers=["discogs"],
    )
    query_url = "https://www.discogs.com/release/987654"
    panel.rip_progress_bar.setRange(0, 0)
    panel.rip_progress_bar.setFormat(f"Looking up barcode/release ID {query_url}...")
    panel._on_barcode_lookup_finished(query_url, agg)

    assert panel.rip_progress_bar.maximum() == 100
    assert panel.rip_progress_bar.format() == "Idle"
    assert panel.session.artist == "Massive Attack"
    assert panel.session.discogs_release_id == "987654"
    assert panel.session.discogs_url == "https://www.discogs.com/release/987654"
    assert panel.track_table.rowCount() == 2
    assert panel.unknown_chk.isChecked() is True
    assert panel.uncataloged_badge.isHidden() is False
    assert "Discogs (Release ID)" in panel.uncataloged_badge.text()
    assert "Release ID match" in panel.phase_detail_lbl.text()
    assert panel.external_links_lbl.isHidden() is False
    assert "https://www.discogs.com/release/987654" in panel.external_links_lbl.text()

    shown: list[str] = []
    monkeypatch.setattr(
        "whipit.ui.gui.drive_panel.show_message_dialog",
        lambda parent, icon, title, msg: shown.append(msg),
    )
    agg_unconf = AggregatedMetadataResult(
        releases=[],
        skipped_providers={"discogs": "API token not configured"},
        warnings=["Discogs API token required for Discogs Release ID lookup."],
    )
    panel._on_barcode_lookup_finished("[r987654]", agg_unconf)
    assert len(shown) == 1
    assert "Discogs API token required" in shown[0]
