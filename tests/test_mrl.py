"""Behavioral tests for mrl (camera roll discovery, clip grouping, validation, output)."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from dit_mate import mrl

# ---------------------------------------------------------------------------
# Split-clip grouping & media filtering (find_clips)
# ---------------------------------------------------------------------------


def test_find_clips_groups_red_rdc_chunks_as_single_clip(tmp_path):
    rdc = tmp_path / "A001_C001_0714AB.RDC"
    rdc.mkdir()
    (rdc / "A001_C001_0714AB_002.R3D").write_bytes(b"2")
    (rdc / "A001_C001_0714AB_001.R3D").write_bytes(b"1")
    (rdc / "A001_C001_0714AB.RMD").write_bytes(b"sidecar")

    clips, issues = mrl.find_clips(tmp_path)
    assert issues == []
    assert len(clips) == 1
    assert clips[0].name == "A001_C001_0714AB"
    assert clips[0].kind == "video"
    assert [p.name for p in clips[0].files] == [
        "A001_C001_0714AB_001.R3D",
        "A001_C001_0714AB_002.R3D",
    ]


def test_find_clips_supports_red_prores_inside_rdc(tmp_path):
    rdc = tmp_path / "A001_C002_0714CD.RDC"
    rdc.mkdir()
    (rdc / "A001_C002_0714CD.mov").write_bytes(b"prores")

    clips, issues = mrl.find_clips(tmp_path)
    assert issues == []
    assert len(clips) == 1
    assert clips[0].name == "A001_C002_0714CD"


def test_find_clips_reports_empty_rdc_and_stray_red_files(tmp_path):
    (tmp_path / "A001_C001_0714AB.RDC").mkdir()
    (tmp_path / "stray.R3D").write_bytes(b"x")
    (tmp_path / "stray.RMD").write_bytes(b"x")

    clips, issues = mrl.find_clips(tmp_path)
    assert clips == []
    messages = "\n".join(i.message for i in issues)
    assert "empty RDC directory" in messages
    assert "stray .R3D" in messages
    assert "stray RED sidecar" in messages


def test_find_clips_groups_gopro_chapters_by_take(tmp_path):
    (tmp_path / "GX030042.MP4").write_bytes(b"3")
    (tmp_path / "GX010042.MP4").write_bytes(b"1")
    (tmp_path / "GX020042.MP4").write_bytes(b"2")
    (tmp_path / "GX010043.MP4").write_bytes(b"next")

    clips, issues = mrl.find_clips(tmp_path)
    assert issues == []
    by_name = {c.name: [p.name for p in c.files] for c in clips}
    assert by_name == {
        "GX010042": ["GX010042.MP4", "GX020042.MP4", "GX030042.MP4"],
        "GX010043": ["GX010043.MP4"],
    }


def test_find_clips_ignores_macos_litter_insta360_lrv_and_sony_sub_proxies(tmp_path):
    (tmp_path / ".DS_Store").write_bytes(b"junk")
    (tmp_path / "._A001C001.mxf").write_bytes(b"junk")
    (tmp_path / "VID_001.lrv").write_bytes(b"proxy")
    (tmp_path / "VID_001.insv").write_bytes(b"orig")
    sub = tmp_path / "XDROOT" / "Sub"
    sub.mkdir(parents=True)
    (sub / "A001C001S01.MP4").write_bytes(b"proxy")
    clip_dir = tmp_path / "XDROOT" / "Clip"
    clip_dir.mkdir(parents=True)
    (clip_dir / "A001C001.MXF").write_bytes(b"orig")

    clips, issues = mrl.find_clips(tmp_path)
    assert issues == []
    assert sorted(c.name for c in clips) == ["A001C001", "VID_001"]


# ---------------------------------------------------------------------------
# Roll discovery (_find_roll_dirs)
# ---------------------------------------------------------------------------


def test_find_roll_dirs_discovers_camera_and_audio_rolls_ignoring_known_siblings(tmp_path):
    for rel in ("CAMERA/A001", "CAMERA/B001", "AUDIO/S001", "DOCS", "STILLS", "PROXY"):
        (tmp_path / rel).mkdir(parents=True)

    found = mrl._find_roll_dirs(tmp_path)
    assert [(p.relative_to(tmp_path).as_posix(), warns) for p, warns in found] == [
        ("AUDIO/S001", []),
        ("CAMERA/A001", []),
        ("CAMERA/B001", []),
    ]


def test_find_roll_dirs_warns_only_for_non_empty_misplaced_roll_sibling(tmp_path):
    (tmp_path / "CAMERA" / "A001").mkdir(parents=True)
    stray_media = tmp_path / "B001_STRAY"
    stray_media.mkdir()
    (stray_media / "B001C001.MXF").write_bytes(b"x")
    (tmp_path / "EMPTY_NOTES").mkdir()  # no media -> ignored silently

    found = mrl._find_roll_dirs(tmp_path)
    by_rel = {p.relative_to(tmp_path).as_posix(): warns for p, warns in found}
    assert set(by_rel) == {"CAMERA/A001", "B001_STRAY"}
    assert by_rel["CAMERA/A001"] == []
    assert len(by_rel["B001_STRAY"]) == 1
    assert "misplaced roll" in by_rel["B001_STRAY"][0]


def test_find_roll_dirs_treats_plain_directory_as_single_roll(tmp_path):
    roll = tmp_path / "A001C6T4"
    roll.mkdir()
    (roll / "A001C001.MXF").write_bytes(b"x")

    assert mrl._find_roll_dirs(roll) == [(roll, [])]


# ---------------------------------------------------------------------------
# Roll validation (validate_roll)
# ---------------------------------------------------------------------------


def _video_clip(path: Path) -> mrl.Clip:
    return mrl.Clip(name=path.stem, files=(path,), anchor=path, kind="video")


def _audio_clip(path: Path) -> mrl.Clip:
    return mrl.Clip(name=path.stem, files=(path,), anchor=path, kind="audio")


def test_validate_roll_accepts_single_session_and_exempts_audio_names(tmp_path):
    clips = [
        _video_clip(tmp_path / "XDROOT" / "Clip" / "A001C001.MXF"),
        _video_clip(tmp_path / "XDROOT" / "Clip" / "A001C002.MXF"),
        _audio_clip(tmp_path / "SC_15A_TK1.WAV"),
        _audio_clip(tmp_path / "room_tone.WAV"),
    ]
    assert mrl.validate_roll(clips) == []


def test_validate_roll_flags_sony_dual_wrapper_contamination(tmp_path):
    clips = [
        _video_clip(tmp_path / "XDROOT" / "Clip" / "C0001.MXF"),
        _video_clip(tmp_path / "M4ROOT" / "CLIP" / "C0002.MP4"),
    ]
    issues = mrl.validate_roll(clips)
    assert any("XDROOT and M4ROOT" in i.message for i in issues)


def test_validate_roll_flags_mixed_session_signatures_anchored_on_intruder(tmp_path):
    intruder = tmp_path / "B001C001.MXF"
    clips = [
        _video_clip(tmp_path / "A001C001.MXF"),
        _video_clip(tmp_path / "A001C002.MXF"),
        _video_clip(intruder),
    ]
    issues = mrl.validate_roll(clips)
    assert len(issues) == 1
    assert issues[0].anchor == intruder
    assert "multiple recording sessions" in issues[0].message


# ---------------------------------------------------------------------------
# Formatting, rendering & CLI contracts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0.0, "00:00:00"),
        (59.6, "00:01:00"),
        (3661.2, "01:01:01"),
    ],
)
def test_format_hms(seconds, expected):
    assert mrl.format_hms(seconds) == expected


def test_first_last_clips_prefers_video_over_sidecar_wav_and_sorts_zax_alphabetically(monkeypatch, tmp_path):
    v1 = tmp_path / "A001C001.MXF"
    v2 = tmp_path / "A001C002.MXF"
    wav = tmp_path / "ZZZ_SIDECAR.WAV"
    # Patch stat directly: os.utime() does not modify st_birthtime on Windows NTFS,
    # so back-to-back file creation can tie on the same clock tick there.
    times = {v1: 1_700_000_010.0, v2: 1_700_000_020.0, wav: 1_700_000_030.0}
    orig_stat = Path.stat

    def fake_stat(self, *args, **kwargs):
        if self in times:
            ts = times[self]
            return SimpleNamespace(st_birthtime=ts, st_mtime=ts)
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)

    clips = [
        _video_clip(v2),
        _video_clip(v1),
        _audio_clip(wav),
    ]
    assert mrl.first_last_clips(clips) == ("A001C001", "A001C002")

    zax_clips = [
        mrl.Clip(name="T003", files=(tmp_path / "T003.ZAX",), anchor=tmp_path / "T003.ZAX", kind="audio"),
        mrl.Clip(name="T001", files=(tmp_path / "T001.ZAX",), anchor=tmp_path / "T001.ZAX", kind="audio"),
    ]
    assert mrl.first_last_clips(zax_clips) == ("T001", "T003")


def test_render_roll_honors_field_order_and_handles_missing_duration(monkeypatch, tmp_path, capsys):
    f1 = tmp_path / "A001C001.MXF"
    f2 = tmp_path / "A001C002.MXF"
    f1.write_bytes(b"a" * 1024)
    f2.write_bytes(b"b" * 1024)
    clips = [_video_clip(f1), _video_clip(f2)]

    monkeypatch.setattr(mrl, "total_duration_seconds", lambda _c: (0.0, [f1]))
    vals = mrl.render_roll(clips, ["last", "first", "n", "duration"], tmp_path)
    assert vals == ["A001C002", "A001C001", "2", "--:--:--"]
    assert "duration unavailable" in capsys.readouterr().err


def test_main_custom_fields_copies_strict_tsv_without_roll_label(monkeypatch, tmp_path, capsys):
    roll = tmp_path / "A001"
    roll.mkdir()
    (roll / "A001C001.MXF").write_bytes(b"x" * 2048)
    (roll / "A001C002.MXF").write_bytes(b"x" * 2048)

    copied: list[str] = []
    monkeypatch.setattr(mrl, "total_duration_seconds", lambda _c: (12.0, []))
    monkeypatch.setattr(mrl, "_copy_to_clipboard", copied.append)

    rc = mrl._main(["-F", "-L", "-C", str(roll)])
    assert rc == 0
    assert copied == ["A001C001\tA001C002\t2"]
    out = capsys.readouterr().out
    # Stdout includes the courtesy roll label even when -r wasn't requested.
    assert "A001" in out


def test_main_aborts_on_broken_roll_unless_forced(monkeypatch, tmp_path):
    roll = tmp_path / "A001"
    roll.mkdir()
    (roll / "A001C001.MXF").write_bytes(b"x")
    (roll / "B001C001.MXF").write_bytes(b"x")  # mixed session

    copied: list[str] = []
    monkeypatch.setattr(mrl, "total_duration_seconds", lambda _c: (5.0, []))
    monkeypatch.setattr(mrl, "_copy_to_clipboard", copied.append)

    assert mrl._main([str(roll)]) == 1
    assert copied == []

    assert mrl._main(["--force", str(roll)]) == 0
    assert len(copied) == 1
