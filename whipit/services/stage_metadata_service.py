"""Service encapsulating candidate track tag normalization, CUE sheet updating, and artwork staging."""

from __future__ import annotations

import datetime
import logging
import os
import re
import shutil
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any, Callable, ClassVar, Dict, FrozenSet, List, Optional, Set, Tuple

import whipit.audio.opus as aud_opus
import whipit.audio.replaygain as aud_rg
import whipit.ripping.reports as ri_reports
import whipit.validation.flac as val_flac
import whipit.validation.integrity as val_integrity
from whipit.audio.metadata import (
    _MAX_ART_BYTES,
    ART_NAMES,
    _image_ext,
    fetch_cover_art_from_caa,
    find_cover_art,
)
from whipit.config import load_preferences
from whipit.metadata.cache import read_cached_json
from whipit.metadata.providers import DiscogsProvider, extract_discogs_artwork_url
from whipit.models import AlbumMetadata, CandidateStagingResult, require_within_root
from whipit.naming import format_track_filename, sanitize_filename, truncate_to_bytes
from whipit.net import fetch_bounded
from whipit.ui.base import LogLevel, UserInteractionPort

logger = logging.getLogger(__name__)


def _wf() -> Any:
    return sys.modules.get("whipit.workflow", sys.modules[__name__])


def _cue_escape(val: str) -> str:
    val = re.sub(r"[\x00-\x1f\x7f]", " ", val or "")
    return val.replace("\\", "\\\\").replace('"', '\\"')


def _ascii_int(s: Optional[str], max_digits: int = 4) -> Optional[int]:
    clean = (s or "").split("/")[0].strip()
    return int(clean) if clean.isascii() and clean.isdecimal() and 0 < len(clean) <= max_digits else None


def _literal_repl(rep: str) -> Callable[[re.Match[str]], str]:
    return lambda _match: rep


def _prefixed_quoted_repl(val: str) -> Callable[[re.Match[str]], str]:
    return lambda match: f'{match.group(1)}"{val}"' 


RELEASE_GROUPING_TAGS_TO_CLEAR = (
    "MUSICBRAINZ_ALBUMID",
    "MUSICBRAINZ_RELEASEID",
    "MUSICBRAINZ_RELEASEGROUPID",
    "MUSICBRAINZ_ALBUMARTISTID",
    "LABELID",
    "ALBUM_GROUPING_KEY",
    "ALBUMSORT",
    "ALBUMARTISTSORT",
    "DISCSUBTITLE",
    "SETSUBTITLE",
)

GROUPING_UNIFORMITY_KEYS = (
    "MUSICBRAINZ_ALBUMID",
    "MUSICBRAINZ_RELEASEID",
    "LABELID",
    "ALBUM_GROUPING_KEY",
)


