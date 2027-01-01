from __future__ import annotations

import errno
import struct
import sys

import pytest

from whipit.metadata.discid import compute_mb_discid
from whipit.ripping.toc_ioctl import (
    CDROM_DATA_TRACK,
    CDROM_LEADOUT,
    CDROMREADTOCENTRY,
    CDROMREADTOCHDR,
    _TOCENTRY_FMT,
    _TOCHDR_FMT,
    read_toc_via_ioctl,
)


def _frames_to_msf(frames: int) -> bytes:
    total_sec, f = divmod(frames, 75)
    m, s = divmod(total_sec, 60)
    return bytes((m, s, f, 0))


def _make_mock_ioctl(
    first_trk: int,
    last_trk: int,
    entries: dict[int, tuple[int, bool]],
):
    def mock_ioctl(fd: int, req: int, buf: bytearray) -> int:
        if req == CDROMREADTOCHDR:
            struct.pack_into(_TOCHDR_FMT, buf, 0, first_trk, last_trk)
            return 0
        if req == CDROMREADTOCENTRY:
            track = buf[0]
            offset, is_data = entries[track]
            ctrl = CDROM_DATA_TRACK if is_data else 0x00
            adr_ctrl = (ctrl << 4) | 0x01 if sys.byteorder == "little" else (0x01 << 4) | ctrl
            struct.pack_into(_TOCENTRY_FMT, buf, 0, track, adr_ctrl, buf[2], _frames_to_msf(offset), 0)
            return 0
        raise AssertionError(f"Unexpected ioctl request: {req:#x}")

    return mock_ioctl


def test_read_toc_via_ioctl_standard_audio_cd(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[int] = []
    entries = {
        1: (150, False),
        2: (15150, False),
        CDROM_LEADOUT: (30150, False),
    }
    monkeypatch.setattr("os.open", lambda *a, **kw: 42)
    monkeypatch.setattr("os.close", lambda fd: closed.append(fd))
    monkeypatch.setattr("fcntl.ioctl", _make_mock_ioctl(1, 2, entries))

    toc = read_toc_via_ioctl("/dev/sr2")
    assert toc is not None
    assert toc.first_track == 1
    assert toc.last_audio_track == 2
    assert toc.track_offsets == [150, 15150]
    assert toc.leadout_offset == 30150
    assert toc.pregap_frames == 0
    assert toc.has_data_track is False
    assert len(compute_mb_discid(toc)) == 28
    assert closed == [42]


def test_read_toc_via_ioctl_handles_htoa_and_enhanced_cd(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = {
        1: (450, False),
        2: (15300, False),
        3: (30300, True),
        CDROM_LEADOUT: (40000, True),
    }
    monkeypatch.setattr("os.open", lambda *a, **kw: 43)
    monkeypatch.setattr("os.close", lambda fd: None)
    monkeypatch.setattr("fcntl.ioctl", _make_mock_ioctl(1, 3, entries))

    toc = read_toc_via_ioctl("/dev/sr2")
    assert toc is not None
    assert toc.first_track == 1
    assert toc.last_audio_track == 2
    assert toc.track_offsets == [450, 15300]
    assert toc.pregap_frames == 300
    assert toc.has_data_track is True
    assert toc.data_track_offset == 30300
    assert toc.leadout_offset == 40000


def test_read_toc_via_ioctl_rejects_data_only_and_handles_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[int] = []
    entries = {1: (150, True), CDROM_LEADOUT: (15150, True)}
    monkeypatch.setattr("os.open", lambda *a, **kw: 44)
    monkeypatch.setattr("os.close", lambda fd: closed.append(fd))
    monkeypatch.setattr("fcntl.ioctl", _make_mock_ioctl(1, 1, entries))
    assert read_toc_via_ioctl("/dev/sr2") is None
    assert closed == [44]

    def fail_ioctl(fd: int, req: int, buf: bytearray) -> int:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr("fcntl.ioctl", fail_ioctl)
    assert read_toc_via_ioctl("/dev/sr2") is None
    assert closed == [44, 44]


def test_read_toc_via_ioctl_rejects_invalid_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("os.open", lambda *a, **kw: 45)
    monkeypatch.setattr("os.close", lambda fd: None)
    monkeypatch.setattr("fcntl.ioctl", _make_mock_ioctl(0, 0, {}))
    assert read_toc_via_ioctl("/dev/sr2") is None
