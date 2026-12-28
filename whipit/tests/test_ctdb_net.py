from __future__ import annotations

import base64
import os
import stat
import struct
import threading
import urllib.error
from pathlib import Path

import pytest

from whipit.models import DiscTOCInfo, NetworkTransientError
from whipit.net.ctdb import (
    CTDB_STRIDE_WORDS,
    compute_ctdb_tocid,
    download_parity_payload,
    format_ctdb_toc,
    get_ctdb_cache_dir,
    parse_ctdb_lookup_xml,
    prune_ctdb_cache,
    query_ctdb_metadata,
)


def test_format_ctdb_toc_and_tocid_vectors() -> None:
    toc = DiscTOCInfo(
        first_track=1,
        last_audio_track=3,
        track_offsets=[150, 15150, 30150],
        leadout_offset=45150,
    )
    assert format_ctdb_toc(toc) == "0:15000:30000:45000"
    tocid = compute_ctdb_tocid(toc)
    assert len(tocid) == 28
    assert "=" not in tocid and "+" not in tocid and "/" not in tocid

    # HTOA shifts Track 1 audio start by pregap; TOCID remains invariant for relative audio lengths
    toc_htoa = DiscTOCInfo(
        first_track=1,
        last_audio_track=3,
        track_offsets=[300, 15300, 30300],
        leadout_offset=45300,
        pregap_frames=150,
    )
    assert compute_ctdb_tocid(toc_htoa) == tocid


def test_parse_ctdb_lookup_xml_ranks_and_rejects_xxe() -> None:
    syn = base64.b64encode(struct.pack("<8H", 1, 2, 3, 4, 5, 6, 7, 8)).decode("ascii")
    xml = (
        f'<ctdb>'
        f'<entry id="1" crc32="0a0b0c0d" confidence="1" npar="8" stride="5880" '
        f'hasparity="http://p.cuetools.net/1.parity" syndrome="{syn}" trackcrcs="11111111 22222222"/>'
        f'<entry id="2" crc32="deadbeef" confidence="15" npar="8" stride="5880" '
        f'hasparity="https://p.cuetools.net/2.parity" syndrome="{syn}" trackcrcs="aaaaaaaa bbbbbbbb"/>'
        f'<entry id="3" crc32="badhost" confidence="99" npar="8" stride="5880" '
        f'hasparity="https://evil.example/3.parity" syndrome="{syn}"/>'
        f"</ctdb>"
    ).encode("utf-8")

    entries = parse_ctdb_lookup_xml(xml)
    assert [e.entry_id for e in entries] == ["2", "1"]
    assert entries[0].crc32 == 0xDEADBEEF
    assert entries[0].confidence == 15
    assert entries[0].trackcrcs == (0xAAAAAAAA, 0xBBBBBBBB)
    assert entries[0].can_repair is True

    xxe_xml = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><ctdb/>'
    with pytest.raises(Exception):
        parse_ctdb_lookup_xml(xxe_xml)


def test_query_ctdb_metadata_retries_503_and_respects_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    toc = DiscTOCInfo(first_track=1, last_audio_track=2, track_offsets=[150, 15150], leadout_offset=30150)
    calls = 0

    def flaky_fetch(url: str, headers: object, suffixes: object, max_bytes: int, timeout: float = 10.0) -> bytes:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None)
        return b'<ctdb><entry id="10" crc32="12345678" confidence="4" npar="8" stride="5880"/></ctdb>'

    monkeypatch.setattr("whipit.net.ctdb._fetch_ctdb_data", lambda url, accept, max_bytes, timeout: flaky_fetch(url, {}, ("cuetools.net",), max_bytes, timeout))
    res = query_ctdb_metadata(toc)
    assert calls == 2
    assert len(res) == 1
    assert res[0].crc32 == 0x12345678

    # Exhausted 503 raises NetworkTransientError
    monkeypatch.setattr(
        "whipit.net.ctdb._fetch_ctdb_data",
        lambda *a, **kw: (_ for _ in ()).throw(urllib.error.HTTPError("http://db.cuetools.net", 503, "Down", {}, None)),
    )
    with pytest.raises(NetworkTransientError):
        query_ctdb_metadata(toc)

    # Cancelled event short-circuits immediately
    cancel_evt = threading.Event()
    cancel_evt.set()
    assert query_ctdb_metadata(toc, cancel_event=cancel_evt) == []


def test_download_parity_payload_validates_caches_and_prunes(
    temp_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    toc = DiscTOCInfo(first_track=1, last_audio_track=2, track_offsets=[150, 15150], leadout_offset=30150)
    tocid = compute_ctdb_tocid(toc)
    syndrome = (101, 202, 303, 404, 505, 606, 707, 808)

    row_bytes = CTDB_STRIDE_WORDS * 2
    payload = bytearray(row_bytes * 8)
    for r, head in enumerate(syndrome):
        struct.pack_into("<H", payload, r * row_bytes, head)

    fetch_count = 0

    def mock_fetch(url: str, timeout: float = 15.0) -> bytes:
        nonlocal fetch_count
        fetch_count += 1
        return bytes(payload)

    monkeypatch.setattr("whipit.net.ctdb._fetch_ctdb_data", lambda url, accept, max_bytes, timeout: mock_fetch(url, timeout))

    saved = download_parity_payload(
        url="http://p.cuetools.net/parity/test",
        tocid=tocid,
        entry_crc32=0xCAFEBABE,
        expected_npar=8,
        expected_syndrome=syndrome,
    )
    assert saved is not None
    assert saved.exists()
    assert fetch_count == 1
    assert stat.S_IMODE(saved.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600

    # Second call hits validated local cache without refetching
    cached = download_parity_payload(
        url="http://p.cuetools.net/parity/test",
        tocid=tocid,
        entry_crc32=0xCAFEBABE,
        expected_npar=8,
        expected_syndrome=syndrome,
    )
    assert cached == saved
    assert fetch_count == 1

    # Mismatched syndrome rejects payload cleanly
    bad = download_parity_payload(
        url="http://p.cuetools.net/parity/test",
        tocid=tocid,
        entry_crc32=0xDEADC0DE,
        expected_npar=8,
        expected_syndrome=(999, 202, 303, 404, 505, 606, 707, 808),
    )
    assert bad is None

    # 30-day pruning removes expired cache files and retains recent ones
    old_file = get_ctdb_cache_dir() / f"{tocid}_11111111.ctdb"
    old_file.write_bytes(b"old")
    old_ts = 1_000_000.0
    os.utime(old_file, (old_ts, old_ts))

    pruned = prune_ctdb_cache(max_age_days=30)
    assert pruned == 1
    assert not old_file.exists()
    assert saved.exists()
