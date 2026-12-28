"""Manifest reconciliation, post-crash state inspection, orphaned stage cleanup, and publication resumption."""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import uuid
from pathlib import Path
from typing import List, Optional, Set, Tuple

from whipit.audio.metadata import (
    create_embedded_cover_art,
    embed_cover_art_flacs,
    find_cover_art,
    replicate_art_to_opus,
)
from whipit.audio.opus import transcode_flacs_to_opus
from whipit.audio.replaygain import apply_replaygain
from whipit.config import get_cache_dir, get_output_root, load_preferences
from whipit.models import JobManifest, StateTransitionMode, WorkflowState, require_within_root
from whipit.notifications import notify_rip_success
from whipit.ripping.reports import (
    find_primary_cue,
    find_whipper_log,
    parse_cdrdao_toc_info,
    parse_cue_expected_tracks,
    parse_toc_from_mb_lookup_url,
    parse_toc_from_whipper_log,
)
from whipit.services.ctdb_service import CTDBService
from whipit.services.publication_service import PublicationService
from whipit.services.stage_metadata_service import StageMetadataService, _ascii_int
from whipit.state_store import ManifestStore
from whipit.transaction import (
    ArchiveTransactionManager,
    validate_commit_preconditions,
    validate_publish_preconditions,
    validate_transaction_paths,
)
from whipit.ui.base import LogLevel, NullInteractionAdapter, UserInteractionPort
from whipit.validation.flac import flac_audio_sha256, read_flac_tag, verify_flac_integrity
from whipit.validation.integrity import verify_release_candidate

logger = logging.getLogger(__name__)


def contains_flac(stage_path: Path) -> bool:
    """Bounded scan returning True as soon as a FLAC file is found. Fails closed on error."""
    try:
        return next(stage_path.rglob("*.flac"), None) is not None
    except OSError:
        return True


