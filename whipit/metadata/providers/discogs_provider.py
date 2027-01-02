from __future__ import annotations

import json
import logging
import re
import threading
from typing import Any, Dict, FrozenSet, List, Optional, Tuple
import urllib.error
import urllib.parse

from whipit import __version__
from whipit.metadata.base import (
    BaseMetadataProvider,
    ProviderCapability,
    ProviderLookupResult,
    ProviderRateLimiter,
    redact_secrets,
)
from whipit.metadata.cache import read_cached_json, write_cached_json
from whipit.models import ReleaseOption, TrackInfo
from whipit.net import fetch_bounded

logger = logging.getLogger(__name__)
_DISCOGS_SUFFIXES = ("discogs.com",)
_RE_DISCOGS_ID = re.compile(r"^\d{1,12}$")
_RE_DISCOGS_PREFIX = re.compile(r"^(?:discogs\s*:\s*|r)(\d{1,12})$", re.IGNORECASE)
_RE_DISCOGS_BRACKET = re.compile(r"^\[r(\d{1,12})\]$", re.IGNORECASE)
_RE_DISCOGS_URL_PATH = re.compile(r"^/(?:[^/]+/)?release/(\d{1,12})(?:[-/].*)?$", re.IGNORECASE)
_RE_ARTIST_NUM_SUFFIX = re.compile(r"\s+\(\d+\)$")
_RE_DISCOGS_DISC_POS = re.compile(r"^(?:CD|DISC)?\s*(\d+)[-.]\d+[A-Za-z]?$", re.IGNORECASE)
_DISCOGS_LIMITER = ProviderRateLimiter(1.05)


def _clean_discogs_artist(name: str) -> str:
    return _RE_ARTIST_NUM_SUFFIX.sub("", (name or "").strip()).strip()


def _join_discogs_artists(artists: Any) -> str:
    if not isinstance(artists, list) or not artists:
        return "Unknown Artist"
    parts: List[str] = []
    for idx, item in enumerate(artists):
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("anv") or item.get("name") or "").strip()
        clean = _clean_discogs_artist(raw_name)
        if not clean:
            continue
        parts.append(clean)
        join_str = str(item.get("join") or "").strip()
        if idx < len(artists) - 1:
            parts.append(f" {join_str} " if join_str and join_str != "," else (", " if join_str == "," else " "))
    joined = "".join(parts).strip()
    return joined or "Unknown Artist"


def extract_discogs_release_id(query: Optional[str]) -> Optional[str]:
    """Extracts a Discogs numeric release ID from a Discogs URL or explicit ID prefix."""
    clean = (query or "").strip()
    if not clean:
        return None

    m_pref = _RE_DISCOGS_PREFIX.fullmatch(clean) or _RE_DISCOGS_BRACKET.fullmatch(clean)
    if m_pref:
        return m_pref.group(1)

    if "discogs.com" in clean.lower():
        candidate = clean if clean.lower().startswith(("http://", "https://")) else f"https://{clean}"
        parsed = urllib.parse.urlsplit(candidate)
        host = (parsed.hostname or "").lower()
        if host == "discogs.com" or host.endswith(".discogs.com"):
            m_path = _RE_DISCOGS_URL_PATH.match(parsed.path or "")
            if m_path:
                return m_path.group(1)

    return None


def extract_discogs_artwork_url(release_payload: Dict[str, Any]) -> Optional[str]:
    images = release_payload.get("images")
    if not isinstance(images, list):
        return None
    primary = [img for img in images if isinstance(img, dict) and img.get("type") == "primary"]
    candidates = primary or [img for img in images if isinstance(img, dict)]
    for img in candidates:
        uri = str(img.get("uri") or "").strip()
        if uri.startswith("https://"):
            return uri
    return None


