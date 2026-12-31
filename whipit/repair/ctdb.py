"""Streamed FLAC<->PCM CTDB offset alignment, Reed-Solomon sector repair, and CRC32 verification."""

from __future__ import annotations

import logging
import math
import os
import signal
import subprocess
import tempfile
import threading
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

if TYPE_CHECKING:
    import numpy as np
else:
    try:
        import numpy as np
    except ImportError:
        np = None  # type: ignore[assignment]

from whipit.models import DiscTOCInfo
from whipit.net.ctdb import CTDB_STRIDE_SAMPLES, CTDB_STRIDE_WORDS, CTDBEntry
from whipit.repair.gf16 import GF_MAX, _get_tables, compute_syndromes, decode_column

logger = logging.getLogger(__name__)

CD_SAMPLES_PER_FRAME = 588
CD_BYTES_PER_SAMPLE = 4  # 16-bit stereo PCM
CD_WORDS_PER_FRAME = 1176  # 588 * 2 uint16 words
CTDB_MARGIN_SAMPLES = CTDB_STRIDE_SAMPLES  # 5880 samples excluded at start (end also drops the remainder)
CTDB_MARGIN_WORDS = CTDB_MARGIN_SAMPLES * 2  # 11760 uint16 words
_PROBE_COLS_SEC = (500, 1500, 2500, 3500, 4500, 5500, 6500, 7500, 8500, 9500, 10500)
_PROBE_COLS = (0,) + _PROBE_COLS_SEC


def ctdb_window_samples(total_samples: int) -> int:
    """Length of the CTDB CRC/parity window: always a whole number of strides (CUETools "laststride")."""
    tail = CTDB_STRIDE_SAMPLES + total_samples % CTDB_STRIDE_SAMPLES
    return total_samples - CTDB_MARGIN_SAMPLES - tail


@dataclass(frozen=True)
class CTDBRepairOutcome:
    success: bool
    verified: bool = False
    repaired: bool = False
    matched_offset: Optional[int] = None
    sectors_fixed: int = 0
    samples_fixed: int = 0
    repaired_tracks: List[int] = field(default_factory=list)
    repaired_positions: List[Tuple[int, float]] = field(default_factory=list)
    modified_files: List[Path] = field(default_factory=list)
    confidence: Optional[int] = None
    matched_crc32: Optional[int] = None
    post_repair_crc32: Optional[int] = None
    error_message: Optional[str] = None


def _terminate_proc(proc: subprocess.Popen) -> None:
    try:
        pgid = os.getpgid(proc.pid)
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait(timeout=2.0)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except Exception:
            pass


def _decode_flac_to_stream(
    flac_path: Path,
    out_fh: object,
    cancel_event: Optional[threading.Event] = None,
    timeout: float = 120.0,
) -> int:
    """Decodes a 44.1kHz 16-bit stereo FLAC file into raw little-endian PCM bytes on out_fh."""
    cmd = [
        "flac",
        "-d",
        "-s",
        "-f",
        "--endian=little",
        "--sign=signed",
        "--force-raw-format",
        "-c",
        str(flac_path),
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    total_bytes = 0
    stderr_chunks: List[bytes] = []

    def _drain_stderr() -> None:
        if not proc.stderr:
            return
        try:
            while True:
                chunk = proc.stderr.read(8192)
                if not chunk:
                    break
                if sum(len(c) for c in stderr_chunks) < 16384:
                    stderr_chunks.append(chunk)
        except Exception:
            pass

    err_t = threading.Thread(target=_drain_stderr, daemon=True)
    err_t.start()

    try:
        deadline = threading.Event()
        timer = threading.Timer(timeout, deadline.set)
        timer.daemon = True
        timer.start()
        try:
            assert proc.stdout is not None
            while True:
                if cancel_event and cancel_event.is_set():
                    _terminate_proc(proc)
                    raise InterruptedError("Cancelled during FLAC decoding")
                if deadline.is_set():
                    _terminate_proc(proc)
                    raise TimeoutError(f"flac -d timed out on {flac_path.name}")
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                out_fh.write(chunk)  # type: ignore[attr-defined]
                total_bytes += len(chunk)
        finally:
            timer.cancel()

        rc = proc.wait(timeout=5.0)
        err_t.join(timeout=1.0)
        if rc != 0:
            err_msg = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"flac decode failed on {flac_path.name} (rc={rc}): {err_msg}")
    finally:
        if proc.stdout:
            try:
                proc.stdout.close()
            except Exception:
                pass
        if proc.stderr:
            try:
                proc.stderr.close()
            except Exception:
                pass

    if total_bytes % CD_BYTES_PER_SAMPLE != 0:
        raise ValueError(f"Decoded PCM length for {flac_path.name} is not 16-bit stereo sample aligned")
    return total_bytes // CD_BYTES_PER_SAMPLE


