from __future__ import annotations

import datetime
import json
import logging
import os
from pathlib import Path
import re
import threading
from typing import Any, Optional

from whipit.config import get_cache_dir

logger = logging.getLogger(__name__)
_RE_SAFE_PART = re.compile(r"^[A-Za-z0-9._-]{1,96}$")


def get_metadata_cache_dir() -> Path:
    cache_dir = get_cache_dir() / "metadata"
    cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(cache_dir, 0o700)
    except OSError:
        pass
    return cache_dir


def _cache_file_path(namespace: str, key: str) -> Optional[Path]:
    ns = re.sub(r"[^A-Za-z0-9_-]+", "_", namespace.strip().lower())[:32]
    clean_key = re.sub(r"[^A-Za-z0-9._-]+", "_", key.strip())[:80]
    if not ns or not _RE_SAFE_PART.fullmatch(clean_key):
        return None
    return get_metadata_cache_dir() / f"{ns}_{clean_key}.json"


def read_cached_json(namespace: str, key: str, max_age_seconds: float = 7 * 86400.0) -> Optional[Any]:
    target = _cache_file_path(namespace, key)
    if target is None or not target.exists():
        return None
    try:
        st = target.stat()
        now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
        if max_age_seconds > 0 and (now_ts - st.st_mtime) > max_age_seconds:
            return None
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug("Metadata cache read miss for %s/%s: %s", namespace, key, exc)
        return None


def write_cached_json(namespace: str, key: str, payload: Any) -> Optional[Path]:
    target = _cache_file_path(namespace, key)
    if target is None:
        return None
    tmp = target.with_suffix(f".tmp.{os.getpid()}_{threading.get_ident()}")
    try:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
        return target
    except (OSError, TypeError, ValueError) as exc:
        logger.debug("Metadata cache write failed for %s/%s: %s", namespace, key, exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def prune_metadata_cache(max_age_days: int = 14) -> int:
    cache_dir = get_cache_dir() / "metadata"
    if not cache_dir.exists():
        return 0
    now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
    cutoff_ts = now_ts - max(1, int(max_age_days)) * 86400.0
    tmp_cutoff_ts = now_ts - 86400.0
    removed = 0
    for item in cache_dir.iterdir():
        if not item.is_file():
            continue
        try:
            mtime = item.stat().st_mtime
            if item.name.startswith(".") or ".tmp." in item.name:
                if mtime < tmp_cutoff_ts:
                    item.unlink(missing_ok=True)
                    removed += 1
            elif item.suffix == ".json" and mtime < cutoff_ts:
                item.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed
