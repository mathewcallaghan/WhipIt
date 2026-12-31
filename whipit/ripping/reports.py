"""Log, TOC, and metadata report parsers for Whipper, cdrdao, and CUE sheets."""

from __future__ import annotations

import re
import urllib.parse
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from whipit.models import DiscTOCInfo

_RE_TOC_LINE_TRACK = re.compile(r"^\s*TRACK\s+(\S+)", re.IGNORECASE)
_RE_TOC_LINE_FILE = re.compile(r'^\s*(?:AUDIOFILE|FILE)\s+"([^"]+)"\s*(.*)$', re.IGNORECASE)
_RE_TOC_SILENCE = re.compile(r"^\s*SILENCE\s+(\d+:\d{1,2}:\d{1,2})\b", re.IGNORECASE)
_RE_TOC_PREGAP = re.compile(r"^\s*PREGAP\s+(\d+:\d{1,2}:\d{1,2})\b", re.IGNORECASE)
_RE_TOC_START = re.compile(r"^\s*START\s+(\d+:\d{1,2}:\d{1,2})\b", re.IGNORECASE)
_RE_MSF_COLON = re.compile(r"^(\d+):(\d{1,2}):(\d{1,2})$")

_RE_LOG_YAML_TRACK = re.compile(r"^\s*(\d{1,2})\s*:\s*$")
_RE_LOG_CLASSIC_TRACK = re.compile(r"^\s*Track\s+(\d{1,2})\b", re.IGNORECASE)
_RE_LOG_FILENAME = re.compile(r"^\s*Filename\s*[: ]\s*(.+)$", re.IGNORECASE)
_RE_LOG_FILENAME_NUM = re.compile(r"^(\d+)[.\s_-]")
_RE_AR_VERSION = re.compile(r"\baccuraterip\s+(v[12])\b", re.IGNORECASE)
_RE_AR_CONFIDENCE = re.compile(r"\bconfidence\s*[:=]?\s*(\d+(?:\s*/\s*\d+)?)\b", re.IGNORECASE)
_RE_AR_LOCAL_CRC = re.compile(
    r"\b(?:local|copy|accuraterip)\s+crc(?:32)?\s*[:=]?\s*([0-9a-f]{8})\b",
    re.IGNORECASE,
)
_RE_AR_DB_CRC = re.compile(
    r"\b(?:remote|db|database|expected)\s+crc(?:32)?\s*[:=]?\s*([0-9a-f]{8})\b",
    re.IGNORECASE,
)


def parse_cue_expected_tracks(cue_path: Path) -> int:
    if not cue_path.exists():
        return 0
    count = 0
    for line in cue_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if re.match(r"^\s*TRACK\s+\d+\s+AUDIO", line, re.IGNORECASE):
            count += 1
    return count


def _last_match(pattern: str, content: str) -> Optional[str]:
    found = re.findall(pattern, content, re.MULTILINE)
    return found[-1].strip() if found else None


def parse_whipper_report(report_path: Path) -> Tuple[str, str, int, int]:
    """Extract (health_status, accuraterip_summary, ok_tracks, listed_tracks)."""
    if not report_path.exists():
        return "Unknown", "Unknown", 0, 0

    content = report_path.read_text(encoding="utf-8", errors="replace")

    health = _last_match(r"^\s*Health status:\s*(.+)$", content) or "Unknown"
    accuraterip = _last_match(r"^\s*AccurateRip summary:\s*(.+)$", content) or "Unknown"

    ok_tracks = len(re.findall(r"^\s*Status:\s*Copy OK", content, re.MULTILINE))
    listed_tracks = len(re.findall(r"^\s*Filename:", content, re.MULTILINE))

    return health, accuraterip, ok_tracks, listed_tracks


