"""Non-destructive optical disc identification and MusicBrainz lookup."""

from __future__ import annotations

import json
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
from typing import Callable, Dict, List, Optional, Sequence

from whipit.audio.metadata import clean_album_title
from whipit.config import drive_has_disc, release_drive_locks
from whipit.inhibit import unmount_cdda_device
from whipit.metadata.discid import compute_mb_discid, estimate_toc_duration_seconds
from whipit.models import DiscTOCInfo, ReleaseOption, TrackInfo
from whipit.ripping.pre_emphasis import detect_pre_emphasis
from whipit.ripping.reports import merge_toc_info, parse_toc_from_mb_lookup_url
from whipit.ripping.toc_ioctl import read_toc_via_ioctl

logger = logging.getLogger(__name__)

_MB_REL_RE = re.compile(
    r"(?:https?://musicbrainz\.org/release/|(?:\bRelease|\bURL)\s*:\s*(?:https?://musicbrainz\.org/release/)?)([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)

_PROVIDER_DISPLAY_NAMES: Dict[str, str] = {
    "musicbrainz": "MusicBrainz",
    "discogs": "Discogs",
    "cdtext": "CD-TEXT",
    "acoustid": "AcoustID",
}


def _format_provider_names(provider_ids: Sequence[str]) -> str:
    return ", ".join(_PROVIDER_DISPLAY_NAMES.get(pid, pid) for pid in provider_ids)


@dataclass
class DiscInspectionResult:
    success: bool
    artist: str = "Unknown Artist"
    title: str = "Unknown Album"
    duration: Optional[str] = None
    tracks_count: Optional[int] = None
    mbid: Optional[str] = None
    mb_url: Optional[str] = None
    mb_lookup_url: Optional[str] = None
    discogs_url: Optional[str] = None
    barcode: Optional[str] = None
    cat_no: Optional[str] = None
    disc_number: Optional[int] = None
    total_discs: Optional[int] = None
    disc_id: Optional[str] = None
    disambiguation: Optional[str] = None
    matching_releases: List[ReleaseOption] = field(default_factory=list)
    tracks: List[TrackInfo] = field(default_factory=list)
    raw_output: str = ""
    error_message: Optional[str] = None
    mb_unavailable: bool = False
    has_pre_emphasis: bool = False
    pre_emphasis_tracks: List[int] = field(default_factory=list)
    pre_emphasis_source: Optional[str] = None
    toc: Optional[DiscTOCInfo] = None
    source_provider: Optional[str] = None
    external_id: Optional[str] = None
    label: Optional[str] = None
    matrix_info: Optional[str] = None
    discogs_release_id: Optional[str] = None
    track_isrcs: Dict[int, str] = field(default_factory=dict)
    checked_providers: List[str] = field(default_factory=list)
    skipped_providers: Dict[str, str] = field(default_factory=dict)
    failed_providers: Dict[str, str] = field(default_factory=dict)


def format_duration(dur_str: Optional[str]) -> Optional[str]:
    if not dur_str:
        return None
    try:
        parts = dur_str.split(".")[0].split(":")
        if len(parts) == 3:
            h, m, s = int(parts[0]), parts[1], parts[2]
            return f"{m}:{s}" if h == 0 else f"{h}:{m}:{s}"
        return dur_str.split(".")[0]
    except Exception:
        return dur_str


def _format_seconds_mm_ss(seconds: float) -> str:
    tot = max(0, int(round(seconds)))
    h, rem = divmod(tot, 3600)
    m, s = divmod(rem, 60)
    return f"{m:02d}:{s:02d}" if h == 0 else f"{h}:{m:02d}:{s:02d}"


def _build_mb_lookup_url(toc: DiscTOCInfo, disc_id: str) -> str:
    tracks_count = toc.last_audio_track - toc.first_track + 1
    toc_vals = [toc.first_track, toc.last_audio_track, toc.leadout_offset, *toc.track_offsets]
    toc_str = "+".join(str(v) for v in toc_vals)
    return f"https://musicbrainz.org/cdtoc/attach?id={disc_id}&tracks={tracks_count}&toc={toc_str}"


def _parse_cd_discid_output(stdout: str) -> Optional[DiscTOCInfo]:
    parts = (stdout or "").strip().split()
    if len(parts) < 4:
        return None
    try:
        n_tracks = int(parts[1])
        if not (1 <= n_tracks <= 99) or len(parts) != n_tracks + 3:
            return None
        offsets = [int(tok) for tok in parts[2 : 2 + n_tracks]]
        total_seconds = int(parts[2 + n_tracks])
        leadout = total_seconds * 75
        if leadout <= offsets[-1]:
            return None
        pregap = max(0, offsets[0] - 150) if offsets[0] > 150 else 0
        return DiscTOCInfo(
            first_track=1,
            last_audio_track=n_tracks,
            track_offsets=offsets,
            leadout_offset=leadout,
            pregap_frames=pregap,
        )
    except (ValueError, TypeError):
        return None


def _read_toc_via_cd_discid(
    device_path: str,
    timeout: float = 10.0,
    cancel_event: Optional[threading.Event] = None,
) -> Optional[DiscTOCInfo]:
    """Lightweight fallback TOC scan using cd-discid when whipper/cdrdao fail."""
    if cancel_event and cancel_event.is_set():
        return None
    if not shutil.which("cd-discid"):
        logger.debug("[%s] cd-discid not installed; skipping cd-discid fallback", device_path)
        return None
    try:
        logger.debug("[%s] Running fallback TOC scan: cd-discid %s", device_path, device_path)
        res = subprocess.run(
            ["cd-discid", device_path],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=max(1.0, float(timeout)),
            check=False,
        )
        if res.returncode != 0 or not (res.stdout or "").strip():
            logger.debug("[%s] cd-discid exited with status %s", device_path, res.returncode)
            return None
        return _parse_cd_discid_output(res.stdout)
    except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
        logger.debug("[%s] cd-discid fallback failed: %s", device_path, exc)
        return None


def _log_pre_emphasis_result(device_path: str, pe_res: object) -> None:
    subcode = getattr(pe_res, "subcode", None)
    scan_performed = bool(getattr(pe_res, "scan_performed", False))
    timed_out = bool(getattr(pe_res, "timed_out", False))
    error_message = getattr(pe_res, "error_message", None)
    tracks = list(getattr(pe_res, "tracks", ()) or ())
    logger.debug(
        "[%s] Pre-emphasis/subcode scan finished: scan_performed=%s timed_out=%s "
        "pre_emphasis=%s has_subcode=%s error=%r",
        device_path,
        scan_performed,
        timed_out,
        tracks,
        bool(subcode and subcode.has_meaningful_data),
        error_message,
    )
    if timed_out or (not scan_performed and error_message):
        logger.warning(
            "[%s] Subcode/pre-emphasis scan incomplete: %s",
            device_path,
            error_message or "timed out",
        )


def _terminate_process_group(proc: subprocess.Popen, timeout: float = 1.0) -> None:
    try:
        pgid = os.getpgid(proc.pid)
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()
    except (ProcessLookupError, OSError):
        try:
            if hasattr(proc, "terminate"):
                proc.terminate()
            if hasattr(proc, "wait"):
                proc.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, OSError, Exception):
            try:
                if hasattr(proc, "kill"):
                    proc.kill()
                if hasattr(proc, "wait"):
                    proc.wait()
            except OSError:
                pass


