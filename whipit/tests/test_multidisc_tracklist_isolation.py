from __future__ import annotations

import json
from pathlib import Path

import pytest

from whipit.audio.metadata import fetch_release_details
from whipit.models import JobManifest, TrackInfo
from whipit.ripping.identify import inspect_disc
from whipit.ui.gui.drive_panel import DrivePanel

_TWO_DISC_PAYLOAD = {
    "title": "The Wall",
    "artist-credit": [{"name": "Pink Floyd", "joinphrase": ""}],
    "media": [
        {
            "position": 1,
            "track-count": 13,
            "discs": [{"id": "DISCID_DISC1", "sectors": 200000}],
            "tracks": [
                {"number": "1", "title": "In the Flesh?", "length": 196000},
                {"number": "2", "title": "The Thin Ice", "length": 147000},
            ],
        },
        {
            "position": 2,
            "track-count": 13,
            "discs": [{"id": "DISCID_DISC2", "sectors": 190000}],
            "tracks": [
                {"number": "1", "title": "Hey You", "length": 280000},
                {"number": "2", "title": "Is There Anybody Out There?", "length": 164000},
            ],
        },
    ],
}


def test_fetch_release_details_selects_disc2_with_identical_track_counts(monkeypatch):
    """Verifies that Disc 2 is resolved correctly even when Disc 1 and Disc 2 have identical track counts."""
    monkeypatch.setattr(
        "whipit.audio.metadata.fetch_bounded",
        lambda *a, **kw: json.dumps(_TWO_DISC_PAYLOAD).encode("utf-8"),
    )
    monkeypatch.setattr("whipit.audio.metadata._mb_throttle", lambda *a: None)

    # 1. Fetching Disc 1
    d1 = fetch_release_details(
        "11111111-2222-3333-4444-555555555555",
        expected_tracks=13,
        disc_number=1,
    )
    assert d1.disc_number == 1
    assert d1.total_discs == 2
    assert len(d1.tracks) == 2
    assert d1.tracks[0].title == "In the Flesh?"

    # 2. Fetching Disc 2 with disc_number=2
    d2 = fetch_release_details(
        "11111111-2222-3333-4444-555555555555",
        expected_tracks=13,
        disc_number=2,
    )
    assert d2.disc_number == 2
    assert d2.total_discs == 2
    assert len(d2.tracks) == 2
    assert d2.tracks[0].title == "Hey You"


def test_fetch_release_details_selects_disc_by_disc_id(monkeypatch):
    """Verifies that providing disc_id resolves the exact corresponding medium."""
    monkeypatch.setattr(
        "whipit.audio.metadata.fetch_bounded",
        lambda *a, **kw: json.dumps(_TWO_DISC_PAYLOAD).encode("utf-8"),
    )
    monkeypatch.setattr("whipit.audio.metadata._mb_throttle", lambda *a: None)

    d2 = fetch_release_details(
        "11111111-2222-3333-4444-555555555555",
        disc_id="DISCID_DISC2",
    )
    assert d2.disc_number == 2
    assert d2.tracks[0].title == "Hey You"