def remux_pcm_to_flac(
    pcm_words: np.ndarray,
    output_path: Path,
    cancel_event: Optional[threading.Event] = None,
    timeout: float = 120.0,
) -> None:
    """Losslessly encodes a 1D uint16 PCM array to output_path atomically."""
    tmp_path = output_path.parent / f".{output_path.stem}.ctdb_tmp_{os.getpid()}_{threading.get_ident()}.flac"
    cmd = [
        "flac",
        "--silent",
        "--verify",
        "--force",
        "--force-raw-format",
        "--endian=little",
        "--sign=signed",
        "--channels=2",
        "--bps=16",
        "--sample-rate=44100",
        "-o",
        str(tmp_path),
        "-",
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    stderr_chunks: List[bytes] = []

    def _drain_stderr() -> None:
        if not proc.stderr:
            return
        try:
            while True:
                c = proc.stderr.read(8192)
                if not c:
                    break
                if sum(len(x) for x in stderr_chunks) < 16384:
                    stderr_chunks.append(c)
        except Exception:
            pass

    err_t = threading.Thread(target=_drain_stderr, daemon=True)
    err_t.start()

    try:
        assert proc.stdin is not None
        raw_view = memoryview(np.ascontiguousarray(pcm_words, dtype="<u2")).cast("B")
        chunk_bytes = 65536
        for off in range(0, len(raw_view), chunk_bytes):
            if cancel_event and cancel_event.is_set():
                _terminate_proc(proc)
                raise InterruptedError("Cancelled during FLAC encoding")
            proc.stdin.write(raw_view[off : off + chunk_bytes])
        proc.stdin.close()
        proc.stdin = None

        rc = proc.wait(timeout=timeout)
        err_t.join(timeout=1.0)
        if rc != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
            err_msg = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"flac encode failed for {output_path.name} (rc={rc}): {err_msg}")
        os.replace(tmp_path, output_path)
    except Exception:
        _terminate_proc(proc)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        if proc.stderr:
            try:
                proc.stderr.close()
            except Exception:
                pass


def compute_ctdb_crc32(pcm_words: np.ndarray, offset_samples: int = 0) -> int:
    """Computes the whole-disc CTDB IEEE CRC32 over the stride-aligned window."""
    total_samples = len(pcm_words) // 2
    start_s = CTDB_MARGIN_SAMPLES + offset_samples
    end_s = start_s + ctdb_window_samples(total_samples)
    if start_s < 0 or end_s > total_samples or end_s <= start_s:
        raise ValueError("Invalid offset_samples for disc PCM length")
    window = pcm_words[start_s * 2 : end_s * 2]
    crc = 0
    raw = memoryview(np.ascontiguousarray(window, dtype="<u2")).cast("B")
    for pos in range(0, len(raw), 1048576):
        crc = zlib.crc32(raw[pos : pos + 1048576], crc)
    return crc & 0xFFFFFFFF


def _window_to_padded_matrix(pcm_words: np.ndarray, start_word: int, window_words: int) -> np.ndarray:
    nrows = math.ceil(window_words / CTDB_STRIDE_WORDS)
    padded = np.zeros(nrows * CTDB_STRIDE_WORDS, dtype=np.uint16)
    padded[:window_words] = pcm_words[start_word : start_word + window_words]
    return padded.reshape(nrows, CTDB_STRIDE_WORDS)


def _step_syndromes_forward(
    syndromes: np.ndarray,
    col0: int,
    old_front0: int,
    old_front1: int,
    new_back0: int,
    new_back1: int,
    window_words: int,
    exp_tbl: np.ndarray,
    log_tbl: np.ndarray,
) -> int:
    """Updates (npar, 11760) syndromes in place when shifting the window +1 sample (+2 words)."""
    npar = syndromes.shape[0]
    nrows = math.ceil(window_words / CTDB_STRIDE_WORDS)
    c0 = col0
    c1 = (col0 + 1) % CTDB_STRIDE_WORDS

    # 1. Remove old front words at row 0 (weight alpha^(r * (nrows - 1)))
    syndromes[0, c0] ^= old_front0
    syndromes[0, c1] ^= old_front1
    if old_front0:
        l0 = int(log_tbl[old_front0])
        for r in range(1, npar):
            syndromes[r, c0] ^= exp_tbl[l0 + ((r * (nrows - 1)) % GF_MAX)]
    if old_front1:
        l1 = int(log_tbl[old_front1])
        for r in range(1, npar):
            syndromes[r, c1] ^= exp_tbl[l1 + ((r * (nrows - 1)) % GF_MAX)]

    # 2. Wrapped columns shift row j -> j - 1, so exponent increases by r (* alpha^r)
    for r in range(1, npar):
        for c in (c0, c1):
            v = int(syndromes[r, c])
            if v:
                syndromes[r, c] = exp_tbl[int(log_tbl[v]) + r]

    # 3. Add 2 new back words at row index k_back // CTDB_STRIDE_WORDS
    for k_back, w_val in ((window_words - 2, new_back0), (window_words - 1, new_back1)):
        if w_val == 0:
            continue
        row = k_back // CTDB_STRIDE_WORDS
        col = (col0 + 2 + (k_back % CTDB_STRIDE_WORDS)) % CTDB_STRIDE_WORDS
        if row >= nrows:
            continue
        syndromes[0, col] ^= w_val
        w_log = int(log_tbl[w_val])
        for r in range(1, npar):
            syndromes[r, col] ^= exp_tbl[w_log + ((r * (nrows - 1 - row)) % GF_MAX)]

    return (col0 + 2) % CTDB_STRIDE_WORDS


