from __future__ import annotations

import json
from pathlib import Path
import stat
import urllib.error

import pytest

from whipit.metadata.base import ProviderCapability, ProviderRateLimiter
from whipit.metadata.cache import get_metadata_cache_dir, prune_metadata_cache, read_cached_json, write_cached_json
from whipit.metadata.discid import (
    compute_cddb_discid,
    compute_mb_discid,
    parse_cdrdao_subcode_metadata,
)
from whipit.metadata.providers import (
    CDTextProvider,
    DiscogsProvider,
    MusicBrainzProvider,
    extract_discogs_artwork_url,
)
from whipit.models import DiscTOCInfo


def test_compute_mb_and_cddb_discid_vectors() -> None:
    # Known cd-discid vector: 7c0b8b0b 11 150 23115 ... 198875 2957
    toc = DiscTOCInfo(
        first_track=1,
        last_audio_track=11,
        track_offsets=[150, 23115, 42165, 60015, 79512, 101560, 118757, 136605, 159492, 176067, 198875],
        leadout_offset=2957 * 75,
    )
    cddb_id, total_secs, offsets = compute_cddb_discid(toc)
    assert cddb_id == "7c0b8b0b"
    assert total_secs == 2957
    assert len(offsets) == 11

    mb_id = compute_mb_discid(toc)
    assert len(mb_id) == 28
    assert "+" not in mb_id and "/" not in mb_id


def test_parse_cdrdao_subcode_metadata_and_cdtext_provider(tmp_path: Path) -> None:
    toc_file = tmp_path / "disc.toc"
    toc_file.write_text(
        'CD_DA\n'
        'CATALOG "0724352110421"\n'
        'CD_TEXT {\n'
        '  LANGUAGE_MAP { 0 : EN }\n'
        '  LANGUAGE 0 {\n'
        '    TITLE "Mezzanine"\n'
        '    PERFORMER "Massive Attack"\n'
        '    DISC_ID "WBRCD4"\n'
        '  }\n'
        '}\n'
        'TRACK AUDIO\n'
        'ISRC "GBAYE9800123"\n'
        'CD_TEXT { LANGUAGE 0 { TITLE "Angel" PERFORMER "Massive Attack" } }\n'
        'FILE "data.wav" 0 06:19:00\n'
        'TRACK AUDIO\n'
        'ISRC "GBAYE9800124"\n'
        'CD_TEXT { LANGUAGE 0 { TITLE "Risingson" PERFORMER "Massive Attack & Guest" } }\n'
        'FILE "data.wav" 06:19:00 04:58:00\n'
        'TRACK MODE1_RAW\n'
        'FILE "data.bin" 0 01:00:00\n',
        encoding="utf-8",
    )
    sub = parse_cdrdao_subcode_metadata(toc_file)
    assert sub.has_meaningful_data is True
    assert sub.catalog == "0724352110421"
    assert sub.artist == "Massive Attack"
    assert sub.title == "Mezzanine"
    assert sub.track_titles == {1: "Angel", 2: "Risingson"}
    assert sub.track_isrcs == {1: "GBAYE9800123", 2: "GBAYE9800124"}

    toc = DiscTOCInfo(first_track=1, last_audio_track=2, track_offsets=[150, 28575], leadout_offset=50925)
    res = CDTextProvider(sub).fetch_by_toc(toc)
    assert res.success is True
    rel = res.releases[0]
    assert rel.source_provider == "cdtext"
    assert rel.barcode == "0724352110421"
    assert rel.tracks[0].artist is None
    assert rel.tracks[1].artist == "Massive Attack & Guest"
    assert rel.tracks[0].isrc == "GBAYE9800123"


def test_metadata_cache_permissions_and_pruning(temp_env: dict[str, Path]) -> None:
    path = write_cached_json("mb_discid", "test-id-123", {"ok": True})
    assert path is not None
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert read_cached_json("mb_discid", "test-id-123") == {"ok": True}

    stale = get_metadata_cache_dir() / "mb_discid_stale.json"
    stale.write_text("{}", encoding="utf-8")
    import os
    os.utime(stale, (1_000_000.0, 1_000_000.0))
    removed = prune_metadata_cache(max_age_days=7)
    assert removed >= 1
    assert not stale.exists()


