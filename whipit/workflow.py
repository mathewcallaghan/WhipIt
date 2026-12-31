"""High-level workflow state machine coordinator and pipeline orchestrator."""

from __future__ import annotations

import errno
import logging
import os
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any, List, Optional, Tuple

from whipit.audio.metadata import find_cover_art
from whipit.config import (
    default_flac_root,
    default_opus_root,
    disable_usb_autosuspend,
    get_cache_dir,
    get_drive_hardware_id,
    get_drive_max_speed,
    get_log_dir,
    get_stored_drive_offset,
    load_preferences,
    release_drive_locks,
)
from whipit.inhibit import unmount_cdda_device
from whipit.models import (
    AlbumMetadata,
    DeviceInfo,
    InvariantViolationError,
    JobManifest,
    PathLayout,
    StateTransitionMode,
    StorageIOError,
    WorkflowCancelledError,
    WorkflowResult,
    WorkflowState,
)
from whipit.notifications import notify_rip_failed, notify_rip_success
from whipit.ripping.engine import RippingEngine
from whipit.services.ctdb_service import CTDBService, CTDBServiceResult
from whipit.services.extraction_service import (
    ExtractionService,
)
from whipit.services.metadata_aggregator_service import MetadataAggregatorService
from whipit.services.publication_service import PublicationService
from whipit.services.recovery_service import RecoveryService
from whipit.services.stage_metadata_service import StageMetadataService
from whipit.services.storage_service import StorageService
from whipit.services.transcode_service import TranscodeService
from whipit.services.validation_service import ValidationService
from whipit.state_store import ManifestStore
from whipit.transaction import (
    validate_commit_preconditions,
    validate_publish_preconditions,
)
from whipit.ui.base import LogLevel, NullInteractionAdapter, UserInteractionPort

from whipit.audio.opus import transcode_flacs_to_opus
from whipit.audio.replaygain import apply_replaygain
from whipit.ripping.reports import (
    find_primary_cue,
    find_whipper_log,
    parse_cue_expected_tracks,
    parse_toc_from_mb_lookup_url,
    parse_whipper_report,
)
from whipit.services.extraction_service import _ascii_int, _cue_escape
from whipit.transaction import ArchiveTransactionManager, TransactionError
from whipit.naming import sanitize_filename
from whipit.validation.flac import (
    flac_audio_sha256,
    format_track_filename,
    get_flac_duration_seconds,
    read_flac_tag,
    remove_flac_tags,
    verify_flac_integrity,
    write_flac_tags,
)
from whipit.validation.integrity import compare_trees, verify_release_candidate
from whipit.validation.tracks import validate_track_sequence
from whipit.config import get_output_root, sanitise_string

logger = logging.getLogger(__name__)


def _wf() -> Any:
    import sys
    return sys.modules.get("whipit.workflow", sys.modules[__name__])