def _classify_ar_line(text: str) -> Optional[str]:
    low = text.lower()
    if any(
        tok in low
        for tok in (
            "not present in accuraterip",
            "not found in accuraterip",
            "not in accuraterip",
            "not present in database",
            "not found in database",
            "not in database",
            "no match",
        )
    ):
        return "no_match"
    if any(
        tok in low
        for tok in (
            "cannot be verified as accurate",
            "not accurate",
            "not accurately ripped",
            "did not match",
            "mismatch",
            "had mismatches",
        )
    ):
        return "mismatch"
    if any(
        tok in low
        for tok in (
            "found exact match",
            "accurately ripped",
            "verified as accurate",
            "exact match",
        )
    ):
        return "accurate"
    return None


def parse_whipper_track_statuses(report_path: Path) -> Dict[int, str]:
    """Parses per-track AccurateRip verdicts ('accurate', 'mismatch', 'no_match') from a Whipper log."""
    if not report_path.exists() or not report_path.is_file():
        return {}
    try:
        content = report_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}

    statuses: Dict[int, str] = {}
    current_track: Optional[int] = None
    in_ar_section = False
    priority = {"no_match": 1, "mismatch": 2, "accurate": 3}

    for raw_line in content.splitlines():
        m_yaml = _RE_LOG_YAML_TRACK.match(raw_line)
        if m_yaml:
            t_num = int(m_yaml.group(1))
            if 1 <= t_num <= 99:
                current_track = t_num
                in_ar_section = False
            continue

        m_cls = _RE_LOG_CLASSIC_TRACK.match(raw_line)
        if m_cls:
            t_num = int(m_cls.group(1))
            if 1 <= t_num <= 99:
                current_track = t_num
                in_ar_section = False
            continue

        m_fn = _RE_LOG_FILENAME.match(raw_line)
        if m_fn:
            fname = Path(m_fn.group(1).strip().strip("\"'")).name
            m_fnum = _RE_LOG_FILENAME_NUM.match(fname)
            if m_fnum:
                t_num = int(m_fnum.group(1))
                if 1 <= t_num <= 99:
                    current_track = t_num
                    in_ar_section = False
            continue

        if current_track is None:
            continue

        stripped = raw_line.strip()
        low = stripped.lower()
        if low.startswith("accuraterip"):
            in_ar_section = True
            verdict = _classify_ar_line(stripped)
        elif in_ar_section and ("result:" in low or "accuraterip" in low):
            verdict = _classify_ar_line(stripped)
        elif "accuraterip" in low and "summary" not in low:
            verdict = _classify_ar_line(stripped)
        else:
            if stripped and not raw_line.startswith((" ", "\t")):
                in_ar_section = False
            verdict = None

        if verdict:
            prev = statuses.get(current_track)
            if prev is None or priority[verdict] > priority[prev]:
                statuses[current_track] = verdict

    return dict(sorted(statuses.items()))


