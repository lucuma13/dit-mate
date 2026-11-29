"""
Tests for the native BWF header reader and iXML file-family grouping.

These build real RIFF byte layouts - ``fmt``/``bext``/``iXML`` chunks in the
order real files put them - and run the real parser and the real ``mrl`` clip
discovery over them. No sample files or external tools are involved.
"""

import struct

import pytest

from dit_mate import mrl
from dit_mate._internal import bwf

# RIFF does not fix chunk order, so the reader must not depend on it. Both
# layouts below are exercised: metadata ahead of the audio, and iXML behind it.
_CHUNK_ORDER = ("JUNK", "bext", "iXML", "fmt ", "data")
_TRAILING_IXML_ORDER = ("bext", "fmt ", "data", "iXML")


def _chunk(chunk_id: bytes, body: bytes) -> bytes:
    """Wrap a body as a RIFF chunk, word-aligned per the spec."""
    pad = b"\x00" if len(body) & 1 else b""
    return chunk_id + struct.pack("<I", len(body)) + body + pad


#: Sample rate every fixture is written at.
_RATE = 48000


def _seconds(time: str) -> int:
    """Seconds since midnight for an ``HH:MM:SS`` fixture time."""
    h, m, s = (int(p) for p in time.split(":"))
    return h * 3600 + m * 60 + s


def _bext(
    date: str = "2026-07-29",
    time: str = "02:58:31",
    time_ref: int | None = None,
    length: int = 602,
) -> bytes:
    """
    Build a bext (BWF v0) with the fields we read populated.

    TimeReference defaults to the sample count that agrees exactly with
    OriginationTime, which is what a recorder writes. Pass ``time_ref`` to write
    a fraction into it, or to make it disagree; pass ``length`` to truncate the
    chunk short of a field.
    """
    body = bytearray(602)
    body[320:330] = date.encode("ascii").ljust(10, b"\x00")
    body[330:338] = time.encode("ascii").ljust(8, b"\x00")
    if time_ref is None:
        time_ref = _seconds(time) * _RATE
    struct.pack_into("<Q", body, 338, time_ref)
    return bytes(body[:length])


def _ixml(  # noqa: PLR0913 - mirrors the optional blocks a recorder may write
    family_uid: str,
    total_files: int,
    file_set_index: str,
    *,
    bext_mirror: tuple[str, str] | None = None,
    speed_samples: int | None = None,
    speed_rate: int | None = None,
) -> bytes:
    """
    Build an iXML body carrying a FILE_SET block, padded like a real one.

    FAMILY_NAME is included so the tests pin that it is stepped past
    untouched - mrl names families from their filenames. The ``<BEXT>`` and
    ``<SPEED>`` blocks are optional exactly as they are in the wild.
    """
    blocks = ""
    if bext_mirror is not None:
        date, time = bext_mirror
        blocks += (
            f"<BEXT><BWF_ORIGINATION_DATE>{date}</BWF_ORIGINATION_DATE>"
            f"<BWF_ORIGINATION_TIME>{time}</BWF_ORIGINATION_TIME></BEXT>"
        )
    if speed_samples is not None:
        # The count is split into halves exactly as the spec has it.
        blocks += (
            f"<SPEED><TIMESTAMP_SAMPLE_RATE>{speed_rate or _RATE}</TIMESTAMP_SAMPLE_RATE>"
            f"<TIMESTAMP_SAMPLES_SINCE_MIDNIGHT_HI>{speed_samples >> 32}"
            "</TIMESTAMP_SAMPLES_SINCE_MIDNIGHT_HI>"
            f"<TIMESTAMP_SAMPLES_SINCE_MIDNIGHT_LO>{speed_samples & 0xFFFFFFFF}"
            "</TIMESTAMP_SAMPLES_SINCE_MIDNIGHT_LO></SPEED>"
        )
    return (
        "<?xml version='1.0' encoding='UTF-8'?><BWFXML>"
        "<TAPE>26Y07M29</TAPE><SCENE>AUDIO</SCENE>"
        f"{blocks}"
        f"<FILE_SET>\n\t\t<TOTAL_FILES>{total_files}</TOTAL_FILES>\n\t\t"
        f"<FAMILY_UID>{family_uid}</FAMILY_UID>\n\t\t<FAMILY_NAME>21/33</FAMILY_NAME>\n\t\t"
        f"<FILE_SET_INDEX>{file_set_index}</FILE_SET_INDEX>\n\t</FILE_SET>"
        "</BWFXML>"
    ).encode() + b" " * 4096  # recorders pad iXML to a fixed reservation


