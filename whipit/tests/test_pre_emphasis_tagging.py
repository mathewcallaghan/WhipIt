"""Integration tests for pre-emphasis extraction cross-check, per-track tagging, CUE sync, and recovery."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from whipit.config import get_cache_dir
from whipit.models import AlbumMetadata, DeviceInfo, JobManifest, PathLayout, TransactionJournal
from whipit.recovery import RecoveryCoordinator
from whipit.ripping.engine import ExtractionResult
from whipit.ripping.identify import DiscInspectionResult
from whipit.services.extraction_service import ExtractionService
from whipit.services.stage_metadata_service import StageMetadataService
from whipit.state_store import ManifestStore
from whipit.ui.base import NullInteractionAdapter


def test_extraction_service_discovers_merges_and_ignores_pre_emphasis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. resolve_release_identification prompts when newly discovering pre-emphasis
    prompts: list[tuple[list[int], str | None]] = []

    class PromptAdapter(NullInteractionAdapter):
        def is_interactive(self) -> bool:
            return True

        def prompt_select_release(self, releases):
            return releases[0].mbid

        def prompt_pre_emphasis(self, tracks, source=None):
            prompts.append((tracks, source))
            return False  # User ignores flag

    monkeypatch.setattr(
        "whipit.ripping.identify.inspect_disc",
        lambda *a, **kw: DiscInspectionResult(
            success=False,
            tracks_count=2,
            has_pre_emphasis=True,
            pre_emphasis_tracks=[2],
            pre_emphasis_source="Disc TOC / Subcode",
        ),
    )

    ok, _rid, resolved_meta = ExtractionService().resolve_release_identification(
        device_path="/dev/sr0",
        release_id=None,
        current_metadata=AlbumMetadata(),
        unknown_disc=False,
        ui=PromptAdapter(),
        cancel_event=threading.Event(),
    )
    assert ok is True
    assert prompts == [([2], "Disc TOC / Subcode")]
    assert resolved_meta.pre_emphasis_ignored is True
    assert resolved_meta.pre_emphasis_tracks == []

    # 2. extract_and_validate merges .cue and .log flags when not ignored
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "01.flac").touch()
    (stage / "02.flac").touch()
    (stage / "test.cue").write_text(
        'FILE "01.flac" WAVE\n  TRACK 01 AUDIO\n    FLAGS PRE\n    INDEX 01 00:00:00\n'
        'FILE "02.flac" WAVE\n  TRACK 02 AUDIO\n    INDEX 01 00:00:00\n',
        encoding="utf-8",
    )
    (stage / "test.log").write_text(
        "Tracks:\n  02:\n    Pre-emphasis: Yes\n"
        "Health status: No errors occurred\nAccurateRip summary: All tracks accurately ripped\n",
        encoding="utf-8",
    )

    class FakeEngine:
        def __init__(self, *a, **kw) -> None:
            pass

        def run_extraction(self, **kw) -> ExtractionResult:
            return ExtractionResult(success=True, partial=False, device_path="/dev/sr0", effective_offset=6, speed=None)

    monkeypatch.setattr("whipit.workflow.RippingEngine", FakeEngine)
    monkeypatch.setattr(
        "whipit.workflow.read_flac_tag",
        lambda f, tag: ("1" if "01" in f.name else "2") if tag == "TRACKNUMBER" else "Test",
    )
    monkeypatch.setattr("whipit.workflow.validate_track_sequence", lambda *a, **kw: (True, []))

    post_prompts: list[tuple[list[int], str | None]] = []

    class AcceptPostAdapter(NullInteractionAdapter):
        def prompt_pre_emphasis(self, tracks, source=None):
            post_prompts.append((tracks, source))
            return True

    res = ExtractionService().extract_and_validate(
        device_path="/dev/sr0",
        speed=None,
        effective_offset=6,
        release_id=None,
        whipper_stage=stage,
        cache_dir=tmp_path,
        full_log_path=None,
        auto_eject=False,
        keep_going=False,
        unknown_disc=False,
        current_metadata=AlbumMetadata(),
        ui=AcceptPostAdapter(),
        cancel_event=threading.Event(),
    )
    assert res.success is True
    assert post_prompts == [([1, 2], "CUE & Rip Log")]
    assert res.metadata.pre_emphasis_tracks == [1, 2]
    assert res.metadata.pre_emphasis_ignored is False

    # 3. pre_emphasis_ignored=True suppresses .cue/.log flags without re-prompting
    post_prompts.clear()
    res_ignored = ExtractionService().extract_and_validate(
        device_path="/dev/sr0",
        speed=None,
        effective_offset=6,
        release_id=None,
        whipper_stage=stage,
        cache_dir=tmp_path,
        full_log_path=None,
        auto_eject=False,
        keep_going=False,
        unknown_disc=False,
        current_metadata=resolved_meta,
        ui=AcceptPostAdapter(),
        cancel_event=threading.Event(),
    )
    assert post_prompts == []
    assert res_ignored.metadata.pre_emphasis_tracks == []
    assert res_ignored.metadata.pre_emphasis_ignored is True


def test_stage_metadata_tags_flagged_tracks_only_and_syncs_multifile_cue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content_dir = tmp_path / "whipper"
    content_dir.mkdir()
    t1 = content_dir / "01.flac"
    t2 = content_dir / "02.flac"
    t1.write_bytes(b"FLAC1")
    t2.write_bytes(b"FLAC2")
    cue = content_dir / "album.cue"
    cue.write_text(
        'FILE "01.flac" WAVE\n'
        "  TRACK 01 AUDIO\n"
        "    FLAGS DCP\n"
        "    INDEX 01 00:00:00\n"
        'FILE "02.flac" WAVE\n'
        "  TRACK 02 AUDIO\n"
        "    INDEX 01 00:00:00\n",
        encoding="utf-8",
    )

    tag_store = {
        "01.flac": {"TRACKNUMBER": "1", "ARTIST": "Daft Punk", "ALBUMARTIST": "Various Artists", "ALBUM": "Mix", "TITLE": "One"},
        "02.flac": {"TRACKNUMBER": "2", "ARTIST": "Justice", "ALBUMARTIST": "Various Artists", "ALBUM": "Mix", "TITLE": "Two"},
    }
    written: dict[str, dict[str, str]] = {}

    monkeypatch.setattr("whipit.workflow.verify_release_candidate", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.compare_trees", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.flac_audio_sha256", lambda p: "hash")
    monkeypatch.setattr("whipit.workflow.read_flac_tag", lambda f, tag: tag_store.get(f.name, {}).get(tag.upper()))
    monkeypatch.setattr(
        "whipit.workflow.write_flac_tags",
        lambda f, tags: (written.setdefault(f.name, {}).update(tags), True)[1],
    )

    meta = AlbumMetadata(
        artist="Various Artists",
        album="Mix",
        pre_emphasis_tracks=[1],
        pre_emphasis_ignored=False,
    )
    cand_stage = tmp_path / "cand"
    res = StageMetadataService().stage_candidate(
        content_dir=content_dir,
        candidate_stage=cand_stage,
        candidate_stage_opus=None,
        generate_opus=False,
        expected_tracks=2,
        flac_files=[t1, t2],
        is_partial=False,
        metadata=meta,
        raw_tag_artist="Various Artists",
        raw_tag_album="Mix",
        user_art=None,
        ui=NullInteractionAdapter(),
    )
    assert res.success is True
    assert written["01.flac"].get("PRE_EMPHASIS") == "1"
    assert "PRE_EMPHASIS" not in written["02.flac"]
    assert "ARTIST" not in written["01.flac"]
    assert "ARTIST" not in written["02.flac"]

    cue_text = (cand_stage / "flac" / "album.cue").read_text(encoding="utf-8")
    assert "FLAGS DCP PRE" in cue_text
    assert cue_text.count("PRE") == 1


def test_stage_metadata_ignore_removes_pre_emphasis_tag_and_strips_cue_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content_dir = tmp_path / "whipper_ign"
    content_dir.mkdir()
    t1 = content_dir / "01.flac"
    t2 = content_dir / "02.flac"
    t1.write_bytes(b"FLAC1")
    t2.write_bytes(b"FLAC2")
    cue = content_dir / "album.cue"
    cue.write_text(
        'FILE "01.flac" WAVE\n'
        "  TRACK 01 AUDIO\n"
        "    FLAGS DCP PRE\n"
        "    INDEX 01 00:00:00\n"
        'FILE "02.flac" WAVE\n'
        "  TRACK 02 AUDIO\n"
        "    FLAGS PRE\n"
        "    INDEX 01 00:00:00\n",
        encoding="utf-8",
    )

    tag_store = {
        "01.flac": {"TRACKNUMBER": "1", "ARTIST": "Artist", "ALBUMARTIST": "Artist", "ALBUM": "Album", "PRE_EMPHASIS": "1"},
        "02.flac": {"TRACKNUMBER": "2", "ARTIST": "Artist", "ALBUMARTIST": "Artist", "ALBUM": "Album", "PRE_EMPHASIS": "1"},
    }
    removed: dict[str, list[str]] = {}

    monkeypatch.setattr("whipit.workflow.verify_release_candidate", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.compare_trees", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.flac_audio_sha256", lambda p: "hash")
    monkeypatch.setattr("whipit.workflow.read_flac_tag", lambda f, tag: tag_store.get(f.name, {}).get(tag.upper()))
    monkeypatch.setattr("whipit.workflow.write_flac_tags", lambda f, tags: True)
    monkeypatch.setattr(
        "whipit.workflow.remove_flac_tags",
        lambda f, keys: (removed.setdefault(f.name, []).extend(keys), True)[1],
    )

    cand_stage = tmp_path / "cand_ign"
    res = StageMetadataService().stage_candidate(
        content_dir=content_dir,
        candidate_stage=cand_stage,
        candidate_stage_opus=None,
        generate_opus=False,
        expected_tracks=2,
        flac_files=[t1, t2],
        is_partial=False,
        metadata=AlbumMetadata(artist="Artist", album="Album", pre_emphasis_ignored=True),
        raw_tag_artist="Artist",
        raw_tag_album="Album",
        user_art=None,
        ui=NullInteractionAdapter(),
    )
    assert res.success is True
    assert "PRE_EMPHASIS" in removed["01.flac"]
    assert "PRE_EMPHASIS" in removed["02.flac"]

    cue_text = (cand_stage / "flac" / "album.cue").read_text(encoding="utf-8")
    assert "FLAGS DCP" in cue_text
    assert "PRE" not in cue_text


def test_recovery_resume_publication_applies_pre_emphasis_from_cache(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ManifestStore()
    out = temp_env["output"]
    cache = get_cache_dir()
    job_id = "test-resume-pre-emphasis"

    manifest = JobManifest(
        job_id=job_id,
        device=DeviceInfo(path="/dev/sr0", hardware_id="TEST_DRIVE"),
        metadata=AlbumMetadata(
            artist="Artist",
            album="Early CD",
            pre_emphasis_tracks=[1],
        ),
        paths=PathLayout(
            output_root=out,
            generate_opus=False,
            whipper_stage=cache / f"stage_{job_id}",
            candidate_stage=out / f".whipit-stage.{job_id}",
            final_flac_dir=out / "Artist - Early CD",
        ),
        transaction=TransactionJournal(),
    )
    cache_disc = manifest.paths.whipper_stage / "disc"
    cache_disc.mkdir(parents=True, exist_ok=True)
    (cache_disc / "01.flac").write_bytes(b"FLAC1")
    store.save(manifest)

    disk_tags = {"TRACKNUMBER": "1", "TITLE": "Track One", "ARTIST": "Artist", "ALBUMARTIST": "Artist", "ALBUM": "Early CD"}
    monkeypatch.setattr("whipit.recovery.read_flac_tag", lambda f, tag: disk_tags.get(tag.upper()))
    monkeypatch.setattr("whipit.workflow.read_flac_tag", lambda f, tag: disk_tags.get(tag.upper()))
    monkeypatch.setattr(
        "whipit.workflow.write_flac_tags",
        lambda f, tags: (disk_tags.update({k.upper(): str(v) for k, v in tags.items()}), True)[1],
    )
    monkeypatch.setattr("whipit.recovery.flac_audio_sha256", lambda path: "mock_hash")
    monkeypatch.setattr("whipit.recovery.verify_release_candidate", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.recovery.apply_replaygain", lambda d, ext: True)
    monkeypatch.setattr("whipit.recovery.verify_flac_integrity", lambda files: True)
    monkeypatch.setattr("whipit.recovery.notify_rip_success", lambda **kw: None)

    ok, actions = RecoveryCoordinator(store).resume_publication(job_id)
    assert ok is True, actions
    assert disk_tags.get("PRE_EMPHASIS") == "1"
