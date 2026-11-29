"""
Tests for basicmeta.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

import dit_mate.basicmeta as bm
from dit_mate._internal.binaries import stream_lines

# ---------------------------------------------------------------------------
# stream_lines (binaries)
# ---------------------------------------------------------------------------


def test_stream_lines_yields_stdout_lines():
    lines = list(stream_lines([sys.executable, "-c", "print('a'); print('b')"]))
    assert lines == ["a\n", "b\n"]


def test_stream_lines_missing_binary_yields_nothing():
    assert list(stream_lines(["definitely-not-a-real-binary-xyz"])) == []


def test_stream_lines_terminates_child_on_early_exit():
    # An infinite printer: if the child weren't terminated, close() would
    # hang in proc.wait(). Surviving this test quickly is the assertion.
    code = "import sys\nwhile True: print('x'); sys.stdout.flush()"
    gen = stream_lines([sys.executable, "-c", code])
    assert next(gen) == "x\n"
    gen.close()


def test_stream_lines_never_raises_on_nonzero_exit():
    lines = list(stream_lines([sys.executable, "-c", "print('out'); raise SystemExit(3)"]))
    assert lines == ["out\n"]


# ---------------------------------------------------------------------------
# _stream_exiftool_records
# ---------------------------------------------------------------------------


def _patch_stream(monkeypatch, lines):
    monkeypatch.setattr(bm, "stream_lines", lambda cmd: iter(lines))


def test_records_split_on_headers(monkeypatch):
    _patch_stream(
        monkeypatch,
        [
            "======== /x/A.R3D\n",
            "FrameRate: 23.976\n",
            "DateTimeOriginal: 2024:06:15 10:30:00\n",
            "======== /x/B.R3D\n",
            "FrameRate: 25\n",
        ],
    )
    recs = list(bm._stream_exiftool_records(["exiftool"]))
    assert recs == [
        {"_file": "/x/A.R3D", "FrameRate": "23.976", "DateTimeOriginal": "2024:06:15 10:30:00"},
        {"_file": "/x/B.R3D", "FrameRate": "25"},
    ]


def test_records_single_file_has_no_file_key(monkeypatch):
    _patch_stream(monkeypatch, ["FrameRate: 24\n", "FileName: A.R3D\n"])
    recs = list(bm._stream_exiftool_records(["exiftool"]))
    assert recs == [{"FrameRate": "24", "FileName": "A.R3D"}]


def test_records_values_may_contain_colons(monkeypatch):
    _patch_stream(monkeypatch, ["======== /x/a.wav\n", "DateTimeOriginal: 2024:06:15 10:30:00\n"])
    (rec,) = bm._stream_exiftool_records(["exiftool"])
    assert rec["DateTimeOriginal"] == "2024:06:15 10:30:00"


# ---------------------------------------------------------------------------
# _stream_exiftool_rows via stream_r3d / stream_wav
# ---------------------------------------------------------------------------


def test_rows_come_out_in_input_order_with_placeholders(monkeypatch):
    paths = [Path("/x/A.R3D"), Path("/x/B.R3D"), Path("/x/C.R3D")]
    # B is unreadable: exiftool emitted no block for it.
    _patch_stream(
        monkeypatch,
        [
            "======== /x/A.R3D\n",
            "FrameRate: 23.976\n",
            "FileName: A.R3D\n",
            "======== /x/C.R3D\n",
            "FrameRate: 25\n",
            "FileName: C.R3D\n",
        ],
    )
    rows = list(bm.stream_r3d(paths))
    assert [p.name for p, _ in rows] == ["A.R3D", "B.R3D", "C.R3D"]
    assert rows[0][1][0] == "23.976"
    assert rows[1][1] == ("", "", "", "", "B.R3D")  # placeholder, in position
    assert rows[2][1][0] == "25"


def test_rows_single_file_matches_headerless_record(monkeypatch):
    _patch_stream(monkeypatch, ["FrameRate: 24\n", "ImageWidth: 4096\n", "ImageHeight: 2160\n"])
    (row,) = bm.stream_r3d([Path("/x/A.R3D")])
    assert row == (Path("/x/A.R3D"), ("24", "4096 x 2160", "", "", "A.R3D"))


def test_rows_missing_tool_yields_all_placeholders(monkeypatch):
    _patch_stream(monkeypatch, [])
    rows = list(bm.stream_wav([Path("/x/a.wav"), Path("/x/b.wav")]))
    assert rows == [
        (Path("/x/a.wav"), ("", "Audio", "", "", "a.wav")),
        (Path("/x/b.wav"), ("", "Audio", "", "", "b.wav")),
    ]


def test_rows_stream_before_output_is_exhausted(monkeypatch):
    """A file's row must be yielded as soon as the next header arrives."""
    paths = [Path("/x/A.R3D"), Path("/x/B.R3D")]
    lines = [
        "======== /x/A.R3D\n",
        "FrameRate: 24\n",
        "======== /x/B.R3D\n",
        "FrameRate: 25\n",
    ]
    consumed: list[str] = []

    def fake_stream(cmd):
        for line in lines:
            consumed.append(line)
            yield line

    monkeypatch.setattr(bm, "stream_lines", fake_stream)
    gen = bm.stream_r3d(paths)
    p, row = next(gen)
    assert p.name == "A.R3D"
    assert row[0] == "24"
    # A's row arrived after reading only up to B's header - B's tag lines
    # were not consumed from the pipe yet.
    assert consumed == lines[:3]
    assert [pp.name for pp, _ in gen] == ["B.R3D"]


