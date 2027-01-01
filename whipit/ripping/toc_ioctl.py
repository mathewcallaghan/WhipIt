"""Dependency-free Linux CD-ROM Table of Contents reader via kernel ioctl."""

from __future__ import annotations

import fcntl
import logging
import os
import struct
import sys
from typing import List, Optional, Tuple

from pydantic import ValidationError

from whipit.models import DiscTOCInfo

logger = logging.getLogger(__name__)

CDROMREADTOCHDR: int = 0x5305
CDROMREADTOCENTRY: int = 0x5306
CDROM_MSF: int = 0x02
CDROM_LEADOUT: int = 0xAA
CDROM_DATA_TRACK: int = 0x04

_TOCHDR_FMT = "=BB"
_TOCENTRY_FMT = "=BBBx4sB3x"
_TOCHDR_SIZE = struct.calcsize(_TOCHDR_FMT)
_TOCENTRY_SIZE = struct.calcsize(_TOCENTRY_FMT)


def _decode_toc_entry(buf: bytearray) -> Optional[Tuple[int, bool]]:
    """Extracts (frame_offset, is_data_track) from a populated cdrom_tocentry buffer."""
    _, adr_ctrl, _, addr_bytes, _ = struct.unpack_from(_TOCENTRY_FMT, buf, 0)
    ctrl = (adr_ctrl >> 4) & 0x0F if sys.byteorder == "little" else adr_ctrl & 0x0F
    is_data = bool(ctrl & CDROM_DATA_TRACK)
    minute, second, frame = addr_bytes[0], addr_bytes[1], addr_bytes[2]
    if second >= 60 or frame >= 75:
        return None
    return (minute * 60 + second) * 75 + frame, is_data


def _read_toc_entry(fd: int, track: int) -> Optional[Tuple[int, bool]]:
    buf = bytearray(_TOCENTRY_SIZE)
    struct.pack_into(_TOCENTRY_FMT, buf, 0, track & 0xFF, 0, CDROM_MSF, b"\x00\x00\x00\x00", 0)
    fcntl.ioctl(fd, CDROMREADTOCENTRY, buf)
    return _decode_toc_entry(buf)


def read_toc_via_ioctl(device_path: str) -> Optional[DiscTOCInfo]:
    """Reads Red Book TOC frame offsets directly from a Linux optical device via ioctl."""
    fd: Optional[int] = None
    try:
        fd = os.open(device_path, os.O_RDONLY | os.O_NONBLOCK)
        hdr = bytearray(_TOCHDR_SIZE)
        fcntl.ioctl(fd, CDROMREADTOCHDR, hdr)
        first_trk, last_trk = struct.unpack_from(_TOCHDR_FMT, hdr, 0)
        if first_trk < 1 or last_trk < first_trk or last_trk > 99:
            logger.debug("[%s] ioctl TOC header out of bounds: %d..%d", device_path, first_trk, last_trk)
            return None

        audio_tracks: List[Tuple[int, int]] = []
        has_data_track = False
        data_track_offset: Optional[int] = None

        for track_num in range(first_trk, last_trk + 1):
            entry = _read_toc_entry(fd, track_num)
            if entry is None:
                logger.debug("[%s] ioctl TOC entry invalid for track %d", device_path, track_num)
                return None
            offset, is_data = entry
            if is_data:
                if not has_data_track:
                    has_data_track = True
                    data_track_offset = offset
            else:
                audio_tracks.append((track_num, offset))

        if not audio_tracks:
            logger.debug("[%s] ioctl TOC contains no audio tracks", device_path)
            return None

        leadout_entry = _read_toc_entry(fd, CDROM_LEADOUT)
        if leadout_entry is None:
            logger.debug("[%s] ioctl TOC leadout entry invalid", device_path)
            return None
        leadout_offset, _ = leadout_entry

        first_audio = audio_tracks[0][0]
        last_audio = audio_tracks[-1][0]
        offsets = [off for _, off in audio_tracks]
        pregap_frames = max(0, offsets[0] - 150) if first_audio == 1 and offsets[0] > 150 else 0

        return DiscTOCInfo(
            first_track=first_audio,
            last_audio_track=last_audio,
            track_offsets=offsets,
            leadout_offset=leadout_offset,
            pregap_frames=pregap_frames,
            has_data_track=has_data_track,
            data_track_offset=data_track_offset,
        )
    except (OSError, ValidationError, struct.error) as exc:
        logger.debug("[%s] ioctl TOC read failed: %s", device_path, exc)
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