def inspect_disc(
    device_path: str = "/dev/cdrom",
    timeout: float = 120.0,
    output_callback: Optional[Callable[[str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> DiscInspectionResult:
    unmount_cdda_device(device_path)

    if not drive_has_disc(device_path, wait_ready=True, timeout=8.0):
        return DiscInspectionResult(
            success=False,
            error_message=f"No Audio CD detected in {device_path} (tray empty or disc unreadable).",
        )

    unmount_cdda_device(device_path)

    cmd = ["whipper", "--drive-auto-close=False", "cd", "-d", device_path, "info"]
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"

    collected_lines = []
    start_time = time.time()
    timed_out = False
    proc = None

    try:
        logger.debug("[%s] inspect_disc spawning cmd=%s timeout=%.1fs", device_path, cmd, timeout)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            bufsize=1,
            start_new_session=True,
        )

        line_queue: queue.Queue[Optional[str]] = queue.Queue()

        def _reader() -> None:
            if not proc or not proc.stdout:
                line_queue.put(None)
                return
            try:
                for line in iter(proc.stdout.readline, ""):
                    line_queue.put(line)
            except Exception:
                pass
            finally:
                line_queue.put(None)
                try:
                    if proc and proc.stdout:
                        proc.stdout.close()
                except Exception:
                    pass

        reader_t = threading.Thread(target=_reader, daemon=True)
        reader_t.start()

        while True:
            if cancel_event and cancel_event.is_set():
                _terminate_process_group(proc)
                return DiscInspectionResult(
                    success=False,
                    raw_output="".join(collected_lines),
                    error_message="Disc inspection cancelled.",
                )

            if time.time() - start_time > timeout:
                timed_out = True
                _terminate_process_group(proc)
                break

            try:
                item = line_queue.get(timeout=0.1)
            except queue.Empty:
                if proc.poll() is not None:
                    reader_t.join(timeout=0.5)
                    while not line_queue.empty():
                        leftover = line_queue.get_nowait()
                        if leftover:
                            collected_lines.append(leftover)
                            if output_callback:
                                output_callback(leftover.rstrip())
                    break
                continue

            if item is None:
                break

            clean_item = item.strip()
            has_seen_releases = any("matching releases:" in ln.lower() for ln in collected_lines)
            has_seen_not_found = any(
                "release not found" in ln.lower() or "notfoundexception" in ln.lower()
                for ln in collected_lines
            )

            # Abort only when Whipper transitions to the slow trailing subchannel/TOC scan
            is_trailing_table_scan = (
                re.search(r"reading table\s+\d+\s*%", clean_item, re.IGNORECASE)
                or (
                    has_seen_releases
                    and (
                        re.search(r"^table of contents(?:\s*\(cdrdao\))?:?", clean_item, re.IGNORECASE)
                        or re.search(r"track\s+\d+\s+finished,\s*found\s+\d+\s+q\s+sub-channels", clean_item, re.IGNORECASE)
                    )
                )
                or (
                    has_seen_not_found
                    and (
                        re.search(r"reading table\s+\d+\s*%", clean_item, re.IGNORECASE)
                        or re.search(r"^table of contents(?:\s*\(cdrdao\))?:?", clean_item, re.IGNORECASE)
                        or re.search(r"track\s+\d+\s+finished,\s*found\s+\d+\s+q\s+sub-channels", clean_item, re.IGNORECASE)
                    )
                )
            )

            if is_trailing_table_scan:
                logger.debug("[%s] inspect_disc terminating early at trailing table scan", device_path)
                collected_lines.append(item)
                _terminate_process_group(proc)
                break

            collected_lines.append(item)
            if output_callback:
                output_callback(item.rstrip())

        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            _terminate_process_group(proc, timeout=0.5)

    except Exception as exc:
        return DiscInspectionResult(
            success=False,
            raw_output="".join(collected_lines),
            error_message=f"Error executing whipper: {exc}",
        )

    out = "".join(collected_lines)

    duration = None
    tracks_count = None

    m_dur = re.search(r"Disc duration:\s*([0-9:.]+)", out)
    if m_dur:
        duration = format_duration(m_dur.group(1).strip())

    m_tracks = re.search(r"(\d+)\s+audio tracks?", out, re.IGNORECASE)
    if m_tracks:
        tracks_count = int(m_tracks.group(1))

    m_lookup = re.search(r"MusicBrainz lookup URL\s*[:\s]\s*(https?://musicbrainz\.org/cdtoc/attach\S+)", out)
    mb_lookup_url = m_lookup.group(1).strip() if m_lookup else None

    m_discid = re.search(r"MusicBrainz disc id\s+([A-Za-z0-9_.-]+)", out)
    disc_id = m_discid.group(1).strip() if m_discid else None

    if cancel_event and cancel_event.is_set():
        return DiscInspectionResult(
            success=False,
            raw_output=out,
            error_message="Disc inspection cancelled.",
        )

    mb_releases_map = {}
    mb_lookup_failed = False
    mb_checked_directly = False
    mb_error_detail: Optional[str] = None
    if disc_id:
        try:
            import urllib.error

            from whipit import __version__
            from whipit.audio import metadata as _meta
            from whipit.net import fetch_bounded
            mb_disc_url = f"https://musicbrainz.org/ws/2/discid/{disc_id}?fmt=json"
            req_headers = {
                "User-Agent": f"WhipIt/{__version__} (https://github.com/mathewcallaghan/WhipIt)",
                "Accept": "application/json",
            }
            mb_json = {}
            for attempt in range(2):
                _meta._mb_throttle(1.1 if attempt == 0 else 2.0)
                try:
                    raw_mb = fetch_bounded(
                        mb_disc_url,
                        headers=req_headers,
                        suffixes=("musicbrainz.org",),
                        max_bytes=1_000_000,
                        timeout=10.0,
                    )
                    mb_json = json.loads(raw_mb.decode("utf-8"))
                    mb_checked_directly = True
                    break
                except urllib.error.HTTPError as err:
                    if err.code in (429, 502, 503, 504) and attempt == 0:
                        continue
                    if err.code == 404:
                        mb_checked_directly = True
                    else:
                        mb_lookup_failed = True
                        mb_error_detail = f"HTTP {err.code}"
                    raise
                except (urllib.error.URLError, ConnectionResetError) as err:
                    if attempt == 0:
                        continue
                    mb_lookup_failed = True
                    mb_error_detail = str(err)
                    raise
                except Exception as err:
                    mb_lookup_failed = True
                    mb_error_detail = str(err)
                    raise
                finally:
                    _meta._mb_mark_done()
            releases = mb_json.get("releases", [])
            for r in releases:
                rid = r.get("id", "").lower()
                if not rid:
                    continue
                r_cat = None
                for li in (r.get("label-info") or []):
                    if isinstance(li, dict) and li.get("catalog-number"):
                        r_cat = li.get("catalog-number")
                        break
                caa_info = r.get("cover-art-archive") or {}
                has_art = bool(caa_info.get("artwork") or caa_info.get("front"))
                credits = r.get("artist-credit", [])
                r_artist = "".join(
                    (c.get("name", "") + c.get("joinphrase", "")) for c in credits if isinstance(c, dict)
                ).strip() if credits else None

                r_disc_no = None
                r_media = r.get("media") or []
                r_tot_discs = r.get("media-count") or (len(r_media) if isinstance(r_media, list) and r_media else None)
                for m in r_media:
                    if isinstance(m, dict):
                        m_discs = m.get("discs") or []
                        if any(isinstance(d, dict) and d.get("id") == disc_id for d in m_discs):
                            r_disc_no = m.get("position")
                            break
                if r_disc_no is None and len(r_media) == 1 and isinstance(r_media[0], dict):
                    r_disc_no = r_media[0].get("position")

                mb_releases_map[rid] = {
                    "artist": r_artist,
                    "title": r.get("title"),
                    "country": r.get("country"),
                    "date": r.get("date", "").split("-")[0] if r.get("date") else None,
                    "barcode": r.get("barcode"),
                    "cat_no": r_cat,
                    "disambiguation": r.get("disambiguation"),
                    "has_cover_art": has_art,
                    "disc_number": r_disc_no,
                    "total_discs": r_tot_discs,
                }
            if releases and "Matching releases:" not in out:
                rel_lines = ["\nMatching releases:\n"]
                for r in releases:
                    r_id = r.get("id", "")
                    r_title = r.get("title", "")
                    r_artist = ""
                    credits = r.get("artist-credit", [])
                    if credits:
                        r_artist = "".join(
                            (c.get("name", "") + c.get("joinphrase", "")) for c in credits if isinstance(c, dict)
                        ).strip()
                    r_date = r.get("date", "")
                    r_country = r.get("country", "")
                    r_barcode = r.get("barcode", "")
                    rel_lines.append(f"Artist : {r_artist}\nTitle : {r_title}\nRelease : https://musicbrainz.org/release/{r_id}\n")
                    if r_date:
                        rel_lines.append(f"Date : {r_date}\n")
                    if r_country:
                        rel_lines.append(f"Country : {r_country}\n")
                    if r_barcode:
                        rel_lines.append(f"Barcode : {r_barcode}\n")
                    rel_lines.append("\n")
                out += "".join(rel_lines)
        except Exception:
            pass

    matching_releases: List[ReleaseOption] = []
    if "Matching releases:" in out:
        rel_section = out.split("Matching releases:", 1)[1]
        for end_marker in ("Table of contents", "Reading table", "CRITICAL:", "Traceback"):
            if end_marker in rel_section:
                rel_section = rel_section.split(end_marker, 1)[0]

        raw_blocks = [b.strip() for b in re.split(r"\n\s*\n+", rel_section) if b.strip()]
        if len(raw_blocks) == 1 and len(_MB_REL_RE.findall(raw_blocks[0])) > 1:
            lines = raw_blocks[0].splitlines()
            current_block = []
            new_blocks = []
            for line in lines:
                if re.match(r"^\s*(?:Artist|Title)\s*:", line) and any(_MB_REL_RE.search(ln) for ln in current_block):
                    new_blocks.append("\n".join(current_block))
                    current_block = [line]
                else:
                    current_block.append(line)
            if current_block:
                new_blocks.append("\n".join(current_block))
            raw_blocks = new_blocks

        for block in raw_blocks:
            if not block.strip():
                continue

            m_u = _MB_REL_RE.search(block)
            if m_u:
                mbid = m_u.group(1).lower()
                m_a = re.search(r"^\s*Artist\s*:\s*(.+)$", block, re.MULTILINE)
                m_t = re.search(r"^\s*Title\s*:\s*(.+)$", block, re.MULTILINE)
                m_c = re.search(r"^\s*Country\s*:\s*(.+)$", block, re.MULTILINE)
                m_cat = re.search(r"^\s*Cat no\s*:\s*(.+)$", block, re.MULTILINE)
                m_bar = re.search(r"^\s*Barcode\s*:\s*(.+)$", block, re.MULTILINE)
                m_bdur = re.search(r"^\s*Duration\s*:\s*(.+)$", block, re.MULTILINE)
                m_y = re.search(r"^\s*(?:Year|Date)\s*:\s*(.+)$", block, re.MULTILINE)

                block_disc_no = None
                block_tot_discs = None
                m_disc = re.search(r"\((?:Disc|CD)\s+(\d+)(?:\s+(?:of|/)\s+(\d+))?\)", block, re.IGNORECASE)
                if not m_disc:
                    m_disc = re.search(r"^\s*Disc\s*:\s*(\d+)(?:\s*(?:of|/)\s*(\d+))?", block, re.MULTILINE | re.IGNORECASE)
                if m_disc:
                    block_disc_no = int(m_disc.group(1))
                    block_tot_discs = int(m_disc.group(2)) if m_disc.group(2) else None

                parsed_country = m_c.group(1).strip() if m_c else None
                parsed_cat = m_cat.group(1).strip() if m_cat else None
                parsed_bar = m_bar.group(1).strip() if m_bar else None
                parsed_year = m_y.group(1).strip() if m_y else None
                info = mb_releases_map.get(mbid, {})

                raw_title = info.get("title") or (m_t.group(1).strip() if m_t else "Unknown Album")
                cleaned_title = clean_album_title(raw_title, disambiguation=info.get("disambiguation"))
                parsed_artist = m_a.group(1).strip() if m_a else "Unknown Artist"
                release_artist = info.get("artist") or parsed_artist

                final_disc_no = info.get("disc_number") or block_disc_no
                final_tot_discs = info.get("total_discs") or block_tot_discs

                matching_releases.append(
                    ReleaseOption(
                        mbid=mbid,
                        artist=release_artist,
                        title=cleaned_title,
                        country=info.get("country") or parsed_country,
                        cat_no=info.get("cat_no") or parsed_cat,
                        barcode=info.get("barcode") or parsed_bar,
                        year=info.get("date") or parsed_year,
                        duration=format_duration(m_bdur.group(1).strip()) if m_bdur else duration,
                        has_cover_art=info.get("has_cover_art", False),
                        disc_number=final_disc_no,
                        total_discs=final_tot_discs,
                        disambiguation=info.get("disambiguation"),
                    )
                )

    has_pre_emphasis = False
    pre_emphasis_tracks: List[int] = []
    pre_emphasis_source: Optional[str] = None
    cdrdao_toc: Optional[DiscTOCInfo] = None
    cdrdao_subcode = None
    fallback_scan_done = False
    fallback_toc_recovered = False
    fb_timeout = min(20.0, timeout)

    if timed_out and not matching_releases:
        can_fallback = (
            timeout >= 2.0
            and not (cancel_event and cancel_event.is_set())
            and "no cd detected" not in out.lower()
        )
        if can_fallback:
            logger.warning(
                "[%s] whipper info timed out after %.0fs; attempting secondary TOC fallback scan.",
                device_path,
                timeout,
            )
            try:
                release_drive_locks(device_path)
            except OSError:
                pass
            ioctl_toc = read_toc_via_ioctl(device_path)
            if ioctl_toc is not None:
                logger.info(
                    "[%s] Recovered TOC via kernel ioctl (%d audio track(s)).",
                    device_path,
                    ioctl_toc.last_audio_track - ioctl_toc.first_track + 1,
                )
            pe_res = detect_pre_emphasis(
                device_path,
                timeout=fb_timeout,
                stall_timeout=fb_timeout,
                cancel_event=cancel_event,
                fast_toc=True,
            )
            fallback_scan_done = True
            if pe_res.cancelled or (cancel_event and cancel_event.is_set()):
                return DiscInspectionResult(
                    success=False,
                    raw_output=out,
                    error_message="Disc inspection cancelled.",
                )
            _log_pre_emphasis_result(device_path, pe_res)
            has_pre_emphasis = pe_res.has_pre_emphasis
            pre_emphasis_tracks = list(pe_res.tracks)
            pre_emphasis_source = pe_res.source if pe_res.has_pre_emphasis else None
            cdrdao_toc = merge_toc_info(ioctl_toc, getattr(pe_res, "toc", None))
            cdrdao_subcode = getattr(pe_res, "subcode", None)
            if cdrdao_toc is None and not (cancel_event and cancel_event.is_set()):
                cdrdao_toc = _read_toc_via_cd_discid(
                    device_path,
                    timeout=min(10.0, fb_timeout),
                    cancel_event=cancel_event,
                )
            if cdrdao_toc is not None or (cdrdao_subcode is not None and cdrdao_subcode.has_meaningful_data):
                fallback_toc_recovered = True
                logger.info("[%s] Secondary TOC fallback succeeded after whipper info timeout.", device_path)

        if not fallback_toc_recovered:
            return DiscInspectionResult(
                success=False,
                duration=duration,
                tracks_count=tracks_count,
                mb_lookup_url=mb_lookup_url,
                raw_output=out,
                error_message=f"Timeout ({timeout:.0f}s) while inspecting disc in {device_path}.",
            )

    if "no CD detected" in out.lower():
        return DiscInspectionResult(
            success=False,
            raw_output=out,
            error_message=f"No Audio CD detected in {device_path}.",
        )

    primary_artist = matching_releases[0].artist if matching_releases else "Unknown Artist"
    primary_title = clean_album_title(matching_releases[0].title) if matching_releases else "Unknown Album"
    primary_mbid = matching_releases[0].mbid if matching_releases else None
    primary_url = f"https://musicbrainz.org/release/{primary_mbid}" if primary_mbid else None
    primary_barcode = matching_releases[0].barcode if matching_releases else None
    primary_cat = matching_releases[0].cat_no if matching_releases else None
    primary_tracks: List[TrackInfo] = []
    discogs_url: Optional[str] = None
    disc_no = matching_releases[0].disc_number if matching_releases else None
    tot_discs = matching_releases[0].total_discs if matching_releases else None
    primary_disambiguation = matching_releases[0].disambiguation if matching_releases else None

    if cancel_event and cancel_event.is_set():
        return DiscInspectionResult(
            success=False,
            raw_output=out,
            error_message="Disc inspection cancelled.",
        )

    if primary_mbid:
        from whipit.audio.metadata import fetch_release_details

        details = fetch_release_details(
            primary_mbid,
            barcode=primary_barcode,
            artist=primary_artist,
            title=primary_title,
            expected_tracks=tracks_count,
            disc_number=disc_no,
            disc_id=disc_id,
        )
        primary_tracks = getattr(details, "tracks", [])
        discogs_url = getattr(details, "discogs_url", None)
        if getattr(details, "disc_number", None) is not None:
            disc_no = details.disc_number
        if getattr(details, "total_discs", None) is not None:
            tot_discs = details.total_discs
        if getattr(details, "artist", None):
            primary_artist = details.artist
            if matching_releases:
                matching_releases[0].artist = details.artist
        if getattr(details, "title", None):
            primary_title = clean_album_title(details.title)

        if matching_releases:
            matching_releases[0].disc_number = disc_no
            matching_releases[0].total_discs = tot_discs
            if primary_tracks and not matching_releases[0].tracks:
                matching_releases[0].tracks = list(primary_tracks)

    whipper_mb_error = bool(
        re.search(
            r"MusicBrainzError|ResponseError|NetworkError|HTTP Error 5\d\d|"
            r"502 Bad Gateway|503 Service|504 Gateway|timed out|"
            r"Connection reset by peer|Failed to establish a new connection|"
            r"Temporary failure in name resolution",
            out,
            re.IGNORECASE,
        )
    )

    returncode = proc.returncode if proc and proc.returncode is not None else 0
    success = (returncode == 0) or bool(primary_url or primary_artist != "Unknown Artist")
    err_msg = None
    mb_unavailable = False
    is_not_found = False
    if not success:
        out_lower = out.lower()
        is_not_found = (
            "release not found" in out_lower
            or "not found in musicbrainz" in out_lower
            or "notfoundexception" in out_lower
        )
        if mb_lookup_failed or (whipper_mb_error and not is_not_found):
            mb_unavailable = True
            detail_suffix = f" ({mb_error_detail})" if mb_error_detail else ""
            err_msg = (
                f"MusicBrainz is currently unavailable or timed out{detail_suffix}. "
                "Please try again later, or click Edit Info to enter metadata manually."
            )
        elif is_not_found:
            err_msg = "Disc detected, but no matching metadata was found in checked databases."
        else:
            err_msg = "Failed to inspect disc metadata."

    if (
        not fallback_scan_done
        and not (cancel_event and cancel_event.is_set())
        and not timed_out
        and "no cd detected" not in out.lower()
    ):
        remaining = timeout - (time.time() - start_time)
        if remaining >= 2.0:
            pe_timeout = min(20.0, remaining)
            pe_res = detect_pre_emphasis(
                device_path,
                timeout=pe_timeout,
                stall_timeout=pe_timeout,
                cancel_event=cancel_event,
                fast_toc=True,
            )
            if pe_res.cancelled or (cancel_event and cancel_event.is_set()):
                return DiscInspectionResult(
                    success=False,
                    raw_output=out,
                    error_message="Disc inspection cancelled.",
                )
            _log_pre_emphasis_result(device_path, pe_res)
            has_pre_emphasis = pe_res.has_pre_emphasis
            pre_emphasis_tracks = list(pe_res.tracks)
            pre_emphasis_source = pe_res.source if pe_res.has_pre_emphasis else None
            cdrdao_toc = getattr(pe_res, "toc", None)
            cdrdao_subcode = getattr(pe_res, "subcode", None)

    resolved_toc = merge_toc_info(parse_toc_from_mb_lookup_url(mb_lookup_url), cdrdao_toc)

    if (
        resolved_toc is None
        and not success
        and not matching_releases
        and not mb_lookup_url
        and not disc_id
        and not (cancel_event and cancel_event.is_set())
        and "no cd detected" not in out.lower()
        and (timeout - (time.time() - start_time)) >= 2.0
    ):
        fb_toc = read_toc_via_ioctl(device_path)
        if fb_toc is None:
            fb_toc = _read_toc_via_cd_discid(
                device_path,
                timeout=min(10.0, max(2.0, timeout - (time.time() - start_time))),
                cancel_event=cancel_event,
            )
        if fb_toc is not None:
            resolved_toc = fb_toc
            fallback_toc_recovered = True

    if resolved_toc is not None:
        if not disc_id:
            disc_id = compute_mb_discid(resolved_toc)
        if tracks_count is None:
            tracks_count = resolved_toc.last_audio_track - resolved_toc.first_track + 1
        if duration is None:
            duration = _format_seconds_mm_ss(estimate_toc_duration_seconds(resolved_toc))
        if not mb_lookup_url:
            mb_lookup_url = _build_mb_lookup_url(resolved_toc, disc_id)

    source_provider: Optional[str] = matching_releases[0].source_provider if matching_releases else None
    external_id: Optional[str] = matching_releases[0].external_id if matching_releases else None
    primary_label: Optional[str] = matching_releases[0].label if matching_releases else None
    primary_matrix: Optional[str] = matching_releases[0].matrix_info if matching_releases else None
    discogs_release_id: Optional[str] = None
    track_isrcs: Dict[int, str] = {}
    checked_providers: List[str] = []
    skipped_providers: Dict[str, str] = {}
    failed_providers: Dict[str, str] = {}

    if (
        (not timed_out or fallback_toc_recovered)
        and "no cd detected" not in out.lower()
        and not (cancel_event and cancel_event.is_set())
    ):
        if resolved_toc is not None or (cdrdao_subcode is not None and cdrdao_subcode.has_meaningful_data) or matching_releases:
            from whipit.services.metadata_aggregator_service import MetadataAggregatorService

            mb_already_checked = bool(
                mb_checked_directly
                or is_not_found
                or mb_lookup_failed
                or (whipper_mb_error and not matching_releases)
            )
            agg_timeout = (
                min(10.0, max(2.0, fb_timeout))
                if fallback_toc_recovered
                else min(10.0, max(2.0, timeout - (time.time() - start_time)))
            )
            agg_res = MetadataAggregatorService().resolve_by_toc(
                resolved_toc,
                disc_id=disc_id,
                mb_releases=matching_releases,
                subcode=cdrdao_subcode,
                cancel_event=cancel_event,
                timeout=agg_timeout,
                mb_already_checked=mb_already_checked,
            )
            checked_providers = list(agg_res.checked_providers)
            skipped_providers = dict(agg_res.skipped_providers)
            failed_providers = dict(agg_res.failed_providers)
            if mb_lookup_failed and mb_error_detail:
                failed_providers.setdefault("musicbrainz", mb_error_detail)
            if not matching_releases and agg_res.releases:
                matching_releases = list(agg_res.releases)
                chosen = matching_releases[0]
                source_provider = chosen.source_provider
                external_id = chosen.external_id
                primary_label = chosen.label
                primary_matrix = chosen.matrix_info
                primary_artist = chosen.artist
                primary_title = clean_album_title(chosen.title)
                primary_barcode = chosen.barcode or primary_barcode
                primary_cat = chosen.cat_no or primary_cat
                disc_no = chosen.disc_number if chosen.disc_number is not None else disc_no
                tot_discs = chosen.total_discs if chosen.total_discs is not None else tot_discs
                primary_disambiguation = chosen.disambiguation
                primary_tracks = list(chosen.tracks)
                if chosen.source_provider == "musicbrainz" and chosen.mbid:
                    primary_mbid = chosen.mbid
                    primary_url = f"https://musicbrainz.org/release/{primary_mbid}"
                    if not primary_tracks:
                        from whipit.audio.metadata import fetch_release_details

                        details = fetch_release_details(
                            primary_mbid,
                            barcode=primary_barcode,
                            artist=primary_artist,
                            title=primary_title,
                            expected_tracks=tracks_count,
                            disc_number=disc_no,
                            disc_id=disc_id,
                        )
                        primary_tracks = getattr(details, "tracks", [])
                        discogs_url = getattr(details, "discogs_url", None)
                        primary_label = primary_label or getattr(details, "label", None)
                        discogs_release_id = getattr(details, "discogs_release_id", None)
                        if primary_tracks:
                            chosen.tracks = list(primary_tracks)
                elif chosen.source_provider == "discogs" and chosen.external_id:
                    discogs_release_id = chosen.external_id
                    discogs_url = f"https://www.discogs.com/release/{chosen.external_id}"
                if tracks_count is None and primary_tracks:
                    tracks_count = len(primary_tracks)
                if duration is None and chosen.duration:
                    duration = chosen.duration
                success = True
                err_msg = None
            elif matching_releases:
                matching_releases = list(agg_res.releases)
            else:
                if agg_res.mb_unavailable and not mb_unavailable:
                    mb_unavailable = True
                    mb_detail = failed_providers.get("musicbrainz")
                    detail_suffix = f" ({mb_detail})" if mb_detail else ""
                    err_msg = (
                        f"MusicBrainz is currently unavailable or timed out{detail_suffix}. "
                        "Please try again later, or click Edit Info to enter metadata manually."
                    )
                elif not mb_unavailable and (
                    is_not_found
                    or resolved_toc is not None
                    or tracks_count is not None
                    or checked_providers
                    or skipped_providers
                ):
                    if checked_providers:
                        non_failed = [p for p in checked_providers if p not in failed_providers]
                        failed_items = [(p, failed_providers[p]) for p in checked_providers if p in failed_providers]
                        if non_failed and failed_items:
                            ok_str = _format_provider_names(non_failed)
                            fail_str = "; ".join(
                                f"{_PROVIDER_DISPLAY_NAMES.get(p, p)} ({reason})"
                                for p, reason in failed_items
                            )
                            err_msg = f"Disc detected, but no metadata was found in {ok_str}; failed to reach: {fail_str}."
                        elif failed_items:
                            fail_str = "; ".join(
                                f"{_PROVIDER_DISPLAY_NAMES.get(p, p)} ({reason})"
                                for p, reason in failed_items
                            )
                            err_msg = f"Disc detected, but no metadata was found; provider errors: {fail_str}."
                        else:
                            checked_str = _format_provider_names(non_failed)
                            err_msg = f"Disc detected, but no metadata was found in checked databases ({checked_str})."
                    else:
                        err_msg = "Disc detected, but no active metadata providers were eligible to query."

            if agg_res.subcode_catalog and not primary_barcode:
                primary_barcode = agg_res.subcode_catalog
            track_isrcs.update(agg_res.subcode_isrcs)

    for tr in primary_tracks:
        if getattr(tr, "isrc", None):
            track_isrcs.setdefault(tr.number, tr.isrc)

    if discogs_url and not discogs_release_id:
        m_dg = re.search(r"discogs\.com/(?:[^/]+/)?release/(\d+)", discogs_url, re.IGNORECASE)
        if m_dg:
            discogs_release_id = m_dg.group(1)

    logger.info(
        "[%s] Disc inspection complete: success=%s provider=%s checked=%s skipped=%s failed=%s error=%r",
        device_path,
        success,
        source_provider,
        checked_providers,
        skipped_providers,
        failed_providers,
        err_msg,
    )
    logger.debug(
        "[%s] inspect_disc result: success=%s provider=%s disc_id=%s releases=%d tracks=%s artist=%r title=%r mbid=%s disc=%s/%s pre_emphasis=%s",
        device_path,
        success,
        source_provider,
        disc_id,
        len(matching_releases),
        tracks_count,
        primary_artist,
        primary_title,
        primary_mbid,
        disc_no,
        tot_discs,
        pre_emphasis_tracks,
    )
    return DiscInspectionResult(
        success=success,
        artist=primary_artist,
        title=primary_title,
        duration=duration,
        tracks_count=tracks_count,
        mbid=primary_mbid,
        mb_url=primary_url,
        mb_lookup_url=mb_lookup_url,
        discogs_url=discogs_url,
        barcode=primary_barcode,
        cat_no=primary_cat,
        disc_number=disc_no,
        total_discs=tot_discs,
        disc_id=disc_id,
        disambiguation=primary_disambiguation,
        matching_releases=matching_releases,
        tracks=primary_tracks,
        raw_output=out,
        error_message=err_msg,
        mb_unavailable=mb_unavailable,
        has_pre_emphasis=has_pre_emphasis,
        pre_emphasis_tracks=pre_emphasis_tracks,
        pre_emphasis_source=pre_emphasis_source,
        toc=resolved_toc,
        source_provider=source_provider,
        external_id=external_id,
        label=primary_label,
        matrix_info=primary_matrix,
        discogs_release_id=discogs_release_id,
        track_isrcs=track_isrcs,
        checked_providers=checked_providers,
        skipped_providers=skipped_providers,
        failed_providers=failed_providers,
    )