# ---------------------------------------------------------------------------
# R3D REDline fallback
# ---------------------------------------------------------------------------


def test_redline_date_parses_yyyymmdd():
    assert bm._redline_date("20250819") == "2025-08-19"


def test_redline_date_rejects_zero_and_garbage():
    assert bm._redline_date("00000000") == ""  # unset camera clock
    assert bm._redline_date("2025-08-19") == ""  # not 8 bare digits
    assert bm._redline_date("") == ""


def test_redline_meta_parses_tab_separated_lines(monkeypatch, tmp_path):
    f = tmp_path / "A005.R3D"
    f.write_bytes(b"stub")
    monkeypatch.setattr(bm.shutil, "which", lambda _: "/usr/local/bin/REDline")
    monkeypatch.setattr(
        bm,
        "run_capture",
        lambda cmd: "Warning: using defaults\nDate:\t20250819\nFrame Width:\t8192\nLuma Curve: Mid X:\t0.5\n",
    )
    meta = bm._redline_meta(f)
    assert meta["Date"] == "20250819"
    assert meta["Frame Width"] == "8192"
    assert meta["Luma Curve: Mid X"] == "0.5"  # colon inside key preserved


def test_redline_meta_absent_when_tool_missing(monkeypatch, tmp_path):
    f = tmp_path / "A005.R3D"
    f.write_bytes(b"stub")
    monkeypatch.setattr(bm.shutil, "which", lambda _: None)
    assert bm._redline_meta(f) == {}


def test_redline_meta_never_spawns_for_nonexistent_file(monkeypatch):
    called = False

    def spy(cmd):
        nonlocal called
        called = True
        return ""

    monkeypatch.setattr(bm, "run_capture", spy)
    assert bm._redline_meta(Path("/x/nope.R3D")) == {}
    assert not called


def test_fill_r3d_skips_redline_when_row_complete(monkeypatch):
    # The normal case: exiftool filled everything, so REDline is never touched.
    called = False

    def spy(path):
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(bm, "_redline_meta", spy)
    row = ("24", "4096 x 2160", "2024-06-15", "", "A.R3D")
    assert bm._fill_r3d_from_redline(row, Path("/x/A.R3D")) == row
    assert not called


def test_fill_r3d_backfills_only_missing_fields(monkeypatch):
    # exiftool gave fps + res but no date; REDline's differing FPS (the sensor
    # capture rate) must NOT override the timebase exiftool already reported.
    monkeypatch.setattr(
        bm,
        "_redline_meta",
        lambda path: {"Date": "20250819", "FPS": "47.95", "Frame Width": "8192", "Frame Height": "4320"},
    )
    row = ("23.976", "8192 x 4320", "", "", "A005.R3D")
    out = bm._fill_r3d_from_redline(row, Path("/x/A005.R3D"))
    assert out == ("23.976", "8192 x 4320", "2025-08-19", "", "A005.R3D")


def test_fill_r3d_backfills_serial_from_camera_pin(monkeypatch):
    # REDline's "Camera PIN" is the camera-body serial; "Media Serial Number"
    # (the card serial number) must be ignored.
    monkeypatch.setattr(
        bm,
        "_redline_meta",
        lambda path: {
            "Date": "20250819",
            "Camera PIN": "VRPB2000008",
            "Media Serial Number": "J06AGCXABGC0494",
        },
    )
    row = ("23.976", "8192 x 4320", "", "", "A005.R3D")
    out = bm._fill_r3d_from_redline(row, Path("/x/A005.R3D"))
    assert out == ("23.976", "8192 x 4320", "2025-08-19", "VRPB2000008", "A005.R3D")


