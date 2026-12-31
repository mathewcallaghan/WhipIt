from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from typing import FrozenSet

import pytest
from pydantic import ValidationError

from whipit.config import (
    DEFAULT_METADATA_PROVIDERS,
    UserPreferences,
    load_preferences,
    save_preferences,
)
from whipit.diagnostics import generate_diagnostic_report
from whipit.metadata import (
    PROTECTION_KEYWORDS,
    BaseMetadataProvider,
    ProviderCapability,
    ProviderLookupResult,
    ProviderRateLimiter,
    is_copy_protected_disc,
    redact_secrets,
)
from whipit.models import AlbumMetadata, DiscTOCInfo, JobManifest, ReleaseOption, TrackInfo


class _DummyProvider(BaseMetadataProvider):
    @property
    def provider_id(self) -> str:
        return "dummy"

    @property
    def display_name(self) -> str:
        return "Dummy"

    @property
    def capabilities(self) -> FrozenSet[ProviderCapability]:
        return frozenset({ProviderCapability.TOC_LOOKUP})


def test_metadata_package_exports_and_provider_contract() -> None:
    assert "copy control" in PROTECTION_KEYWORDS
    assert is_copy_protected_disc(whipper_info_stdout="", release_title="Album (Copy Control)") is True

    provider = _DummyProvider()
    assert provider.is_configured() is True
    assert provider.supports(ProviderCapability.TOC_LOOKUP) is True
    assert provider.supports(ProviderCapability.AUDIO_FINGERPRINT) is False

    toc = DiscTOCInfo(first_track=1, last_audio_track=1, track_offsets=[150], leadout_offset=15150)
    res_toc = provider.fetch_by_toc(toc)
    assert isinstance(res_toc, ProviderLookupResult)
    assert res_toc.provider_id == "dummy"
    assert res_toc.success is False
    assert provider.fetch_by_barcode("1234567890123").releases == []
    assert provider.fetch_by_release_id("rel-1").releases == []
    assert provider.fetch_by_audio([]).releases == []


def test_provider_rate_limiter_enforces_interval_and_cancellation() -> None:
    limiter = ProviderRateLimiter(min_interval_seconds=0.05)
    t0 = time.monotonic()
    assert limiter.wait() is True
    assert limiter.wait() is True
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.045

    cancel = threading.Event()
    cancel.set()
    assert limiter.wait(cancel_event=cancel) is False


def test_redact_secrets_masks_tokens_safely() -> None:
    raw = "Authorization: Discogs token=secret-tok-123 failed against key=my-api-key"
    redacted = redact_secrets(raw, ["secret-tok-123", None, "  ", "my-api-key"])
    assert "secret-tok-123" not in redacted
    assert "my-api-key" not in redacted
    assert "***REDACTED***" in redacted
    assert redact_secrets("", ["secret-tok-123"]) == ""


def test_models_metadata_provenance_and_legacy_compatibility(temp_env: dict[str, Path]) -> None:
    tr = TrackInfo(number=1, title="Opening", isrc=" usrc17607839 ")
    assert tr.isrc == "USRC17607839"
    assert TrackInfo(number=2, title="Next", isrc="   ").isrc is None

    rel_mb = ReleaseOption(mbid="11111111-2222-3333-4444-555555555555")
    assert rel_mb.source_provider == "musicbrainz"

    rel_discogs = ReleaseOption(
        source_provider="discogs",
        external_id="987654",
        artist="Artist",
        title="Album",
        label="Warp",
        matrix_info="A1 / B1",
    )
    assert rel_discogs.mbid == ""
    assert rel_discogs.external_id == "987654"

    legacy_meta = AlbumMetadata.model_validate_json('{"artist": "Artist", "album": "Album"}')
    assert legacy_meta.source_provider is None
    assert legacy_meta.track_isrcs == {}

    rich_meta = AlbumMetadata(
        artist="Artist",
        album="Album",
        source_provider="musicbrainz+discogs",
        barcode="0123456789012",
        label="Label",
        matrix_info="MTRX-01",
        discogs_release_id="987654",
        discogs_artist_id="1234",
        track_isrcs={0: "BAD", 1: " gbayd0000123 ", 2: "  ", 100: "BAD"},
    )
    assert rich_meta.track_isrcs == {1: "GBAYD0000123"}

    out = temp_env["output"]
    cache = temp_env["cache"] / "whipit"
    job_id = "test-stage1-metadata-manifest"
    manifest = JobManifest(
        job_id=job_id,
        device={"path": "/dev/sr0", "hardware_id": "TEST_DRIVE"},
        metadata=rich_meta,
        paths={
            "output_root": out,
            "whipper_stage": cache / f"stage_{job_id}",
            "candidate_stage": out / f".whipit-stage.{job_id}",
        },
    )
    reloaded = JobManifest.model_validate(json.loads(manifest.model_dump_json()))
    assert reloaded.metadata.discogs_release_id == "987654"
    assert reloaded.metadata.track_isrcs == {1: "GBAYD0000123"}


def test_preferences_provider_settings_secrets_and_diagnostic_redaction(temp_env: dict[str, Path]) -> None:
    defaults = UserPreferences()
    assert defaults.metadata_providers == list(DEFAULT_METADATA_PROVIDERS)
    assert defaults.discogs_token is None

    with pytest.raises(ValidationError):
        UserPreferences(discogs_token="bad\ntoken")
    with pytest.raises(ValidationError):
        UserPreferences(acoustid_api_key="bad\rkey")

    prefs = UserPreferences(
        metadata_providers=["DISCOGS", "unknown_src", "discogs", "cdtext"],
        discogs_token="  discogs-secret-token-xyz  ",
        acoustid_api_key="  acoustid-secret-key-abc  ",
        enable_discogs_enrichment=False,
        enable_acoustid_fallback=False,
    )
    assert prefs.metadata_providers == ["discogs", "cdtext"]
    assert prefs.discogs_token == "discogs-secret-token-xyz"
    assert prefs.acoustid_api_key == "acoustid-secret-key-abc"
    assert save_preferences(prefs) is True

    loaded = load_preferences()
    assert loaded.discogs_token == "discogs-secret-token-xyz"
    assert loaded.metadata_providers == ["discogs", "cdtext"]

    report = generate_diagnostic_report(selected_device=None, check_network=False)
    assert "[Metadata Providers]" in report
    assert "Configured (Redacted)" in report
    assert "discogs-secret-token-xyz" not in report
    assert "acoustid-secret-key-abc" not in report