def parse_whipper_accuraterip_details(report_path: Path) -> Dict[int, Dict[str, Optional[str]]]:
    """Parses per-track AccurateRip details (status, version, confidence, local/db CRC32) when present."""
    if not report_path.exists() or not report_path.is_file():
        return {}
    try:
        content = report_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}

    details: Dict[int, Dict[str, Optional[str]]] = {}
    current_track: Optional[int] = None
    in_ar_section = False
    sec_version: Optional[str] = None
    sec_confidence: Optional[str] = None
    sec_local_crc: Optional[str] = None
    sec_db_crc: Optional[str] = None
    active_entry: Optional[Dict[str, Optional[str]]] = None
    priority = {"no_match": 1, "mismatch": 2, "accurate": 3}

    def _reset_section(ver: Optional[str] = None) -> None:
        nonlocal sec_version, sec_confidence, sec_local_crc, sec_db_crc, active_entry
        sec_version = ver
        sec_confidence = None
        sec_local_crc = None
        sec_db_crc = None
        active_entry = None

    for raw_line in content.splitlines():
        m_yaml = _RE_LOG_YAML_TRACK.match(raw_line)
        if m_yaml:
            t_num = int(m_yaml.group(1))
            if 1 <= t_num <= 99:
                current_track = t_num
                in_ar_section = False
                _reset_section()
            continue

        m_cls = _RE_LOG_CLASSIC_TRACK.match(raw_line)
        if m_cls:
            t_num = int(m_cls.group(1))
            if 1 <= t_num <= 99:
                current_track = t_num
                in_ar_section = False
                _reset_section()
            continue

        m_fn = _RE_LOG_FILENAME.match(raw_line)
        if m_fn:
            fname = Path(m_fn.group(1).strip().strip("\"'")).name
            m_fnum = _RE_LOG_FILENAME_NUM.match(fname)
            if m_fnum:
                t_num = int(m_fnum.group(1))
                if 1 <= t_num <= 99:
                    current_track = t_num
                    in_ar_section = False
                    _reset_section()
            continue

        if current_track is None:
            continue

        stripped = raw_line.strip()
        low = stripped.lower()
        verdict: Optional[str] = None
        if low.startswith("accuraterip"):
            in_ar_section = True
            m_ver = _RE_AR_VERSION.search(stripped)
            _reset_section(m_ver.group(1).lower() if m_ver else sec_version)
            verdict = _classify_ar_line(stripped)
        elif in_ar_section and ("result:" in low or "accuraterip" in low):
            verdict = _classify_ar_line(stripped)
        elif "accuraterip" in low and "summary" not in low:
            m_ver = _RE_AR_VERSION.search(stripped)
            if m_ver:
                sec_version = m_ver.group(1).lower()
            verdict = _classify_ar_line(stripped)
        elif in_ar_section and stripped and not raw_line.startswith((" ", "\t")):
            in_ar_section = False
            _reset_section()
            continue

        if in_ar_section or verdict is not None:
            m_conf = _RE_AR_CONFIDENCE.search(stripped)
            if m_conf:
                sec_confidence = re.sub(r"\s+", "", m_conf.group(1))
                if active_entry is not None:
                    active_entry["confidence"] = sec_confidence
            m_loc = _RE_AR_LOCAL_CRC.search(stripped)
            if m_loc:
                sec_local_crc = m_loc.group(1).upper()
                if active_entry is not None:
                    active_entry["local_crc"] = sec_local_crc
            m_db = _RE_AR_DB_CRC.search(stripped)
            if m_db:
                sec_db_crc = m_db.group(1).upper()
                if active_entry is not None:
                    active_entry["db_crc"] = sec_db_crc

        if verdict:
            prev = details.get(current_track)
            prev_status = prev["status"] if prev else None
            should_replace = (
                prev is None
                or prev_status is None
                or priority[verdict] > priority[prev_status]
                or (priority[verdict] == priority[prev_status] and sec_version == "v2")
            )
            if should_replace:
                entry: Dict[str, Optional[str]] = {
                    "status": verdict,
                    "version": sec_version,
                    "confidence": sec_confidence,
                    "local_crc": sec_local_crc,
                    "db_crc": sec_db_crc,
                }
                details[current_track] = entry
                active_entry = entry

    return dict(sorted(details.items()))


def _msf_to_frames(spec: str) -> Optional[int]:
    m = _RE_MSF_COLON.fullmatch(spec.strip())
    if not m:
        return None
    mins, secs, frames = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if secs >= 60 or frames >= 75:
        return None
    return (mins * 60 + secs) * 75 + frames


