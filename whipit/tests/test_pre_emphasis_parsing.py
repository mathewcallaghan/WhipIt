"""Tests for CD pre-emphasis TOC/CUE/log parsers, cdrdao scanner, and AlbumMetadata models."""

from __future__ import annotations

import io
import os
import sys
import threading
from pathlib import Path

import pytest

from whipit.models import AlbumMetadata
from whipit.ripping.identify import inspect_disc
from whipit.ripping.pre_emphasis import (
    PreEmphasisResult,
    detect_pre_emphasis,
    format_pre_emphasis_tracks,
    parse_cdrdao_pre_emphasis_toc,
    parse_cue_pre_emphasis,
    parse_whipper_log_pre_emphasis,
)


def test_parse_cdrdao_pre_emphasis_toc_filters_negated_comments_and_data_tracks(tmp_path: Path) -> None:
    normal_toc = tmp_path / "normal.toc"
    normal_toc.write_text(
        "CD_DA\n"
        "TRACK AUDIO\n"
        "NO COPY\n"
        "NO PRE_EMPHASIS\n"
        "TWO_CHANNEL_AUDIO\n"
        "// PRE_EMPHASIS\n",
        encoding="utf-8",
    )
    assert parse_cdrdao_pre_emphasis_toc(normal_toc) == []
    assert parse_cdrdao_pre_emphasis_toc(tmp_path / "missing.toc") == []

    mixed_toc = tmp_path / "mixed.toc"
    mixed_toc.write_text(
        "CD_ROM_XA\n"
        "TRACK MODE2_RAW\n"
        "PRE_EMPHASIS // bogus on data track\n"
        "TRACK AUDIO\n"
        "PRE_EMPHASIS // track 2 audio\n"
        "TRACK AUDIO\n"
        "NO PRE_EMPHASIS\n"
        "TRACK AUDIO\n"
        "PRE_EMPHASIS\n",
        encoding="utf-8",
    )
    assert parse_cdrdao_pre_emphasis_toc(mixed_toc) == [2, 4]


def test_parse_cue_and_whipper_log_pre_emphasis(tmp_path: Path) -> None:
    cue = tmp_path / "disc.cue"
    cue.write_text(
        'FILE "01.flac" WAVE\n'
        "  TRACK 01 AUDIO\n"
        "    FLAGS DCP PRE\n"
        "    INDEX 01 00:00:00\n"
        'FILE "02.flac" WAVE\n'
        "  TRACK 02 DATA\n"
        "    FLAGS PRE\n"
        'FILE "03.flac" WAVE\n'
        "  TRACK 03 AUDIO\n"
        "    FLAGS DCP\n"
        'FILE "04.flac" WAVE\n'
        "  TRACK 04 AUDIO\n"
        "    FLAGS PRE\n",
        encoding="utf-8",
    )
    assert parse_cue_pre_emphasis(cue) == [1, 4]

    log = tmp_path / "whipper.log"
    log.write_text(
        "Tracks:\n"
        "  00:\n"
        "    Pre-emphasis: Yes\n"
        "  01:\n"
        "    Filename: ./Artist - Album/01. Track One.flac\n"
        "    Pre-emphasis: Yes\n"
        "  02:\n"
        "    Filename: /tmp/rip/02. Track Two.flac\n"
        "    Pre-emphasis: No\n"
        "Track 3\n"
        "  Pre-emphasis: True\n"
        "Filename: ./dir/05. Fifth.flac\n"
        "Pre-emphasis: yes\n",
        encoding="utf-8",
    )
    assert parse_whipper_log_pre_emphasis(log) == [1, 3, 5]


def test_format_pre_emphasis_tracks_collapses_ranges() -> None:
    assert format_pre_emphasis_tracks([]) == "Disc TOC"
    assert format_pre_emphasis_tracks([3]) == "Track 3"
    assert format_pre_emphasis_tracks(list(range(1, 11))) == "Tracks 1–10"
    assert format_pre_emphasis_tracks([8, 1, 5, 2, 7, 2]) == "Tracks 1–2, 5, 7–8"


