"""Bounded CUETools Database (CTDB) API client and validated parity cache."""

from __future__ import annotations

import base64
import datetime
import hashlib
import logging
import os
import re
import struct
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from defusedxml import ElementTree as DefusedET

from whipit import __version__
from whipit.config import _private_dir, get_cache_dir
from whipit.models import DiscTOCInfo, NetworkTransientError
from whipit.net import (
    _IPv4HTTPHandler,
    _IPv4HTTPSHandler,
    _orig_urlopen,
    is_strict_https_url,
)

logger = logging.getLogger(__name__)

CTDB_HOST_SUFFIXES: Tuple[str, ...] = ("cuetools.net",)
CTDB_LOOKUP_URL = "http://db.cuetools.net/lookup2.php"
CTDB_MAX_XML_BYTES = 2 * 1024 * 1024
CTDB_MAX_PARITY_BYTES = 1024 * 1024
CTDB_STRIDE_SAMPLES = 5880
CTDB_STRIDE_WORDS = CTDB_STRIDE_SAMPLES * 2  # 11,760 16-bit PCM words per row

_RE_SAFE_TOCID = re.compile(r"^[A-Za-z0-9._-]{20,40}$")


@dataclass(frozen=True)
class CTDBEntry:
    entry_id: str
    crc32: int
    confidence: int
    npar: int
    stride: int
    hasparity: Optional[str] = None
    syndrome: Tuple[int, ...] = ()
    trackcrcs: Tuple[int, ...] = ()
    tocid: Optional[str] = None

    @property
    def can_repair(self) -> bool:
        return (
            bool(self.hasparity)
            and self.npar in (8, 16)
            and self.stride == CTDB_STRIDE_SAMPLES
            and len(self.syndrome) == self.npar
        )


def _ctdb_headers(accept: str) -> dict[str, str]:
    return {
        "User-Agent": f"WhipIt/{__version__} (https://github.com/mathewcallaghan/WhipIt)",
        "Accept": accept,
    }


def _is_allowed_ctdb_url(url: Optional[str], allow_http: bool = False) -> bool:
    if is_strict_https_url(url, CTDB_HOST_SUFFIXES):
        return True
    if not allow_http or not isinstance(url, str) or not url.isascii():
        return False
    if any(c in url for c in "\\ \t\r\n") or any(ord(c) < 0x21 or ord(c) == 0x7F for c in url):
        return False
    try:
        p = urllib.parse.urlsplit(url)
    except Exception:
        return False
    if p.scheme != "http" or "@" in p.netloc or p.username or p.password:
        return False
    if p.port not in (None, 80):
        return False
    h = (p.hostname or "").lower()
    return any(h == s or h.endswith("." + s) for s in CTDB_HOST_SUFFIXES)


def format_ctdb_toc(toc: DiscTOCInfo) -> str:
    """Formats DiscTOCInfo into a CUETools colon-separated 0-based frame TOC string."""
    parts = [str(off - 150) for off in toc.track_offsets]
    if toc.has_data_track and toc.data_track_offset is not None and toc.data_track_offset < toc.leadout_offset:
        data_rel = toc.data_track_offset - 150
        parts.append("-0" if data_rel == 0 else f"-{data_rel}")
    parts.append(str(toc.leadout_offset - 150))
    return ":".join(parts)


def compute_ctdb_tocid(toc: DiscTOCInfo) -> str:
    """Computes the 28-character URL-safe Base64 SHA-1 CTDB TOCID."""
    base = toc.track_offsets[0]
    hex_parts = [f"{off - base:08X}" for off in toc.track_offsets[1:]]
    hex_parts.append(f"{toc.leadout_offset - base:08X}")
    payload = "".join(hex_parts).ljust(800, "0").encode("ascii")
    digest = hashlib.sha1(payload, usedforsecurity=False).digest()
    return (
        base64.b64encode(digest)
        .decode("ascii")
        .replace("+", ".")
        .replace("/", "_")
        .replace("=", "-")
    )