def test_fill_r3d_fills_all_when_exiftool_empty(monkeypatch):
    monkeypatch.setattr(
        bm,
        "_redline_meta",
        lambda path: {"Date": "20250820", "FPS": "23.976", "Frame Width": "8192", "Frame Height": "4320"},
    )
    out = bm._fill_r3d_from_redline(("", "", "", "", "A.R3D"), Path("/x/A.R3D"))
    assert out == ("23.976", "8192 x 4320", "2025-08-20", "", "A.R3D")


def test_stream_r3d_applies_redline_fallback(monkeypatch):
    # End-to-end: exiftool yields fps/res but no date; the fallback fills it.
    _patch_stream(monkeypatch, ["FrameRate: 23.976\n", "ImageWidth: 8192\n", "ImageHeight: 4320\n"])
    monkeypatch.setattr(bm, "_redline_meta", lambda path: {"Date": "20250819"})
    (row,) = bm.stream_r3d([Path("/x/A005.R3D")])
    assert row[1] == ("23.976", "8192 x 4320", "2025-08-19", "", "A005.R3D")


# ---------------------------------------------------------------------------
# ARRI serial-number fallback (art-cmd)
# ---------------------------------------------------------------------------


def test_find_camera_serial_walks_nested_tree():
    # art-cmd buries the serial under descriptiveMetadataSets[].metadataSetPayload.
    tree = {
        "descriptiveMetadataSets": [
            {"metadataSetPayload": {"cameraModel": "ARRI ALEXA 35", "cameraSerialNumber": "70253"}}
        ]
    }
    assert bm._find_camera_serial(tree) == "70253"


def test_find_camera_serial_absent_returns_empty():
    assert bm._find_camera_serial({"foo": [1, 2, {"bar": "baz"}]}) == ""


def _mediainfo_json(entries):
    """Build a mediainfo-style JSON string from (ref, company, video_format) rows."""
    media = []
    for ref, company, vfmt in entries:
        tracks = [{"@type": "General", "Encoded_Application_CompanyName": company}]
        if vfmt is not None:
            tracks.append({"@type": "Video", "Format": vfmt})
        media.append({"media": {"@ref": ref, "track": tracks}})
    return json.dumps(media)


def test_arri_mxf_paths_matches_company_or_arri_codec(monkeypatch):
    paths = [Path("/x/raw.mxf"), Path("/x/hde.mxf"), Path("/x/pr.mxf"), Path("/x/sony.mxf")]
    monkeypatch.setattr(
        bm,
        "run_capture",
        lambda cmd: _mediainfo_json(
            [
                ("/x/raw.mxf", "ARRI", "ARRIRAW"),  # company ARRI
                ("/x/hde.mxf", "X2X", "ARRIRAW HDE"),  # Codex re-wrap: codec flags it
                ("/x/pr.mxf", "ARRI", "ProRes"),  # company ARRI, generic codec
                ("/x/sony.mxf", "Sony", "AVC"),  # neither: excluded
            ]
        ),
    )
    assert bm._arri_mxf_paths(paths) == [Path("/x/raw.mxf"), Path("/x/hde.mxf"), Path("/x/pr.mxf")]


def test_arri_mxf_paths_empty_when_mediainfo_silent(monkeypatch):
    monkeypatch.setattr(bm, "run_capture", lambda cmd: "")
    assert bm._arri_mxf_paths([Path("/x/a.mxf")]) == []


def test_art_cmd_serial_empty_when_tool_missing(monkeypatch, tmp_path):
    f = tmp_path / "a.mxf"
    f.write_bytes(b"x")
    monkeypatch.setattr(bm.shutil, "which", lambda name: None)
    assert bm._art_cmd_serial(f) == ""


def test_art_cmd_serial_never_spawns_for_nonexistent_file(monkeypatch):
    monkeypatch.setattr(bm.shutil, "which", lambda name: "/usr/bin/art-cmd")

    def boom(cmd):
        raise AssertionError("art-cmd must not run for a non-file path")

    monkeypatch.setattr(bm, "run_capture", boom)
    assert bm._art_cmd_serial(Path("/x/nope.mxf")) == ""


