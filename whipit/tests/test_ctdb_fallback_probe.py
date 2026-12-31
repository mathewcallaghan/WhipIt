from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from whipit.models import AlbumMetadata, DiscTOCInfo, WorkflowResult
from whipit.net.ctdb import CTDB_STRIDE_WORDS, CTDBEntry
from whipit.repair.ctdb import (
    CD_SAMPLES_PER_FRAME,
    CTDB_MARGIN_SAMPLES,
    CTDB_MARGIN_WORDS,
    _PROBE_COLS,
    _attempt_repair_with_entry_at_offset,
    compute_ctdb_crc32,
    find_offset_candidates,
)
from whipit.repair.gf16 import compute_syndromes
from whipit.services.ctdb_service import CTDBServiceResult
from whipit.workflow import RipWorkflowCoordinator


def _build_synthetic_disc(offset_samples: int = 0, npar: int = 8) -> tuple[np.ndarray, CTDBEntry, np.ndarray]:
    rng = np.random.default_rng(4242)
    frames_per_track = 60
    total_frames = frames_per_track * 2
    total_samples = total_frames * CD_SAMPLES_PER_FRAME
    pcm = rng.integers(0, 65536, size=total_samples * 2, dtype=np.uint16)

    win_start = CTDB_MARGIN_WORDS + offset_samples * 2
    win_words = (total_samples - 2 * CTDB_MARGIN_SAMPLES - total_samples % CTDB_MARGIN_SAMPLES) * 2
    nrows = (win_words + CTDB_STRIDE_WORDS - 1) // CTDB_STRIDE_WORDS
    mat = np.zeros(nrows * CTDB_STRIDE_WORDS, dtype=np.uint16)
    mat[:win_words] = pcm[win_start : win_start + win_words]
    parity_mat = compute_syndromes(mat.reshape(nrows, CTDB_STRIDE_WORDS), npar)
    crc = compute_ctdb_crc32(pcm, offset_samples=offset_samples)
    entry = CTDBEntry(
        entry_id="test-probe",
        crc32=crc,
        confidence=10,
        npar=npar,
        stride=CTDB_MARGIN_SAMPLES,
        syndrome=tuple(int(x) for x in parity_mat[:, 0]),
    )
    return pcm, entry, parity_mat


def test_find_offset_candidates_recovers_from_single_surviving_probe_column() -> None:
    clean_pcm, entry, parity_mat = _build_synthetic_disc(offset_samples=-6, npar=8)
    damaged = clean_pcm.copy()
    # Corrupt 7 of 8 probe columns so only column 11000 survives
    for col in _PROBE_COLS[:-1]:
        idx = CTDB_MARGIN_WORDS + (-6) * 2 + col
        damaged[idx] ^= np.uint16(0x5A5A)

    candidates = find_offset_candidates(damaged, entry, parity_matrix=parity_mat)
    assert -6 in candidates


def test_attempt_repair_fast_rejects_bad_offset_before_full_syndrome_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean_pcm, entry, parity_mat = _build_synthetic_disc(offset_samples=0, npar=8)
    shifted = np.roll(clean_pcm, 200)  # +100 samples off -> uncorrectable everywhere

    seen_shapes: list[tuple[int, int]] = []
    import whipit.repair.ctdb as ctdb_mod

    orig_compute = ctdb_mod.compute_syndromes

    def spy_compute(mat: np.ndarray, npar: int, **kw: object) -> np.ndarray:
        seen_shapes.append(mat.shape)
        return orig_compute(mat, npar, **kw)

    monkeypatch.setattr(ctdb_mod, "compute_syndromes", spy_compute)

    outcome = _attempt_repair_with_entry_at_offset(
        shifted,
        entry,
        parity_mat,
        offset_samples=0,
        track_spans=[(1, tmp_path / "01.flac", 0, len(shifted) // 2)],
    )
    assert outcome is not None
    assert outcome.success is False
    assert "exceeds CTDB parity correction limit" in (outcome.error_message or "")
    # Only the 8-column probe matrix was evaluated; the full 11760-column matrix was skipped
    assert len(seen_shapes) == 1
    assert seen_shapes[0][1] == len(_PROBE_COLS)


def test_workflow_raw_fallback_passes_negative_and_positive_drive_offset(
    temp_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from whipit.ripping.engine import ExtractionResult

    coord = RipWorkflowCoordinator(
        device="/dev/sr0",
        manual_offset=6,
        generate_opus=False,
        initial_metadata=AlbumMetadata(artist="Artist", album="Album"),
        enable_ctdb_repair=True,
    )
    coord.whipper_stage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("whipit.workflow.unmount_cdda_device", lambda dev: None)

    toc = DiscTOCInfo(first_track=1, last_audio_track=1, track_offsets=[150], leadout_offset=15150)

    class RawMockEngine:
        def run_extraction(self, **kw: object) -> ExtractionResult:
            (coord.whipper_stage / "01.flac").write_bytes(b"RAW_FLAC")
            (coord.whipper_stage / "raw_recovery.cue").write_text(
                'FILE "01.flac" WAVE\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n',
                encoding="utf-8",
            )
            (coord.whipper_stage / "raw_recovery.log").write_text(
                "Health status: Extraction completed via raw sector recovery (unverified)\n"
                "AccurateRip summary: Unverified (Raw sector recovery)\n"
                "Filename: 01.flac\n"
                "Status: Not verified\n",
                encoding="utf-8",
            )
            return ExtractionResult(
                success=True,
                partial=False,
                device_path="/dev/sr0",
                effective_offset=6,
                speed=4,
                raw_fallback=True,
            )

    seen_fb_offsets: list[list[int]] = []

    def spy_attempt_repair(*a: object, **kw: object) -> CTDBServiceResult:
        seen_fb_offsets.append(list(kw.get("fallback_offsets") or ()))
        return CTDBServiceResult(attempted=True, verified=False, repaired=False)

    monkeypatch.setattr("whipit.workflow.RippingEngine", lambda **kw: RawMockEngine())
    monkeypatch.setattr(coord.ctdb_service, "attempt_repair", spy_attempt_repair)
    monkeypatch.setattr("whipit.services.extraction_service.ri_reports.merge_toc_info", lambda *a, **kw: toc)
    monkeypatch.setattr("whipit.workflow.validate_track_sequence", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.verify_release_candidate", lambda *a, **kw: (True, []))
    monkeypatch.setattr("whipit.workflow.compare_trees", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.flac_audio_sha256", lambda p: "sha1")
    monkeypatch.setattr("whipit.workflow.verify_flac_integrity", lambda files: True)
    monkeypatch.setattr("whipit.workflow.apply_replaygain", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.read_flac_tag", lambda f, t: "1" if t == "TRACKNUMBER" else None)
    monkeypatch.setattr("whipit.workflow.write_flac_tags", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.remove_flac_tags", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.workflow.get_flac_duration_seconds", lambda f: 10.0)
    monkeypatch.setattr("whipit.workflow.notify_rip_success", lambda **kw: None)

    res = coord.run_workflow()
    assert res == WorkflowResult.SUCCESS
    assert seen_fb_offsets == [[0, -6, 6]]