def parse_toc_from_mb_lookup_url(lookup_url: Optional[str]) -> Optional[DiscTOCInfo]:
    """Parses Red Book TOC frame offsets from a MusicBrainz cdtoc/attach lookup URL."""
    if not lookup_url:
        return None
    try:
        parsed = urllib.parse.urlsplit(lookup_url.strip())
        qs = urllib.parse.parse_qs(parsed.query)
        raw_toc = (qs.get("toc") or [""])[0].strip()
        if not raw_toc:
            return None
        tokens = [int(tok) for tok in re.split(r"[\s+]+", raw_toc) if tok]
        if len(tokens) < 4:
            return None
        first_track, last_track, leadout = tokens[0], tokens[1], tokens[2]
        offsets = tokens[3:]
        expected = last_track - first_track + 1
        if expected <= 0 or len(offsets) != expected:
            return None
        pregap = max(0, offsets[0] - 150) if first_track == 1 and offsets[0] > 150 else 0
        return DiscTOCInfo(
            first_track=first_track,
            last_audio_track=last_track,
            track_offsets=offsets,
            leadout_offset=leadout,
            pregap_frames=pregap,
        )
    except (ValueError, TypeError):
        return None


def parse_toc_from_whipper_log(log_path: Path) -> Optional[DiscTOCInfo]:
    """Parses TOC frame offsets from Whipper's YAML TOC section if present."""
    if not log_path.exists() or not log_path.is_file():
        return None
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    in_toc = False
    toc_indent = -1
    cur_track: Optional[int] = None
    entries: Dict[int, Dict[str, object]] = {}

    for raw_line in lines:
        if not raw_line.strip():
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()

        if not in_toc:
            if stripped == "TOC:":
                in_toc = True
                toc_indent = indent
            continue

        if indent <= toc_indent:
            break

        m_tr = _RE_LOG_YAML_TRACK.match(raw_line)
        if m_tr:
            t_num = int(m_tr.group(1))
            if 1 <= t_num <= 99:
                cur_track = t_num
                entries[cur_track] = {}
            continue

        if cur_track is None:
            continue

        if ":" in stripped:
            key, val = stripped.split(":", 1)
            entries[cur_track][key.strip().lower()] = val.strip()

    if not entries:
        return None

    ordered = sorted(entries.items())
    audio_tracks: List[Tuple[int, int, int]] = []
    data_track_offset: Optional[int] = None

    for t_num, fields in ordered:
        start_raw = str(fields.get("start sector", ""))
        end_raw = str(fields.get("end sector", ""))
        if not (start_raw.isdigit() and end_raw.isdigit()):
            continue
        start_sec = int(start_raw)
        end_sec = int(end_raw)
        tr_type = str(fields.get("type", "") or fields.get("mode", "")).lower()
        is_data = "data" in tr_type or "mode" in tr_type
        if not is_data and audio_tracks and start_sec > audio_tracks[-1][2] + 1500:
            is_data = True
        if is_data:
            if data_track_offset is None:
                data_track_offset = start_sec + 150
            continue
        audio_tracks.append((t_num, start_sec, end_sec))

    if not audio_tracks:
        return None

    first_track = audio_tracks[0][0]
    last_audio = audio_tracks[-1][0]
    offsets = [start_sec + 150 for _, start_sec, _ in audio_tracks]
    leadout = audio_tracks[-1][2] + 1 + 150
    pregap = audio_tracks[0][1] if first_track == 1 and audio_tracks[0][1] > 0 else 0

    try:
        return DiscTOCInfo(
            first_track=first_track,
            last_audio_track=last_audio,
            track_offsets=offsets,
            leadout_offset=leadout,
            pregap_frames=pregap,
            has_data_track=data_track_offset is not None,
            data_track_offset=data_track_offset,
        )
    except ValueError:
        return None


