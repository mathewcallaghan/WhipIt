from __future__ import annotations

from pathlib import Path

import pytest

from whipit.models import AlbumMetadata, DiscTOCInfo
from whipit.ripping.identify import inspect_disc
from whipit.ripping.reports import (
    merge_toc_info,
    parse_cdrdao_toc_info,
    parse_toc_from_mb_lookup_url,
    parse_toc_from_whipper_log,
    parse_whipper_track_statuses,
)
from whipit.workflow import RipWorkflowCoordinator


def test_parse_toc_from_mb_lookup_url_standard_and_htoa() -> None:
    std_url = "https://musicbrainz.org/cdtoc/attach?id=abc&tracks=3&toc=1+3+45150+150+15150+30150"
    toc = parse_toc_from_mb_lookup_url(std_url)
    assert toc is not None
    assert toc.first_track == 1
    assert toc.last_audio_track == 3
    assert toc.track_offsets == [150, 15150, 30150]
    assert toc.leadout_offset == 45150
    assert toc.pregap_frames == 0

    htoa_url = "https://musicbrainz.org/cdtoc/attach?id=def&tracks=2&toc=1+2+30300+450+15300"
    htoa_toc = parse_toc_from_mb_lookup_url(htoa_url)
    assert htoa_toc is not None
    assert htoa_toc.pregap_frames == 300
    assert parse_toc_from_mb_lookup_url("https://musicbrainz.org/cdtoc/attach?id=bad") is None


def test_parse_cdrdao_toc_info_handles_htoa_and_mixed_mode(tmp_path: Path) -> None:
    toc_file = tmp_path / "disc.toc"
    toc_file.write_text(
        """CD_DA
TRACK AUDIO
FILE "data.wav" 0 03:00:00
START 00:02:00

TRACK AUDIO
FILE "data.wav" 03:00:00 02:00:00

TRACK MODE2_RAW
FILE "data.bin" 0 01:00:00
""",
        encoding="utf-8",
    )
    toc = parse_cdrdao_toc_info(toc_file)
    assert toc is not None
    assert toc.last_audio_track == 2
    assert toc.pregap_frames == 150
    assert toc.track_offsets == [300, 13650]
    assert toc.leadout_offset == 22650
    assert toc.has_data_track is True
    assert toc.data_track_offset == 22650


def test_parse_toc_from_whipper_log_yaml(tmp_path: Path) -> None:
    log = tmp_path / "album.log"
    log.write_text(
        """Ripper: whipper
TOC:
  1:
    Start: 00:00.00
    Length: 03:20.00
    Start sector: 0
    End sector: 14999
  2:
    Start: 03:20.00
    Length: 04:00.00
    Start sector: 15000
    End sector: 32999
  3:
    Start: 07:20.00
    Length: 01:00.00
    Start sector: 44400
    End sector: 48899
Tracks:
  1:
    Filename: 01. Track.flac
    Status: Copy OK
""",
        encoding="utf-8",
    )
    toc = parse_toc_from_whipper_log(log)
    assert toc is not None
    assert toc.track_offsets == [150, 15150]
    assert toc.leadout_offset == 33150
    assert toc.has_data_track is True
    assert toc.data_track_offset == 44550


def test_parse_whipper_track_statuses_yaml_and_classic(tmp_path: Path) -> None:
    yaml_log = tmp_path / "yaml.log"
    yaml_log.write_text(
        """Tracks:
  1:
    Filename: 01. First.flac
    Status: Copy OK
    AccurateRip v1:
      Result: Track not present in AccurateRip database
    AccurateRip v2:
      Result: Found exact match (confidence 4)
  2:
    Filename: 02. Second.flac
    Status: Copy OK
    AccurateRip:
      Result: Cannot be verified as accurate (confidence 10)
  3:
    Filename: 03. Third.flac
    Status: Copy OK
    AccurateRip:
      Result: Track not present in AccurateRip database
""",
        encoding="utf-8",
    )
    assert parse_whipper_track_statuses(yaml_log) == {
        1: "accurate",
        2: "mismatch",
        3: "no_match",
    }

    classic_log = tmp_path / "classic.log"
    classic_log.write_text(
        """Track  1
     Filename 01. First.flac
     AccurateRip   Accurately ripped (confidence 12)  [ABCD1234]
Track  2
     Filename 02. Second.flac
     AccurateRip   Track not accurately ripped (confidence 6)  [11223344]
""",
        encoding="utf-8",
    )
    assert parse_whipper_track_statuses(classic_log) == {1: "accurate", 2: "mismatch"}


