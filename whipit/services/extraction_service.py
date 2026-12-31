"""Service encapsulating Whipper extraction execution, CUE/log reporting, and audio inventory validation."""

from __future__ import annotations

import logging
import os
import re
import shutil
import sys
import threading
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any, List, Optional, Tuple

import whipit.ripping.identify as ri_identify
import whipit.ripping.reports as ri_reports
import whipit.validation.flac as val_flac
import whipit.validation.tracks as val_tracks
from whipit.audio.metadata import _MBID_RE, clean_album_title, fetch_discogs_url_from_mbid, split_disc_suffix
from whipit.config import format_time_span
from whipit.models import AlbumMetadata, DiscTOCInfo, RipExecutionResult
from whipit.naming import format_album_stem, sanitise_string, truncate_to_bytes
from whipit.ripping.engine import RippingEngine
from whipit.ripping.identify import _MB_REL_RE
from whipit.ripping.pre_emphasis import (
    format_pre_emphasis_tracks,
    parse_cue_pre_emphasis,
    parse_whipper_log_pre_emphasis,
)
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


def _clean_tag_text(val: Optional[str], fallback: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", val or "").strip()
    return cleaned or fallback


def _consensus_tag(flac_files: Sequence[Path], fn_read_tag: Any, keys: Sequence[str]) -> Optional[str]:
    values: List[str] = []
    for f in flac_files:
        for key in keys:
            raw = fn_read_tag(f, key)
            if raw and str(raw).strip():
                values.append(str(raw).strip())
                break
    if not values:
        return None
    return Counter(values).most_common(1)[0][0]


def _resolve_disc_artist_and_album(
    flac_files: Sequence[Path],
    fn_read_tag: Any,
) -> Tuple[Optional[str], Optional[str]]:
    album_artist = _consensus_tag(flac_files, fn_read_tag, ("ALBUMARTIST", "ALBUM ARTIST"))
    if not album_artist:
        track_artists: List[str] = []
        for f in flac_files:
            raw_a = fn_read_tag(f, "ARTIST")
            if raw_a and str(raw_a).strip():
                track_artists.append(str(raw_a).strip())
        unique_artists = set(track_artists)
        if len(unique_artists) == 1:
            album_artist = track_artists[0]
        elif len(unique_artists) > 1:
            album_artist = "Various Artists"
    album_title = _consensus_tag(flac_files, fn_read_tag, ("ALBUM",))
    return album_artist, album_title


class ExtractionService:
    """Orchestrates optical disc extraction, audio track inspection, and metadata harvesting."""

    def __init__(self, engine_factory: Any = RippingEngine) -> None:
        self.engine: Optional[RippingEngine] = None
        self._engine_factory = engine_factory
        self._last_inspected_toc: Optional[Tuple[str, DiscTOCInfo]] = None

    def resolve_release_identification(
        self,
        device_path: str,
        release_id: Optional[str],
        current_metadata: AlbumMetadata,
        unknown_disc: bool,
        ui: UserInteractionPort,
        cancel_event: threading.Event,
    ) -> Tuple[bool, Optional[str], AlbumMetadata]:
        if (
            release_id
            or current_metadata.musicbrainz_id
            or current_metadata.source_provider not in (None, "musicbrainz")
            or unknown_disc
            or not ui.is_interactive()
        ):
            return True, release_id or current_metadata.musicbrainz_id, current_metadata

        ui.on_log(LogLevel.INFO, "Checking MusicBrainz for matching pressings...")
        insp = ri_identify.inspect_disc(device_path, cancel_event=cancel_event)
        insp_toc = getattr(insp, "toc", None)
        if insp_toc is not None:
            self._last_inspected_toc = (device_path, insp_toc)
        chosen_id: Optional[str] = release_id
        if insp.matching_releases and len(insp.matching_releases) > 1:
            chosen_mbid = ui.prompt_select_release(insp.matching_releases)
            if not chosen_mbid or cancel_event.is_set():
                ui.on_log(LogLevel.WARN, "Extraction cancelled at pressing selection.")
                return False, None, current_metadata
            chosen_id = chosen_mbid
        elif insp.matching_releases and len(insp.matching_releases) == 1:
            chosen_id = insp.matching_releases[0].mbid

        chosen_rel = None
        if insp.matching_releases:
            chosen_rel = next((r for r in insp.matching_releases if r.mbid == chosen_id), insp.matching_releases[0])

        rel_artist = chosen_rel.artist if chosen_rel and chosen_rel.artist != "Unknown Artist" else insp.artist
        rel_title = chosen_rel.title if chosen_rel and chosen_rel.title != "Unknown Album" else insp.title

        pe_ignored = bool(current_metadata.pre_emphasis_ignored)
        if pe_ignored:
            pe_tracks: List[int] = []
        else:
            insp_pe = list(getattr(insp, "pre_emphasis_tracks", ()) or ())
            pe_tracks = sorted(
                {int(t) for t in (*current_metadata.pre_emphasis_tracks, *insp_pe) if 1 <= int(t) <= 99}
            )

        if not pe_ignored and not current_metadata.pre_emphasis_tracks and pe_tracks:
            src = getattr(insp, "pre_emphasis_source", None) or "Disc TOC / Subcode"
            ui.on_log(
                LogLevel.INFO,
                f"Pre-emphasis detected on {format_pre_emphasis_tracks(pe_tracks)} ({src}); "
                "FLAC files will be tagged with PRE_EMPHASIS=1.",
            )
            if not ui.prompt_pre_emphasis(pe_tracks, source=src):
                pe_ignored = True
                pe_tracks = []

        chosen_provider = getattr(chosen_rel, "source_provider", None) or getattr(insp, "source_provider", None)
        is_genuine_mbid = bool(
            chosen_id
            and (chosen_provider in (None, "musicbrainz"))
            and _MBID_RE.fullmatch(str(chosen_id).strip())
        )
        whipper_release_id: Optional[str] = str(chosen_id).strip().lower() if is_genuine_mbid else None
        insp_isrcs = dict(getattr(insp, "track_isrcs", None) or {})
        merged_isrcs = dict(insp_isrcs)
        for tr in getattr(chosen_rel, "tracks", None) or ():
            if getattr(tr, "isrc", None):
                merged_isrcs.setdefault(tr.number, tr.isrc)
        merged_isrcs.update(current_metadata.track_isrcs)

        metadata = current_metadata
        if chosen_id and rel_artist != "Unknown Artist":
            clean_title = clean_album_title(rel_title)
            clean_artist = _clean_tag_text(rel_artist, "Unknown Artist")
            clean_album = _clean_tag_text(clean_title, "Unknown Album")
            chosen_disc_no = getattr(chosen_rel, "disc_number", None) or getattr(insp, "disc_number", None)
            chosen_tot_discs = getattr(chosen_rel, "total_discs", None) or getattr(insp, "total_discs", None)
            custom_titles = dict(current_metadata.custom_track_titles)
            custom_artists = dict(current_metadata.custom_track_artists)
            if not is_genuine_mbid and chosen_rel and chosen_rel.tracks:
                for tr in chosen_rel.tracks:
                    if tr.title and tr.number not in custom_titles:
                        custom_titles[tr.number] = tr.title
                    if tr.artist and tr.number not in custom_artists:
                        custom_artists[tr.number] = tr.artist

            dg_rel_id = (
                chosen_rel.external_id
                if chosen_rel and chosen_rel.source_provider == "discogs"
                else getattr(insp, "discogs_release_id", None)
            )
            dg_url = (
                f"https://www.discogs.com/release/{dg_rel_id}"
                if dg_rel_id and not is_genuine_mbid
                else insp.discogs_url
            )
            metadata = AlbumMetadata(
                artist=clean_artist,
                album=clean_album,
                disc_number=current_metadata.disc_number if current_metadata.disc_number is not None else chosen_disc_no,
                total_discs=current_metadata.total_discs if current_metadata.total_discs is not None else chosen_tot_discs,
                album_stem=format_album_stem(clean_artist, clean_album),
                musicbrainz_id=whipper_release_id,
                musicbrainz_url=f"https://musicbrainz.org/release/{whipper_release_id}" if whipper_release_id else None,
                musicbrainz_lookup_url=insp.mb_lookup_url,
                discogs_url=dg_url,
                year=current_metadata.year or getattr(chosen_rel, "year", None),
                genre=current_metadata.genre,
                country=current_metadata.country or getattr(chosen_rel, "country", None),
                cat_no=current_metadata.cat_no or getattr(chosen_rel, "cat_no", None),
                custom_track_titles=custom_titles,
                custom_track_artists=custom_artists,
                clear_musicbrainz_release_id=current_metadata.clear_musicbrainz_release_id,
                pre_emphasis_tracks=pe_tracks,
                pre_emphasis_ignored=pe_ignored,
                source_provider=chosen_provider or ("musicbrainz" if whipper_release_id else None),
                barcode=current_metadata.barcode or getattr(chosen_rel, "barcode", None) or getattr(insp, "barcode", None),
                label=current_metadata.label or getattr(chosen_rel, "label", None) or getattr(insp, "label", None),
                matrix_info=current_metadata.matrix_info or getattr(chosen_rel, "matrix_info", None) or getattr(insp, "matrix_info", None),
                discogs_release_id=current_metadata.discogs_release_id or dg_rel_id,
                discogs_artist_id=current_metadata.discogs_artist_id,
                track_isrcs=merged_isrcs,
            )
        elif (
            pe_tracks != current_metadata.pre_emphasis_tracks
            or pe_ignored != current_metadata.pre_emphasis_ignored
            or merged_isrcs != current_metadata.track_isrcs
            or (getattr(insp, "barcode", None) and not current_metadata.barcode)
        ):
            metadata = current_metadata.model_copy(
                update={
                    "pre_emphasis_tracks": pe_tracks,
                    "pre_emphasis_ignored": pe_ignored,
                    "track_isrcs": merged_isrcs,
                    "barcode": current_metadata.barcode or getattr(insp, "barcode", None),
                }
            )

        return True, whipper_release_id, metadata

    def extract_and_validate(
        self,
        device_path: str,
        speed: Optional[int],
        effective_offset: Optional[int],
        release_id: Optional[str],
        whipper_stage: Path,
        cache_dir: Path,
        full_log_path: Optional[Path],
        auto_eject: bool,
        keep_going: bool,
        unknown_disc: bool,
        current_metadata: AlbumMetadata,
        ui: UserInteractionPort,
        cancel_event: threading.Event,
        max_retries: int = 10,
        raw_rescue: bool = False,
    ) -> RipExecutionResult:
        wf = _wf()
        cls_engine = getattr(wf, "RippingEngine", self._engine_factory)

        engine = cls_engine(
            cache_dir=cache_dir,
            stage_dir=whipper_stage,
            device_path=device_path,
            speed=speed,
            offset=effective_offset,
            release_id=release_id,
            ui=ui,
            cancel_event=cancel_event,
            full_log_path=full_log_path,
            auto_eject=auto_eject,
            max_retries=max_retries,
        )
        self.engine = engine

        rip_result = engine.run_extraction(
            keep_going=keep_going,
            unknown_disc=unknown_disc,
            raw_rescue=raw_rescue,
        )

        exec_log = whipper_stage / "whipper_exec.log"
        if exec_log.exists() and full_log_path:
            try:
                shutil.copy2(exec_log, full_log_path)
                try:
                    os.chmod(full_log_path, 0o600)
                except OSError:
                    pass
            except Exception:
                pass

        if not rip_result.success or rip_result.cancelled or cancel_event.is_set():
            return RipExecutionResult(
                success=False,
                cancelled=bool(rip_result.cancelled or cancel_event.is_set()),
                partial=rip_result.partial,
                device_path=rip_result.device_path or device_path,
                effective_offset=rip_result.effective_offset,
                speed=rip_result.speed,
                elapsed_seconds=getattr(rip_result, "elapsed_seconds", None),
                average_speed_x=getattr(rip_result, "average_speed_x", None),
                content_dir=whipper_stage,
                flac_files=[],
                expected_tracks=0,
                health_status="Unknown",
                accuraterip_summary="Unknown",
                missing_tracks=[],
                metadata=current_metadata,
                error_message="Extraction halted or aborted by user.",
            )

        content_dir = whipper_stage
        while True:
            subdirs = [d for d in content_dir.iterdir() if d.is_dir()]
            subfiles = [f for f in content_dir.iterdir() if f.is_file() and f.name != "whipper_exec.log"]
            if len(subdirs) == 1 and len(subfiles) == 0:
                content_dir = subdirs[0]
            else:
                break

        flac_files = sorted(list(content_dir.glob("*.flac")))
        if not flac_files:
            return RipExecutionResult(
                success=False,
                cancelled=False,
                partial=rip_result.partial,
                device_path=rip_result.device_path,
                effective_offset=rip_result.effective_offset,
                speed=rip_result.speed,
                elapsed_seconds=getattr(rip_result, "elapsed_seconds", None),
                average_speed_x=getattr(rip_result, "average_speed_x", None),
                content_dir=content_dir,
                flac_files=[],
                expected_tracks=0,
                health_status="Unknown",
                accuraterip_summary="Unknown",
                missing_tracks=[],
                metadata=current_metadata,
                error_message="No audio tracks were extracted.",
            )

        fn_read_tag = getattr(wf, "read_flac_tag", val_flac.read_flac_tag)
        fn_find_cue = getattr(wf, "find_primary_cue", ri_reports.find_primary_cue)
        fn_find_log = getattr(wf, "find_whipper_log", ri_reports.find_whipper_log)
        fn_parse_cue = getattr(wf, "parse_cue_expected_tracks", ri_reports.parse_cue_expected_tracks)
        fn_parse_rep = getattr(wf, "parse_whipper_report", ri_reports.parse_whipper_report)
        fn_parse_track_ar = getattr(
            wf,
            "parse_whipper_track_statuses",
            ri_reports.parse_whipper_track_statuses,
        )
        fn_parse_track_ar_details = getattr(
            wf,
            "parse_whipper_accuraterip_details",
            ri_reports.parse_whipper_accuraterip_details,
        )
        fn_flac_dur = getattr(wf, "get_flac_duration_seconds", val_flac.get_flac_duration_seconds)
        fn_val_seq = getattr(wf, "validate_track_sequence", val_tracks.validate_track_sequence)

        sample_flac = flac_files[0] if flac_files else None
        tag_artist = current_metadata.artist if current_metadata.artist != "Unknown Artist" else "Unknown Artist"
        tag_album = current_metadata.album if current_metadata.album != "Unknown Album" else "Unknown Album"
        consensus_artist, consensus_album = _resolve_disc_artist_and_album(flac_files, fn_read_tag)
        if consensus_artist:
            tag_artist = consensus_artist
        if consensus_album:
            tag_album = consensus_album

        cleaned_album_tag = clean_album_title(tag_album)
        stub_stem = truncate_to_bytes(f"{sanitise_string(tag_artist)} - {sanitise_string(cleaned_album_tag)}", max_bytes=180)

        cue_path = fn_find_cue(whipper_stage)
        log_path = fn_find_log(whipper_stage)
        cue_synthesized = cue_path is None
        log_synthesized = log_path is None

        if not cue_path or not log_path:
            ui.on_log(LogLevel.WARN, "Missing CUE/log from partial rip; synthesizing metadata...")

        if not cue_path:
            cue_path = content_dir / f"{stub_stem} (WhipIt partial stub).cue"
            cue_artist = _cue_escape(tag_artist)
            cue_album = _cue_escape(tag_album)
            cue_lines = [f'PERFORMER "{cue_artist}"', f'TITLE "{cue_album} (Partial)"']
            for f in flac_files:
                tn = fn_read_tag(f, "TRACKNUMBER") or "1"
                t_num = _ascii_int(tn) or 1
                cue_lines.append(f'FILE "{_cue_escape(f.name)}" WAVE')
                cue_lines.append(f"  TRACK {t_num:02d} AUDIO")
                cue_lines.append("    INDEX 01 00:00:00")
            cue_path.write_text("\n".join(cue_lines) + "\n", encoding="utf-8")

        if not log_path:
            log_path = content_dir / f"{stub_stem} (WhipIt partial stub).log"
            log_lines = [
                "WhipIt synthesized stub log — NOT produced by whipper; no verification was performed.",
                "Health status: Extraction halted with errors (Partial)",
                "AccurateRip summary: Unverified (Partial rip)",
            ]
            for f in flac_files:
                log_lines.append(f"Filename: {f.name}")
                log_lines.append("Status: Not verified")
            log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

        extracted_numbers = set()
        tag_expected_total = 0
        for f in flac_files:
            raw_tn = fn_read_tag(f, "TRACKNUMBER")
            parsed_num = _ascii_int(raw_tn)
            if parsed_num is not None:
                extracted_numbers.add(parsed_num)
            if tag_expected_total == 0:
                raw_tot = fn_read_tag(f, "TOTALTRACKS") or fn_read_tag(f, "TRACKTOTAL")
                tot = _ascii_int(raw_tot)
                if tot:
                    tag_expected_total = tot
                elif raw_tn and "/" in raw_tn:
                    tot_slash = _ascii_int(raw_tn.split("/", 1)[1])
                    if tot_slash:
                        tag_expected_total = tot_slash

        early_lookup_url = current_metadata.musicbrainz_lookup_url
        if not early_lookup_url and exec_log.exists():
            m_look_early = re.search(
                r"MusicBrainz lookup URL\s*[:\s]\s*(https?://musicbrainz\.org/cdtoc/attach\S+)",
                exec_log.read_text(errors="ignore"),
            )
            if m_look_early:
                early_lookup_url = m_look_early.group(1).strip()

        early_url_toc = ri_reports.parse_toc_from_mb_lookup_url(early_lookup_url)
        early_log_toc = (
            ri_reports.parse_toc_from_whipper_log(log_path)
            if not log_synthesized and log_path
            else None
        )
        early_toc_files = sorted(content_dir.glob("*.toc")) or sorted(whipper_stage.glob("*.toc"))
        early_cdrdao_toc = ri_reports.parse_cdrdao_toc_info(early_toc_files[0]) if early_toc_files else None
        early_cached_toc = (
            self._last_inspected_toc[1]
            if self._last_inspected_toc and self._last_inspected_toc[0] == (rip_result.device_path or device_path)
            else None
        )
        early_toc = ri_reports.merge_toc_info(
            ri_reports.merge_toc_info(early_url_toc, early_log_toc),
            ri_reports.merge_toc_info(early_cdrdao_toc, early_cached_toc),
        )

        expected_tracks = 0 if cue_synthesized else fn_parse_cue(cue_path)
        if expected_tracks == 0 and early_toc is not None:
            expected_tracks = early_toc.last_audio_track - early_toc.first_track + 1
        if expected_tracks == 0 and exec_log.exists():
            m_tot = re.findall(
                r"(?:Reading|Copying|Ripping)\s+track\s+\d+\s+of\s+(\d+)",
                exec_log.read_text(errors="ignore"),
                re.IGNORECASE,
            )
            if m_tot:
                expected_tracks = max(int(t) for t in m_tot)
        if expected_tracks == 0 and tag_expected_total > 0:
            expected_tracks = tag_expected_total
        expected_tracks = max(expected_tracks, max(extracted_numbers, default=0))
        if expected_tracks == 0:
            expected_tracks = len(flac_files)

        health, ar_summary, _, _ = fn_parse_rep(log_path)
        track_ar_statuses = fn_parse_track_ar(log_path) if log_path else {}
        track_ar_details = (
            fn_parse_track_ar_details(log_path)
            if (log_path and not log_synthesized)
            else {}
        )
        mismatched_tracks = sorted(t for t, st in track_ar_statuses.items() if st == "mismatch")

        if log_synthesized:
            logger.info(
                "[AccurateRip] Verification skipped: synthesized partial stub log "
                "(no whipper AccurateRip report)."
            )
        else:
            ar_low = (ar_summary or "").lower()
            all_no_match = bool(track_ar_statuses) and all(
                st == "no_match" for st in track_ar_statuses.values()
            )
            is_ar_absent = any(
                tok in ar_low
                for tok in (
                    "not present",
                    "not in database",
                    "not in accuraterip",
                    "not found",
                )
            ) or all_no_match
            if is_ar_absent:
                logger.info(
                    "[AccurateRip] Query completed: Disc not present in AccurateRip database (%s). "
                    "Proceeding to CTDB verification.",
                    ar_summary,
                )
            elif ar_summary and ar_summary != "Unknown":
                logger.info("[AccurateRip] Summary: %s", ar_summary)

            for t_num, st in sorted(track_ar_statuses.items()):
                detail = track_ar_details.get(t_num) or {}
                parts: List[str] = []
                ver = detail.get("version")
                conf = detail.get("confidence")
                local_crc = detail.get("local_crc")
                db_crc = detail.get("db_crc")
                if st == "accurate":
                    if conf:
                        parts.append(f"confidence={conf}")
                    crc_val = local_crc or db_crc
                    if crc_val:
                        parts.append(f"CRC32={crc_val}")
                    ver_txt = f" {ver}" if ver else ""
                    suffix = f" ({', '.join(parts)})" if parts else ""
                    logger.info("[AccurateRip] Track %02d: Verified%s%s.", t_num, ver_txt, suffix)
                elif st == "mismatch":
                    if local_crc:
                        parts.append(f"local={local_crc}")
                    if db_crc:
                        parts.append(f"DB={db_crc}")
                    if conf:
                        parts.append(f"confidence={conf}")
                    suffix = f" ({', '.join(parts)})" if parts else ""
                    logger.warning("[AccurateRip] Track %02d: AccurateRip CRC mismatch%s.", t_num, suffix)
                elif st == "no_match":
                    logger.debug("[AccurateRip] Track %02d: Not present in AccurateRip database.", t_num)

        cue_pre = parse_cue_pre_emphasis(cue_path) if cue_path else []
        log_pre = parse_whipper_log_pre_emphasis(log_path) if log_path else []
        if current_metadata.pre_emphasis_ignored:
            final_pre_tracks: List[int] = []
            final_pre_ignored = True
        else:
            final_pre_tracks = sorted(set(current_metadata.pre_emphasis_tracks) | set(cue_pre) | set(log_pre))
            final_pre_ignored = False
            if not current_metadata.pre_emphasis_tracks and final_pre_tracks:
                if cue_pre and log_pre:
                    src = "CUE & Rip Log"
                elif cue_pre:
                    src = "CUE"
                else:
                    src = "Rip Log"
                ui.on_log(
                    LogLevel.INFO,
                    f"Pre-emphasis detected on {format_pre_emphasis_tracks(final_pre_tracks)} ({src}); "
                    "FLAC files will be tagged with PRE_EMPHASIS=1.",
                )
                if not ui.prompt_pre_emphasis(final_pre_tracks, source=src):
                    final_pre_ignored = True
                    final_pre_tracks = []

        rip_elapsed = getattr(rip_result, "elapsed_seconds", None)
        total_audio_sec = sum(fn_flac_dur(f) or 0.0 for f in flac_files)

        avg_speed_x: Optional[float] = None
        if rip_elapsed and rip_elapsed > 0 and total_audio_sec > 0:
            avg_speed_x = round(total_audio_sec / rip_elapsed, 2)
            try:
                rip_result.average_speed_x = avg_speed_x
            except (AttributeError, TypeError):
                pass
            ui.on_log(
                LogLevel.INFO,
                f"Extraction throughput: {len(flac_files)} tracks [{format_time_span(total_audio_sec)} audio] in {format_time_span(rip_elapsed)} (Average speed: {avg_speed_x:.1f}x).",
            )

        seq_ok, errors = fn_val_seq(content_dir, expected_tracks)

        missing = [i for i in range(1, expected_tracks + 1) if i not in extracted_numbers]

        is_partial = rip_result.partial or not seq_ok or (expected_tracks > len(flac_files)) or bool(missing)
        has_health_errors = (health != "No errors occurred" and health != "Unknown")

        if is_partial and missing:
            ui.on_log(LogLevel.WARN, f"Partial extraction: {len(flac_files)} of {expected_tracks} tracks readable. Missing tracks: {missing}")
        elif has_health_errors:
            ui.on_log(LogLevel.WARN, f"Extraction health note: {health}")

        metadata = current_metadata.model_copy(
            update={"pre_emphasis_tracks": final_pre_tracks, "pre_emphasis_ignored": final_pre_ignored}
        )
        art_lookup_mbid: Optional[str] = release_id.strip().lower() if (release_id and _MBID_RE.fullmatch(release_id.strip())) else None
        if sample_flac:
            tag_artist_read = consensus_artist
            tag_album_read = consensus_album
            artist = tag_artist_read or (current_metadata.artist if current_metadata.artist != "Unknown Artist" else "Unknown Artist")
            album = tag_album_read or (current_metadata.album if current_metadata.album != "Unknown Album" else "Unknown Album")

            disc_str = _consensus_tag(flac_files, fn_read_tag, ("DISCNUMBER", "DISC"))
            total_disc_str = _consensus_tag(flac_files, fn_read_tag, ("DISCTOTAL", "TOTALDISCS"))

            disc_no = _ascii_int(disc_str)
            tot_discs = _ascii_int(total_disc_str)

            detected_mbid = release_id or _consensus_tag(flac_files, fn_read_tag, ("MUSICBRAINZ_ALBUMID", "MUSICBRAINZ_RELEASEID"))
            if not detected_mbid and exec_log.exists():
                m_mb = _MB_REL_RE.search(exec_log.read_text(errors="ignore"))
                if m_mb:
                    detected_mbid = m_mb.group(1).lower()
            detected_mbid = detected_mbid.strip().lower() if (detected_mbid and _MBID_RE.fullmatch(detected_mbid.strip())) else None
            art_lookup_mbid = detected_mbid

            is_detached = bool(current_metadata.clear_musicbrainz_release_id)
            if is_detached:
                mbid = None
                mb_url = None
                discogs_url = None
            else:
                mbid = detected_mbid
                mb_url = f"https://musicbrainz.org/release/{mbid}" if mbid else None
                try:
                    discogs_url = fetch_discogs_url_from_mbid(mbid, artist=artist, title=album) if mbid else None
                except Exception as exc:
                    ui.on_log(LogLevel.WARN, f"Metadata enrichment skipped: {exc}")
                    discogs_url = None

            lookup_url = None
            if exec_log.exists():
                m_look = re.search(r"MusicBrainz lookup URL\s*[:\s]\s*(https?://musicbrainz\.org/cdtoc/attach\S+)", exec_log.read_text(errors="ignore"))
                if m_look:
                    lookup_url = m_look.group(1).strip()
            if not lookup_url:
                lookup_url = current_metadata.musicbrainz_lookup_url

            if mb_url:
                ui.on_log(LogLevel.INFO, f"MusicBrainz Release: {mb_url}")
            if discogs_url:
                ui.on_log(LogLevel.INFO, f"Discogs Entry: {discogs_url}")
            if lookup_url:
                ui.on_log(LogLevel.INFO, f"MusicBrainz Submit/Attach URL: {lookup_url}")

            has_user_artist = bool(current_metadata.artist and current_metadata.artist != "Unknown Artist")
            has_user_album = bool(current_metadata.album and current_metadata.album != "Unknown Album")
            raw_artist = current_metadata.artist if has_user_artist else artist
            raw_album = current_metadata.album if has_user_album else album
            if raw_artist == raw_album and artist != "Unknown Artist" and artist != album:
                logger.debug(
                    "Healed artist==album collision (%r) using harvested FLAC tag artist=%r",
                    raw_artist,
                    artist,
                )
                raw_artist = artist
            final_artist = _clean_tag_text(raw_artist, "Unknown Artist")
            album_for_tag = raw_album if has_user_album else clean_album_title(raw_album)
            if not has_user_album:
                base_album, parsed_disc, parsed_tot = split_disc_suffix(album_for_tag)
                if parsed_disc is not None:
                    album_for_tag = base_album
                    if disc_no is None:
                        disc_no = parsed_disc
                    if tot_discs is None and parsed_tot is not None:
                        tot_discs = parsed_tot
            final_album = _clean_tag_text(album_for_tag, "Unknown Album")
            final_disc_no = current_metadata.disc_number if current_metadata.disc_number is not None else disc_no
            final_tot_discs = current_metadata.total_discs if current_metadata.total_discs is not None else tot_discs
            stem = format_album_stem(final_artist, final_album)

            logger.debug(
                "Resolved extraction metadata: raw=(artist=%r, album=%r) -> "
                "final=(artist=%r, album=%r, disc=%s/%s, mbid=%s, detached=%s)",
                tag_artist_read,
                tag_album_read,
                final_artist,
                final_album,
                final_disc_no,
                final_tot_discs,
                mbid,
                is_detached,
            )
            resolved_provider = current_metadata.source_provider or ("musicbrainz" if mbid else None)
            metadata = AlbumMetadata(
                artist=final_artist,
                album=final_album,
                disc_number=final_disc_no,
                total_discs=final_tot_discs,
                album_stem=stem,
                musicbrainz_id=mbid,
                musicbrainz_url=mb_url,
                musicbrainz_lookup_url=lookup_url,
                discogs_url=discogs_url or current_metadata.discogs_url,
                year=current_metadata.year,
                genre=current_metadata.genre,
                country=current_metadata.country,
                cat_no=current_metadata.cat_no,
                custom_track_titles=current_metadata.custom_track_titles,
                custom_track_artists=current_metadata.custom_track_artists,
                clear_musicbrainz_release_id=is_detached,
                pre_emphasis_tracks=final_pre_tracks,
                pre_emphasis_ignored=final_pre_ignored,
                source_provider=resolved_provider,
                barcode=current_metadata.barcode,
                label=current_metadata.label,
                matrix_info=current_metadata.matrix_info,
                discogs_release_id=current_metadata.discogs_release_id,
                discogs_artist_id=current_metadata.discogs_artist_id,
                track_isrcs=current_metadata.track_isrcs,
            )

        url_toc = ri_reports.parse_toc_from_mb_lookup_url(metadata.musicbrainz_lookup_url)
        log_toc = ri_reports.parse_toc_from_whipper_log(log_path) if log_path else None
        toc_files = sorted(content_dir.glob("*.toc")) or sorted(whipper_stage.glob("*.toc"))
        cdrdao_toc = ri_reports.parse_cdrdao_toc_info(toc_files[0]) if toc_files else None
        cached_toc = (
            self._last_inspected_toc[1]
            if self._last_inspected_toc and self._last_inspected_toc[0] == (rip_result.device_path or device_path)
            else None
        )
        resolved_toc = ri_reports.merge_toc_info(
            ri_reports.merge_toc_info(url_toc, log_toc),
            ri_reports.merge_toc_info(cdrdao_toc, cached_toc),
        )

        return RipExecutionResult(
            success=True,
            cancelled=False,
            partial=is_partial,
            device_path=rip_result.device_path,
            effective_offset=rip_result.effective_offset,
            speed=rip_result.speed,
            elapsed_seconds=rip_elapsed,
            average_speed_x=avg_speed_x,
            content_dir=content_dir,
            flac_files=flac_files,
            expected_tracks=expected_tracks,
            health_status=health,
            accuraterip_summary=ar_summary,
            missing_tracks=missing,
            sequence_valid=seq_ok,
            total_audio_seconds=round(total_audio_sec, 2) if total_audio_sec > 0 else None,
            metadata=metadata,
            cue_path=cue_path,
            log_path=log_path,
            raw_tag_artist=tag_artist,
            raw_tag_album=tag_album,
            art_lookup_mbid=art_lookup_mbid,
            toc=resolved_toc,
            mismatched_tracks=mismatched_tracks,
        )
