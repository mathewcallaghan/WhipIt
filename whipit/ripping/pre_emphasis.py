"""CD pre-emphasis flag detection via cdrdao TOC/subcode scan and CUE/log parsing."""

from __future__ import annotations

import logging
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from whipit.config import release_drive_locks
from whipit.metadata.discid import CdrdaoSubcodeMetadata, parse_cdrdao_subcode_metadata
from whipit.models import DiscTOCInfo
from whipit.ripping.raw import _RE_TOC_TRACK, _terminate_proc_group
from whipit.ripping.reports import parse_cdrdao_toc_info

logger = logging.getLogger(__name__)

_RE_TOC_PRE_EMPHASIS = re.compile(r"^PRE_EMPHASIS\b", re.IGNORECASE)
_RE_CUE_TRACK = re.compile(r"^\s*TRACK\s+(\d+)\s+(\S+)", re.IGNORECASE)
_RE_CUE_FLAGS_PRE = re.compile(r"^\s*FLAGS\b.*\bPRE\b", re.IGNORECASE)
_RE_LOG_YAML_TRACK = re.compile(r"^\s*(\d{1,2})\s*:\s*$")
_RE_LOG_CLASSIC_TRACK = re.compile(r"^\s*Track\s+(\d+)\b", re.IGNORECASE)
_RE_LOG_FILENAME = re.compile(r"^\s*Filename\s*:\s*(.+)$", re.IGNORECASE)
_RE_LOG_FILENAME_NUM = re.compile(r"^(\d+)[.\s_-]")
_RE_LOG_PRE_EMPHASIS = re.compile(r"^\s*(?:-\s*)?Pre-?emphasis\s*:\s*(?:yes|true)\b", re.IGNORECASE)


@dataclass(frozen=True)
class PreEmphasisResult:
    tracks: List[int] = field(default_factory=list)
    source: Optional[str] = None
    scan_performed: bool = False
    cancelled: bool = False
    timed_out: bool = False
    error_message: Optional[str] = None
    toc: Optional[DiscTOCInfo] = None
    subcode: Optional[CdrdaoSubcodeMetadata] = None

    @property
    def has_pre_emphasis(self) -> bool:
        return bool(self.tracks)


def parse_cdrdao_pre_emphasis_toc(toc_path: Path) -> List[int]:
    """Parses audio track numbers with standalone PRE_EMPHASIS flags from a cdrdao .toc file."""
    if not toc_path.exists() or not toc_path.is_file():
        return []
    try:
        text = toc_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if not text.strip():
        return []

    flagged: List[int] = []
    cd_track_num = 0
    in_audio_track = False

    for raw_line in text.splitlines():
        line = re.sub(r"//.*$", "", raw_line).strip()
        if not line:
            continue

        m_tr = _RE_TOC_TRACK.match(line)
        if m_tr:
            cd_track_num += 1
            in_audio_track = m_tr.group(1).upper() == "AUDIO"
            continue

        if not in_audio_track:
            continue

        if _RE_TOC_PRE_EMPHASIS.match(line) and 1 <= cd_track_num <= 99:
            flagged.append(cd_track_num)

    return sorted(set(flagged))


def parse_cue_pre_emphasis(cue_path: Path) -> List[int]:
    """Parses audio track numbers with FLAGS PRE from a CUE sheet."""
    if not cue_path.exists() or not cue_path.is_file():
        return []
    try:
        text = cue_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if not text.strip():
        return []

    flagged: List[int] = []
    current_track: Optional[int] = None
    for raw_line in text.splitlines():
        m_tr = _RE_CUE_TRACK.match(raw_line)
        if m_tr:
            t_num = int(m_tr.group(1))
            mode = m_tr.group(2).upper()
            current_track = t_num if (mode == "AUDIO" and 1 <= t_num <= 99) else None
            continue
        if current_track is not None and _RE_CUE_FLAGS_PRE.match(raw_line):
            flagged.append(current_track)

    return sorted(set(flagged))


def parse_whipper_log_pre_emphasis(log_path: Path) -> List[int]:
    """Parses track numbers with Pre-emphasis: Yes/True from a Whipper rip log."""
    if not log_path.exists() or not log_path.is_file():
        return []
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if not text.strip():
        return []

    flagged: List[int] = []
    current_track: Optional[int] = None
    for raw_line in text.splitlines():
        m_yaml = _RE_LOG_YAML_TRACK.match(raw_line)
        if m_yaml:
            t_num = int(m_yaml.group(1))
            current_track = t_num if 1 <= t_num <= 99 else None
            continue

        m_cls = _RE_LOG_CLASSIC_TRACK.match(raw_line)
        if m_cls:
            t_num = int(m_cls.group(1))
            current_track = t_num if 1 <= t_num <= 99 else None
            continue

        m_fn = _RE_LOG_FILENAME.match(raw_line)
        if m_fn:
            fname = Path(m_fn.group(1).strip().strip("\"'")).name
            m_fnum = _RE_LOG_FILENAME_NUM.match(fname)
            if m_fnum:
                t_num = int(m_fnum.group(1))
                if 1 <= t_num <= 99:
                    current_track = t_num
            continue

        if current_track is not None and _RE_LOG_PRE_EMPHASIS.match(raw_line):
            flagged.append(current_track)

    return sorted(set(flagged))