def parse_cdrdao_toc_info(toc_path: Path) -> Optional[DiscTOCInfo]:
    """Parses Red Book TOC frame offsets (including HTOA and data tracks) from a cdrdao .toc file."""
    if not toc_path.exists() or not toc_path.is_file():
        return None
    try:
        text = toc_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not text.strip():
        return None

    tracks: List[Tuple[int, str, int, int]] = []
    cur_mode: Optional[str] = None
    cur_silence = 0
    cur_pregap = 0
    cur_start = 0
    cur_file_len = 0
    track_idx = 0

    def _flush() -> None:
        nonlocal cur_mode, cur_silence, cur_pregap, cur_start, cur_file_len
        if cur_mode is None:
            return
        total_len = cur_silence + cur_pregap + cur_file_len
        idx01_delta = cur_pregap if cur_pregap > 0 else cur_start
        tracks.append((track_idx, cur_mode, idx01_delta, total_len))
        cur_mode = None
        cur_silence = 0
        cur_pregap = 0
        cur_start = 0
        cur_file_len = 0

    for raw_line in text.splitlines():
        line = re.sub(r"//.*$", "", raw_line).strip()
        if not line:
            continue

        m_tr = _RE_TOC_LINE_TRACK.match(line)
        if m_tr:
            _flush()
            track_idx += 1
            cur_mode = m_tr.group(1).upper()
            continue

        if cur_mode is None:
            continue

        m_sil = _RE_TOC_SILENCE.match(line)
        if m_sil:
            cur_silence += _msf_to_frames(m_sil.group(1)) or 0
            continue

        m_pg = _RE_TOC_PREGAP.match(line)
        if m_pg:
            cur_pregap += _msf_to_frames(m_pg.group(1)) or 0
            continue

        m_st = _RE_TOC_START.match(line)
        if m_st:
            cur_start = _msf_to_frames(m_st.group(1)) or 0
            continue

        m_file = _RE_TOC_LINE_FILE.match(line)
        if m_file:
            tokens = m_file.group(2).strip().split()
            len_frames: Optional[int] = None
            if len(tokens) >= 3 and _RE_MSF_COLON.fullmatch(tokens[2]):
                len_frames = _msf_to_frames(tokens[2])
            elif len(tokens) >= 2 and _RE_MSF_COLON.fullmatch(tokens[1]):
                len_frames = _msf_to_frames(tokens[1])
            if len_frames is not None:
                cur_file_len += len_frames

    _flush()
    if not tracks:
        return None

    cursor = 150
    audio_offsets: List[int] = []
    audio_numbers: List[int] = []
    leadout: Optional[int] = None
    pregap_frames = 0
    has_data = False
    data_offset: Optional[int] = None

    for t_num, mode, idx01_delta, total_len in tracks:
        if total_len <= 0:
            return None
        if mode == "AUDIO":
            if has_data:
                break
            off = cursor + idx01_delta
            if t_num == 1 and idx01_delta > 0:
                pregap_frames = idx01_delta
            audio_numbers.append(t_num)
            audio_offsets.append(off)
            cursor += total_len
            leadout = cursor
        else:
            has_data = True
            if data_offset is None:
                data_offset = cursor + idx01_delta
            cursor += total_len

    if not audio_offsets or leadout is None:
        return None

    try:
        return DiscTOCInfo(
            first_track=audio_numbers[0],
            last_audio_track=audio_numbers[-1],
            track_offsets=audio_offsets,
            leadout_offset=leadout,
            pregap_frames=pregap_frames,
            has_data_track=has_data,
            data_track_offset=data_offset,
        )
    except ValueError:
        return None


def merge_toc_info(
    primary: Optional[DiscTOCInfo],
    secondary: Optional[DiscTOCInfo],
) -> Optional[DiscTOCInfo]:
    """Combines two TOC sources, preserving data-track and pregap metadata if either source observed it."""
    if primary is None:
        return secondary
    if secondary is None:
        return primary
    updates: Dict[str, object] = {}
    if not primary.has_data_track and secondary.has_data_track:
        updates["has_data_track"] = True
        updates["data_track_offset"] = secondary.data_track_offset
    if primary.pregap_frames == 0 and secondary.pregap_frames > 0:
        updates["pregap_frames"] = secondary.pregap_frames
    return primary.model_copy(update=updates) if updates else primary


def find_primary_cue(stage_dir: Path) -> Optional[Path]:
    for path in stage_dir.rglob("*.cue"):
        return path
    return None


def find_whipper_log(stage_dir: Path) -> Optional[Path]:
    for path in stage_dir.rglob("*.log"):
        if path.name != "whipper_exec.log":
            return path
    return None
