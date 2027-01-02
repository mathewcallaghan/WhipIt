"""Authoritative disc session state model for the WhipIt desktop GUI."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from whipit.models import AlbumMetadata, ReleaseOption, TrackInfo
from whipit.ripping.identify import DiscInspectionResult


@dataclass
class ActiveSession:
    # Physical drive
    device: Optional[str] = None
    hardware_id: Optional[str] = None
    is_disc_loaded: bool = False

    # Identification & Release metadata
    mbid: Optional[str] = None
    artist: str = "Unknown Artist"
    title: str = "Unknown Album"
    disc_number: Optional[int] = None
    total_discs: Optional[int] = None
    duration: Optional[str] = None
    barcode: Optional[str] = None
    cat_no: Optional[str] = None
    country: Optional[str] = None
    year: Optional[str] = None
    genre: Optional[str] = None
    mb_release_overridden: bool = False
    auto_mb_release_overridden: bool = False
    disc_number_source: Optional[str] = None
    source_provider: Optional[str] = None
    external_id: Optional[str] = None
    label: Optional[str] = None
    matrix_info: Optional[str] = None
    discogs_release_id: Optional[str] = None
    track_isrcs: Dict[int, str] = field(default_factory=dict)

    # Track listing
    tracks: List[TrackInfo] = field(default_factory=list)
    matching_releases: List[ReleaseOption] = field(default_factory=list)

    # External database links
    mb_url: Optional[str] = None
    discogs_url: Optional[str] = None
    mb_lookup_url: Optional[str] = None

    # Cover artwork
    art_path: Optional[Path] = None
    art_is_user_selected: bool = False
    downloaded_art_path: Optional[Path] = None

    # Pre-emphasis flags
    has_pre_emphasis: bool = False
    pre_emphasis_tracks: List[int] = field(default_factory=list)
    pre_emphasis_source: Optional[str] = None
    pre_emphasis_ignored: bool = False

    @property
    def is_multi_disc(self) -> bool:
        return (self.disc_number is not None and self.disc_number > 1) or (
            self.total_discs is not None and self.total_discs > 1
        )

    @property
    def display_title(self) -> str:
        if self.artist == "Unknown Artist" and self.title == "Unknown Album":
            return "Ready to rip Audio CD"
        disc_suffix = f" (Disc {self.disc_number})" if self.is_multi_disc and self.disc_number else ""
        return f"{self.artist} — {self.title}{disc_suffix}"

    def set_from_inspection(self, result: DiscInspectionResult) -> None:
        self.mb_release_overridden = False
        self.auto_mb_release_overridden = False
        pe_tracks = list(getattr(result, "pre_emphasis_tracks", ()) or ())
        self.has_pre_emphasis = bool(getattr(result, "has_pre_emphasis", False) or pe_tracks)
        self.pre_emphasis_tracks = sorted({int(t) for t in pe_tracks if 1 <= int(t) <= 99})
        self.pre_emphasis_source = getattr(result, "pre_emphasis_source", None) if self.has_pre_emphasis else None
        self.pre_emphasis_ignored = False
        if result.success and (result.artist != "Unknown Artist" or result.mb_url):
            self.artist = result.artist
            self.title = result.title
            self.mbid = result.mbid
            self.mb_url = result.mb_url
            self.mb_lookup_url = result.mb_lookup_url
            self.discogs_url = result.discogs_url
            self.duration = result.duration
            self.barcode = result.barcode
            self.cat_no = result.cat_no
            self.disc_number = result.disc_number
            self.total_discs = result.total_discs
            prov = getattr(result, "source_provider", None)
            if self.disc_number is not None and self.mbid and prov in (None, "musicbrainz"):
                self.disc_number_source = "toc"
            else:
                self.disc_number_source = None
            self.source_provider = prov
            self.external_id = getattr(result, "external_id", None)
            self.label = getattr(result, "label", None)
            self.matrix_info = getattr(result, "matrix_info", None)
            self.discogs_release_id = getattr(result, "discogs_release_id", None)
            self.track_isrcs = dict(getattr(result, "track_isrcs", None) or {})
            self.tracks = list(result.tracks)
            self.matching_releases = list(result.matching_releases)
            if self.matching_releases and self.matching_releases[0].year:
                self.year = self.matching_releases[0].year
        else:
            self.artist = "Unknown Artist"
            err_low = (getattr(result, "error_message", None) or "").lower()
            is_mb_down = bool(getattr(result, "mb_unavailable", False))
            is_timeout = (not is_mb_down) and ("timeout" in err_low or "timed out" in err_low)
            if is_mb_down:
                self.title = f"Audio CD ({result.tracks_count or '?'} Tracks) — MusicBrainz Unavailable"
            elif is_timeout:
                self.title = f"Audio CD ({result.tracks_count or '?'} Tracks) — Inspection Timeout"
            else:
                self.title = f"Uncataloged Audio CD ({result.tracks_count or '?'} Tracks)"
            self.mbid = None
            self.mb_url = None
            self.discogs_url = None
            self.mb_lookup_url = result.mb_lookup_url
            self.disc_number = result.disc_number
            self.total_discs = result.total_discs
            self.disc_number_source = None
            self.year = None
            self.genre = None
            self.source_provider = None
            self.external_id = None
            self.label = None
            self.matrix_info = None
            self.discogs_release_id = None
            self.barcode = getattr(result, "barcode", None)
            self.track_isrcs = dict(getattr(result, "track_isrcs", None) or {})
            self.tracks.clear()
            self.matching_releases.clear()

    def select_release(
        self,
        release: ReleaseOption,
        disc_number_source: Optional[str] = None,
    ) -> None:
        self.mb_release_overridden = False
        self.auto_mb_release_overridden = False
        self.disc_number_source = disc_number_source
        self.artist = release.artist
        self.title = release.title
        prov = getattr(release, "source_provider", "musicbrainz") or "musicbrainz"
        self.source_provider = prov
        self.external_id = getattr(release, "external_id", None)
        self.label = getattr(release, "label", None) or self.label
        self.matrix_info = getattr(release, "matrix_info", None) or self.matrix_info
        if prov == "musicbrainz" and release.mbid:
            self.mbid = release.mbid
            self.mb_url = f"https://musicbrainz.org/release/{release.mbid}"
            self.discogs_release_id = None
            self.discogs_url = None
        else:
            self.mbid = None
            self.mb_url = None
            if prov == "discogs" and self.external_id:
                self.discogs_release_id = self.external_id
                self.discogs_url = f"https://www.discogs.com/release/{self.external_id}"
        self.barcode = release.barcode or self.barcode
        self.cat_no = release.cat_no
        self.country = release.country or self.country
        self.year = release.year or self.year
        self.duration = release.duration or self.duration
        self.disc_number = release.disc_number
        self.total_discs = release.total_discs
        if release.tracks:
            self.tracks = list(release.tracks)
            for tr in release.tracks:
                if getattr(tr, "isrc", None):
                    self.track_isrcs.setdefault(tr.number, tr.isrc)
        else:
            self.tracks.clear()

    def set_user_art(self, path: Path) -> None:
        self.art_path = path
        self.art_is_user_selected = True

    def set_downloaded_art(self, path: Path) -> None:
        self.downloaded_art_path = path
        if not self.art_is_user_selected:
            self.art_path = path

    def reset_art_to_original(self) -> None:
        self.art_is_user_selected = False
        self.art_path = self.downloaded_art_path

    def clear_art(self) -> None:
        if not self.art_is_user_selected:
            self.art_path = None
            self.downloaded_art_path = None

    def reset(self, keep_user_art: bool = False) -> None:
        self.mbid = None
        self.artist = "Unknown Artist"
        self.title = "Unknown Album"
        self.disc_number = None
        self.total_discs = None
        self.duration = None
        self.barcode = None
        self.cat_no = None
        self.country = None
        self.year = None
        self.genre = None
        self.tracks.clear()
        self.matching_releases.clear()
        self.mb_url = None
        self.discogs_url = None
        self.mb_lookup_url = None
        self.mb_release_overridden = False
        self.auto_mb_release_overridden = False
        self.disc_number_source = None
        self.source_provider = None
        self.external_id = None
        self.label = None
        self.matrix_info = None
        self.discogs_release_id = None
        self.track_isrcs.clear()
        self.has_pre_emphasis = False
        self.pre_emphasis_tracks.clear()
        self.pre_emphasis_source = None
        self.pre_emphasis_ignored = False
        if not keep_user_art:
            self.art_path = None
            self.art_is_user_selected = False
            self.downloaded_art_path = None

    def to_album_metadata(self) -> AlbumMetadata:
        from whipit.naming import format_album_stem

        clean_artist = re.sub(r"[\x00-\x1f\x7f]+", " ", self.artist or "").strip() or "Unknown Artist"
        clean_title = re.sub(r"[\x00-\x1f\x7f]+", " ", self.title or "").strip() or "Unknown Album"
        custom_titles = {tr.number: tr.title for tr in self.tracks if tr.title}
        custom_artists = {
            tr.number: tr.artist
            for tr in self.tracks
            if getattr(tr, "artist", None) and tr.artist.strip()
        }
        return AlbumMetadata(
            artist=clean_artist,
            album=clean_title,
            disc_number=self.disc_number,
            total_discs=self.total_discs,
            album_stem=format_album_stem(clean_artist, clean_title),
            musicbrainz_id=self.mbid,
            musicbrainz_url=self.mb_url,
            musicbrainz_lookup_url=self.mb_lookup_url,
            discogs_url=self.discogs_url,
            year=self.year,
            genre=self.genre,
            country=self.country,
            cat_no=self.cat_no,
            custom_track_titles=custom_titles,
            custom_track_artists=custom_artists,
            clear_musicbrainz_release_id=bool(self.mb_release_overridden or self.auto_mb_release_overridden),
            pre_emphasis_tracks=[] if self.pre_emphasis_ignored else list(self.pre_emphasis_tracks),
            pre_emphasis_ignored=bool(self.pre_emphasis_ignored),
            source_provider=self.source_provider,
            barcode=self.barcode,
            label=self.label,
            matrix_info=self.matrix_info,
            discogs_release_id=self.discogs_release_id,
            track_isrcs=dict(self.track_isrcs),
        )