def _decode_syndrome(raw_b64: Optional[str], npar: int) -> Tuple[int, ...]:
    if not raw_b64 or npar <= 0:
        return ()
    try:
        raw = base64.b64decode(raw_b64.strip(), validate=True)
    except Exception:
        return ()
    if len(raw) != npar * 2:
        return ()
    return struct.unpack(f"<{npar}H", raw)


def _parse_trackcrcs(raw: Optional[str]) -> Tuple[int, ...]:
    if not raw:
        return ()
    out: List[int] = []
    for tok in raw.strip().split():
        try:
            out.append(int(tok, 16))
        except ValueError:
            return ()
    return tuple(out)


def parse_ctdb_lookup_xml(xml_bytes: bytes, fallback_tocid: Optional[str] = None) -> List[CTDBEntry]:
    """Parses a CTDB lookup2.php XML payload safely using defusedxml."""
    if not xml_bytes or not xml_bytes.strip():
        return []
    root = DefusedET.fromstring(xml_bytes)
    entries: List[CTDBEntry] = []

    for el in root.iter():
        if el.tag.split("}")[-1].lower() != "entry":
            continue
        attrib = el.attrib
        crc_raw = (attrib.get("crc32") or "").strip()
        if not crc_raw:
            continue
        try:
            crc32_val = int(crc_raw, 16)
            confidence = int(attrib.get("confidence", "0") or 0)
            npar = int(attrib.get("npar", "0") or 0)
            stride = int(attrib.get("stride", str(CTDB_STRIDE_SAMPLES)) or CTDB_STRIDE_SAMPLES)
        except ValueError:
            continue

        if confidence < 0 or npar < 0 or stride <= 0:
            continue

        hasparity_raw = (attrib.get("hasparity") or "").strip()
        hasparity: Optional[str] = hasparity_raw if _is_allowed_ctdb_url(hasparity_raw, allow_http=True) else None
        syndrome = _decode_syndrome(attrib.get("syndrome"), npar)
        trackcrcs = _parse_trackcrcs(attrib.get("trackcrcs"))
        entry_id = (attrib.get("id") or f"{crc32_val:08x}").strip()
        entry_tocid = (attrib.get("tocid") or fallback_tocid or "").strip() or None

        entries.append(
            CTDBEntry(
                entry_id=entry_id,
                crc32=crc32_val,
                confidence=confidence,
                npar=npar,
                stride=stride,
                hasparity=hasparity,
                syndrome=syndrome,
                trackcrcs=trackcrcs,
                tocid=entry_tocid,
            )
        )

    entries.sort(
        key=lambda e: (e.confidence >= 2, e.can_repair, e.confidence),
        reverse=True,
    )
    return entries


