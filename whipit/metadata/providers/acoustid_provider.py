from __future__ import annotations

from collections import Counter
import json
import logging
from pathlib import Path
import re
import shutil
import subprocess
import threading
from typing import Any, Dict, FrozenSet, Optional, Sequence, Tuple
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
from whipit.metadata.providers.musicbrainz_provider import MusicBrainzProvider
from whipit.models import ReleaseOption, TrackInfo
from whipit.net import fetch_bounded

logger = logging.getLogger(__name__)
_ACOUSTID_SUFFIXES = ("acoustid.org",)
_ACOUSTID_LIMITER = ProviderRateLimiter(0.35)
_RE_MBID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def run_fpcalc(flac_path: Path, timeout: float = 15.0) -> Optional[Tuple[int, str]]:
    """Executes Chromaprint fpcalc -json on an audio file and returns (duration_sec, fingerprint)."""
    if not shutil.which("fpcalc") or not flac_path.is_file():
        return None
    try:
        res = subprocess.run(
            ["fpcalc", "-json", str(flac_path)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        data = json.loads(res.stdout)
        dur = int(round(float(data.get("duration", 0))))
        fp = str(data.get("fingerprint") or "").strip()
        if dur > 0 and fp:
            return dur, fp
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError) as exc:
        logger.debug("fpcalc failed for %s: %s", flac_path.name, exc)
    return None


class AcoustIDProvider(BaseMetadataProvider):
    """Post-rip Chromaprint/AcoustID audio fingerprint provider."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        rate_limiter: Optional[ProviderRateLimiter] = None,
    ) -> None:
        cleaned = (api_key or "").strip()
        self._api_key: Optional[str] = cleaned or None
        self._limiter = rate_limiter or _ACOUSTID_LIMITER

    @property
    def provider_id(self) -> str:
        return "acoustid"

    @property
    def display_name(self) -> str:
        return "AcoustID"

    @property
    def capabilities(self) -> FrozenSet[ProviderCapability]:
        return frozenset({ProviderCapability.AUDIO_FINGERPRINT})

    def is_configured(self) -> bool:
        return bool(shutil.which("fpcalc")) and self._api_key is not None

    def _lookup_fingerprint(
        self,
        duration: int,
        fingerprint: str,
        *,
        timeout: float,
        cancel_event: Optional[threading.Event],
    ) -> Tuple[Optional[Dict[str, Any]], bool, Optional[str]]:
        if not self._limiter.wait(cancel_event=cancel_event):
            return None, False, "Cancelled"
        if not self._api_key:
            return None, False, "AcoustID API key not configured"

        params = urllib.parse.urlencode(
            {
                "client": self._api_key,
                "meta": "recordings releasegroups releases",
                "duration": str(duration),
                "fingerprint": fingerprint,
            }
        )
        url = f"https://api.acoustid.org/v2/lookup?{params}"
        headers = {
            "User-Agent": f"WhipIt/{__version__} (https://github.com/mathewcallaghan/WhipIt)",
            "Accept": "application/json",
        }
        try:
            raw = fetch_bounded(
                url,
                headers=headers,
                suffixes=_ACOUSTID_SUFFIXES,
                max_bytes=2 * 1024 * 1024,
                timeout=min(max(1.0, float(timeout)), 15.0),
            )
            return json.loads(raw.decode("utf-8")), False, None
        except urllib.error.HTTPError as err:
            return None, True, f"AcoustID HTTP {err.code}"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            return None, True, redact_secrets(str(exc), [self._api_key])

    def fetch_by_audio(
        self,
        flac_files: Sequence[Path],
        *,
        timeout: float = 20.0,
        cancel_event: Optional[threading.Event] = None,
    ) -> ProviderLookupResult:
        if not flac_files:
            return ProviderLookupResult(provider_id=self.provider_id, success=False)
        if not shutil.which("fpcalc"):
            return ProviderLookupResult(
                provider_id=self.provider_id,
                success=False,
                warnings=["fpcalc (Chromaprint) not installed; AcoustID lookup skipped."],
            )
        if not self._api_key:
            return ProviderLookupResult(
                provider_id=self.provider_id,
                success=False,
                warnings=["AcoustID API key not configured; AcoustID lookup skipped."],
            )

        sample_files = list(flac_files[:3])
        release_votes: Counter[str] = Counter()
        track_titles: Dict[int, str] = {}
        album_artist_votes: Counter[str] = Counter()
        album_title_votes: Counter[str] = Counter()
        last_err: Optional[str] = None
        any_unavail = False

        for idx, flac_path in enumerate(sample_files, 1):
            if cancel_event and cancel_event.is_set():
                return ProviderLookupResult(provider_id=self.provider_id, success=False)

            fp_res = run_fpcalc(flac_path, timeout=min(15.0, timeout))
            if fp_res is None:
                continue
            dur, fp = fp_res
            payload, unavail, err = self._lookup_fingerprint(
                dur,
                fp,
                timeout=timeout,
                cancel_event=cancel_event,
            )
            if unavail:
                any_unavail = True
                last_err = err
                continue
            if not isinstance(payload, dict) or payload.get("status") != "ok":
                continue

            results = [r for r in (payload.get("results") or []) if isinstance(r, dict)]
            results.sort(key=lambda r: float(r.get("score") or 0.0), reverse=True)
            if not results:
                continue

            best = results[0]
            if float(best.get("score") or 0.0) < 0.6:
                continue
            for rec in best.get("recordings") or []:
                if not isinstance(rec, dict):
                    continue
                if rec.get("title") and idx not in track_titles:
                    track_titles[idx] = str(rec["title"]).strip()
                for art in rec.get("artists") or []:
                    if isinstance(art, dict) and art.get("name"):
                        album_artist_votes[str(art["name"]).strip()] += 1
                        break
                for rg in rec.get("releasegroups") or []:
                    if not isinstance(rg, dict):
                        continue
                    if rg.get("title"):
                        album_title_votes[str(rg["title"]).strip()] += 1
                    for rel in rg.get("releases") or []:
                        if isinstance(rel, dict) and rel.get("id"):
                            rid = str(rel["id"]).strip().lower()
                            if _RE_MBID.fullmatch(rid):
                                release_votes[rid] += 1

        if release_votes:
            top_mbid, _ = release_votes.most_common(1)[0]
            mb_res = MusicBrainzProvider().fetch_by_release_id(
                top_mbid,
                timeout=timeout,
                cancel_event=cancel_event,
            )
            if mb_res.releases:
                rel = mb_res.releases[0].model_copy(update={"source_provider": "acoustid"})
                return ProviderLookupResult(
                    provider_id=self.provider_id,
                    releases=[rel],
                    success=True,
                )

        if album_title_votes and track_titles:
            best_artist = album_artist_votes.most_common(1)[0][0] if album_artist_votes else "Unknown Artist"
            best_album = album_title_votes.most_common(1)[0][0]
            tracks = [
                TrackInfo(number=n, title=t)
                for n, t in sorted(track_titles.items())
            ]
            synth = ReleaseOption(
                mbid="",
                source_provider="acoustid",
                external_id="acoustid-fingerprint",
                artist=best_artist,
                title=best_album,
                tracks=tracks,
            )
            return ProviderLookupResult(
                provider_id=self.provider_id,
                releases=[synth],
                success=True,
            )

        return ProviderLookupResult(
            provider_id=self.provider_id,
            success=False,
            unavailable=any_unavail,
            error_message=last_err,
        )
