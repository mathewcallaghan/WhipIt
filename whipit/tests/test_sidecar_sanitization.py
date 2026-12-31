"""Regression tests verifying .cue, .log, and .toc sidecar filenames are sanitized for cross-platform/SMB safety."""

from __future__ import annotations

import logging
import threading
from pathlib import Path

import pytest

from whipit.models import AlbumMetadata, WorkflowResult
from whipit.ripping.pre_emphasis import parse_cdrdao_pre_emphasis_toc
from whipit.ripping.reports import (
    parse_cdrdao_toc_info,
    parse_whipper_accuraterip_details,
    parse_whipper_report,
)
from whipit.services.extraction_service import ExtractionService
from whipit.services.stage_metadata_service import StageMetadataService
from whipit.ui.base import NullInteractionAdapter
from whipit.workflow import RipWorkflowCoordinator


def test_normalize_sidecar_filenames_converts_colons_and_quotes(tmp_path: Path) -> None:
    stage_flac = tmp_path / "flac"
    stage_flac.mkdir()

    cue = stage_flac / "Pink Floyd - Pulse: Live in Europe.cue"
    log = stage_flac / "Pink Floyd - Pulse: Live in Europe.log"
    toc = stage_flac / 'Pink Floyd - "Pulse": Live in Europe.toc'
    cue.write_text("CUE_DATA", encoding="utf-8")
    log.write_text("LOG_DATA", encoding="utf-8")
    toc.write_text("TOC_DATA", encoding="utf-8")

    StageMetadataService().normalize_sidecar_filenames(stage_flac)

    filenames = sorted(p.name for p in stage_flac.iterdir())
    assert "Pink Floyd - Pulse - Live in Europe.cue" in filenames
    assert "Pink Floyd - Pulse - Live in Europe.log" in filenames
    assert "Pink Floyd - 'Pulse' - Live in Europe.toc" in filenames
    assert not any(":" in name or '"' in name for name in filenames)


def test_normalize_sidecar_filenames_preserves_clean_names(tmp_path: Path) -> None:
    stage_flac = tmp_path / "flac"
    stage_flac.mkdir()

    clean_cue = stage_flac / "album.cue"
    clean_log = stage_flac / "album.log"
    clean_cue.write_text("CUE_DATA", encoding="utf-8")
    clean_log.write_text("LOG_DATA", encoding="utf-8")

    StageMetadataService().normalize_sidecar_filenames(stage_flac)

    assert (stage_flac / "album.cue").exists()
    assert (stage_flac / "album.log").exists()


