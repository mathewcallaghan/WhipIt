"""Domain models, enumerations, and persistent state schemas."""

from __future__ import annotations

import datetime
import os
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field, field_validator, model_validator

from whipit.config import get_cache_dir, get_log_dir


class WhipItError(Exception):
    """Base exception for all domain errors in WhipIt."""


class InvariantViolationError(WhipItError, RuntimeError, ValueError):
    """Raised when an internal state invariant, path boundary, or precondition is violated."""


class StorageIOError(WhipItError, OSError):
    """Raised on critical storage, disk full (ENOSPC), or filesystem I/O failures."""


class WorkflowCancelledError(WhipItError):
    """Raised when a workflow or worker task is cancelled by user request."""


class NetworkTransientError(WhipItError):
    """Raised on temporary network timeouts, HTTP 503/429, or connection drops."""


class OptionalFeatureError(WhipItError):
    """Raised when an optional non-fatal integration (artwork, ReplayGain) fails."""


def require_within_root(path: Path, root: Path) -> Path:
    if path.is_symlink():
        raise ValueError(f"Refusing symlink path: {path}")

    if not root.exists():
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    root_resolved = root.resolve(strict=True)
    candidate = path.resolve(strict=False)

    try:
        rel = candidate.relative_to(root_resolved)
        if rel == Path("."):
            raise ValueError(f"Path cannot be the root itself: {path}")
    except ValueError as exc:
        raise ValueError(f"Refusing filesystem path outside approved root: {path}") from exc

    return candidate


def _validate_within_root(path: Path, root: Path) -> Path:
    """Structural containment check without side-effect mkdir() or strict root existence."""
    if path.is_symlink():
        raise ValueError(f"Refusing symlink path: {path}")

    root_resolved = root.resolve(strict=False)
    candidate = path.resolve(strict=False)

    try:
        rel = candidate.relative_to(root_resolved)
        if rel == Path("."):
            raise ValueError(f"Path cannot be the root itself: {path}")
    except ValueError as exc:
        raise ValueError(f"Refusing filesystem path outside approved root: {path}") from exc

    return candidate


class StateTransitionMode(str, Enum):
    STRICT = "STRICT"
    RECOVERY = "RECOVERY"


class WorkflowState(str, Enum):
    DISC_DETECTED = "DISC_DETECTED"
    RIPPING = "RIPPING"
    EXTRACTION_HALTED = "EXTRACTION_HALTED"
    RIP_EXTRACTED = "RIP_EXTRACTED"
    RIP_VALIDATED = "RIP_VALIDATED"
    CANDIDATE_STAGED = "CANDIDATE_STAGED"
    OPUS_ENCODED = "OPUS_ENCODED"
    REPLAYGAIN_APPLIED = "REPLAYGAIN_APPLIED"
    CANDIDATE_VERIFIED = "CANDIDATE_VERIFIED"
    PUBLISHING = "PUBLISHING"
    COMMITTED = "COMMITTED"
    PUBLISH_FAILED = "PUBLISH_FAILED"
    ROLLBACK_FAILED = "ROLLBACK_FAILED"
    ABORTED = "ABORTED"


