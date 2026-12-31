from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path
from typing import Tuple

import zlib

import numpy as np
import pytest

from whipit.models import DiscTOCInfo
from whipit.net.ctdb import CTDB_STRIDE_SAMPLES, CTDB_STRIDE_WORDS, CTDBEntry
from whipit.repair.ctdb import (
    CD_SAMPLES_PER_FRAME,
    CTDB_MARGIN_SAMPLES,
    CTDB_MARGIN_WORDS,
    compute_ctdb_crc32,
    find_offset_candidates,
    remux_pcm_to_flac,
    repair_staged_flacs,
)
from whipit.repair.gf16 import compute_syndromes, decode_column, encode_column_syndromes
from whipit.ripping.raw import CD_FRAME_BYTES, RawSectorExtractor, RawTrackSlice
from whipit.services.ctdb_service import _build_fallback_offsets


def _build_synthetic_disc(
    num_tracks: int = 2,
    frames_per_track: int = 25,
    npar: int = 8,
    offset_samples: int = 0,
) -> Tuple[DiscTOCInfo, np.ndarray, CTDBEntry, np.ndarray]:
    """Creates a synthetic PCM disc, TOC, and ground-truth CTDB parity matrix at offset_samples."""
    rng = np.random.default_rng(12345)
    total_frames = num_tracks * frames_per_track
    total_samples = total_frames * CD_SAMPLES_PER_FRAME
    pcm = rng.integers(0, 65536, size=total_samples * 2, dtype=np.uint16)

    offsets = [150 + i * frames_per_track * CD_SAMPLES_PER_FRAME // CD_SAMPLES_PER_FRAME for i in range(num_tracks)]
    toc = DiscTOCInfo(
        first_track=1,
        last_audio_track=num_tracks,
        track_offsets=offsets,
        leadout_offset=150 + total_frames,
    )

    win_start = CTDB_MARGIN_WORDS + offset_samples * 2
    win_words = (total_samples - 2 * CTDB_MARGIN_SAMPLES - total_samples % CTDB_MARGIN_SAMPLES) * 2
    nrows = (win_words + CTDB_STRIDE_WORDS - 1) // CTDB_STRIDE_WORDS
    mat = np.zeros(nrows * CTDB_STRIDE_WORDS, dtype=np.uint16)
    mat[:win_words] = pcm[win_start : win_start + win_words]
    mat = mat.reshape(nrows, CTDB_STRIDE_WORDS)

    parity_mat = compute_syndromes(mat, npar)
    crc = compute_ctdb_crc32(pcm, offset_samples=offset_samples)
    entry = CTDBEntry(
        entry_id="test-entry",
        crc32=crc,
        confidence=10,
        npar=npar,
        stride=CTDB_STRIDE_SAMPLES,
        hasparity="https://p.cuetools.net/test.ctdb",
        syndrome=tuple(int(v) for v in parity_mat[:, 0]),
    )
    return toc, pcm, entry, parity_mat


def test_gf16_encode_and_decode_column_errors() -> None:
    col = [100, 2000, 54321, 0, 777, 12345, 65535, 42, 9999, 31415]
    ref_syn = encode_column_syndromes(col, npar=8)

    corrupted = list(col)
    corrupted[1] ^= 0x1234
    corrupted[4] ^= 0xABCD
    corrupted[7] ^= 0x00FF
    corrupted[9] ^= 0x8001

    bad_syn = encode_column_syndromes(corrupted, npar=8)
    diff = [a ^ b for a, b in zip(bad_syn, ref_syn)]
    ok, fixes = decode_column(diff, nrows=len(col), npar=8)
    assert ok is True
    for row_idx, mask in fixes:
        corrupted[row_idx] ^= mask
    assert corrupted == col

    # Over-capacity (5 errors with npar=8, max=4) must fail cleanly
    too_many = list(col)
    for idx in (0, 2, 4, 6, 8):
        too_many[idx] ^= 0x5555
    over_syn = encode_column_syndromes(too_many, npar=8)
    ok_over, _ = decode_column([a ^ b for a, b in zip(over_syn, ref_syn)], nrows=len(col), npar=8)
    assert ok_over is False


@pytest.mark.parametrize("shift_samples", [0, 300, -300, 5879, -5879])
def test_incremental_offset_sweep_matches_ground_truth(shift_samples: int) -> None:
    _, pcm, entry, parity_mat = _build_synthetic_disc(
        num_tracks=2,
        frames_per_track=30,
        npar=8,
        offset_samples=shift_samples,
    )
    # Inject a small burst error into column 0 as well when shift_samples == 300 to test probe fallback
    if shift_samples == 300:
        pcm[CTDB_MARGIN_WORDS + 300 * 2] ^= 0xFFFF

    candidates = find_offset_candidates(pcm, entry, parity_matrix=parity_mat)
    assert shift_samples in candidates


def test_repair_staged_flacs_end_to_end_real_or_mock_flac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    toc, clean_pcm, entry, parity_mat = _build_synthetic_disc(
        num_tracks=2,
        frames_per_track=40,
        npar=16,
        offset_samples=150,
    )
    parity_path = tmp_path / "test.ctdb"
    parity_path.write_bytes(parity_mat.astype("<u2").tobytes())

    corrupted = clean_pcm.copy()
    # Corrupt 3 full CD sectors (rows across track 2) + 1 sector on column 0
    tr2_start_word = 40 * CD_SAMPLES_PER_FRAME * 2
    for sec_off in (0, 10, 20):
        s_w = tr2_start_word + sec_off * CD_SAMPLES_PER_FRAME * 2
        corrupted[s_w : s_w + CD_SAMPLES_PER_FRAME * 2] ^= 0x5A5A

    assert compute_ctdb_crc32(corrupted, offset_samples=150) != entry.crc32

    t1_words = corrupted[:tr2_start_word]
    t2_words = corrupted[tr2_start_word:]
    flac1 = tmp_path / "01.flac"
    flac2 = tmp_path / "02.flac"

    has_flac = bool(shutil.which("flac"))
    if has_flac:
        remux_pcm_to_flac(t1_words, flac1)
        remux_pcm_to_flac(t2_words, flac2)
    else:
        flac1.write_bytes(t1_words.astype("<u2").tobytes())
        flac2.write_bytes(t2_words.astype("<u2").tobytes())
        monkeypatch.setattr(
            "whipit.repair.ctdb._decode_flac_to_stream",
            lambda p, fh, **kw: (fh.write(Path(p).read_bytes()), Path(p).stat().st_size // 4)[1],
        )
        monkeypatch.setattr(
            "whipit.repair.ctdb.remux_pcm_to_flac",
            lambda arr, out, **kw: Path(out).write_bytes(np.ascontiguousarray(arr, dtype="<u2").tobytes()),
        )

    outcome = repair_staged_flacs([flac1, flac2], toc, [(entry, parity_path)])
    assert outcome.success is True
    assert outcome.verified is True
    assert outcome.repaired is True
    assert outcome.matched_offset == 150
    assert outcome.repaired_tracks == [2]
    assert outcome.sectors_fixed >= 3
    assert outcome.modified_files == [flac2]

    # Verify track 2 decoded bytes now match clean_pcm bit-for-bit
    if has_flac:
        dec = subprocess.run(
            ["flac", "-d", "-s", "-f", "--endian=little", "--sign=signed", "--force-raw-format", "-c", str(flac2)],
            capture_output=True,
            check=True,
        )
        repaired_t2 = np.frombuffer(dec.stdout, dtype="<u2")
    else:
        repaired_t2 = np.frombuffer(flac2.read_bytes(), dtype="<u2")
    assert np.array_equal(repaired_t2, clean_pcm[tr2_start_word:])


def test_repair_staged_flacs_rejects_unrepairable_and_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toc, clean_pcm, entry, parity_mat = _build_synthetic_disc(
        num_tracks=2,
        frames_per_track=100,
        npar=8,
        offset_samples=0,
    )
    parity_path = tmp_path / "test.ctdb"
    parity_path.write_bytes(parity_mat.astype("<u2").tobytes())

    # Corrupt 6 rows in column 0 (exceeds npar=8 max 4 errors)
    over = clean_pcm.copy()
    for row_idx in range(6):
        w_idx = CTDB_MARGIN_WORDS + row_idx * CTDB_STRIDE_WORDS + 10
        over[w_idx] ^= 0xFFFF

    tr2_start_word = 100 * CD_SAMPLES_PER_FRAME * 2
    flac1 = tmp_path / "01.flac"
    flac2 = tmp_path / "02.flac"
    flac1.write_bytes(over[:tr2_start_word].astype("<u2").tobytes())
    flac2.write_bytes(over[tr2_start_word:].astype("<u2").tobytes())

    monkeypatch.setattr(
        "whipit.repair.ctdb._decode_flac_to_stream",
        lambda p, fh, **kw: (fh.write(Path(p).read_bytes()), Path(p).stat().st_size // 4)[1],
    )
    remux_calls: list[Path] = []
    monkeypatch.setattr(
        "whipit.repair.ctdb.remux_pcm_to_flac",
        lambda arr, out, **kw: remux_calls.append(Path(out)),
    )

    outcome = repair_staged_flacs([flac1, flac2], toc, [(entry, parity_path)])
    assert outcome.success is False
    assert outcome.repaired is False
    assert remux_calls == []

    cancel_evt = threading.Event()
    cancel_evt.set()
    cancelled = repair_staged_flacs([flac1, flac2], toc, [(entry, parity_path)], cancel_event=cancel_evt)
    assert cancelled.success is False
    assert "Cancelled" in (cancelled.error_message or "")


def test_window_and_syndrome_convention_match_cuetools() -> None:
    # 1003 frames is not a whole number of strides, so the tail is longer than 5880 samples.
    total = 1003 * CD_SAMPLES_PER_FRAME
    pcm = np.random.default_rng(1).integers(0, 65536, total * 2, dtype=np.uint16)
    tail_words = CTDB_STRIDE_WORDS + (total * 2) % CTDB_STRIDE_WORDS
    assert compute_ctdb_crc32(pcm) == zlib.crc32(pcm[CTDB_STRIDE_WORDS : total * 2 - tail_words].tobytes())
    # Golden syndromes from a port of the CUETools LFSR encoder + Parity2Syndrome.
    col = np.random.default_rng(1).integers(0, 65536, 40).astype(np.uint16)
    assert encode_column_syndromes(col, npar=8) == (2644, 46426, 5424, 35739, 44712, 38827, 27205, 41347)


def test_burst_error_and_scattered_probe_offset_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    toc, clean_pcm, entry, parity_mat = _build_synthetic_disc(
        num_tracks=2,
        frames_per_track=40,
        offset_samples=300,
        npar=8,
    )
    parity_path = tmp_path / "burst.ctdb"
    parity_path.write_bytes(parity_mat.astype("<u2").tobytes())

    # 1. Scattered errors hitting 5 of 8 probe columns still synchronize via find_offset_candidates.
    scattered = clean_pcm.copy()
    for pcol in (0, 1234, 2900, 4567, 6111):
        w_idx = CTDB_MARGIN_WORDS + 300 * 2 + CTDB_STRIDE_WORDS + pcol
        scattered[w_idx] ^= np.uint16(0x5555)
    assert 300 in find_offset_candidates(scattered, entry, parity_matrix=parity_mat)

    # 2. A full-stride burst scratch hits all 8 probe columns; fallback_offsets recovers bit-perfectly.
    burst = clean_pcm.copy()
    burst_start = CTDB_MARGIN_WORDS + 300 * 2 + CTDB_STRIDE_WORDS
    burst[burst_start : burst_start + CTDB_STRIDE_WORDS] ^= np.uint16(0x1234)
    assert find_offset_candidates(burst, entry, parity_matrix=parity_mat) == []

    tr2_start_word = 40 * CD_SAMPLES_PER_FRAME * 2
    t1_words = burst[:tr2_start_word]
    t2_words = burst[tr2_start_word:]
    flac1 = tmp_path / "01.flac"
    flac2 = tmp_path / "02.flac"
    flac1.write_bytes(t1_words.astype("<u2").tobytes())
    flac2.write_bytes(t2_words.astype("<u2").tobytes())

    def fake_decode(path: Path, out_fh: object, **kw: object) -> int:
        raw = path.read_bytes()
        out_fh.write(raw)  # type: ignore[attr-defined]
        return len(raw) // 4

    def fake_remux(words: np.ndarray, out_path: Path, **kw: object) -> None:
        out_path.write_bytes(words.astype("<u2").tobytes())

    monkeypatch.setattr("whipit.repair.ctdb._decode_flac_to_stream", fake_decode)
    monkeypatch.setattr("whipit.repair.ctdb.remux_pcm_to_flac", fake_remux)

    fail_no_fb = repair_staged_flacs([flac1, flac2], toc, [(entry, parity_path)])
    assert fail_no_fb.success is False
    assert "synchronize sample offset" in (fail_no_fb.error_message or "")

    outcome = repair_staged_flacs([flac1, flac2], toc, [(entry, parity_path)], fallback_offsets=[0, 300])
    assert outcome.success is True
    assert outcome.repaired is True
    assert outcome.matched_offset == 300
    repaired_pcm = np.concatenate([
        np.frombuffer(flac1.read_bytes(), dtype="<u2"),
        np.frombuffer(flac2.read_bytes(), dtype="<u2"),
    ])
    assert np.array_equal(repaired_pcm, clean_pcm)


def test_find_offset_candidates_corrupted_col0() -> None:
    _, clean_pcm, entry, parity_mat = _build_synthetic_disc(
        num_tracks=2,
        frames_per_track=30,
        npar=8,
        offset_samples=100,
    )
    damaged = clean_pcm.copy()
    col0_base = CTDB_MARGIN_WORDS + 100 * 2
    damaged[col0_base] ^= np.uint16(0xFFFF)
    damaged[col0_base + CTDB_STRIDE_WORDS] ^= np.uint16(0xA5A5)

    candidates = find_offset_candidates(damaged, entry, parity_matrix=parity_mat)
    assert candidates == [100]


def test_raw_rescue_fallback_offset_grid_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 120 frames/track -> nrows=22 (> npar//2=8), preventing full-window rewrite at wrong offset 0
    toc, clean_pcm, entry, parity_mat = _build_synthetic_disc(
        num_tracks=2,
        frames_per_track=120,
        npar=16,
        offset_samples=667,
    )
    parity_path = tmp_path / "raw_grid.ctdb"
    parity_path.write_bytes(parity_mat.astype("<u2").tobytes())

    corrupted = clean_pcm.copy()
    tr2_start_word = 120 * CD_SAMPLES_PER_FRAME * 2
    # Inject 5 damaged sectors (2 bad PCM words per sector = 10 bad words total)
    for sec_off in (0, 2, 4, 6, 8):
        s_w = tr2_start_word + sec_off * CD_SAMPLES_PER_FRAME * 2
        corrupted[s_w] ^= np.uint16(0x5A5A)
        corrupted[s_w + 1] ^= np.uint16(0x3C3C)

    assert compute_ctdb_crc32(corrupted, offset_samples=667) != entry.crc32

    flac1 = tmp_path / "01.flac"
    flac2 = tmp_path / "02.flac"
    flac1.write_bytes(corrupted[:tr2_start_word].astype("<u2").tobytes())
    flac2.write_bytes(corrupted[tr2_start_word:].astype("<u2").tobytes())

    def fake_decode(path: Path, out_fh: object, **kw: object) -> int:
        raw = path.read_bytes()
        out_fh.write(raw)  # type: ignore[attr-defined]
        return len(raw) // 4

    def fake_remux(words: np.ndarray, out_path: Path, **kw: object) -> None:
        out_path.write_bytes(np.ascontiguousarray(words, dtype="<u2").tobytes())

    monkeypatch.setattr("whipit.repair.ctdb._decode_flac_to_stream", fake_decode)
    monkeypatch.setattr("whipit.repair.ctdb.remux_pcm_to_flac", fake_remux)
    monkeypatch.setattr("whipit.repair.ctdb.find_offset_candidates", lambda *a, **kw: [])

    fb_offsets = _build_fallback_offsets(drive_offset=6, is_raw_rescue=True)
    assert 667 in fb_offsets
    assert all(abs(off) < CTDB_MARGIN_SAMPLES for off in fb_offsets)
    assert len(fb_offsets) == len(set(fb_offsets))
    assert fb_offsets == sorted(fb_offsets, key=abs)

    outcome = repair_staged_flacs([flac1, flac2], toc, [(entry, parity_path)], fallback_offsets=fb_offsets)
    assert outcome.success is True
    assert outcome.repaired is True
    assert outcome.matched_offset == 667
    assert outcome.post_repair_crc32 == entry.crc32

    repaired_pcm = np.concatenate([
        np.frombuffer(flac1.read_bytes(), dtype="<u2"),
        np.frombuffer(flac2.read_bytes(), dtype="<u2"),
    ])
    assert np.array_equal(repaired_pcm, clean_pcm)


def test_raw_sector_extractor_drive_offset_slicing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_path = tmp_path / "raw_recovery.bin"
    bin_size = CD_FRAME_BYTES * 10
    bin_path.write_bytes(b"\x01\x02\x03\x04" * (bin_size // 4))
    out_flac = tmp_path / "01.flac"

    written = bytearray()
    seeks: list[int] = []

    class FakeStdin:
        def write(self, data: bytes) -> int:
            written.extend(data)
            return len(data)

        def close(self) -> None:
            pass

    class FakeProc:
        returncode = 0

        def __init__(self, cmd: list[str], **kw: object) -> None:
            self.stdin = FakeStdin()

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            out_flac.write_bytes(b"FAKE_FLAC")
            return b"", b""

    class SpyBinaryFile:
        def __init__(self, real_fh: object) -> None:
            self._fh = real_fh

        def __enter__(self) -> SpyBinaryFile:
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
            return bool(self._fh.__exit__(exc_type, exc, tb))  # type: ignore[attr-defined]

        def seek(self, pos: int, whence: int = 0) -> int:
            seeks.append(pos)
            return int(self._fh.seek(pos, whence))  # type: ignore[attr-defined]

        def read(self, size: int = -1) -> bytes:
            return bytes(self._fh.read(size))  # type: ignore[attr-defined]

    real_open = open

    def spy_open(file: object, mode: str = "r", *args: object, **kwargs: object) -> object:
        fh = real_open(file, mode, *args, **kwargs)
        if Path(str(file)) == bin_path and "b" in mode:
            return SpyBinaryFile(fh)
        return fh

    monkeypatch.setattr("whipit.ripping.raw.subprocess.Popen", FakeProc)
    monkeypatch.setattr("builtins.open", spy_open)

    # Positive calibrated offset (+102 samples -> +408 bytes)
    extractor = RawSectorExtractor("/dev/sr0", drive_offset=102)
    track_slice = RawTrackSlice(track_number=1, segments=[(0, CD_FRAME_BYTES * 2)])
    assert extractor._encode_slice_to_flac(bin_path, bin_size, track_slice, out_flac, cancel_event=None) is True
    assert seeks == [408]
    assert len(written) == CD_FRAME_BYTES * 2

    raw_data = b"\x01\x02\x03\x04" * (bin_size // 4)

    # Lead-out zero-padding preserves exact slice length when calibrated offset extends past bin_size
    seeks.clear()
    written.clear()
    tail_slice = RawTrackSlice(track_number=2, segments=[(CD_FRAME_BYTES * 9, CD_FRAME_BYTES * 2)])
    assert extractor._encode_slice_to_flac(bin_path, bin_size, tail_slice, out_flac, cancel_event=None) is True
    tail_start = CD_FRAME_BYTES * 9 + 408
    expected_read = bin_size - tail_start
    assert seeks == [tail_start]
    assert len(written) == CD_FRAME_BYTES * 2
    assert bytes(written[:expected_read]) == raw_data[tail_start:]
    assert bytes(written[expected_read:]) == b"\x00" * (CD_FRAME_BYTES * 2 - expected_read)

    # Negative offset zero-pads lead-in silence and preserves exact slice length
    seeks.clear()
    written.clear()
    neg_extractor = RawSectorExtractor("/dev/sr0", drive_offset=-54)
    head_slice = RawTrackSlice(track_number=1, segments=[(0, CD_FRAME_BYTES)])
    assert neg_extractor._encode_slice_to_flac(bin_path, bin_size, head_slice, out_flac, cancel_event=None) is True
    assert seeks == [0]
    assert len(written) == CD_FRAME_BYTES
    assert bytes(written[:216]) == b"\x00" * 216
    assert bytes(written[216:]) == raw_data[: CD_FRAME_BYTES - 216]

    # Open-ended segment (length=None) with +6 offset preserves full TOC byte length
    seeks.clear()
    written.clear()
    pos6_extractor = RawSectorExtractor("/dev/sr0", drive_offset=6)
    open_slice = RawTrackSlice(track_number=1, segments=[(0, None)])
    assert pos6_extractor._encode_slice_to_flac(bin_path, bin_size, open_slice, out_flac, cancel_event=None) is True
    assert seeks == [24]
    assert len(written) == bin_size
    assert bytes(written[:-24]) == raw_data[24:]
    assert bytes(written[-24:]) == b"\x00" * 24