def _step_syndromes_backward(
    syndromes: np.ndarray,
    col0: int,
    new_front0: int,
    new_front1: int,
    old_back0: int,
    old_back1: int,
    window_words: int,
    exp_tbl: np.ndarray,
    log_tbl: np.ndarray,
) -> int:
    """Updates (npar, 11760) syndromes in place when shifting the window -1 sample (-2 words)."""
    npar = syndromes.shape[0]
    nrows = math.ceil(window_words / CTDB_STRIDE_WORDS)
    new_col0 = (col0 - 2) % CTDB_STRIDE_WORDS
    c0 = new_col0
    c1 = (new_col0 + 1) % CTDB_STRIDE_WORDS

    # 1. Remove old trailing words
    for k_back, w_val in ((window_words - 2, old_back0), (window_words - 1, old_back1)):
        if w_val == 0:
            continue
        row = k_back // CTDB_STRIDE_WORDS
        col = (col0 + (k_back % CTDB_STRIDE_WORDS)) % CTDB_STRIDE_WORDS
        if row >= nrows:
            continue
        syndromes[0, col] ^= w_val
        w_log = int(log_tbl[w_val])
        for r in range(1, npar):
            syndromes[r, col] ^= exp_tbl[w_log + ((r * (nrows - 1 - row)) % GF_MAX)]

    # 2. Wrapped columns shift row j - 1 -> j, so exponent decreases by r (* alpha^-r)
    for r in range(1, npar):
        inv_r = GF_MAX - r
        for c in (c0, c1):
            v = int(syndromes[r, c])
            if v:
                syndromes[r, c] = exp_tbl[int(log_tbl[v]) + inv_r]

    # 3. Add new front words at row 0 (weight alpha^(r * (nrows - 1)))
    syndromes[0, c0] ^= new_front0
    syndromes[0, c1] ^= new_front1
    if new_front0:
        l0 = int(log_tbl[new_front0])
        for r in range(1, npar):
            syndromes[r, c0] ^= exp_tbl[l0 + ((r * (nrows - 1)) % GF_MAX)]
    if new_front1:
        l1 = int(log_tbl[new_front1])
        for r in range(1, npar):
            syndromes[r, c1] ^= exp_tbl[l1 + ((r * (nrows - 1)) % GF_MAX)]

    return new_col0


