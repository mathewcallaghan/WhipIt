"""Background QThread workers for the WhipIt desktop GUI."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Collection, List, Optional

from PyQt6.QtCore import QObject, QThread, pyqtSignal
from PyQt6.QtWidgets import QWidget

from whipit.audio.metadata import fetch_cover_art_from_caa, fetch_release_details
from whipit.bootstrap import (
    check_or_install_dependencies,
    ensure_first_run_initialized,
    get_missing_dependencies,
)
from whipit.config import (
    close_drive,
    close_tray,
    eject_drive,
    get_disc_status,
    release_drive_locks,
    resolve_optical_drive,
)
from whipit.inhibit import MediaDialogInhibitor, suppress_media_dialogs
from whipit.models import AlbumMetadata, WorkflowResult
from whipit.net.ctdb import prune_ctdb_cache
from whipit.recovery import RecoveryCoordinator
from whipit.ripping.identify import DiscInspectionResult, inspect_disc
from whipit.services.metadata_aggregator_service import MetadataAggregatorService
from whipit.state_store import ManifestStore
from whipit.ui.base import LogLevel
from whipit.ui.gui.adapter import GuiInteractionAdapter
from whipit.workflow import RipWorkflowCoordinator

logger = logging.getLogger(__name__)


class StartupCheckWorker(QThread):
    checks_completed = pyqtSignal(bool, list, list, list)

    def __init__(
        self,
        ui_adapter: GuiInteractionAdapter,
        output_root: Path,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.ui = ui_adapter
        self.output_root = output_root

    def run(self) -> None:
        logger.debug("StartupCheckWorker starting (output_root=%s)", self.output_root)
        try:
            MediaDialogInhibitor.restore_persisted_state()
            check_or_install_dependencies(interactive=True, ui=self.ui)
            missing = get_missing_dependencies()

            store = ManifestStore()
            store.prune_committed_jobs(max_keep=10, max_age_days=7)
            prune_ctdb_cache(max_age_days=30)

            coordinator = RecoveryCoordinator(store, ui=self.ui)
            cleanup_actions = coordinator.cleanup_orphaned_stages(output_root=self.output_root)

            if MediaDialogInhibitor.has_pending_state():
                cleanup_actions.append(
                    "Warning: Desktop media automount settings could not be fully restored from a previous run. "
                    "Original values remain preserved in recovery storage and will be retried on next shutdown."
                )

            uncommitted_reports = coordinator.inspect_uncommitted_jobs()
            preserved_jobs = []

            for manifest, status in uncommitted_reports:
                stage_flac = manifest.paths.candidate_stage / "flac"
                has_flacs = stage_flac.exists() and any(stage_flac.glob("*.flac"))
                has_cache_flacs = manifest.paths.whipper_stage.exists() and any(manifest.paths.whipper_stage.rglob("*.flac"))
                tx = manifest.transaction
                has_populated_journal = bool(
                    tx.flac_backed_up
                    or tx.opus_backed_up
                    or tx.flac_published
                    or tx.opus_published
                    or tx.flac_backup_path
                    or tx.opus_backup_path
                )
                if not (has_flacs or has_cache_flacs or has_populated_journal):
                    _, acts = coordinator.recover_job(manifest.job_id, discard_candidate=True)
                    cleanup_actions.extend(acts)
                else:
                    preserved_jobs.append((manifest, status))

            logger.debug(
                "StartupCheckWorker completed (all_ok=%s missing=%s preserved=%d cleanup=%d)",
                len(missing) == 0,
                missing,
                len(preserved_jobs),
                len(cleanup_actions),
            )
            self.checks_completed.emit(
                len(missing) == 0,
                missing,
                preserved_jobs,
                cleanup_actions,
            )
        except Exception as exc:
            logger.exception("StartupCheckWorker failed")
            self.checks_completed.emit(
                False,
                [],
                [],
                [f"Startup checks failed: {exc}"],
            )


class DrivePollWorker(QThread):
    status_polled = pyqtSignal(str, int, int)

    def __init__(self, device: str | List[str], parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.devices = [device] if isinstance(device, str) else list(device)

    def run(self) -> None:
        for dev in self.devices:
            try:
                drive_st, disc_st = get_disc_status(dev)
            except Exception:
                drive_st, disc_st = 0, 0
            self.status_polled.emit(dev, drive_st, disc_st)


class ResumeWorker(QThread):
    resume_finished = pyqtSignal(bool, list)

    def __init__(
        self,
        coordinator: RecoveryCoordinator,
        job_id: str,
        ui_adapter: GuiInteractionAdapter,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.coordinator = coordinator
        self.job_id = job_id
        self.ui = ui_adapter

    def run(self) -> None:
        logger.debug("ResumeWorker starting (job_id=%s)", self.job_id)
        try:
            ok, actions = self.coordinator.resume_publication(self.job_id, ui=self.ui)
        except Exception as exc:
            logger.exception("ResumeWorker failed for job %s", self.job_id)
            ok, actions = False, [f"Resume publication failed: {exc}"]
        logger.debug("ResumeWorker finished (job_id=%s ok=%s)", self.job_id, ok)
        self.resume_finished.emit(ok, actions)


class DiscardWorker(QThread):
    discard_finished = pyqtSignal(bool, list, str)

    def __init__(
        self,
        coordinator: RecoveryCoordinator,
        job_id: str,
        album_stem: str,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.coordinator = coordinator
        self.job_id = job_id
        self.album_stem = album_stem

    def run(self) -> None:
        logger.debug("DiscardWorker starting (job_id=%s)", self.job_id)
        try:
            ok, actions = self.coordinator.recover_job(self.job_id, discard_candidate=True)
        except Exception as exc:
            logger.exception("DiscardWorker failed for job %s", self.job_id)
            ok, actions = False, [f"Discard error: {exc}"]
        logger.debug("DiscardWorker finished (job_id=%s ok=%s)", self.job_id, ok)
        self.discard_finished.emit(ok, actions, self.album_stem)


class EjectWorker(QThread):
    eject_finished = pyqtSignal(str)

    def __init__(self, device: str, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.device = device

    def run(self) -> None:
        logger.debug("EjectWorker starting (device=%s)", self.device)
        try:
            import whipit.ui.gui.main_window as _mw
            eject_fn = getattr(_mw, "eject_drive", None) or eject_drive
            eject_fn(self.device)
        except Exception as exc:
            logger.debug("EjectWorker error on %s: %s", self.device, exc)
        self.eject_finished.emit(self.device)


class CloseWorker(QThread):
    close_finished = pyqtSignal(str)

    def __init__(self, device: str, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.device = device

    def run(self) -> None:
        logger.debug("CloseWorker starting (device=%s)", self.device)
        try:
            import whipit.ui.gui.main_window as _mw
            close_fn = (
                getattr(_mw, "close_tray", None)
                or getattr(_mw, "close_drive", None)
                or close_tray
                or close_drive
            )
            close_fn(self.device)
        except Exception as exc:
            logger.debug("CloseWorker error on %s: %s", self.device, exc)
        self.close_finished.emit(self.device)


class CalibrationWorker(QThread):
    calibration_finished = pyqtSignal(bool, object, str)

    def __init__(
        self,
        device: str,
        ui_adapter: GuiInteractionAdapter,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.device = device
        self.ui = ui_adapter
        self.cancel_event = threading.Event()

    def cancel(self) -> None:
        logger.debug("CalibrationWorker cancel requested (device=%s)", self.device)
        self.cancel_event.set()
        release_drive_locks(self.device)

    def run(self) -> None:
        logger.debug("CalibrationWorker starting (device=%s)", self.device)
        try:
            from whipit.ripping.calibration import calibrate_drive
            res = calibrate_drive(self.device, ui=self.ui, cancel_event=self.cancel_event)
            logger.debug(
                "CalibrationWorker finished (device=%s status=%s offset=%s)",
                self.device,
                res.status.value,
                res.offset,
            )
            msg = f"Offset {res.offset:+d} stored" if res.success and res.offset is not None else "Calibration completed"
            self.calibration_finished.emit(res.success, res.offset, msg)
        except Exception as exc:
            logger.exception("CalibrationWorker failed on %s", self.device)
            self.calibration_finished.emit(False, None, f"Calibration failed: {exc}")


class ReleaseDetailsWorker(QThread):
    details_found = pyqtSignal(str, str, list, object, object)
    enriched_details = pyqtSignal(str, object)

    def __init__(
        self,
        mbid: str,
        barcode: Optional[str] = None,
        artist: Optional[str] = None,
        title: Optional[str] = None,
        expected_tracks: Optional[int] = None,
        disc_number: Optional[int] = None,
        disc_id: Optional[str] = None,
        source_provider: str = "musicbrainz",
        external_id: Optional[str] = None,
        cat_no: Optional[str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.mbid = mbid
        self.barcode = barcode
        self.artist = artist
        self.title = title
        self.expected_tracks = expected_tracks
        self.disc_number = disc_number
        self.disc_id = disc_id
        self.source_provider = source_provider
        self.external_id = external_id
        self.cat_no = cat_no
        self._cancelled = False

    def cancel(self) -> None:
        logger.debug("ReleaseDetailsWorker cancel requested (mbid=%s)", self.mbid)
        self._cancelled = True

    def run(self) -> None:
        logger.debug(
            "ReleaseDetailsWorker starting (mbid=%s expected_tracks=%s disc_number=%s disc_id=%s)",
            self.mbid,
            self.expected_tracks,
            self.disc_number,
            self.disc_id,
        )
        try:
            details = MetadataAggregatorService().enrich_release_details(
                self.mbid,
                source_provider=self.source_provider,
                external_id=self.external_id,
                barcode=self.barcode,
                cat_no=self.cat_no,
                artist=self.artist,
                title=self.title,
                expected_tracks=self.expected_tracks,
                disc_number=self.disc_number,
                disc_id=self.disc_id,
                mb_details_fn=fetch_release_details,
            )
            logger.debug(
                "ReleaseDetailsWorker resolved (mbid=%s provider=%s tracks=%d disc=%s/%s cancelled=%s)",
                self.mbid,
                details.source_provider or self.source_provider,
                len(details.tracks),
                details.disc_number,
                details.total_discs,
                self._cancelled,
            )
            if not self._cancelled:
                self.details_found.emit(
                    self.mbid,
                    details.discogs_url or "",
                    details.tracks,
                    details.disc_number,
                    details.total_discs,
                )
                self.enriched_details.emit(self.mbid, details)
        except Exception as exc:
            logger.debug("ReleaseDetailsWorker failed for %s: %s", self.mbid, exc)


class BarcodeLookupWorker(QThread):
    lookup_completed = pyqtSignal(str, object)

    def __init__(
        self,
        query: str,
        expected_tracks: Optional[int] = None,
        occupied_disc_numbers: Optional[Collection[int]] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.query = query.strip()
        self.expected_tracks = expected_tracks
        self.occupied_disc_numbers = set(occupied_disc_numbers) if occupied_disc_numbers else None
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        logger.debug("BarcodeLookupWorker cancel requested (query=%r)", self.query)
        self._cancel_event.set()

    def run(self) -> None:
        logger.debug(
            "BarcodeLookupWorker starting (query=%r expected_tracks=%s)",
            self.query,
            self.expected_tracks,
        )
        try:
            res = MetadataAggregatorService().resolve_by_barcode(
                self.query,
                expected_tracks=self.expected_tracks,
                occupied_disc_numbers=self.occupied_disc_numbers,
                cancel_event=self._cancel_event,
                timeout=12.0,
            )
        except Exception as exc:
            logger.exception("BarcodeLookupWorker failed for query=%r", self.query)
            from whipit.services.metadata_aggregator_service import AggregatedMetadataResult

            res = AggregatedMetadataResult(
                failed_providers={"lookup": str(exc)},
                warnings=[f"Barcode lookup failed: {exc}"],
            )
        logger.debug(
            "BarcodeLookupWorker finished (query=%r provider=%s releases=%d cancelled=%s)",
            self.query,
            res.source_provider,
            len(res.releases),
            self._cancel_event.is_set(),
        )
        if not self._cancel_event.is_set():
            self.lookup_completed.emit(self.query, res)


class IdentifyWorker(QThread):
    inspection_completed = pyqtSignal(object)
    line_received = pyqtSignal(str)

    def __init__(self, device: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.device = device
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        logger.debug("IdentifyWorker cancel requested (device=%s)", self.device)
        self._cancel_event.set()
        release_drive_locks(self.device)

    def run(self) -> None:
        logger.debug("IdentifyWorker starting (device=%s)", self.device)
        try:
            release_drive_locks(self.device)
            result = inspect_disc(
                self.device,
                timeout=120.0,
                output_callback=self.line_received.emit,
                cancel_event=self._cancel_event,
            )
        except Exception as exc:
            logger.exception("IdentifyWorker failed on %s", self.device)
            result = DiscInspectionResult(success=False, error_message=f"Inspection failed: {exc}")
        logger.debug(
            "IdentifyWorker finished (device=%s success=%s cancelled=%s mbid=%s)",
            self.device,
            result.success,
            self._cancel_event.is_set(),
            result.mbid,
        )
        if not self._cancel_event.is_set():
            self.inspection_completed.emit(result)

class CoverArtWorker(QThread):
    cover_found = pyqtSignal(str, str)
    cover_failed = pyqtSignal(str)

    def __init__(self, mbid: str, alternate_mbids: Optional[List[str]] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.mbid = mbid
        self.alternate_mbids = list(alternate_mbids or [])
        self._cancelled = False

    def cancel(self) -> None:
        logger.debug("CoverArtWorker cancel requested (mbid=%s)", self.mbid)
        self._cancelled = True

    def run(self) -> None:
        logger.debug("CoverArtWorker starting (mbid=%s alternates=%d)", self.mbid, len(self.alternate_mbids))
        try:
            art_path = fetch_cover_art_from_caa(self.mbid, alternate_mbids=self.alternate_mbids)
            logger.debug("CoverArtWorker finished (mbid=%s found=%s cancelled=%s)", self.mbid, bool(art_path), self._cancelled)
            if not self._cancelled:
                if art_path and art_path.exists():
                    self.cover_found.emit(self.mbid, str(art_path))
                else:
                    self.cover_failed.emit(self.mbid)
        except Exception as exc:
            logger.debug("CoverArtWorker failed for %s: %s", self.mbid, exc)
            if not self._cancelled:
                self.cover_failed.emit(self.mbid)


class RipWorker(QThread):
    workflow_finished = pyqtSignal(bool, str)

    def __init__(
        self,
        ui_adapter: GuiInteractionAdapter,
        device: Optional[str] = None,
        speed: Optional[int] = None,
        manual_offset: Optional[int] = None,
        release_id: Optional[str] = None,
        output_root: Optional[Path] = None,
        flac_root: Optional[Path] = None,
        opus_root: Optional[Path] = None,
        generate_opus: bool = True,
        opus_bitrate: int = 192,
        max_retries: int = 10,
        auto_eject: bool = True,
        keep_going: bool = False,
        unknown_disc: bool = False,
        overwrite: bool = False,
        raw_rescue: bool = False,
        initial_metadata: Optional[AlbumMetadata] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.ui = ui_adapter
        self.requested_device = device
        self.speed = speed
        self.manual_offset = manual_offset
        self.release_id = release_id
        self.output_root = output_root
        self.flac_root = flac_root
        self.opus_root = opus_root
        self.generate_opus = generate_opus
        self.opus_bitrate = int(opus_bitrate)
        self.max_retries = int(max_retries)
        self.auto_eject = auto_eject
        self.keep_going = keep_going
        self.unknown_disc = unknown_disc
        self.overwrite = overwrite
        self.raw_rescue = raw_rescue
        self.initial_metadata = initial_metadata

        self.cancel_event = threading.Event()
        self.coordinator: Optional[RipWorkflowCoordinator] = None

    def cancel(self) -> None:
        self.cancel_event.set()
        active_dev = self.requested_device
        if self.coordinator:
            active_dev = self.coordinator._active_device()
            self.coordinator.cancel()
        logger.debug("RipWorker cancel requested (requested=%s active=%s)", self.requested_device, active_dev)
        if active_dev:
            release_drive_locks(active_dev)

    def run(self) -> None:
        logger.debug(
            "RipWorker starting (device=%s speed=%s offset=%s release_id=%s generate_opus=%s bitrate=%s max_retries=%s)",
            self.requested_device,
            self.speed,
            self.manual_offset,
            self.release_id,
            self.generate_opus,
            self.opus_bitrate,
            self.max_retries,
        )
        try:
            with suppress_media_dialogs(self.requested_device, ui=self.ui):
                selected_device = resolve_optical_drive(self.requested_device, ui=self.ui)
                if not selected_device or self.cancel_event.is_set():
                    self.workflow_finished.emit(False, "Drive selection or disc readiness cancelled.")
                    return

                ensure_first_run_initialized(selected_device, ui=self.ui)

                self.coordinator = RipWorkflowCoordinator(
                    device=selected_device,
                    speed=self.speed,
                    manual_offset=self.manual_offset,
                    release_id=self.release_id,
                    output_root=self.output_root,
                    flac_root=self.flac_root,
                    opus_root=self.opus_root,
                    generate_opus=self.generate_opus,
                    opus_bitrate=self.opus_bitrate,
                    max_retries=self.max_retries,
                    auto_eject=self.auto_eject,
                    ui=self.ui,
                    cancel_event=self.cancel_event,
                    initial_metadata=self.initial_metadata,
                )

                result = self.coordinator.run_workflow(
                    keep_going=self.keep_going,
                    unknown_disc=self.unknown_disc,
                    overwrite=self.overwrite,
                    raw_rescue=self.raw_rescue,
                )
                logger.debug(
                    "RipWorker workflow completed (device=%s job=%s result=%s cancelled=%s)",
                    selected_device,
                    self.coordinator.job_id,
                    result.value,
                    self.cancel_event.is_set(),
                )

                if self.cancel_event.is_set() or result == WorkflowResult.ABORTED:
                    msg = "Rip cancelled by user." if self.cancel_event.is_set() else "Workflow completed with errors or was aborted."
                    self.workflow_finished.emit(False, msg)
                else:
                    is_multi = bool(
                        self.coordinator.manifest.metadata.disc_number is not None
                        and (
                            self.coordinator.manifest.metadata.disc_number > 1
                            or (
                                self.coordinator.manifest.metadata.total_discs is not None
                                and self.coordinator.manifest.metadata.total_discs > 1
                            )
                        )
                    )
                    dest = self.coordinator.manifest.paths.final_flac_dir
                    final_dir = (dest.parent if is_multi else dest) if dest else self.coordinator.output_root
                    parent_dir = str(final_dir)
                    avg_spd = getattr(self.coordinator.manifest.tracks, "average_speed_x", None)
                    spd_txt = f" (Average speed: {avg_spd:.1f}x)" if avg_spd else ""
                    if result == WorkflowResult.COMMITTED_PARTIAL:
                        self.workflow_finished.emit(True, f"Partial archive rescued and committed to {parent_dir}{spd_txt}")
                    else:
                        self.workflow_finished.emit(True, f"Archive committed to {parent_dir}{spd_txt}")
        except Exception as exc:
            logger.exception("Unhandled RipWorker error on %s", self.requested_device)
            self.ui.on_log(LogLevel.ERROR, f"Unhandled worker error: {exc}")
            self.workflow_finished.emit(False, f"Error: {exc}")


__all__ = [
    "BarcodeLookupWorker",
    "CalibrationWorker",
    "CloseWorker",
    "CoverArtWorker",
    "DiscardWorker",
    "DrivePollWorker",
    "EjectWorker",
    "IdentifyWorker",
    "ReleaseDetailsWorker",
    "ResumeWorker",
    "RipWorker",
    "StartupCheckWorker",
]
