"""High-level CTDB automatic sector repair orchestrator and rollback manager."""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from whipit.models import DiscTOCInfo, NetworkTransientError
from whipit.net.ctdb import (
    CTDBEntry,
    compute_ctdb_tocid,
    download_parity_payload,
    query_ctdb_metadata,
)
from whipit.repair.ctdb import CTDBRepairOutcome, repair_staged_flacs
from whipit.ripping.raw import RAW_WARNING_TAG
from whipit.ripping.whipper import CTDBRepairEvent
from whipit.ui.base import LogLevel, UserInteractionPort
from whipit.validation.flac import read_flac_tag, remove_flac_tags, verify_flac_integrity, write_flac_tags

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CTDBServiceResult:
    attempted: bool = False
    verified: bool = False
    repaired: bool = False
    cancelled: bool = False
    sectors_fixed: int = 0
    samples_fixed: int = 0
    repaired_tracks: List[int] = field(default_factory=list)
    repaired_positions: List[Tuple[int, float]] = field(default_factory=list)
    confidence: Optional[int] = None
    error_message: Optional[str] = None


def _export_vorbis_tags(flac_path: Path) -> Optional[str]:
    if not shutil.which("metaflac"):
        return None
    try:
        res = subprocess.run(
            ["metaflac", "--no-utf8-convert", "--export-tags-to=-", str(flac_path)],
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        if res.returncode == 0:
            return res.stdout
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Could not export Vorbis tags from %s: %s", flac_path.name, exc)
    return None


def _import_vorbis_tags(flac_path: Path, raw_tags: str) -> bool:
    if not raw_tags or not shutil.which("metaflac"):
        return False
    try:
        res = subprocess.run(
            ["metaflac", "--no-utf8-convert", "--remove-all-tags", "--import-tags-from=-", str(flac_path)],
            input=raw_tags,
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Could not restore Vorbis tags to %s: %s", flac_path.name, exc)
        return False


def _restore_from_raw(raw_map: Dict[str, Path], stage_flac: Path, targets: Optional[Sequence[Path]] = None) -> None:
    files = list(targets) if targets is not None else [stage_flac / name for name in raw_map]
    for dst in files:
        src = raw_map.get(dst.name)
        if src and src.exists():
            try:
                shutil.copy2(src, dst)
            except OSError as exc:
                logger.warning("Failed restoring raw backup %s -> %s: %s", src, dst, exc)


class CTDBService:
    """Coordinates CTDB metadata lookup, parity download, sector repair, and raw rollback."""

    def attempt_repair(
        self,
        stage_flac: Path,
        raw_source_dir: Path,
        toc: Optional[DiscTOCInfo],
        accuraterip_summary: str,
        missing_tracks: Sequence[int] = (),
        mismatched_tracks: Sequence[int] = (),
        enabled: bool = True,
        fallback_offsets: Sequence[int] = (),
        ui: Optional[UserInteractionPort] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> CTDBServiceResult:
        if not enabled:
            return CTDBServiceResult(attempted=False)
        if cancel_event and cancel_event.is_set():
            return CTDBServiceResult(attempted=False, cancelled=True)
        if accuraterip_summary == "All tracks accurately ripped":
            return CTDBServiceResult(attempted=False)
        if missing_tracks:
            if ui:
                ui.on_log(LogLevel.INFO, "[CTDB] Skipping sector repair: partial rip has missing tracks.")
            return CTDBServiceResult(attempted=False)
        if toc is None:
            if ui:
                ui.on_log(LogLevel.INFO, "[CTDB] Skipping sector repair: CD TOC offsets unavailable.")
            return CTDBServiceResult(attempted=False)

        staged_flacs = sorted(stage_flac.glob("*.flac"))
        expected_tracks = toc.last_audio_track - toc.first_track + 1
        if len(staged_flacs) == expected_tracks + 1 and staged_flacs[0].name.startswith("00"):
            staged_flacs = staged_flacs[1:]
        if len(staged_flacs) != expected_tracks:
            return CTDBServiceResult(
                attempted=False,
                error_message=f"Expected {expected_tracks} audio FLACs, found {len(staged_flacs)}",
            )

        if ui:
            mismatch_note = f" (mismatched tracks: {list(mismatched_tracks)})" if mismatched_tracks else ""
            ui.on_log(LogLevel.INFO, f"[CTDB] Querying CUETools Database for sector parity{mismatch_note}...")

        try:
            entries = query_ctdb_metadata(toc, timeout=10.0, cancel_event=cancel_event)
            logger.debug(
                "[CTDB] Lookup returned %d entry/entries (high_confidence=%d)",
                len(entries),
                sum(1 for e in entries if e.confidence >= 2),
            )
        except NetworkTransientError as exc:
            msg = f"[CTDB] Network query timed out or failed: {exc}"
            if ui:
                ui.on_log(LogLevel.WARN, msg)
            return CTDBServiceResult(attempted=True, error_message=str(exc))
        except Exception as exc:
            logger.debug("[CTDB] Unexpected lookup failure: %s", exc)
            if ui:
                ui.on_log(LogLevel.WARN, f"[CTDB] Lookup skipped due to error: {exc}")
            return CTDBServiceResult(attempted=True, error_message=str(exc))

        if cancel_event and cancel_event.is_set():
            return CTDBServiceResult(attempted=True, cancelled=True)

        if not entries:
            if ui:
                ui.on_log(LogLevel.INFO, "[CTDB] Disc not found in CUETools Database.")
            return CTDBServiceResult(attempted=True, error_message="Disc not found in CTDB.")

        high_conf_entries = [e for e in entries if e.confidence >= 2]
        if not high_conf_entries:
            if ui:
                ui.on_log(LogLevel.INFO, "[CTDB] No multi-submission CTDB parity record (confidence >= 2) available.")
            return CTDBServiceResult(attempted=True, error_message="No CTDB entry with confidence >= 2.")

        tocid = compute_ctdb_tocid(toc)
        entries_with_parity: List[Tuple[CTDBEntry, Optional[Path]]] = []
        for entry in high_conf_entries:
            if cancel_event and cancel_event.is_set():
                return CTDBServiceResult(attempted=True, cancelled=True)
            parity_path: Optional[Path] = None
            if entry.can_repair and entry.hasparity:
                try:
                    parity_path = download_parity_payload(
                        url=entry.hasparity,
                        tocid=tocid,
                        entry_crc32=entry.crc32,
                        expected_npar=entry.npar,
                        expected_syndrome=entry.syndrome,
                        expected_stride=entry.stride,
                        cancel_event=cancel_event,
                    )
                    logger.debug(
                        "[CTDB] Entry %s: parity_cached=%s npar=%d conf=%d",
                        entry.entry_id,
                        bool(parity_path and parity_path.exists()),
                        entry.npar,
                        entry.confidence,
                    )
                except NetworkTransientError as exc:
                    if ui:
                        ui.on_log(LogLevel.WARN, f"[CTDB] Parity download failed for entry {entry.entry_id}: {exc}")
                except Exception as exc:
                    logger.debug("[CTDB] Parity fetch error for entry %s: %s", entry.entry_id, exc)
            entries_with_parity.append((entry, parity_path))

        if cancel_event and cancel_event.is_set():
            return CTDBServiceResult(attempted=True, cancelled=True)

        raw_map: Dict[str, Path] = {p.name: p for p in raw_source_dir.glob("*.flac") if p.is_file()}
        saved_tags: Dict[Path, str] = {}
        for f in staged_flacs:
            exported = _export_vorbis_tags(f)
            if exported:
                saved_tags[f] = exported

        outcome: CTDBRepairOutcome = repair_staged_flacs(
            staged_flacs,
            toc,
            entries_with_parity,
            cancel_event=cancel_event,
            fallback_offsets=fallback_offsets,
        )

        if cancel_event and cancel_event.is_set():
            _restore_from_raw(raw_map, stage_flac)
            return CTDBServiceResult(attempted=True, cancelled=True, error_message="Repair cancelled.")

        if not outcome.success:
            _restore_from_raw(raw_map, stage_flac)
            reason = outcome.error_message or "Unable to verify or repair disc."
            if ui:
                ui.on_log(LogLevel.WARN, f"[CTDB] Repair failed: {reason}")
                ui.on_whipper_event(
                    CTDBRepairEvent(
                        checked=True,
                        verified=False,
                        repaired=False,
                        message=reason,
                    )
                )
            return CTDBServiceResult(attempted=True, error_message=outcome.error_message)

        if outcome.repaired and outcome.modified_files:
            for mod_path in outcome.modified_files:
                raw_tags = saved_tags.get(mod_path)
                if raw_tags:
                    _import_vorbis_tags(mod_path, raw_tags)
                write_flac_tags(
                    mod_path,
                    {
                        "CTDB_REPAIRED": "1",
                        "CTDB_REPAIRED_SECTORS": str(outcome.sectors_fixed),
                    },
                )
            for staged_path in staged_flacs:
                if read_flac_tag(staged_path, "WARNING") == RAW_WARNING_TAG:
                    remove_flac_tags(staged_path, ["WARNING"])

            if not verify_flac_integrity(outcome.modified_files):
                _restore_from_raw(raw_map, stage_flac, targets=outcome.modified_files)
                err_msg = "Post-repair FLAC integrity check failed; restored original extraction."
                if ui:
                    ui.on_log(LogLevel.WARN, f"[CTDB] Repair failed: {err_msg}")
                    ui.on_whipper_event(
                        CTDBRepairEvent(
                            checked=True,
                            verified=False,
                            repaired=False,
                            message=err_msg,
                        )
                    )
                return CTDBServiceResult(attempted=True, error_message=err_msg)

            msg = (
                f"[CTDB] Repaired {outcome.sectors_fixed} sector(s) ({outcome.samples_fixed} samples) "
                f"across track(s) {outcome.repaired_tracks} (Bit-Perfect, confidence={outcome.confidence})."
            )
            if ui:
                ui.on_log(LogLevel.OK, msg)
                ui.on_whipper_event(
                    CTDBRepairEvent(
                        checked=True,
                        verified=True,
                        repaired=True,
                        sectors_fixed=outcome.sectors_fixed,
                        samples_fixed=outcome.samples_fixed,
                        repaired_tracks=tuple(outcome.repaired_tracks),
                        repaired_positions=tuple(outcome.repaired_positions),
                        confidence=outcome.confidence,
                        message=msg,
                    )
                )
            return CTDBServiceResult(
                attempted=True,
                verified=True,
                repaired=True,
                sectors_fixed=outcome.sectors_fixed,
                samples_fixed=outcome.samples_fixed,
                repaired_tracks=list(outcome.repaired_tracks),
                repaired_positions=list(outcome.repaired_positions),
                confidence=outcome.confidence,
            )

        for staged_path in staged_flacs:
            if read_flac_tag(staged_path, "WARNING") == RAW_WARNING_TAG:
                remove_flac_tags(staged_path, ["WARNING"])
        msg = f"[CTDB] Audio verified bit-perfect against CTDB (confidence={outcome.confidence})."
        if ui:
            ui.on_log(LogLevel.OK, msg)
            ui.on_whipper_event(
                CTDBRepairEvent(
                    checked=True,
                    verified=True,
                    repaired=False,
                    confidence=outcome.confidence,
                    message=msg,
                )
            )
        return CTDBServiceResult(
            attempted=True,
            verified=True,
            repaired=False,
            confidence=outcome.confidence,
            error_message=outcome.error_message,
        )
