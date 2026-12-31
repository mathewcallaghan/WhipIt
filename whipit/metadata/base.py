from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
import threading
import time
from typing import FrozenSet, List, Optional, Sequence

from whipit.models import DiscTOCInfo, ReleaseOption


class ProviderCapability(str, Enum):
    TOC_LOOKUP = "toc_lookup"
    BARCODE_LOOKUP = "barcode_lookup"
    RELEASE_ID_LOOKUP = "release_id_lookup"
    AUDIO_FINGERPRINT = "audio_fingerprint"
    HARDWARE_SUBCODE = "hardware_subcode"
    ARTWORK_LOOKUP = "artwork_lookup"


@dataclass(frozen=True)
class ProviderLookupResult:
    provider_id: str
    releases: List[ReleaseOption] = field(default_factory=list)
    success: bool = False
    unavailable: bool = False
    rate_limited: bool = False
    error_message: Optional[str] = None
    warnings: List[str] = field(default_factory=list)


class ProviderRateLimiter:
    """Thread-safe minimum-interval rate limiter for outbound provider API requests."""

    def __init__(self, min_interval_seconds: float) -> None:
        self._min_interval = max(0.0, float(min_interval_seconds))
        self._lock = threading.Lock()
        self._last_call = 0.0

    def wait(self, cancel_event: Optional[threading.Event] = None) -> bool:
        """Waits until the next request slot is available. Returns False if cancelled."""
        if self._min_interval <= 0.0:
            return not (cancel_event and cancel_event.is_set())

        while True:
            if cancel_event and cancel_event.is_set():
                return False
            with self._lock:
                now = time.monotonic()
                remaining = (self._last_call + self._min_interval) - now
                if remaining <= 0.0:
                    self._last_call = now
                    return True
            step = min(remaining, 0.25)
            if cancel_event is not None:
                if cancel_event.wait(timeout=step):
                    return False
            else:
                time.sleep(step)


def redact_secrets(text: str, secrets: Sequence[Optional[str]]) -> str:
    """Masks configured API tokens or keys in log lines and diagnostic output."""
    if not text:
        return text
    masked = text
    for raw in secrets:
        token = (raw or "").strip()
        if token:
            masked = masked.replace(token, "***REDACTED***")
    return masked


class BaseMetadataProvider(ABC):
    """Abstract contract for pre-rip and post-rip audio CD metadata providers."""

    @property
    @abstractmethod
    def provider_id(self) -> str:
        """Stable lowercase identifier (e.g. 'musicbrainz', 'discogs', 'cdtext')."""

    @property
    @abstractmethod
    def display_name(self) -> str:
        """Human-readable provider name for UI badges and logs."""

    @property
    def capabilities(self) -> FrozenSet[ProviderCapability]:
        return frozenset()

    def supports(self, capability: ProviderCapability) -> bool:
        return capability in self.capabilities

    def is_configured(self) -> bool:
        """Returns True when required credentials or local CLI binaries are available."""
        return True

    def fetch_by_toc(
        self,
        toc: DiscTOCInfo,
        *,
        disc_id: Optional[str] = None,
        timeout: float = 10.0,
        cancel_event: Optional[threading.Event] = None,
    ) -> ProviderLookupResult:
        return ProviderLookupResult(provider_id=self.provider_id)

    def fetch_by_barcode(
        self,
        barcode: str,
        *,
        cat_no: Optional[str] = None,
        artist: Optional[str] = None,
        title: Optional[str] = None,
        timeout: float = 10.0,
        cancel_event: Optional[threading.Event] = None,
    ) -> ProviderLookupResult:
        return ProviderLookupResult(provider_id=self.provider_id)

    def fetch_by_release_id(
        self,
        release_id: str,
        *,
        timeout: float = 10.0,
        cancel_event: Optional[threading.Event] = None,
    ) -> ProviderLookupResult:
        return ProviderLookupResult(provider_id=self.provider_id)

    def fetch_by_audio(
        self,
        flac_files: Sequence[Path],
        *,
        timeout: float = 20.0,
        cancel_event: Optional[threading.Event] = None,
    ) -> ProviderLookupResult:
        return ProviderLookupResult(provider_id=self.provider_id)
