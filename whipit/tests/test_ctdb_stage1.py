from __future__ import annotations

import json
from pathlib import Path

import pytest

from whipit.config import UserPreferences, get_cache_dir, get_settings_file, load_preferences, save_preferences
from whipit.models import (
    DeviceInfo,
    DiscTOCInfo,
    JobManifest,
    PathLayout,
    RipExecutionResult,
    VerificationReport,
)
from whipit.net import (
    _create_ipv4_connection,
    _host_ok,
    _IPv4HTTPHandler,
    _IPv4HTTPSHandler,
    _LockedRedirects,
    fetch_bounded,
    is_strict_https_url,
)


def test_net_package_reexports_intact() -> None:
    assert callable(fetch_bounded)
    assert callable(is_strict_https_url)
    assert callable(_host_ok)
    assert callable(_create_ipv4_connection)
    assert _LockedRedirects is not None
    assert _IPv4HTTPHandler is not None
    assert _IPv4HTTPSHandler is not None


def test_user_preferences_ctdb_default_and_roundtrip(temp_env: dict[str, Path]) -> None:
    prefs = UserPreferences()
    assert prefs.enable_ctdb_repair is True

    sf = get_settings_file()
    sf.write_text(json.dumps({"generate_opus": False}), encoding="utf-8")
    legacy_loaded = load_preferences()
    assert legacy_loaded.generate_opus is False
    assert legacy_loaded.enable_ctdb_repair is True

    disabled = UserPreferences(enable_ctdb_repair=False)
    assert save_preferences(disabled) is True
    assert load_preferences().enable_ctdb_repair is False


def test_disc_toc_info_validation() -> None:
    toc = DiscTOCInfo(
        first_track=1,
        last_audio_track=3,
        track_offsets=[150, 15150, 30150],
        leadout_offset=45150,
        pregap_frames=0,
        has_data_track=True,
        data_track_offset=56550,
    )
    assert toc.last_audio_track == 3

    with pytest.raises(ValueError, match="Expected 3 offsets"):
        DiscTOCInfo(first_track=1, last_audio_track=3, track_offsets=[150, 15150], leadout_offset=45150)

    with pytest.raises(ValueError, match="strictly increasing"):
        DiscTOCInfo(first_track=1, last_audio_track=2, track_offsets=[150, 150], leadout_offset=45150)

    with pytest.raises(ValueError, match="leadout_offset"):
        DiscTOCInfo(first_track=1, last_audio_track=2, track_offsets=[150, 15150], leadout_offset=15150)


def test_manifest_ctdb_fields_backward_compatible(temp_env: dict[str, Path]) -> None:
    out = temp_env["output"]
    cache = get_cache_dir()
    job_id = "test-stage1-compat"
    manifest = JobManifest(
        job_id=job_id,
        device=DeviceInfo(path="/dev/sr0", hardware_id="TEST_DRIVE"),
        paths=PathLayout(
            output_root=out,
            whipper_stage=cache / f"stage_{job_id}",
            candidate_stage=out / f".whipit-stage.{job_id}",
        ),
    )
    raw = json.loads(manifest.model_dump_json())
    raw["tracks"].pop("toc", None)
    raw["tracks"].pop("mismatched_tracks", None)
    for key in list(raw["verification"].keys()):
        if key.startswith("ctdb_"):
            raw["verification"].pop(key)

    reloaded = JobManifest.model_validate(raw)
    assert reloaded.tracks.toc is None
    assert reloaded.tracks.mismatched_tracks == []
    assert reloaded.verification == VerificationReport()
    res = RipExecutionResult(success=True)
    assert res.toc is None
    assert res.mismatched_tracks == []