def _fmt(channels: int) -> bytes:
    byte_rate = _RATE * channels * 3
    return struct.pack("<HHIIHH", 1, channels, _RATE, byte_rate, channels * 3, 24)


def write_wav(  # noqa: PLR0913 - a fixture builder needs a knob per header field
    path,
    *,
    channels: int = 1,
    family_uid: str | None = "UID000",
    total_files: int = 7,
    file_set_index: str = "1",
    date: str = "2026-07-29",
    time: str = "02:58:31",
    time_ref: int | None = None,
    bext_len: int = 602,
    with_bext: bool = True,
    bext_mirror: tuple[str, str] | None = None,
    speed_samples: int | None = None,
    speed_rate: int | None = None,
    chunk_order: tuple[str, ...] = _CHUNK_ORDER,
) -> None:
    """Write a minimal but valid BWF WAV at ``path``."""
    ixml = (
        _ixml(
            family_uid,
            total_files,
            file_set_index,
            bext_mirror=bext_mirror,
            speed_samples=speed_samples,
            speed_rate=speed_rate,
        )
        if family_uid
        else b""
    )
    parts = {
        "JUNK": _chunk(b"JUNK", b"\x00" * 28),
        "bext": _chunk(b"bext", _bext(date, time, time_ref, bext_len)) if with_bext else b"",
        "iXML": _chunk(b"iXML", ixml) if ixml else b"",
        "fmt ": _chunk(b"fmt ", _fmt(channels)),
        "data": _chunk(b"data", b"\x00" * 48),
    }
    body = b"WAVE" + b"".join(parts[name] for name in chunk_order)
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)


# ---------------------------------------------------------------------------
# Header parsing
# ---------------------------------------------------------------------------


def test_reads_all_fields_with_ixml_before_fmt(tmp_path):
    f = tmp_path / "AUDIOT01_01.wav"
    write_wav(f, family_uid="USSDV...000000", total_files=7, file_set_index="3")
    header = bwf.read_header(f)
    assert header is not None
    assert header.origination_date == "2026-07-29"
    assert header.origination_time == "02:58:31"
    assert header.family_uid == "USSDV...000000"
    assert header.total_files == 7
    assert header.file_set_index == "3"


def test_reads_ixml_written_after_the_data_chunk(tmp_path):
    # RIFF does not fix chunk order and the iXML reference file itself puts iXML
    # behind the audio, so the walk must step over data rather than stop.
    f = tmp_path / "trailing.wav"
    write_wav(f, family_uid="UID-TRAIL", file_set_index="A", chunk_order=_TRAILING_IXML_ORDER)
    header = bwf.read_header(f)
    assert header is not None
    assert header.family_uid == "UID-TRAIL"
    assert header.file_set_index == "A"


def test_poly_wav_reports_its_family(tmp_path):
    # Channel count must not gate FILE_SET parsing: per the spec a family can be
    # a pair of poly files, so a poly WAV's family has to be read.
    f = tmp_path / "poly.wav"
    write_wav(f, channels=8, family_uid="UID-POLY", file_set_index="A")
    header = bwf.read_header(f)
    assert header is not None
    assert header.family_uid == "UID-POLY"
    assert header.file_set_index == "A"


def test_letter_index_and_file_count_are_preserved(tmp_path):
    f = tmp_path / "dualpoly_A.wav"
    write_wav(f, channels=4, family_uid="UID-DP", total_files=2, file_set_index="A")
    header = bwf.read_header(f)
    assert header is not None
    assert header.file_set_index == "A"
    assert header.total_files == 2


@pytest.mark.parametrize("raw", ["", "notanumber"])
def test_non_numeric_total_files_is_treated_as_absent(tmp_path, raw):
    # Every iXML field is optional and readers must not assume one is present or
    # well-formed; a junk TOTAL_FILES must not raise or fabricate a count.
    f = tmp_path / "junk.wav"
    write_wav(f, family_uid="UID-J")
    data = f.read_bytes().replace(b"<TOTAL_FILES>7</TOTAL_FILES>", f"<TOTAL_FILES>{raw}</TOTAL_FILES>".encode())
    f.write_bytes(data)
    header = bwf.read_header(f)
    assert header is not None
    assert header.total_files is None