def _parse_discogs_release(
    payload: Dict[str, Any],
    *,
    expected_tracks: Optional[int] = None,
) -> Optional[ReleaseOption]:
    rid_raw = payload.get("id")
    if rid_raw is None:
        return None
    rid = str(rid_raw).strip()
    if not _RE_DISCOGS_ID.fullmatch(rid):
        return None

    artist = _join_discogs_artists(payload.get("artists"))
    title = str(payload.get("title") or "").strip() or "Unknown Album"
    country = str(payload.get("country") or "").strip() or None
    year_raw = payload.get("released") or payload.get("year")
    year = str(year_raw).strip() if year_raw not in (None, 0, "0", "") else None

    label: Optional[str] = None
    cat_no: Optional[str] = None
    for lbl in payload.get("labels") or []:
        if not isinstance(lbl, dict):
            continue
        if not label and lbl.get("name"):
            label = _clean_discogs_artist(str(lbl["name"])) or None
        if not cat_no and lbl.get("catno") and str(lbl["catno"]).strip().lower() != "none":
            cat_no = str(lbl["catno"]).strip() or None

    barcode: Optional[str] = None
    matrices: List[str] = []
    for ident in payload.get("identifiers") or []:
        if not isinstance(ident, dict):
            continue
        itype = str(ident.get("type") or "").strip().lower()
        ival = str(ident.get("value") or "").strip()
        if not ival:
            continue
        if itype == "barcode" and barcode is None:
            barcode = ival
        elif "matrix" in itype and len(matrices) < 4:
            matrices.append(ival)

    matrix_info = "; ".join(matrices) if matrices else None

    raw_tracks: List[Tuple[Optional[int], str, Optional[str], Optional[str]]] = []
    for tr in payload.get("tracklist") or []:
        if not isinstance(tr, dict):
            continue
        if str(tr.get("type_") or "track").lower() not in ("track", ""):
            continue
        pos_str = str(tr.get("position") or "").strip()
        m_disc = _RE_DISCOGS_DISC_POS.match(pos_str)
        disc_idx = int(m_disc.group(1)) if m_disc else None
        t_title = str(tr.get("title") or "").strip()
        dur = str(tr.get("duration") or "").strip() or None
        tr_artists = tr.get("artists")
        t_art = _join_discogs_artists(tr_artists) if isinstance(tr_artists, list) and tr_artists else None
        if t_art == artist:
            t_art = None
        raw_tracks.append((disc_idx, t_title, t_art, dur))

    disc_nums = sorted({d for d, _, _, _ in raw_tracks if d is not None})
    disc_number: Optional[int] = None
    total_discs: Optional[int] = len(disc_nums) if len(disc_nums) > 1 else None
    selected_raw = raw_tracks

    if len(disc_nums) > 1 and expected_tracks is not None:
        by_disc: Dict[int, List[Tuple[Optional[int], str, Optional[str], Optional[str]]]] = {}
        for entry in raw_tracks:
            if entry[0] is not None:
                by_disc.setdefault(entry[0], []).append(entry)
        for d_num in disc_nums:
            group = by_disc.get(d_num, [])
            if len(group) == expected_tracks:
                selected_raw = group
                disc_number = d_num
                break

    tracks: List[TrackInfo] = [
        TrackInfo(
            number=seq,
            title=t_title or f"Track {seq:02d}",
            artist=t_art,
            duration=dur,
        )
        for seq, (_, t_title, t_art, dur) in enumerate(selected_raw, 1)
    ]

    return ReleaseOption(
        mbid=f"discogs:{rid}",
        source_provider="discogs",
        external_id=rid,
        artist=artist,
        title=title,
        country=country,
        cat_no=cat_no,
        label=label,
        barcode=barcode,
        matrix_info=matrix_info,
        year=year,
        disc_number=disc_number,
        total_discs=total_discs,
        has_cover_art=extract_discogs_artwork_url(payload) is not None,
        tracks=tracks,
    )


def _parse_discogs_search_item(item: Dict[str, Any]) -> Optional[ReleaseOption]:
    rid_raw = item.get("id")
    if rid_raw is None:
        return None
    rid = str(rid_raw).strip()
    if not _RE_DISCOGS_ID.fullmatch(rid):
        return None

    raw_title = str(item.get("title") or "").strip()
    if " - " in raw_title:
        artist, title = raw_title.split(" - ", 1)
    else:
        artist, title = "Unknown Artist", raw_title or "Unknown Album"

    labels = item.get("label") if isinstance(item.get("label"), list) else []
    barcodes = item.get("barcode") if isinstance(item.get("barcode"), list) else []
    label = _clean_discogs_artist(str(labels[0])) if labels else None
    barcode = str(barcodes[0]).strip() if barcodes else None
    cat_no = str(item.get("catno") or "").strip() or None
    country = str(item.get("country") or "").strip() or None
    year_val = item.get("year")
    year = str(year_val).strip() if year_val not in (None, 0, "0", "") else None

    return ReleaseOption(
        mbid=f"discogs:{rid}",
        source_provider="discogs",
        external_id=rid,
        artist=artist.strip() or "Unknown Artist",
        title=title.strip() or "Unknown Album",
        country=country,
        cat_no=cat_no,
        label=label or None,
        barcode=barcode or None,
        year=year,
    )