VALID_WORKFLOW_STATE_TRANSITIONS: dict[WorkflowState, set[WorkflowState]] = {
    WorkflowState.DISC_DETECTED: {
        WorkflowState.RIPPING,
        WorkflowState.ABORTED,
    },
    WorkflowState.RIPPING: {
        WorkflowState.RIP_EXTRACTED,
        WorkflowState.EXTRACTION_HALTED,
        WorkflowState.ABORTED,
    },
    WorkflowState.EXTRACTION_HALTED: {
        WorkflowState.RIPPING,
        WorkflowState.RIP_EXTRACTED,
        WorkflowState.ABORTED,
    },
    WorkflowState.RIP_EXTRACTED: {
        WorkflowState.RIP_VALIDATED,
        WorkflowState.CANDIDATE_STAGED,
        WorkflowState.ABORTED,
    },
    WorkflowState.RIP_VALIDATED: {
        WorkflowState.CANDIDATE_STAGED,
        WorkflowState.ABORTED,
    },
    WorkflowState.CANDIDATE_STAGED: {
        WorkflowState.OPUS_ENCODED,
        WorkflowState.ABORTED,
    },
    WorkflowState.OPUS_ENCODED: {
        WorkflowState.REPLAYGAIN_APPLIED,
        WorkflowState.ABORTED,
    },
    WorkflowState.REPLAYGAIN_APPLIED: {
        WorkflowState.CANDIDATE_VERIFIED,
        WorkflowState.ABORTED,
    },
    WorkflowState.CANDIDATE_VERIFIED: {
        WorkflowState.PUBLISHING,
        WorkflowState.ABORTED,
    },
    WorkflowState.PUBLISHING: {
        WorkflowState.COMMITTED,
        WorkflowState.PUBLISH_FAILED,
        WorkflowState.ROLLBACK_FAILED,
        WorkflowState.ABORTED,
    },
    WorkflowState.PUBLISH_FAILED: {
        WorkflowState.PUBLISHING,
        WorkflowState.ROLLBACK_FAILED,
        WorkflowState.ABORTED,
    },
    WorkflowState.COMMITTED: set(),
    WorkflowState.ROLLBACK_FAILED: set(),
    WorkflowState.ABORTED: set(),
}


@dataclass(frozen=True)
class ServiceResult:
    success: bool
    error_message: Optional[str] = None
    warnings: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class StoragePreflightResult(ServiceResult):
    available_cache_bytes: int = 0
    available_output_bytes: int = 0
    peak_required_bytes: int = 0


class WorkflowResult(str, Enum):
    SUCCESS = "SUCCESS"
    COMMITTED_PARTIAL = "COMMITTED_PARTIAL"
    ABORTED = "ABORTED"

    def __bool__(self) -> bool:
        return self != WorkflowResult.ABORTED

    @property
    def is_committed(self) -> bool:
        return self in (WorkflowResult.SUCCESS, WorkflowResult.COMMITTED_PARTIAL)

    def __eq__(self, other: object) -> bool:
        if other is True:
            return self in (WorkflowResult.SUCCESS, WorkflowResult.COMMITTED_PARTIAL)
        if other is False:
            return self == WorkflowResult.ABORTED
        return super().__eq__(other)


