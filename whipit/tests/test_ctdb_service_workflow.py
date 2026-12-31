from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path
from typing import List

import numpy as np
import pytest

from whipit.models import AlbumMetadata, DiscTOCInfo, JobManifest, PathLayout, DeviceInfo, WorkflowResult
from whipit.net.ctdb import CTDB_STRIDE_SAMPLES, CTDB_STRIDE_WORDS, CTDBEntry
from whipit.repair.ctdb import CD_SAMPLES_PER_FRAME, CTDB_MARGIN_SAMPLES, CTDB_MARGIN_WORDS, compute_ctdb_crc32, remux_pcm_to_flac
from whipit.repair.gf16 import compute_syndromes
from whipit.ripping.whipper import CTDBRepairEvent
from whipit.services.ctdb_service import CTDBService
from whipit.state_store import ManifestStore
from whipit.transaction import ArchiveTransactionManager
from whipit.ui.base import NullInteractionAdapter
from whipit.workflow import RipWorkflowCoordinator


def _make_ctdb_fixture(tmp_path: Path) -> tuple[DiscTOCInfo, np.ndarray, np.ndarray, CTDBEntry, Path]:
    rng = np.random.default_rng(777)
    frames_per_track = 30
    total_frames = frames_per_track * 2
    total_samples = total_frames * CD_SAMPLES_PER_FRAME
    clean_pcm = rng.integers(0, 65536, size=total_samples * 2, dtype=np.uint16)

    toc = DiscTOCInfo(first_track=1, last_audio_track=2, track_offsets=[150, 150 + frames_per_track], leadout_offset=150 + total_frames)
    win_words = (total_samples - 2 * CTDB_MARGIN_SAMPLES) * 2
    nrows = (win_words + CTDB_STRIDE_WORDS - 1) // CTDB_STRIDE_WORDS
    mat = np.zeros(nrows * CTDB_STRIDE_WORDS, dtype=np.uint16)
    mat[:win_words] = clean_pcm[CTDB_MARGIN_WORDS : CTDB_MARGIN_WORDS + win_words]
    parity_mat = compute_syndromes(mat.reshape(nrows, CTDB_STRIDE_WORDS), 8)
    parity_path = tmp_path / "entry.ctdb"
    parity_path.write_bytes(parity_mat.astype("<u2").tobytes())

    entry = CTDBEntry(
        entry_id="99",
        crc32=compute_ctdb_crc32(clean_pcm, 0),
        confidence=12,
        npar=8,
        stride=CTDB_STRIDE_SAMPLES,
        hasparity="https://p.cuetools.net/entry99.ctdb",
        syndrome=tuple(int(v) for v in parity_mat[:, 0]),
    )
    corrupted = clean_pcm.copy()
    tr2_word = frames_per_track * CD_SAMPLES_PER_FRAME * 2
    corrupted[tr2_word + 200 : tr2_word + 200 + CD_SAMPLES_PER_FRAME * 2] ^= 0x3C3C
    return toc, clean_pcm, corrupted, entry, parity_path


class _EventCapturingAdapter(NullInteractionAdapter):
    def __init__(self) -> None:
        self.events: List[object] = []

    def on_whipper_event(self, event: object) -> None:
        self.events.append(event)


def test_ctdb_service_skips_partial_and_rolls_back_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    toc = DiscTOCInfo(first_track=1, last_audio_track=2, track_offsets=[150, 15150], leadout_offset=30150)
    raw_dir = tmp_path / "raw"
    stage_dir = tmp_path / "stage"
    raw_dir.mkdir()
    stage_dir.mkdir()
    (raw_dir / "01.flac").write_bytes(b"RAW_T1")
    (raw_dir / "02.flac").write_bytes(b"RAW_T2")
    (stage_dir / "01.flac").write_bytes(b"RAW_T1")
    (stage_dir / "02.flac").write_bytes(b"RAW_T2")

    svc = CTDBService()
    res_partial = svc.attempt_repair(
        stage_flac=stage_dir,
        raw_source_dir=raw_dir,
        toc=toc,
        accuraterip_summary="1/2 had mismatches",
        missing_tracks=[2],
    )
    assert res_partial.attempted is False

    # Simulate repair failure after touching stage_dir -> must restore raw bytes
    monkeypatch.setattr("whipit.services.ctdb_service.query_ctdb_metadata", lambda *a, **kw: [
        CTDBEntry(entry_id="1", crc32=0x12345678, confidence=5, npar=8, stride=CTDB_STRIDE_SAMPLES)
    ])

    def mutating_fail(flacs, *a, **kw):
        flacs[1].write_bytes(b"CORRUPTED_BY_FAILED_REPAIR")
        from whipit.repair.ctdb import CTDBRepairOutcome
        return CTDBRepairOutcome(success=False, error_message="Too many errors")

    monkeypatch.setattr("whipit.services.ctdb_service.repair_staged_flacs", mutating_fail)
    res_fail = svc.attempt_repair(
        stage_flac=stage_dir,
        raw_source_dir=raw_dir,
        toc=toc,
        accuraterip_summary="1/2 had mismatches",
    )
    assert res_fail.attempted is True
    assert res_fail.repaired is False
    assert (stage_dir / "02.flac").read_bytes() == b"RAW_T2"