def test_musicbrainz_provider_toc_and_release_parsing(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mbid = "11111111-2222-3333-4444-555555555555"
    toc = DiscTOCInfo(first_track=1, last_audio_track=2, track_offsets=[150, 15150], leadout_offset=30150)
    discid = compute_mb_discid(toc)

    payload = {
        "releases": [
            {
                "id": mbid,
                "title": "Demo Album",
                "date": "2001-05-01",
                "country": "GB",
                "barcode": "5099900000012",
                "artist-credit": [{"name": "Artist One", "joinphrase": " & "}, {"name": "Artist Two", "joinphrase": ""}],
                "label-info": [{"catalog-number": "CAT-01", "label": {"name": "Warp"}}],
                "cover-art-archive": {"front": True},
                "media": [
                    {
                        "position": 1,
                        "discs": [{"id": discid}],
                        "tracks": [
                            {
                                "position": 1,
                                "title": "Intro",
                                "length": 180000,
                                "recording": {"isrcs": ["gbaye0100001"]},
                            },
                            {"position": 2, "title": "Finale", "length": 240000, "recording": {}},
                        ],
                    }
                ],
            }
        ]
    }

    calls: list[str] = []

    def mock_fetch(url: str, **kw: object) -> bytes:
        calls.append(url)
        return json.dumps(payload).encode("utf-8")

    monkeypatch.setattr("whipit.metadata.providers.musicbrainz_provider.fetch_bounded", mock_fetch)
    provider = MusicBrainzProvider(rate_limiter=ProviderRateLimiter(0.0))
    assert provider.supports(ProviderCapability.TOC_LOOKUP) is True

    res = provider.fetch_by_toc(toc)
    assert res.success is True
    assert len(res.releases) == 1
    rel = res.releases[0]
    assert rel.source_provider == "musicbrainz"
    assert rel.artist == "Artist One & Artist Two"
    assert rel.label == "Warp"
    assert rel.cat_no == "CAT-01"
    assert rel.tracks[0].isrc == "GBAYE0100001"
    assert rel.tracks[0].duration == "03:00"

    # Second lookup hits disk cache without network request
    res2 = provider.fetch_by_toc(toc)
    assert res2.success is True
    assert len(calls) == 1


def test_discogs_provider_token_gating_search_and_release(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unconfigured = DiscogsProvider(api_token=None, rate_limiter=ProviderRateLimiter(0.0))
    assert unconfigured.is_configured() is False
    skip_res = unconfigured.fetch_by_barcode("5099900000012")
    assert skip_res.success is False
    assert skip_res.warnings

    seen_headers: list[dict[str, str]] = []

    def mock_fetch(url: str, headers: dict[str, str], **kw: object) -> bytes:
        seen_headers.append(headers)
        if "/database/search" in url:
            return json.dumps(
                {
                    "results": [
                        {
                            "id": 987654,
                            "title": "Massive Attack - Mezzanine",
                            "catno": "WBRLP4",
                            "label": ["Virgin (2)"],
                            "barcode": ["724384559922"],
                            "country": "UK",
                            "year": "1998",
                        }
                    ]
                }
            ).encode("utf-8")
        return json.dumps(
            {
                "id": 987654,
                "title": "Mezzanine",
                "artists": [{"name": "Massive Attack (2)", "join": ""}],
                "labels": [{"name": "Virgin (2)", "catno": "WBRLP4"}],
                "country": "UK",
                "released": "1998-04-20",
                "identifiers": [
                    {"type": "Barcode", "value": "724384559922"},
                    {"type": "Matrix / Runout", "value": "EMI UDEN 8455992 @ 1"},
                ],
                "images": [{"type": "primary", "uri": "https://i.discogs.com/cover.jpg"}],
                "tracklist": [
                    {"type_": "track", "position": "1", "title": "Angel", "duration": "6:19"},
                    {"type_": "heading", "position": "", "title": "Bonus"},
                ],
            }
        ).encode("utf-8")

    monkeypatch.setattr("whipit.metadata.providers.discogs_provider.fetch_bounded", mock_fetch)
    provider = DiscogsProvider(api_token="secret-discogs-tok", rate_limiter=ProviderRateLimiter(0.0))
    assert provider.is_configured() is True

    s_res = provider.fetch_by_barcode("7243-845599-2-2")
    assert s_res.success is True
    assert s_res.releases[0].external_id == "987654"
    assert s_res.releases[0].label == "Virgin"
    assert seen_headers[0]["Authorization"] == "Discogs token=secret-discogs-tok"

    r_res = provider.fetch_by_release_id("discogs:987654")
    assert r_res.success is True
    rel = r_res.releases[0]
    assert rel.artist == "Massive Attack"
    assert rel.matrix_info == "EMI UDEN 8455992 @ 1"
    assert rel.has_cover_art is True
    assert len(rel.tracks) == 1
    assert extract_discogs_artwork_url({"images": [{"type": "primary", "uri": "https://i.discogs.com/cover.jpg"}]})

    # Verify secret token is redacted if an error occurs
    def failing_fetch(*a: object, **kw: object) -> bytes:
        raise urllib.error.URLError("bad request with secret-discogs-tok")

    monkeypatch.setattr("whipit.metadata.providers.discogs_provider.fetch_bounded", failing_fetch)
    err_res = provider.fetch_by_release_id("111222")
    assert err_res.unavailable is True
    assert "secret-discogs-tok" not in (err_res.error_message or "")


def test_discogs_provider_fallbacks_and_multidisc_parsing(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queried_urls: list[str] = []

    def mock_search(url: str, **kw: object) -> bytes:
        queried_urls.append(url)
        if "barcode=724384559922" in url:
            return json.dumps({"results": [{"id": 555, "title": "Massive Attack - Mezzanine"}]}).encode("utf-8")
        if "catno=WBRCD4" in url:
            return json.dumps({"results": [{"id": 666, "title": "Massive Attack - Blue Lines"}]}).encode("utf-8")
        if "release_title=Protection" in url and "artist=Massive+Attack" in url:
            return json.dumps({"results": [{"id": 777, "title": "Massive Attack - Protection"}]}).encode("utf-8")
        return json.dumps({"results": []}).encode("utf-8")

    monkeypatch.setattr("whipit.metadata.providers.discogs_provider.fetch_bounded", mock_search)
    provider = DiscogsProvider(api_token="tok-fb", rate_limiter=ProviderRateLimiter(0.0))

    # 1. 13-digit leading-zero MCN misses, falls back to 12-digit UPC
    r_upc = provider.fetch_by_barcode("0724384559922")
    assert r_upc.success is True
    assert r_upc.releases[0].external_id == "555"
    assert any("barcode=0724384559922" in u for u in queried_urls)
    assert any("barcode=724384559922" in u for u in queried_urls)
    # Empty 13-digit miss must not be cached
    assert read_cached_json("discogs_search", "bc_0724384559922") is None

    # 2. Barcode miss falls back to catno (with artist-scoped cache key)
    queried_urls.clear()
    r_cat = provider.fetch_by_barcode("999999999999", cat_no="WBRCD4", artist="Massive Attack")
    assert r_cat.success is True
    assert r_cat.releases[0].external_id == "666"
    assert any("catno=WBRCD4" in u for u in queried_urls)
    assert read_cached_json("discogs_search", "cat_WBRCD4_a_Massive_Attack") is not None

    # 3. Missing barcode/catno falls back to artist + release_title
    queried_urls.clear()
    r_at = provider.fetch_by_barcode("", artist="Massive Attack", title="Protection")
    assert r_at.success is True
    assert r_at.releases[0].external_id == "777"
    assert any("release_title=Protection" in u for u in queried_urls)

    # 4. HTTP 429 halts fallback chain immediately
    rate_calls = 0

    def mock_429(url: str, **kw: object) -> bytes:
        nonlocal rate_calls
        rate_calls += 1
        raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)

    monkeypatch.setattr("whipit.metadata.providers.discogs_provider.fetch_bounded", mock_429)
    r_429 = provider.fetch_by_barcode("0111111111111", cat_no="CATX", artist="Artist", title="Album")
    assert r_429.rate_limited is True
    assert rate_calls == 1

    # 5. Multi-disc release selects matching disc when expected_tracks is provided
    def mock_multidisc(url: str, **kw: object) -> bytes:
        return json.dumps(
            {
                "id": 888,
                "title": "Double Set",
                "artists": [{"name": "Artist", "join": ""}],
                "tracklist": [
                    {"type_": "track", "position": "1-1", "title": "D1T1"},
                    {"type_": "track", "position": "1-2", "title": "D1T2"},
                    {"type_": "track", "position": "2-1", "title": "D2T1"},
                    {"type_": "track", "position": "2-2", "title": "D2T2"},
                    {"type_": "track", "position": "2-3", "title": "D2T3"},
                ],
            }
        ).encode("utf-8")

    monkeypatch.setattr("whipit.metadata.providers.discogs_provider.fetch_bounded", mock_multidisc)
    r_md = provider.fetch_by_release_id("888", expected_tracks=3)
    assert r_md.success is True
    rel = r_md.releases[0]
    assert rel.disc_number == 2
    assert rel.total_discs == 2
    assert [t.number for t in rel.tracks] == [1, 2, 3]
    assert [t.title for t in rel.tracks] == ["D2T1", "D2T2", "D2T3"]