def query_ctdb_metadata(
    toc: DiscTOCInfo,
    timeout: float = 10.0,
    cancel_event: Optional[threading.Event] = None,
) -> List[CTDBEntry]:
    """Queries CTDB lookup2.php for matching disc entries and parity URLs."""
    if cancel_event and cancel_event.is_set():
        return []

    toc_str = format_ctdb_toc(toc)
    tocid = compute_ctdb_tocid(toc)
    url = f"{CTDB_LOOKUP_URL}?version=3&ctdb=1&metadata=none&fuzzy=1&toc={urllib.parse.quote(toc_str, safe=':-')}"
    eff_timeout = min(max(1.0, float(timeout)), 10.0)

    logger.info("[CTDB] Querying CUETools Database for TOCID '%s'...", tocid)
    last_err: Optional[Exception] = None
    for attempt in range(3):
        if cancel_event and cancel_event.is_set():
            return []
        try:
            raw = _fetch_ctdb_data(
                url,
                accept="application/xml, text/xml",
                max_bytes=CTDB_MAX_XML_BYTES,
                timeout=eff_timeout,
            )
            entries = parse_ctdb_lookup_xml(raw, fallback_tocid=tocid)
            high_conf = sum(1 for e in entries if e.confidence >= 2)
            logger.info(
                "[CTDB] Lookup for TOCID '%s': found %d entry/entries (high_confidence=%d).",
                tocid,
                len(entries),
                high_conf,
            )
            return entries
        except urllib.error.HTTPError as err:
            if err.code == 404:
                logger.info("[CTDB] Lookup for TOCID '%s': no entries found (HTTP 404).", tocid)
                return []
            if err.code in (429, 502, 503, 504) and attempt < 2:
                last_err = err
                logger.debug(
                    "[CTDB] Lookup attempt %d/3 for TOCID '%s' failed with HTTP %d; retrying.",
                    attempt + 1,
                    tocid,
                    err.code,
                )
                if cancel_event and cancel_event.wait(0.8 * (attempt + 1)):
                    return []
                continue
            raise NetworkTransientError(f"CTDB lookup failed with HTTP {err.code}") from err
        except NetworkTransientError as err:
            last_err = err
            if attempt < 2:
                logger.debug(
                    "[CTDB] Lookup attempt %d/3 for TOCID '%s' failed (%s); retrying.",
                    attempt + 1,
                    tocid,
                    err,
                )
                if cancel_event and cancel_event.wait(0.8 * (attempt + 1)):
                    return []
                continue
            raise
        except DefusedET.ParseError as err:
            raise NetworkTransientError(f"Invalid CTDB XML response: {err}") from err

    raise NetworkTransientError(f"CTDB lookup failed: {last_err}")


def _validate_parity_bytes(
    data: bytes,
    expected_npar: int,
    expected_syndrome: Sequence[int],
    expected_stride: int = CTDB_STRIDE_SAMPLES,
) -> bool:
    if expected_npar not in (8, 16) or expected_stride != CTDB_STRIDE_SAMPLES:
        return False
    if len(expected_syndrome) != expected_npar:
        return False
    words_per_row = expected_stride * 2
    row_bytes = words_per_row * 2
    expected_len = row_bytes * expected_npar
    if len(data) != expected_len:
        return False
    row_heads = tuple(struct.unpack_from("<H", data, r * row_bytes)[0] for r in range(expected_npar))
    return row_heads == tuple(expected_syndrome)


class _StrictAllowHttpRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_allowed_ctdb_url(newurl, allow_http=True):
            raise urllib.error.URLError(f"Blocked redirect to {newurl!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_ctdb_data(
    url: str,
    accept: str,
    max_bytes: int,
    timeout: float,
) -> bytes:
    """Bounded CTDB HTTP/HTTPS transport with allowlisted domain checks and SSL fallback."""
    if not _is_allowed_ctdb_url(url, allow_http=True):
        raise ValueError("URL host not allowed")

    headers = _ctdb_headers(accept)
    eff_timeout = min(max(1.0, float(timeout)), 15.0)

    def _do_request(target_url: str) -> bytes:
        req = urllib.request.Request(target_url, headers=headers)
        if urllib.request.urlopen is not _orig_urlopen:
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:  # nosec B310
                final_url = resp.geturl() if hasattr(resp, "geturl") else target_url
                if not _is_allowed_ctdb_url(final_url, allow_http=True):
                    raise ValueError("URL host not allowed") from None
                data = resp.read(max_bytes + 1)
        else:
            opener = urllib.request.build_opener(
                _StrictAllowHttpRedirects(),
                _IPv4HTTPHandler(),
                _IPv4HTTPSHandler(),
            )
            with opener.open(req, timeout=eff_timeout) as resp:
                final_url = resp.geturl() if hasattr(resp, "geturl") else target_url
                if not _is_allowed_ctdb_url(final_url, allow_http=True):
                    raise ValueError("URL host not allowed") from None
                data = resp.read(max_bytes + 1)

        if len(data) > max_bytes:
            raise ValueError("Response exceeds size limit") from None
        return data

    try:
        return _do_request(url)
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        # If HTTPS failed (e.g. cuetools hostname mismatch), fall back to HTTP
        if url.lower().startswith("https://"):
            fallback_url = "http://" + url[8:]
            if _is_allowed_ctdb_url(fallback_url, allow_http=True):
                logger.debug("CTDB HTTPS failed (%s); falling back to HTTP: %s", err, fallback_url)
                try:
                    return _do_request(fallback_url)
                except Exception as fb_err:
                    raise NetworkTransientError(f"CTDB fetch failed: {fb_err}") from fb_err
        raise NetworkTransientError(f"CTDB fetch failed: {err}") from err