class StageMetadataService:
    """Handles candidate metadata application, file renaming, CUE sheet synchronization, and cover art resolution."""

    def inspect_stage_consistency(
        self,
        staged_flacs: List[Path],
        meta: AlbumMetadata,
        fn_read: Any,
    ) -> Tuple[bool, bool, Dict[str, str]]:
        """Checks staged tracks for ALBUM/ALBUMARTIST mismatches and partial/conflicting grouping tags."""
        if not staged_flacs:
            return False, False, {}

        needs_norm = False
        strip_grouping = bool(getattr(meta, "clear_musicbrainz_release_id", False))
        grouping_updates: Dict[str, str] = {}

        if meta.artist != "Unknown Artist":
            for f in staged_flacs:
                if fn_read(f, "ALBUMARTIST") != meta.artist:
                    needs_norm = True
                    break

        if meta.album != "Unknown Album":
            for f in staged_flacs:
                if fn_read(f, "ALBUM") != meta.album:
                    needs_norm = True
                    break

        if not strip_grouping:
            for key in GROUPING_UNIFORMITY_KEYS:
                vals = [((fn_read(f, key) or "").strip() or None) for f in staged_flacs]
                non_empty = {v for v in vals if v is not None}
                if len(non_empty) > 1:
                    strip_grouping = True
                    grouping_updates.clear()
                    needs_norm = True
                    break
                if len(non_empty) == 1 and any(v is None for v in vals):
                    only_val = next(iter(non_empty))
                    if key in ("MUSICBRAINZ_ALBUMID", "MUSICBRAINZ_RELEASEID"):
                        if meta.musicbrainz_id and only_val.lower() == meta.musicbrainz_id.lower():
                            grouping_updates[key] = meta.musicbrainz_id
                            needs_norm = True
                        else:
                            strip_grouping = True
                            grouping_updates.clear()
                            needs_norm = True
                            break
                    else:
                        grouping_updates[key] = only_val
                        needs_norm = True

        if strip_grouping:
            needs_norm = True

        return needs_norm, strip_grouping, grouping_updates

    def normalize_candidate_tracks(
        self,
        stage_flac: Path,
        meta: AlbumMetadata,
        apply_tags: bool = False,
        override_track_artist: bool = True,
        force_strip_grouping_tags: bool = False,
        grouping_tag_updates: Optional[Dict[str, str]] = None,
    ) -> None:
        wf = _wf()
        fn_read = getattr(wf, "read_flac_tag", val_flac.read_flac_tag)
        fn_write = getattr(wf, "write_flac_tags", val_flac.write_flac_tags)
        fn_remove = getattr(wf, "remove_flac_tags", val_flac.remove_flac_tags)
        fn_fmt = getattr(wf, "format_track_filename", format_track_filename)
        fn_ai = getattr(wf, "_ascii_int", _ascii_int)

        flacs = sorted(list(stage_flac.glob("*.flac")))
        existing_artists = [
            a.strip()
            for a in (fn_read(f, "ARTIST") for f in flacs)
            if a and a.strip() and a.strip() != "Unknown Artist"
        ]
        has_heterogeneous_track_artists = len(set(existing_artists)) > 1
        effective_override_track_artist = override_track_artist and not has_heterogeneous_track_artists
        pre_tracks = {int(t) for t in (getattr(meta, "pre_emphasis_tracks", None) or ())}
        pre_ignored = bool(getattr(meta, "pre_emphasis_ignored", False))

        renamed_mapping: List[Tuple[int, str, Path]] = []
        old_to_new_names: Dict[str, str] = {}
        track_artists_by_num: Dict[int, str] = {}

        for f in flacs:
            tn_tag = fn_read(f, "TRACKNUMBER") or "1"
            t_num = fn_ai(tn_tag) or 1
            custom_title = meta.custom_track_titles.get(t_num)
            custom_artist = getattr(meta, "custom_track_artists", {}).get(t_num)
            track_title = custom_title or fn_read(f, "TITLE") or f"Track {t_num}"
            existing_track_artist = fn_read(f, "ARTIST")
            has_existing_artist = bool(existing_track_artist and existing_track_artist != "Unknown Artist")

            if custom_artist:
                track_artist = custom_artist
            elif meta.artist and meta.artist != "Unknown Artist" and (effective_override_track_artist or not has_existing_artist):
                track_artist = meta.artist
            else:
                track_artist = existing_track_artist or "Unknown Artist"

            track_artists_by_num[t_num] = track_artist

            if apply_tags:
                tags: Dict[str, str] = {}
                if custom_artist:
                    tags["ARTIST"] = custom_artist
                    if meta.artist and meta.artist != "Unknown Artist":
                        tags["ALBUMARTIST"] = meta.artist
                elif meta.artist and meta.artist != "Unknown Artist":
                    tags["ALBUMARTIST"] = meta.artist
                    if effective_override_track_artist or not has_existing_artist:
                        tags["ARTIST"] = meta.artist
                if meta.album and meta.album != "Unknown Album":
                    tags["ALBUM"] = meta.album
                if custom_title:
                    tags["TITLE"] = custom_title
                if meta.year:
                    tags["DATE"] = meta.year
                if meta.genre:
                    tags["GENRE"] = meta.genre
                if meta.disc_number is not None:
                    tags["DISCNUMBER"] = str(meta.disc_number)
                if meta.total_discs is not None:
                    tags["DISCTOTAL"] = str(meta.total_discs)
                    tags["TOTALDISCS"] = str(meta.total_discs)
                if not pre_ignored and t_num in pre_tracks:
                    tags["PRE_EMPHASIS"] = "1"
                if getattr(meta, "source_provider", None):
                    tags["METADATA_SOURCE"] = str(meta.source_provider).strip()
                if getattr(meta, "barcode", None):
                    tags["BARCODE"] = re.sub(r"[\x00-\x1f\x7f]+", " ", str(meta.barcode)).strip()
                if getattr(meta, "cat_no", None):
                    tags["CATALOGNUMBER"] = re.sub(r"[\x00-\x1f\x7f]+", " ", str(meta.cat_no)).strip()
                if getattr(meta, "label", None):
                    tags["LABEL"] = re.sub(r"[\x00-\x1f\x7f]+", " ", str(meta.label)).strip()
                if getattr(meta, "discogs_release_id", None):
                    tags["DISCOGS_RELEASE_ID"] = str(meta.discogs_release_id).strip()
                if getattr(meta, "discogs_artist_id", None):
                    tags["DISCOGS_ARTIST_ID"] = str(meta.discogs_artist_id).strip()
                t_isrc = (getattr(meta, "track_isrcs", None) or {}).get(t_num)
                if t_isrc:
                    tags["ISRC"] = str(t_isrc).strip().upper()

                tags_to_remove: List[str] = []
                if "ALBUMARTIST" in tags and fn_read(f, "ALBUM ARTIST"):
                    tags_to_remove.append("ALBUM ARTIST")
                if pre_ignored and fn_read(f, "PRE_EMPHASIS") is not None:
                    tags_to_remove.append("PRE_EMPHASIS")
                if force_strip_grouping_tags or getattr(meta, "clear_musicbrainz_release_id", False):
                    tags_to_remove.extend(RELEASE_GROUPING_TAGS_TO_CLEAR)
                    if getattr(meta, "clear_musicbrainz_release_id", False):
                        if not meta.year:
                            tags_to_remove.append("DATE")
                        if meta.disc_number is None and meta.total_discs is None:
                            tags_to_remove.extend(("DISCNUMBER", "DISCTOTAL", "TOTALDISCS"))
                elif grouping_tag_updates:
                    for g_key, g_val in grouping_tag_updates.items():
                        if g_val and fn_read(f, g_key) != g_val:
                            tags[g_key] = g_val

                if tags and fn_write(f, tags) is False:
                    logger.warning("Failed writing metadata tags to %s", f.name)
                if tags_to_remove and fn_remove(f, tags_to_remove) is False:
                    logger.warning("Failed removing stale metadata tags from %s", f.name)

            new_fname = fn_fmt(t_num, track_artist, track_title)
            new_path = stage_flac / new_fname
            old_name = f.name
            logger.debug(
                "Track %02d normalize: src=%r -> dst=%r (track_artist=%r, title=%r, apply_tags=%s)",
                t_num,
                old_name,
                new_fname,
                track_artist,
                track_title,
                apply_tags,
            )
            if new_path != f:
                if new_path.exists():
                    stem_raw = Path(new_fname).stem
                    ext = Path(new_fname).suffix or ".flac"
                    max_stem = 255 - len(ext.encode("utf-8"))
                    counter = 2
                    while new_path.exists() and new_path != f:
                        suffix_tag = f" ({counter})"
                        safe_stem = truncate_to_bytes(
                            stem_raw,
                            max_bytes=max_stem - len(suffix_tag.encode("utf-8")),
                        )
                        new_fname = f"{safe_stem}{suffix_tag}{ext}"
                        new_path = stage_flac / new_fname
                        counter += 1
                f.rename(new_path)
                old_to_new_names[old_name] = new_fname
                renamed_mapping.append((t_num, track_title, new_path))
            else:
                renamed_mapping.append((t_num, track_title, f))

        canonical_stem = self._get_canonical_album_stem(meta)
        logger.info(
            "Normalizing staged metadata for candidate: %s",
            canonical_stem or f"{meta.artist} - {meta.album}",
        )
        if old_to_new_names:
            logger.debug(
                "Renamed %d audio track(s) to pattern 'NN. Artist - Title.flac'",
                len(old_to_new_names),
            )
        renamed_sidecars = self.normalize_sidecar_filenames(stage_flac, meta=meta)
        self.update_cue_sheet_metadata(stage_flac, meta, old_to_new_names, renamed_mapping)
        self.update_m3u_playlist(stage_flac, meta, renamed_mapping, track_artists=track_artists_by_num)
        self.update_toc_metadata(stage_flac, meta)
        self.append_log_audit_footer(stage_flac, meta, renamed_sidecars=renamed_sidecars)

    SIDECAR_EXTENSIONS: ClassVar[FrozenSet[str]] = frozenset({".cue", ".log", ".toc", ".m3u", ".m3u8"})
    LOG_AUDIT_MARKER: ClassVar[str] = "[WhipIt Metadata Staging Audit]"

    def _get_canonical_album_stem(self, meta: Optional[AlbumMetadata], max_bytes: int = 240) -> str:
        """Generates a sanitized 'Artist - Album' or 'Album' stem for sidecar files."""
        if meta is None:
            return ""
        wf = _wf()
        fn_sanitize = getattr(wf, "sanitize_filename", sanitize_filename)

        artist = (meta.artist or "").strip()
        album = (meta.album or "").strip()
        has_artist = bool(artist and artist != "Unknown Artist")
        has_album = bool(album and album != "Unknown Album")
        if has_artist and has_album:
            raw_stem = f"{artist} - {album}"
        elif has_album:
            raw_stem = album
        elif has_artist:
            raw_stem = artist
        else:
            return ""
        return fn_sanitize(raw_stem, max_bytes=max_bytes)

    @staticmethod
    def _is_fallback_sidecar_stem(stem: str, meta: Optional[AlbumMetadata] = None) -> bool:
        """Returns True when a sidecar stem is an unresolved placeholder or raw disc-ID fallback."""
        clean = stem.strip()
        low = clean.lower()
        if not clean:
            return True
        if low in ("unknown", "unknown artist", "unknown album", "raw_recovery"):
            return True
        if low.startswith(("unknown artist -", "unknown artist_", "unknown album -")):
            return True
        if "(whipit partial stub)" in low:
            return False
        if low.endswith(" - unknown album"):
            return True
        lookup_url = getattr(meta, "musicbrainz_lookup_url", None) if meta is not None else None
        if lookup_url:
            try:
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(str(lookup_url)).query)
                disc_id = (qs.get("id") or [""])[0].strip()
                if disc_id and clean == disc_id:
                    return True
            except ValueError:
                pass
        return False

    def normalize_sidecar_filenames(
        self,
        stage_flac: Path,
        meta: Optional[AlbumMetadata] = None,
    ) -> Dict[str, str]:
        """Sanitizes sidecar filenames and renames fallback stems to match resolved candidate metadata."""
        wf = _wf()
        fn_sanitize = getattr(wf, "sanitize_filename", sanitize_filename)
        canonical_stem = self._get_canonical_album_stem(meta)
        renamed: Dict[str, str] = {}

        for p in sorted(stage_flac.iterdir()):
            if not p.is_file():
                continue
            ext = p.suffix.lower()
            if ext not in self.SIDECAR_EXTENSIONS:
                continue
            if p.name == "whipper_exec.log":
                continue

            max_stem = 255 - len(ext.encode("utf-8"))
            if canonical_stem and self._is_fallback_sidecar_stem(p.stem, meta):
                safe_stem = truncate_to_bytes(canonical_stem, max_bytes=max_stem)
            else:
                safe_stem = fn_sanitize(p.stem, max_bytes=max_stem)
            new_name = f"{safe_stem}{ext}"
            new_path = p.parent / new_name

            if new_path != p:
                if new_path.exists():
                    counter = 2
                    while new_path.exists() and new_path != p:
                        tag = f" ({counter})"
                        b_stem = truncate_to_bytes(safe_stem, max_bytes=max_stem - len(tag.encode("utf-8")))
                        new_path = p.parent / f"{b_stem}{tag}{ext}"
                        counter += 1
                old_name = p.name
                p.rename(new_path)
                renamed[old_name] = new_path.name

        if renamed:
            details = "\n".join(f"  - '{old}' -> '{new}'" for old, new in renamed.items())
            logger.info("Sidecar files renamed:\n%s", details)
        return renamed

    def update_cue_sheet_metadata(
        self,
        stage_flac: Path,
        meta: AlbumMetadata,
        old_to_new_names: Dict[str, str],
        tracks: List[Tuple[int, str, Path]],
    ) -> None:
        wf = _wf()
        fn_cue = getattr(wf, "find_primary_cue", ri_reports.find_primary_cue)
        fn_esc = getattr(wf, "_cue_escape", _cue_escape)

        cue_path = fn_cue(stage_flac)
        if not cue_path:
            return
        try:
            content = cue_path.read_text(encoding="utf-8", errors="replace")
            for old_n, new_n in old_to_new_names.items():
                content = content.replace(f'FILE "{old_n}"', f'FILE "{fn_esc(new_n)}"')
                content = content.replace(f'FILE "{fn_esc(old_n)}"', f'FILE "{fn_esc(new_n)}"')
            for t_num, _, new_path in tracks:
                esc_new = fn_esc(new_path.name)
                content = re.sub(
                    rf'FILE\s+"(?:\\.|[^"\\])*"\s+WAVE(?=\s*\n\s*TRACK\s+0*{t_num}\s+AUDIO)',
                    _literal_repl(f'FILE "{esc_new}" WAVE'),
                    content,
                    flags=re.IGNORECASE,
                )
            header_split = re.split(
                r"(?=^\s*(?:FILE|TRACK)\b)",
                content,
                maxsplit=1,
                flags=re.MULTILINE | re.IGNORECASE,
            )
            header = header_split[0]
            body = header_split[1] if len(header_split) > 1 else ""
            if meta.artist and meta.artist != "Unknown Artist":
                header = re.sub(
                    r'^PERFORMER\s+"(?:\\.|[^"\\])*"',
                    _literal_repl(f'PERFORMER "{fn_esc(meta.artist)}"'),
                    header,
                    count=1,
                    flags=re.MULTILINE,
                )
            if meta.album and meta.album != "Unknown Album":
                header = re.sub(
                    r'^TITLE\s+"(?:\\.|[^"\\])*"',
                    _literal_repl(f'TITLE "{fn_esc(meta.album)}"'),
                    header,
                    count=1,
                    flags=re.MULTILINE,
                )
            content = header + body
            if meta.disc_number is not None:
                if re.search(r"^REM\s+DISCNUMBER\s+\d+", content, flags=re.MULTILINE | re.IGNORECASE):
                    content = re.sub(
                        r"^REM\s+DISCNUMBER\s+\d+",
                        f"REM DISCNUMBER {meta.disc_number}",
                        content,
                        flags=re.MULTILINE | re.IGNORECASE,
                    )
                else:
                    content = f"REM DISCNUMBER {meta.disc_number}\n" + content
            if meta.total_discs is not None:
                if re.search(r"^REM\s+TOTALDISCS\s+\d+", content, flags=re.MULTILINE | re.IGNORECASE):
                    content = re.sub(
                        r"^REM\s+TOTALDISCS\s+\d+",
                        f"REM TOTALDISCS {meta.total_discs}",
                        content,
                        flags=re.MULTILINE | re.IGNORECASE,
                    )
                else:
                    content = f"REM TOTALDISCS {meta.total_discs}\n" + content
            raw_bc = re.sub(r"\D+", "", str(getattr(meta, "barcode", None) or ""))
            if len(raw_bc) == 13 and not re.search(r"^CATALOG\s+\d+", content, flags=re.MULTILINE | re.IGNORECASE):
                content = f"CATALOG {raw_bc}\n" + content
            track_isrcs = getattr(meta, "track_isrcs", None) or {}
            for t_num, isrc_val in sorted(track_isrcs.items()):
                clean_isrc = str(isrc_val or "").strip().upper()
                if not re.fullmatch(r"[A-Z0-9]{12}", clean_isrc):
                    continue
                isrc_block_re = rf"(TRACK\s+0*{t_num}\s+AUDIO(?:\s*\n\s*(?!(?:TRACK|FILE)\b)[^\n]+)*)"

                def _ensure_isrc_line(m: re.Match[str], code: str = clean_isrc) -> str:
                    block = m.group(1)
                    if re.search(r"^\s*ISRC\b", block, flags=re.MULTILINE | re.IGNORECASE):
                        return block
                    lines = block.splitlines()
                    lines.insert(1, f"    ISRC {code}")
                    return "\n".join(lines)

                content = re.sub(isrc_block_re, _ensure_isrc_line, content, flags=re.IGNORECASE)
            if getattr(meta, "custom_track_artists", None):
                for t_num, t_art in meta.custom_track_artists.items():
                    if t_art:
                        esc_art = fn_esc(t_art)
                        track_block_re = rf"(TRACK\s+0*{t_num}\s+AUDIO(?:\s*\n\s*(?!(?:TRACK|FILE)\b)[^\n]+)*)"
                        def _repl_track_block(m: re.Match[str], performer: str = esc_art) -> str:
                            block = m.group(1)
                            if re.search(r'^\s*PERFORMER\s+"(?:\\.|[^"\\])*"', block, flags=re.MULTILINE):
                                return re.sub(
                                    r'^\s*PERFORMER\s+"(?:\\.|[^"\\])*"',
                                    _literal_repl(f'    PERFORMER "{performer}"'),
                                    block,
                                    flags=re.MULTILINE,
                                )
                            lines = block.splitlines()
                            lines.insert(1, f'    PERFORMER "{performer}"')
                            return "\n".join(lines)
                        content = re.sub(track_block_re, _repl_track_block, content, flags=re.IGNORECASE)

            pre_tracks = {
                int(t) for t in (getattr(meta, "pre_emphasis_tracks", None) or ()) if 1 <= int(t) <= 99
            }
            pre_ignored = bool(getattr(meta, "pre_emphasis_ignored", False))
            if pre_ignored:
                all_track_re = r"(TRACK\s+\d+\s+AUDIO(?:\s*\n\s*(?!(?:TRACK|FILE)\b)[^\n]+)*)"

                def _strip_pre_flag(m: re.Match[str]) -> str:
                    block = m.group(1)
                    out_lines: List[str] = []
                    for ln in block.splitlines():
                        m_flg = re.match(r"^(\s*)FLAGS\s+(.+)$", ln, flags=re.IGNORECASE)
                        if m_flg:
                            indent, raw_flags = m_flg.group(1), m_flg.group(2)
                            kept = [tok for tok in raw_flags.split() if tok.upper() != "PRE"]
                            if kept:
                                out_lines.append(f"{indent}FLAGS {' '.join(kept)}")
                            continue
                        out_lines.append(ln)
                    return "\n".join(out_lines)

                content = re.sub(all_track_re, _strip_pre_flag, content, flags=re.IGNORECASE)
            elif pre_tracks:
                for t_num in sorted(pre_tracks):
                    pe_block_re = rf"(TRACK\s+0*{t_num}\s+AUDIO(?:\s*\n\s*(?!(?:TRACK|FILE)\b)[^\n]+)*)"

                    def _ensure_pre_flag(m: re.Match[str]) -> str:
                        block = m.group(1)
                        if re.search(r"^\s*FLAGS\b.*\bPRE\b", block, flags=re.MULTILINE | re.IGNORECASE):
                            return block
                        if re.search(r"^\s*FLAGS\b", block, flags=re.MULTILINE | re.IGNORECASE):
                            return re.sub(
                                r"^(\s*FLAGS\b[^\n]*)",
                                lambda fm: f"{fm.group(1).rstrip()} PRE",
                                block,
                                count=1,
                                flags=re.MULTILINE | re.IGNORECASE,
                            )
                        lines = block.splitlines()
                        lines.insert(1, "    FLAGS PRE")
                        return "\n".join(lines)

                    content = re.sub(pe_block_re, _ensure_pre_flag, content, flags=re.IGNORECASE)

            custom_titles = meta.custom_track_titles or {}
            for t_num, t_title, _ in tracks:
                eff_title = (custom_titles.get(t_num) or t_title or "").strip()
                if not eff_title:
                    continue
                is_synthetic_fallback = t_num not in custom_titles and eff_title == f"Track {t_num}"
                esc_title = fn_esc(eff_title)
                title_block_re = rf"(TRACK\s+0*{t_num}\s+AUDIO(?:\s*\n\s*(?!(?:TRACK|FILE)\b)[^\n]+)*)"

                def _repl_track_title(
                    m: re.Match[str],
                    title_esc: str = esc_title,
                    skip_if_present: bool = is_synthetic_fallback,
                ) -> str:
                    block = m.group(1)
                    if re.search(r'^\s*TITLE\s+"(?:\\.|[^"\\])*"', block, flags=re.MULTILINE):
                        if skip_if_present:
                            return block
                        return re.sub(
                            r'^(\s*)TITLE\s+"(?:\\.|[^"\\])*"',
                            lambda tm, t_esc=title_esc: f'{tm.group(1)}TITLE "{t_esc}"',
                            block,
                            count=1,
                            flags=re.MULTILINE,
                        )
                    lines = block.splitlines()
                    lines.insert(1, f'    TITLE "{title_esc}"')
                    return "\n".join(lines)

                content = re.sub(title_block_re, _repl_track_title, content, flags=re.IGNORECASE)

            cue_path.write_text(content, encoding="utf-8")
            logger.info(
                "Synchronized CUE sheet directives and track titles in '%s'",
                cue_path.name,
            )
        except Exception as exc:
            logger.warning("Could not update CUE sheet with custom metadata: %s", exc)

    def update_m3u_playlist(
        self,
        stage_flac: Path,
        meta: AlbumMetadata,
        tracks: List[Tuple[int, str, Path]],
        track_artists: Optional[Dict[int, str]] = None,
    ) -> Optional[Path]:
        """Regenerates existing M3U/M3U8 playlists in UTF-8 #EXTM3U format with updated track metadata."""
        existing = sorted(
            p for p in stage_flac.iterdir()
            if p.is_file() and p.suffix.lower() in (".m3u", ".m3u8")
        )
        if not existing or not tracks:
            return None

        wf = _wf()
        fn_dur = getattr(wf, "get_flac_duration_seconds", val_flac.get_flac_duration_seconds)
        canonical_stem = self._get_canonical_album_stem(meta)
        if canonical_stem and any(
            self._is_fallback_sidecar_stem(p.stem, meta) or p.stem == canonical_stem
            for p in existing
        ):
            target_path = stage_flac / f"{truncate_to_bytes(canonical_stem, max_bytes=251)}.m3u"
        else:
            target_path = existing[0]

        lines: List[str] = ["#EXTM3U"]
        for t_num, t_title, t_path in sorted(tracks, key=lambda item: item[0]):
            dur = fn_dur(t_path) if t_path.is_file() else None
            dur_sec = int(round(dur)) if (dur is not None and dur >= 0) else -1
            t_art = (
                (track_artists or {}).get(t_num)
                or (meta.custom_track_artists or {}).get(t_num)
                or meta.artist
                or "Unknown Artist"
            )
            clean_art = re.sub(r"[\r\n]+", " ", str(t_art)).strip()
            clean_tit = re.sub(r"[\r\n]+", " ", str(t_title)).strip()
            lines.append(f"#EXTINF:{dur_sec},{clean_art} - {clean_tit}")
            lines.append(t_path.name)

        tmp = target_path.with_suffix(f".tmp.{os.getpid()}")
        try:
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.replace(tmp, target_path)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            logger.warning("Could not regenerate M3U playlist %s: %s", target_path.name, exc)
            return None

        for old_p in existing:
            if old_p != target_path and (
                self._is_fallback_sidecar_stem(old_p.stem, meta)
                or (canonical_stem and old_p.stem == canonical_stem)
            ):
                old_p.unlink(missing_ok=True)

        logger.info("Regenerated M3U playlist '%s' with updated track metadata.", target_path.name)
        return target_path

    def update_toc_metadata(self, stage_flac: Path, meta: AlbumMetadata) -> None:
        """Updates top-level disc CD_TEXT TITLE/PERFORMER fields inside .toc files without altering track geometry."""
        has_artist = bool(meta.artist and meta.artist != "Unknown Artist")
        has_album = bool(meta.album and meta.album != "Unknown Album")
        if not has_artist and not has_album:
            return

        wf = _wf()
        fn_esc = getattr(wf, "_cue_escape", _cue_escape)
        toc_files = sorted(
            p for p in stage_flac.iterdir()
            if p.is_file() and p.suffix.lower() == ".toc"
        )
        for toc_path in toc_files:
            try:
                raw_lines = toc_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                out_lines: List[str] = []
                in_tracks = False
                in_cd_text = False
                awaiting_open = False
                depth = 0
                modified = False

                for raw_line in raw_lines:
                    stripped = raw_line.strip()
                    if not in_tracks and re.match(r"^TRACK\s+\S+", stripped, re.IGNORECASE):
                        in_tracks = True

                    if in_tracks:
                        out_lines.append(raw_line)
                        continue

                    if not stripped.startswith("//"):
                        if not in_cd_text and re.search(r"\bCD_TEXT\b", stripped, re.IGNORECASE):
                            in_cd_text = True
                            awaiting_open = True

                        if in_cd_text and depth > 0:
                            if has_artist and re.match(r'^\s*PERFORMER\s+"(?:\\.|[^"\\])*"', raw_line, re.IGNORECASE):
                                esc_art = fn_esc(meta.artist)
                                new_line = re.sub(
                                    r'^(\s*PERFORMER\s+)"(?:\\.|[^"\\])*"',
                                    _prefixed_quoted_repl(esc_art),
                                    raw_line,
                                    count=1,
                                    flags=re.IGNORECASE,
                                )
                                if new_line != raw_line:
                                    raw_line = new_line
                                    modified = True
                            elif has_album and re.match(r'^\s*TITLE\s+"(?:\\.|[^"\\])*"', raw_line, re.IGNORECASE):
                                esc_alb = fn_esc(meta.album)
                                new_line = re.sub(
                                    r'^(\s*TITLE\s+)"(?:\\.|[^"\\])*"',
                                    _prefixed_quoted_repl(esc_alb),
                                    raw_line,
                                    count=1,
                                    flags=re.IGNORECASE,
                                )
                                if new_line != raw_line:
                                    raw_line = new_line
                                    modified = True

                        if in_cd_text:
                            in_q = False
                            esc = False
                            for idx_ch, ch in enumerate(raw_line):
                                if esc:
                                    esc = False
                                    continue
                                if ch == "\\":
                                    esc = True
                                    continue
                                if ch == '"':
                                    in_q = not in_q
                                    continue
                                if in_q:
                                    continue
                                if ch == "/" and idx_ch + 1 < len(raw_line) and raw_line[idx_ch + 1] == "/":
                                    break
                                if ch == "{":
                                    depth += 1
                                    awaiting_open = False
                                elif ch == "}" and depth > 0:
                                    depth -= 1
                                    if depth == 0 and not awaiting_open:
                                        in_cd_text = False
                                        break

                    out_lines.append(raw_line)

                if modified:
                    toc_path.write_text("".join(out_lines), encoding="utf-8")
                    logger.info("Synchronized top-level CD_TEXT metadata in '%s'", toc_path.name)
            except OSError as exc:
                logger.warning("Could not update TOC metadata in %s: %s", toc_path.name, exc)

    def append_log_audit_footer(
        self,
        stage_flac: Path,
        meta: AlbumMetadata,
        renamed_sidecars: Optional[Dict[str, str]] = None,
    ) -> None:
        """Appends an idempotent metadata audit footer to the staged rip .log without altering raw whipper output."""
        if not self._get_canonical_album_stem(meta):
            return

        wf = _wf()
        fn_log = getattr(wf, "find_whipper_log", ri_reports.find_whipper_log)
        log_path = fn_log(stage_flac)
        if not log_path or not log_path.is_file() or log_path.name == "whipper_exec.log":
            return

        try:
            content = log_path.read_text(encoding="utf-8", errors="replace")
            if self.LOG_AUDIT_MARKER in content:
                return

            provider_labels = {
                "musicbrainz": "MusicBrainz",
                "discogs": "Discogs",
                "cdtext": "CD-TEXT",
                "acoustid": "AcoustID",
            }
            prov_key = str(getattr(meta, "source_provider", None) or "").strip().lower()
            prov_label = provider_labels.get(prov_key, prov_key.upper() if prov_key else "Resolved Metadata")
            id_parts: List[str] = []
            if getattr(meta, "barcode", None):
                clean_bc = re.sub(r"[\r\n]+", " ", str(meta.barcode)).strip()
                id_parts.append(f"Barcode: {clean_bc}")
            elif getattr(meta, "cat_no", None):
                clean_cat = re.sub(r"[\r\n]+", " ", str(meta.cat_no)).strip()
                id_parts.append(f"Catalog: {clean_cat}")
            if getattr(meta, "discogs_release_id", None):
                id_parts.append(f"Discogs ID: {str(meta.discogs_release_id).strip()}")
            elif meta.musicbrainz_id:
                id_parts.append(f"MBID: {meta.musicbrainz_id}")
            source_line = f"{prov_label} ({', '.join(id_parts)})" if id_parts else prov_label

            sep = "-" * 79
            ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            clean_artist = re.sub(r"[\r\n]+", " ", meta.artist or "Unknown Artist").strip()
            clean_album = re.sub(r"[\r\n]+", " ", meta.album or "Unknown Album").strip()
            normalized_flag = "Yes" if renamed_sidecars else "Already normalized"
            prefix = "" if (not content or content.endswith("\n")) else "\n"
            footer = (
                f"{prefix}\n{sep}\n"
                f"{self.LOG_AUDIT_MARKER}\n"
                f"Staged At: {ts}\n"
                f"Metadata Source: {source_line}\n"
                f"Artist: {clean_artist}\n"
                f"Album: {clean_album}\n"
                f"Sidecar Files Normalized: {normalized_flag}\n"
                f"{sep}\n"
            )
            log_path.write_text(content + footer, encoding="utf-8")
            logger.debug("Appended metadata staging audit footer to '%s'", log_path.name)
        except OSError as exc:
            logger.warning("Could not append audit footer to %s: %s", log_path.name, exc)

    def resolve_and_stage_artwork(
        self,
        stage_flac: Path,
        user_art: Optional[Path],
        mbid: Optional[str],
        ui: UserInteractionPort,
        discogs_release_id: Optional[str] = None,
    ) -> Optional[Path]:
        cover_art: Optional[Path] = None

        if user_art and user_art.is_file():
            data = b""
            try:
                with open(user_art, "rb") as fh:
                    data = fh.read(_MAX_ART_BYTES + 1)
            except OSError:
                data = b""

            ext = _image_ext(data[:16])
            if ext and len(data) <= _MAX_ART_BYTES:
                target_art = stage_flac / f"cover{ext}"
                for old_name in ART_NAMES:
                    for old_f in stage_flac.glob(old_name):
                        if old_f.resolve() != target_art.resolve():
                            old_f.unlink(missing_ok=True)
                target_art.write_bytes(data)
                cover_art = target_art
                ui.on_log(LogLevel.INFO, f"Applied album cover art: {cover_art.name}")
            else:
                ui.on_log(
                    LogLevel.WARN,
                    f"Selected cover art '{user_art.name}' was rejected "
                    f"(must be a JPEG/PNG of at most {_MAX_ART_BYTES // (1024 * 1024)} MB); ignoring it.",
                )
                cover_art = find_cover_art(stage_flac)
        else:
            if user_art:
                ui.on_log(
                    LogLevel.WARN,
                    f"Selected cover art '{user_art}' is no longer available; ignoring it.",
                )
            cover_art = find_cover_art(stage_flac)
            if not cover_art and mbid:
                downloaded = fetch_cover_art_from_caa(mbid)
                if downloaded and downloaded.is_file():
                    ext = downloaded.suffix.lower()
                    target_art = stage_flac / f"cover{ext}"
                    try:
                        shutil.copy2(downloaded, target_art)
                        cover_art = target_art
                        ui.on_log(LogLevel.INFO, f"Retrieved album cover art from Cover Art Archive: {cover_art.name}")
                    except OSError:
                        pass
            if not cover_art and discogs_release_id:
                art_url: Optional[str] = None
                cached_dg = read_cached_json("discogs_release", discogs_release_id)
                if isinstance(cached_dg, dict):
                    art_url = extract_discogs_artwork_url(cached_dg)
                if not art_url:
                    prefs = load_preferences()
                    if prefs.discogs_token:
                        DiscogsProvider(api_token=prefs.discogs_token).fetch_by_release_id(discogs_release_id)
                        cached_dg = read_cached_json("discogs_release", discogs_release_id)
                        if isinstance(cached_dg, dict):
                            art_url = extract_discogs_artwork_url(cached_dg)
                if art_url:
                    try:
                        raw_img = fetch_bounded(
                            art_url,
                            headers={"User-Agent": "WhipIt/1.0", "Accept": "image/*"},
                            suffixes=("discogs.com",),
                            max_bytes=_MAX_ART_BYTES,
                            timeout=10.0,
                        )
                        img_ext = _image_ext(raw_img[:16])
                        if img_ext and len(raw_img) <= _MAX_ART_BYTES:
                            target_art = stage_flac / f"cover{img_ext}"
                            target_art.write_bytes(raw_img)
                            cover_art = target_art
                            ui.on_log(LogLevel.INFO, f"Retrieved album cover art from Discogs: {cover_art.name}")
                    except Exception as exc:
                        logger.debug("Discogs cover art fallback failed: %s", exc)

        return cover_art

    def stage_candidate(
        self,
        content_dir: Path,
        candidate_stage: Path,
        candidate_stage_opus: Optional[Path],
        generate_opus: bool,
        expected_tracks: int,
        flac_files: List[Path],
        is_partial: bool,
        metadata: AlbumMetadata,
        raw_tag_artist: str,
        raw_tag_album: str,
        user_art: Optional[Path],
        ui: UserInteractionPort,
        art_mbid: Optional[str] = None,
        repair_callback: Optional[Callable[[Path], None]] = None,
    ) -> CandidateStagingResult:
        wf = _wf()
        fn_vrc = getattr(wf, "verify_release_candidate", val_integrity.verify_release_candidate)
        fn_ct = getattr(wf, "compare_trees", val_integrity.compare_trees)
        fn_sha = getattr(wf, "flac_audio_sha256", val_flac.flac_audio_sha256)

        candidate_stage.mkdir(parents=True, exist_ok=True)
        stage_flac = candidate_stage / "flac"
        if stage_flac.exists():
            shutil.rmtree(stage_flac, ignore_errors=True)
        shutil.copytree(content_dir, stage_flac)
        (stage_flac / "whipper_exec.log").unlink(missing_ok=True)

        stage_opus: Optional[Path] = None
        if generate_opus:
            if candidate_stage_opus:
                candidate_stage_opus.mkdir(parents=True, exist_ok=True)
                stage_opus = candidate_stage_opus / "opus"
            else:
                stage_opus = candidate_stage / "opus"
            stage_opus.mkdir(parents=True, exist_ok=True)

        c_ok, c_errs = fn_vrc(
            stage_flac,
            expected_count=len(flac_files) if is_partial else expected_tracks,
            total_tracks=expected_tracks,
            allow_partial=is_partial,
        )
        if not c_ok or not fn_ct(content_dir, stage_flac, ["whipper_exec.log"]):
            return CandidateStagingResult(
                success=False,
                stage_flac=stage_flac,
                stage_opus=stage_opus,
                flac_files=[],
                cover_art=None,
                error_message="Candidate staging verification failed.",
                verification_errors=c_errs,
            )

        if repair_callback is not None:
            repair_callback(stage_flac)

        fn_read = getattr(wf, "read_flac_tag", val_flac.read_flac_tag)
        staged_flacs = sorted(stage_flac.glob("*.flac"))
        artist_overridden = bool(
            metadata.artist != "Unknown Artist" and metadata.artist != raw_tag_artist
        )
        album_tag_mismatch = bool(
            metadata.album != "Unknown Album" and metadata.album != raw_tag_album
        )
        needs_consistency_norm, strip_grouping, grouping_updates = self.inspect_stage_consistency(
            staged_flacs,
            metadata,
            fn_read,
        )
        has_custom_meta = bool(
            artist_overridden
            or album_tag_mismatch
            or needs_consistency_norm
            or metadata.year
            or metadata.genre
            or metadata.custom_track_titles
            or getattr(metadata, "custom_track_artists", None)
            or metadata.disc_number is not None
            or metadata.total_discs is not None
            or getattr(metadata, "clear_musicbrainz_release_id", False)
            or bool(getattr(metadata, "pre_emphasis_tracks", None))
            or bool(getattr(metadata, "pre_emphasis_ignored", False))
            or bool(getattr(metadata, "source_provider", None) not in (None, "musicbrainz"))
            or bool(getattr(metadata, "barcode", None))
            or bool(getattr(metadata, "cat_no", None))
            or bool(getattr(metadata, "label", None))
            or bool(getattr(metadata, "discogs_release_id", None))
            or bool(getattr(metadata, "track_isrcs", None))
        )

        logger.debug(
            "Staging candidate metadata: raw=(artist=%r, album=%r) target=(artist=%r, album=%r, disc=%s/%s) "
            "has_custom=%s strip_grouping=%s grouping_updates=%s",
            raw_tag_artist,
            raw_tag_album,
            metadata.artist,
            metadata.album,
            metadata.disc_number,
            metadata.total_discs,
            has_custom_meta,
            strip_grouping,
            grouping_updates,
        )
        if has_custom_meta:
            ui.on_log(LogLevel.INFO, "Applying normalized metadata tags to candidate FLAC tracks...")
            self.normalize_candidate_tracks(
                stage_flac,
                metadata,
                apply_tags=True,
                override_track_artist=artist_overridden,
                force_strip_grouping_tags=strip_grouping,
                grouping_tag_updates=grouping_updates,
            )
        else:
            ui.on_log(LogLevel.INFO, "Normalizing track filenames for portable cross-platform filesystem compatibility...")
            self.normalize_candidate_tracks(
                stage_flac,
                metadata,
                apply_tags=False,
                override_track_artist=False,
            )

        (candidate_stage / ".staged-ok").write_text(
            "".join(f"{p.name}\t{fn_sha(p) or '-'}\n" for p in sorted(stage_flac.glob("*.flac"))),
            encoding="utf-8",
        )

        for f in content_dir.glob("*.flac"):
            f.unlink(missing_ok=True)
        for f in content_dir.glob("*.wav"):
            f.unlink(missing_ok=True)

        c_flacs = sorted(list(stage_flac.glob("*.flac")))
        cover_art = self.resolve_and_stage_artwork(
            stage_flac=stage_flac,
            user_art=user_art,
            mbid=art_mbid or metadata.musicbrainz_id,
            ui=ui,
            discogs_release_id=getattr(metadata, "discogs_release_id", None),
        )

        return CandidateStagingResult(
            success=True,
            stage_flac=stage_flac,
            stage_opus=stage_opus,
            flac_files=c_flacs,
            cover_art=cover_art,
        )

    @staticmethod
    def _find_sibling_disc_dirs(final_flac_dir: Optional[Path], flac_root: Path) -> List[Path]:
        if final_flac_dir is None or not re.fullmatch(r"Disc \d+", final_flac_dir.name):
            return []
        album_dir = final_flac_dir.parent
        if not album_dir.exists() or not album_dir.is_dir() or album_dir.is_symlink():
            return []
        if album_dir.resolve(strict=False) == flac_root.resolve(strict=False):
            return []
        target_resolved = final_flac_dir.resolve(strict=False)
        siblings: List[Path] = []
        for entry in sorted(album_dir.iterdir()):
            if (
                entry.is_dir()
                and not entry.is_symlink()
                and re.fullmatch(r"Disc \d+", entry.name)
                and entry.resolve(strict=False) != target_resolved
            ):
                siblings.append(entry)
        return siblings

    def _analyze_cross_disc_plan(
        self,
        current_flacs: List[Path],
        sibling_flacs: List[Path],
        sibling_dirs: List[Path],
        metadata: AlbumMetadata,
        fn_read: Any,
    ) -> Tuple[bool, Set[str], Optional[int]]:
        """
        Determines whether grouping tags must be stripped or reconciled across discs,
        and computes the unified TOTALDISCS value.
        Returns: (strip_all_grouping, extra_keys_to_strip, unified_total_discs)
        """
        all_flacs = current_flacs + sibling_flacs
        strip_all_grouping = bool(getattr(metadata, "clear_musicbrainz_release_id", False))
        extra_keys_to_strip: Set[str] = set()

        if not strip_all_grouping:
            for mb_key in ("MUSICBRAINZ_ALBUMID", "MUSICBRAINZ_RELEASEID"):
                vals = [((fn_read(f, mb_key) or "").strip().lower() or None) for f in all_flacs]
                non_empty = {v for v in vals if v is not None}
                if len(non_empty) > 1 or (len(non_empty) == 1 and any(v is None for v in vals)):
                    strip_all_grouping = True
                    break

        if not strip_all_grouping:
            for grp_key in ("LABELID", "ALBUM_GROUPING_KEY"):
                vals = [((fn_read(f, grp_key) or "").strip() or None) for f in all_flacs]
                non_empty = {v for v in vals if v is not None}
                if len(non_empty) > 1 or (len(non_empty) == 1 and any(v is None for v in vals)):
                    extra_keys_to_strip.add(grp_key)

        disc_numbers: Set[int] = {int(d.name.split()[1]) for d in sibling_dirs}
        if metadata.disc_number is not None:
            disc_numbers.add(metadata.disc_number)

        existing_totals: List[int] = []
        for f in all_flacs:
            t_val = _ascii_int(fn_read(f, "TOTALDISCS") or fn_read(f, "DISCTOTAL"))
            if t_val is not None:
                existing_totals.append(t_val)

        candidates = existing_totals + list(disc_numbers)
        if metadata.total_discs is not None:
            candidates.append(metadata.total_discs)
        unified_total: Optional[int] = max(candidates) if candidates else None
        if unified_total is not None and unified_total <= 1 and len(disc_numbers) <= 1:
            unified_total = metadata.total_discs

        return strip_all_grouping, extra_keys_to_strip, unified_total

    def align_stage_with_published_siblings(
        self,
        stage_flac: Path,
        final_flac_dir: Optional[Path],
        flac_root: Path,
        metadata: AlbumMetadata,
        ui: Optional[UserInteractionPort] = None,
    ) -> bool:
        """
        Inspects already-published sibling Disc directories (read-only) and aligns the staged
        candidate BEFORE Opus transcoding so both FLAC and Opus outputs match Quod Libet invariants.
        """
        sibling_dirs = self._find_sibling_disc_dirs(final_flac_dir, flac_root)
        if not sibling_dirs:
            return False

        sibling_flacs = [
            f
            for d in sibling_dirs
            for f in sorted(d.glob("*.flac"))
            if f.is_file() and not f.is_symlink()
        ]
        if not sibling_flacs:
            return False

        staged_flacs = sorted(stage_flac.glob("*.flac"))
        if not staged_flacs:
            return False

        wf = _wf()
        fn_read = getattr(wf, "read_flac_tag", val_flac.read_flac_tag)
        fn_write = getattr(wf, "write_flac_tags", val_flac.write_flac_tags)
        fn_remove = getattr(wf, "remove_flac_tags", val_flac.remove_flac_tags)

        strip_all, extra_strip, unified_total = self._analyze_cross_disc_plan(
            staged_flacs,
            sibling_flacs,
            sibling_dirs,
            metadata,
            fn_read,
        )

        changed = False
        if strip_all and not metadata.clear_musicbrainz_release_id:
            metadata.clear_musicbrainz_release_id = True
            metadata.musicbrainz_id = None
            metadata.musicbrainz_url = None
            metadata.discogs_url = None
            changed = True
            if ui:
                ui.on_log(
                    LogLevel.INFO,
                    "Multi-disc release IDs differ or are partial across discs; detaching grouping tags for unified album grouping.",
                )

        if unified_total is not None and unified_total != metadata.total_discs:
            metadata.total_discs = unified_total
            changed = True

        keys_to_remove: List[str] = []
        if strip_all:
            keys_to_remove.extend(RELEASE_GROUPING_TAGS_TO_CLEAR)
        elif extra_strip:
            keys_to_remove.extend(sorted(extra_strip))

        for f in staged_flacs:
            tags: Dict[str, str] = {}
            if metadata.album and metadata.album != "Unknown Album" and fn_read(f, "ALBUM") != metadata.album:
                tags["ALBUM"] = metadata.album
            if metadata.artist and metadata.artist != "Unknown Artist" and fn_read(f, "ALBUMARTIST") != metadata.artist:
                tags["ALBUMARTIST"] = metadata.artist
            if unified_total is not None:
                tot_str = str(unified_total)
                if fn_read(f, "DISCTOTAL") != tot_str:
                    tags["DISCTOTAL"] = tot_str
                if fn_read(f, "TOTALDISCS") != tot_str:
                    tags["TOTALDISCS"] = tot_str
            if tags and fn_write(f, tags) is False:
                logger.warning("Failed updating cross-disc aligned tags on %s", f.name)

            file_removals = list(keys_to_remove)
            if metadata.artist != "Unknown Artist" and fn_read(f, "ALBUM ARTIST"):
                file_removals.append("ALBUM ARTIST")
            if file_removals and fn_remove(f, file_removals) is False:
                logger.warning("Failed stripping conflicting cross-disc tags on %s", f.name)

        return changed

    def reconcile_published_siblings(
        self,
        final_flac_dir: Optional[Path],
        final_opus_dir: Optional[Path],
        flac_root: Path,
        opus_root: Optional[Path],
        metadata: AlbumMetadata,
        ui: Optional[UserInteractionPort] = None,
    ) -> None:
        """
        Reconciles already-published sibling Disc directories on disk after publication so
        ALBUM, ALBUMARTIST, TOTALDISCS, and grouping tags match across every disc.
        """
        if final_flac_dir is None:
            return
        sibling_dirs = self._find_sibling_disc_dirs(final_flac_dir, flac_root)
        if not sibling_dirs:
            return

        current_flacs = sorted(
            f for f in final_flac_dir.glob("*.flac") if f.is_file() and not f.is_symlink()
        )
        sibling_flacs = [
            f
            for d in sibling_dirs
            for f in sorted(d.glob("*.flac"))
            if f.is_file() and not f.is_symlink()
        ]
        if not sibling_flacs:
            return

        wf = _wf()
        fn_read = getattr(wf, "read_flac_tag", val_flac.read_flac_tag)
        fn_write = getattr(wf, "write_flac_tags", val_flac.write_flac_tags)
        fn_remove = getattr(wf, "remove_flac_tags", val_flac.remove_flac_tags)
        fn_enc = getattr(wf, "transcode_flacs_to_opus", aud_opus.transcode_flacs_to_opus)
        fn_rg = getattr(wf, "apply_replaygain", aud_rg.apply_replaygain)

        strip_all, extra_strip, unified_total = self._analyze_cross_disc_plan(
            current_flacs,
            sibling_flacs,
            sibling_dirs,
            metadata,
            fn_read,
        )

        keys_to_remove: List[str] = []
        if strip_all:
            keys_to_remove.extend(RELEASE_GROUPING_TAGS_TO_CLEAR)
        elif extra_strip:
            keys_to_remove.extend(sorted(extra_strip))

        reconciled_count = 0
        for sib_dir in sibling_dirs:
            try:
                require_within_root(sib_dir, flac_root)
            except ValueError:
                continue

            sib_flacs = [
                f for f in sorted(sib_dir.glob("*.flac")) if f.is_file() and not f.is_symlink()
            ]
            if not sib_flacs:
                continue

            sib_modified = False
            for f in sib_flacs:
                try:
                    require_within_root(f, flac_root)
                except ValueError:
                    continue

                tags: Dict[str, str] = {}
                if metadata.album and metadata.album != "Unknown Album" and fn_read(f, "ALBUM") != metadata.album:
                    tags["ALBUM"] = metadata.album
                if metadata.artist and metadata.artist != "Unknown Artist" and fn_read(f, "ALBUMARTIST") != metadata.artist:
                    tags["ALBUMARTIST"] = metadata.artist
                if unified_total is not None:
                    tot_str = str(unified_total)
                    if fn_read(f, "DISCTOTAL") != tot_str:
                        tags["DISCTOTAL"] = tot_str
                    if fn_read(f, "TOTALDISCS") != tot_str:
                        tags["TOTALDISCS"] = tot_str

                removals = [k for k in keys_to_remove if fn_read(f, k) is not None]
                if metadata.artist != "Unknown Artist" and fn_read(f, "ALBUM ARTIST") is not None:
                    removals.append("ALBUM ARTIST")

                if tags:
                    if fn_write(f, tags) is False:
                        logger.warning("Failed reconciling tags on sibling track %s", f)
                    else:
                        sib_modified = True
                if removals:
                    if fn_remove(f, removals) is False:
                        logger.warning("Failed removing conflicting tags on sibling track %s", f)
                    else:
                        sib_modified = True

            if sib_modified:
                reconciled_count += 1
                if final_opus_dir is not None and opus_root is not None:
                    sib_opus_dir = final_opus_dir.parent / sib_dir.name
                    if sib_opus_dir.exists() and sib_opus_dir.is_dir() and not sib_opus_dir.is_symlink():
                        try:
                            require_within_root(sib_opus_dir, opus_root)
                            tmp_opus = Path(tempfile.mkdtemp(prefix=".whipit-retag.", dir=sib_opus_dir))
                            try:
                                enc_ok = fn_enc(sib_flacs, sib_dir, tmp_opus, find_cover_art(sib_dir))
                                if enc_ok:
                                    fn_rg(tmp_opus, "opus")
                                    for encoded in tmp_opus.glob("*.opus"):
                                        os.replace(encoded, sib_opus_dir / encoded.name)
                            finally:
                                shutil.rmtree(tmp_opus, ignore_errors=True)
                        except Exception as exc:
                            logger.warning("Could not refresh sibling Opus mirror %s: %s", sib_opus_dir, exc)

        if reconciled_count and ui:
            ui.on_log(
                LogLevel.INFO,
                f"Reconciled multi-disc tags across {reconciled_count} sibling disc folder(s) for unified album grouping.",
            )

    def replicate_multidisc_artwork(
        self,
        final_dir: Path,
        cover_art: Optional[Path],
    ) -> None:
        if not cover_art or not cover_art.exists() or not final_dir.parent.exists():
            return
        parent_art = final_dir.parent / cover_art.name
        if not parent_art.exists():
            try:
                shutil.copy2(cover_art, parent_art)
            except OSError:
                pass