def format_pre_emphasis_tracks(tracks: Sequence[int]) -> str:
    """Formats pre-emphasis track numbers into a concise human-readable range summary."""
    clean = sorted({int(t) for t in tracks if 1 <= int(t) <= 99})
    if not clean:
        return "Disc TOC"
    if len(clean) == 1:
        return f"Track {clean[0]}"

    ranges: List[str] = []
    start = prev = clean[0]
    for num in clean[1:]:
        if num == prev + 1:
            prev = num
        else:
            ranges.append(f"{start}–{prev}" if start != prev else str(start))
            start = prev = num
    ranges.append(f"{start}–{prev}" if start != prev else str(start))
    return f"Tracks {', '.join(ranges)}"


def detect_pre_emphasis(
    device_path: str,
    timeout: float = 30.0,
    stall_timeout: float = 15.0,
    cancel_event: Optional[threading.Event] = None,
    fast_toc: bool = True,
) -> PreEmphasisResult:
    """Executes cdrdao read-toc to detect CD pre-emphasis flags and subcode metadata."""
    if cancel_event and cancel_event.is_set():
        return PreEmphasisResult(scan_performed=False, cancelled=True, error_message="Pre-emphasis scan cancelled.")

    if not shutil.which("cdrdao"):
        logger.debug("[%s] cdrdao not found; skipping pre-emphasis scan", device_path)
        return PreEmphasisResult(scan_performed=False)

    proc: Optional[subprocess.Popen] = None
    cancelled = False
    timed_out = False
    error_msg: Optional[str] = None

    try:
        with tempfile.TemporaryDirectory(prefix="whipit_preemp_") as tmpdir:
            toc_path = Path(tmpdir) / "disc.toc"
            cmd = ["cdrdao", "read-toc", "--device", device_path]
            if fast_toc:
                cmd.append("--fast-toc")
            cmd.append(str(toc_path))
            logger.debug("[%s] Running pre-emphasis scan: %s", device_path, cmd)

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )

            line_queue: queue.Queue[Optional[str]] = queue.Queue()

            def _reader() -> None:
                if not proc or not proc.stdout:
                    line_queue.put(None)
                    return
                try:
                    for ln in iter(proc.stdout.readline, ""):
                        line_queue.put(ln)
                except Exception:
                    pass
                finally:
                    line_queue.put(None)

            reader_t = threading.Thread(target=_reader, daemon=True)
            reader_t.start()

            start_time = time.monotonic()
            last_output = start_time

            try:
                while True:
                    if cancel_event and cancel_event.is_set():
                        cancelled = True
                        break

                    now = time.monotonic()
                    if now - start_time >= timeout:
                        timed_out = True
                        error_msg = f"Pre-emphasis scan timed out after {timeout:.0f}s."
                        break

                    try:
                        ln = line_queue.get(timeout=0.2)
                    except queue.Empty:
                        if proc.poll() is not None:
                            reader_t.join(timeout=1.0)
                            while not line_queue.empty():
                                line_queue.get_nowait()
                            break
                        now = time.monotonic()
                        if now - start_time >= timeout:
                            timed_out = True
                            error_msg = f"Pre-emphasis scan timed out after {timeout:.0f}s."
                            break
                        if now - last_output >= stall_timeout:
                            timed_out = True
                            error_msg = f"Pre-emphasis scan stalled after {stall_timeout:.0f}s."
                            break
                        continue

                    if ln is None:
                        break
                    last_output = time.monotonic()

                if not cancelled and not timed_out:
                    try:
                        proc.wait(timeout=2.0)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
            finally:
                _terminate_proc_group(proc)
                if cancelled or timed_out:
                    release_drive_locks(device_path)

            rc = proc.returncode if proc.returncode is not None else 1
            if not cancelled and not timed_out and rc == 0 and toc_path.exists() and toc_path.stat().st_size > 0:
                tracks = parse_cdrdao_pre_emphasis_toc(toc_path)
                toc_info = parse_cdrdao_toc_info(toc_path)
                subcode_info = parse_cdrdao_subcode_metadata(toc_path)
                return PreEmphasisResult(
                    tracks=tracks,
                    source="Disc TOC / Subcode" if tracks else None,
                    scan_performed=True,
                    toc=toc_info,
                    subcode=subcode_info if subcode_info.has_meaningful_data else None,
                )

            if not cancelled and not timed_out and rc != 0 and not error_msg:
                error_msg = f"cdrdao read-toc exited with status {rc}"
            return PreEmphasisResult(
                scan_performed=not (cancelled or timed_out),
                cancelled=cancelled,
                timed_out=timed_out,
                error_message=error_msg,
            )
    except Exception as exc:
        logger.debug("[%s] Pre-emphasis scan failed: %s", device_path, exc)
        return PreEmphasisResult(scan_performed=False, error_message=str(exc))