def test_inspect_disc_parses_disc_number_from_whipper_output(monkeypatch):
    """Verifies that whipper stdout containing '(Disc 2 of 2)' extracts disc_number=2."""
    whipper_stdout = """
CDDB disc id: c009560d
MusicBrainz disc id DISCID_DISC2
Disc duration: 00:39:50.466, 13 audio tracks

Matching releases:

Artist  : Pink Floyd
Title   : The Wall (Disc 2 of 2)
Release : https://musicbrainz.org/release/11111111-2222-3333-4444-555555555555
"""
    class MockInspectProc:
        def __init__(self, *args, **kwargs):
            import io
            self.stdout = io.StringIO(whipper_stdout.strip())
            self.returncode = 0
            self.pid = 9999
        def poll(self): return 0
        def wait(self, timeout=None): return 0

    monkeypatch.setattr("whipit.ripping.identify.drive_has_disc", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.ripping.identify.unmount_cdda_device", lambda *a, **kw: None)
    monkeypatch.setattr("subprocess.Popen", MockInspectProc)
    monkeypatch.setattr("whipit.net.fetch_bounded", lambda *a, **kw: json.dumps({"releases": []}).encode("utf-8"))
    monkeypatch.setattr("whipit.audio.metadata._mb_throttle", lambda *a: None)

    monkeypatch.setattr(
        "whipit.audio.metadata.fetch_release_details",
        lambda mbid, disc_number=None, **kw: type(
            "Details",
            (),
            {
                "tracks": [TrackInfo(number=1, title="Hey You" if disc_number == 2 else "In the Flesh?")],
                "discogs_url": None,
                "disc_number": disc_number or 2,
                "total_discs": 2,
                "artist": "Pink Floyd",
                "title": "The Wall",
            },
        )(),
    )

    res = inspect_disc("/dev/sr1")
    assert res.success is True
    assert res.disc_number == 2
    assert res.total_discs == 2
    assert len(res.tracks) == 1
    assert res.tracks[0].title == "Hey You"


def test_drive_panels_render_independent_tracklists_for_multi_disc_set():
    """Verifies that DrivePanel for sr0 (Disc 1) and DrivePanel for sr1 (Disc 2) have distinct track listings."""
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ripping.identify import DiscInspectionResult

    _ = QApplication.instance() or QApplication([])

    panel0 = DrivePanel(device="/dev/sr0")
    panel1 = DrivePanel(device="/dev/sr1")

    res_disc1 = DiscInspectionResult(
        success=True,
        artist="Pink Floyd",
        title="The Wall",
        disc_number=1,
        total_discs=2,
        mbid="release-wall-uuid",
        tracks=[
            TrackInfo(number=1, title="In the Flesh?", duration="03:16"),
            TrackInfo(number=2, title="The Thin Ice", duration="02:27"),
        ],
    )
    panel0._on_identify_finished(res_disc1)

    res_disc2 = DiscInspectionResult(
        success=True,
        artist="Pink Floyd",
        title="The Wall",
        disc_number=2,
        total_discs=2,
        mbid="release-wall-uuid",
        tracks=[
            TrackInfo(number=1, title="Hey You", duration="04:40"),
            TrackInfo(number=2, title="Is There Anybody Out There?", duration="02:44"),
        ],
    )
    panel1._on_identify_finished(res_disc2)

    # Invariant: Each drive panel displays its own disc track listing
    assert "Disc 1" in panel0.album_title_lbl.text()
    assert panel0.track_table.item(0, 1).text() == "In the Flesh?"

    assert "Disc 2" in panel1.album_title_lbl.text()
    assert panel1.track_table.item(0, 1).text() == "Hey You"
    assert panel0.track_table.item(0, 1).text() != panel1.track_table.item(0, 1).text()


def test_fetch_release_details_retries_503_and_recovers_tracks(monkeypatch):
    """Verifies transient 503 rate-limit errors from MusicBrainz are retried and recover tracks."""
    import urllib.error

    attempts = 0

    def mock_fetch(url, *a, **kw):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise urllib.error.HTTPError(url, 503, "Service Temporarily Unavailable", {}, None)
        return json.dumps(_TWO_DISC_PAYLOAD).encode("utf-8")

    monkeypatch.setattr("whipit.audio.metadata.fetch_bounded", mock_fetch)
    monkeypatch.setattr("whipit.audio.metadata._mb_throttle", lambda *a: None)

    details = fetch_release_details(
        "e506a9f8-a9b7-4501-ab30-9c6e53c97a7f",
        disc_number=1,
        disc_id="DISCID_DISC1",
    )
    assert attempts == 3
    assert details.disc_number == 1
    assert len(details.tracks) == 2
    assert details.tracks[0].title == "In the Flesh?"


def test_drive_panel_identify_triggers_details_lookup_when_tracks_missing(monkeypatch):
    """Verifies that if inspect_disc returns an MBID without tracks, DrivePanel triggers a background lookup."""
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ripping.identify import DiscInspectionResult

    _ = QApplication.instance() or QApplication([])

    panel = DrivePanel(device="/dev/sr2")
    lookups = []
    monkeypatch.setattr(panel, "_trigger_release_details_lookup", lambda mbid, **kw: lookups.append((mbid, kw)))
    monkeypatch.setattr(panel, "_fetch_cover_art", lambda *a, **kw: None)

    mbid = "e506a9f8-a9b7-4501-ab30-9c6e53c97a7f"
    res = DiscInspectionResult(
        success=True,
        artist="Various Artists",
        title="So Fresh: Songs for Christmas 2009",
        disc_number=1,
        total_discs=2,
        tracks_count=22,
        disc_id="ec8X7O7Tx5dkJE4Q7dOjJA2_XBc-",
        mbid=mbid,
        mb_url=f"https://musicbrainz.org/release/{mbid}",
        tracks=[],
    )
    panel._on_identify_finished(res, silent=True)

    assert len(lookups) == 1
    assert lookups[0][0] == mbid
    assert lookups[0][1]["disc_number"] == 1
    assert lookups[0][1]["disc_id"] == "ec8X7O7Tx5dkJE4Q7dOjJA2_XBc-"

    panel._on_details_resolved(
        mbid,
        "https://www.discogs.com/release/123",
        [TrackInfo(number=1, title="Track One", duration="03:20")],
        disc_number=1,
        total_discs=2,
    )
    assert panel.track_table.rowCount() == 1
    assert panel.track_table.item(0, 1).text() == "Track One"


def test_drive_panel_ignores_ebusy_poll_while_identifying():
    """Verifies transient CDS_NO_INFO polls during IdentifyWorker execution do not reset disc state."""
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.config import CDS_AUDIO, CDS_DISC_OK, CDS_NO_INFO

    _ = QApplication.instance() or QApplication([])

    panel = DrivePanel(device="/dev/sr2")
    panel.session.is_disc_loaded = True
    panel._disc_was_ejected = False
    panel._disc_identified = True

    class FakeIdentifyRunning:
        def isRunning(self):
            return True

    panel.identify_worker = FakeIdentifyRunning()

    panel.handle_drive_status(CDS_NO_INFO, CDS_NO_INFO)
    assert panel._disc_was_ejected is False
    assert panel._disc_identified is True

    panel.handle_drive_status(CDS_DISC_OK, CDS_NO_INFO)
    assert panel._disc_was_ejected is False
    assert panel._disc_identified is True

    panel.handle_drive_status(CDS_DISC_OK, CDS_AUDIO)
    assert panel._disc_identified is True


def test_multidisc_publication_paths_and_single_disc_override(temp_env: dict[str, Path]) -> None:
    from whipit.config import get_cache_dir
    from whipit.models import AlbumMetadata, DeviceInfo, JobManifest, PathLayout
    from whipit.services.publication_service import PublicationService

    flac_root = temp_env["root"] / "FLAC_ISOLATION"
    flac_root.mkdir()
    job_id = "test-multidisc-paths"
    manifest = JobManifest(
        job_id=job_id,
        device=DeviceInfo(path="/dev/sr0", hardware_id="TEST_DRIVE"),
        paths=PathLayout(
            flac_root=flac_root,
            opus_root=flac_root,
            generate_opus=False,
            whipper_stage=get_cache_dir() / f"stage_{job_id}",
            candidate_stage=flac_root / f".whipit-stage.{job_id}",
        ),
    )

    # 1. Multi-disc set: Disc 1 of 2 -> publishes into Disc 1 subfolder
    meta_d1 = AlbumMetadata(artist="Pink Floyd", album="The Wall", disc_number=1, total_discs=2)
    PublicationService.resolve_paths(manifest, meta_d1, flac_root=flac_root, opus_root=None, generate_opus=False)
    assert manifest.paths.final_flac_dir is not None
    assert manifest.paths.final_flac_dir.name == "Disc 1"
    assert manifest.paths.final_flac_dir.parent.name == "Pink Floyd - The Wall"

    # 2. Disc 2 of 2 -> publishes into Disc 2 subfolder
    meta_d2 = AlbumMetadata(artist="Pink Floyd", album="The Wall", disc_number=2, total_discs=2)
    PublicationService.resolve_paths(manifest, meta_d2, flac_root=flac_root, opus_root=None, generate_opus=False)
    assert manifest.paths.final_flac_dir is not None
    assert manifest.paths.final_flac_dir.name == "Disc 2"
    assert manifest.paths.final_flac_dir.parent.name == "Pink Floyd - The Wall"

    # 3. Single-disc override (disc_number=None, total_discs=None) -> publishes directly to album root
    meta_single = AlbumMetadata(artist="Pink Floyd", album="The Wall", disc_number=None, total_discs=None)
    PublicationService.resolve_paths(manifest, meta_single, flac_root=flac_root, opus_root=None, generate_opus=False)
    assert manifest.paths.final_flac_dir is not None
    assert manifest.paths.final_flac_dir.name == "Pink Floyd - The Wall"


def test_stage_candidate_writes_discnumber_and_disctotal_vorbis_tags(
    sample_manifest: JobManifest,
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whipit.models import AlbumMetadata
    from whipit.services.stage_metadata_service import StageMetadataService
    from whipit.ui.base import NullInteractionAdapter

    content_dir = sample_manifest.paths.whipper_stage / "disc"
    content_dir.mkdir(parents=True, exist_ok=True)
    t1 = content_dir / "01.flac"
    t1.write_bytes(b"FLAC1")

    written_tags: list[tuple[str, dict[str, str]]] = []
    monkeypatch.setattr("whipit.workflow.verify_release_candidate", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.compare_trees", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.flac_audio_sha256", lambda p: "mock-hash")
    monkeypatch.setattr("whipit.workflow.read_flac_tag", lambda f, tag: "1" if tag == "TRACKNUMBER" else "Raw Title")
    monkeypatch.setattr(
        "whipit.workflow.write_flac_tags",
        lambda f, tags: (written_tags.append((f.name, dict(tags))), True)[1],
    )

    meta = AlbumMetadata(
        artist="DJ Shadow",
        album="The Private Repress",
        disc_number=1,
        total_discs=2,
        custom_track_titles={1: "Intro"},
        custom_track_artists={1: "DJ Shadow feat. Cut Chemist"},
    )

    res = StageMetadataService().stage_candidate(
        content_dir=content_dir,
        candidate_stage=sample_manifest.paths.candidate_stage,
        candidate_stage_opus=None,
        generate_opus=False,
        expected_tracks=1,
        flac_files=[t1],
        is_partial=False,
        metadata=meta,
        raw_tag_artist="DJ Shadow",
        raw_tag_album="The Private Repress",
        user_art=None,
        ui=NullInteractionAdapter(),
    )

    assert res.success is True
    assert len(written_tags) == 1
    tags = written_tags[0][1]
    assert tags.get("DISCNUMBER") == "1"
    assert tags.get("DISCTOTAL") == "2"
    assert tags.get("ARTIST") == "DJ Shadow feat. Cut Chemist"
    assert tags.get("ALBUMARTIST") == "DJ Shadow"
    assert tags.get("TITLE") == "Intro"


def test_workflow_edited_2cd_clears_conflicting_mbids_for_unified_album(
    temp_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whipit.models import WorkflowResult
    from whipit.ripping.engine import ExtractionResult
    from whipit.ui.gui.session import ActiveSession
    from whipit.workflow import RipWorkflowCoordinator

    flac_out = temp_env["root"] / "FLAC_2CD"
    opus_out = temp_env["root"] / "OPUS_2CD"
    flac_out.mkdir()
    opus_out.mkdir()

    class MockEngine:
        def run_extraction(self, **kw):
            return ExtractionResult(
                success=True,
                partial=False,
                device_path="/dev/sr0",
                effective_offset=6,
                speed=None,
            )

    monkeypatch.setattr("whipit.workflow.unmount_cdda_device", lambda dev: None)
    monkeypatch.setattr("whipit.workflow.RippingEngine", lambda **kw: MockEngine())
    monkeypatch.setattr("whipit.workflow.find_primary_cue", lambda d: d / "test.cue")
    monkeypatch.setattr("whipit.workflow.find_whipper_log", lambda d: d / "test.log")
    monkeypatch.setattr("whipit.workflow.parse_cue_expected_tracks", lambda p: 1)
    monkeypatch.setattr(
        "whipit.workflow.parse_whipper_report",
        lambda p: ("No errors occurred", "All tracks accurately ripped", 1, 1),
    )
    monkeypatch.setattr("whipit.workflow.validate_track_sequence", lambda d, cnt, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.verify_release_candidate", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.compare_trees", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.flac_audio_sha256", lambda p: "mock-sha256")
    monkeypatch.setattr("whipit.workflow.transcode_flacs_to_opus", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.apply_replaygain", lambda d, ext: True)
    monkeypatch.setattr("whipit.workflow.verify_flac_integrity", lambda files: True)
    monkeypatch.setattr("whipit.services.stage_metadata_service.fetch_cover_art_from_caa", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.services.extraction_service.fetch_discogs_url_from_mbid", lambda *a, **kw: None)

    disc_configs = [
        (
            1,
            "11111111-1111-1111-1111-111111111111",
            {
                "TRACKNUMBER": "1",
                "TITLE": "Opening Track",
                "ARTIST": "The Artist",
                "ALBUMARTIST": "The Artist",
                "ALBUM": "Wrong MB Edition (Disc 1)",
                "DATE": "1999-03-01",
                "DISCNUMBER": "1",
                "TOTALDISCS": "1",
                "MUSICBRAINZ_ALBUMID": "11111111-1111-1111-1111-111111111111",
                "MUSICBRAINZ_RELEASEGROUPID": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                "MUSICBRAINZ_ALBUMARTISTID": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                "MUSICBRAINZ_DISCID": "DISC1_ID",
                "MUSICBRAINZ_TRACKID": "TRACK1_UUID",
                "LABELID": "CAT-001",
                "ALBUM_GROUPING_KEY": "wrong-key-1",
                "ALBUMSORT": "Wrong MB Edition (Disc 1)",
                "ALBUMARTISTSORT": "Artist, The",
            },
        ),
        (
            2,
            "22222222-2222-2222-2222-222222222222",
            {
                "TRACKNUMBER": "1",
                "TITLE": "Disc Two Opener",
                "ARTIST": "The Artist",
                "ALBUMARTIST": "The Artist",
                "ALBUM": "Wrong MB Edition (Disc 2)",
                "DATE": "2001-07-15",
                "DISCNUMBER": "1",
                "TOTALDISCS": "1",
                "MUSICBRAINZ_ALBUMID": "22222222-2222-2222-2222-222222222222",
                "MUSICBRAINZ_RELEASEGROUPID": "cccccccc-cccc-cccc-cccc-cccccccccccc",
                "MUSICBRAINZ_ALBUMARTISTID": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
                "MUSICBRAINZ_DISCID": "DISC2_ID",
                "MUSICBRAINZ_TRACKID": "TRACK2_UUID",
                "LABELID": "CAT-002",
                "ALBUM_GROUPING_KEY": "wrong-key-2",
                "ALBUMSORT": "Wrong MB Edition (Disc 2)",
                "ALBUMARTISTSORT": "Artist, The",
            },
        ),
    ]

    final_tags_by_disc: dict[int, dict[str, str]] = {}
    final_dirs_by_disc: dict[int, tuple] = {}

    for disc_num, mbid, initial_tags in disc_configs:
        disc_tags = dict(initial_tags)

        monkeypatch.setattr(
            "whipit.workflow.read_flac_tag",
            lambda f, tag, store=disc_tags: store.get(tag.upper()),
        )
        monkeypatch.setattr(
            "whipit.workflow.write_flac_tags",
            lambda f, tags, store=disc_tags: (
                store.update({k.upper(): str(v) for k, v in tags.items()}),
                True,
            )[1],
        )
        monkeypatch.setattr(
            "whipit.workflow.remove_flac_tags",
            lambda f, keys, store=disc_tags: (
                [store.pop(k.upper(), None) for k in keys],
                True,
            )[1],
        )

        session = ActiveSession()
        session.artist = "The Artist"
        session.title = "Unified 2CD: Complete"
        session.year = "2005"
        session.disc_number = disc_num
        session.total_discs = 2
        session.mbid = mbid
        session.mb_release_overridden = True
        session.tracks = [TrackInfo(number=1, title=initial_tags["TITLE"])]

        coord = RipWorkflowCoordinator(
            device="/dev/sr0",
            flac_root=flac_out,
            opus_root=opus_out,
            generate_opus=True,
            release_id=mbid,
            initial_metadata=session.to_album_metadata(),
        )
        coord.whipper_stage.mkdir(parents=True, exist_ok=True)
        (coord.whipper_stage / "01.flac").write_bytes(b"FLAC_AUDIO")
        (coord.whipper_stage / "test.cue").write_text(
            'FILE "01.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n',
            encoding="utf-8",
        )
        (coord.whipper_stage / "test.log").write_text(
            "Health status: No errors occurred\nAccurateRip summary: All tracks accurately ripped\n",
            encoding="utf-8",
        )

        res = coord.run_workflow()
        assert res == WorkflowResult.SUCCESS
        final_tags_by_disc[disc_num] = disc_tags
        final_dirs_by_disc[disc_num] = (
            coord.manifest.paths.final_flac_dir,
            coord.manifest.paths.final_opus_dir,
        )

    assert final_dirs_by_disc[1][0] == flac_out / "The Artist - Unified 2CD - Complete" / "Disc 1"
    assert final_dirs_by_disc[2][0] == flac_out / "The Artist - Unified 2CD - Complete" / "Disc 2"
    assert final_dirs_by_disc[1][1] == opus_out / "The Artist - Unified 2CD - Complete" / "Disc 1"
    assert final_dirs_by_disc[2][1] == opus_out / "The Artist - Unified 2CD - Complete" / "Disc 2"

    d1, d2 = final_tags_by_disc[1], final_tags_by_disc[2]
    assert d1["ALBUM"] == d2["ALBUM"] == "Unified 2CD: Complete"
    assert d1["ALBUMARTIST"] == d2["ALBUMARTIST"] == "The Artist"
    assert d1["DATE"] == d2["DATE"] == "2005"
    assert d1["DISCNUMBER"] == "1"
    assert d2["DISCNUMBER"] == "2"
    assert d1["DISCTOTAL"] == d2["DISCTOTAL"] == "2"
    assert d1["TOTALDISCS"] == d2["TOTALDISCS"] == "2"

    for stale_tag in (
        "MUSICBRAINZ_ALBUMID",
        "MUSICBRAINZ_RELEASEGROUPID",
        "MUSICBRAINZ_ALBUMARTISTID",
        "LABELID",
        "ALBUM_GROUPING_KEY",
        "ALBUMSORT",
        "ALBUMARTISTSORT",
    ):
        assert stale_tag not in d1
        assert stale_tag not in d2

    assert d1["MUSICBRAINZ_DISCID"] == "DISC1_ID"
    assert d2["MUSICBRAINZ_DISCID"] == "DISC2_ID"


def test_workflow_track_title_edit_preserves_musicbrainz_albumid(
    temp_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whipit.models import WorkflowResult
    from whipit.ripping.engine import ExtractionResult
    from whipit.ui.gui.session import ActiveSession
    from whipit.workflow import RipWorkflowCoordinator

    flac_out = temp_env["root"] / "FLAC_PRESERVE_MBID"
    flac_out.mkdir()
    mbid = "33333333-3333-3333-3333-333333333333"

    class MockEngine:
        def run_extraction(self, **kw):
            return ExtractionResult(
                success=True,
                partial=False,
                device_path="/dev/sr0",
                effective_offset=6,
                speed=None,
            )

    disc_tags = {
        "TRACKNUMBER": "1",
        "TITLE": "Typo Title",
        "ARTIST": "Artist",
        "ALBUMARTIST": "Artist",
        "ALBUM": "Exact Match Album",
        "MUSICBRAINZ_ALBUMID": mbid,
    }

    monkeypatch.setattr("whipit.workflow.unmount_cdda_device", lambda dev: None)
    monkeypatch.setattr("whipit.workflow.RippingEngine", lambda **kw: MockEngine())
    monkeypatch.setattr("whipit.workflow.find_primary_cue", lambda d: d / "test.cue")
    monkeypatch.setattr("whipit.workflow.find_whipper_log", lambda d: d / "test.log")
    monkeypatch.setattr("whipit.workflow.parse_cue_expected_tracks", lambda p: 1)
    monkeypatch.setattr(
        "whipit.workflow.parse_whipper_report",
        lambda p: ("No errors occurred", "All tracks accurately ripped", 1, 1),
    )
    monkeypatch.setattr("whipit.workflow.validate_track_sequence", lambda d, cnt, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.verify_release_candidate", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.compare_trees", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.flac_audio_sha256", lambda p: "mock-sha256")
    monkeypatch.setattr("whipit.workflow.apply_replaygain", lambda d, ext: True)
    monkeypatch.setattr("whipit.workflow.verify_flac_integrity", lambda files: True)
    monkeypatch.setattr("whipit.services.stage_metadata_service.fetch_cover_art_from_caa", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.services.extraction_service.fetch_discogs_url_from_mbid", lambda *a, **kw: None)
    monkeypatch.setattr(
        "whipit.workflow.read_flac_tag",
        lambda f, tag: disc_tags.get(tag.upper()),
    )
    monkeypatch.setattr(
        "whipit.workflow.write_flac_tags",
        lambda f, tags: (disc_tags.update({k.upper(): str(v) for k, v in tags.items()}), True)[1],
    )
    monkeypatch.setattr(
        "whipit.workflow.remove_flac_tags",
        lambda f, keys: ([disc_tags.pop(k.upper(), None) for k in keys], True)[1],
    )

    session = ActiveSession()
    session.artist = "Artist"
    session.title = "Exact Match Album"
    session.mbid = mbid
    session.mb_release_overridden = False
    session.tracks = [TrackInfo(number=1, title="Corrected Track Title")]

    coord = RipWorkflowCoordinator(
        device="/dev/sr0",
        flac_root=flac_out,
        generate_opus=False,
        release_id=mbid,
        initial_metadata=session.to_album_metadata(),
    )
    coord.whipper_stage.mkdir(parents=True, exist_ok=True)
    (coord.whipper_stage / "01.flac").write_bytes(b"FLAC_AUDIO")
    (coord.whipper_stage / "test.cue").write_text(
        'FILE "01.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n',
        encoding="utf-8",
    )
    (coord.whipper_stage / "test.log").write_text(
        "Health status: No errors occurred\nAccurateRip summary: All tracks accurately ripped\n",
        encoding="utf-8",
    )

    res = coord.run_workflow()
    assert res == WorkflowResult.SUCCESS
    assert disc_tags["TITLE"] == "Corrected Track Title"
    assert disc_tags["MUSICBRAINZ_ALBUMID"] == mbid


def test_sequential_multidisc_reconciles_published_sibling_when_second_disc_uncataloged_or_mismatched(
    temp_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verifies sequential rips strip mismatched/partial MBIDs and sync ALBUM/TOTALDISCS across published discs."""
    from whipit.models import AlbumMetadata, WorkflowResult
    from whipit.ripping.engine import ExtractionResult
    from whipit.workflow import RipWorkflowCoordinator

    flac_out = temp_env["root"] / "FLAC_SEQ"
    opus_out = temp_env["root"] / "OPUS_SEQ"
    flac_out.mkdir()
    opus_out.mkdir()

    # Pre-existing published Disc 1 (matched in MusicBrainz with MBID-A and LABELID)
    disc1_flac_dir = flac_out / "Pink Floyd - The Wall" / "Disc 1"
    disc1_opus_dir = opus_out / "Pink Floyd - The Wall" / "Disc 1"
    disc1_flac_dir.mkdir(parents=True)
    disc1_opus_dir.mkdir(parents=True)
    disc1_track = disc1_flac_dir / "01. Pink Floyd - In the Flesh.flac"
    disc1_track.write_bytes(b"DISC1_FLAC")
    (disc1_opus_dir / "01. Pink Floyd - In the Flesh.opus").write_bytes(b"DISC1_OPUS")

    tags_by_name: dict[str, dict[str, str]] = {
        "01. Pink Floyd - In the Flesh.flac": {
            "TRACKNUMBER": "1",
            "TITLE": "In the Flesh",
            "ARTIST": "Pink Floyd",
            "ALBUMARTIST": "Pink Floyd",
            "ALBUM": "The Wall",
            "DISCNUMBER": "1",
            "TOTALDISCS": "1",
            "MUSICBRAINZ_ALBUMID": "11111111-1111-1111-1111-111111111111",
            "LABELID": "SHVL-811",
            "ALBUM_GROUPING_KEY": "group-a",
        },
        "01.flac": {
            "TRACKNUMBER": "1",
            "TITLE": "Hey You",
            "ARTIST": "Pink Floyd",
            "ALBUMARTIST": "Pink Floyd",
            "ALBUM": "The Wall",
            "DISCNUMBER": "2",
            "TOTALDISCS": "2",
            "MUSICBRAINZ_ALBUMID": "22222222-2222-2222-2222-222222222222",
        },
    }

    def fake_read(f: Path, tag: str):
        key = f.name if f.name in tags_by_name else "01.flac"
        return tags_by_name[key].get(tag.upper())

    def fake_write(f: Path, new_tags: dict[str, str]) -> bool:
        key = f.name if f.name in tags_by_name else "01.flac"
        tags_by_name[key].update({k.upper(): str(v) for k, v in new_tags.items()})
        return True

    def fake_remove(f: Path, keys) -> bool:
        key = f.name if f.name in tags_by_name else "01.flac"
        for k in keys:
            tags_by_name[key].pop(k.upper(), None)
        return True

    reencoded_siblings: list[Path] = []

    def fake_transcode(files, src_root, dst_root, cover_art, **kw) -> bool:
        if "whipit-retag" in dst_root.name:
            reencoded_siblings.extend(files)
        return True

    class MockEngine:
        def run_extraction(self, **kw):
            return ExtractionResult(
                success=True,
                partial=False,
                device_path="/dev/sr0",
                effective_offset=6,
                speed=None,
            )

    monkeypatch.setattr("whipit.workflow.unmount_cdda_device", lambda dev: None)
    monkeypatch.setattr("whipit.workflow.RippingEngine", lambda **kw: MockEngine())
    monkeypatch.setattr("whipit.workflow.find_primary_cue", lambda d: d / "test.cue")
    monkeypatch.setattr("whipit.workflow.find_whipper_log", lambda d: d / "test.log")
    monkeypatch.setattr("whipit.workflow.parse_cue_expected_tracks", lambda p: 1)
    monkeypatch.setattr(
        "whipit.workflow.parse_whipper_report",
        lambda p: ("No errors occurred", "All tracks accurately ripped", 1, 1),
    )
    monkeypatch.setattr("whipit.workflow.validate_track_sequence", lambda d, cnt, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.verify_release_candidate", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.compare_trees", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.flac_audio_sha256", lambda p: "mock-sha256")
    monkeypatch.setattr("whipit.workflow.transcode_flacs_to_opus", fake_transcode)
    monkeypatch.setattr("whipit.workflow.apply_replaygain", lambda d, ext: True)
    monkeypatch.setattr("whipit.workflow.verify_flac_integrity", lambda files: True)
    monkeypatch.setattr("whipit.services.stage_metadata_service.fetch_cover_art_from_caa", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.services.extraction_service.fetch_discogs_url_from_mbid", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.workflow.read_flac_tag", fake_read)
    monkeypatch.setattr("whipit.workflow.write_flac_tags", fake_write)
    monkeypatch.setattr("whipit.workflow.remove_flac_tags", fake_remove)

    coord = RipWorkflowCoordinator(
        device="/dev/sr0",
        flac_root=flac_out,
        opus_root=opus_out,
        generate_opus=True,
        release_id="22222222-2222-2222-2222-222222222222",
        initial_metadata=AlbumMetadata(
            artist="Pink Floyd",
            album="The Wall",
            disc_number=2,
            total_discs=2,
            musicbrainz_id="22222222-2222-2222-2222-222222222222",
        ),
    )
    coord.whipper_stage.mkdir(parents=True, exist_ok=True)
    (coord.whipper_stage / "01.flac").write_bytes(b"DISC2_FLAC")
    (coord.whipper_stage / "test.cue").write_text(
        'FILE "01.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n',
        encoding="utf-8",
    )
    (coord.whipper_stage / "test.log").write_text(
        "Health status: No errors occurred\nAccurateRip summary: All tracks accurately ripped\n",
        encoding="utf-8",
    )

    res = coord.run_workflow()
    assert res == WorkflowResult.SUCCESS

    d1 = tags_by_name["01. Pink Floyd - In the Flesh.flac"]
    d2 = tags_by_name["01.flac"]
    assert d1["ALBUM"] == d2["ALBUM"] == "The Wall"
    assert d1["ALBUMARTIST"] == d2["ALBUMARTIST"] == "Pink Floyd"
    assert d1["TOTALDISCS"] == d2["TOTALDISCS"] == "2"
    assert d1["DISCTOTAL"] == d2["DISCTOTAL"] == "2"
    for grp_tag in ("MUSICBRAINZ_ALBUMID", "LABELID", "ALBUM_GROUPING_KEY"):
        assert grp_tag not in d1
        assert grp_tag not in d2
    assert disc1_track in reencoded_siblings


def test_mainwindow_multidisc_sync_canonicalizes_titles_reattaches_and_handles_active_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.models import ReleaseOption
    from whipit.ui.gui.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_trigger_drive_poll", lambda self: None)
    monkeypatch.setattr(MainWindow, "_startup_checks", lambda self: None)
    monkeypatch.setattr(
        "whipit.ui.gui.main_window.get_drives_with_hardware_ids",
        lambda: [("/dev/sr0", "DRIVE_A"), ("/dev/sr1", "DRIVE_B")],
    )

    _ = QApplication.instance() or QApplication([])
    w = MainWindow()
    try:
        p0 = w.drive_panels["/dev/sr0"]
        p1 = w.drive_panels["/dev/sr1"]

        # 1. Mismatched casing + trailing '(Disc N)' + different MBIDs -> groups, canonicalizes, and detaches both
        p0.session.artist = "Pink Floyd"
        p0.session.title = "The Wall"
        p0.session.disc_number = 1
        p0.session.mbid = "11111111-1111-1111-1111-111111111111"
        p0.session.is_disc_loaded = True

        p1.session.artist = "pink floyd"
        p1.session.title = "the wall (Disc 2)"
        p1.session.disc_number = None
        p1.session.mbid = "22222222-2222-2222-2222-222222222222"
        p1.session.is_disc_loaded = True

        w._update_batch_bar()
        assert p1.session.artist == "Pink Floyd"
        assert p1.session.title == "The Wall"
        assert p1.session.disc_number == 2
        assert p0.session.mb_release_overridden is True
        assert p1.session.mb_release_overridden is True

        # 2. User switches p1 to matching MBID -> auto-override clears cleanly on both panels
        p1.session.select_release(
            ReleaseOption(
                mbid="11111111-1111-1111-1111-111111111111",
                artist="Pink Floyd",
                title="The Wall",
                disc_number=2,
                total_discs=2,
            )
        )
        w._update_batch_bar()
        assert p0.session.mb_release_overridden is False
        assert p1.session.mb_release_overridden is False

        # 3. Active worker on p0 must not prevent detaching idle p1 when p1 resolves a mismatched MBID
        class RunningWorker:
            def isRunning(self) -> bool:
                return True

        p0.worker = RunningWorker()  # type: ignore[assignment]
        p1.session.mbid = "33333333-3333-3333-3333-333333333333"
        w._update_batch_bar()
        assert p1.session.mb_release_overridden is True
        assert p0.session.mb_release_overridden is False
    finally:
        w.drive_panels["/dev/sr0"].worker = None
        w.close()
        w.deleteLater()


def test_edit_metadata_dialog_preserves_mbid_on_intradisc_number_change_and_strips_on_uncataloged_edit() -> None:
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ui.gui.dialogs import EditMetadataDialog

    _ = QApplication.instance() or QApplication([])
    tracks = [TrackInfo(number=1, title="Track 01", duration="03:00")]

    # Multi-disc release with MBID: changing disc_number from 1 to 2 within same 2-disc set keeps MBID attached
    dlg_mb = EditMetadataDialog(
        parent=None,
        artist="Artist",
        album="Double Album",
        year="2005",
        disc_number=1,
        total_discs=2,
        tracks=tracks,
        has_mbid=True,
        clear_mb_release_id=False,
    )
    dlg_mb.disc_spin.setValue(2)
    assert dlg_mb.clear_mb_release_id is False
    dlg_mb.total_discs_spin.setValue(3)
    assert dlg_mb.clear_mb_release_id is True

    # Uncataloged disc: editing album/artist sets clear_mb_release_id so residual grouping tags are stripped
    dlg_uncat = EditMetadataDialog(
        parent=None,
        artist="Unknown Artist",
        album="Uncataloged Audio CD (10 Tracks)",
        tracks=tracks,
        has_mbid=False,
        clear_mb_release_id=False,
    )
    assert dlg_uncat.clear_mb_release_id is False
    dlg_uncat.artist_edit.setText("Real Artist")
    dlg_uncat.album_edit.setText("Real Album")
    assert dlg_uncat.clear_mb_release_id is True


def test_sync_multi_disc_resolves_duplicate_disc_number_collisions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verifies that two panels defaulting to Disc 1 of 3 are auto-reassigned to Disc 1 and Disc 3."""
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ui.gui.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_trigger_drive_poll", lambda self: None)
    monkeypatch.setattr(MainWindow, "_startup_checks", lambda self: None)
    monkeypatch.setattr(
        "whipit.ui.gui.main_window.get_drives_with_hardware_ids",
        lambda: [("/dev/sr0", "DRIVE_A"), ("/dev/sr1", "DRIVE_B"), ("/dev/sr2", "DRIVE_C")],
    )

    _ = QApplication.instance() or QApplication([])
    win = MainWindow()
    try:
        panel0 = win.drive_panels["/dev/sr0"]
        panel1 = win.drive_panels["/dev/sr1"]
        panel2 = win.drive_panels["/dev/sr2"]

        for p in (panel0, panel1, panel2):
            p.session.artist = "Daddy Cool"
            p.session.title = "Totally Cool"
            p.session.total_discs = 3
            p.session.mbid = "bd6df540-a985-49a4-bde0-4a63e1c382a0"
            p.session.is_disc_loaded = True

        panel0.session.disc_number = 1
        panel1.session.disc_number = 2
        panel2.session.disc_number = 1

        win._sync_multi_disc_release_overrides()

        assert panel0.session.disc_number == 1
        assert panel1.session.disc_number == 2
        assert panel2.session.disc_number == 3
        assert "Disc 3" in panel2.album_title_lbl.text()
    finally:
        win.close()
        win.deleteLater()


def test_sync_multi_disc_preserves_confirmed_toc_and_user_discs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Confirmed TOC/user discs are never reassigned; fallback duplicates move to the next free slot."""
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ui.gui.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_trigger_drive_poll", lambda self: None)
    monkeypatch.setattr(MainWindow, "_startup_checks", lambda self: None)
    monkeypatch.setattr(
        "whipit.ui.gui.main_window.get_drives_with_hardware_ids",
        lambda: [("/dev/sr0", "DRIVE_A"), ("/dev/sr1", "DRIVE_B"), ("/dev/sr2", "DRIVE_C")],
    )

    _ = QApplication.instance() or QApplication([])
    win = MainWindow()
    try:
        p0 = win.drive_panels["/dev/sr0"]
        p1 = win.drive_panels["/dev/sr1"]
        p2 = win.drive_panels["/dev/sr2"]

        for p in (p0, p1, p2):
            p.session.artist = "Daddy Cool"
            p.session.title = "Totally Cool"
            p.session.total_discs = 3
            p.session.mbid = "bd6df540-a985-49a4-bde0-4a63e1c382a0"
            p.session.is_disc_loaded = True

        # Fallback sits on sr0 while TOC-verified Disc 1 sits on sr1
        p0.session.disc_number = 1
        p0.session.disc_number_source = "fallback"
        p1.session.disc_number = 1
        p1.session.disc_number_source = "toc"
        p2.session.disc_number = 2
        p2.session.disc_number_source = "user"

        win._sync_multi_disc_release_overrides()

        assert p1.session.disc_number == 1
        assert p2.session.disc_number == 2
        assert p0.session.disc_number == 3

        # Two TOC-verified Disc 1 panels remain untouched
        p0.session.disc_number = 1
        p0.session.disc_number_source = "toc"
        win._sync_multi_disc_release_overrides()
        assert p0.session.disc_number == 1
        assert p1.session.disc_number == 1
    finally:
        win.close()
        win.deleteLater()


def test_sync_multi_disc_debounces_unchanged_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Repeated _sync_multi_disc_release_overrides calls with unchanged state are skipped."""
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ui.gui.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_trigger_drive_poll", lambda self: None)
    monkeypatch.setattr(MainWindow, "_startup_checks", lambda self: None)
    monkeypatch.setattr(
        "whipit.ui.gui.main_window.get_drives_with_hardware_ids",
        lambda: [("/dev/sr0", "DRIVE_A"), ("/dev/sr1", "DRIVE_B")],
    )

    _ = QApplication.instance() or QApplication([])
    win = MainWindow()
    try:
        p0 = win.drive_panels["/dev/sr0"]
        p1 = win.drive_panels["/dev/sr1"]
        for p, d_num in ((p0, 1), (p1, 2)):
            p.session.artist = "Pink Floyd"
            p.session.title = "The Wall"
            p.session.disc_number = d_num
            p.session.total_discs = 2
            p.session.mbid = "11111111-1111-1111-1111-111111111111"
            p.session.is_disc_loaded = True

        group_calls = 0
        orig_group = MainWindow._group_multi_disc_panels

        def spy_group(ready_panels):
            nonlocal group_calls
            group_calls += 1
            return orig_group(ready_panels)

        monkeypatch.setattr(MainWindow, "_group_multi_disc_panels", staticmethod(spy_group))

        win._sync_multi_disc_release_overrides()
        assert group_calls == 1

        # Calling again with identical state must short-circuit
        win._sync_multi_disc_release_overrides()
        assert group_calls == 1

        # Mutating session state triggers another sync pass
        p1.session.disc_number = 1
        win._sync_multi_disc_release_overrides()
        assert group_calls == 2
        assert p1.session.disc_number == 2
    finally:
        win.close()
        win.deleteLater()


def test_context_aware_barcode_slotting_in_aggregator_and_drive_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Barcode fallback chooses the lowest unused disc number when sibling panels occupy Disc 1 and Disc 2."""
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.config import UserPreferences
    from whipit.metadata.base import ProviderLookupResult
    from whipit.models import ReleaseOption
    from whipit.services.metadata_aggregator_service import (
        AggregatedMetadataResult,
        MetadataAggregatorService,
    )
    from whipit.ui.gui.main_window import MainWindow

    mbid = "bd6df540-a985-49a4-bde0-4a63e1c382a0"
    cand = ReleaseOption(
        mbid=mbid,
        artist="Daddy Cool",
        title="Totally Cool",
        barcode="9399747237727",
        disc_number=1,
        total_discs=3,
        tracks=[TrackInfo(number=1, title="Disc 1 Track 1")],
    )
    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.MusicBrainzProvider.fetch_by_barcode",
        lambda self, *a, **kw: ProviderLookupResult(provider_id="musicbrainz", releases=[cand], success=True),
    )
    monkeypatch.setattr("whipit.metadata.cache.read_cached_json", lambda *a, **kw: None)

    agg_res = MetadataAggregatorService(prefs=UserPreferences(metadata_providers=["musicbrainz"])).resolve_by_barcode(
        "9399747237727",
        occupied_disc_numbers={1, 2},
    )
    assert len(agg_res.releases) == 1
    assert agg_res.releases[0].disc_number == 3
    assert agg_res.releases[0].tracks == []

    # Single-disc release is never re-slotted
    single = cand.model_copy(update={"disc_number": 1, "total_discs": 1})
    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.MusicBrainzProvider.fetch_by_barcode",
        lambda self, *a, **kw: ProviderLookupResult(provider_id="musicbrainz", releases=[single], success=True),
    )
    single_res = MetadataAggregatorService(prefs=UserPreferences(metadata_providers=["musicbrainz"])).resolve_by_barcode(
        "9399747237727",
        occupied_disc_numbers={1, 2},
    )
    assert single_res.releases[0].disc_number == 1

    # DrivePanel integration
    monkeypatch.setattr(MainWindow, "_trigger_drive_poll", lambda self: None)
    monkeypatch.setattr(MainWindow, "_startup_checks", lambda self: None)
    monkeypatch.setattr(
        "whipit.ui.gui.main_window.get_drives_with_hardware_ids",
        lambda: [("/dev/sr0", "DRIVE_A"), ("/dev/sr1", "DRIVE_B"), ("/dev/sr2", "DRIVE_C")],
    )
    _ = QApplication.instance() or QApplication([])
    win = MainWindow()
    try:
        p0 = win.drive_panels["/dev/sr0"]
        p1 = win.drive_panels["/dev/sr1"]
        p2 = win.drive_panels["/dev/sr2"]

        for p, d_num in ((p0, 1), (p1, 2)):
            p.session.artist = "Daddy Cool"
            p.session.title = "Totally Cool"
            p.session.disc_number = d_num
            p.session.total_discs = 3
            p.session.mbid = mbid
            p.session.disc_number_source = "toc"
            p.session.is_disc_loaded = True

        p2.session.is_disc_loaded = True
        lookups: list[dict] = []
        monkeypatch.setattr(p2, "_trigger_release_details_lookup", lambda m, **kw: lookups.append({"mbid": m, **kw}))
        monkeypatch.setattr(p2, "_fetch_cover_art", lambda *a, **kw: None)

        p2._on_barcode_lookup_finished(
            "9399747237727",
            AggregatedMetadataResult(releases=[cand], source_provider="musicbrainz"),
        )
        assert p2.session.disc_number == 3
        assert p2.session.disc_number_source == "fallback"
        assert "Disc 3" in p2.album_title_lbl.text()
        assert lookups and lookups[0]["disc_number"] == 3
    finally:
        win.close()
        win.deleteLater()


def test_inspect_disc_timeout_falls_back_to_cdrdao_and_resolves_discid(monkeypatch: pytest.MonkeyPatch) -> None:
    """When whipper info times out, secondary cdrdao TOC fallback computes DiscID and resolves Disc 3."""
    import time

    from whipit.metadata.discid import compute_mb_discid
    from whipit.models import DiscTOCInfo, ReleaseOption
    from whipit.ripping.pre_emphasis import PreEmphasisResult
    from whipit.services.metadata_aggregator_service import AggregatedMetadataResult

    fb_toc = DiscTOCInfo(
        first_track=1,
        last_audio_track=2,
        track_offsets=[150, 15150],
        leadout_offset=30150,
    )
    expected_discid = compute_mb_discid(fb_toc)

    monkeypatch.setattr("whipit.ripping.identify.drive_has_disc", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.ripping.identify.unmount_cdda_device", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.ripping.identify.release_drive_locks", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.ripping.identify.read_toc_via_ioctl", lambda *a, **kw: None)

    class BlockingStdout:
        def readline(self):
            time.sleep(5.0)
            return ""

        def close(self):
            pass

    class HangingProc:
        def __init__(self, *a, **kw):
            self.stdout = BlockingStdout()
            self.returncode = None
            self.pid = 77777

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr("subprocess.Popen", HangingProc)
    monkeypatch.setattr("os.getpgid", lambda pid: pid)
    monkeypatch.setattr("os.killpg", lambda pgid, sig: None)

    pe_calls = 0

    def mock_detect_pe(dev, **kw):
        nonlocal pe_calls
        pe_calls += 1
        return PreEmphasisResult(scan_performed=True, toc=fb_toc)

    monkeypatch.setattr("whipit.ripping.identify.detect_pre_emphasis", mock_detect_pe)

    seen_agg: dict = {}

    def mock_resolve_by_toc(self, toc, *, disc_id=None, **kw):
        seen_agg["toc"] = toc
        seen_agg["disc_id"] = disc_id
        return AggregatedMetadataResult(
            releases=[
                ReleaseOption(
                    mbid="bd6df540-a985-49a4-bde0-4a63e1c382a0",
                    artist="Daddy Cool",
                    title="Totally Cool",
                    disc_number=3,
                    total_discs=3,
                    tracks=[TrackInfo(number=1, title="Disc 3 Track 1")],
                )
            ],
            source_provider="musicbrainz",
            checked_providers=["musicbrainz"],
        )

    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.MetadataAggregatorService.resolve_by_toc",
        mock_resolve_by_toc,
    )

    res = inspect_disc("/dev/sr2", timeout=2.1)
    assert pe_calls == 1
    assert seen_agg["disc_id"] == expected_discid
    assert res.success is True
    assert res.disc_number == 3
    assert res.total_discs == 3
    assert res.disc_id == expected_discid
    assert res.mb_lookup_url is not None and expected_discid in res.mb_lookup_url


def test_inspect_disc_timeout_falls_back_to_cd_discid_when_cdrdao_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Falls back to cd-discid when cdrdao returns no TOC after whipper info timeout."""
    import subprocess
    import time

    from whipit.ripping.identify import _parse_cd_discid_output
    from whipit.ripping.pre_emphasis import PreEmphasisResult
    from whipit.services.metadata_aggregator_service import AggregatedMetadataResult

    parsed = _parse_cd_discid_output("12018d02 2 150 15150 402\n")
    assert parsed is not None
    assert parsed.last_audio_track == 2
    assert parsed.track_offsets == [150, 15150]
    assert parsed.leadout_offset == 30150
    assert _parse_cd_discid_output("invalid output") is None

    monkeypatch.setattr("whipit.ripping.identify.drive_has_disc", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.ripping.identify.unmount_cdda_device", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.ripping.identify.release_drive_locks", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.ripping.identify.read_toc_via_ioctl", lambda *a, **kw: None)

    class BlockingStdout:
        def readline(self):
            time.sleep(5.0)
            return ""

        def close(self):
            pass

    class HangingProc:
        def __init__(self, *a, **kw):
            self.stdout = BlockingStdout()
            self.returncode = None
            self.pid = 77778

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr("subprocess.Popen", HangingProc)
    monkeypatch.setattr("os.getpgid", lambda pid: pid)
    monkeypatch.setattr("os.killpg", lambda pgid, sig: None)
    monkeypatch.setattr(
        "whipit.ripping.identify.detect_pre_emphasis",
        lambda *a, **kw: PreEmphasisResult(scan_performed=False),
    )
    monkeypatch.setattr("whipit.ripping.identify.shutil.which", lambda cmd: "/usr/bin/cd-discid" if cmd == "cd-discid" else None)
    monkeypatch.setattr(
        "whipit.ripping.identify.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="12018d02 2 150 15150 402\n", stderr=""),
    )
    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.MetadataAggregatorService.resolve_by_toc",
        lambda self, *a, **kw: AggregatedMetadataResult(checked_providers=["musicbrainz"]),
    )

    res = inspect_disc("/dev/sr2", timeout=2.1)
    assert res.toc is not None
    assert res.toc.last_audio_track == 2
    assert res.disc_id is not None
    assert res.tracks_count == 2
    assert res.mb_lookup_url is not None


def test_inspect_disc_timeout_skips_fallback_when_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fallback TOC scans are skipped if cancel_event is already set."""
    import threading
    import time

    cancel_evt = threading.Event()
    monkeypatch.setattr("whipit.ripping.identify.drive_has_disc", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.ripping.identify.unmount_cdda_device", lambda *a, **kw: None)

    class BlockingStdout:
        def readline(self):
            cancel_evt.set()
            time.sleep(0.2)
            return ""

        def close(self):
            pass

    class HangingProc:
        def __init__(self, *a, **kw):
            self.stdout = BlockingStdout()
            self.returncode = -15
            self.pid = 77779

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr("subprocess.Popen", HangingProc)
    monkeypatch.setattr("os.getpgid", lambda pid: pid)
    monkeypatch.setattr("os.killpg", lambda pgid, sig: None)

    pe_called = False

    def spy_pe(*a, **kw):
        nonlocal pe_called
        pe_called = True
        raise AssertionError("detect_pre_emphasis should not run when cancelled")

    monkeypatch.setattr("whipit.ripping.identify.detect_pre_emphasis", spy_pe)

    res = inspect_disc("/dev/sr2", timeout=5.0, cancel_event=cancel_evt)
    assert res.success is False
    assert pe_called is False
    assert "cancelled" in (res.error_message or "").lower()


def test_inspect_disc_timeout_falls_back_to_ioctl_when_cdrdao_stalls(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When whipper and cdrdao stall and cd-discid is absent, ioctl TOC still resolves Disc 3."""
    import logging
    import time

    from whipit.metadata.discid import compute_mb_discid
    from whipit.models import DiscTOCInfo, ReleaseOption
    from whipit.ripping.pre_emphasis import PreEmphasisResult
    from whipit.services.metadata_aggregator_service import AggregatedMetadataResult

    ioctl_toc = DiscTOCInfo(
        first_track=1,
        last_audio_track=2,
        track_offsets=[150, 15150],
        leadout_offset=30150,
    )
    expected_discid = compute_mb_discid(ioctl_toc)
    seen_pe_kwargs: dict = {}

    monkeypatch.setattr("whipit.ripping.identify.drive_has_disc", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.ripping.identify.unmount_cdda_device", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.ripping.identify.release_drive_locks", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.ripping.identify.read_toc_via_ioctl", lambda *a, **kw: ioctl_toc)

    class BlockingStdout:
        def readline(self):
            time.sleep(5.0)
            return ""

        def close(self):
            pass

    class HangingProc:
        def __init__(self, *a, **kw):
            self.stdout = BlockingStdout()
            self.returncode = None
            self.pid = 77780

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr("subprocess.Popen", HangingProc)
    monkeypatch.setattr("os.getpgid", lambda pid: pid)
    monkeypatch.setattr("os.killpg", lambda pgid, sig: None)

    def mock_stalled_pe(dev, **kw):
        seen_pe_kwargs.update(kw)
        return PreEmphasisResult(
            scan_performed=False,
            timed_out=True,
            error_message="Pre-emphasis scan stalled after 2s.",
        )

    monkeypatch.setattr("whipit.ripping.identify.detect_pre_emphasis", mock_stalled_pe)
    monkeypatch.setattr("whipit.ripping.identify.shutil.which", lambda cmd: None)
    monkeypatch.setattr(
        "whipit.services.metadata_aggregator_service.MetadataAggregatorService.resolve_by_toc",
        lambda self, toc, *, disc_id=None, **kw: AggregatedMetadataResult(
            releases=[
                ReleaseOption(
                    mbid="bd6df540-a985-49a4-bde0-4a63e1c382a0",
                    artist="Daddy Cool",
                    title="Totally Cool",
                    disc_number=3,
                    total_discs=3,
                    tracks=[TrackInfo(number=1, title="Disc 3 Track 1")],
                )
            ],
            source_provider="musicbrainz",
            checked_providers=["musicbrainz"],
        ),
    )

    with caplog.at_level(logging.DEBUG, logger="whipit.ripping.identify"):
        res = inspect_disc("/dev/sr2", timeout=2.1)

    assert seen_pe_kwargs["stall_timeout"] == seen_pe_kwargs["timeout"]
    assert res.success is True
    assert res.disc_id == expected_discid
    assert res.disc_number == 3
    assert res.total_discs == 3
    assert any("Subcode/pre-emphasis scan incomplete" in r.message for r in caplog.records)


def test_sync_multi_disc_ignores_unrelated_identifying_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unrelated drive failing/finishing identification must not trigger a redundant sync pass."""
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ui.gui.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_trigger_drive_poll", lambda self: None)
    monkeypatch.setattr(MainWindow, "_startup_checks", lambda self: None)
    monkeypatch.setattr(
        "whipit.ui.gui.main_window.get_drives_with_hardware_ids",
        lambda: [("/dev/sr0", "DRIVE_A"), ("/dev/sr1", "DRIVE_B"), ("/dev/sr2", "DRIVE_C")],
    )

    class RunningIdentify:
        def isRunning(self) -> bool:
            return True

    _ = QApplication.instance() or QApplication([])
    win = MainWindow()
    try:
        p0 = win.drive_panels["/dev/sr0"]
        p1 = win.drive_panels["/dev/sr1"]
        p2 = win.drive_panels["/dev/sr2"]

        for p, d_num in ((p0, 1), (p1, 2)):
            p.session.artist = "Daddy Cool"
            p.session.title = "Totally Cool"
            p.session.disc_number = d_num
            p.session.total_discs = 3
            p.session.mbid = "bd6df540-a985-49a4-bde0-4a63e1c382a0"
            p.session.disc_number_source = "toc"
            p.session.is_disc_loaded = True

        p2.session.artist = "Unknown Artist"
        p2.session.title = "Unknown Album"
        p2.session.is_disc_loaded = True
        p2.identify_worker = RunningIdentify()  # type: ignore[assignment]

        group_calls = 0
        orig_group = MainWindow._group_multi_disc_panels

        def spy_group(ready_panels):
            nonlocal group_calls
            group_calls += 1
            return orig_group(ready_panels)

        monkeypatch.setattr(MainWindow, "_group_multi_disc_panels", staticmethod(spy_group))

        win._sync_multi_disc_release_overrides()
        assert group_calls == 1

        # Unrelated sr2 finishes identifying with Unknown Artist -> must not re-run sync
        p2.identify_worker = None
        win._sync_multi_disc_release_overrides()
        assert group_calls == 1

        # Once sr2 resolves to the matching album, sync must run
        p2.session.artist = "Daddy Cool"
        p2.session.title = "Totally Cool"
        p2.session.disc_number = 1
        p2.session.total_discs = 3
        p2.session.disc_number_source = "fallback"
        win._sync_multi_disc_release_overrides()
        assert group_calls == 2
        assert p2.session.disc_number == 3
    finally:
        win.drive_panels["/dev/sr2"].identify_worker = None
        win.close()
        win.deleteLater()


def test_sync_multi_disc_resolves_duplicate_disc_collisions_auto_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Auto-overridden fallback panel yields Disc 1 regardless of drive ordering."""
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ui.gui.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_trigger_drive_poll", lambda self: None)
    monkeypatch.setattr(MainWindow, "_startup_checks", lambda self: None)
    monkeypatch.setattr(
        "whipit.ui.gui.main_window.get_drives_with_hardware_ids",
        lambda: [("/dev/sr0", "DRIVE_A"), ("/dev/sr1", "DRIVE_B"), ("/dev/sr2", "DRIVE_C")],
    )

    _ = QApplication.instance() or QApplication([])
    win = MainWindow()
    try:
        panel0 = win.drive_panels["/dev/sr0"]
        panel1 = win.drive_panels["/dev/sr1"]
        panel2 = win.drive_panels["/dev/sr2"]

        for p in (panel0, panel1, panel2):
            p.session.artist = "Daddy Cool"
            p.session.title = "Totally Cool"
            p.session.mbid = "bd6df540-a985-49a4-bde0-4a63e1c382a0"
            p.session.total_discs = 3
            p.session.is_disc_loaded = True

        # Place auto-overridden fallback panel FIRST (sr0) to verify order independence
        panel0.session.disc_number = 1
        panel0.session.auto_mb_release_overridden = True
        panel1.session.disc_number = 2
        panel2.session.disc_number = 1

        win._sync_multi_disc_release_overrides()

        assert panel2.session.disc_number == 1
        assert panel1.session.disc_number == 2
        assert panel0.session.disc_number == 3
        assert "Disc 3" in panel0.album_title_lbl.text()
    finally:
        win.close()
        win.deleteLater()


def test_sync_multi_disc_invalidates_debounce_on_discogs_release_id_change(monkeypatch: pytest.MonkeyPatch) -> None:
    """Changing discogs_release_id invalidates the multi-disc sync debounce snapshot."""
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ui.gui.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_trigger_drive_poll", lambda self: None)
    monkeypatch.setattr(MainWindow, "_startup_checks", lambda self: None)
    monkeypatch.setattr(
        "whipit.ui.gui.main_window.get_drives_with_hardware_ids",
        lambda: [("/dev/sr0", "DRIVE_A"), ("/dev/sr1", "DRIVE_B")],
    )

    _ = QApplication.instance() or QApplication([])
    win = MainWindow()
    try:
        p0 = win.drive_panels["/dev/sr0"]
        p1 = win.drive_panels["/dev/sr1"]
        for p, d_num in ((p0, 1), (p1, 2)):
            p.session.artist = "Daddy Cool"
            p.session.title = "Totally Cool"
            p.session.disc_number = d_num
            p.session.total_discs = 2
            p.session.discogs_release_id = "111111"
            p.session.is_disc_loaded = True

        group_calls = 0
        orig_group = MainWindow._group_multi_disc_panels

        def spy_group(ready_panels):
            nonlocal group_calls
            group_calls += 1
            return orig_group(ready_panels)

        monkeypatch.setattr(MainWindow, "_group_multi_disc_panels", staticmethod(spy_group))

        win._sync_multi_disc_release_overrides()
        assert group_calls == 1

        win._sync_multi_disc_release_overrides()
        assert group_calls == 1

        p1.session.discogs_release_id = "222222"
        win._sync_multi_disc_release_overrides()
        assert group_calls == 2
    finally:
        win.close()
        win.deleteLater()


def test_drive_panel_shows_amber_hardware_timeout_badge_without_unknown_chk() -> None:
    """Hardware inspection timeouts show the barcode lookup prompt badge instead of uncataloged mode."""
    pytest.importorskip("PyQt6")
    from PyQt6.QtWidgets import QApplication

    from whipit.ripping.identify import DiscInspectionResult

    _ = QApplication.instance() or QApplication([])
    panel = DrivePanel(device="/dev/sr2")
    try:
        res = DiscInspectionResult(
            success=False,
            tracks_count=12,
            error_message="Timeout (120s) while inspecting disc in /dev/sr2.",
            mb_unavailable=False,
        )
        panel._on_identify_finished(res, silent=True)

        assert panel.unknown_chk.isChecked() is False
        assert panel.uncataloged_badge.isHidden() is False
        assert "Hardware Timeout" in panel.uncataloged_badge.text()
        assert "Barcode Lookup" in panel.uncataloged_badge.text()
        assert "Inspection Timeout" in panel.session.title
        assert "Uncataloged" not in panel.session.title
    finally:
        panel.close()
        panel.deleteLater()