def get_ctdb_cache_dir() -> Path:
    return _private_dir(get_cache_dir() / "ctdb")


def download_parity_payload(
    url: str,
    tocid: str,
    entry_crc32: int,
    expected_npar: int,
    expected_syndrome: Sequence[int],
    expected_stride: int = CTDB_STRIDE_SAMPLES,
    timeout: float = 15.0,
    cancel_event: Optional[threading.Event] = None,
) -> Optional[Path]:
    """Downloads or loads cached CTDB parity payload after verifying length and syndrome header."""
    if cancel_event and cancel_event.is_set():
        return None
    if not _RE_SAFE_TOCID.fullmatch(tocid):
        raise ValueError(f"Unsafe CTDB TOCID: {tocid!r}")
    if not _is_allowed_ctdb_url(url, allow_http=True):
        raise ValueError(f"Disallowed CTDB parity URL: {url!r}")

    cache_dir = get_ctdb_cache_dir()
    target = cache_dir / f"{tocid}_{entry_crc32:08x}.ctdb"

    if target.exists() and target.is_file():
        try:
            cached_bytes = target.read_bytes()
            if _validate_parity_bytes(cached_bytes, expected_npar, expected_syndrome, expected_stride):
                logger.debug(
                    "[CTDB] Parity cache hit (tocid=%s, crc32=%08X, bytes=%d).",
                    tocid,
                    entry_crc32,
                    len(cached_bytes),
                )
                return target
        except OSError:
            pass
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass

    data: Optional[bytes] = None
    for attempt in range(3):
        if cancel_event and cancel_event.is_set():
            return None
        try:
            data = _fetch_ctdb_data(
                url,
                accept="application/octet-stream",
                max_bytes=CTDB_MAX_PARITY_BYTES,
                timeout=min(max(1.0, float(timeout)), 15.0),
            )
            break
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            if err.code in (429, 502, 503, 504) and attempt < 2:
                if cancel_event and cancel_event.wait(0.8 * (attempt + 1)):
                    return None
                continue
            raise NetworkTransientError(f"CTDB parity download failed with HTTP {err.code}") from err
        except NetworkTransientError:
            if attempt < 2:
                if cancel_event and cancel_event.wait(0.8 * (attempt + 1)):
                    return None
                continue
            raise

    if data is None or not _validate_parity_bytes(data, expected_npar, expected_syndrome, expected_stride):
        logger.warning("CTDB parity payload failed integrity check (tocid=%s crc=%08x)", tocid, entry_crc32)
        return None

    tmp = target.with_suffix(f".tmp.{os.getpid()}_{threading.get_ident()}")
    flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    logger.debug(
        "[CTDB] Parity downloaded and cached (tocid=%s, crc32=%08X, npar=%d, bytes=%d).",
        tocid,
        entry_crc32,
        expected_npar,
        len(data),
    )
    return target


def prune_ctdb_cache(max_age_days: int = 30) -> int:
    """Removes cached .ctdb parity payloads older than max_age_days."""
    cache_dir = get_cache_dir() / "ctdb"
    if not cache_dir.exists() or not cache_dir.is_dir():
        return 0

    now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
    cutoff_ts = now_ts - max(1, int(max_age_days)) * 86400.0
    tmp_cutoff_ts = now_ts - 86400.0
    removed = 0

    for item in list(cache_dir.iterdir()):
        try:
            if not item.is_file():
                continue
            mtime = item.stat().st_mtime
            if (item.suffix == ".ctdb" and mtime < cutoff_ts) or (".tmp." in item.name and mtime < tmp_cutoff_ts):
                item.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue

    return removed
