"""Optical disc ripping, verification reporting, and calibration."""

from whipit.ripping.calibration import CalibrationResult, CalibrationStatus, calibrate_drive
from whipit.ripping.engine import ExtractionResult, RippingEngine
from whipit.ripping.identify import DiscInspectionResult, inspect_disc
from whipit.ripping.pre_emphasis import (
    PreEmphasisResult,
    detect_pre_emphasis,
    format_pre_emphasis_tracks,
    parse_cdrdao_pre_emphasis_toc,
    parse_cue_pre_emphasis,
    parse_whipper_log_pre_emphasis,
)
from whipit.ripping.reports import (
    find_primary_cue,
    find_whipper_log,
    parse_cue_expected_tracks,
    parse_whipper_report,
)
from whipit.ripping.whipper import WhipperResult, WhipperRunner

__all__ = [
    "CalibrationResult",
    "CalibrationStatus",
    "DiscInspectionResult",
    "ExtractionResult",
    "PreEmphasisResult",
    "RippingEngine",
    "WhipperResult",
    "WhipperRunner",
    "calibrate_drive",
    "detect_pre_emphasis",
    "find_primary_cue",
    "find_whipper_log",
    "format_pre_emphasis_tracks",
    "inspect_disc",
    "parse_cdrdao_pre_emphasis_toc",
    "parse_cue_expected_tracks",
    "parse_cue_pre_emphasis",
    "parse_whipper_log_pre_emphasis",
    "parse_whipper_report",
]
