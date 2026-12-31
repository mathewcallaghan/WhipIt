from __future__ import annotations

import json
import logging
import re
import threading
from typing import Any, Dict, FrozenSet, List, Optional, Tuple
import urllib.error
import urllib.parse

from whipit import __version__
from whipit.metadata.base import BaseMetadataProvider, ProviderCapability, ProviderLookupResult, ProviderRateLimiter
from whipit.metadata.cache import read_cached_json, write_cached_json
from whipit.metadata.discid import compute_mb_discid
from whipit.models import DiscTOCInfo, ReleaseOption, TrackInfo
from whipit.net import fetch_bounded

logger = logging.getLogger(__name__)
_MB_SUFFIXES = ("musicbrainz.org",)
_RE_MBID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_MB_LIMITER = ProviderRateLimiter(1.1)


def _format_ms(ms_val: Any) -> Optional[str]:
    try:
        secs = int(ms_val) // 1000
    except (TypeError, ValueError):
        return None
    if secs <= 0:
        return None
    m, s = divmod(secs, 60)
    h, m = divmod(m, 60)
    return f"{m:02d}:{s:02d}" if h == 0 else f"{h}:{m:02d}:{s:02d}"


def _join_artist_credits(credits: Any) -> Optional[str]:
    if not isinstance(credits, list) or not credits:
        return None
    joined = "".join(
        f"{c.get('name', '')}{c.get('joinphrase', '')}"
        for c in credits
        if isinstance(c, dict)
    ).strip()
    return joined or None


def _select_medium(
    media_list: Any,
    *,
    disc_id: Optional[str] = None,
    expected_tracks: Optional[int] = None,
) -> Tuple_Opt_Medium:
    if not isinstance(media_list, list) or not media_list:
        return None
    if disc_id:
        for med in media_list:
            if not isinstance(med, dict):
                continue
            for d in med.get("discs") or []:
                if isinstance(d, dict) and d.get("id") == disc_id:
                    return med
    if expected_tracks:
        for med in media_list:
            if not isinstance(med, dict):
                continue
            tr_list = med.get("tracks") or med.get("track") or []
            if len(tr_list) == expected_tracks or med.get("track-count") == expected_tracks:
                return med
    first = media_list[0]
    return first if isinstance(first, dict) else None


Tuple_Opt_Medium = Optional[Dict[str, Any]]


def _parse_tracks_from_medium(medium: Optional[Dict[str, Any]]) -> List[TrackInfo]:
    if not medium:
        return []
    raw_tracks = medium.get("tracks") or medium.get("track") or []
    if not isinstance(raw_tracks, list):
        return []
    out: List[TrackInfo] = []
    for idx, tr in enumerate(raw_tracks, 1):
        if not isinstance(tr, dict):
            continue
        pos = tr.get("position", tr.get("number", idx))
        try:
            t_num = int(pos)
        except (TypeError, ValueError):
            t_num = idx
        rec = tr.get("recording") if isinstance(tr.get("recording"), dict) else {}
        t_title = (tr.get("title") or rec.get("title") or f"Track {t_num}").strip()
        tr_art = _join_artist_credits(tr.get("artist-credit") or rec.get("artist-credit"))
        dur = _format_ms(tr.get("length") or rec.get("length"))
        isrcs = rec.get("isrcs") if isinstance(rec.get("isrcs"), list) else []
        isrc = str(isrcs[0]).strip().upper() if isrcs else None
        out.append(TrackInfo(number=t_num, title=t_title, artist=tr_art, duration=dur, isrc=isrc))
    return out