class DiscogsProvider(BaseMetadataProvider):
    """Discogs REST API v2 metadata provider (token-gated search, optional-auth release lookup)."""

    def __init__(
        self,
        api_token: Optional[str] = None,
        rate_limiter: Optional[ProviderRateLimiter] = None,
    ) -> None:
        cleaned = (api_token or "").strip()
        self._api_token: Optional[str] = cleaned or None
        self._limiter = rate_limiter or _DISCOGS_LIMITER

    @property
    def provider_id(self) -> str:
        return "discogs"

    @property
    def display_name(self) -> str:
        return "Discogs"

    @property
    def capabilities(self) -> FrozenSet[ProviderCapability]:
        return frozenset(
            {
                ProviderCapability.BARCODE_LOOKUP,
                ProviderCapability.RELEASE_ID_LOOKUP,
                ProviderCapability.ARTWORK_LOOKUP,
            }
        )

    def is_configured(self) -> bool:
        return self._api_token is not None

    def _headers(self) -> Dict[str, str]:
        hdrs = {
            "User-Agent": f"WhipIt/{__version__} +https://github.com/mathewcallaghan/WhipIt",
            "Accept": "application/vnd.discogs.v2.discogs+json",
        }
        if self._api_token:
            hdrs["Authorization"] = f"Discogs token={self._api_token}"
        return hdrs

    def _get_json(
        self,
        url: str,
        *,
        timeout: float,
        cancel_event: Optional[threading.Event],
    ) -> Tuple[Optional[Dict[str, Any]], bool, bool, Optional[str]]:
        if not self._limiter.wait(cancel_event=cancel_event):
            return None, False, False, "Cancelled"
        eff_timeout = min(max(1.0, float(timeout)), 15.0)
        try:
            raw = fetch_bounded(
                url,
                headers=self._headers(),
                suffixes=_DISCOGS_SUFFIXES,
                max_bytes=2 * 1024 * 1024,
                timeout=eff_timeout,
            )
            return json.loads(raw.decode("utf-8")), False, False, None
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None, False, False, None
            if err.code in (401, 403):
                return None, True, False, f"Discogs authentication failed (HTTP {err.code})"
            if err.code == 429:
                return None, True, True, "Discogs rate limit exceeded (HTTP 429)"
            return None, True, False, f"HTTP {err.code}"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            msg = redact_secrets(str(exc), [self._api_token])
            return None, True, False, msg

    def _run_search(
        self,
        params: List[Tuple[str, str]],
        cache_key: str,
        *,
        mode: str,
        timeout: float,
        cancel_event: Optional[threading.Event],
    ) -> Tuple[List[ReleaseOption], bool, bool, Optional[str]]:
        cached = read_cached_json("discogs_search", cache_key)
        if isinstance(cached, dict):
            rels = [
                opt
                for item in (cached.get("results") or [])
                if isinstance(item, dict)
                for opt in [_parse_discogs_search_item(item)]
                if opt is not None
            ]
            if rels:
                logger.debug("Discogs %s search cache hit (key=%s, results=%d).", mode, cache_key, len(rels))
                return rels, False, False, None

        url = f"https://api.discogs.com/database/search?{urllib.parse.urlencode(params)}"
        logger.debug("Querying Discogs %s search (key=%s)...", mode, cache_key)
        data, unavail, rate_lim, err = self._get_json(url, timeout=timeout, cancel_event=cancel_event)
        if data is None:
            return [], unavail, rate_lim, err

        rels = [
            opt
            for item in (data.get("results") or [])
            if isinstance(item, dict)
            for opt in [_parse_discogs_search_item(item)]
            if opt is not None
        ]
        if rels:
            write_cached_json("discogs_search", cache_key, data)
        logger.debug("Discogs %s search returned %d candidate(s) (key=%s).", mode, len(rels), cache_key)
        return rels, False, False, None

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
        if not self.is_configured():
            return ProviderLookupResult(
                provider_id=self.provider_id,
                success=False,
                warnings=["Discogs API token not configured; search skipped."],
            )

        base_params: List[Tuple[str, str]] = [("type", "release"), ("format", "CD"), ("per_page", "10")]
        clean_artist = (artist or "").strip()
        if clean_artist.lower() in ("unknown artist", "various", "various artists"):
            clean_artist = ""
        clean_title = (title or "").strip()
        if clean_title.lower() == "unknown album":
            clean_title = ""
        clean_cat = (cat_no or "").strip()
        digits = re.sub(r"\D+", "", barcode or "")

        attempts: List[Tuple[str, List[Tuple[str, str]], str]] = []
        if len(digits) >= 6:
            attempts.append(("barcode", base_params + [("barcode", digits)], f"bc_{digits}"))
            if len(digits) == 13 and digits.startswith("0"):
                upc = digits[1:]
                attempts.append(("upc", base_params + [("barcode", upc)], f"bc_{upc}"))
        if clean_cat:
            cat_params = base_params + [("catno", clean_cat)]
            cat_key = f"cat_{re.sub(r'[^A-Za-z0-9._-]+', '_', clean_cat)[:32]}"
            if clean_artist:
                cat_params.append(("artist", clean_artist))
                cat_key = f"{cat_key}_a_{re.sub(r'[^A-Za-z0-9._-]+', '_', clean_artist)[:32]}"
            attempts.append(("catno", cat_params, cat_key))
        if clean_artist and clean_title:
            title_params = base_params + [("artist", clean_artist), ("release_title", clean_title)]
            safe_art = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_artist)[:32]
            safe_tit = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_title)[:40]
            attempts.append(("artist+title", title_params, f"at_{safe_art}_{safe_tit}"))

        if not attempts:
            return ProviderLookupResult(provider_id=self.provider_id, success=False)

        for mode, params, cache_key in attempts:
            if cancel_event and cancel_event.is_set():
                break
            rels, unavail, rate_lim, err = self._run_search(
                params,
                cache_key,
                mode=mode,
                timeout=timeout,
                cancel_event=cancel_event,
            )
            if rels:
                return ProviderLookupResult(provider_id=self.provider_id, releases=rels, success=True)
            if unavail or rate_lim or (err and err != "Cancelled"):
                return ProviderLookupResult(
                    provider_id=self.provider_id,
                    success=False,
                    unavailable=unavail,
                    rate_limited=rate_lim,
                    error_message=err,
                )

        return ProviderLookupResult(provider_id=self.provider_id, releases=[], success=False)

    def fetch_by_release_id(
        self,
        release_id: str,
        *,
        expected_tracks: Optional[int] = None,
        timeout: float = 10.0,
        cancel_event: Optional[threading.Event] = None,
    ) -> ProviderLookupResult:
        clean_id = (release_id or "").strip()
        if clean_id.startswith("discogs:"):
            clean_id = clean_id.split(":", 1)[1].strip()
        if not _RE_DISCOGS_ID.fullmatch(clean_id):
            return ProviderLookupResult(provider_id=self.provider_id, success=False, error_message="Invalid Discogs ID")

        cached = read_cached_json("discogs_release", clean_id)
        if isinstance(cached, dict):
            opt = _parse_discogs_release(cached, expected_tracks=expected_tracks)
            logger.debug("Discogs release cache hit (id=%s, matched=%s).", clean_id, opt is not None)
            return ProviderLookupResult(
                provider_id=self.provider_id,
                releases=[opt] if opt else [],
                success=opt is not None,
            )

        url = f"https://api.discogs.com/releases/{clean_id}"
        logger.debug("Querying Discogs release id=%s...", clean_id)
        data, unavail, rate_lim, err = self._get_json(url, timeout=timeout, cancel_event=cancel_event)
        if data is None:
            return ProviderLookupResult(
                provider_id=self.provider_id,
                success=False,
                unavailable=unavail,
                rate_limited=rate_lim,
                error_message=err,
            )

        write_cached_json("discogs_release", clean_id, data)
        opt = _parse_discogs_release(data, expected_tracks=expected_tracks)
        logger.debug(
            "Discogs release id=%s hydrated (tracks=%d, disc=%s/%s).",
            clean_id,
            len(opt.tracks) if opt else 0,
            opt.disc_number if opt else None,
            opt.total_discs if opt else None,
        )
        return ProviderLookupResult(
            provider_id=self.provider_id,
            releases=[opt] if opt else [],
            success=opt is not None,
        )
