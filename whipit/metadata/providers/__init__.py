from __future__ import annotations

from .acoustid_provider import AcoustIDProvider
from .cdtext_provider import CDTextProvider
from .discogs_provider import DiscogsProvider, extract_discogs_artwork_url, extract_discogs_release_id
from .musicbrainz_provider import MusicBrainzProvider

__all__ = [
    "AcoustIDProvider",
    "CDTextProvider",
    "DiscogsProvider",
    "MusicBrainzProvider",
    "extract_discogs_artwork_url",
    "extract_discogs_release_id",
]