def _parse_release_dict(
    rel: Dict[str, Any],
    *,
    disc_id: Optional[str] = None,
    expected_tracks: Optional[int] = None,
) -> Optional[ReleaseOption]:
    mbid = str(rel.get("id") or "").strip().lower()
    if not _RE_MBID.fullmatch(mbid):
        return None
    artist = _join_artist_credits(rel.get("artist-credit")) or "Unknown Artist"
    title = str(rel.get("title") or "").strip() or "Unknown Album"
    cat_no: Optional[str] = None
    label: Optional[str] = None
    for li in rel.get("label-info") or []:
        if not isinstance(li, dict):
            continue
        if not cat_no and li.get("catalog-number"):
            cat_no = str(li["catalog-number"]).strip() or None
        lbl_obj = li.get("label")
        if not label and isinstance(lbl_obj, dict) and lbl_obj.get("name"):
            label = str(lbl_obj["name"]).strip() or None

    media = rel.get("media") if isinstance(rel.get("media"), list) else []
    tot_discs = rel.get("media-count") or (len(media) if media else None)
    medium = _select_medium(media, disc_id=disc_id, expected_tracks=expected_tracks)
    disc_no = medium.get("position") if isinstance(medium, dict) else None
    tracks = _parse_tracks_from_medium(medium)

    caa = rel.get("cover-art-archive") if isinstance(rel.get("cover-art-archive"), dict) else {}
    has_art = bool(caa.get("artwork") or caa.get("front"))
    disam = str(rel.get("disambiguation") or "").strip() or None
    date = str(rel.get("date") or "").strip() or None
    country = str(rel.get("country") or "").strip() or None
    barcode = str(rel.get("barcode") or "").strip() or None

    return ReleaseOption(
        mbid=mbid,
        source_provider="musicbrainz",
        external_id=mbid,
        artist=artist,
        title=title,
        country=country,
        cat_no=cat_no,
        label=label,
        barcode=barcode,
        year=date,
        has_cover_art=has_art,
        disc_number=int(disc_no) if isinstance(disc_no, int) else None,
        total_discs=int(tot_discs) if isinstance(tot_discs, int) else None,
        disambiguation=disam,
        tracks=tracks,
    )