def test_workflow_ctdb_repairs_before_staged_ok_and_opus(
    temp_env: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not shutil.which("flac") or not shutil.which("metaflac"):
        pytest.skip("flac/metaflac CLI required for full end-to-end CTDB workflow test")

    toc, clean_pcm, corrupted, entry, parity_path = _make_ctdb_fixture(tmp_path)
    tr2_word = 30 * CD_SAMPLES_PER_FRAME * 2
    t1_bytes_pcm = corrupted[:tr2_word]
    t2_bytes_pcm = corrupted[tr2_word:]

    adapter = _EventCapturingAdapter()
    coord = RipWorkflowCoordinator(
        device="/dev/sr0",
        generate_opus=True,
        enable_ctdb_repair=True,
        ui=adapter,
        initial_metadata=AlbumMetadata(
            artist="Test Artist",
            album="Test Album",
            pre_emphasis_tracks=[2],
            musicbrainz_lookup_url=(
                f"https://musicbrainz.org/cdtoc/attach?id=abc&tracks=2&toc=1+2+{toc.leadout_offset}+{toc.track_offsets[0]}+{toc.track_offsets[1]}"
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
        elapsed_seconds = 5.0
        average_speed_x = 16.0

    class MockEngine:
        def __init__(self, *a: object, **kw: object) -> None:
            pass

        def run_extraction(self, **kw: object) -> MockRipRes:
            f1 = coord.whipper_stage / "01.flac"
            f2 = coord.whipper_stage / "02.flac"
            remux_pcm_to_flac(t1_bytes_pcm, f1)
            remux_pcm_to_flac(t2_bytes_pcm, f2)
            for idx, fp in enumerate((f1, f2), 1):
                subprocess.run(
                    [
                        "metaflac",
                        f"--set-tag=TRACKNUMBER={idx}",
                        f"--set-tag=TITLE=Track {idx}",
                        "--set-tag=ARTIST=Test Artist",
                        "--set-tag=ALBUM=Test Album",
                        str(fp),
                    ],
                    check=True,
                )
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

    opus_seen_inputs: list[Path] = []
    notified: list[dict[str, object]] = []

    def mock_transcode(files, src_root, dst_root, cover, **kw):
        opus_seen_inputs.extend(files)
        for f in files:
            (dst_root / (Path(f).stem + ".opus")).write_bytes(b"OggS")
        return True

    monkeypatch.setattr("whipit.workflow.unmount_cdda_device", lambda *a: None)
    monkeypatch.setattr("whipit.workflow.disable_usb_autosuspend", lambda *a: None)
    monkeypatch.setattr("whipit.workflow.RippingEngine", MockEngine)
    monkeypatch.setattr("whipit.workflow.transcode_flacs_to_opus", mock_transcode)
    monkeypatch.setattr("whipit.workflow.apply_replaygain", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.notify_rip_success", lambda **kw: notified.append(kw))
    monkeypatch.setattr("whipit.services.ctdb_service.query_ctdb_metadata", lambda *a, **kw: [entry])
    monkeypatch.setattr("whipit.services.ctdb_service.download_parity_payload", lambda *a, **kw: parity_path)

    res = coord.run_workflow()
    assert res == WorkflowResult.SUCCESS
    assert coord.manifest.verification.ctdb_checked is True
    assert coord.manifest.verification.ctdb_verified is True
    assert coord.manifest.verification.ctdb_repaired is True
    assert coord.manifest.verification.ctdb_repaired_tracks == [2]
    assert coord.manifest.verification.ctdb_sectors_fixed >= 1
    assert coord.manifest.verification.is_unverified is False
    assert len(opus_seen_inputs) == 2

    ctdb_events = [e for e in adapter.events if isinstance(e, CTDBRepairEvent)]
    assert len(ctdb_events) == 1
    assert ctdb_events[0].repaired is True
    assert ctdb_events[0].repaired_tracks == (2,)
    assert notified and notified[0]["ctdb_repaired"] is True

    final_flac_dir = coord.manifest.paths.final_flac_dir
    assert final_flac_dir is not None
    t2_final = next(p for p in final_flac_dir.glob("*.flac") if p.name.startswith("02"))
    tags = subprocess.run(["metaflac", "--export-tags-to=-", str(t2_final)], capture_output=True, text=True, check=True).stdout
    assert "CTDB_REPAIRED=1" in tags
    assert "PRE_EMPHASIS=1" in tags

    published_log = next(final_flac_dir.glob("*.log"))
    log_text = published_log.read_text(encoding="utf-8")
    assert "[WhipIt CTDB Verification & Repair]" in log_text
    assert "Status: Repaired & Verified Bit-Perfect" in log_text
    assert "Repaired Track(s): 2" in log_text
    assert "[WhipIt Metadata Staging Audit]" in log_text

    dec = subprocess.run(
        ["flac", "-d", "-s", "-f", "--endian=little", "--sign=signed", "--force-raw-format", "-c", str(t2_final)],
        capture_output=True,
        check=True,
    )
    assert np.array_equal(np.frombuffer(dec.stdout, dtype="<u2"), clean_pcm[tr2_word:])


def test_transaction_downgrade_accepts_ctdb_verified(temp_env: dict[str, Path]) -> None:
    out = temp_env["output"]
    cache = temp_env["cache"] / "whipit"
    cache.mkdir(parents=True, exist_ok=True)
    job_id = "test-ctdb-downgrade"
    existing_dir = out / "Artist - Album (FLAC)"
    existing_dir.mkdir(parents=True)
    (existing_dir / "01.flac").write_bytes(b"fLaC")
    (existing_dir / "existing.log").write_text("AccurateRip summary: All tracks accurately ripped\n", encoding="utf-8")

    manifest = JobManifest(
        job_id=job_id,
        device=DeviceInfo(path="/dev/sr0", hardware_id="TEST"),
        metadata=AlbumMetadata(artist="Artist", album="Album"),
        paths=PathLayout(
            output_root=out,
            whipper_stage=cache / f"stage_{job_id}",
            candidate_stage=out / f".whipit-stage.{job_id}",
            final_flac_dir=existing_dir,
            generate_opus=False,
        ),
    )
    manifest.verification.is_accurate = False
    manifest.verification.ctdb_verified = True
    manifest.verification.ctdb_repaired = True
    tx = ArchiveTransactionManager(manifest, ManifestStore())
    is_down, _ = tx._detect_downgrade(existing_dir)
    assert is_down is False


def test_raw_recovery_toc_and_embedded_htoa_supported_by_ctdb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from whipit.repair.ctdb import repair_staged_flacs
    from whipit.ripping.raw import RAW_WARNING_TAG
    from whipit.services.extraction_service import ExtractionService

    rng = np.random.default_rng(909)
    pregap_frames = 10
    frames_per_track = 30
    total_audio_frames = frames_per_track * 2
    total_audio_samples = total_audio_frames * CD_SAMPLES_PER_FRAME
    pregap_samples = pregap_frames * CD_SAMPLES_PER_FRAME

    htoa_pcm = np.zeros(pregap_samples * 2, dtype=np.uint16)
    clean_pcm = rng.integers(0, 65536, size=total_audio_samples * 2, dtype=np.uint16)
    toc = DiscTOCInfo(
        first_track=1,
        last_audio_track=2,
        track_offsets=[150 + pregap_frames, 150 + pregap_frames + frames_per_track],
        leadout_offset=150 + pregap_frames + total_audio_frames,
        pregap_frames=pregap_frames,
    )

    win_words = (total_audio_samples - 2 * CTDB_MARGIN_SAMPLES) * 2
    nrows = (win_words + CTDB_STRIDE_WORDS - 1) // CTDB_STRIDE_WORDS
    mat = np.zeros(nrows * CTDB_STRIDE_WORDS, dtype=np.uint16)
    mat[:win_words] = clean_pcm[CTDB_MARGIN_WORDS : CTDB_MARGIN_WORDS + win_words]
    parity_mat = compute_syndromes(mat.reshape(nrows, CTDB_STRIDE_WORDS), 8)
    parity_path = tmp_path / "htoa.ctdb"
    parity_path.write_bytes(parity_mat.astype("<u2").tobytes())

    entry = CTDBEntry(
        entry_id="htoa-1",
        crc32=compute_ctdb_crc32(clean_pcm, 0),
        confidence=6,
        npar=8,
        stride=CTDB_STRIDE_SAMPLES,
        hasparity="https://p.cuetools.net/htoa1.ctdb",
        syndrome=tuple(int(v) for v in parity_mat[:, 0]),
    )

    corrupted = clean_pcm.copy()
    t1_len_w = frames_per_track * CD_SAMPLES_PER_FRAME * 2
    corrupted[t1_len_w + 100 : t1_len_w + 100 + CD_SAMPLES_PER_FRAME * 2] ^= 0x1111

    f1 = tmp_path / "01.flac"
    f2 = tmp_path / "02.flac"
    t1_with_htoa = np.concatenate([htoa_pcm, corrupted[:t1_len_w]])
    f1.write_bytes(t1_with_htoa.astype("<u2").tobytes())
    f2.write_bytes(corrupted[t1_len_w:].astype("<u2").tobytes())

    monkeypatch.setattr(
        "whipit.repair.ctdb._decode_flac_to_stream",
        lambda p, fh, **kw: (fh.write(Path(p).read_bytes()), Path(p).stat().st_size // 4)[1],
    )
    monkeypatch.setattr(
        "whipit.repair.ctdb.remux_pcm_to_flac",
        lambda arr, out, **kw: Path(out).write_bytes(np.ascontiguousarray(arr, dtype="<u2").tobytes()),
    )

    outcome = repair_staged_flacs([f1, f2], toc, [(entry, parity_path)])
    assert outcome.success is True
    assert outcome.repaired is True
    assert outcome.repaired_tracks == [2]
    assert np.array_equal(np.frombuffer(f2.read_bytes(), dtype="<u2"), clean_pcm[t1_len_w:])

    # Verify ExtractionService extracts TOC from raw_recovery.toc without lookup URL
    raw_stage = tmp_path / "raw_stage"
    raw_stage.mkdir()
    (raw_stage / "01.flac").write_bytes(b"fLaC")
    (raw_stage / "02.flac").write_bytes(b"fLaC")
    (raw_stage / "raw_recovery.cue").write_text(
        'FILE "01.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n'
        'FILE "02.flac" WAVE\n  TRACK 02 AUDIO\n    INDEX 01 00:00:00\n',
        encoding="utf-8",
    )
    (raw_stage / "raw_recovery.log").write_text(
        "Health status: Extraction completed via raw sequential recovery\n"
        "AccurateRip summary: Unverified (Raw sector recovery)\n",
        encoding="utf-8",
    )
    (raw_stage / "raw_recovery.toc").write_text(
        'CD_DA\nTRACK AUDIO\nFILE "raw_recovery.bin" 0 00:04:00\n'
        'TRACK AUDIO\nFILE "raw_recovery.bin" 00:04:00 00:04:00\n',
        encoding="utf-8",
    )

    class RawMockRes:
        success = True
        cancelled = False
        partial = False
        device_path = "/dev/sr0"
        effective_offset = 0
        speed = 4
        elapsed_seconds = 5.0
        average_speed_x = 10.0

    class RawMockEngine:
        def __init__(self, *a: object, **kw: object) -> None:
            pass

        def run_extraction(self, **kw: object) -> RawMockRes:
            return RawMockRes()

    def _raw_read_tag(f: object, t: str) -> str | None:
        if t == "TRACKNUMBER":
            return "1" if "01" in Path(str(f)).name else "2"
        if t == "WARNING":
            return RAW_WARNING_TAG
        return None

    monkeypatch.setattr("whipit.workflow.RippingEngine", RawMockEngine)
    monkeypatch.setattr("whipit.workflow.read_flac_tag", _raw_read_tag)
    monkeypatch.setattr("whipit.workflow.get_flac_duration_seconds", lambda f: 4.0)
    monkeypatch.setattr("whipit.workflow.validate_track_sequence", lambda *a, **kw: (True, []))

    import threading
    res = ExtractionService().extract_and_validate(
        device_path="/dev/sr0",
        speed=4,
        effective_offset=0,
        release_id=None,
        whipper_stage=raw_stage,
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
    assert res.toc is not None
    assert res.toc.track_offsets == [150, 450]
    assert res.toc.leadout_offset == 750


def test_ctdb_service_structured_audit_logging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from whipit.repair.ctdb import CTDBRepairOutcome

    toc = DiscTOCInfo(first_track=1, last_audio_track=2, track_offsets=[150, 15150], leadout_offset=30150)
    raw_dir = tmp_path / "raw"
    stage_dir = tmp_path / "stage"
    raw_dir.mkdir()
    stage_dir.mkdir()
    t1 = stage_dir / "01.flac"
    t2 = stage_dir / "02.flac"
    for fp in (raw_dir / "01.flac", raw_dir / "02.flac", t1, t2):
        fp.write_bytes(b"fLaC")

    entries = [
        CTDBEntry(entry_id="hi", crc32=0xA509110C, confidence=7, npar=8, stride=CTDB_STRIDE_SAMPLES),
        CTDBEntry(entry_id="lo", crc32=0xDEADBEEF, confidence=1, npar=8, stride=CTDB_STRIDE_SAMPLES),
    ]
    monkeypatch.setattr("whipit.services.ctdb_service.query_ctdb_metadata", lambda *a, **kw: entries)
    monkeypatch.setattr("whipit.services.ctdb_service.read_flac_tag", lambda *a, **kw: None)
    monkeypatch.setattr("whipit.services.ctdb_service.write_flac_tags", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.services.ctdb_service.verify_flac_integrity", lambda *a, **kw: True)
    monkeypatch.setattr(
        "whipit.services.ctdb_service.repair_staged_flacs",
        lambda *a, **kw: CTDBRepairOutcome(
            success=True,
            verified=True,
            repaired=False,
            matched_offset=0,
            confidence=7,
            matched_crc32=0xA509110C,
        ),
    )

    svc = CTDBService()
    with caplog.at_level(logging.INFO):
        res_ok = svc.attempt_repair(
            stage_flac=stage_dir,
            raw_source_dir=raw_dir,
            toc=toc,
            accuraterip_summary="Not present in database",
        )
    assert res_ok.verified is True
    assert res_ok.repaired is False
    assert "Found 2 entry/entries (high_confidence=1)" in caplog.text
    assert "Verification Result: BIT-PERFECT" in caplog.text
    assert "DB match CRC32=A509110C" in caplog.text
    assert "repaired=False" in caplog.text
    assert "sectors_fixed=0" in caplog.text

    monkeypatch.setattr(
        "whipit.services.ctdb_service.repair_staged_flacs",
        lambda *a, **kw: CTDBRepairOutcome(
            success=True,
            verified=True,
            repaired=True,
            matched_offset=6,
            sectors_fixed=14,
            samples_fixed=42,
            repaired_tracks=[2],
            modified_files=[t2],
            confidence=9,
            matched_crc32=0xA509110C,
            post_repair_crc32=0xA509110C,
        ),
    )
    caplog.clear()
    with caplog.at_level(logging.INFO):
        res_rep = svc.attempt_repair(
            stage_flac=stage_dir,
            raw_source_dir=raw_dir,
            toc=toc,
            accuraterip_summary="1/2 had mismatches",
            mismatched_tracks=[2],
        )
    assert res_rep.verified is True
    assert res_rep.repaired is True
    assert "Sector Repair Required" in caplog.text
    assert "repaired=True" in caplog.text
    assert "sectors_fixed=14" in caplog.text
    assert "post_repair_crc32=A509110C" in caplog.text
    assert "confidence=9" in caplog.text