def test_detect_pre_emphasis_subprocess_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as m:
        m.setattr("shutil.which", lambda cmd: None)
        res_missing = detect_pre_emphasis("/dev/sr0")
        assert res_missing.scan_performed is False
        assert res_missing.has_pre_emphasis is False

    tmp_bin = tmp_path / "bin"
    tmp_bin.mkdir()
    cdrdao_bin = tmp_bin / "cdrdao"
    monkeypatch.setenv("PATH", f"{tmp_bin}:{os.environ.get('PATH', '')}")

    # 1. Non-zero exit must NOT parse partial TOC
    cdrdao_bin.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[-1]).write_text('CD_DA\\nTRACK AUDIO\\nPRE_EMPHASIS\\n', encoding='utf-8')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    cdrdao_bin.chmod(0o755)
    res_fail = detect_pre_emphasis("/dev/sr0")
    assert res_fail.scan_performed is True
    assert res_fail.tracks == []
    assert res_fail.has_pre_emphasis is False

    # 2. Clean success + temp dir cleanup + EOF reap without premature SIGTERM
    cdrdao_bin.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[-1]).write_text("
        "'CD_DA\\nTRACK AUDIO\\nNO PRE_EMPHASIS\\nTRACK AUDIO\\nPRE_EMPHASIS\\n', encoding='utf-8')\n"
        "print('Read TOC complete.', flush=True)\n",
        encoding="utf-8",
    )
    cdrdao_bin.chmod(0o755)
    res_ok = detect_pre_emphasis("/dev/sr0")
    assert res_ok.scan_performed is True
    assert res_ok.has_pre_emphasis is True
    assert res_ok.tracks == [2]
    assert res_ok.source == "Disc TOC / Subcode"

    # 2b. Verify --fast-toc flag toggling
    argv_log = tmp_path / "cdrdao_argv.txt"
    cdrdao_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        "pathlib.Path(sys.argv[-1]).write_text('CD_DA\\nTRACK AUDIO\\nNO PRE_EMPHASIS\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    cdrdao_bin.chmod(0o755)
    detect_pre_emphasis("/dev/sr0")
    assert "--fast-toc" in argv_log.read_text(encoding="utf-8")
    detect_pre_emphasis("/dev/sr0", fast_toc=False)
    assert "--fast-toc" not in argv_log.read_text(encoding="utf-8")

    # 3. Stall timeout releases drive locks
    cdrdao_bin.write_text(
        f"#!{sys.executable}\n"
        "import time\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )
    cdrdao_bin.chmod(0o755)
    released: list[str] = []
    monkeypatch.setattr("whipit.ripping.pre_emphasis.release_drive_locks", lambda dev: released.append(dev))
    res_stall = detect_pre_emphasis("/dev/sr0", timeout=5.0, stall_timeout=0.35)
    assert res_stall.timed_out is True
    assert res_stall.scan_performed is False
    assert res_stall.tracks == []
    assert released == ["/dev/sr0"]

    # 4. Pre-set cancel_event exits immediately
    cancel_evt = threading.Event()
    cancel_evt.set()
    res_cancel = detect_pre_emphasis("/dev/sr0", cancel_event=cancel_evt)
    assert res_cancel.cancelled is True
    assert res_cancel.scan_performed is False


def test_inspect_disc_populates_and_fails_open_for_pre_emphasis(monkeypatch: pytest.MonkeyPatch) -> None:
    sample_stdout = (
        "MusicBrainz disc id DISCID_PE\n"
        "Disc duration: 00:40:00.000, 5 audio tracks\n"
        "release not found: NotFoundException\n"
    )

    class MockProc:
        def __init__(self, *a: object, **kw: object) -> None:
            self.stdout = io.StringIO(sample_stdout)
            self.returncode = 1
            self.pid = 3333

        def poll(self) -> int:
            return 1

        def wait(self, timeout: float | None = None) -> int:
            return 1

    monkeypatch.setattr("whipit.ripping.identify.drive_has_disc", lambda *a, **kw: True)
    monkeypatch.setattr("whipit.ripping.identify.unmount_cdda_device", lambda *a, **kw: None)
    monkeypatch.setattr("subprocess.Popen", MockProc)
    monkeypatch.setattr("whipit.net.fetch_bounded", lambda *a, **kw: b'{"releases": []}')

    monkeypatch.setattr(
        "whipit.ripping.identify.detect_pre_emphasis",
        lambda *a, **kw: PreEmphasisResult(
            tracks=[1, 3],
            source="Disc TOC / Subcode",
            scan_performed=True,
        ),
    )
    res = inspect_disc("/dev/sr0")
    assert res.success is False  # uncataloged disc
    assert res.has_pre_emphasis is True
    assert res.pre_emphasis_tracks == [1, 3]
    assert res.pre_emphasis_source == "Disc TOC / Subcode"

    monkeypatch.setattr(
        "whipit.ripping.identify.detect_pre_emphasis",
        lambda *a, **kw: PreEmphasisResult(scan_performed=False, error_message="cdrdao failed"),
    )
    res_fail_open = inspect_disc("/dev/sr0")
    assert res_fail_open.has_pre_emphasis is False
    assert res_fail_open.pre_emphasis_tracks == []


def test_album_metadata_pre_emphasis_legacy_json_and_bounds() -> None:
    legacy = AlbumMetadata.model_validate_json('{"artist": "A", "album": "B"}')
    assert legacy.pre_emphasis_tracks == []
    assert legacy.pre_emphasis_ignored is False

    norm = AlbumMetadata(pre_emphasis_tracks=[0, 5, 2, 5, 100, -1, 3])
    assert norm.pre_emphasis_tracks == [2, 3, 5]
