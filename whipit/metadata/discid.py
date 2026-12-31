from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
from typing import Dict, List, Optional, Tuple

from whipit.models import DiscTOCInfo

_RE_TOC_TRACK = re.compile(r"^\s*TRACK\s+(\S+)", re.IGNORECASE)
_RE_TOC_CATALOG = re.compile(r'^\s*CATALOG\s+"([^"]*)"', re.IGNORECASE)
_RE_TOC_ISRC = re.compile(r'^\s*ISRC\s+"([^"]*)"', re.IGNORECASE)
_RE_CDTEXT_START = re.compile(r"\bCD_TEXT\b(.*)$", re.IGNORECASE)
_RE_CDTEXT_TOKEN = re.compile(
    r'LANGUAGE\s+(\d+)|([{}])|([A-Z0-9_]+)\s+"((?:\\.|[^"\\])*)"',
    re.IGNORECASE,
)
_RE_ISRC_CLEAN = re.compile(r"^[A-Z0-9]{12}$")


@dataclass(frozen=True)
class CdrdaoSubcodeMetadata:
    catalog: Optional[str] = None
    artist: Optional[str] = None
    title: Optional[str] = None
    genre: Optional[str] = None
    disc_id_text: Optional[str] = None
    track_titles: Dict[int, str] = field(default_factory=dict)
    track_artists: Dict[int, str] = field(default_factory=dict)
    track_isrcs: Dict[int, str] = field(default_factory=dict)

    @property
    def has_meaningful_data(self) -> bool:
        return bool(
            self.artist
            or self.title
            or self.track_titles
            or self.track_artists
            or self.catalog
            or self.track_isrcs
        )


def compute_mb_discid(toc: DiscTOCInfo) -> str:
    """Computes the 28-character MusicBrainz DiscID from Red Book frame offsets."""
    slots = [0] * 100
    slots[0] = int(toc.leadout_offset)
    for idx, off in enumerate(toc.track_offsets):
        track_num = toc.first_track + idx
        if 1 <= track_num <= 99:
            slots[track_num] = int(off)

    parts = [f"{toc.first_track:02X}", f"{toc.last_audio_track:02X}"]
    parts.extend(f"{val:08X}" for val in slots)
    payload = "".join(parts).encode("ascii")
    digest = hashlib.sha1(payload, usedforsecurity=False).digest()
    encoded = base64.b64encode(digest).decode("ascii")
    return encoded.replace("+", ".").replace("/", "_").replace("=", "-")


def _sum_digits(n: int) -> int:
    total = 0
    val = abs(int(n))
    while val > 0:
        total += val % 10
        val //= 10
    return total