def test_missing_bext_leaves_timestamp_unset(tmp_path):
    f = tmp_path / "stripped.wav"
    write_wav(f, with_bext=False)
    header = bwf.read_header(f)
    assert header is not None
    assert not header.has_timestamp


def test_non_riff_and_truncated_files_return_none_or_partial(tmp_path):
    not_wav = tmp_path / "a.wav"
    not_wav.write_bytes(b"NOTARIFFFILE" + b"\x00" * 64)
    assert bwf.read_header(not_wav) is None

    # Truncated mid-chunk: parsing stops where the damage starts rather than
    # raising, so the caller just sees an unusable header.
    full = tmp_path / "b.wav"
    write_wav(full)
    truncated = tmp_path / "c.wav"
    truncated.write_bytes(full.read_bytes()[:40])
    header = bwf.read_header(truncated)
    assert header is None or not header.family_uid


def test_alternate_date_separators_normalize(tmp_path):
    f = tmp_path / "d.wav"
    write_wav(f, date="2026:07:29")
    header = bwf.read_header(f)
    assert header is not None
    assert header.origination_date == "2026-07-29"


# ---------------------------------------------------------------------------
# Sub-second time of day
# ---------------------------------------------------------------------------


def test_time_reference_refines_the_second_it_agrees_with(tmp_path):
    # A quarter second past 02:58:31, counted from midnight at the file rate.
    f = tmp_path / "quarter.wav"
    write_wav(f, time_ref=_seconds("02:58:31") * _RATE + _RATE // 4)
    header = bwf.read_header(f)
    assert header is not None
    assert header.origination_time == "02:58:31"
    assert header.sample_rate == _RATE
    assert header.subsecond == pytest.approx(0.25)


def test_time_reference_agreeing_exactly_gives_a_zero_fraction(tmp_path):
    # Not None: the recorder did tell us the file starts on the second, which
    # is different from not knowing where in the second it starts.
    f = tmp_path / "onthedot.wav"
    write_wav(f)
    header = bwf.read_header(f)
    assert header is not None
    assert header.subsecond == 0.0


def test_time_reference_disagreeing_with_the_clock_is_discarded(tmp_path):
    # Recorders exist that leave TimeReference at zero, or count it from
    # something other than midnight. Trusting one would silently reorder a
    # roll, so a whole second that contradicts OriginationTime yields nothing.
    f = tmp_path / "mismatch.wav"
    write_wav(f, time_ref=0)
    header = bwf.read_header(f)
    assert header is not None
    assert header.origination_time == "02:58:31"
    assert header.subsecond is None


def test_time_reference_past_midnight_folds_back_to_the_day(tmp_path):
    # A count that has run past a full day still names a time of day.
    f = tmp_path / "wrapped.wav"
    write_wav(f, time_ref=(86400 + _seconds("02:58:31")) * _RATE + _RATE // 2)
    header = bwf.read_header(f)
    assert header is not None
    assert header.subsecond == pytest.approx(0.5)


def test_bext_too_short_for_a_time_reference_still_yields_date_and_time(tmp_path):
    # A bext truncated between OriginationTime and TimeReference must degrade to
    # second resolution rather than being thrown away entirely.
    f = tmp_path / "short.wav"
    write_wav(f, bext_len=338)
    header = bwf.read_header(f)
    assert header is not None
    assert header.origination_date == "2026-07-29"
    assert header.origination_time == "02:58:31"
    assert header.subsecond is None


def test_unknown_sample_rate_makes_the_sample_count_unusable(tmp_path):
    # Without fmt there is nothing to divide the count by, so no fraction can
    # be derived - but the second-resolution clock is untouched.
    f = tmp_path / "nofmt.wav"
    write_wav(f, chunk_order=("bext", "iXML", "data"))
    header = bwf.read_header(f)
    assert header is not None
    assert header.origination_time == "02:58:31"
    assert header.sample_rate is None
    assert header.subsecond is None


# ---------------------------------------------------------------------------
# iXML as a fallback for a stripped bext
# ---------------------------------------------------------------------------


def test_ixml_mirror_supplies_the_timestamp_when_bext_is_gone(tmp_path):
    # A post tool that rewrapped the file and dropped bext leaves iXML's own
    # BEXT block as the only record of when this was recorded.
    f = tmp_path / "rewrapped.wav"
    write_wav(f, with_bext=False, bext_mirror=("2026-07-29", "04:11:09"))
    header = bwf.read_header(f)
    assert header is not None
    assert header.has_timestamp
    assert header.origination_date == "2026-07-29"
    assert header.origination_time == "04:11:09"


def test_ixml_speed_supplies_the_fraction_when_bext_is_gone(tmp_path):
    f = tmp_path / "rewrapped_speed.wav"
    write_wav(
        f,
        with_bext=False,
        bext_mirror=("2026-07-29", "04:11:09"),
        speed_samples=_seconds("04:11:09") * _RATE + _RATE // 8,
    )
    header = bwf.read_header(f)
    assert header is not None
    assert header.subsecond == pytest.approx(0.125)


def test_ixml_speed_is_counted_in_its_own_declared_rate(tmp_path):
    # TIMESTAMP_SAMPLE_RATE need not be the file's rate - pull-down separates
    # them - so the count has to be divided by the rate iXML declared.
    f = tmp_path / "pulldown.wav"
    write_wav(
        f,
        with_bext=False,
        bext_mirror=("2026-07-29", "04:11:09"),
        speed_samples=_seconds("04:11:09") * 47952 + 47952 // 2,
        speed_rate=47952,
    )
    header = bwf.read_header(f)
    assert header is not None
    assert header.sample_rate == 47952
    assert header.subsecond == pytest.approx(0.5)


def test_bext_chunk_outranks_the_ixml_mirror(tmp_path):
    # Both present and disagreeing: bext is the more direct source and wins.
    f = tmp_path / "both.wav"
    write_wav(f, date="2026-07-29", time="02:58:31", bext_mirror=("1999-01-01", "23:59:59"))
    header = bwf.read_header(f)
    assert header is not None
    assert header.origination_date == "2026-07-29"
    assert header.origination_time == "02:58:31"


def test_a_high_half_extends_the_sample_count_past_32_bits(tmp_path):
    # HI is only meaningful at rates that overflow a u32 within a day, but the
    # halves must be recombined rather than the high one ignored.
    f = tmp_path / "wide.wav"
    samples = _seconds("04:11:09") * _RATE + _RATE // 4
    write_wav(f, with_bext=False, bext_mirror=("2026-07-29", "04:11:09"), speed_samples=samples)
    header = bwf.read_header(f)
    assert header is not None
    assert header.samples_since_midnight == samples


# ---------------------------------------------------------------------------
# iXML family grouping in mrl
# ---------------------------------------------------------------------------

_CHANNELS = ("01", "02", "03", "08", "09", "L", "R")


def _write_take_folder(root, take: str, uid: str, *, channels=_CHANNELS, total_files=7, **kw):
    """Write one take as a recorder would: a folder of per-channel monos."""
    folder = root / take
    folder.mkdir(parents=True)
    for i, ch in enumerate(channels, start=1):
        write_wav(folder / f"{take}_{ch}.wav", family_uid=uid, total_files=total_files, file_set_index=str(i), **kw)
    return folder


def test_mono_family_in_take_folder_collapses_to_one_clip(tmp_path):
    _write_take_folder(tmp_path, "AUDIOT01", "UID-A", time="02:58:31")
    _write_take_folder(tmp_path, "AUDIOT10", "UID-B", time="12:00:45")

    clips, issues = mrl.find_clips(tmp_path)
    assert not issues
    assert len(clips) == 2
    assert sorted(c.name for c in clips) == ["AUDIOT01", "AUDIOT10"]
    # Every channel file stays attached, so the roll size is unaffected.
    assert all(len(c.files) == 7 for c in clips)
    assert mrl.first_last_clips(clips) == ("AUDIOT01", "AUDIOT10")


def test_flat_layout_groups_by_family_uid(tmp_path):
    # No per-take folders: every take's files sit side by side, so the take
    # name has to come from the common filename prefix.
    for i, ch in enumerate(_CHANNELS, start=1):
        write_wav(tmp_path / f"AUDIOT01_{ch}.wav", family_uid="UID-A", file_set_index=str(i))
        write_wav(tmp_path / f"AUDIOT02_{ch}.wav", family_uid="UID-B", file_set_index=str(i), time="03:55:55")

    clips, issues = mrl.find_clips(tmp_path)
    assert not issues
    assert sorted(c.name for c in clips) == ["AUDIOT01", "AUDIOT02"]


def test_dual_poly_family_collapses_to_one_clip(tmp_path):
    # A 4+2 six-channel take delivered as a 4-channel iso file plus a stereo mix
    # file, TOTAL_FILES=2, lettered indexes. Both members are poly, so a
    # channels==1 gate would miss this entirely.
    folder = tmp_path / "SC21_TK33"
    folder.mkdir()
    write_wav(folder / "SC21_TK33_iso.wav", channels=4, family_uid="UID-DP", total_files=2, file_set_index="A")
    write_wav(folder / "SC21_TK33_mix.wav", channels=2, family_uid="UID-DP", total_files=2, file_set_index="B")

    clips, issues = mrl.find_clips(tmp_path)
    assert not issues
    assert [c.name for c in clips] == ["SC21_TK33"]
    assert len(clips[0].files) == 2
    # Lettered FILE_SET_INDEX decides member order: A before B.
    assert [f.stem for f in clips[0].files] == ["SC21_TK33_iso", "SC21_TK33_mix"]


def test_unrelated_poly_wavs_with_distinct_families_stay_separate(tmp_path):
    # One poly file per take, each its own single-file family, must remain one
    # clip per file.
    for i, name in enumerate(("SC01_TK1", "SC01_TK2", "SC02_TK1"), start=1):
        write_wav(tmp_path / f"{name}.wav", channels=8, family_uid=f"UID-{i}", total_files=1)

    clips, issues = mrl.find_clips(tmp_path)
    assert not issues
    assert sorted(c.name for c in clips) == ["SC01_TK1", "SC01_TK2", "SC02_TK1"]
    assert all(len(c.files) == 1 for c in clips)


def test_two_member_family_name_trims_to_token_boundary(tmp_path):
    # The common prefix of AUDIOT01_01 and AUDIOT01_02 is "AUDIOT01_0";
    # the name must be trimmed back to a whole token.
    folder = tmp_path / "ROLL"
    folder.mkdir()
    write_wav(folder / "AUDIOT01_01.wav", family_uid="UID-A", total_files=2, file_set_index="1")
    write_wav(folder / "AUDIOT01_02.wav", family_uid="UID-A", total_files=2, file_set_index="2")

    clips, _ = mrl.find_clips(tmp_path)
    assert [c.name for c in clips] == ["AUDIOT01"]


def test_wavs_without_ixml_are_not_grouped(tmp_path):
    # No FAMILY_UID means no evidence, so nothing is merged.
    for ch in ("01", "02"):
        write_wav(tmp_path / f"AUDIOT01_{ch}.wav", family_uid=None)

    clips, _ = mrl.find_clips(tmp_path)
    assert sorted(c.name for c in clips) == ["AUDIOT01_01", "AUDIOT01_02"]


def test_single_file_family_keeps_its_own_stem(tmp_path):
    write_wav(tmp_path / "AUDIOT01_01.wav", family_uid="UID-A", total_files=1, file_set_index="1")
    clips, issues = mrl.find_clips(tmp_path)
    assert [c.name for c in clips] == ["AUDIOT01_01"]
    assert not issues


def test_incomplete_family_is_flagged_but_still_grouped(tmp_path):
    # Recorder declared 7 files; only 5 are here.
    _write_take_folder(tmp_path, "AUDIOT01", "UID-A", channels=("01", "02", "03", "L", "R"), total_files=7)

    clips, issues = mrl.find_clips(tmp_path)
    assert [c.name for c in clips] == ["AUDIOT01"]
    assert len(issues) == 1
    assert "declares TOTAL_FILES=7 but 5 files" in issues[0].message


def test_incomplete_family_withholds_roll_until_forced(tmp_path, capsys):
    _write_take_folder(tmp_path, "AUDIOT01", "UID-A", channels=("01", "L"), total_files=7)
    _write_take_folder(tmp_path, "AUDIOT02", "UID-B", total_files=7, time="03:55:55")

    exit_code = mrl._main(["-flc", str(tmp_path)])
    out = capsys.readouterr()
    assert exit_code == 1
    assert "declares TOTAL_FILES=7 but 2 files" in out.err
    assert "override with --force" in out.err
    assert "AUDIOT02" not in out.out

    # --force: the DIT has looked, so the grouped names are reported.
    assert mrl._main(["-flc", "--force", str(tmp_path)]) == 0
    forced = capsys.readouterr()
    assert "AUDIOT01" in forced.out
    assert "AUDIOT02" in forced.out


def test_stray_r3d_still_withholds_roll_output(tmp_path, capsys):
    _write_take_folder(tmp_path, "AUDIOT01", "UID-A")
    (tmp_path / "AUDIOT01" / "stray.R3D").write_bytes(b"\x00" * 16)

    exit_code = mrl._main(["-flc", str(tmp_path)])
    out = capsys.readouterr()
    assert exit_code == 1
    assert "stray .R3D" in out.err


def test_family_sorts_by_its_earliest_member(tmp_path):
    # The family belongs where its earliest member starts.
    early = tmp_path / "PUNCHED"
    early.mkdir()
    # Index 1 is the late punch-in; index 2 ran from the top of the take.
    write_wav(early / "PUNCHED_01.wav", family_uid="UID-P", total_files=2, file_set_index="1", time="09:30:00")
    write_wav(early / "PUNCHED_02.wav", family_uid="UID-P", total_files=2, file_set_index="2", time="08:00:00")
    _write_take_folder(tmp_path, "LATER", "UID-L", total_files=7, time="09:00:00")

    clips, _ = mrl.find_clips(tmp_path)
    assert mrl.first_last_clips(clips) == ("PUNCHED", "LATER")


# ---------------------------------------------------------------------------
# Sub-second ordering in mrl
# ---------------------------------------------------------------------------


def test_takes_inside_one_second_order_by_their_fraction(tmp_path):
    # Two takes the recorder's second-resolution clock calls simultaneous. The
    # names are deliberately reverse-alphabetical to the recording order, so an
    # accidental fallback to sorting by name would fail this.
    second = _seconds("02:58:31") * _RATE
    write_wav(tmp_path / "TAKE_B.wav", family_uid="UID-1", total_files=1, time_ref=second + 100)
    write_wav(tmp_path / "TAKE_A.wav", family_uid="UID-2", total_files=1, time_ref=second + 40000)

    clips, _ = mrl.find_clips(tmp_path)
    assert mrl.first_last_clips(clips) == ("TAKE_B", "TAKE_A")


def test_a_file_without_a_fraction_sorts_first_within_its_second(tmp_path):
    # An unknown fraction is treated as zero rather than being promoted above
    # files that did declare one.
    second = _seconds("02:58:31") * _RATE
    write_wav(tmp_path / "KNOWN.wav", family_uid="UID-1", total_files=1, time_ref=second + 24000)
    write_wav(tmp_path / "UNKNOWN.wav", family_uid="UID-2", total_files=1, bext_len=338)

    clips, _ = mrl.find_clips(tmp_path)
    assert mrl.first_last_clips(clips) == ("UNKNOWN", "KNOWN")


def test_sort_key_matches_the_shape_of_the_mtime_fallback(tmp_path):
    # Keys are compared as plain strings, so the fraction has to be formatted
    # to the same six digits the mtime fallback's %f produces.
    embedded = tmp_path / "embedded.wav"
    write_wav(embedded, family_uid="UID-1", total_files=1, time_ref=_seconds("02:58:31") * _RATE + 24000)
    keys = mrl._audio_sort_keys([embedded])
    assert keys[embedded] == "2026-07-29T02:58:31.500000"


def test_mrl_discovers_braw_clips(tmp_path):
    (tmp_path / "A001_09081923_C019.braw").write_bytes(b"")
    (tmp_path / "A001_09081933_C027.BRAW").write_bytes(b"")

    clips, issues = mrl.find_clips(tmp_path)
    assert issues == []
    assert [c.name for c in clips] == ["A001_09081923_C019", "A001_09081933_C027"]
    assert all(c.kind == "video" for c in clips)


def test_mrl_sanitizes_tabs_and_newlines_in_tsv_cells(tmp_path):
    clip_path = tmp_path / "clip.mp4"
    clip_path.write_bytes(b"")
    clips = [mrl.Clip(name="A001\tclip\nname", files=(clip_path,), anchor=clip_path, kind="video")]

    cells = mrl._raw_row("ROLL\t01", tmp_path, clips, ["roll", "first", "last", "n"], ["first", "last", "n"])
    assert cells == ["ROLL 01", "A001 clip name", "A001 clip name", "1"]
    tsv = mrl._clipboard_tsv([("ROLL\t01", cells)])
    assert tsv.count("\t") == 3
    assert "\n" not in tsv