def find_offset_candidates(
    pcm_words: np.ndarray,
    entry: CTDBEntry,
    parity_matrix: Optional[np.ndarray] = None,
    max_shift: int = CTDB_MARGIN_SAMPLES - 1,
    cancel_event: Optional[threading.Event] = None,
) -> List[int]:
    """Sweeps relative sample offsets in [-max_shift, +max_shift] in a single streamed pass."""
    total_samples = len(pcm_words) // 2
    if ctdb_window_samples(total_samples) <= 0 or not entry.syndrome:
        return []

    npar = len(entry.syndrome)
    window_words = ctdb_window_samples(total_samples) * 2
    max_shift = min(max_shift, CTDB_MARGIN_SAMPLES - 1)

    mat0 = _window_to_padded_matrix(pcm_words, CTDB_MARGIN_WORDS, window_words)
    syn0 = compute_syndromes(mat0, npar)
    target_syn = np.asarray(entry.syndrome, dtype=np.uint16)

    probe_cols_sec: Optional[np.ndarray] = None
    probe_ref_sec: Optional[np.ndarray] = None
    if parity_matrix is not None and parity_matrix.shape == (npar, CTDB_STRIDE_WORDS):
        probe_cols_sec = np.array(_PROBE_COLS_SEC, dtype=np.int64)
        probe_ref_sec = parity_matrix[:, probe_cols_sec]

    def _probe_hit_count(syn: np.ndarray, c0: int) -> Tuple[bool, int]:
        if np.array_equal(syn[:, c0], target_syn):
            return True, len(_PROBE_COLS_SEC)
        if probe_cols_sec is not None and probe_ref_sec is not None:
            cols = (c0 + probe_cols_sec) % CTDB_STRIDE_WORDS
            return False, int(np.sum(np.all(syn[:, cols] == probe_ref_sec, axis=0)))
        return False, 0

    candidates: List[int] = []
    single_hits: List[int] = []

    def _record(delta: int, syn: np.ndarray, c0: int) -> None:
        direct_match, sec_hits = _probe_hit_count(syn, c0)
        if direct_match:
            candidates.append(delta)
        elif sec_hits >= 2:
            logger.debug(
                "[CTDB] Candidate offset %d accepted via secondary probe consensus (%d/%d columns matched)",
                delta,
                sec_hits,
                len(_PROBE_COLS_SEC),
            )
            candidates.append(delta)
        elif sec_hits == 1 and npar >= 8:
            logger.debug(
                "[CTDB] Weak candidate offset %d matched 1/%d secondary probe columns",
                delta,
                len(_PROBE_COLS_SEC),
            )
            single_hits.append(delta)

    _record(0, syn0, 0)

    exp_tbl, log_tbl = _get_tables()

    # Forward sweep: delta = +1 .. +max_shift
    syn_fwd = syn0.copy()
    col0 = 0
    for delta in range(1, max_shift + 1):
        if cancel_event and (delta & 0xFF) == 0 and cancel_event.is_set():
            return []
        prev_start = CTDB_MARGIN_WORDS + (delta - 1) * 2
        new_end = CTDB_MARGIN_WORDS + delta * 2 + window_words
        col0 = _step_syndromes_forward(
            syn_fwd,
            col0,
            int(pcm_words[prev_start]),
            int(pcm_words[prev_start + 1]),
            int(pcm_words[new_end - 2]),
            int(pcm_words[new_end - 1]),
            window_words,
            exp_tbl,
            log_tbl,
        )
        _record(delta, syn_fwd, col0)

    # Backward sweep: delta = -1 .. -max_shift
    syn_bwd = syn0.copy()
    col0 = 0
    for step in range(1, max_shift + 1):
        if cancel_event and (step & 0xFF) == 0 and cancel_event.is_set():
            return []
        delta = -step
        new_start = CTDB_MARGIN_WORDS + delta * 2
        prev_end = CTDB_MARGIN_WORDS + (delta + 1) * 2 + window_words
        col0 = _step_syndromes_backward(
            syn_bwd,
            col0,
            int(pcm_words[new_start]),
            int(pcm_words[new_start + 1]),
            int(pcm_words[prev_end - 2]),
            int(pcm_words[prev_end - 1]),
            window_words,
            exp_tbl,
            log_tbl,
        )
        _record(delta, syn_bwd, col0)

    selected = candidates if candidates else single_hits
    selected.sort(key=abs)
    return selected


def load_parity_matrix(parity_path: Path, npar: int) -> np.ndarray:
    raw = parity_path.read_bytes()
    expected = npar * CTDB_STRIDE_WORDS * 2
    if len(raw) != expected:
        raise ValueError(f"Parity payload size mismatch: expected {expected}, got {len(raw)}")
    return np.frombuffer(raw, dtype="<u2").reshape(npar, CTDB_STRIDE_WORDS).copy()