class TrackInfo(BaseModel):
    number: int
    title: str
    artist: Optional[str] = None
    duration: Optional[str] = None
    isrc: Optional[str] = None

    @field_validator("isrc", mode="before")
    @classmethod
    def _validate_isrc(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        cleaned = str(v).strip().upper()
        return cleaned or None


class DiscTOCInfo(BaseModel):
    first_track: int = 1
    last_audio_track: int
    track_offsets: List[int]
    leadout_offset: int
    pregap_frames: int = 0
    has_data_track: bool = False
    data_track_offset: Optional[int] = None

    @field_validator("first_track", "last_audio_track")
    @classmethod
    def _validate_track_bounds(cls, v: int) -> int:
        if not 1 <= v <= 99:
            raise ValueError(f"Track number must be between 1 and 99, got {v}")
        return v

    @field_validator("track_offsets")
    @classmethod
    def _validate_offsets(cls, v: List[int]) -> List[int]:
        if not v:
            raise ValueError("track_offsets must not be empty")
        if any(off < 0 for off in v):
            raise ValueError("track_offsets must be non-negative")
        if any(a >= b for a, b in zip(v, v[1:])):
            raise ValueError("track_offsets must be strictly increasing")
        return v

    @model_validator(mode="after")
    def _check_toc_consistency(self) -> DiscTOCInfo:
        expected = self.last_audio_track - self.first_track + 1
        if len(self.track_offsets) != expected:
            raise ValueError(
                f"Expected {expected} offsets for tracks {self.first_track}..{self.last_audio_track}, "
                f"got {len(self.track_offsets)}"
            )
        if self.leadout_offset <= self.track_offsets[-1]:
            raise ValueError("leadout_offset must exceed last track offset")
        if self.pregap_frames < 0:
            raise ValueError("pregap_frames must be non-negative")
        if self.data_track_offset is not None and self.data_track_offset < 0:
            raise ValueError("data_track_offset must be non-negative")
        return self


class ReleaseOption(BaseModel):
    mbid: str = ""
    artist: str = "Unknown Artist"
    title: str = "Unknown Album"
    country: Optional[str] = None
    cat_no: Optional[str] = None
    barcode: Optional[str] = None
    year: Optional[str] = None
    duration: Optional[str] = None
    has_cover_art: bool = False
    disc_number: Optional[int] = None
    total_discs: Optional[int] = None
    disambiguation: Optional[str] = None
    tracks: List[TrackInfo] = Field(default_factory=list)
    source_provider: str = "musicbrainz"
    external_id: Optional[str] = None
    label: Optional[str] = None
    matrix_info: Optional[str] = None


class DeviceInfo(BaseModel):
    path: str
    hardware_id: str
    read_offset: Optional[int] = None
    speed: Optional[int] = None
    max_speed: Optional[int] = None


class AlbumMetadata(BaseModel):
    artist: str = "Unknown Artist"
    album: str = "Unknown Album"
    disc_number: Optional[int] = None
    total_discs: Optional[int] = None
    album_stem: str = "Unknown Artist - Unknown Album"
    musicbrainz_id: Optional[str] = None
    musicbrainz_url: Optional[str] = None
    musicbrainz_lookup_url: Optional[str] = None
    discogs_url: Optional[str] = None
    year: Optional[str] = None
    genre: Optional[str] = None
    country: Optional[str] = None
    cat_no: Optional[str] = None
    custom_track_titles: Dict[int, str] = Field(default_factory=dict)
    custom_track_artists: Dict[int, str] = Field(default_factory=dict)
    clear_musicbrainz_release_id: bool = False
    pre_emphasis_tracks: List[int] = Field(default_factory=list)
    pre_emphasis_ignored: bool = False
    source_provider: Optional[str] = None
    barcode: Optional[str] = None
    label: Optional[str] = None
    matrix_info: Optional[str] = None
    discogs_release_id: Optional[str] = None
    discogs_artist_id: Optional[str] = None
    track_isrcs: Dict[int, str] = Field(default_factory=dict)

    @field_validator("pre_emphasis_tracks", mode="after")
    @classmethod
    def _validate_pre_emphasis_tracks(cls, v: List[int]) -> List[int]:
        return sorted({int(t) for t in v if 1 <= int(t) <= 99})

    @field_validator("track_isrcs", mode="after")
    @classmethod
    def _validate_track_isrcs(cls, v: Dict[int, str]) -> Dict[int, str]:
        cleaned: Dict[int, str] = {}
        for k, val in v.items():
            t_num = int(k)
            code = str(val or "").strip().upper()
            if 1 <= t_num <= 99 and code:
                cleaned[t_num] = code
        return cleaned


@dataclass(frozen=True)
class RipExecutionResult(ServiceResult):
    cancelled: bool = False
    partial: bool = False
    device_path: str = ""
    effective_offset: Optional[int] = None
    speed: Optional[int] = None
    elapsed_seconds: Optional[float] = None
    average_speed_x: Optional[float] = None
    content_dir: Optional[Path] = None
    flac_files: List[Path] = field(default_factory=list)
    expected_tracks: int = 0
    health_status: str = "Unknown"
    accuraterip_summary: str = "Unknown"
    missing_tracks: List[int] = field(default_factory=list)
    sequence_valid: bool = False
    total_audio_seconds: Optional[float] = None
    metadata: AlbumMetadata = field(default_factory=AlbumMetadata)
    cue_path: Optional[Path] = None
    log_path: Optional[Path] = None
    raw_tag_artist: str = "Unknown Artist"
    raw_tag_album: str = "Unknown Album"
    art_lookup_mbid: Optional[str] = None
    toc: Optional[DiscTOCInfo] = None
    mismatched_tracks: List[int] = field(default_factory=list)


@dataclass(frozen=True)
class CandidateStagingResult(ServiceResult):
    stage_flac: Optional[Path] = None
    stage_opus: Optional[Path] = None
    flac_files: List[Path] = field(default_factory=list)
    cover_art: Optional[Path] = None
    verification_errors: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class TranscodeResult(ServiceResult):
    cancelled: bool = False
    flac_integrity_passed: bool = True


@dataclass(frozen=True)
class PublicationExecutionResult(ServiceResult):
    committed: bool = False
    rollback_succeeded: bool = True
    final_flac_dir: Optional[Path] = None
    final_opus_dir: Optional[Path] = None


@dataclass(frozen=True)
class RecoveryResult(ServiceResult):
    actions_taken: List[str] = field(default_factory=list)
    stages_preserved: List[Path] = field(default_factory=list)
    stages_removed: List[Path] = field(default_factory=list)


class TrackValidationInfo(BaseModel):
    expected_count: int = 0
    extracted_count: int = 0
    sequence_valid: bool = False
    missing_tracks: List[int] = Field(default_factory=list)
    mismatched_tracks: List[int] = Field(default_factory=list)
    toc: Optional[DiscTOCInfo] = None
    total_audio_seconds: Optional[float] = None
    rip_elapsed_seconds: Optional[float] = None
    average_speed_x: Optional[float] = None


class VerificationReport(BaseModel):
    health_status: str = "Unknown"
    accuraterip_summary: str = "Unknown"
    is_accurate: bool = False
    is_unverified: bool = False
    flac_integrity_passed: bool = False
    ctdb_checked: bool = False
    ctdb_verified: bool = False
    ctdb_repaired: bool = False
    ctdb_sectors_fixed: int = 0
    ctdb_samples_fixed: int = 0
    ctdb_repaired_tracks: List[int] = Field(default_factory=list)
    ctdb_repaired_positions: List[Tuple[int, float]] = Field(default_factory=list)
    ctdb_confidence: Optional[int] = None
    ctdb_error_message: Optional[str] = None


class PathLayout(BaseModel):
    output_root: Optional[Path] = None
    flac_root: Path = Field(default_factory=Path)
    opus_root: Optional[Path] = None
    whipper_stage: Path
    candidate_stage: Path
    candidate_stage_opus: Optional[Path] = None
    final_flac_dir: Optional[Path] = None
    final_opus_dir: Optional[Path] = None
    generate_opus: bool = True
    opus_bitrate: int = 192

    @model_validator(mode="before")
    @classmethod
    def _reconcile_roots(cls, data: Any) -> Any:
        if isinstance(data, dict):
            out = data.get("output_root")
            flac = data.get("flac_root")
            opus = data.get("opus_root")
            gen_opus = data.get("generate_opus", True)

            if out is not None:
                if flac is None:
                    data["flac_root"] = out
                if opus is None and gen_opus:
                    data["opus_root"] = out
            elif flac is not None:
                data["output_root"] = flac
                if opus is None and gen_opus:
                    data["opus_root"] = flac
            elif opus is not None:
                data["output_root"] = opus
                data["flac_root"] = opus
        return data

    @model_validator(mode="after")
    def _validate_traversal(self) -> PathLayout:
        for p in (
            self.output_root,
            self.flac_root,
            self.opus_root,
            self.whipper_stage,
            self.candidate_stage,
            self.candidate_stage_opus,
            self.final_flac_dir,
            self.final_opus_dir,
        ):
            if p is not None and any(part == ".." for part in p.parts):
                raise ValueError(f"Path traversal detected in path: {p}")
        return self


class TransactionJournal(BaseModel):
    flac_backed_up: bool = False
    opus_backed_up: bool = False
    flac_published: bool = False
    opus_published: bool = False
    committed: bool = False
    flac_backup_path: Optional[Path] = None
    opus_backup_path: Optional[Path] = None

    @model_validator(mode="after")
    def _validate_traversal(self) -> TransactionJournal:
        for bp in (self.flac_backup_path, self.opus_backup_path):
            if bp is not None and any(part == ".." for part in bp.parts):
                raise ValueError(f"Path traversal detected in backup path: {bp}")
        return self


CURRENT_SCHEMA_VERSION: int = 1


class JobManifest(BaseModel):
    schema_version: int = CURRENT_SCHEMA_VERSION
    job_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    pid: int = Field(default_factory=os.getpid)
    created_at: datetime.datetime = Field(default_factory=lambda: datetime.datetime.now(datetime.timezone.utc))
    updated_at: datetime.datetime = Field(default_factory=lambda: datetime.datetime.now(datetime.timezone.utc))
    state: WorkflowState = WorkflowState.DISC_DETECTED
    device: DeviceInfo
    metadata: AlbumMetadata = Field(default_factory=AlbumMetadata)
    tracks: TrackValidationInfo = Field(default_factory=TrackValidationInfo)
    verification: VerificationReport = Field(default_factory=VerificationReport)
    paths: PathLayout
    transaction: TransactionJournal = Field(default_factory=TransactionJournal)
    error_log: Optional[Path] = None
    full_log: Optional[Path] = None

    def validate_paths(self) -> None:
        if self.paths.candidate_stage.name != f".whipit-stage.{self.job_id}":
            raise ValueError("candidate_stage does not match job id")
        if self.paths.whipper_stage.name != f"stage_{self.job_id}":
            raise ValueError("whipper_stage does not match job id")

        raw_flac_root = self.paths.flac_root or self.paths.output_root
        if raw_flac_root is None:
            raise ValueError("output_root is required")
        flac_root = raw_flac_root.resolve(strict=False)
        if flac_root == Path(flac_root.anchor) or flac_root == Path.home().resolve():
            raise ValueError("output_root is too broad")

        opus_root = self.paths.opus_root.resolve(strict=False) if self.paths.opus_root else None
        if opus_root is not None and (opus_root == Path(opus_root.anchor) or opus_root == Path.home().resolve()):
            raise ValueError("opus_root is too broad")

        cache_root = get_cache_dir()
        log_root = get_log_dir()

        _validate_within_root(self.paths.whipper_stage, cache_root)
        if self.paths.whipper_stage.resolve(strict=False).parent != cache_root.resolve(strict=False):
            raise ValueError("whipper_stage is not directly under the cache dir")

        _validate_within_root(self.paths.candidate_stage, flac_root)
        if self.paths.candidate_stage.resolve(strict=False).parent != flac_root:
            raise ValueError("candidate_stage is not directly under output_root")

        if self.paths.candidate_stage_opus is not None:
            if self.paths.candidate_stage_opus.name != f".whipit-stage.{self.job_id}":
                raise ValueError("candidate_stage_opus does not match job id")
            if opus_root is None:
                raise ValueError("candidate_stage_opus provided but opus_root is None")
            _validate_within_root(self.paths.candidate_stage_opus, opus_root)
            if self.paths.candidate_stage_opus.resolve(strict=False).parent != opus_root:
                raise ValueError("candidate_stage_opus is not directly under opus_root")

        if self.paths.final_flac_dir is not None:
            p = self.paths.final_flac_dir
            _validate_within_root(p, flac_root)
            try:
                parts = p.resolve(strict=False).relative_to(flac_root).parts
            except ValueError as exc:
                raise ValueError("final path escapes output_root") from exc
            base = parts[-2] if (parts and parts[-1].startswith("Disc ")) else (parts[-1] if parts else "")
            shared_root = bool(self.paths.generate_opus and flac_root == (opus_root or flac_root))
            if not (1 <= len(parts) <= 3):
                raise ValueError("final path does not look like a WhipIt archive directory")
            if shared_root and not base.endswith("(FLAC)"):
                raise ValueError("final path does not look like a WhipIt archive directory")
            if len(parts) == 2 and not (parts[-1].startswith("Disc ") or parts[-1].endswith("(FLAC)")):
                raise ValueError("final path does not look like a WhipIt archive directory")
            if len(parts) == 3 and not (parts[-2].endswith("(FLAC)") and parts[-1].startswith("Disc ")):
                raise ValueError("final path does not look like a WhipIt archive directory")

        if self.paths.final_opus_dir is not None:
            p = self.paths.final_opus_dir
            target_opus_root = opus_root or flac_root
            _validate_within_root(p, target_opus_root)
            try:
                parts = p.resolve(strict=False).relative_to(target_opus_root).parts
            except ValueError as exc:
                raise ValueError("final path escapes output_root") from exc
            base = parts[-2] if (parts and parts[-1].startswith("Disc ")) else (parts[-1] if parts else "")
            shared_root = bool(self.paths.generate_opus and flac_root == target_opus_root)
            if not (1 <= len(parts) <= 3):
                raise ValueError("final path does not look like a WhipIt archive directory")
            if shared_root and not base.endswith("(Opus)"):
                raise ValueError("final path does not look like a WhipIt archive directory")
            if len(parts) == 2 and not (parts[-1].startswith("Disc ") or parts[-1].endswith("(Opus)")):
                raise ValueError("final path does not look like a WhipIt archive directory")
            if len(parts) == 3 and not (parts[-2].endswith("(Opus)") and parts[-1].startswith("Disc ")):
                raise ValueError("final path does not look like a WhipIt archive directory")

        if self.transaction.flac_backup_path is not None:
            bp = self.transaction.flac_backup_path
            _validate_within_root(bp, flac_root)
            resolved_parent = bp.resolve(strict=False).parent
            if ".replaced." not in bp.name or (resolved_parent != flac_root and resolved_parent.parent != flac_root):
                raise ValueError("unexpected backup path")

        if self.transaction.opus_backup_path is not None:
            bp = self.transaction.opus_backup_path
            target_opus_root = opus_root or flac_root
            _validate_within_root(bp, target_opus_root)
            resolved_parent = bp.resolve(strict=False).parent
            if ".replaced." not in bp.name or (resolved_parent != target_opus_root and resolved_parent.parent != target_opus_root):
                raise ValueError("unexpected backup path")

        for lp in (self.error_log, self.full_log):
            if lp is not None:
                _validate_within_root(lp, log_root)

    @model_validator(mode="after")
    def _check_layout(self) -> JobManifest:
        self.validate_paths()
        return self
    def transition_to(
        self,
        new_state: WorkflowState,
        mode: StateTransitionMode = StateTransitionMode.STRICT,
        force: bool = False,
    ) -> None:
        if not force and new_state != self.state:
            valid_targets = VALID_WORKFLOW_STATE_TRANSITIONS.get(self.state, set())
            if valid_targets and new_state not in valid_targets and new_state != WorkflowState.ABORTED:
                if mode == StateTransitionMode.STRICT:
                    raise InvariantViolationError(
                        f"Invalid workflow state transition for job {self.job_id}: {self.state.value} -> {new_state.value}"
                    )
                import logging
                logging.getLogger(__name__).debug(
                    "Permitted non-linear state jump under %s mode for job %s: %s -> %s",
                    mode.value, self.job_id, self.state.value, new_state.value
                )
        self.state = new_state
        self.updated_at = datetime.datetime.now(datetime.timezone.utc)