def test_backfill_arri_serials_fills_only_blank_arri_mxf(monkeypatch):
    result = {Path("/x/arri.mxf"): "", Path("/x/canon.mxf"): "", Path("/x/gopro.mp4"): "C350"}
    monkeypatch.setattr(bm.shutil, "which", lambda name: "/usr/bin/art-cmd")
    monkeypatch.setattr(bm, "_arri_mxf_paths", lambda ps: [Path("/x/arri.mxf")])
    monkeypatch.setattr(bm, "_art_cmd_serial", lambda p: "70253")
    bm._backfill_arri_serials(result, list(result))
    assert result[Path("/x/arri.mxf")] == "70253"
    assert result[Path("/x/canon.mxf")] == ""  # not ARRI: untouched
    assert result[Path("/x/gopro.mp4")] == "C350"  # not MXF / already had a serial


def test_backfill_arri_serials_skips_when_tool_missing(monkeypatch):
    monkeypatch.setattr(bm.shutil, "which", lambda name: None)

    def boom(ps):
        raise AssertionError("must not probe mediainfo when art-cmd is absent")

    monkeypatch.setattr(bm, "_arri_mxf_paths", boom)
    result = {Path("/x/a.mxf"): ""}
    bm._backfill_arri_serials(result, list(result))
    assert result == {Path("/x/a.mxf"): ""}


def test_wav_rows_probe_tag_aliases_in_order(monkeypatch):
    _patch_stream(
        monkeypatch,
        [
            "======== /x/a.wav\n",
            "VideoFrameRate: 29.97\n",
            "BwfxmlSpeedTimecodeRate: 23.976\n",  # more specific: must win
            "DateCreated: 2024:06:15\n",
            "======== /x/b.wav\n",
            "VideoFrameRate: 25\n",
            "DateTimeOriginal: 0000:00:00 00:00:00\n",  # placeholder: skipped
            "DateCreated: 2024-06-16\n",
        ],
    )
    rows = dict(bm.stream_wav([Path("/x/a.wav"), Path("/x/b.wav")]))
    assert rows[Path("/x/a.wav")] == ("23.976", "Audio", "2024-06-15", "", "a.wav")
    assert rows[Path("/x/b.wav")] == ("25", "Audio", "2024-06-16", "", "b.wav")


def test_process_batch_is_a_true_generator(monkeypatch):
    """_process_batch must not pre-compute all lines before yielding."""
    paths = [Path("/x/A.R3D"), Path("/x/B.R3D")]
    lines = [
        "======== /x/A.R3D\n",
        "FrameRate: 24\n",
        "======== /x/B.R3D\n",
        "FrameRate: 25\n",
    ]
    consumed: list[str] = []

    def fake_stream(cmd):
        for line in lines:
            consumed.append(line)
            yield line

    monkeypatch.setattr(bm, "stream_lines", fake_stream)
    gen = bm._process_batch([], paths, [], ["fps"])
    line, raw = next(gen)
    assert "24" in line
    assert raw[0] == "24"
    assert consumed == lines[:3]  # B not fully read yet