class MusicBrainzProvider(BaseMetadataProvider):
    """MusicBrainz WS/2 metadata provider with rate-limiting and bounded caching."""

    def __init__(self, rate_limiter: Optional[ProviderRateLimiter] = None) -> None:
        self._limiter = rate_limiter or _MB_LIMITER

    @property
    def provider_id(self) -> str:
        return "musicbrainz"

    @property
    def display_name(self) -> str:
        return "MusicBrainz"

    @property
    def capabilities(self) -> FrozenSet[ProviderCapability]:
        return frozenset(
            {
                ProviderCapability.TOC_LOOKUP,
                ProviderCapability.BARCODE_LOOKUP,
                ProviderCapability.RELEASE_ID_LOOKUP,
                ProviderCapability.ARTWORK_LOOKUP,
            }
        )

    def _headers(self) -> Dict[str, str]:
        return {
            "User-Agent": f"WhipIt/{__version__} (https://github.com/mathewcallaghan/WhipIt)",
            "Accept": "application/json",
        }

    def _get_json(
        self,
        url: str,
        *,
        timeout: float,
        cancel_event: Optional[threading.Event],
    ) -> Tuple[Optional[Dict[str, Any]], bool, bool, Optional[str]]:
        """Returns (payload, unavailable, rate_limited, error_message)."""
        eff_timeout = min(max(1.0, float(timeout)), 15.0)
        for attempt in range(2):
            if not self._limiter.wait(cancel_event=cancel_event):
                return None, False, False, "Cancelled"
            try:
                raw = fetch_bounded(
                    url,
                    headers=self._headers(),
                    suffixes=_MB_SUFFIXES,
                    max_bytes=4 * 1024 * 1024,
                    timeout=eff_timeout,
                )
                return json.loads(raw.decode("utf-8")), False, False, None
            except urllib.error.HTTPError as err:
                if err.code == 404:
                    return None, False, False, None
                if err.code in (429, 502, 503, 504):
                    if attempt == 0 and not (cancel_event and cancel_event.is_set()):
                        if cancel_event is not None:
                            cancel_event.wait(timeout=1.2)
                        else:
                            import time
                            time.sleep(1.2)
                        continue
                    return None, True, err.code == 429, f"HTTP {err.code}"
                return None, True, False, f"HTTP {err.code}"
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                return None, True, False, str(exc)
        return None, True, False, "MusicBrainz lookup failed"

    def fetch_by_toc(
        self,
        toc: DiscTOCInfo,
        *,
        disc_id: Optional[str] = None,
        timeout: float = 10.0,
        cancel_event: Optional[threading.Event] = None,
    ) -> ProviderLookupResult:
        eff_disc_id = (disc_id or compute_mb_discid(toc)).strip()
        expected_tracks = toc.last_audio_track - toc.first_track + 1

        cached = read_cached_json("mb_discid", eff_disc_id)
        if isinstance(cached, dict):
            rels = [
                opt
                for r in (cached.get("releases") or [])
                if isinstance(r, dict)
                for opt in [_parse_release_dict(r, disc_id=eff_disc_id, expected_tracks=expected_tracks)]
                if opt is not None
            ]
            return ProviderLookupResult(provider_id=self.provider_id, releases=rels, success=bool(rels))

        url = (
            f"https://musicbrainz.org/ws/2/discid/{urllib.parse.quote(eff_disc_id, safe='')}"
            "?inc=recordings+artist-credits+labels+release-groups&fmt=json"
        )
        data, unavail, rate_lim, err = self._get_json(url, timeout=timeout, cancel_event=cancel_event)
        if data is None:
            return ProviderLookupResult(
                provider_id=self.provider_id,
                success=False,
                unavailable=unavail,
                rate_limited=rate_lim,
                error_message=err,
            )

        write_cached_json("mb_discid", eff_disc_id, data)
        rels = [
            opt
            for r in (data.get("releases") or [])
            if isinstance(r, dict)
            for opt in [_parse_release_dict(r, disc_id=eff_disc_id, expected_tracks=expected_tracks)]
            if opt is not None
        ]
        return ProviderLookupResult(provider_id=self.provider_id, releases=rels, success=bool(rels))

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
        digits = re.sub(r"\D+", "", barcode or "")
        if len(digits) < 6:
            return ProviderLookupResult(provider_id=self.provider_id, success=False)

        cached = read_cached_json("mb_barcode", digits)
        if isinstance(cached, dict):
            rels = [
                opt
                for r in (cached.get("releases") or [])
                if isinstance(r, dict)
                for opt in [_parse_release_dict(r)]
                if opt is not None
            ]
            return ProviderLookupResult(provider_id=self.provider_id, releases=rels, success=bool(rels))

        q = urllib.parse.quote(f"barcode:{digits}", safe="")
        url = f"https://musicbrainz.org/ws/2/release/?query={q}&fmt=json&limit=10"
        data, unavail, rate_lim, err = self._get_json(url, timeout=timeout, cancel_event=cancel_event)
        if data is None:
            return ProviderLookupResult(
                provider_id=self.provider_id,
                success=False,
                unavailable=unavail,
                rate_limited=rate_lim,
                error_message=err,
            )

        write_cached_json("mb_barcode", digits, data)
        rels = [
            opt
            for r in (data.get("releases") or [])
            if isinstance(r, dict)
            for opt in [_parse_release_dict(r)]
            if opt is not None
        ]
        return ProviderLookupResult(provider_id=self.provider_id, releases=rels, success=bool(rels))

    def fetch_by_release_id(
        self,
        release_id: str,
        *,
        expected_tracks: Optional[int] = None,
        timeout: float = 10.0,
        cancel_event: Optional[threading.Event] = None,
    ) -> ProviderLookupResult:
        clean_id = (release_id or "").strip().lower()
        if not _RE_MBID.fullmatch(clean_id):
            return ProviderLookupResult(provider_id=self.provider_id, success=False, error_message="Invalid MBID")

        cached = read_cached_json("mb_release", clean_id)
        if isinstance(cached, dict):
            opt = _parse_release_dict(cached, expected_tracks=expected_tracks)
            return ProviderLookupResult(
                provider_id=self.provider_id,
                releases=[opt] if opt else [],
                success=opt is not None,
            )

        url = (
            f"https://musicbrainz.org/ws/2/release/{clean_id}"
            "?inc=recordings+artist-credits+labels+url-rels+release-groups+discids+isrcs&fmt=json"
        )
        data, unavail, rate_lim, err = self._get_json(url, timeout=timeout, cancel_event=cancel_event)
        if data is None:
            return ProviderLookupResult(
                provider_id=self.provider_id,
                success=False,
                unavailable=unavail,
                rate_limited=rate_lim,
                error_message=err,
            )

        write_cached_json("mb_release", clean_id, data)
        opt = _parse_release_dict(data, expected_tracks=expected_tracks)
        return ProviderLookupResult(
            provider_id=self.provider_id,
            releases=[opt] if opt else [],
            success=opt is not None,
        )
