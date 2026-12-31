"""Emergency raw sector extraction fallback using cdrdao (--paranoia-mode 0) and FLAC slicing."""

from __future__ import annotations

import logging
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from whipit.config import release_drive_locks
from whipit.ripping.whipper import (
    DriveStallEvent,
    PreExtractionEvent,
    TrackProgressEvent,
    WhipperEvent,
)
from whipit.services.drive_service import reset_optical_drive
from whipit.validation.flac import write_flac_tags

logger = logging.getLogger(__name__)

CD_FRAME_BYTES = 2352
CD_FRAMES_PER_SEC = 75
RAW_WARNING_TAG = "Extracted via raw sector recovery pass"

_RE_TOC_TRACK = re.compile(r"^\s*TRACK\s+(\S+)", re.IGNORECASE)
_RE_TOC_FILE = re.compile(r'^\s*(?:AUDIOFILE|FILE)\s+"([^"]+)"\s*(.*)$', re.IGNORECASE)
_RE_MSF = re.compile(r"^(\d+):(\d{1,2}):(\d{1,2})$")
_RE_CDRDAO_TOC_ROW = re.compile(
    r"^\s*(\d+)\s+AUDIO\b.*?\(\s*(\d+)\s*\)\s+\d+:\d{2}:\d{2}\(\s*(\d+)\s*\)",
    re.IGNORECASE,
)
_RE_CDRDAO_COPY_RANGE = re.compile(
    r"Copying audio tracks\s+(\d+)-(\d+):.*?length\s+(\d+:\d{2}:\d{2})",
    re.IGNORECASE,
)
_RE_CDRDAO_TRACK_START = re.compile(
    r"^Track\s+(\d+)\.\.\.(?:\s*(\d{1,3}:\d{2}:\d{2}))?",
    re.IGNORECASE,
)
_RE_CDRDAO_TIMECODE = re.compile(r"^(\d{1,3}:\d{2}:\d{2})$")
_RE_CDRDAO_Q_CRC = re.compile(r"Found\s+(\d+)\s+Q\s+sub-channels?\s+with\s+CRC\s+errors", re.IGNORECASE)


@dataclass(frozen=True)
class RawTrackSlice:
    track_number: int
    segments: List[Tuple[int, Optional[int]]]


@dataclass
class RawExtractionResult:
    success: bool
    flac_files: List[Path] = field(default_factory=list)
    cue_path: Optional[Path] = None
    log_path: Optional[Path] = None
    cancelled: bool = False
    stalled: bool = False
    error_message: Optional[str] = None


def _msf_to_frames(time_spec: str) -> Optional[int]:
    if time_spec == "0":
        return 0
    m = _RE_MSF.fullmatch(time_spec.strip())
    if not m:
        return None
    mins, secs, frames = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return (mins * 60 + secs) * CD_FRAMES_PER_SEC + frames


def _msf_to_bytes(time_spec: str) -> Optional[int]:
    frames = _msf_to_frames(time_spec)
    return frames * CD_FRAME_BYTES if frames is not None else None


def _parse_offset_token(offset_spec: str) -> Optional[int]:
    clean = offset_spec.strip()
    if clean.startswith("#") and clean[1:].isdigit():
        return int(clean[1:])
    return _msf_to_bytes(clean)


def parse_cdrdao_toc(toc_path: Path) -> List[RawTrackSlice]:
    """Parses audio track byte offsets and lengths from a cdrdao .toc file."""
    if not toc_path.exists():
        return []

    slices: List[RawTrackSlice] = []
    cd_track_num = 0
    in_audio_track = False
    current_segments: List[Tuple[int, Optional[int]]] = []

    def _flush() -> None:
        if in_audio_track and current_segments:
            slices.append(RawTrackSlice(track_number=cd_track_num, segments=list(current_segments)))

    for raw_line in toc_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("//"):
            continue

        m_tr = _RE_TOC_TRACK.match(line)
        if m_tr:
            _flush()
            cd_track_num += 1
            in_audio_track = m_tr.group(1).upper() == "AUDIO"
            current_segments = []
            continue

        if not in_audio_track:
            continue

        m_file = _RE_TOC_FILE.match(line)
        if not m_file:
            continue

        rest = re.sub(r"//.*$", "", m_file.group(2)).strip()
        tokens = rest.split()
        byte_off: Optional[int] = 0
        byte_len: Optional[int] = None

        if len(tokens) >= 3 and tokens[0].startswith("#"):
            base = _parse_offset_token(tokens[0])
            rel = _parse_offset_token(tokens[1])
            byte_len = _msf_to_bytes(tokens[2])
            if base is None or rel is None:
                continue
            byte_off = base + rel
        elif len(tokens) == 2:
            byte_off = _parse_offset_token(tokens[0])
            byte_len = _msf_to_bytes(tokens[1])
            if byte_off is None:
                continue
        elif len(tokens) == 1:
            byte_off = _parse_offset_token(tokens[0])
            if byte_off is None:
                continue

        if byte_off is not None:
            current_segments.append((byte_off, byte_len))

    _flush()
    return slices