def test_workflow_publishes_sanitized_cue_and_log_filenames(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coord = RipWorkflowCoordinator(device="/dev/sr0")
    coord.whipper_stage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("whipit.workflow.unmount_cdda_device", lambda dev: None)

    class MockEngine:
        def run_extraction(self, **kw: object) -> object:
            return type(
                "R",
                (),
                {
                    "success": True,
                    "cancelled": False,
                    "partial": False,
                    "device_path": "/dev/sr0",
                    "effective_offset": 6,
                    "speed": None,
                },
            )()

    monkeypatch.setattr("whipit.workflow.RippingEngine", lambda **kw: MockEngine())

    colon_cue = coord.whipper_stage / "Artist - Album: Live.cue"
    colon_log = coord.whipper_stage / "Artist - Album: Live.log"
    colon_cue.write_text(
        'FILE "01. Artist - Track.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n',
        encoding="utf-8",
    )
    colon_log.write_text(
        "Health status: No errors occurred\nAccurateRip summary: All tracks accurately ripped\n",
        encoding="utf-8",
    )
    (coord.whipper_stage / "01.flac").touch()

    monkeypatch.setattr("whipit.workflow.find_primary_cue", lambda d: next(d.rglob("*.cue"), None))
    monkeypatch.setattr("whipit.workflow.find_whipper_log", lambda d: next((p for p in d.rglob("*.log") if p.name != "whipper_exec.log"), None))
    monkeypatch.setattr("whipit.workflow.parse_cue_expected_tracks", lambda p: 1)
    monkeypatch.setattr(
        "whipit.workflow.parse_whipper_report",
        lambda p: ("No errors occurred", "All tracks accurately ripped", 1, 1),
    )
    monkeypatch.setattr("whipit.workflow.validate_track_sequence", lambda d, cnt, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.read_flac_tag", lambda f, tag: "1" if tag == "TRACKNUMBER" else "Test")
    monkeypatch.setattr("whipit.workflow.verify_release_candidate", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.compare_trees", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.transcode_flacs_to_opus", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.apply_replaygain", lambda d, ext: True)
    monkeypatch.setattr("whipit.workflow.verify_flac_integrity", lambda files: True)

    res = coord.run_workflow()
    assert res == WorkflowResult.SUCCESS

    final_dir = coord.manifest.paths.final_flac_dir
    assert final_dir is not None
    published_files = [p.name for p in final_dir.iterdir()]
    assert "Artist - Album - Live.cue" in published_files
    assert "Artist - Album - Live.log" in published_files
    assert not any(":" in name for name in published_files)


def test_normalize_candidate_tracks_syncs_fallback_sidecars_and_audit_footer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage_flac = tmp_path / "flac"
    stage_flac.mkdir()
    (stage_flac / "01.flac").touch()
    (stage_flac / "02.flac").touch()

    stem = "Unknown Artist - CI63Sc"
    (stage_flac / f"{stem}.cue").write_text(
        'PERFORMER "Unknown Artist"\n'
        'TITLE "Unknown Album"\n'
        'FILE "01.flac" WAVE\n'
        "  TRACK 01 AUDIO\n"
        '    TITLE "Track 01"\n'
        "    INDEX 01 00:00:00\n"
        'FILE "02.flac" WAVE\n'
        "  TRACK 02 AUDIO\n"
        '    TITLE "Track 02"\n'
        "    INDEX 01 00:00:00\n",
        encoding="utf-8",
    )
    (stage_flac / f"{stem}.log").write_text(
        "Health status: No errors occurred\n"
        "AccurateRip summary: Not present in database\n",
        encoding="utf-8",
    )
    (stage_flac / f"{stem}.toc").write_text(
        "CD_DA\n"
        "CD_TEXT {\n"
        "  LANGUAGE 0 {\n"
        '    TITLE "Unknown Album"\n'
        '    PERFORMER "Unknown Artist"\n'
        "  }\n"
        "}\n"
        "TRACK AUDIO\n"
        "CD_TEXT {\n"
        "  LANGUAGE 0 {\n"
        '    TITLE "Keep Track 1 Title"\n'
        '    PERFORMER "Keep Track 1 Performer"\n'
        "  }\n"
        "}\n"
        'FILE "disc.bin" 0 00:04:00\n'
        "TRACK AUDIO\n"
        "PRE_EMPHASIS\n"
        'FILE "disc.bin" 00:04:00 00:03:00\n',
        encoding="utf-8",
    )
    (stage_flac / f"{stem}.m3u").write_text("01.flac\n02.flac\n", encoding="utf-8")
    (stage_flac / "whipper_exec.log").write_text("exec trace\n", encoding="utf-8")

    meta = AlbumMetadata(
        artist="John Williamson",
        album="Chandelier Of Stars",
        source_provider="discogs",
        barcode="094631199424",
        discogs_release_id="123456",
        custom_track_titles={
            1: "Little Girl From The Dryland",
            2: 'Chandelier "Live" \\1',
        },
    )

    def _read_tag(f: Path, tag: str) -> str | None:
        if tag == "TRACKNUMBER":
            return "1" if f.name.startswith("01") else "2"
        if tag == "ARTIST":
            return "Unknown Artist"
        return None

    monkeypatch.setattr("whipit.workflow.read_flac_tag", _read_tag)
    monkeypatch.setattr("whipit.workflow.write_flac_tags", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.remove_flac_tags", lambda *a, **kw: True)
    monkeypatch.setattr(
        "whipit.workflow.get_flac_duration_seconds",
        lambda p: 254.2 if p.name.startswith("01") else 212.0,
    )

    svc = StageMetadataService()
    svc.normalize_candidate_tracks(stage_flac, meta, apply_tags=True)
    # Run a second time to assert audit footer idempotency
    svc.normalize_candidate_tracks(stage_flac, meta, apply_tags=True)

    canonical = "John Williamson - Chandelier Of Stars"
    for ext in (".cue", ".log", ".toc", ".m3u"):
        assert (stage_flac / f"{canonical}{ext}").exists()
        assert not (stage_flac / f"{stem}{ext}").exists()
    assert (stage_flac / "whipper_exec.log").exists()

    cue_text = (stage_flac / f"{canonical}.cue").read_text(encoding="utf-8")
    assert 'PERFORMER "John Williamson"' in cue_text
    assert 'TITLE "Chandelier Of Stars"' in cue_text
    assert 'FILE "01. John Williamson - Little Girl From The Dryland.flac" WAVE' in cue_text
    assert 'TITLE "Little Girl From The Dryland"' in cue_text
    assert 'TITLE "Chandelier \\"Live\\" \\\\1"' in cue_text

    m3u_lines = (stage_flac / f"{canonical}.m3u").read_text(encoding="utf-8").splitlines()
    assert m3u_lines[0] == "#EXTM3U"
    assert m3u_lines[1] == "#EXTINF:254,John Williamson - Little Girl From The Dryland"
    assert m3u_lines[2] == "01. John Williamson - Little Girl From The Dryland.flac"
    assert m3u_lines[3] == '#EXTINF:212,John Williamson - Chandelier "Live" \\1'

    toc_path = stage_flac / f"{canonical}.toc"
    toc_text = toc_path.read_text(encoding="utf-8")
    assert 'TITLE "Chandelier Of Stars"' in toc_text
    assert 'PERFORMER "John Williamson"' in toc_text
    assert 'TITLE "Keep Track 1 Title"' in toc_text
    assert 'PERFORMER "Keep Track 1 Performer"' in toc_text
    assert parse_cdrdao_pre_emphasis_toc(toc_path) == [2]
    toc_info = parse_cdrdao_toc_info(toc_path)
    assert toc_info is not None
    assert toc_info.last_audio_track == 2

    log_path = stage_flac / f"{canonical}.log"
    log_text = log_path.read_text(encoding="utf-8")
    assert log_text.count("[WhipIt Metadata Staging Audit]") == 1
    assert "Metadata Source: Discogs (Barcode: 094631199424, Discogs ID: 123456)" in log_text
    assert parse_whipper_report(log_path) == ("No errors occurred", "Not present in database", 0, 0)


def test_normalize_sidecar_filenames_collision_discid_and_unresolved(tmp_path: Path) -> None:
    stage_flac = tmp_path / "flac"
    stage_flac.mkdir()

    # Unresolved metadata retains existing fallback stem
    (stage_flac / "Unknown Artist - DiscID.cue").write_text("CUE", encoding="utf-8")
    renamed_unresolved = StageMetadataService().normalize_sidecar_filenames(stage_flac, meta=AlbumMetadata())
    assert renamed_unresolved == {}
    assert (stage_flac / "Unknown Artist - DiscID.cue").exists()

    # Collision appends " (2)" and raw disc-ID stem matching lookup URL renames cleanly
    disc_id = "CI63Sc_N88bXSG363UWgSO9Fy90-"
    meta = AlbumMetadata(
        artist="Artist",
        album="Album",
        musicbrainz_lookup_url=f"https://musicbrainz.org/cdtoc/attach?id={disc_id}&tracks=1&toc=1+1+15150+150",
    )
    (stage_flac / "Artist - Album.cue").write_text("EXISTING", encoding="utf-8")
    (stage_flac / f"{disc_id}.log").write_text("DISC_ID_LOG", encoding="utf-8")

    renamed = StageMetadataService().normalize_sidecar_filenames(stage_flac, meta=meta)
    assert renamed["Unknown Artist - DiscID.cue"] == "Artist - Album (2).cue"
    assert renamed[f"{disc_id}.log"] == "Artist - Album.log"
    assert (stage_flac / "Artist - Album (2).cue").exists()
    assert (stage_flac / "Artist - Album.log").exists()


def test_update_m3u_playlist_skips_when_absent(tmp_path: Path) -> None:
    stage_flac = tmp_path / "flac"
    stage_flac.mkdir()
    track = stage_flac / "01. Artist - Song.flac"
    track.touch()
    meta = AlbumMetadata(artist="Artist", album="Album")
    res = StageMetadataService().update_m3u_playlist(stage_flac, meta, [(1, "Song", track)])
    assert res is None
    assert list(stage_flac.glob("*.m3u*")) == []


def test_accuraterip_details_parser_and_extraction_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    yaml_log = tmp_path / "disc.log"
    yaml_log.write_text(
        "Health status: No errors occurred\n"
        "AccurateRip summary: 1/3 tracks accurately ripped\n"
        "Tracks:\n"
        "  1:\n"
        "    Filename: 01. Song.flac\n"
        "    Status: Copy OK\n"
        "    AccurateRip v1:\n"
        "      Result: Track not present in database\n"
        "    AccurateRip v2:\n"
        "      Result: Found exact match\n"
        "      Confidence: 5/12\n"
        "      Local CRC: a509110c\n"
        "      Remote CRC: a509110c\n"
        "  2:\n"
        "    Filename: 02. Song.flac\n"
        "    Status: Copy OK\n"
        "    AccurateRip v1:\n"
        "      Result: Cannot be verified as accurate\n"
        "      Confidence: 3\n"
        "      Local CRC: 11223344\n"
        "      Remote CRC: 55667788\n"
        "  3:\n"
        "    Filename: 03. Song.flac\n"
        "    Status: Copy OK\n"
        "    AccurateRip v1:\n"
        "      Result: Track not present in database\n",
        encoding="utf-8",
    )

    details = parse_whipper_accuraterip_details(yaml_log)
    assert details[1] == {
        "status": "accurate",
        "version": "v2",
        "confidence": "5/12",
        "local_crc": "A509110C",
        "db_crc": "A509110C",
    }
    assert details[2] == {
        "status": "mismatch",
        "version": "v1",
        "confidence": "3",
        "local_crc": "11223344",
        "db_crc": "55667788",
    }
    assert details[3]["status"] == "no_match"
    assert details[3]["confidence"] is None
    assert details[3]["local_crc"] is None

    stage = tmp_path / "stage"
    stage.mkdir()
    for n in (1, 2, 3):
        (stage / f"0{n}.flac").write_bytes(b"fLaC")
    (stage / "disc.cue").write_text(
        'FILE "01.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n'
        'FILE "02.flac" WAVE\n  TRACK 02 AUDIO\n    INDEX 01 00:00:00\n'
        'FILE "03.flac" WAVE\n  TRACK 03 AUDIO\n    INDEX 01 00:00:00\n',
        encoding="utf-8",
    )
    (stage / "disc.log").write_text(yaml_log.read_text(encoding="utf-8"), encoding="utf-8")

    class _MockRes:
        success = True
        cancelled = False
        partial = False
        device_path = "/dev/sr0"
        effective_offset = 0
        speed = None
        elapsed_seconds = 3.0
        average_speed_x = 10.0

    class _MockEngine:
        def __init__(self, *a: object, **kw: object) -> None:
            pass

        def run_extraction(self, **kw: object) -> _MockRes:
            return _MockRes()

    monkeypatch.setattr("whipit.workflow.RippingEngine", _MockEngine)
    monkeypatch.setattr(
        "whipit.workflow.read_flac_tag",
        lambda f, tag: f.name[1] if tag == "TRACKNUMBER" else None,
    )
    monkeypatch.setattr("whipit.workflow.get_flac_duration_seconds", lambda f: 10.0)
    monkeypatch.setattr("whipit.workflow.validate_track_sequence", lambda *a, **kw: (True, []))

    with caplog.at_level(logging.INFO):
        res = ExtractionService().extract_and_validate(
            device_path="/dev/sr0",
            speed=None,
            effective_offset=0,
            release_id=None,
            whipper_stage=stage,
            cache_dir=tmp_path,
            full_log_path=None,
            auto_eject=False,
            keep_going=False,
            unknown_disc=True,
            current_metadata=AlbumMetadata(),
            ui=NullInteractionAdapter(),
            cancel_event=threading.Event(),
        )
    assert res.success is True
    assert "[AccurateRip] Track 01: Verified v2 (confidence=5/12, CRC32=A509110C)." in caplog.text
    assert "[AccurateRip] Track 02: AccurateRip CRC mismatch (local=11223344, DB=55667788, confidence=3)." in caplog.text

    # Verify DB-miss summary log explicitly mentions CTDB fallback
    (stage / "disc.log").write_text(
        "Health status: No errors occurred\n"
        "AccurateRip summary: None of the tracks are present in the AccurateRip database\n"
        "Tracks:\n"
        "  1:\n"
        "    Filename: 01.flac\n"
        "    AccurateRip v1:\n"
        "      Result: Track not present in database\n",
        encoding="utf-8",
    )
    caplog.clear()
    with caplog.at_level(logging.INFO):
        res_miss = ExtractionService().extract_and_validate(
            device_path="/dev/sr0",
            speed=None,
            effective_offset=0,
            release_id=None,
            whipper_stage=stage,
            cache_dir=tmp_path,
            full_log_path=None,
            auto_eject=False,
            keep_going=False,
            unknown_disc=True,
            current_metadata=AlbumMetadata(),
            ui=NullInteractionAdapter(),
            cancel_event=threading.Event(),
        )
    assert res_miss.success is True
    assert "[AccurateRip] Query completed: Disc not present in AccurateRip database" in caplog.text
    assert "Proceeding to CTDB verification." in caplog.text
