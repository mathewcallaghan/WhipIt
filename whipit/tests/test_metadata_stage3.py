from __future__ import annotations

import io
import json
import logging
from pathlib import Path

import pytest

from whipit.config import UserPreferences
from whipit.metadata.base import ProviderLookupResult
from whipit.metadata.discid import CdrdaoSubcodeMetadata
from whipit.models import AlbumMetadata, DiscTOCInfo, ReleaseOption, TrackInfo
from whipit.ripping.identify import inspect_disc
from whipit.ripping.pre_emphasis import PreEmphasisResult
from whipit.services.extraction_service import ExtractionService
from whipit.services.metadata_aggregator_service import MetadataAggregatorService
from whipit.ui.base import NullInteractionAdapter


def test_aggregator_falls_back_to_cdtext_and_merges_subcode(temp_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    toc = DiscTOCInfo(first_track=1, last_audio_track=2, track_offsets=[150, 15150], leadout_offset=30150)
    sub = CdrdaoSubcodeMetadata(
        catalog="5099900000012",
        artist="Subcode Artist",
        title="Subcode Album",
        track_titles={1: "Sub T1", 2: "Sub T2"},
        track_isrcs={1: "GBAYE0100001", 2: "GBAYE0100002"},
    )

    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.MusicBrainzProvider.fetch_by_toc",
        lambda self, *a, **kw: ProviderLookupResult(provider_id="musicbrainz", success=False, unavailable=True),
    )

    prefs = UserPreferences(metadata_providers=["musicbrainz", "cdtext"])
    res_cdtext = MetadataAggregatorService(prefs=prefs).resolve_by_toc(toc, subcode=sub)
    assert res_cdtext.source_provider == "cdtext"
    assert res_cdtext.mb_unavailable is True
    assert len(res_cdtext.releases) == 1
    rel = res_cdtext.releases[0]
    assert rel.artist == "Subcode Artist"
    assert rel.barcode == "5099900000012"
    assert rel.tracks[0].title == "Sub T1"
    assert rel.tracks[0].isrc == "GBAYE0100001"
    assert rel.tracks[1].isrc == "GBAYE0100002"