def test_stream_child_is_terminated_when_consumer_stops(monkeypatch):
    """Abandoning the row generator must not leave an exiftool child behind."""
    procs: list[subprocess.Popen] = []
    real_popen = subprocess.Popen

    def tracking_popen(*args, **kwargs):
        code = "import sys\nwhile True: print('======== /x/A.R3D'); sys.stdout.flush()"
        proc = real_popen([sys.executable, "-c", code], **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", tracking_popen)
    gen = bm.stream_r3d([Path("/x/A.R3D"), Path("/x/B.R3D")])
    next(gen)
    gen.close()
    assert procs[0].poll() is not None  # reaped, not still running


# ---------------------------------------------------------------------------
# collect_files_by_subdir - RDC handling
# ---------------------------------------------------------------------------


def test_wav_inside_rdc_is_skipped(tmp_path):
    """A RED .RDC clip's audio reference WAV is not listed as a standalone take."""
    rdc = tmp_path / "A016_C024.RDC"
    rdc.mkdir()
    (rdc / "A016_C024_001.R3D").write_bytes(b"")
    (rdc / "A016_C024.wav").write_bytes(b"")  # clip audio reference - skip

    groups = bm.collect_files_by_subdir(tmp_path, force=False)
    r3d = [p.name for _sub, _mi, r3d, _wav in groups for p in r3d]
    wav = [p.name for _sub, _mi, _r3d, wav in groups for p in wav]

    assert r3d == ["A016_C024_001.R3D"]
    assert wav == []


def test_wav_outside_rdc_is_kept(tmp_path):
    """A WAV that is not inside an RDC is still collected."""
    (tmp_path / "sound_001.wav").write_bytes(b"")

    groups = bm.collect_files_by_subdir(tmp_path, force=False)
    wav = [p.name for _sub, _mi, _r3d, wav in groups for p in wav]

    assert wav == ["sound_001.wav"]


# ---------------------------------------------------------------------------
# CLI multi-path & single-file handling
# ---------------------------------------------------------------------------


def test_bare_invocation_prints_help(capsys):
    assert bm._main([]) == 0
    assert "usage: basicmeta" in capsys.readouterr().out


def test_flags_without_paths_errors(capsys):
    with pytest.raises(SystemExit) as exc:
        bm._main(["--fps"])
    assert exc.value.code == 2
    assert "paths" in capsys.readouterr().err


def test_single_file_with_sn_fetches_serial_number(tmp_path, monkeypatch, capsys):
    clip = tmp_path / "A001C001.MXF"
    clip.write_bytes(b"")

    monkeypatch.setattr(bm, "_check_dependencies", lambda: None)
    monkeypatch.setattr(
        bm, "batch_mediainfo", lambda paths: {p: ("24", "4096 x 2160", "2026-10-21", "", p.name) for p in paths}
    )
    monkeypatch.setattr(bm, "batch_sn", lambda paths: dict.fromkeys(paths, "SN12345"))

    assert bm._main(["--serial-number", str(clip)]) == 0
    out = capsys.readouterr().out
    assert "SN12345" in out
    assert "A001C001.MXF" in out


def test_multiple_files_batched_with_unified_summary(tmp_path, monkeypatch, capsys):
    c1 = tmp_path / "A001C001.MXF"
    c2 = tmp_path / "A001C002.MXF"
    c1.write_bytes(b"")
    c2.write_bytes(b"")

    mi_calls: list[list[Path]] = []

    def fake_mi(paths):
        mi_calls.append(list(paths))
        return {p: ("24", "4096 x 2160", "2026-10-21", "", p.name) for p in paths}

    monkeypatch.setattr(bm, "_check_dependencies", lambda: None)
    monkeypatch.setattr(bm, "batch_mediainfo", fake_mi)

    assert bm._main([str(c1), str(c2)]) == 0
    assert mi_calls == [[c1.resolve(), c2.resolve()]]
    out = capsys.readouterr().out
    assert "A001C001.MXF" in out
    assert "A001C002.MXF" in out
    assert "All the files scanned have the same" in out


def test_multiple_directories_detect_mismatch_across_targets(tmp_path, monkeypatch, capsys):
    roll_a = tmp_path / "ROLL_A"
    roll_b = tmp_path / "ROLL_B"
    roll_a.mkdir()
    roll_b.mkdir()
    fa = roll_a / "A001.MXF"
    fb = roll_b / "B001.MXF"
    fa.write_bytes(b"")
    fb.write_bytes(b"")

    fps_by_name = {"A001.MXF": "24", "B001.MXF": "25"}
    monkeypatch.setattr(bm, "_check_dependencies", lambda: None)
    monkeypatch.setattr(
        bm,
        "batch_mediainfo",
        lambda paths: {p: (fps_by_name[p.name], "4096 x 2160", "2026-10-21", "", p.name) for p in paths},
    )

    assert bm._main([str(roll_a), str(roll_b)]) == 0
    out = capsys.readouterr().out
    assert "A001.MXF" in out
    assert "B001.MXF" in out
    assert "Manual check required, some files have a different frame rate" in out


def test_invalid_path_among_multiple_fails_early(tmp_path, capsys):
    clip = tmp_path / "A001.MXF"
    clip.write_bytes(b"")
    missing = tmp_path / "does_not_exist"

    assert bm._main([str(clip), str(missing)]) == 1
    assert "is not a valid file or directory" in capsys.readouterr().err


def test_main_exits_when_required_dependencies_missing(tmp_path, monkeypatch, capsys):
    clip = tmp_path / "A001.MXF"
    clip.write_bytes(b"")
    monkeypatch.setattr(bm.shutil, "which", lambda _name: None)

    with pytest.raises(SystemExit) as exc:
        bm._main([str(clip)])
    assert exc.value.code == 1
    assert "Missing system dependencies" in capsys.readouterr().err


def test_print_summary_does_not_claim_match_when_active_field_unknown(capsys):
    bm._print_summary([("Unknown", "Unknown", "Unknown", "")], ["fps", "resolution", "date"])
    bm._print_summary([("Unknown", "Unknown", "2026-10-21", "")], ["fps", "resolution", "date"])
    assert capsys.readouterr().out == ""