def _attempt_repair_with_entry_at_offset(
    pcm_words: np.ndarray,
    entry: CTDBEntry,
    parity_matrix: np.ndarray,
    offset_samples: int,
    track_spans: Sequence[Tuple[int, Path, int, int]],
    cancel_event: Optional[threading.Event] = None,
    max_uncorrectable_cols: int = 0,
) -> Optional[CTDBRepairOutcome]:
    """Attempts repair for a specific (entry, offset_samples) pair; does not mutate pcm_words unless verified."""
    total_samples = len(pcm_words) // 2
    window_start = CTDB_MARGIN_WORDS + offset_samples * 2
    window_words = ctdb_window_samples(total_samples) * 2

    # Fast check: already bit-perfect at this offset?
    if compute_ctdb_crc32(pcm_words, offset_samples) == entry.crc32:
        logger.info(
            "[CTDB] Verification Result: BIT-PERFECT "
            "(entry=%s, offset=%d, confidence=%d, DB match CRC32=%08X, repaired=False, sectors_fixed=0).",
            entry.entry_id,
            offset_samples,
            entry.confidence,
            entry.crc32,
        )
        return CTDBRepairOutcome(
            success=True,
            verified=True,
            repaired=False,
            matched_offset=offset_samples,
            confidence=entry.confidence,
            matched_crc32=entry.crc32,
        )

    mat = _window_to_padded_matrix(pcm_words, window_start, window_words)
    nrows = mat.shape[0]
    max_fix_per_col = entry.npar // 2

    # Fast-fail on scattered probe columns before computing full 11,760-column syndromes
    probe_idx = np.asarray(_PROBE_COLS, dtype=np.int64)
    probe_syn = compute_syndromes(mat[:, probe_idx], entry.npar)
    probe_diff = probe_syn ^ parity_matrix[:, probe_idx]
    uncorrectable_probes = 0
    for pos_i, col_int in enumerate(probe_idx.tolist()):
        if cancel_event and cancel_event.is_set():
            return None
        if np.any(probe_diff[:, pos_i] != 0):
            ok_probe, _ = decode_column(probe_diff[:, pos_i].tolist(), nrows=nrows, npar=entry.npar)
            if not ok_probe:
                uncorrectable_probes += 1
                if uncorrectable_probes > max_uncorrectable_cols:
                    if max_uncorrectable_cols == 0:
                        logger.debug(
                            "[CTDB] Fast-rejected offset %d on probe column %d "
                            "(%d uncorrectable probe column(s); exceeded error-correction capacity)",
                            offset_samples,
                            col_int,
                            uncorrectable_probes,
                        )
                    return CTDBRepairOutcome(
                        success=False,
                        error_message=(
                            f"Sector damage exceeds CTDB parity correction limit "
                            f"(probe column {col_int} uncorrectable; max {max_fix_per_col} errors per column, "
                            f"npar={entry.npar})."
                        ),
                    )
                if max_uncorrectable_cols == 0:
                    logger.debug(
                        "[CTDB] Soft-tolerated uncorrectable probe column %d at offset %d (%d/%d)",
                        col_int,
                        offset_samples,
                        uncorrectable_probes,
                        max_uncorrectable_cols,
                    )

    local_syn = compute_syndromes(mat, entry.npar)
    diff_syn = local_syn ^ parity_matrix
    bad_cols = np.flatnonzero(np.any(diff_syn != 0, axis=0))
    if len(bad_cols) == 0:
        return CTDBRepairOutcome(
            success=False,
            error_message=(
                f"No parity syndrome differences found at offset {offset_samples}, "
                f"yet CRC32 does not match entry {entry.entry_id}."
            ),
        )
    logger.debug(
        "[CTDB] Evaluating repair at offset %d: %d bad columns across %d rows (npar=%d, max_fix_per_col=%d)",
        offset_samples,
        len(bad_cols),
        nrows,
        entry.npar,
        max_fix_per_col,
    )
    pending_patches: List[Tuple[int, int]] = []  # (abs_word_idx, new_uint16_val)
    uncorrectable_cols: List[int] = []

    for col in bad_cols:
        if cancel_event and cancel_event.is_set():
            return None
        col_int = int(col)
        ok, fixes = decode_column(diff_syn[:, col_int].tolist(), nrows=nrows, npar=entry.npar)
        if not ok:
            uncorrectable_cols.append(col_int)
            if len(uncorrectable_cols) > max_uncorrectable_cols:
                logger.debug(
                    "[CTDB] Column %d uncorrectable at offset %d "
                    "(%d uncorrectable; exceeded error-correction capacity)",
                    col_int,
                    offset_samples,
                    len(uncorrectable_cols),
                )
                return CTDBRepairOutcome(
                    success=False,
                    error_message=(
                        f"Sector damage exceeds CTDB parity correction limit "
                        f"({len(bad_cols)} damaged column(s); max {max_fix_per_col} errors per column, "
                        f"npar={entry.npar})."
                    ),
                )
            logger.debug(
                "[CTDB] Soft-tolerated uncorrectable column %d at offset %d (%d/%d); continuing decode",
                col_int,
                offset_samples,
                len(uncorrectable_cols),
                max_uncorrectable_cols,
            )
            continue
        for row_idx, xor_mask in fixes:
            rel_word = row_idx * CTDB_STRIDE_WORDS + col_int
            if rel_word >= window_words:
                return CTDBRepairOutcome(
                    success=False,
                    error_message="Decoded error position fell outside the disc audio window.",
                )
            abs_word = window_start + rel_word
            pending_patches.append((abs_word, int(pcm_words[abs_word]) ^ xor_mask))

    if not pending_patches:
        if uncorrectable_cols:
            return CTDBRepairOutcome(
                success=False,
                error_message=(
                    f"Sector damage exceeds CTDB parity correction limit "
                    f"({len(bad_cols)} damaged column(s); max {max_fix_per_col} errors per column, "
                    f"npar={entry.npar})."
                ),
            )
        return CTDBRepairOutcome(
            success=False,
            error_message="No repairable sample differences identified from CTDB parity.",
        )

    # Apply temporarily on a working copy of affected words / verify whole-disc CRC32 before committing
    orig_backup = [(idx, int(pcm_words[idx])) for idx, _ in pending_patches]
    try:
        for idx, new_val in pending_patches:
            pcm_words[idx] = np.uint16(new_val)
        repaired_crc = compute_ctdb_crc32(pcm_words, offset_samples)
    except Exception:
        for idx, old_val in orig_backup:
            pcm_words[idx] = np.uint16(old_val)
        raise

    if repaired_crc != entry.crc32:
        for idx, old_val in orig_backup:
            pcm_words[idx] = np.uint16(old_val)
        if uncorrectable_cols:
            return CTDBRepairOutcome(
                success=False,
                error_message=(
                    f"Sector damage exceeds CTDB parity correction limit "
                    f"({len(bad_cols)} damaged column(s); max {max_fix_per_col} errors per column, "
                    f"npar={entry.npar})."
                ),
            )
        return CTDBRepairOutcome(
            success=False,
            error_message=(
                f"Post-repair CRC mismatch against target database checksum "
                f"(got {repaired_crc:08x}, expected {entry.crc32:08x})."
            ),
        )

    # Map repaired word indices to tracks, sectors, and normalized track percentages
    repaired_sample_indices = sorted({idx // 2 for idx, _ in pending_patches})
    repaired_sector_indices = sorted({s // CD_SAMPLES_PER_FRAME for s in repaired_sample_indices})

    tracks_touched: set[int] = set()
    positions: List[Tuple[int, float]] = []
    seen_pos: set[Tuple[int, int]] = set()
    modified_files: List[Path] = []
    track_by_num: Dict[int, Path] = {}

    for s_idx in repaired_sample_indices:
        for t_num, t_path, t_start_s, t_end_s in track_spans:
            if t_start_s <= s_idx < t_end_s:
                tracks_touched.add(t_num)
                track_by_num[t_num] = t_path
                t_len = max(1, t_end_s - t_start_s)
                pct = round(max(0.0, min(100.0, ((s_idx - t_start_s) * 100.0) / float(t_len))), 2)
                bucket = (t_num, int(pct))
                if bucket not in seen_pos:
                    seen_pos.add(bucket)
                    positions.append((t_num, pct))
                break

    for t_num in sorted(tracks_touched):
        modified_files.append(track_by_num[t_num])

    sorted_tracks = sorted(tracks_touched)
    logger.info(
        "[CTDB] Sector repair verified (entry=%s, offset=%d, bad_columns=%d, "
        "sectors_fixed=%d, samples_fixed=%d, tracks=%s, post_repair_crc32=%08X, confidence=%d).",
        entry.entry_id,
        offset_samples,
        len(bad_cols),
        len(repaired_sector_indices),
        len(repaired_sample_indices),
        sorted_tracks,
        repaired_crc,
        entry.confidence,
    )
    return CTDBRepairOutcome(
        success=True,
        verified=True,
        repaired=True,
        matched_offset=offset_samples,
        sectors_fixed=len(repaired_sector_indices),
        samples_fixed=len(repaired_sample_indices),
        repaired_tracks=sorted_tracks,
        repaired_positions=positions,
        modified_files=modified_files,
        confidence=entry.confidence,
        matched_crc32=entry.crc32,
        post_repair_crc32=repaired_crc,
    )


def repair_staged_flacs(
    flac_files: Sequence[Path],
    toc: DiscTOCInfo,
    entries_with_parity: Sequence[Tuple[CTDBEntry, Optional[Path]]],
    cancel_event: Optional[threading.Event] = None,
    fallback_offsets: Sequence[int] = (),
    parity_loader: Optional[Callable[[CTDBEntry], Optional[Path]]] = None,
) -> CTDBRepairOutcome:
    """Demuxes staged FLAC tracks to a memmapped PCM stream, locates CTDB offset, repairs, and remuxes."""
    if np is None:
        return CTDBRepairOutcome(
            success=False,
            error_message="numpy is not installed; run ./install.sh to enable CTDB repair",
        )
    if cancel_event and cancel_event.is_set():
        return CTDBRepairOutcome(success=False, error_message="Cancelled before repair")

    ordered_flacs = sorted(flac_files)
    expected_tracks = toc.last_audio_track - toc.first_track + 1
    if len(ordered_flacs) != expected_tracks:
        return CTDBRepairOutcome(
            success=False,
            error_message=f"Track count mismatch: expected {expected_tracks} FLACs, found {len(ordered_flacs)}",
        )

    expected_total_frames = toc.leadout_offset - toc.track_offsets[0]
    expected_total_samples = expected_total_frames * CD_SAMPLES_PER_FRAME
    if ctdb_window_samples(expected_total_samples) <= 0:
        return CTDBRepairOutcome(success=False, error_message="Disc audio shorter than CTDB boundary margin")

    with tempfile.TemporaryDirectory(prefix="whipit_ctdb_pcm_") as tmpdir:
        pcm_path = Path(tmpdir) / "disc.pcm"
        track_spans: List[Tuple[int, Path, int, int]] = []
        cursor_samples = 0

        try:
            with open(pcm_path, "wb") as pcm_fh:
                for idx, flac_path in enumerate(ordered_flacs):
                    t_num = toc.first_track + idx
                    samples = _decode_flac_to_stream(flac_path, pcm_fh, cancel_event=cancel_event)
                    track_spans.append((t_num, flac_path, cursor_samples, cursor_samples + samples))
                    cursor_samples += samples
        except InterruptedError:
            return CTDBRepairOutcome(success=False, error_message="Cancelled during PCM decode")
        except Exception as exc:
            return CTDBRepairOutcome(success=False, error_message=f"PCM decode failed: {exc}")

        pregap_samples = toc.pregap_frames * CD_SAMPLES_PER_FRAME
        has_embedded_pregap = (
            pregap_samples > 0 and cursor_samples == expected_total_samples + pregap_samples
        )
        if cursor_samples != expected_total_samples and not has_embedded_pregap:
            return CTDBRepairOutcome(
                success=False,
                error_message=(
                    f"Decoded PCM sample count ({cursor_samples}) does not match TOC audio length "
                    f"({expected_total_samples})"
                ),
            )

        pcm_full = np.memmap(pcm_path, dtype="<u2", mode="r+", shape=(cursor_samples * 2,))
        pregap_offset_s = pregap_samples if has_embedded_pregap else 0
        pcm_words = pcm_full[pregap_offset_s * 2 :]
        audio_track_spans: List[Tuple[int, Path, int, int]] = [
            (
                t_num,
                t_path,
                max(0, t_start_s - pregap_offset_s),
                max(0, t_end_s - pregap_offset_s),
            )
            for t_num, t_path, t_start_s, t_end_s in track_spans
        ]
        failure_reason = "No CTDB entry could verify or repair all disc errors."
        exceeded_budget_error: Optional[str] = None
        crc_mismatch_error: Optional[str] = None
        last_attempt_error: Optional[str] = None
        had_no_parity = False
        had_offset_mismatch = False

        try:
            crc0: Optional[int] = None
            for entry, parity_path in entries_with_parity:
                if cancel_event and cancel_event.is_set():
                    return CTDBRepairOutcome(success=False, error_message="Cancelled during offset search")
                if entry.stride != CTDB_STRIDE_SAMPLES:
                    continue

                # Quick CRC check at offset 0 before fetching or loading parity
                if crc0 is None:
                    crc0 = compute_ctdb_crc32(pcm_words, 0)
                if crc0 == entry.crc32:
                    logger.info(
                        "[CTDB] Verification Result: BIT-PERFECT "
                        "(entry=%s, offset=0, confidence=%d, DB match CRC32=%08X, repaired=False, sectors_fixed=0).",
                        entry.entry_id,
                        entry.confidence,
                        entry.crc32,
                    )
                    return CTDBRepairOutcome(
                        success=True,
                        verified=True,
                        repaired=False,
                        matched_offset=0,
                        confidence=entry.confidence,
                        matched_crc32=entry.crc32,
                    )

                if parity_path is None and parity_loader is not None and entry.can_repair:
                    try:
                        parity_path = parity_loader(entry)
                    except Exception as exc:
                        logger.debug("Lazy parity load failed for entry %s: %s", entry.entry_id, exc)
                        parity_path = None
                    if cancel_event and cancel_event.is_set():
                        return CTDBRepairOutcome(success=False, error_message="Cancelled during parity download")

                parity_mat: Optional[np.ndarray] = None
                if parity_path is not None and parity_path.exists():
                    try:
                        parity_mat = load_parity_matrix(parity_path, entry.npar)
                    except Exception as exc:
                        logger.debug("Skipping unusable parity %s: %s", parity_path, exc)
                        parity_mat = None

                offsets = find_offset_candidates(
                    pcm_words,
                    entry,
                    parity_matrix=parity_mat,
                    cancel_event=cancel_event,
                )
                logger.debug(
                    "[CTDB] Entry %s (conf=%d, crc=%08X): candidate offsets found = %s",
                    entry.entry_id,
                    entry.confidence,
                    entry.crc32,
                    offsets,
                )
                if not offsets:
                    if parity_mat is not None and entry.can_repair and fallback_offsets:
                        logger.debug(
                            "[CTDB] Entry %s: no syndrome-matched offsets; trying fallback offsets %s.",
                            entry.entry_id,
                            list(fallback_offsets),
                        )
                        total_s = len(pcm_words) // 2
                        win_s = ctdb_window_samples(total_s)
                        seen_fb: set[int] = set()
                        fb_tested = 0
                        for fb_off in fallback_offsets:
                            if fb_off in seen_fb or abs(fb_off) >= CTDB_MARGIN_SAMPLES:
                                continue
                            seen_fb.add(fb_off)
                            start_s = CTDB_MARGIN_SAMPLES + fb_off
                            if start_s < 0 or start_s + win_s > total_s:
                                continue
                            if cancel_event and cancel_event.is_set():
                                return CTDBRepairOutcome(success=False, error_message="Cancelled during repair")
                            fb_tested += 1
                            if compute_ctdb_crc32(pcm_words, fb_off) == entry.crc32:
                                logger.info(
                                    "[CTDB] Verification Result: BIT-PERFECT "
                                    "(entry=%s, offset=%d, confidence=%d, DB match CRC32=%08X, "
                                    "repaired=False, sectors_fixed=0).",
                                    entry.entry_id,
                                    fb_off,
                                    entry.confidence,
                                    entry.crc32,
                                )
                                return CTDBRepairOutcome(
                                    success=True,
                                    verified=True,
                                    repaired=False,
                                    matched_offset=fb_off,
                                    confidence=entry.confidence,
                                    matched_crc32=entry.crc32,
                                )
                            fb_outcome = _attempt_repair_with_entry_at_offset(
                                pcm_words,
                                entry,
                                parity_mat,
                                fb_off,
                                audio_track_spans,
                                cancel_event=cancel_event,
                                max_uncorrectable_cols=2,
                            )
                            if fb_outcome is None and cancel_event and cancel_event.is_set():
                                return CTDBRepairOutcome(success=False, error_message="Cancelled during repair")
                            if fb_outcome and fb_outcome.success and fb_outcome.repaired:
                                pcm_full.flush()
                                for t_num, t_path, t_start_s, t_end_s in track_spans:
                                    if t_num in fb_outcome.repaired_tracks:
                                        slice_words = pcm_full[t_start_s * 2 : t_end_s * 2]
                                        remux_pcm_to_flac(slice_words, t_path, cancel_event=cancel_event)
                                return fb_outcome
                        if fb_tested:
                            logger.debug(
                                "[CTDB] Entry %s: exhausted %d fallback offset(s) without verification or repair.",
                                entry.entry_id,
                                fb_tested,
                            )
                    had_offset_mismatch = True
                    continue

                for off in offsets:
                    if cancel_event and cancel_event.is_set():
                        return CTDBRepairOutcome(success=False, error_message="Cancelled during repair")
                    if compute_ctdb_crc32(pcm_words, off) == entry.crc32:
                        logger.info(
                            "[CTDB] Verification Result: BIT-PERFECT "
                            "(entry=%s, offset=%d, confidence=%d, DB match CRC32=%08X, "
                            "repaired=False, sectors_fixed=0).",
                            entry.entry_id,
                            off,
                            entry.confidence,
                            entry.crc32,
                        )
                        return CTDBRepairOutcome(
                            success=True,
                            verified=True,
                            repaired=False,
                            matched_offset=off,
                            confidence=entry.confidence,
                            matched_crc32=entry.crc32,
                        )
                    if parity_mat is None or not entry.can_repair:
                        had_no_parity = True
                        continue
                    outcome = _attempt_repair_with_entry_at_offset(
                        pcm_words,
                        entry,
                        parity_mat,
                        off,
                        audio_track_spans,
                        cancel_event=cancel_event,
                    )
                    if outcome and outcome.success and outcome.repaired:
                        pcm_full.flush()
                        for t_num, t_path, t_start_s, t_end_s in track_spans:
                            if t_num in outcome.repaired_tracks:
                                slice_words = pcm_full[t_start_s * 2 : t_end_s * 2]
                                remux_pcm_to_flac(slice_words, t_path, cancel_event=cancel_event)
                        return outcome
                    if outcome and outcome.error_message:
                        err_low = outcome.error_message.lower()
                        if "exceed" in err_low and not exceeded_budget_error:
                            exceeded_budget_error = outcome.error_message
                        elif "post-repair crc mismatch" in err_low and not crc_mismatch_error:
                            crc_mismatch_error = outcome.error_message
                        else:
                            last_attempt_error = outcome.error_message

            if exceeded_budget_error:
                failure_reason = exceeded_budget_error
            elif crc_mismatch_error:
                failure_reason = crc_mismatch_error
            elif last_attempt_error:
                failure_reason = last_attempt_error
            elif had_no_parity:
                failure_reason = "Disc found in CTDB, but no parity records are available for repair."
            elif had_offset_mismatch:
                failure_reason = "Could not synchronize sample offset with CTDB database."

            logger.warning("[CTDB] Verification/repair failed: %s", failure_reason)
            return CTDBRepairOutcome(
                success=False,
                error_message=failure_reason,
            )
        except InterruptedError:
            return CTDBRepairOutcome(success=False, error_message="Cancelled during FLAC remux")
        except Exception as exc:
            return CTDBRepairOutcome(success=False, error_message=f"CTDB repair error: {exc}")
        finally:
            del pcm_words
            del pcm_full