class RipWorkflowCoordinator:
    """Finite state machine coordinating extraction, candidate staging, transcoding, and publication."""

    def __init__(
        self,
        device: str = "/dev/cdrom",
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
        ui: Optional[UserInteractionPort] = None,
        cancel_event: Optional[threading.Event] = None,
        initial_metadata: Optional[AlbumMetadata] = None,
        extraction_service: Optional[ExtractionService] = None,
        transcode_service: Optional[TranscodeService] = None,
        stage_metadata_service: Optional[StageMetadataService] = None,
        publication_service: Optional[PublicationService] = None,
        storage_service: Optional[StorageService] = None,
        recovery_service: Any = None,
        validation_service: Optional[ValidationService] = None,
        ctdb_service: Optional[CTDBService] = None,
        enable_ctdb_repair: Optional[bool] = None,
    ) -> None:
        self.device_path = device
        self.speed = speed
        self.manual_offset = manual_offset
        self.release_id = release_id

        if output_root is not None:
            self.flac_root = (flac_root or output_root).resolve()
            self.opus_root = (opus_root or output_root).resolve() if generate_opus else None
        else:
            self.flac_root = (flac_root or default_flac_root()).resolve()
            self.opus_root = (opus_root or default_opus_root()).resolve() if generate_opus else None
        self.output_root = self.flac_root
        self.generate_opus = generate_opus
        self.opus_bitrate = int(opus_bitrate)
        self.max_retries = int(max_retries)
        self.auto_eject = auto_eject
        self.ui = ui or NullInteractionAdapter()
        self.cancel_event = cancel_event or threading.Event()

        # Domain Services
        self.extraction_service = extraction_service or ExtractionService()
        self.transcode_service = transcode_service or TranscodeService()
        self.stage_metadata_service = stage_metadata_service or StageMetadataService()
        self.publication_service = publication_service or PublicationService()
        self.storage_service = storage_service or StorageService()
        self.recovery_service = recovery_service or RecoveryService
        self.validation_service = validation_service or ValidationService()
        self.ctdb_service = ctdb_service or CTDBService()
        self.enable_ctdb_repair = enable_ctdb_repair

        self.job_id = str(uuid.uuid4())
        self.cache_dir = get_cache_dir()
        self.whipper_stage = self.cache_dir / f"stage_{self.job_id}"
        self.whipper_stage.mkdir(parents=True, exist_ok=True)
        self.candidate_stage = self.flac_root / f".whipit-stage.{self.job_id}"
        self.candidate_stage_opus: Optional[Path] = None
        if self.generate_opus and self.opus_root and self.opus_root != self.flac_root:
            self.candidate_stage_opus = self.opus_root / f".whipit-stage.{self.job_id}"

        self.store = ManifestStore()
        self.job_lock_fd: Optional[int] = self.store.acquire_job_lock(self.job_id)
        if self.job_lock_fd is None:
            shutil.rmtree(self.whipper_stage, ignore_errors=True)
            raise RuntimeError("Could not acquire job lock")
        self.manifest = self._initialize_manifest()
        if initial_metadata:
            self.manifest.metadata = initial_metadata
        self._seed_manifest_toc_and_expected_count()
        self.store.save(self.manifest)

    @property
    def engine(self) -> Optional[RippingEngine]:
        return self.extraction_service.engine

    @engine.setter
    def engine(self, val: Optional[RippingEngine]) -> None:
        self.extraction_service.engine = val

    def __del__(self) -> None:
        if getattr(self, "job_lock_fd", None) is not None:
            self.store.release_job_lock(self.job_id, self.job_lock_fd)
            self.job_lock_fd = None

    def _initialize_manifest(self) -> JobManifest:
        effective_offset = (
            self.manual_offset
            if self.manual_offset is not None
            else get_stored_drive_offset(self.device_path)
        )
        dev_info = DeviceInfo(
            path=self.device_path,
            hardware_id=get_drive_hardware_id(self.device_path),
            read_offset=effective_offset,
            speed=self.speed,
            max_speed=get_drive_max_speed(self.device_path),
        )
        layout = PathLayout(
            output_root=self.output_root,
            flac_root=self.flac_root,
            opus_root=self.opus_root,
            whipper_stage=self.whipper_stage,
            candidate_stage=self.candidate_stage,
            candidate_stage_opus=self.candidate_stage_opus,
            generate_opus=self.generate_opus,
            opus_bitrate=self.opus_bitrate,
        )
        return JobManifest(
            job_id=self.job_id,
            device=dev_info,
            paths=layout,
            full_log=get_log_dir() / f"{self.job_id}_full.log",
            error_log=get_log_dir() / f"{self.job_id}_error.log",
        )

    def _seed_manifest_toc_and_expected_count(self) -> None:
        if self.manifest.tracks.toc is None:
            last_toc = getattr(self.extraction_service, "_last_inspected_toc", None)
            if isinstance(last_toc, tuple) and len(last_toc) == 2 and last_toc[0] == self.device_path:
                self.manifest.tracks.toc = last_toc[1]
            elif self.manifest.metadata.musicbrainz_lookup_url:
                url_toc = parse_toc_from_mb_lookup_url(self.manifest.metadata.musicbrainz_lookup_url)
                if url_toc is not None:
                    self.manifest.tracks.toc = url_toc
        if self.manifest.tracks.expected_count == 0 and self.manifest.tracks.toc is not None:
            self.manifest.tracks.expected_count = (
                self.manifest.tracks.toc.last_audio_track - self.manifest.tracks.toc.first_track + 1
            )

    def _transition(self, new_state: WorkflowState, mode: StateTransitionMode = StateTransitionMode.STRICT) -> None:
        self.manifest.transition_to(new_state, mode=mode)
        self.store.save(self.manifest)
        self.ui.on_state_changed(new_state, self.manifest)

    def _safe_abort_transition(self) -> None:
        if self.manifest.state in (
            WorkflowState.COMMITTED,
            WorkflowState.PUBLISH_FAILED,
            WorkflowState.ROLLBACK_FAILED,
        ):
            return
        try:
            self._transition(WorkflowState.ABORTED)
        except OSError as save_exc:
            logger.warning("Failed persisting ABORTED state for job %s: %s", self.job_id, save_exc)

    def _record_error(self, message: str) -> None:
        self.ui.on_log(LogLevel.ERROR, message)
        if self.manifest.error_log:
            try:
                fd = os.open(self.manifest.error_log, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
                with open(fd, "a", encoding="utf-8") as f:
                    f.write(f"{message}\n")
            except OSError as exc:
                self.ui.on_log(LogLevel.WARN, f"Could not write error log: {exc}")

    def _active_device(self) -> str:
        eng = self.extraction_service.engine
        if eng is not None and getattr(eng, "device_path", None):
            return eng.device_path
        return self.device_path

    def cancel(self) -> None:
        self.cancel_event.set()
        if self.engine:
            self.engine.cancel()
        release_drive_locks(self._active_device())

    def _has_staged_flacs(self) -> bool:
        return self.recovery_service.has_staged_flacs(self.candidate_stage)

    def _has_cached_flacs(self) -> bool:
        return self.recovery_service.has_cached_flacs(self.whipper_stage)

    def cleanup_aborted_session(self) -> None:
        """Preserves candidate stage or extraction cache if extracted FLACs exist; purges only unrecoverable sessions."""
        try:
            self.recovery_service.cleanup_aborted_session(
                manifest=self.manifest,
                store=self.store,
                whipper_stage=self.whipper_stage,
                candidate_stage=self.candidate_stage,
                candidate_stage_opus=self.candidate_stage_opus,
                ui=self.ui,
                job_id=self.job_id,
            )
            if getattr(self, "job_lock_fd", None) is not None:
                self.store.release_job_lock(self.job_id, self.job_lock_fd)
                self.job_lock_fd = None
        except Exception as exc:
            logger.warning("Error during session cleanup for job %s: %s", self.job_id, exc)

    def resolve_paths(self, metadata: AlbumMetadata, partial: bool = False, timestamp_suffix: str = "") -> None:
        self.publication_service.resolve_paths(
            self.manifest,
            metadata,
            self.flac_root,
            self.opus_root,
            self.generate_opus,
            partial=partial,
            timestamp_suffix=timestamp_suffix,
            store=self.store,
        )

    def _normalize_candidate_tracks(self, stage_flac: Path, meta: AlbumMetadata, apply_tags: bool = False) -> None:
        self.stage_metadata_service.normalize_candidate_tracks(stage_flac, meta, apply_tags=apply_tags)

    def _apply_custom_metadata_to_stage(self, stage_flac: Path, meta: AlbumMetadata) -> None:
        self.stage_metadata_service.normalize_candidate_tracks(stage_flac, meta, apply_tags=True)

    def _update_cue_sheet_metadata(
        self,
        stage_flac: Path,
        meta: AlbumMetadata,
        old_to_new_names: dict[str, str],
        tracks: List[Tuple[int, str, Path]],
    ) -> None:
        self.stage_metadata_service.update_cue_sheet_metadata(stage_flac, meta, old_to_new_names, tracks)

    def check_disk_space_preflight(
        self,
        min_cache_bytes: int = 1_000_000_000,
        min_output_bytes: int = 1_500_000_000,
    ) -> Tuple[bool, Optional[str]]:
        return self.storage_service.check_disk_space(
            self.cache_dir,
            self.flac_root,
            self.opus_root,
            self.generate_opus,
            self.ui,
            min_cache_bytes=min_cache_bytes,
            min_output_bytes=min_output_bytes,
        )

    def run_workflow(
        self,
        keep_going: bool = False,
        unknown_disc: bool = False,
        overwrite: bool = False,
        raw_rescue: bool = False,
    ) -> WorkflowResult:
        try:
            return self._run_workflow_impl(
                keep_going=keep_going,
                unknown_disc=unknown_disc,
                overwrite=overwrite,
                raw_rescue=raw_rescue,
            )
        except (KeyboardInterrupt, WorkflowCancelledError):
            self.ui.on_log(LogLevel.WARN, "Workflow cancelled by user.")
            self._safe_abort_transition()
            self.cleanup_aborted_session()
            return WorkflowResult.ABORTED
        except InvariantViolationError as exc:
            msg = f"Invariant violation: {exc}"
            logger.error("Invariant violation for job %s: %s", self.job_id, exc)
            self._record_error(msg)
            self._safe_abort_transition()
            self.cleanup_aborted_session()
            notify_rip_failed(
                artist=self.manifest.metadata.artist,
                album=self.manifest.metadata.album,
                reason=msg,
            )
            return WorkflowResult.ABORTED
        except (StorageIOError, OSError) as exc:
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                msg = f"Disk full (ENOSPC): {exc}"
            else:
                msg = f"Storage I/O failure: {exc}"
            logger.error("Storage I/O failure for job %s: %s", self.job_id, exc)
            self._record_error(msg)
            self._safe_abort_transition()
            self.cleanup_aborted_session()
            notify_rip_failed(
                artist=self.manifest.metadata.artist,
                album=self.manifest.metadata.album,
                reason=msg,
            )
            return WorkflowResult.ABORTED
        except Exception as exc:
            msg = f"Unexpected workflow failure: {exc}"
            logger.exception("Unexpected workflow failure for job %s: %s", self.job_id, exc)
            self._record_error(msg)
            self._safe_abort_transition()
            self.cleanup_aborted_session()
            notify_rip_failed(
                artist=self.manifest.metadata.artist,
                album=self.manifest.metadata.album,
                reason=msg,
            )
            return WorkflowResult.ABORTED
        finally:
            try:
                if getattr(self, "job_lock_fd", None) is not None:
                    try:
                        self.store.release_job_lock(self.job_id, self.job_lock_fd)
                    except Exception as exc:
                        logger.warning("Error releasing job lock for %s: %s", self.job_id, exc)
                    self.job_lock_fd = None
            finally:
                active_dev = self._active_device()
                self.device_path = active_dev
                try:
                    wf = _wf()
                    fn_release = getattr(wf, "release_drive_locks", release_drive_locks)
                    fn_release(active_dev)
                except Exception as exc:
                    logger.warning("Error releasing drive locks for %s: %s", active_dev, exc)

    def _run_workflow_impl(
        self,
        keep_going: bool = False,
        unknown_disc: bool = False,
        overwrite: bool = False,
        raw_rescue: bool = False,
    ) -> WorkflowResult:
        wf = _wf()
        fn_unmount = getattr(wf, "unmount_cdda_device", unmount_cdda_device)
        fn_notify_fail = getattr(wf, "notify_rip_failed", notify_rip_failed)
        fn_notify_ok = getattr(wf, "notify_rip_success", notify_rip_success)

        self.flac_root.mkdir(parents=True, exist_ok=True)
        if self.generate_opus and self.opus_root:
            self.opus_root.mkdir(parents=True, exist_ok=True)
        self.whipper_stage.mkdir(parents=True, exist_ok=True)
        fn_unmount(self.device_path)
        disable_usb_autosuspend(self.device_path)

        space_ok, space_err = self.check_disk_space_preflight()
        if not space_ok:
            msg = space_err or "Insufficient disk space."
            self._record_error(msg)
            self._transition(WorkflowState.ABORTED)
            self.cleanup_aborted_session()
            fn_notify_fail(
                artist=self.manifest.metadata.artist,
                album=self.manifest.metadata.album,
                reason=msg,
            )
            return WorkflowResult.ABORTED

        id_ok, resolved_rid, resolved_meta = self.extraction_service.resolve_release_identification(
            device_path=self.device_path,
            release_id=self.release_id,
            current_metadata=self.manifest.metadata,
            unknown_disc=unknown_disc,
            ui=self.ui,
            cancel_event=self.cancel_event,
        )
        if not id_ok or self.cancel_event.is_set():
            self._transition(WorkflowState.ABORTED)
            self.cleanup_aborted_session()
            return WorkflowResult.ABORTED

        self.release_id = resolved_rid
        self.manifest.metadata = resolved_meta
        self._seed_manifest_toc_and_expected_count()
        self.store.save(self.manifest)

        if self.cancel_event.is_set():
            self._transition(WorkflowState.ABORTED)
            self.cleanup_aborted_session()
            return WorkflowResult.ABORTED

        # 1. Extraction & Track Inspection
        self._transition(WorkflowState.RIPPING)

        rip_res = self.extraction_service.extract_and_validate(
            device_path=self.device_path,
            speed=self.speed,
            effective_offset=self.manifest.device.read_offset,
            release_id=self.release_id,
            whipper_stage=self.whipper_stage,
            cache_dir=self.cache_dir,
            full_log_path=self.manifest.full_log,
            auto_eject=self.auto_eject,
            keep_going=keep_going,
            unknown_disc=unknown_disc,
            raw_rescue=raw_rescue,
            current_metadata=self.manifest.metadata,
            ui=self.ui,
            cancel_event=self.cancel_event,
            max_retries=self.max_retries,
        )

        if not rip_res.success:
            if rip_res.device_path and rip_res.device_path != self.device_path:
                self.device_path = rip_res.device_path
                self.manifest.device.path = rip_res.device_path
                self.manifest.device.hardware_id = get_drive_hardware_id(rip_res.device_path)
                self.manifest.device.max_speed = get_drive_max_speed(rip_res.device_path)
            self._transition(WorkflowState.ABORTED)
            self.cleanup_aborted_session()
            if not rip_res.cancelled and not self.cancel_event.is_set():
                fn_notify_fail(
                    artist=self.manifest.metadata.artist,
                    album=self.manifest.metadata.album,
                    reason=rip_res.error_message or "Extraction halted.",
                )
            return WorkflowResult.ABORTED

        self.device_path = rip_res.device_path
        self.manifest.device.path = rip_res.device_path
        self.manifest.device.hardware_id = get_drive_hardware_id(rip_res.device_path)
        self.manifest.device.read_offset = rip_res.effective_offset
        self.manifest.device.speed = rip_res.speed
        self.manifest.device.max_speed = get_drive_max_speed(rip_res.device_path)
        self.manifest.metadata = rip_res.metadata
        self.manifest.tracks.expected_count = rip_res.expected_tracks
        self.manifest.tracks.extracted_count = len(rip_res.flac_files)
        self.manifest.tracks.sequence_valid = rip_res.sequence_valid
        self.manifest.tracks.total_audio_seconds = rip_res.total_audio_seconds
        self.manifest.tracks.missing_tracks = rip_res.missing_tracks
        self.manifest.tracks.mismatched_tracks = list(rip_res.mismatched_tracks)
        self.manifest.tracks.toc = rip_res.toc
        self.manifest.tracks.rip_elapsed_seconds = rip_res.elapsed_seconds
        self.manifest.tracks.average_speed_x = rip_res.average_speed_x
        self.manifest.verification.health_status = rip_res.health_status
        self.manifest.verification.accuraterip_summary = rip_res.accuraterip_summary
        self.manifest.verification.is_accurate = (rip_res.accuraterip_summary == "All tracks accurately ripped")
        self.manifest.verification.is_unverified = not self.manifest.verification.is_accurate and (rip_res.health_status == "No errors occurred")

        acoustid_meta = MetadataAggregatorService().resolve_post_rip_acoustid(
            rip_res.flac_files,
            self.manifest.metadata,
            cancel_event=self.cancel_event,
        )
        if acoustid_meta is not None:
            self.manifest.metadata = acoustid_meta
            self.ui.on_log(
                LogLevel.INFO,
                f"AcoustID matched audio fingerprint: {acoustid_meta.artist} - {acoustid_meta.album}",
            )

        self.store.save(self.manifest)

        self._transition(WorkflowState.RIP_EXTRACTED)
        self.resolve_paths(self.manifest.metadata, partial=rip_res.partial)

        if not rip_res.partial:
            self._transition(WorkflowState.RIP_VALIDATED)

        # 2. Candidate Staging & Metadata Normalization
        self._transition(WorkflowState.CANDIDATE_STAGED)

        art_mbid = rip_res.art_lookup_mbid or self.release_id
        stage_kwargs: dict[str, Any] = {}
        if art_mbid and not self.manifest.metadata.musicbrainz_id:
            stage_kwargs["art_mbid"] = art_mbid

        effective_ctdb = (
            self.enable_ctdb_repair
            if self.enable_ctdb_repair is not None
            else getattr(load_preferences(), "enable_ctdb_repair", True)
        )
        ctdb_holder: List[CTDBServiceResult] = []

        def _repair_hook(stage_flac_dir: Path) -> None:
            if rip_res.partial or rip_res.content_dir is None:
                return
            drive_off = (
                rip_res.effective_offset
                if rip_res.effective_offset is not None
                else self.manifest.device.read_offset
            )
            is_raw_fb = bool(
                getattr(rip_res, "raw_fallback", False)
                or (getattr(rip_res, "log_path", None) is not None and rip_res.log_path.name == "raw_recovery.log")
                or "raw sector recovery" in (getattr(rip_res, "accuraterip_summary", None) or "").lower()
            )
            if drive_off is not None and drive_off != 0:
                fb_offsets = [0, -drive_off, drive_off] if is_raw_fb else [0, drive_off, -drive_off]
            else:
                fb_offsets = [0]
            res = self.ctdb_service.attempt_repair(
                stage_flac=stage_flac_dir,
                raw_source_dir=rip_res.content_dir,
                toc=rip_res.toc,
                accuraterip_summary=rip_res.accuraterip_summary,
                missing_tracks=rip_res.missing_tracks,
                mismatched_tracks=rip_res.mismatched_tracks,
                enabled=bool(effective_ctdb),
                fallback_offsets=fb_offsets,
                ui=self.ui,
                cancel_event=self.cancel_event,
                is_raw_rescue=is_raw_fb,
            )
            ctdb_holder.append(res)

        staging_res = self.stage_metadata_service.stage_candidate(
            content_dir=rip_res.content_dir,
            candidate_stage=self.candidate_stage,
            candidate_stage_opus=self.candidate_stage_opus,
            generate_opus=self.generate_opus,
            expected_tracks=rip_res.expected_tracks,
            flac_files=rip_res.flac_files,
            is_partial=rip_res.partial,
            metadata=self.manifest.metadata,
            raw_tag_artist=rip_res.raw_tag_artist,
            raw_tag_album=rip_res.raw_tag_album,
            user_art=self.ui.get_cover_art(),
            ui=self.ui,
            repair_callback=_repair_hook,
            **stage_kwargs,
        )

        if self.cancel_event.is_set() or (ctdb_holder and ctdb_holder[0].cancelled):
            self._transition(WorkflowState.ABORTED)
            self.cleanup_aborted_session()
            return WorkflowResult.ABORTED

        if ctdb_holder and ctdb_holder[0].attempted:
            cres = ctdb_holder[0]
            self.manifest.verification.ctdb_checked = True
            self.manifest.verification.ctdb_verified = cres.verified
            self.manifest.verification.ctdb_repaired = cres.repaired
            self.manifest.verification.ctdb_sectors_fixed = cres.sectors_fixed
            self.manifest.verification.ctdb_samples_fixed = cres.samples_fixed
            self.manifest.verification.ctdb_repaired_tracks = list(cres.repaired_tracks)
            self.manifest.verification.ctdb_repaired_positions = list(cres.repaired_positions)
            self.manifest.verification.ctdb_confidence = cres.confidence
            self.manifest.verification.ctdb_error_message = cres.error_message
            if cres.verified:
                self.manifest.verification.is_unverified = False
            self.store.save(self.manifest)
            self.ui.on_state_changed(self.manifest.state, self.manifest)

        if not staging_res.success:
            msg = staging_res.error_message or "Candidate staging verification failed."
            self._record_error(msg)
            for ce in staging_res.verification_errors:
                self._record_error(f"  • {ce}")
            self._transition(WorkflowState.ABORTED)
            self.cleanup_aborted_session()
            fn_notify_fail(
                artist=self.manifest.metadata.artist,
                album=self.manifest.metadata.album,
                reason=msg,
            )
            return WorkflowResult.ABORTED

        stage_flac = staging_res.stage_flac
        stage_opus = staging_res.stage_opus
        c_flacs = staging_res.flac_files
        cover_art = staging_res.cover_art

        if stage_flac is not None and self.stage_metadata_service.align_stage_with_published_siblings(
            stage_flac=stage_flac,
            final_flac_dir=self.manifest.paths.final_flac_dir,
            flac_root=self.flac_root,
            metadata=self.manifest.metadata,
            ui=self.ui,
        ):
            self.store.save(self.manifest)

        # 3. Transcode, ReplayGain & Bitstream Check
        embed_art_temp, embed_art = self.transcode_service.prepare_embed_art(
            stage_flac,
            stage_opus,
            c_flacs,
            cover_art,
            self.cache_dir,
            self.ui,
        )

        try:
            if self.cancel_event.is_set():
                self._transition(WorkflowState.ABORTED)
                self.cleanup_aborted_session()
                return WorkflowResult.ABORTED

            if self.generate_opus and stage_opus:
                enc_ok, enc_err = self.transcode_service.transcode_opus(
                    c_flacs,
                    stage_flac,
                    stage_opus,
                    embed_art or cover_art,
                    self.ui,
                    self.cancel_event,
                    bitrate=self.opus_bitrate,
                )
                if not enc_ok:
                    if self.cancel_event.is_set():
                        self.ui.on_log(LogLevel.WARN, "Opus transcoding cancelled by user.")
                        self._transition(WorkflowState.ABORTED)
                        self.cleanup_aborted_session()
                        return WorkflowResult.ABORTED

                    msg = enc_err or "Opus transcoding failed."
                    self._record_error(msg)
                    self._transition(WorkflowState.ABORTED)
                    self.cleanup_aborted_session()
                    fn_notify_fail(
                        artist=self.manifest.metadata.artist,
                        album=self.manifest.metadata.album,
                        reason=msg,
                        cover_art=cover_art,
                    )
                    return WorkflowResult.ABORTED

            self._transition(WorkflowState.OPUS_ENCODED)
        finally:
            if embed_art_temp and embed_art_temp.exists():
                embed_art_temp.unlink(missing_ok=True)

        if self.cancel_event.is_set():
            self._transition(WorkflowState.ABORTED)
            self.cleanup_aborted_session()
            return WorkflowResult.ABORTED

        rg_ok, rg_err = self.transcode_service.apply_replaygain(
            stage_flac,
            stage_opus,
            self.generate_opus,
            self.ui,
            self.cancel_event,
        )
        if not rg_ok and self.cancel_event.is_set():
            self.ui.on_log(LogLevel.WARN, "ReplayGain cancelled by user.")
            self._transition(WorkflowState.ABORTED)
            self.cleanup_aborted_session()
            return WorkflowResult.ABORTED

        self._transition(WorkflowState.REPLAYGAIN_APPLIED)

        if self.cancel_event.is_set():
            self._transition(WorkflowState.ABORTED)
            self.cleanup_aborted_session()
            return WorkflowResult.ABORTED

        if not self.transcode_service.verify_flac_integrity(c_flacs, self.ui):
            msg = "Post-tagging FLAC stream integrity check (flac -t -s) failed."
            self._record_error(msg)
            self._transition(WorkflowState.ABORTED)
            self.cleanup_aborted_session()
            fn_notify_fail(
                artist=self.manifest.metadata.artist,
                album=self.manifest.metadata.album,
                reason=msg,
                cover_art=cover_art,
            )
            return WorkflowResult.ABORTED

        self.manifest.verification.flac_integrity_passed = True
        self.store.save(self.manifest)
        self._transition(WorkflowState.CANDIDATE_VERIFIED)

        # 4. Conflict Resolution & Atomic Publication
        proceed, eff_overwrite, ts_suffix = self.publication_service.resolve_conflict(
            self.manifest, self.store, overwrite=overwrite, ui=self.ui
        )
        if not proceed or self.cancel_event.is_set():
            self.ui.on_log(LogLevel.WARN, "Publication cancelled.")
            self._transition(WorkflowState.ABORTED)
            self.cleanup_aborted_session()
            return WorkflowResult.ABORTED

        if ts_suffix:
            self.resolve_paths(self.manifest.metadata, partial=rip_res.partial, timestamp_suffix=ts_suffix)

        validate_publish_preconditions(self.manifest)
        self._transition(WorkflowState.PUBLISHING)

        pub_res = self.publication_service.publish(
            self.manifest, self.store, stage_flac, stage_opus, overwrite=eff_overwrite
        )
        if not pub_res.success:
            msg = f"Publication failed: {pub_res.error_message}"
            self._record_error(msg)
            new_state = (
                WorkflowState.PUBLISH_FAILED
                if pub_res.rollback_succeeded
                else WorkflowState.ROLLBACK_FAILED
            )
            self._transition(new_state)
            self.cleanup_aborted_session()
            fn_notify_fail(
                artist=self.manifest.metadata.artist,
                album=self.manifest.metadata.album,
                reason=msg,
                cover_art=cover_art,
            )
            return WorkflowResult.ABORTED

        if self.manifest.transaction.committed:
            validate_commit_preconditions(self.manifest)
        self.stage_metadata_service.reconcile_published_siblings(
            final_flac_dir=self.manifest.paths.final_flac_dir,
            final_opus_dir=self.manifest.paths.final_opus_dir,
            flac_root=self.flac_root,
            opus_root=self.opus_root,
            metadata=self.manifest.metadata,
            ui=self.ui,
        )
        self._transition(WorkflowState.COMMITTED)

        shutil.rmtree(self.whipper_stage, ignore_errors=True)
        shutil.rmtree(self.candidate_stage, ignore_errors=True)
        if self.candidate_stage_opus and self.candidate_stage_opus.exists():
            shutil.rmtree(self.candidate_stage_opus, ignore_errors=True)
        self.store.release_job_lock(self.job_id, self.job_lock_fd)
        self.job_lock_fd = None

        if self.manifest.error_log and self.manifest.error_log.exists() and self.manifest.error_log.stat().st_size == 0:
            self.manifest.error_log.unlink(missing_ok=True)

        self.ui.on_log(LogLevel.HEADER, "════════════════════════════════════════════════════════════")
        dest = self.manifest.paths.final_flac_dir
        is_multi = self.manifest.metadata.disc_number is not None and (
            self.manifest.metadata.disc_number > 1
            or (self.manifest.metadata.total_discs is not None and self.manifest.metadata.total_discs > 1)
        )
        final_dir = (dest.parent if is_multi else dest) if dest else self.output_root
        track_total = len(rip_res.flac_files)

        published_art: Optional[Path] = None
        if dest and dest.exists():
            published_art = find_cover_art(dest)
            if not published_art and is_multi and dest.parent.exists():
                published_art = find_cover_art(dest.parent)
        if not published_art:
            published_art = cover_art

        if is_multi and dest and published_art:
            self.stage_metadata_service.replicate_multidisc_artwork(dest, published_art)

        speed_summary = f" [avg speed {rip_res.average_speed_x:.1f}x]" if rip_res.average_speed_x else ""
        is_verified = bool(self.manifest.verification.is_accurate or self.manifest.verification.ctdb_verified)
        if not rip_res.partial and is_verified:
            if self.manifest.verification.ctdb_repaired:
                self.ui.on_log(
                    LogLevel.OK,
                    f"Complete! CTDB repaired & verified. Saved to: {final_dir}{speed_summary}",
                )
            else:
                self.ui.on_log(LogLevel.OK, f"Complete! Saved to: {final_dir}{speed_summary}")
            fn_notify_ok(
                artist=self.manifest.metadata.artist,
                album=self.manifest.metadata.album,
                output_dir=final_dir,
                track_count=track_total,
                is_accurate=True,
                cover_art=published_art,
                is_partial=False,
                generate_opus=self.generate_opus,
                opus_bitrate=self.opus_bitrate,
                ctdb_repaired=self.manifest.verification.ctdb_repaired,
                ctdb_verified=self.manifest.verification.ctdb_verified,
            )
            res = WorkflowResult.SUCCESS
        elif not rip_res.partial:
            self.ui.on_log(LogLevel.WARN, f"Complete (not AccurateRip verified). Saved to: {final_dir}{speed_summary}")
            fn_notify_ok(
                artist=self.manifest.metadata.artist,
                album=self.manifest.metadata.album,
                output_dir=final_dir,
                track_count=track_total,
                is_accurate=False,
                cover_art=published_art,
                is_partial=False,
                generate_opus=self.generate_opus,
                opus_bitrate=self.opus_bitrate,
            )
            res = WorkflowResult.SUCCESS
        else:
            self.ui.on_log(LogLevel.WARN, f"Partial archive committed. Saved to: {final_dir}{speed_summary}")
            fn_notify_ok(
                artist=self.manifest.metadata.artist,
                album=self.manifest.metadata.album,
                output_dir=final_dir,
                track_count=track_total,
                is_accurate=False,
                cover_art=published_art,
                is_partial=True,
                generate_opus=self.generate_opus,
                opus_bitrate=self.opus_bitrate,
            )
            res = WorkflowResult.COMMITTED_PARTIAL
        self.ui.on_log(LogLevel.HEADER, "════════════════════════════════════════════════════════════")
        return res
