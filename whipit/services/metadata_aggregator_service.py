from __future__ import annotations

from dataclasses import dataclass, field
import logging
from pathlib import Path
import re
import threading
from typing import Any, Callable, Collection, Dict, List, Optional, Sequence

from whipit.audio.metadata import _MBID_RE, ReleaseDetails, clean_album_title, fetch_release_details
from whipit.config import UserPreferences, load_preferences
from whipit.metadata.base import ProviderLookupResult, redact_secrets
from whipit.metadata.discid import CdrdaoSubcodeMetadata
from whipit.metadata.providers import (
    AcoustIDProvider,
    CDTextProvider,
    DiscogsProvider,
    MusicBrainzProvider,
    extract_discogs_artwork_url,
    extract_discogs_release_id,
)
from whipit.models import AlbumMetadata, DiscTOCInfo, ReleaseOption, TrackInfo
from whipit.naming import format_album_stem

logger = logging.getLogger(__name__)
_RE_DISCOGS_REL_URL = re.compile(r"https?://(?:www\.)?discogs\.com/(?:[^/]+/)?release/(\d+)", re.IGNORECASE)


@dataclass(frozen=True)
class AggregatedMetadataResult:
    releases: List[ReleaseOption] = field(default_factory=list)
    source_provider: Optional[str] = None
    subcode_catalog: Optional[str] = None
    subcode_isrcs: Dict[int, str] = field(default_factory=dict)
    mb_unavailable: bool = False
    warnings: List[str] = field(default_factory=list)
    checked_providers: List[str] = field(default_factory=list)
    skipped_providers: Dict[str, str] = field(default_factory=dict)
    failed_providers: Dict[str, str] = field(default_factory=dict)


def _merge_subcode_into_release(
    rel: ReleaseOption,
    subcode: Optional[CdrdaoSubcodeMetadata],
) -> ReleaseOption:
    if subcode is None:
        return rel
    updates: Dict[str, Any] = {}
    if not rel.barcode and subcode.catalog:
        updates["barcode"] = subcode.catalog
    if subcode.track_isrcs and rel.tracks:
        updated_tracks: List[TrackInfo] = []
        changed_tracks = False
        for tr in rel.tracks:
            if not tr.isrc and tr.number in subcode.track_isrcs:
                updated_tracks.append(tr.model_copy(update={"isrc": subcode.track_isrcs[tr.number]}))
                changed_tracks = True
            else:
                updated_tracks.append(tr)
        if changed_tracks:
            updates["tracks"] = updated_tracks
    return rel.model_copy(update=updates) if updates else rel


def _matches_expected_tracks(rel: ReleaseOption, expected_tracks: Optional[int]) -> bool:
    if not expected_tracks or not rel.tracks:
        return True
    return len(rel.tracks) == expected_tracks


def _apply_context_disc_slot(
    rel: ReleaseOption,
    occupied_disc_numbers: Optional[Collection[int]],
    *,
    provider_id: str,
) -> ReleaseOption:
    """Re-slots a multi-disc fallback candidate to the lowest unused disc number."""
    if not occupied_disc_numbers:
        return rel
    tot = rel.total_discs
    if tot is None or tot <= 1:
        return rel
    used = {int(d) for d in occupied_disc_numbers if isinstance(d, int) and d >= 1}
    if not used:
        return rel
    if rel.disc_number is not None and rel.disc_number not in used:
        return rel
    target_slot: Optional[int] = None
    for slot in range(1, tot + 1):
        if slot not in used:
            target_slot = slot
            break
    if target_slot is None or target_slot == rel.disc_number:
        return rel

    updates: Dict[str, Any] = {"disc_number": target_slot}
    if rel.tracks:
        resolved_tracks: Optional[List[TrackInfo]] = None
        if provider_id == "musicbrainz" and rel.mbid:
            from whipit.metadata.cache import read_cached_json
            from whipit.metadata.providers.musicbrainz_provider import _parse_tracks_from_medium

            cached = read_cached_json("mb_release", rel.mbid.strip().lower())
            media = cached.get("media") if isinstance(cached, dict) else None
            if isinstance(media, list):
                medium = next(
                    (m for m in media if isinstance(m, dict) and m.get("position") == target_slot),
                    None,
                )
                if medium is not None:
                    resolved_tracks = _parse_tracks_from_medium(medium)
        updates["tracks"] = resolved_tracks if resolved_tracks is not None else []
    return rel.model_copy(update=updates)