def compute_cddb_discid(toc: DiscTOCInfo) -> Tuple[str, int, List[int]]:
    """Computes the 8-char hex CDDB/gnudb DiscID, total disc seconds, and frame offsets."""
    offsets = [int(off) for off in toc.track_offsets]
    if toc.has_data_track and toc.data_track_offset is not None and toc.data_track_offset > offsets[-1]:
        offsets.append(int(toc.data_track_offset))

    digit_sum = sum(_sum_digits(off // 75) for off in offsets)
    end_offset = int(toc.leadout_offset)
    total_seconds = max(0, (end_offset // 75) - (offsets[0] // 75))
    n_tracks = len(offsets)
    discid_int = ((digit_sum % 0xFF) << 24) | (total_seconds << 8) | (n_tracks & 0xFF)
    return f"{discid_int:08x}", end_offset // 75, offsets


def estimate_toc_duration_seconds(toc: DiscTOCInfo) -> float:
    return max(0.0, (int(toc.leadout_offset) - int(toc.track_offsets[0])) / 75.0)


def _unescape_toc_str(raw: str) -> str:
    return raw.replace('\\"', '"').replace("\\\\", "\\").strip()


def _strip_toc_comment(raw_line: str) -> str:
    in_quotes = False
    escaped = False
    for idx, ch in enumerate(raw_line):
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            continue
        if not in_quotes and ch == "/" and idx + 1 < len(raw_line) and raw_line[idx + 1] == "/":
            return raw_line[:idx].strip()
    return raw_line.strip()


def parse_cdrdao_subcode_metadata(toc_path: Path) -> CdrdaoSubcodeMetadata:
    """Parses disc/track CD-TEXT, CATALOG (MCN), and ISRC fields from a cdrdao .toc file."""
    if not toc_path.exists():
        return CdrdaoSubcodeMetadata()

    try:
        text = toc_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return CdrdaoSubcodeMetadata()

    catalog: Optional[str] = None
    disc_artist: Optional[str] = None
    disc_title: Optional[str] = None
    disc_genre: Optional[str] = None
    disc_id_text: Optional[str] = None
    track_titles: Dict[int, str] = {}
    track_artists: Dict[int, str] = {}
    track_isrcs: Dict[int, str] = {}

    cd_track_num = 0
    in_audio_track = False
    in_cd_text = False
    awaiting_cdtext_open = False
    cd_text_depth = 0
    pending_lang: Optional[int] = None
    in_language_block = False
    lang_entry_depth = 0
    preferred_lang_active = False

    for raw_line in text.splitlines():
        line = _strip_toc_comment(raw_line)
        if not line:
            continue

        segment = line
        if not in_cd_text:
            m_cat = _RE_TOC_CATALOG.match(line)
            if m_cat and catalog is None:
                val = _unescape_toc_str(m_cat.group(1))
                if val:
                    catalog = val
                continue

            m_tr = _RE_TOC_TRACK.match(line)
            if m_tr:
                cd_track_num += 1
                in_audio_track = m_tr.group(1).upper() == "AUDIO"
                continue

            m_isrc = _RE_TOC_ISRC.match(line)
            if m_isrc and in_audio_track and 1 <= cd_track_num <= 99:
                raw_isrc = _unescape_toc_str(m_isrc.group(1)).upper().replace("-", "")
                if _RE_ISRC_CLEAN.fullmatch(raw_isrc):
                    track_isrcs[cd_track_num] = raw_isrc
                continue

            m_cd = _RE_CDTEXT_START.search(line)
            if not m_cd:
                continue
            in_cd_text = True
            awaiting_cdtext_open = True
            cd_text_depth = 0
            pending_lang = None
            in_language_block = False
            lang_entry_depth = 0
            preferred_lang_active = False
            segment = m_cd.group(1)

        for tok in _RE_CDTEXT_TOKEN.finditer(segment):
            lang_str, brace, kv_key, kv_val = tok.groups()
            if lang_str is not None:
                pending_lang = int(lang_str)
            elif brace == "{":
                awaiting_cdtext_open = False
                cd_text_depth += 1
                if pending_lang is not None and not in_language_block:
                    in_language_block = True
                    lang_entry_depth = cd_text_depth
                    preferred_lang_active = pending_lang == 0 or not (disc_title or track_titles)
                    pending_lang = None
            elif brace == "}":
                if in_language_block and cd_text_depth == lang_entry_depth:
                    in_language_block = False
                    preferred_lang_active = False
                cd_text_depth = max(0, cd_text_depth - 1)
                if not awaiting_cdtext_open and cd_text_depth == 0:
                    in_cd_text = False
                    break
            elif kv_key is not None and in_language_block and preferred_lang_active:
                key = kv_key.upper()
                val = _unescape_toc_str(kv_val or "")
                if not val:
                    continue
                if cd_track_num == 0:
                    if key == "PERFORMER" and not disc_artist:
                        disc_artist = val
                    elif key == "TITLE" and not disc_title:
                        disc_title = val
                    elif key == "GENRE" and not disc_genre:
                        disc_genre = val
                    elif key == "DISC_ID" and not disc_id_text:
                        disc_id_text = val
                elif in_audio_track and 1 <= cd_track_num <= 99:
                    if key == "TITLE" and cd_track_num not in track_titles:
                        track_titles[cd_track_num] = val
                    elif key == "PERFORMER" and cd_track_num not in track_artists:
                        track_artists[cd_track_num] = val

    return CdrdaoSubcodeMetadata(
        catalog=catalog,
        artist=disc_artist,
        title=disc_title,
        genre=disc_genre,
        disc_id_text=disc_id_text,
        track_titles=track_titles,
        track_artists=track_artists,
        track_isrcs=track_isrcs,
    )