def _terminate_proc_group(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, OSError):
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
            try:
                proc.wait(timeout=2.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except OSError:
            pass


class RawSectorExtractor:
    """Executes raw sequential cdrdao read-cd extraction and slices tracks to FLAC."""

    def __init__(
        self,
        device_path: str,
        speed: Optional[int] = None,
        output_callback: Optional[Callable[[str], None]] = None,
        event_callback: Optional[Callable[[WhipperEvent], None]] = None,
        stall_warn_seconds: float = 30.0,
        stall_timeout_seconds: float = 60.0,
        heartbeat_interval_seconds: float = 5.0,
        drive_offset: int = 0,
        fallback_reason: Optional[str] = None,
    ) -> None:
        self.device_path = device_path
        self.speed = speed
        self.output_callback = output_callback or (lambda _line: None)
        self.event_callback = event_callback
        self.stall_warn_seconds = stall_warn_seconds
        self.stall_timeout_seconds = stall_timeout_seconds
        self.heartbeat_interval_seconds = heartbeat_interval_seconds
        self.drive_offset = int(drive_offset)
        self.fallback_reason = (fallback_reason or "").strip() or None
        self._last_q_crc_errors: Optional[int] = None

    @staticmethod
    def _get_active_wchan(proc: subprocess.Popen) -> Optional[str]:
        if proc.poll() is not None:
            return None
        wchan_file = Path("/proc") / str(proc.pid) / "wchan"
        try:
            if wchan_file.exists():
                wchan = wchan_file.read_text(errors="ignore").strip()
                if wchan and wchan != "0":
                    return wchan
        except OSError:
            pass
        return None

    def _emit_event(self, event: WhipperEvent) -> None:
        if self.event_callback is not None:
            self.event_callback(event)

    def _run_cdrdao(
        self,
        bin_path: Path,
        toc_path: Path,
        cancel_event: Optional[threading.Event],
    ) -> Tuple[int, bool, bool, str]:
        cmd = [
            "cdrdao",
            "read-cd",
            "--read-raw",
            "--paranoia-mode",
            "0",
            "--device",
            self.device_path,
        ]
        if self.speed:
            cmd.extend(["--rspeed", str(int(self.speed))])
        cmd.extend(["--datafile", str(bin_path), str(toc_path)])

        logger.debug(
            "[RawSectorExtractor] Spawning cdrdao: device=%s speed=%s cmd=%s cwd=%s",
            self.device_path,
            self.speed,
            cmd,
            bin_path.parent,
        )
        proc = subprocess.Popen(
            cmd,
            cwd=bin_path.parent,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=False,
            bufsize=0,
            start_new_session=True,
        )

        line_queue: queue.Queue[Optional[str]] = queue.Queue()

        def _reader() -> None:
            if not proc.stdout:
                line_queue.put(None)
                return
            raw_out = proc.stdout
            buf = bytearray()
            try:
                while True:
                    chunk = raw_out.read1(4096) if hasattr(raw_out, "read1") else raw_out.read(4096)
                    if not chunk:
                        break
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8", errors="replace")
                    buf.extend(chunk)
                    while True:
                        idx_r = buf.find(b"\r")
                        idx_n = buf.find(b"\n")
                        if idx_r == -1 and idx_n == -1:
                            break
                        if idx_r != -1 and idx_n != -1:
                            split_idx = min(idx_r, idx_n)
                        else:
                            split_idx = idx_r if idx_r != -1 else idx_n
                        segment = bytes(buf[:split_idx])
                        if split_idx == idx_r and split_idx + 1 < len(buf) and buf[split_idx + 1] == 10:
                            del buf[: split_idx + 2]
                        else:
                            del buf[: split_idx + 1]
                        text_line = segment.decode("utf-8", errors="replace").strip()
                        if text_line:
                            line_queue.put(text_line + "\n")
                if buf:
                    tail_line = bytes(buf).decode("utf-8", errors="replace").strip()
                    if tail_line:
                        line_queue.put(tail_line + "\n")
            except Exception:
                pass
            finally:
                line_queue.put(None)

        reader_t = threading.Thread(target=_reader, daemon=True)
        reader_t.start()

        last_output = time.monotonic()
        last_heartbeat_time = last_output
        last_timecode_log = 0.0
        last_progress_emit = 0.0
        last_bin_time = last_output
        last_bin_bytes = 0
        last_speed_x: Optional[float] = None
        warned_stall = False
        was_cancelled = False
        was_stalled = False
        tail_lines: List[str] = []

        self._last_q_crc_errors = None
        track_spans: dict[int, Tuple[int, int]] = {}
        first_track = 1
        total_tracks = 0
        total_frames = 0
        current_track: Optional[int] = None

        def _read_bin_bytes() -> int:
            try:
                return bin_path.stat().st_size if bin_path.exists() else 0
            except OSError:
                return 0

        def _sample_speed(now_ts: float, cur_bytes: int) -> Optional[float]:
            nonlocal last_bin_time, last_bin_bytes, last_speed_x
            dt = now_ts - last_bin_time
            if dt >= 1.0 and cur_bytes > last_bin_bytes:
                spd = (cur_bytes - last_bin_bytes) / (dt * 176400.0)
                last_bin_time = now_ts
                last_bin_bytes = cur_bytes
                if 0.1 <= spd <= 48.0:
                    last_speed_x = round(spd, 1)
            elif last_bin_bytes == 0 and cur_bytes > 0:
                last_bin_bytes = cur_bytes
                last_bin_time = now_ts
            return last_speed_x

        def _compute_percent(pos_frames: Optional[int], cur_bytes: int) -> float:
            if current_track is not None and current_track in track_spans:
                tr_start, tr_len = track_spans[current_track]
                if tr_len > 0:
                    if pos_frames is not None:
                        if pos_frames <= tr_len + 150:
                            return min(100.0, (pos_frames * 100.0) / tr_len)
                        if tr_start <= pos_frames <= tr_start + tr_len + 150:
                            return min(100.0, ((pos_frames - tr_start) * 100.0) / tr_len)
                    if cur_bytes > 0:
                        bin_frames = cur_bytes // CD_FRAME_BYTES
                        return max(0.0, min(100.0, ((bin_frames - tr_start) * 100.0) / tr_len))
            if total_frames > 0:
                if cur_bytes > 0:
                    return min(100.0, ((cur_bytes // CD_FRAME_BYTES) * 100.0) / total_frames)
                if pos_frames is not None:
                    return min(100.0, (pos_frames * 100.0) / total_frames)
            return 0.0

        def _handle_line(ln_text: str, now_ts: float) -> None:
            nonlocal first_track, total_tracks, total_frames, current_track
            nonlocal last_timecode_log, last_progress_emit
            clean = ln_text.strip()
            if not clean:
                return
            tail_lines.append(ln_text)
            if len(tail_lines) > 200:
                tail_lines.pop(0)

            m_tc = _RE_CDRDAO_TIMECODE.fullmatch(clean)
            if m_tc:
                pos_frames = _msf_to_frames(m_tc.group(1))
                cur_bytes = _read_bin_bytes()
                spd_x = _sample_speed(now_ts, cur_bytes)
                pct = _compute_percent(pos_frames, cur_bytes)
                eff_tot = total_tracks or (max(track_spans) if track_spans else 0)
                if now_ts - last_progress_emit >= 0.5:
                    last_progress_emit = now_ts
                    self.output_callback(ln_text)
                    if current_track is not None and eff_tot > 0:
                        self._emit_event(
                            TrackProgressEvent(
                                current_track=current_track,
                                total_tracks=eff_tot,
                                percent=pct,
                                phase="Raw Rescue",
                                speed_x=spd_x,
                            )
                        )
                if now_ts - last_timecode_log >= 5.0:
                    last_timecode_log = now_ts
                    tr_label = f"Track {current_track}/{eff_tot}" if (current_track and eff_tot) else "Extracting"
                    mb_done = cur_bytes / (1024.0 * 1024.0)
                    spd_note = f" @ {spd_x:.1f}x" if spd_x is not None else ""
                    logger.debug(
                        "[cdrdao %s] %s: %s (%.0f%%, %.1f MB%s)",
                        self.device_path,
                        tr_label,
                        clean,
                        pct,
                        mb_done,
                        spd_note,
                    )
                return

            logger.debug("[cdrdao %s] %s", self.device_path, clean)
            self.output_callback(ln_text)

            m_row = _RE_CDRDAO_TOC_ROW.match(clean)
            if m_row:
                t_num = int(m_row.group(1))
                track_spans[t_num] = (int(m_row.group(2)), int(m_row.group(3)))
                total_tracks = max(total_tracks, len(track_spans))
                return

            m_copy = _RE_CDRDAO_COPY_RANGE.search(clean)
            if m_copy:
                first_track = int(m_copy.group(1))
                last_tr = int(m_copy.group(2))
                total_tracks = max(1, last_tr - first_track + 1)
                parsed_frames = _msf_to_frames(m_copy.group(3))
                if parsed_frames:
                    total_frames = parsed_frames
                return

            m_tr = _RE_CDRDAO_TRACK_START.match(clean)
            if m_tr:
                current_track = int(m_tr.group(1))
                eff_tot = total_tracks or (max(track_spans) if track_spans else current_track)
                pos_frames = _msf_to_frames(m_tr.group(2)) if m_tr.group(2) else None
                cur_bytes = _read_bin_bytes()
                pct = _compute_percent(pos_frames, cur_bytes)
                spd_x = _sample_speed(now_ts, cur_bytes)
                last_progress_emit = now_ts
                self._emit_event(
                    TrackProgressEvent(
                        current_track=current_track,
                        total_tracks=max(eff_tot, current_track),
                        percent=pct,
                        phase="Raw Rescue",
                        speed_x=spd_x,
                    )
                )
                return

            m_qcrc = _RE_CDRDAO_Q_CRC.search(clean)
            if m_qcrc:
                self._last_q_crc_errors = int(m_qcrc.group(1))
                return

            if "reading toc" in clean.lower():
                self._emit_event(PreExtractionEvent(phase="Raw Rescue: Reading TOC & track table..."))

        try:
            while True:
                if cancel_event and cancel_event.is_set():
                    was_cancelled = True
                    break
                try:
                    ln = line_queue.get(timeout=0.25)
                except queue.Empty:
                    if proc.poll() is not None:
                        reader_t.join(timeout=1.0)
                        drain_ts = time.monotonic()
                        while not line_queue.empty():
                            leftover = line_queue.get_nowait()
                            if leftover:
                                _handle_line(leftover, drain_ts)
                        break
                    now = time.monotonic()
                    elapsed_silent = now - last_output
                    if elapsed_silent >= self.stall_timeout_seconds:
                        was_stalled = True
                        logger.debug(
                            "[RawSectorExtractor] Stall timeout reached (%.1fs, track=%s, device=%s). Terminating cdrdao.",
                            elapsed_silent,
                            current_track,
                            self.device_path,
                        )
                        break
                    if (
                        self.stall_timeout_seconds > self.stall_warn_seconds
                        and elapsed_silent >= self.stall_warn_seconds
                        and not warned_stall
                    ):
                        warned_stall = True
                        wchan = self._get_active_wchan(proc)
                        logger.debug(
                            "[RawSectorExtractor] Stall warning threshold reached (%.1fs, track=%s, device=%s, wchan=%s)",
                            elapsed_silent,
                            current_track,
                            self.device_path,
                            wchan,
                        )
                        self._emit_event(
                            DriveStallEvent(
                                seconds_stalled=elapsed_silent,
                                wchan=wchan,
                                track_number=current_track,
                            )
                        )
                    if (
                        elapsed_silent >= self.heartbeat_interval_seconds
                        and (now - last_heartbeat_time) >= self.heartbeat_interval_seconds
                    ):
                        last_heartbeat_time = now
                        wchan = self._get_active_wchan(proc)
                        wchan_note = f", wchan={wchan}" if wchan else ""
                        logger.debug(
                            "[RawSectorExtractor] Waiting for drive sector response on %s (%ds elapsed%s)...",
                            self.device_path,
                            int(elapsed_silent),
                            wchan_note,
                        )
                        self.output_callback(
                            f"[RawSectorExtractor] Waiting for drive sector response on "
                            f"{self.device_path} ({int(elapsed_silent)}s elapsed{wchan_note})...\n"
                        )
                    continue

                if ln is None:
                    break
                now = time.monotonic()
                last_output = now
                last_heartbeat_time = now
                warned_stall = False
                _handle_line(ln, now)
        finally:
            _terminate_proc_group(proc)
            if was_cancelled or was_stalled or proc.returncode != 0:
                release_drive_locks(self.device_path)
                reset_optical_drive(self.device_path)

        rc = proc.returncode if proc.returncode is not None else 1
        logger.debug(
            "[RawSectorExtractor] Finished device=%s rc=%s cancelled=%s stalled=%s bin_bytes=%d",
            self.device_path,
            rc,
            was_cancelled,
            was_stalled,
            _read_bin_bytes(),
        )
        return rc, was_cancelled, was_stalled, "".join(tail_lines[-20:]).strip()

    def _encode_slice_to_flac(
        self,
        bin_path: Path,
        bin_size: int,
        track_slice: RawTrackSlice,
        out_flac: Path,
        cancel_event: Optional[threading.Event],
    ) -> bool:
        cmd = [
            "flac",
            "--silent",
            "--force",
            "--force-raw-format",
            "--endian=big",
            "--sign=signed",
            "--channels=2",
            "--bps=16",
            "--sample-rate=44100",
            "-o",
            str(out_flac),
            "-",
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            stdin = proc.stdin
            assert stdin is not None

            def _write_silence(num_bytes: int) -> bool:
                if num_bytes <= 0:
                    return True
                zeros = b"\x00" * min(65536, num_bytes)
                rem = num_bytes
                while rem > 0:
                    if cancel_event and cancel_event.is_set():
                        proc.terminate()
                        return False
                    step = min(len(zeros), rem)
                    stdin.write(zeros if step == len(zeros) else zeros[:step])
                    rem -= step
                return True

            byte_shift = self.drive_offset * 4
            with open(bin_path, "rb") as bin_fh:
                for offset, length in track_slice.segments:
                    if offset >= bin_size:
                        continue
                    target_len = (bin_size - offset) if length is None else length
                    target_len -= target_len % 4
                    if target_len <= 0:
                        continue

                    raw_start = offset + byte_shift
                    raw_end = raw_start + target_len

                    pad_lead = min(target_len, max(0, -raw_start))
                    pad_lead -= pad_lead % 4

                    read_start = max(0, raw_start)
                    read_end = min(bin_size, raw_end)
                    to_read = max(0, read_end - read_start)
                    to_read -= to_read % 4

                    pad_trail = max(0, target_len - pad_lead - to_read)
                    pad_trail -= pad_trail % 4

                    if not _write_silence(pad_lead):
                        return False

                    bytes_read = 0
                    if to_read > 0:
                        bin_fh.seek(read_start)
                        remaining = to_read
                        while remaining > 0:
                            if cancel_event and cancel_event.is_set():
                                proc.terminate()
                                return False
                            chunk = bin_fh.read(min(65536, remaining))
                            if not chunk:
                                break
                            usable = len(chunk) - (len(chunk) % 4)
                            if usable > 0:
                                stdin.write(chunk[:usable])
                                bytes_read += usable
                            remaining -= len(chunk)

                    actual_trail = max(0, target_len - pad_lead - bytes_read)
                    actual_trail -= actual_trail % 4
                    if not _write_silence(actual_trail):
                        return False
            stdin.close()
            _, _err = proc.communicate(timeout=120.0)
            return proc.returncode == 0 and out_flac.exists() and out_flac.stat().st_size > 0
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                pass
            out_flac.unlink(missing_ok=True)
            return False

    def run_raw_extraction(
        self,
        stage_dir: Path,
        cancel_event: Optional[threading.Event] = None,
    ) -> RawExtractionResult:
        if not shutil.which("cdrdao"):
            return RawExtractionResult(
                success=False,
                error_message="cdrdao executable not found in PATH.",
            )

        stage_dir.mkdir(parents=True, exist_ok=True)
        bin_path = stage_dir / "raw_recovery.bin"
        toc_path = stage_dir / "raw_recovery.toc"

        try:
            rc, was_cancelled, was_stalled, tail = self._run_cdrdao(bin_path, toc_path, cancel_event)
            if was_cancelled:
                return RawExtractionResult(success=False, cancelled=True, error_message="Raw extraction cancelled.")
            if was_stalled:
                return RawExtractionResult(
                    success=False,
                    stalled=True,
                    error_message="cdrdao raw extraction stalled waiting for optical drive.",
                )
            if rc != 0 or not bin_path.exists() or not toc_path.exists():
                return RawExtractionResult(
                    success=False,
                    error_message=f"cdrdao raw extraction failed (exit {rc}): {tail}" if tail else f"cdrdao exited {rc}",
                )

            slices = parse_cdrdao_toc(toc_path)
            if not slices:
                return RawExtractionResult(
                    success=False,
                    error_message="No audio tracks found in cdrdao TOC output.",
                )

            bin_size = bin_path.stat().st_size
            flac_files: List[Path] = []
            for track_slice in slices:
                if cancel_event and cancel_event.is_set():
                    return RawExtractionResult(success=False, cancelled=True, error_message="Raw extraction cancelled.")
                out_flac = stage_dir / f"{track_slice.track_number:02d}.flac"
                logger.debug(
                    "[RawSectorExtractor] Encoding raw track %d/%d to %s",
                    track_slice.track_number,
                    len(slices),
                    out_flac.name,
                )
                self._emit_event(
                    PreExtractionEvent(
                        phase=f"Raw Rescue: Encoding track {track_slice.track_number} of {len(slices)} to FLAC..."
                    )
                )
                self.output_callback(f"Encoding raw track {track_slice.track_number} to {out_flac.name}...\n")
                if not self._encode_slice_to_flac(bin_path, bin_size, track_slice, out_flac, cancel_event):
                    if cancel_event and cancel_event.is_set():
                        return RawExtractionResult(success=False, cancelled=True, error_message="Raw extraction cancelled.")
                    return RawExtractionResult(
                        success=False,
                        error_message=f"Failed encoding raw slice for track {track_slice.track_number}.",
                    )
                write_flac_tags(
                    out_flac,
                    {
                        "TRACKNUMBER": str(track_slice.track_number),
                        "WARNING": RAW_WARNING_TAG,
                    },
                )
                flac_files.append(out_flac)

            from whipit.ripping.pre_emphasis import parse_cdrdao_pre_emphasis_toc

            pe_tracks = set(parse_cdrdao_pre_emphasis_toc(toc_path))
            cue_path = stage_dir / "raw_recovery.cue"
            cue_lines = ['PERFORMER "Unknown Artist"', 'TITLE "Unknown Album"']
            for idx, flac_file in enumerate(flac_files):
                t_num = slices[idx].track_number
                cue_lines.append(f'FILE "{flac_file.name}" WAVE')
                cue_lines.append(f"  TRACK {t_num:02d} AUDIO")
                if t_num in pe_tracks:
                    cue_lines.append("    FLAGS PRE")
                cue_lines.append("    INDEX 01 00:00:00")
            cue_path.write_text("\n".join(cue_lines) + "\n", encoding="utf-8")

            speed_lbl = f"{int(self.speed)}x" if self.speed else "Auto"
            trigger_lbl = (
                f"Fallback after whipper error ({self.fallback_reason})"
                if self.fallback_reason
                else "Direct raw sector recovery"
            )
            drive_parts = [
                f"Drive: {self.device_path}",
                f"Read speed: {speed_lbl}",
                f"Calibrated offset: {self.drive_offset:+d}",
            ]
            if self._last_q_crc_errors is not None:
                drive_parts.append(f"Q sub-channel CRC errors: {self._last_q_crc_errors}")
            log_path = stage_dir / "raw_recovery.log"
            log_lines = [
                "WhipIt emergency raw sector recovery log — NOT produced by whipper; no AccurateRip verification.",
                "Extraction method: Raw sector recovery (cdrdao --read-raw --paranoia-mode 0)",
                f"Trigger: {trigger_lbl}",
                " | ".join(drive_parts),
                "Health status: Extraction completed via raw sector recovery (unverified)",
                "AccurateRip summary: Unverified (Raw sector recovery)",
            ]
            for flac_file in flac_files:
                log_lines.append(f"Filename: {flac_file.name}")
                log_lines.append("Status: Not verified")
            log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

            return RawExtractionResult(
                success=True,
                flac_files=flac_files,
                cue_path=cue_path,
                log_path=log_path,
            )
        finally:
            bin_path.unlink(missing_ok=True)
            toc_path.unlink(missing_ok=True)