def test_aggregator_discogs_enrichment_hydrates_mb_release(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mbid = "11111111-2222-3333-4444-555555555555"

    def mock_mb_fetch(url: str, **kw: object) -> bytes:
        return json.dumps(
            {
                "id": mbid,
                "title": "Mezzanine",
                "barcode": "724384559922",
                "artist-credit": [{"name": "Massive Attack", "joinphrase": ""}],
                "relations": [
                    {"url": {"resource": "https://www.discogs.com/release/987654"}}
                ],
                "media": [
                    {
                        "position": 1,
                        "tracks": [{"position": 1, "title": "Angel", "length": 379000, "recording": {}}],
                    }
                ],
            }
        ).encode("utf-8")

    def mock_dg_fetch(url: str, **kw: object) -> bytes:
        return json.dumps(
            {
                "id": 987654,
                "title": "Mezzanine",
                "artists": [{"name": "Massive Attack", "join": ""}],
                "labels": [{"name": "Virgin (2)", "catno": "WBRLP4"}],
                "identifiers": [{"type": "Matrix / Runout", "value": "EMI UDEN 8455992"}],
                "images": [{"type": "primary", "uri": "https://i.discogs.com/art.jpg"}],
                "tracklist": [{"type_": "track", "position": "1", "title": "Angel", "duration": "6:19"}],
            }
        ).encode("utf-8")

    monkeypatch.setattr("whipit.audio.metadata.fetch_bounded", mock_mb_fetch)
    monkeypatch.setattr("whipit.metadata.providers.discogs_provider.fetch_bounded", mock_dg_fetch)

    prefs = UserPreferences(enable_discogs_enrichment=True, discogs_token="tok-xyz")
    details = MetadataAggregatorService(prefs=prefs).enrich_release_details(mbid)
    assert details.discogs_release_id == "987654"
    assert details.label == "Virgin"
    assert details.cat_no == "WBRLP4"
    assert details.matrix_info == "EMI UDEN 8455992"
    assert details.artwork_url == "https://i.discogs.com/art.jpg"


def test_inspect_disc_uses_fallback_when_whipper_uncataloged(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_out = (
        "Disc duration: 00:08:00.000, 2 audio tracks\n"
        "MusicBrainz lookup URL: https://musicbrainz.org/cdtoc/attach?id=abc&tracks=2&toc=1+2+30150+150+15150\n"
        "Release not found in MusicBrainz\n"
    )

    class MockProc:
        def __init__(self, *a: object, **kw: object) -> None:
            import io
            self.stdout = io.StringIO(sample_out)
            self.returncode = 1
            self.pid = 4242

        def poll(self) -> int:
            return 1

        def wait(self, timeout: float | None = None) -> int:
            return 1

    monkeypatch.setattr("whipit.ripping.identify.drive_has_disc", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.ripping.identify.unmount_cdda_device", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.ripping.identify.subprocess.Popen", MockProc)

    sub = CdrdaoSubcodeMetadata(
        catalog="0724352110421",
        artist="CD-TEXT Artist",
        title="CD-TEXT Album",
        track_titles={1: "Track Alpha", 2: "Track Beta"},
        track_isrcs={1: "USRC17607839"},
    )
    toc = DiscTOCInfo(first_track=1, last_audio_track=2, track_offsets=[150, 15150], leadout_offset=30150)
    monkeypatch.setattr(
        "whipit.ripping.identify.detect_pre_emphasis",
        lambda *a, **kw: PreEmphasisResult(scan_performed=True, toc=toc, subcode=sub),
    )

    res = inspect_disc("/dev/sr0")
    assert res.success is True
    assert res.source_provider == "cdtext"
    assert res.artist == "CD-TEXT Artist"
    assert res.title == "CD-TEXT Album"
    assert res.barcode == "0724352110421"
    assert res.track_isrcs == {1: "USRC17607839"}
    assert [t.title for t in res.tracks] == ["Track Alpha", "Track Beta"]

    # Verify ExtractionService keeps musicbrainz_id=None for non-MB fallback releases
    class InteractiveFallbackAdapter(NullInteractionAdapter):
        def is_interactive(self) -> bool:
            return True

    monkeypatch.setattr("whipit.ripping.identify.inspect_disc", lambda *a, **kw: res)
    ok, whipper_rid, meta = ExtractionService().resolve_release_identification(
        device_path="/dev/sr0",
        release_id=None,
        current_metadata=AlbumMetadata(),
        unknown_disc=False,
        ui=InteractiveFallbackAdapter(),
        cancel_event=__import__("threading").Event(),
    )
    assert ok is True
    assert whipper_rid is None
    assert meta.musicbrainz_id is None
    assert meta.source_provider == "cdtext"
    assert meta.barcode == "0724352110421"
    assert meta.track_isrcs == {1: "USRC17607839"}
    assert meta.custom_track_titles == {1: "Track Alpha", 2: "Track Beta"}


def test_metadata_aggregator_logging_and_skips(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    toc = DiscTOCInfo(first_track=1, last_audio_track=2, track_offsets=[150, 15150], leadout_offset=30150)

    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.MusicBrainzProvider.fetch_by_toc",
        lambda self, *a, **kw: ProviderLookupResult(provider_id="musicbrainz", success=False),
    )

    prefs_no_token = UserPreferences(
        metadata_providers=["musicbrainz", "discogs", "cdtext", "acoustid"],
        discogs_token=None,
    )
    with caplog.at_level(logging.DEBUG, logger="whipit.services.metadata_aggregator_service"):
        res = MetadataAggregatorService(prefs=prefs_no_token).resolve_by_toc(toc, subcode=None)

    assert res.releases == []
    assert res.checked_providers == ["musicbrainz"]
    assert res.skipped_providers["discogs"] == "API token not configured"
    assert res.skipped_providers["cdtext"] == "Subcode scan did not produce data"
    assert res.skipped_providers["acoustid"] == "Requires post-rip audio fingerprinting"
    log_text = caplog.text
    assert "Beginning metadata lookup order=" in log_text
    assert "Skipping Discogs: API token not configured" in log_text
    assert "Skipping CD-TEXT:" in log_text

    # Configured token without barcode/catalog skips cleanly and redacts token on failure
    caplog.clear()
    secret_tok = "secret-dg-token-999"
    prefs_with_token = UserPreferences(
        metadata_providers=["discogs"],
        discogs_token=secret_tok,
    )
    with caplog.at_level(logging.DEBUG, logger="whipit.services.metadata_aggregator_service"):
        res_no_bc = MetadataAggregatorService(prefs=prefs_with_token).resolve_by_toc(
            toc,
            subcode=CdrdaoSubcodeMetadata(),
        )
    assert res_no_bc.checked_providers == []
    assert res_no_bc.skipped_providers["discogs"] == "Disc subcode contains no barcode, catalog number, or CD-TEXT artist/title"
    assert secret_tok not in caplog.text

    # Empty (scanned) subcode gives a distinct CD-TEXT skip reason
    res_empty_sub = MetadataAggregatorService(
        prefs=UserPreferences(metadata_providers=["cdtext"]),
    ).resolve_by_toc(toc, subcode=CdrdaoSubcodeMetadata())
    assert res_empty_sub.skipped_providers["cdtext"] == "Subcode data contains no valid CD-TEXT tags"

    # mb_already_checked skips redundant MusicBrainz query while recording it as checked
    mb_calls = 0

    def _count_mb(self: object, *a: object, **kw: object) -> ProviderLookupResult:
        nonlocal mb_calls
        mb_calls += 1
        return ProviderLookupResult(provider_id="musicbrainz", success=False)

    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.MusicBrainzProvider.fetch_by_toc",
        _count_mb,
    )
    res_dedup = MetadataAggregatorService(
        prefs=UserPreferences(metadata_providers=["musicbrainz"]),
    ).resolve_by_toc(toc, mb_already_checked=True)
    assert mb_calls == 0
    assert res_dedup.checked_providers == ["musicbrainz"]

    # Pre-populated MusicBrainz releases still record musicbrainz in checked_providers
    pre_rel = ReleaseOption(mbid="11111111-2222-3333-4444-555555555555", artist="Artist", title="Album")
    res_pre = MetadataAggregatorService(prefs=prefs_no_token).resolve_by_toc(toc, mb_releases=[pre_rel])
    assert res_pre.checked_providers == ["musicbrainz"]


def test_inspect_disc_neutral_error_message_when_uncataloged(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_out = (
        "Disc duration: 00:08:00.000, 2 audio tracks\n"
        "MusicBrainz lookup URL: https://musicbrainz.org/cdtoc/attach?id=abc&tracks=2&toc=1+2+30150+150+15150\n"
        "Release not found in MusicBrainz\n"
    )

    class MockProc:
        def __init__(self, *a: object, **kw: object) -> None:
            self.stdout = io.StringIO(sample_out)
            self.returncode = 1
            self.pid = 4242

        def poll(self) -> int:
            return 1

        def wait(self, timeout: float | None = None) -> int:
            return 1

    monkeypatch.setattr("whipit.ripping.identify.drive_has_disc", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.ripping.identify.unmount_cdda_device", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.ripping.identify.subprocess.Popen", MockProc)

    toc = DiscTOCInfo(first_track=1, last_audio_track=2, track_offsets=[150, 15150], leadout_offset=30150)
    monkeypatch.setattr(
        "whipit.ripping.identify.detect_pre_emphasis",
        lambda *a, **kw: PreEmphasisResult(scan_performed=True, toc=toc, subcode=CdrdaoSubcodeMetadata()),
    )
    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.MusicBrainzProvider.fetch_by_toc",
        lambda self, *a, **kw: ProviderLookupResult(provider_id="musicbrainz", success=False),
    )
    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.load_preferences",
        lambda: UserPreferences(metadata_providers=["musicbrainz", "discogs", "cdtext"]),
    )

    res = inspect_disc("/dev/sr0")
    assert res.success is False
    assert res.mb_unavailable is False
    assert res.checked_providers == ["musicbrainz"]
    assert res.error_message == "Disc detected, but no metadata was found in checked databases (MusicBrainz)."
    assert "not catalogued in MusicBrainz database" not in res.error_message

    # When Discogs fails/times out while MusicBrainz returns 0 matches, surface the failure distinctly
    monkeypatch.setattr(
        "whipit.ripping.identify.detect_pre_emphasis",
        lambda *a, **kw: PreEmphasisResult(
            scan_performed=True,
            toc=toc,
            subcode=CdrdaoSubcodeMetadata(catalog="5099900000012"),
        ),
    )
    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.load_preferences",
        lambda: UserPreferences(
            metadata_providers=["musicbrainz", "discogs"],
            discogs_token="tok-test",
        ),
    )
    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.DiscogsProvider.fetch_by_barcode",
        lambda self, *a, **kw: ProviderLookupResult(
            provider_id="discogs",
            success=False,
            unavailable=True,
            error_message="Discogs network error: timed out",
        ),
    )
    res_partial_fail = inspect_disc("/dev/sr0")
    assert res_partial_fail.success is False
    assert res_partial_fail.failed_providers == {"discogs": "Discogs network error: timed out"}
    assert (
        res_partial_fail.error_message
        == "Disc detected, but no metadata was found in MusicBrainz; failed to reach: Discogs (Discogs network error: timed out)."
    )

    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.load_preferences",
        lambda: UserPreferences(metadata_providers=["acoustid"]),
    )
    res_none = inspect_disc("/dev/sr0")
    assert res_none.success is False
    assert res_none.checked_providers == []
    assert res_none.error_message == "Disc detected, but no active metadata providers were eligible to query."


