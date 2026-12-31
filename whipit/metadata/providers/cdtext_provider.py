from __future__ import annotations

import threading
from typing import FrozenSet, List, Optional

from whipit.metadata.base import BaseMetadataProvider, ProviderCapability, ProviderLookupResult
from whipit.metadata.discid import CdrdaoSubcodeMetadata, compute_mb_discid, estimate_toc_duration_seconds
from whipit.models import DiscTOCInfo, ReleaseOption, TrackInfo


def _format_mm_ss(seconds: float) -> str:
    tot = max(0, int(round(seconds)))
    m, s = divmod(tot, 60)
    return f"{m:02d}:{s:02d}"


class CDTextProvider(BaseMetadataProvider):
    """Offline metadata provider backed by CD-TEXT, CATALOG (MCN), and ISRC subcode fields."""

    def __init__(self, subcode: Optional[CdrdaoSubcodeMetadata] = None) -> None:
        self._subcode = subcode

    @property
    def provider_id(self) -> str:
        return "cdtext"

    @property
    def display_name(self) -> str:
        return "CD-TEXT"

    @property
    def capabilities(self) -> FrozenSet[ProviderCapability]:
        return frozenset({ProviderCapability.HARDWARE_SUBCODE})

    def is_configured(self) -> bool:
        return True

    def from_subcode(
        self,
        subcode: CdrdaoSubcodeMetadata,
        toc: Optional[DiscTOCInfo] = None,
    ) -> ProviderLookupResult:
        if not subcode.has_meaningful_data:
            return ProviderLookupResult(provider_id=self.provider_id, success=False)

        tracks: List[TrackInfo] = []
        if toc is not None:
            total = toc.last_audio_track - toc.first_track + 1
            ext_id = subcode.catalog or compute_mb_discid(toc)
            disc_dur = _format_mm_ss(estimate_toc_duration_seconds(toc))
            for idx in range(total):
                t_num = toc.first_track + idx
                start_off = toc.track_offsets[idx]
                end_off = toc.track_offsets[idx + 1] if (idx + 1) < total else toc.leadout_offset
                tr_dur = _format_mm_ss((end_off - start_off) / 75.0)
                t_art = subcode.track_artists.get(t_num)
                if t_art and subcode.artist and t_art.strip() == subcode.artist.strip():
                    t_art = None
                tracks.append(
                    TrackInfo(
                        number=t_num,
                        title=subcode.track_titles.get(t_num) or f"Track {t_num:02d}",
                        artist=t_art,
                        duration=tr_dur,
                        isrc=subcode.track_isrcs.get(t_num),
                    )
                )
        else:
            ext_id = subcode.catalog or subcode.disc_id_text or "cdtext"
            disc_dur = None
            all_nums = sorted(set(subcode.track_titles) | set(subcode.track_artists) | set(subcode.track_isrcs))
            for t_num in all_nums:
                t_art = subcode.track_artists.get(t_num)
                if t_art and subcode.artist and t_art.strip() == subcode.artist.strip():
                    t_art = None
                tracks.append(
                    TrackInfo(
                        number=t_num,
                        title=subcode.track_titles.get(t_num) or f"Track {t_num:02d}",
                        artist=t_art,
                        isrc=subcode.track_isrcs.get(t_num),
                    )
                )

        release = ReleaseOption(
            mbid=f"cdtext:{ext_id}",
            source_provider=self.provider_id,
            external_id=ext_id,
            artist=subcode.artist or "Unknown Artist",
            title=subcode.title or "Unknown Album",
            barcode=subcode.catalog,
            cat_no=subcode.disc_id_text,
            duration=disc_dur,
            tracks=tracks,
        )
        return ProviderLookupResult(
            provider_id=self.provider_id,
            releases=[release],
            success=True,
        )

    def fetch_by_toc(
        self,
        toc: DiscTOCInfo,
        *,
        disc_id: Optional[str] = None,
        timeout: float = 10.0,
        cancel_event: Optional[threading.Event] = None,
    ) -> ProviderLookupResult:
        if cancel_event and cancel_event.is_set():
            return ProviderLookupResult(provider_id=self.provider_id, success=False)
        if self._subcode is None:
            return ProviderLookupResult(provider_id=self.provider_id, success=False)
        return self.from_subcode(self._subcode, toc=toc)