class MetadataAggregatorService:
    """Cascading multi-provider metadata resolver and non-destructive field merger."""

    def __init__(self, prefs: Optional[UserPreferences] = None) -> None:
        self._prefs = prefs

    def _get_prefs(self) -> UserPreferences:
        return self._prefs if self._prefs is not None else load_preferences()

    def resolve_by_toc(
        self,
        toc: Optional[DiscTOCInfo],
        *,
        disc_id: Optional[str] = None,
        mb_releases: Optional[Sequence[ReleaseOption]] = None,
        subcode: Optional[CdrdaoSubcodeMetadata] = None,
        cancel_event: Optional[threading.Event] = None,
        timeout: float = 10.0,
        mb_already_checked: bool = False,
    ) -> AggregatedMetadataResult:
        prefs = self._get_prefs()
        warnings: List[str] = []
        checked_providers: List[str] = []
        skipped_providers: Dict[str, str] = {}
        failed_providers: Dict[str, str] = {}
        secrets = prefs.configured_secrets()
        sub_catalog = subcode.catalog if subcode else None
        sub_isrcs = dict(subcode.track_isrcs) if subcode else {}
        expected_tracks = (toc.last_audio_track - toc.first_track + 1) if toc is not None else None

        logger.debug(
            "Beginning metadata lookup order=%s (toc=%s, disc_id=%s, has_subcode=%s, pre_mb=%d)",
            prefs.metadata_providers,
            toc is not None,
            disc_id,
            bool(subcode and subcode.has_meaningful_data),
            len(mb_releases or ()),
        )

        existing_mb = list(mb_releases or ())
        if existing_mb:
            merged = [_merge_subcode_into_release(r, subcode) for r in existing_mb]
            checked_providers.append("musicbrainz")
            logger.info(
                "musicbrainz pre-populated %d release candidate(s); skipping fallback providers.",
                len(merged),
            )
            return AggregatedMetadataResult(
                releases=merged,
                source_provider=merged[0].source_provider,
                subcode_catalog=sub_catalog,
                subcode_isrcs=sub_isrcs,
                warnings=warnings,
                checked_providers=checked_providers,
                skipped_providers=skipped_providers,
                failed_providers=failed_providers,
            )

        mb_unavailable = False
        for pid in prefs.metadata_providers:
            if cancel_event and cancel_event.is_set():
                logger.debug("Metadata lookup cancelled before evaluating provider '%s'.", pid)
                break
            if pid == "acoustid":
                reason = "Requires post-rip audio fingerprinting"
                skipped_providers[pid] = reason
                logger.debug("Skipping AcoustID: %s.", reason)
                continue

            res: Optional[ProviderLookupResult] = None
            if pid == "musicbrainz":
                if mb_already_checked:
                    checked_providers.append("musicbrainz")
                    logger.debug(
                        "Skipping redundant MusicBrainz TOC query (already checked during disc inspection)."
                    )
                    continue
                if toc is None:
                    reason = "No valid TOC available"
                    skipped_providers[pid] = reason
                    logger.debug("Skipping musicbrainz: %s.", reason)
                    continue
                checked_providers.append("musicbrainz")
                logger.debug("Querying MusicBrainz by TOC (disc_id=%s)...", disc_id)
                res = MusicBrainzProvider().fetch_by_toc(
                    toc,
                    disc_id=disc_id,
                    timeout=timeout,
                    cancel_event=cancel_event,
                )
                if res.unavailable:
                    mb_unavailable = True
            elif pid == "discogs":
                discogs = DiscogsProvider(api_token=prefs.discogs_token)
                if not discogs.is_configured():
                    reason = "API token not configured"
                    skipped_providers[pid] = reason
                    logger.debug(
                        "Skipping Discogs: API token not configured in user preferences (has_token=%s).",
                        bool(prefs.discogs_token),
                    )
                    continue
                sub_cat_no = subcode.disc_id_text if subcode else None
                sub_artist = (subcode.artist or "").strip() if subcode else ""
                sub_title = (subcode.title or "").strip() if subcode else ""
                has_artist_title = bool(
                    sub_artist
                    and sub_title
                    and sub_artist.lower() not in ("unknown artist", "various", "various artists")
                    and sub_title.lower() != "unknown album"
                )
                has_discogs_id = bool(sub_catalog or sub_cat_no or has_artist_title)
                if not has_discogs_id:
                    reason = "Disc subcode contains no barcode, catalog number, or CD-TEXT artist/title"
                    skipped_providers[pid] = reason
                    logger.debug("Skipping Discogs: %s.", reason)
                    continue
                checked_providers.append("discogs")
                logger.debug(
                    "Querying Discogs (has_barcode=%s, has_cat_no=%s, has_artist_title=%s)...",
                    bool(sub_catalog),
                    bool(sub_cat_no),
                    has_artist_title,
                )
                search_res = discogs.fetch_by_barcode(
                    sub_catalog or "",
                    cat_no=sub_cat_no,
                    artist=sub_artist or None,
                    title=sub_title or None,
                    timeout=timeout,
                    cancel_event=cancel_event,
                )
                if search_res.releases:
                    hydr: List[ReleaseOption] = []
                    for cand in search_res.releases[:3]:
                        if not cand.external_id:
                            continue
                        det_res = discogs.fetch_by_release_id(
                            cand.external_id,
                            expected_tracks=expected_tracks,
                            timeout=timeout,
                            cancel_event=cancel_event,
                        )
                        if det_res.releases and _matches_expected_tracks(det_res.releases[0], expected_tracks):
                            hydr.append(det_res.releases[0])
                    res = ProviderLookupResult(
                        provider_id="discogs",
                        releases=hydr,
                        success=bool(hydr),
                        unavailable=search_res.unavailable,
                        rate_limited=search_res.rate_limited,
                        error_message=search_res.error_message,
                        warnings=list(search_res.warnings),
                    )
                else:
                    res = search_res
            elif pid == "cdtext":
                if subcode is None:
                    reason = "Subcode scan did not produce data"
                    skipped_providers[pid] = reason
                    logger.debug("Skipping CD-TEXT: %s.", reason)
                    continue
                if not subcode.has_meaningful_data:
                    reason = "Subcode data contains no valid CD-TEXT tags"
                    skipped_providers[pid] = reason
                    logger.debug("Skipping CD-TEXT: %s.", reason)
                    continue
                checked_providers.append("cdtext")
                logger.debug("Evaluating offline CD-TEXT subcode metadata...")
                res = CDTextProvider(subcode).from_subcode(subcode, toc=toc)
            else:
                reason = f"Unsupported pre-rip provider '{pid}'"
                skipped_providers[pid] = reason
                logger.debug("Skipping unsupported metadata provider '%s'.", pid)
                continue

            if res is None:
                continue
            for warn in res.warnings:
                warnings.append(redact_secrets(warn, secrets))
            if res.unavailable or res.rate_limited or (not res.success and res.error_message):
                raw_err = res.error_message or ("Rate limited" if res.rate_limited else "Provider unavailable")
                safe_err = redact_secrets(raw_err, secrets)
                failed_providers[pid] = safe_err
                logger.warning("%s lookup failed: %s", pid, safe_err)

            if res.releases:
                valid = [
                    _merge_subcode_into_release(
                        r.model_copy(update={"title": clean_album_title(r.title, disambiguation=r.disambiguation)}),
                        subcode,
                    )
                    for r in res.releases
                    if _matches_expected_tracks(r, expected_tracks)
                ]
                if len(valid) < len(res.releases):
                    logger.debug(
                        "%s returned %d candidate(s), %d matched expected track count (%s).",
                        pid,
                        len(res.releases),
                        len(valid),
                        expected_tracks,
                    )
                if valid:
                    logger.info("%s returned %d release candidate(s).", pid, len(valid))
                    return AggregatedMetadataResult(
                        releases=valid,
                        source_provider=pid,
                        subcode_catalog=sub_catalog,
                        subcode_isrcs=sub_isrcs,
                        mb_unavailable=mb_unavailable,
                        warnings=warnings,
                        checked_providers=checked_providers,
                        skipped_providers=skipped_providers,
                        failed_providers=failed_providers,
                    )
                logger.info("%s returned 0 matching release candidate(s) (track count mismatch).", pid)
            else:
                logger.info("%s returned 0 release candidate(s).", pid)

        logger.debug(
            "Metadata lookup finished with no matches (checked=%s, skipped=%s, failed=%s).",
            checked_providers,
            skipped_providers,
            failed_providers,
        )
        return AggregatedMetadataResult(
            releases=[],
            source_provider=None,
            subcode_catalog=sub_catalog,
            subcode_isrcs=sub_isrcs,
            mb_unavailable=mb_unavailable,
            warnings=warnings,
            checked_providers=checked_providers,
            skipped_providers=skipped_providers,
            failed_providers=failed_providers,
        )

    def resolve_by_barcode(
        self,
        query: str,
        *,
        expected_tracks: Optional[int] = None,
        occupied_disc_numbers: Optional[Collection[int]] = None,
        cancel_event: Optional[threading.Event] = None,
        timeout: float = 10.0,
    ) -> AggregatedMetadataResult:
        """Resolves release metadata by user-entered barcode (UPC/EAN) or catalog number."""
        raw_query = (query or "").strip()
        if not raw_query:
            return AggregatedMetadataResult(warnings=["Empty barcode or catalog number."])

        prefs = self._get_prefs()
        warnings: List[str] = []
        checked_providers: List[str] = []
        skipped_providers: Dict[str, str] = {}
        failed_providers: Dict[str, str] = {}
        fallback_releases: List[ReleaseOption] = []
        fallback_provider: Optional[str] = None
        secrets = prefs.configured_secrets()
        mb_unavailable = False

        explicit_dg_id = extract_discogs_release_id(raw_query)
        if explicit_dg_id:
            logger.info("Identified direct Discogs release query (id=%s).", explicit_dg_id)
            discogs = DiscogsProvider(api_token=prefs.discogs_token)
            if not discogs.is_configured():
                return AggregatedMetadataResult(
                    skipped_providers={"discogs": "API token not configured"},
                    warnings=["Discogs API token required for Discogs Release ID lookup."],
                )
            checked_providers.append("discogs")
            det_res = discogs.fetch_by_release_id(
                explicit_dg_id,
                expected_tracks=expected_tracks,
                timeout=timeout,
                cancel_event=cancel_event,
            )
            for warn in det_res.warnings:
                warnings.append(redact_secrets(warn, secrets))
            if det_res.unavailable or det_res.rate_limited or (not det_res.success and det_res.error_message):
                raw_err = det_res.error_message or ("Rate limited" if det_res.rate_limited else "Provider unavailable")
                safe_err = redact_secrets(raw_err, secrets)
                failed_providers["discogs"] = safe_err
                logger.warning("discogs release ID lookup failed (id=%s): %s", explicit_dg_id, safe_err)
            if det_res.releases:
                r = _apply_context_disc_slot(
                    det_res.releases[0],
                    occupied_disc_numbers,
                    provider_id="discogs",
                )
                cleaned = r.model_copy(
                    update={"title": clean_album_title(r.title, disambiguation=r.disambiguation)}
                )
                return AggregatedMetadataResult(
                    releases=[cleaned],
                    source_provider="discogs",
                    warnings=warnings,
                    checked_providers=checked_providers,
                    skipped_providers=skipped_providers,
                    failed_providers=failed_providers,
                )
            return AggregatedMetadataResult(
                releases=[],
                source_provider=None,
                warnings=warnings,
                checked_providers=checked_providers,
                skipped_providers=skipped_providers,
                failed_providers=failed_providers,
            )

        digits = re.sub(r"\D+", "", raw_query)
        is_barcode = bool(len(digits) >= 6 and re.fullmatch(r"[\d\s-]+", raw_query))

        logger.debug(
            "Beginning barcode/catalog lookup order=%s (is_barcode=%s, expected_tracks=%s)",
            prefs.metadata_providers,
            is_barcode,
            expected_tracks,
        )

        for pid in prefs.metadata_providers:
            if cancel_event and cancel_event.is_set():
                logger.debug("Barcode lookup cancelled before evaluating provider '%s'.", pid)
                break

            if pid == "musicbrainz":
                if not is_barcode:
                    reason = "Catalog number search requires Discogs"
                    skipped_providers[pid] = reason
                    logger.debug("Skipping MusicBrainz: %s.", reason)
                    continue
                checked_providers.append("musicbrainz")
                mb = MusicBrainzProvider()
                logger.debug("Querying MusicBrainz by barcode...")
                res = mb.fetch_by_barcode(digits, timeout=timeout, cancel_event=cancel_event)
                if (
                    not res.releases
                    and not res.unavailable
                    and not res.rate_limited
                    and len(digits) == 13
                    and digits.startswith("0")
                    and not (cancel_event and cancel_event.is_set())
                ):
                    logger.debug("Retrying MusicBrainz barcode lookup with 12-digit UPC...")
                    res = mb.fetch_by_barcode(digits[1:], timeout=timeout, cancel_event=cancel_event)
                for warn in res.warnings:
                    warnings.append(redact_secrets(warn, secrets))
                if res.unavailable:
                    mb_unavailable = True
                if res.unavailable or res.rate_limited or (not res.success and res.error_message):
                    safe_err = redact_secrets(res.error_message or "Provider unavailable", secrets)
                    failed_providers[pid] = safe_err
                    logger.warning("%s barcode lookup failed: %s", pid, safe_err)
                if res.releases:
                    hydrated: List[ReleaseOption] = []
                    for cand in res.releases[:3]:
                        if cancel_event and cancel_event.is_set():
                            break
                        if cand.mbid and _MBID_RE.fullmatch(cand.mbid.strip()) and not cand.tracks:
                            det = mb.fetch_by_release_id(
                                cand.mbid,
                                expected_tracks=expected_tracks,
                                timeout=timeout,
                                cancel_event=cancel_event,
                            )
                            chosen_rel = det.releases[0] if det.releases else cand
                            if not chosen_rel.tracks:
                                logger.debug(
                                    "MusicBrainz barcode candidate %s hydrated with 0 tracks (err=%s).",
                                    cand.mbid,
                                    det.error_message,
                                )
                        else:
                            chosen_rel = cand
                        slotted = _apply_context_disc_slot(
                            chosen_rel,
                            occupied_disc_numbers,
                            provider_id="musicbrainz",
                        )
                        hydrated.append(
                            slotted.model_copy(
                                update={"title": clean_album_title(slotted.title, disambiguation=slotted.disambiguation)}
                            )
                        )
                    matched = [r for r in hydrated if _matches_expected_tracks(r, expected_tracks)]
                    if matched:
                        logger.info("musicbrainz barcode lookup returned %d matching candidate(s).", len(matched))
                        return AggregatedMetadataResult(
                            releases=matched,
                            source_provider="musicbrainz",
                            mb_unavailable=mb_unavailable,
                            warnings=warnings,
                            checked_providers=checked_providers,
                            skipped_providers=skipped_providers,
                            failed_providers=failed_providers,
                        )
                    if hydrated and not fallback_releases:
                        fallback_releases = hydrated
                        fallback_provider = "musicbrainz"
                    logger.info(
                        "musicbrainz barcode lookup returned %d candidate(s), none matched expected_tracks=%s.",
                        len(hydrated),
                        expected_tracks,
                    )
                else:
                    logger.info("musicbrainz barcode lookup returned 0 candidate(s).")
            elif pid == "discogs":
                discogs = DiscogsProvider(api_token=prefs.discogs_token)
                if not discogs.is_configured():
                    reason = "API token not configured"
                    skipped_providers[pid] = reason
                    logger.debug(
                        "Skipping Discogs: API token not configured in user preferences (has_token=%s).",
                        bool(prefs.discogs_token),
                    )
                    continue
                checked_providers.append("discogs")
                logger.debug("Querying Discogs by %s...", "barcode" if is_barcode else "catalog number")
                search_res = discogs.fetch_by_barcode(
                    digits if is_barcode else "",
                    cat_no=None if is_barcode else raw_query,
                    timeout=timeout,
                    cancel_event=cancel_event,
                )
                for warn in search_res.warnings:
                    warnings.append(redact_secrets(warn, secrets))
                if search_res.unavailable or search_res.rate_limited or (not search_res.success and search_res.error_message):
                    safe_err = redact_secrets(search_res.error_message or "Provider unavailable", secrets)
                    failed_providers[pid] = safe_err
                    logger.warning("%s barcode lookup failed: %s", pid, safe_err)
                if search_res.releases:
                    hydrated = []
                    for cand in search_res.releases[:3]:
                        if cancel_event and cancel_event.is_set():
                            break
                        if not cand.external_id:
                            continue
                        det_res = discogs.fetch_by_release_id(
                            cand.external_id,
                            expected_tracks=expected_tracks,
                            timeout=timeout,
                            cancel_event=cancel_event,
                        )
                        if det_res.releases:
                            r = _apply_context_disc_slot(
                                det_res.releases[0],
                                occupied_disc_numbers,
                                provider_id="discogs",
                            )
                            hydrated.append(
                                r.model_copy(update={"title": clean_album_title(r.title, disambiguation=r.disambiguation)})
                            )
                    matched = [r for r in hydrated if _matches_expected_tracks(r, expected_tracks)]
                    if matched:
                        logger.info("discogs barcode lookup returned %d matching candidate(s).", len(matched))
                        return AggregatedMetadataResult(
                            releases=matched,
                            source_provider="discogs",
                            mb_unavailable=mb_unavailable,
                            warnings=warnings,
                            checked_providers=checked_providers,
                            skipped_providers=skipped_providers,
                            failed_providers=failed_providers,
                        )
                    if hydrated and not fallback_releases:
                        fallback_releases = hydrated
                        fallback_provider = "discogs"
                    logger.info(
                        "discogs barcode lookup returned %d candidate(s), none matched expected_tracks=%s.",
                        len(hydrated),
                        expected_tracks,
                    )
                else:
                    logger.info("discogs barcode lookup returned 0 candidate(s).")
            elif pid in ("cdtext", "acoustid"):
                skipped_providers[pid] = "Not applicable to barcode lookup"
            else:
                skipped_providers[pid] = f"Unsupported barcode provider '{pid}'"

        if fallback_releases:
            logger.info(
                "Returning %d non-exact track-count candidate(s) from %s.",
                len(fallback_releases),
                fallback_provider,
            )
            return AggregatedMetadataResult(
                releases=fallback_releases,
                source_provider=fallback_provider,
                mb_unavailable=mb_unavailable,
                warnings=warnings,
                checked_providers=checked_providers,
                skipped_providers=skipped_providers,
                failed_providers=failed_providers,
            )

        return AggregatedMetadataResult(
            releases=[],
            source_provider=None,
            mb_unavailable=mb_unavailable,
            warnings=warnings,
            checked_providers=checked_providers,
            skipped_providers=skipped_providers,
            failed_providers=failed_providers,
        )

    def enrich_release_details(
        self,
        release_id: str,
        *,
        source_provider: str = "musicbrainz",
        external_id: Optional[str] = None,
        barcode: Optional[str] = None,
        cat_no: Optional[str] = None,
        artist: Optional[str] = None,
        title: Optional[str] = None,
        expected_tracks: Optional[int] = None,
        disc_number: Optional[int] = None,
        disc_id: Optional[str] = None,
        timeout: float = 12.0,
        cancel_event: Optional[threading.Event] = None,
        mb_details_fn: Optional[Callable[..., ReleaseDetails]] = None,
    ) -> ReleaseDetails:
        prefs = self._get_prefs()
        clean_provider = (source_provider or "musicbrainz").strip().lower()
        target_ext = (external_id or "").strip()
        if not target_ext and ":" in (release_id or ""):
            prefix, rest = release_id.split(":", 1)
            if prefix in ("discogs", "cdtext"):
                clean_provider = prefix
                target_ext = rest.strip()

        if clean_provider == "discogs" and target_ext:
            discogs = DiscogsProvider(api_token=prefs.discogs_token)
            d_res = discogs.fetch_by_release_id(target_ext, timeout=timeout, cancel_event=cancel_event)
            if d_res.releases:
                rel = d_res.releases[0]
                return ReleaseDetails(
                    discogs_url=f"https://www.discogs.com/release/{target_ext}",
                    tracks=list(rel.tracks),
                    disc_number=rel.disc_number or disc_number,
                    total_discs=rel.total_discs,
                    artist=rel.artist,
                    title=rel.title,
                    source_provider="discogs",
                    label=rel.label,
                    cat_no=rel.cat_no,
                    barcode=rel.barcode,
                    matrix_info=rel.matrix_info,
                    discogs_release_id=target_ext,
                )
            return ReleaseDetails(source_provider="discogs", discogs_release_id=target_ext)

        if clean_provider != "musicbrainz":
            return ReleaseDetails(source_provider=clean_provider)

        if not release_id or not _MBID_RE.fullmatch(release_id.strip()):
            return ReleaseDetails(source_provider="musicbrainz")

        fn_mb = mb_details_fn or fetch_release_details
        details = fn_mb(
            release_id,
            barcode=barcode,
            artist=artist,
            title=title,
            expected_tracks=expected_tracks,
            disc_number=disc_number,
            disc_id=disc_id,
            timeout=timeout,
        )
        if not details.source_provider:
            details.source_provider = "musicbrainz"

        if not prefs.enable_discogs_enrichment or (cancel_event and cancel_event.is_set()):
            return details

        discogs_id = details.discogs_release_id
        if not discogs_id and details.discogs_url:
            m_rel = _RE_DISCOGS_REL_URL.search(details.discogs_url)
            if m_rel:
                discogs_id = m_rel.group(1)

        if discogs_id and prefs.discogs_token:
            discogs = DiscogsProvider(api_token=prefs.discogs_token)
            d_res = discogs.fetch_by_release_id(discogs_id, timeout=min(5.0, timeout), cancel_event=cancel_event)
            if d_res.releases:
                d_rel = d_res.releases[0]
                details.discogs_release_id = discogs_id
                details.label = details.label or d_rel.label
                details.cat_no = details.cat_no or d_rel.cat_no
                details.barcode = details.barcode or d_rel.barcode
                details.matrix_info = details.matrix_info or d_rel.matrix_info
                if d_rel.has_cover_art and not details.artwork_url:
                    from whipit.metadata.cache import read_cached_json
                    cached = read_cached_json("discogs_release", discogs_id)
                    if isinstance(cached, dict):
                        details.artwork_url = extract_discogs_artwork_url(cached)
        elif not discogs_id and prefs.discogs_token and (details.barcode or barcode or details.cat_no or cat_no):
            discogs = DiscogsProvider(api_token=prefs.discogs_token)
            s_res = discogs.fetch_by_barcode(
                details.barcode or barcode or "",
                cat_no=details.cat_no or cat_no,
                artist=details.artist or artist,
                title=details.title or title,
                timeout=min(5.0, timeout),
                cancel_event=cancel_event,
            )
            if s_res.releases and s_res.releases[0].external_id:
                cand_id = s_res.releases[0].external_id
                eff_expected = expected_tracks or (len(details.tracks) if details.tracks else None)
                d_res = discogs.fetch_by_release_id(
                    cand_id,
                    expected_tracks=eff_expected,
                    timeout=min(5.0, timeout),
                    cancel_event=cancel_event,
                )
                if d_res.releases and _matches_expected_tracks(d_res.releases[0], eff_expected):
                    d_rel = d_res.releases[0]
                    details.discogs_release_id = cand_id
                    details.discogs_url = f"https://www.discogs.com/release/{cand_id}"
                    details.label = details.label or d_rel.label
                    details.cat_no = details.cat_no or d_rel.cat_no
                    details.barcode = details.barcode or d_rel.barcode
                    details.matrix_info = details.matrix_info or d_rel.matrix_info
                    details.source_provider = "musicbrainz+discogs"

        return details

    def resolve_post_rip_acoustid(
        self,
        flac_files: Sequence[Path],
        current_metadata: AlbumMetadata,
        *,
        cancel_event: Optional[threading.Event] = None,
        timeout: float = 20.0,
    ) -> Optional[AlbumMetadata]:
        """Attempts post-rip AcoustID audio fingerprinting when no pre-rip metadata matched."""
        prefs = self._get_prefs()
        if not prefs.enable_acoustid_fallback:
            return None
        if current_metadata.musicbrainz_id or (
            current_metadata.source_provider not in (None, "acoustid")
            and current_metadata.artist != "Unknown Artist"
        ):
            return None

        provider = AcoustIDProvider(api_key=prefs.acoustid_api_key)
        if not provider.is_configured():
            return None

        res = provider.fetch_by_audio(flac_files, timeout=timeout, cancel_event=cancel_event)
        if not res.releases:
            return None

        rel = res.releases[0]
        clean_art = rel.artist.strip() or "Unknown Artist"
        clean_alb = clean_album_title(rel.title) or "Unknown Album"
        mbid = rel.mbid if _MBID_RE.fullmatch(rel.mbid or "") else None

        custom_titles = dict(current_metadata.custom_track_titles)
        custom_artists = dict(current_metadata.custom_track_artists)
        merged_isrcs = dict(current_metadata.track_isrcs)
        for tr in rel.tracks:
            if tr.title and tr.number not in custom_titles:
                custom_titles[tr.number] = tr.title
            if tr.artist and tr.number not in custom_artists:
                custom_artists[tr.number] = tr.artist
            if tr.isrc:
                merged_isrcs.setdefault(tr.number, tr.isrc)

        return current_metadata.model_copy(
            update={
                "artist": clean_art,
                "album": clean_alb,
                "album_stem": format_album_stem(clean_art, clean_alb),
                "musicbrainz_id": mbid,
                "musicbrainz_url": f"https://musicbrainz.org/release/{mbid}" if mbid else None,
                "year": current_metadata.year or rel.year,
                "country": current_metadata.country or rel.country,
                "cat_no": current_metadata.cat_no or rel.cat_no,
                "barcode": current_metadata.barcode or rel.barcode,
                "label": current_metadata.label or rel.label,
                "source_provider": "acoustid",
                "custom_track_titles": custom_titles,
                "custom_track_artists": custom_artists,
                "track_isrcs": merged_isrcs,
            }
        )