def test_resolve_by_barcode_musicbrainz_discogs_and_catno(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mbid = "11111111-2222-3333-4444-555555555555"
    mb_cand = ReleaseOption(mbid=mbid, artist="Massive Attack", title="Mezzanine", barcode="724384559922")
    mb_full = ReleaseOption(
        mbid=mbid,
        artist="Massive Attack",
        title="Mezzanine",
        barcode="724384559922",
        tracks=[TrackInfo(number=1, title="Angel"), TrackInfo(number=2, title="Risingson")],
    )

    seen_mb: list[str] = []

    def mock_mb_bc(self: object, barcode: str, **kw: object) -> ProviderLookupResult:
        seen_mb.append(barcode)
        if barcode == "724384559922":
            return ProviderLookupResult(provider_id="musicbrainz", releases=[mb_cand], success=True)
        return ProviderLookupResult(provider_id="musicbrainz", success=False)

    monkeypatch.setattr("whipit.services.metadata_aggregator_service.MusicBrainzProvider.fetch_by_barcode", mock_mb_bc)
    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.MusicBrainzProvider.fetch_by_release_id",
        lambda self, rid, **kw: ProviderLookupResult(provider_id="musicbrainz", releases=[mb_full], success=True),
    )

    prefs = UserPreferences(metadata_providers=["musicbrainz", "discogs", "cdtext"])
    res_mb = MetadataAggregatorService(prefs=prefs).resolve_by_barcode("07243-845599-2-2", expected_tracks=2)
    assert seen_mb == ["0724384559922", "724384559922"]
    assert res_mb.source_provider == "musicbrainz"
    assert [t.title for t in res_mb.releases[0].tracks] == ["Angel", "Risingson"]

    # Non-numeric catalog number skips MusicBrainz and resolves via Discogs
    dg_rel = ReleaseOption(
        mbid="discogs:987654",
        source_provider="discogs",
        external_id="987654",
        artist="Portishead",
        title="Dummy",
        cat_no="8285532A",
        tracks=[TrackInfo(number=1, title="Mysterons"), TrackInfo(number=2, title="Sour Times")],
    )
    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.DiscogsProvider.fetch_by_barcode",
        lambda self, bc, **kw: ProviderLookupResult(
            provider_id="discogs",
            releases=[dg_rel] if kw.get("cat_no") == "8285532A" else [],
            success=kw.get("cat_no") == "8285532A",
        ),
    )
    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.DiscogsProvider.fetch_by_release_id",
        lambda self, rid, **kw: ProviderLookupResult(provider_id="discogs", releases=[dg_rel], success=True),
    )
    prefs_dg = UserPreferences(metadata_providers=["musicbrainz", "discogs"], discogs_token="tok-secret")
    res_cat = MetadataAggregatorService(prefs=prefs_dg).resolve_by_barcode("8285532" + "A", expected_tracks=2)
    assert res_cat.skipped_providers["musicbrainz"] == "Catalog number search requires Discogs"
    assert res_cat.source_provider == "discogs"
    assert res_cat.releases[0].artist == "Portishead"