class RecoveryCoordinator:
    """Coordinates post-crash state inspection, stage cleanup, and publication resumption."""

    def __init__(self, store: ManifestStore, ui: Optional[UserInteractionPort] = None) -> None:
        self.store = store
        self.ui = ui

    @staticmethod
    def has_staged_flacs(candidate_stage: Path) -> bool:
        stage_flac = candidate_stage / "flac"
        marker = candidate_stage / ".staged-ok"
        return marker.exists() and stage_flac.exists() and any(stage_flac.glob("*.flac"))

    @staticmethod
    def has_cached_flacs(whipper_stage: Path) -> bool:
        return whipper_stage.exists() and any(whipper_stage.rglob("*.flac"))

    @classmethod
    def cleanup_aborted_session(
        cls,
        manifest: JobManifest,
        store: ManifestStore,
        whipper_stage: Path,
        candidate_stage: Path,
        candidate_stage_opus: Optional[Path],
        ui: UserInteractionPort,
        job_id: str,
    ) -> None:
        """Preserves candidate stage, extraction cache, or failed publish state; purges unrecoverable sessions."""
        try:
            tx = manifest.transaction
            has_populated_journal = bool(
                tx.flac_backed_up
                or tx.opus_backed_up
                or tx.flac_published
                or tx.opus_published
                or tx.flac_backup_path
                or tx.opus_backup_path
            )
            if manifest.state in (WorkflowState.PUBLISH_FAILED, WorkflowState.ROLLBACK_FAILED) or has_populated_journal:
                ui.on_log(
                    LogLevel.WARN,
                    f"Preserving job manifest and recovery state ({manifest.state.value}) for job {job_id}.",
                )
                store.save(manifest)
                return

            if cls.has_staged_flacs(candidate_stage):
                if whipper_stage.exists():
                    shutil.rmtree(whipper_stage, ignore_errors=True)
                ui.on_log(
                    LogLevel.WARN,
                    f"Preserving extracted FLAC candidate for recovery at: {candidate_stage}",
                )
                store.save(manifest)
                return

            if cls.has_cached_flacs(whipper_stage):
                if candidate_stage.exists():
                    shutil.rmtree(candidate_stage, ignore_errors=True)
                if candidate_stage_opus and candidate_stage_opus.exists():
                    shutil.rmtree(candidate_stage_opus, ignore_errors=True)
                ui.on_log(
                    LogLevel.WARN,
                    f"Preserving extracted FLAC cache for recovery at: {whipper_stage}",
                )
                store.save(manifest)
                return

            if whipper_stage.exists():
                shutil.rmtree(whipper_stage, ignore_errors=True)
            if candidate_stage.exists():
                shutil.rmtree(candidate_stage, ignore_errors=True)
            if candidate_stage_opus and candidate_stage_opus.exists():
                shutil.rmtree(candidate_stage_opus, ignore_errors=True)
            store.delete(job_id, delete_logs=False)
        except Exception as exc:
            logger.warning("Error during session cleanup for job %s: %s", job_id, exc)

    def inspect_uncommitted_jobs(self) -> List[Tuple[JobManifest, str]]:
        jobs = self.store.list_uncommitted_jobs()
        reports = []
        for j in jobs:
            if self.store.is_job_active(j.job_id):
                continue
            try:
                validate_transaction_paths(j)
            except ValueError:
                continue
            flac_root = j.paths.flac_root or j.paths.output_root
            if flac_root is not None and not flac_root.exists():
                if self.ui:
                    self.ui.on_log(
                        LogLevel.WARN,
                        f"Interrupted job {j.job_id} deferred: output root '{flac_root}' is offline/unmounted.",
                    )
                continue
            status = self._reconcile_job_state(j)
            reports.append((j, status))
        return reports

    def _reconcile_job_state(self, manifest: JobManifest) -> str:
        tx = manifest.transaction
        if tx.committed:
            return "Committed"

        stranded_backups = []
        if tx.flac_backed_up and tx.flac_backup_path and tx.flac_backup_path.exists():
            stranded_backups.append(str(tx.flac_backup_path))
        if tx.opus_backed_up and tx.opus_backup_path and tx.opus_backup_path.exists():
            stranded_backups.append(str(tx.opus_backup_path))

        if stranded_backups:
            return f"Requires Rollback (Stranded backups: {', '.join(stranded_backups)})"

        if manifest.state == WorkflowState.ROLLBACK_FAILED:
            return "Rollback Failed (Preserved for manual inspection)"

        if manifest.paths.candidate_stage.exists():
            stage_flac = manifest.paths.candidate_stage / "flac"
            marker = manifest.paths.candidate_stage / ".staged-ok"
            if marker.exists() and stage_flac.exists() and any(stage_flac.glob("*.flac")):
                if manifest.state == WorkflowState.PUBLISH_FAILED:
                    return f"Publication Failed (Rolled back, verified FLAC candidate preserved: {manifest.paths.candidate_stage})"
                return f"Verified FLAC Candidate Preserved ({manifest.paths.candidate_stage})"

            if manifest.paths.whipper_stage.exists() and any(manifest.paths.whipper_stage.rglob("*.flac")):
                return f"Extracted FLAC Cache Preserved ({manifest.paths.whipper_stage})"

            return f"Incomplete Publication (Candidate present: {manifest.paths.candidate_stage})"

        if manifest.paths.whipper_stage.exists():
            if any(manifest.paths.whipper_stage.rglob("*.flac")):
                return f"Extracted FLAC Cache Preserved ({manifest.paths.whipper_stage})"
            return f"Incomplete Extraction (Cache present: {manifest.paths.whipper_stage})"

        return "Aborted prior to publication"

    def cleanup_orphaned_stages(
        self,
        output_root: Optional[Path] = None,
        ui: Optional[UserInteractionPort] = None,
    ) -> List[str]:
        actions = []
        effective_ui = ui or self.ui
        all_jobs = self.store.list_all_jobs()
        active_job_ids = {j.job_id for j in all_jobs if self.store.is_job_active(j.job_id)}
        known_uncommitted_ids = {j.job_id for j in all_jobs if not j.transaction.committed}
        quarantined_ids = self.store.list_quarantined_job_ids()
        protected_ids = active_job_ids | known_uncommitted_ids | quarantined_ids

        def _should_purge_stage(stage_path: Path) -> bool:
            try:
                has_flac = contains_flac(stage_path)
            except OSError:
                if effective_ui:
                    effective_ui.on_log(LogLevel.WARN, f"Unreadable staging directory preserved: {stage_path}")
                return False

            if not has_flac:
                return True

            if effective_ui and effective_ui.is_interactive():
                try:
                    flac_count = sum(1 for _ in stage_path.rglob("*.flac"))
                except OSError:
                    flac_count = 1
                return effective_ui.confirm_purge_stage(stage_path, flac_count)

            return False

        cache_dir = get_cache_dir()
        if cache_dir.exists():
            for d in cache_dir.glob("stage_*"):
                if not d.is_dir():
                    continue
                job_id = d.name.replace("stage_", "")
                if job_id not in protected_ids:
                    if _should_purge_stage(d):
                        shutil.rmtree(d, ignore_errors=True)
                        actions.append(f"Purged abandoned cache stage: {d.name}")
                    else:
                        actions.append(f"Preserved orphaned cache stage with FLAC files: {d.name}")

        from whipit.config import load_preferences
        prefs = load_preferences()
        roots_to_scan = set()
        if output_root:
            roots_to_scan.add(output_root.resolve())
        else:
            roots_to_scan.add(get_output_root().resolve())
            roots_to_scan.add(prefs.flac_root.resolve())
            if prefs.opus_root:
                roots_to_scan.add(prefs.opus_root.resolve())

        for root in roots_to_scan:
            if not root.exists():
                continue
            for d in root.glob(".whipit-stage.*"):
                if not d.is_dir():
                    continue
                job_id = d.name.replace(".whipit-stage.", "")
                if job_id not in protected_ids:
                    if _should_purge_stage(d):
                        shutil.rmtree(d, ignore_errors=True)
                        actions.append(f"Purged abandoned candidate stage: {d.name}")
                    else:
                        actions.append(f"Preserved orphaned candidate stage with FLAC files: {d.name}")

        return actions

    def recover_job(self, job_id: str, discard_candidate: bool = False) -> Tuple[bool, List[str]]:
        fd = self.store.acquire_job_lock(job_id)
        if fd is None:
            return False, [f"Job {job_id} is actively running in another process and cannot be recovered."]

        try:
            try:
                manifest = self.store.load(job_id)
                validate_transaction_paths(manifest)
            except FileNotFoundError:
                return True, [f"Manifest for job {job_id} not found (already cleared)."]
            except Exception as exc:
                return False, [f"Error loading manifest for job {job_id}: {exc}"]

            mgr = ArchiveTransactionManager(manifest, self.store)
            success = mgr.rollback()
            actions: List[str] = []

            if not success:
                manifest.transition_to(WorkflowState.ROLLBACK_FAILED, mode=StateTransitionMode.RECOVERY)
                self.store.save(manifest)
                actions.append("Rollback failed! Staging and cache directories preserved for manual inspection.")
                return False, actions

            actions.append("Rolled back transactional changes")

            try:
                require_within_root(manifest.paths.candidate_stage, manifest.paths.output_root)
                require_within_root(manifest.paths.whipper_stage, get_cache_dir())
                if manifest.paths.candidate_stage_opus:
                    opus_root = (manifest.paths.opus_root or manifest.paths.output_root).resolve()
                    require_within_root(manifest.paths.candidate_stage_opus, opus_root)
            except ValueError as ve:
                return False, [f"Unsafe path detected during recovery: {ve}"]

            stage_flac = manifest.paths.candidate_stage / "flac"
            marker = manifest.paths.candidate_stage / ".staged-ok"
            has_flacs = marker.exists() and stage_flac.exists() and any(stage_flac.glob("*.flac"))
            has_cache_flacs = manifest.paths.whipper_stage.exists() and any(manifest.paths.whipper_stage.rglob("*.flac"))
            has_any_flacs = has_flacs or has_cache_flacs

            cleanup_errors = False

            if has_flacs and not discard_candidate:
                actions.append(f"Preserved extracted FLAC candidate: {manifest.paths.candidate_stage}")
            elif manifest.paths.candidate_stage.exists():
                try:
                    if manifest.paths.candidate_stage.is_symlink():
                        raise ValueError(f"Refusing to delete symlinked stage: {manifest.paths.candidate_stage}")
                    shutil.rmtree(manifest.paths.candidate_stage)
                    actions.append(f"Removed staging directory: {manifest.paths.candidate_stage}")
                except Exception as e:
                    cleanup_errors = True
                    actions.append(f"Failed removing staging directory ({e}): {manifest.paths.candidate_stage}")

            if (
                manifest.paths.candidate_stage_opus
                and manifest.paths.candidate_stage_opus.exists()
                and (discard_candidate or not has_flacs)
            ):
                try:
                    opus_root = (manifest.paths.opus_root or manifest.paths.output_root).resolve()
                    require_within_root(manifest.paths.candidate_stage_opus, opus_root)
                    if manifest.paths.candidate_stage_opus.is_symlink():
                        raise ValueError(f"Refusing to delete symlinked Opus stage: {manifest.paths.candidate_stage_opus}")
                    shutil.rmtree(manifest.paths.candidate_stage_opus)
                    actions.append(f"Removed Opus staging directory: {manifest.paths.candidate_stage_opus}")
                except Exception as e:
                    cleanup_errors = True
                    actions.append(f"Failed removing Opus staging directory ({e}): {manifest.paths.candidate_stage_opus}")

            if has_cache_flacs and not discard_candidate:
                actions.append(f"Preserved extracted FLAC cache: {manifest.paths.whipper_stage}")
            elif manifest.paths.whipper_stage.exists():
                try:
                    if manifest.paths.whipper_stage.is_symlink():
                        raise ValueError(f"Refusing to delete symlinked cache: {manifest.paths.whipper_stage}")
                    shutil.rmtree(manifest.paths.whipper_stage)
                    actions.append(f"Removed cache directory: {manifest.paths.whipper_stage}")
                except Exception as e:
                    cleanup_errors = True
                    actions.append(f"Failed removing cache directory ({e}): {manifest.paths.whipper_stage}")

            if not (has_any_flacs and not discard_candidate) and not cleanup_errors:
                self.store.delete(job_id)
                actions.append("Cleared job manifest")
            else:
                self.store.save(manifest)

            return not cleanup_errors, actions
        finally:
            self.store.release_job_lock(job_id, fd)

    def _apply_timestamp_suffix(self, manifest: JobManifest, ts_suffix: str, partial: bool = False) -> None:
        if not ts_suffix or not manifest.paths.final_flac_dir:
            return
        flac_root = (manifest.paths.flac_root or manifest.paths.output_root or get_output_root()).resolve()
        opus_root = (manifest.paths.opus_root or flac_root).resolve()
        PublicationService.resolve_paths(
            manifest=manifest,
            metadata=manifest.metadata,
            flac_root=flac_root,
            opus_root=opus_root,
            generate_opus=manifest.paths.generate_opus,
            partial=partial,
            timestamp_suffix=ts_suffix,
            store=self.store,
        )

    def resume_publication(
        self,
        job_id: str,
        overwrite: bool = False,
        ui: Optional[UserInteractionPort] = None,
    ) -> Tuple[bool, List[str]]:
        fd = self.store.acquire_job_lock(job_id)
        if fd is None:
            return False, [f"Job {job_id} is actively running in another process."]

        try:
            manifest = self.store.load(job_id)
            validate_transaction_paths(manifest)
            require_within_root(manifest.paths.candidate_stage, manifest.paths.output_root)
            require_within_root(manifest.paths.whipper_stage, get_cache_dir())
            effective_ui = ui or self.ui or NullInteractionAdapter()
            stage_flac = manifest.paths.candidate_stage / "flac"
            stage_opus: Optional[Path] = None
            if manifest.paths.generate_opus:
                candidate_opus = manifest.paths.candidate_stage_opus or manifest.paths.candidate_stage
                stage_opus = candidate_opus / "opus"

            marker = manifest.paths.candidate_stage / ".staged-ok"
            candidate_incomplete = (
                not stage_flac.exists()
                or not any(stage_flac.glob("*.flac"))
                or not marker.exists()
            )
            if candidate_incomplete and manifest.paths.whipper_stage.exists():
                cache_flacs = sorted(list(manifest.paths.whipper_stage.rglob("*.flac")))
                if cache_flacs:
                    content_dir = cache_flacs[0].parent
                    manifest.paths.candidate_stage.mkdir(parents=True, exist_ok=True)
                    if stage_flac.exists():
                        shutil.rmtree(stage_flac, ignore_errors=True)
                    shutil.copytree(content_dir, stage_flac)
                    (stage_flac / "whipper_exec.log").unlink(missing_ok=True)
                    if (
                        manifest.tracks.toc is not None
                        and not manifest.verification.is_accurate
                        and not manifest.tracks.missing_tracks
                        and not manifest.verification.ctdb_checked
                        and getattr(load_preferences(), "enable_ctdb_repair", True)
                    ):
                        drive_off = manifest.device.read_offset
                        fb_offsets = [0, drive_off] if (drive_off is not None and drive_off != 0) else [0]
                        ctdb_res = CTDBService().attempt_repair(
                            stage_flac=stage_flac,
                            raw_source_dir=content_dir,
                            toc=manifest.tracks.toc,
                            accuraterip_summary=manifest.verification.accuraterip_summary,
                            missing_tracks=manifest.tracks.missing_tracks,
                            mismatched_tracks=manifest.tracks.mismatched_tracks,
                            enabled=True,
                            fallback_offsets=fb_offsets,
                            ui=effective_ui,
                        )
                        if ctdb_res.attempted:
                            manifest.verification.ctdb_checked = True
                            manifest.verification.ctdb_verified = ctdb_res.verified
                            manifest.verification.ctdb_repaired = ctdb_res.repaired
                            manifest.verification.ctdb_sectors_fixed = ctdb_res.sectors_fixed
                            manifest.verification.ctdb_samples_fixed = ctdb_res.samples_fixed
                            manifest.verification.ctdb_repaired_tracks = list(ctdb_res.repaired_tracks)
                            manifest.verification.ctdb_repaired_positions = list(ctdb_res.repaired_positions)
                            manifest.verification.ctdb_confidence = ctdb_res.confidence
                            manifest.verification.ctdb_error_message = ctdb_res.error_message
                            if ctdb_res.verified:
                                manifest.verification.is_unverified = False
                            self.store.save(manifest)
                    restaged_flacs = sorted(stage_flac.glob("*.flac"))
                    if any(read_flac_tag(f, "TRACKNUMBER") for f in restaged_flacs):
                        stage_svc = StageMetadataService()
                        needs_norm, strip_grp, grp_updates = stage_svc.inspect_stage_consistency(
                            restaged_flacs,
                            manifest.metadata,
                            read_flac_tag,
                        )
                        has_meta = bool(
                            needs_norm
                            or manifest.metadata.year
                            or manifest.metadata.genre
                            or manifest.metadata.custom_track_titles
                            or manifest.metadata.custom_track_artists
                            or manifest.metadata.disc_number is not None
                            or manifest.metadata.total_discs is not None
                            or manifest.metadata.clear_musicbrainz_release_id
                            or bool(manifest.metadata.pre_emphasis_tracks)
                            or bool(manifest.metadata.pre_emphasis_ignored)
                        )
                        if has_meta:
                            existing_albumartist = next(
                                (read_flac_tag(f, "ALBUMARTIST") for f in restaged_flacs if read_flac_tag(f, "ALBUMARTIST")),
                                None,
                            )
                            artist_overridden = bool(
                                manifest.metadata.artist != "Unknown Artist"
                                and existing_albumartist is not None
                                and manifest.metadata.artist != existing_albumartist
                            )
                            stage_svc.normalize_candidate_tracks(
                                stage_flac,
                                manifest.metadata,
                                apply_tags=True,
                                override_track_artist=artist_overridden,
                                force_strip_grouping_tags=strip_grp,
                                grouping_tag_updates=grp_updates,
                            )
                    marker_tmp = manifest.paths.candidate_stage / f".staged-ok.tmp.{os.getpid()}_{threading.get_ident()}"
                    marker_tmp.write_text(
                        "".join(f"{p.name}\t{flac_audio_sha256(p) or '-'}\n" for p in sorted(stage_flac.glob("*.flac"))),
                        encoding="utf-8",
                    )
                    os.replace(marker_tmp, manifest.paths.candidate_stage / ".staged-ok")

            if not stage_flac.exists():
                return False, [f"Staged FLAC directory does not exist: {stage_flac}"]

            c_flacs = sorted(list(stage_flac.glob("*.flac")))
            if not c_flacs:
                return False, [f"No FLAC files found in staging directory: {stage_flac}"]

            marker = manifest.paths.candidate_stage / ".staged-ok"
            entries = (
                dict(ln.split("\t", 1) for ln in marker.read_text(encoding="utf-8").splitlines() if "\t" in ln)
                if marker.exists()
                else None
            )
            if entries is None or set(entries) != {f.name for f in c_flacs} or any(
                h == "-" or flac_audio_sha256(stage_flac / n) != h for n, h in entries.items()
            ):
                return False, ["Candidate stage failed its integrity re-check; refusing to publish."]

            effective_expected = manifest.tracks.expected_count
            extracted_track_numbers: Set[int] = set()
            max_extracted_track = 0
            inferred_from_tags = 0

            for f in c_flacs:
                raw_tn = read_flac_tag(f, "TRACKNUMBER") or ""
                num = _ascii_int(raw_tn)
                if num is None:
                    m_fn = re.match(r"^(\d+)", f.stem)
                    if m_fn:
                        num = int(m_fn.group(1))
                if num:
                    extracted_track_numbers.add(num)
                    if num > max_extracted_track:
                        max_extracted_track = num

                if inferred_from_tags == 0:
                    raw_tot = read_flac_tag(f, "TOTALTRACKS") or read_flac_tag(f, "TRACKTOTAL")
                    tot = _ascii_int(raw_tot)
                    if tot:
                        inferred_from_tags = tot
                    elif "/" in raw_tn:
                        tot_from_slash = _ascii_int(raw_tn.split("/", 1)[1])
                        if tot_from_slash:
                            inferred_from_tags = tot_from_slash

            inferred_expected = inferred_from_tags
            if inferred_expected == 0 and manifest.tracks.toc is not None:
                inferred_expected = manifest.tracks.toc.last_audio_track - manifest.tracks.toc.first_track + 1

            if inferred_expected == 0:
                cue_file = find_primary_cue(manifest.paths.whipper_stage) or find_primary_cue(stage_flac)
                if cue_file:
                    inferred_expected = parse_cue_expected_tracks(cue_file)

            if inferred_expected == 0:
                toc_files = (
                    (sorted(manifest.paths.whipper_stage.rglob("*.toc")) if manifest.paths.whipper_stage.exists() else [])
                    or sorted(stage_flac.glob("*.toc"))
                )
                if toc_files:
                    toc_info = parse_cdrdao_toc_info(toc_files[0])
                    if toc_info:
                        inferred_expected = toc_info.last_audio_track - toc_info.first_track + 1

            if inferred_expected == 0:
                log_file = find_whipper_log(manifest.paths.whipper_stage) or find_whipper_log(stage_flac)
                if log_file:
                    log_toc = parse_toc_from_whipper_log(log_file)
                    if log_toc:
                        inferred_expected = log_toc.last_audio_track - log_toc.first_track + 1

            if inferred_expected == 0 and manifest.paths.whipper_stage.exists():
                exec_logs = [manifest.paths.whipper_stage / "whipper_exec.log"]
                if not exec_logs[0].exists():
                    exec_logs = sorted(manifest.paths.whipper_stage.rglob("whipper_exec.log"))
                for exec_log in exec_logs:
                    if exec_log.is_file():
                        m_tot = re.findall(
                            r"(?:Reading|Copying|Ripping)\s+track\s+\d+\s+of\s+(\d+)",
                            exec_log.read_text(encoding="utf-8", errors="replace"),
                            re.IGNORECASE,
                        )
                        if m_tot:
                            inferred_expected = max(int(t) for t in m_tot)
                            break

            if inferred_expected == 0 and manifest.metadata.musicbrainz_lookup_url:
                url_toc = parse_toc_from_mb_lookup_url(manifest.metadata.musicbrainz_lookup_url)
                if url_toc:
                    inferred_expected = url_toc.last_audio_track - url_toc.first_track + 1

            if candidate_incomplete:
                effective_expected = max(effective_expected, inferred_expected)
            elif effective_expected == 0:
                effective_expected = inferred_expected

            tracks_updated = manifest.tracks.extracted_count != len(c_flacs)
            manifest.tracks.extracted_count = len(c_flacs)
            if effective_expected > manifest.tracks.expected_count:
                manifest.tracks.expected_count = effective_expected
                tracks_updated = True

            if (
                effective_expected > 0
                and not manifest.tracks.missing_tracks
                and len(extracted_track_numbers) > 0
                and (len(extracted_track_numbers) == len(c_flacs) or len(c_flacs) < effective_expected)
            ):
                missing = [i for i in range(1, effective_expected + 1) if i not in extracted_track_numbers]
                if missing:
                    manifest.tracks.missing_tracks = missing
                    tracks_updated = True

            if tracks_updated:
                self.store.save(manifest)

            is_partial = (
                bool(manifest.tracks.missing_tracks)
                or (effective_expected > 0 and len(c_flacs) < effective_expected)
                or (effective_expected == 0 and max_extracted_track > len(c_flacs))
                or (candidate_incomplete and effective_expected == 0)
            )
            cand_ok, cand_errs = verify_release_candidate(
                stage_flac,
                expected_count=len(c_flacs),
                total_tracks=effective_expected or None,
                allow_partial=is_partial,
            )
            if not cand_ok:
                return False, cand_errs

            flac_root_res = (manifest.paths.flac_root or manifest.paths.output_root or get_output_root()).resolve()
            opus_root_res = (manifest.paths.opus_root or flac_root_res).resolve()
            if not manifest.paths.final_flac_dir or (manifest.paths.generate_opus and not manifest.paths.final_opus_dir):
                PublicationService.resolve_paths(
                    manifest=manifest,
                    metadata=manifest.metadata,
                    flac_root=flac_root_res,
                    opus_root=opus_root_res,
                    generate_opus=manifest.paths.generate_opus,
                    partial=is_partial,
                    timestamp_suffix="",
                    store=self.store,
                )

            if StageMetadataService().align_stage_with_published_siblings(
                stage_flac=stage_flac,
                final_flac_dir=manifest.paths.final_flac_dir,
                flac_root=flac_root_res,
                metadata=manifest.metadata,
                ui=effective_ui,
            ):
                self.store.save(manifest)

            cover_art = find_cover_art(stage_flac)
            embed_art_temp: Optional[Path] = None
            embed_art: Optional[Path] = None

            if cover_art and cover_art.exists():
                embed_art_temp = get_cache_dir() / f"embed_cover_{uuid.uuid4().hex[:8]}.jpg"
                embed_art = create_embedded_cover_art(cover_art, embed_art_temp, max_dimension=1000)
                embed_cover_art_flacs(c_flacs, embed_art)

            if manifest.paths.generate_opus and stage_opus:
                stage_opus.mkdir(parents=True, exist_ok=True)
                for stale_tmp in stage_opus.glob(".tmp.*.opus"):
                    stale_tmp.unlink(missing_ok=True)
                if cover_art and cover_art.exists():
                    replicate_art_to_opus(stage_flac, stage_opus)
                opus_bitrate = getattr(manifest.paths, "opus_bitrate", 192)
                enc_ok = transcode_flacs_to_opus(
                    c_flacs,
                    stage_flac,
                    stage_opus,
                    embed_art or cover_art,
                    progress_callback=effective_ui.on_transcode_progress,
                    bitrate=opus_bitrate,
                )
                if embed_art_temp and embed_art_temp.exists():
                    embed_art_temp.unlink(missing_ok=True)
                if not enc_ok:
                    return False, ["Opus transcoding failed during resume."]
            else:
                if embed_art_temp and embed_art_temp.exists():
                    embed_art_temp.unlink(missing_ok=True)

            manifest.transition_to(WorkflowState.OPUS_ENCODED, mode=StateTransitionMode.RECOVERY)

            apply_replaygain(stage_flac, "flac")
            if manifest.paths.generate_opus and stage_opus:
                apply_replaygain(stage_opus, "opus")
            manifest.transition_to(WorkflowState.REPLAYGAIN_APPLIED, mode=StateTransitionMode.RECOVERY)

            if not verify_flac_integrity(c_flacs):
                return False, ["Candidate FLAC stream verification failed."]

            manifest.verification.flac_integrity_passed = True
            manifest.transition_to(WorkflowState.CANDIDATE_VERIFIED, mode=StateTransitionMode.RECOVERY)

            tx_mgr = ArchiveTransactionManager(manifest, self.store)
            proceed, eff_overwrite, ts_suffix = tx_mgr.resolve_destination_conflict(
                overwrite=overwrite,
                ui=effective_ui,
            )
            if not proceed:
                return False, ["Publication cancelled or destination collision unresolvable."]

            if ts_suffix:
                self._apply_timestamp_suffix(manifest, ts_suffix, partial=is_partial)

            validate_publish_preconditions(manifest)
            manifest.transition_to(WorkflowState.PUBLISHING, mode=StateTransitionMode.RECOVERY)

            try:
                tx_mgr.execute_publication(stage_flac, stage_opus, overwrite=eff_overwrite)
            except Exception as exc:
                rb_ok = tx_mgr.rollback()
                new_state = WorkflowState.PUBLISH_FAILED if rb_ok else WorkflowState.ROLLBACK_FAILED
                manifest.transition_to(new_state, mode=StateTransitionMode.RECOVERY)
                self.store.save(manifest)
                return False, [f"Publication failed: {exc}"]

            validate_commit_preconditions(manifest)
            StageMetadataService().reconcile_published_siblings(
                final_flac_dir=manifest.paths.final_flac_dir,
                final_opus_dir=manifest.paths.final_opus_dir,
                flac_root=flac_root_res,
                opus_root=opus_root_res if manifest.paths.generate_opus else None,
                metadata=manifest.metadata,
                ui=effective_ui,
            )
            manifest.transition_to(WorkflowState.COMMITTED, mode=StateTransitionMode.RECOVERY)
            shutil.rmtree(manifest.paths.candidate_stage, ignore_errors=True)
            if manifest.paths.candidate_stage_opus and manifest.paths.candidate_stage_opus.exists():
                shutil.rmtree(manifest.paths.candidate_stage_opus, ignore_errors=True)
            if manifest.paths.whipper_stage.exists():
                shutil.rmtree(manifest.paths.whipper_stage, ignore_errors=True)
            self.store.save(manifest)

            dest = manifest.paths.final_flac_dir
            is_multi = manifest.metadata.disc_number is not None and (
                manifest.metadata.disc_number > 1
                or (manifest.metadata.total_discs is not None and manifest.metadata.total_discs > 1)
            )
            final_dir = (dest.parent if is_multi else dest) if dest else (manifest.paths.output_root or get_output_root())
            published_art = find_cover_art(dest) if dest and dest.exists() else cover_art
            if is_multi and dest and published_art:
                StageMetadataService().replicate_multidisc_artwork(dest, published_art)

            notify_rip_success(
                artist=manifest.metadata.artist,
                album=manifest.metadata.album,
                output_dir=final_dir,
                track_count=len(c_flacs),
                is_accurate=bool(manifest.verification.is_accurate or manifest.verification.ctdb_verified),
                cover_art=published_art,
                is_partial=is_partial,
                generate_opus=manifest.paths.generate_opus,
                opus_bitrate=getattr(manifest.paths, "opus_bitrate", 192),
                ctdb_repaired=manifest.verification.ctdb_repaired,
                ctdb_verified=manifest.verification.ctdb_verified,
            )

            return True, [f"Successfully published archive to {final_dir}"]
        finally:
            self.store.release_job_lock(job_id, fd)


RecoveryService = RecoveryCoordinator