def test_inspect_disc_captures_and_merges_toc(monkeypatch: pytest.MonkeyPatch) -> None:
    sample_out = (
        "Disc duration: 00:10:02.000, 2 audio tracks\n"
        "MusicBrainz disc id test_disc_id\n"
        "MusicBrainz lookup URL: https://musicbrainz.org/cdtoc/attach?id=test_disc_id&tracks=2&toc=1+2+45150+150+15150\n"
        "Matching releases:\n"
        "Artist : Test Artist\n"
        "Title : Test Album\n"
        "Release : https://musicbrainz.org/release/11111111-2222-3333-4444-555555555555\n"
    )

    class MockProc:
        def __init__(self, *a: object, **kw: object) -> None:
            import io
            self.pid = 424242
            self.returncode = 0
            self.stdout = io.StringIO(sample_out)

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    from whipit.audio.metadata import ReleaseDetails
    from whipit.ripping.pre_emphasis import PreEmphasisResult

    monkeypatch.setattr("whipit.ripping.identify.drive_has_disc", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.ripping.identify.unmount_cdda_device", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.ripping.identify.subprocess.Popen", MockProc)
    monkeypatch.setattr("whipit.net.fetch_bounded", lambda *a, **kw: b'{"releases": []}')
    monkeypatch.setattr("whipit.audio.metadata.fetch_release_details", lambda *a, **kw: ReleaseDetails())
    monkeypatch.setattr(
        "whipit.ripping.identify.detect_pre_emphasis",
        lambda *a, **kw: PreEmphasisResult(
            scan_performed=True,
            toc=DiscTOCInfo(
                first_track=1,
                last_audio_track=2,
                track_offsets=[150, 15150],
                leadout_offset=45150,
                has_data_track=True,
                data_track_offset=56550,
            ),
        ),
    )

    res = inspect_disc("/dev/sr0")
    assert res.success is True
    assert res.toc is not None
    assert res.toc.track_offsets == [150, 15150]
    assert res.toc.leadout_offset == 45150
    assert res.toc.has_data_track is True
    assert res.toc.data_track_offset == 56550


def test_extraction_service_and_workflow_persist_toc_and_mismatches(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coord = RipWorkflowCoordinator(
        device="/dev/sr0",
        generate_opus=False,
        initial_metadata=AlbumMetadata(
            artist="Test Artist",
            album="Test Album",
            musicbrainz_lookup_url=(
                "https://musicbrainz.org/cdtoc/attach?id=abc&tracks=2&toc=1+2+30150+150+15150"
            ),
        ),
    )

    class MockRipRes:
        success = True
        cancelled = False
        partial = False
        device_path = "/dev/sr0"
        effective_offset = 6
        speed = None
        elapsed_seconds = 10.0
        average_speed_x = 12.0

    class MockEngine:
        def __init__(self, *a: object, **kw: object) -> None:
            pass

        def run_extraction(self, **kw: object) -> MockRipRes:
            (coord.whipper_stage / "01.flac").write_bytes(b"fLaC01")
            (coord.whipper_stage / "02.flac").write_bytes(b"fLaC02")
            (coord.whipper_stage / "album.cue").write_text(
                'FILE "01.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n'
                'FILE "02.flac" WAVE\n  TRACK 02 AUDIO\n    INDEX 01 00:00:00\n',
                encoding="utf-8",
            )
            (coord.whipper_stage / "album.log").write_text(
                "Health status: No errors occurred\n"
                "AccurateRip summary: 1/2 had mismatches\n"
                "Tracks:\n"
                "  1:\n"
                "    Filename: 01.flac\n"
                "    Status: Copy OK\n"
                "    AccurateRip:\n"
                "      Result: Found exact match (confidence 5)\n"
                "  2:\n"
                "    Filename: 02.flac\n"
                "    Status: Copy OK\n"
                "    AccurateRip:\n"
                "      Result: Cannot be verified as accurate (confidence 5)\n",
                encoding="utf-8",
            )
            return MockRipRes()

    def mock_read_tag(f: object, t: str) -> str | None:
        if t != "TRACKNUMBER":
            return None
        return "1" if "01" in Path(str(f)).name else "2"
    monkeypatch.setattr("whipit.workflow.unmount_cdda_device", lambda *a: None)
    monkeypatch.setattr("whipit.workflow.disable_usb_autosuspend", lambda *a: None)
    monkeypatch.setattr("whipit.workflow.RippingEngine", MockEngine)
    monkeypatch.setattr("whipit.workflow.read_flac_tag", mock_read_tag)
    monkeypatch.setattr("whipit.workflow.write_flac_tags", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.remove_flac_tags", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.get_flac_duration_seconds", lambda f: 120.0)
    monkeypatch.setattr("whipit.workflow.validate_track_sequence", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.verify_release_candidate", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.compare_trees", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.flac_audio_sha256", lambda f: "sha_" + Path(f).name)
    monkeypatch.setattr("whipit.workflow.apply_replaygain", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.verify_flac_integrity", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.notify_rip_success", lambda **kw: None)

    res = coord.run_workflow()
    assert res, f"Workflow failed in state {coord.manifest.state}"
    assert coord.manifest.tracks.toc is not None
    assert coord.manifest.tracks.toc.track_offsets == [150, 15150]
    assert coord.manifest.tracks.mismatched_tracks == [2]
    assert merge_toc_info(None, coord.manifest.tracks.toc) == coord.manifest.tracks.toc
