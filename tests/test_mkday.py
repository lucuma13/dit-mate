"""Tests for mkday preset validation and destination path-containment guards."""

from datetime import UTC, datetime

import pytest

from dit_mate import mkday

# ---------------------------------------------------------------------------
# _validate_preset
# ---------------------------------------------------------------------------


def test_validate_preset_accepts_valid_config():
    cfg = {
        "aliases": ["ex"],
        "prefix_path": "PRODUCTION/RUSHES/",
        "day_folder_format": "{YYYYMMDD}_DAY{day}",
        "day_padding": 2,
        "subfolders": ["AUDIO", "CAMERA/A_CAM", "CAMERA\\B_CAM", "..hidden", "v1..2"],
    }
    assert mkday._validate_preset("example", cfg) == []


def test_validate_preset_accepts_empty_prefix_and_subfolders():
    cfg = {"day_folder_format": "{YYYYMMDD}", "prefix_path": "", "subfolders": []}
    assert mkday._validate_preset("minimal", cfg) == []


@pytest.mark.parametrize(
    "bad_prefix",
    [
        "../ESCAPE",
        "A/../../ESCAPE",
        "A\\..\\..\\ESCAPE",
        "..",
        ".",
        "./A",
        "/etc/passwd",
        "\\Windows\\System32",
        "\\\\server\\share",
        "C:\\Windows",
        "C:relative",
        "A\x00B",
    ],
)
def test_validate_preset_rejects_unsafe_prefix_path(bad_prefix):
    cfg = {"day_folder_format": "{YYYYMMDD}", "prefix_path": bad_prefix}
    errors = mkday._validate_preset("bad", cfg)
    assert len(errors) == 1
    assert "prefix_path" in errors[0]


@pytest.mark.parametrize(
    "bad_sub",
    [
        "",
        "../ESCAPE",
        "CAMERA/../../ESCAPE",
        "CAMERA\\..\\..\\ESCAPE",
        "..",
        ".",
        "/abs/escape",
        "\\escape",
        "C:\\escape",
        "C:escape",
        "AUDIO\x00",
    ],
)
def test_validate_preset_rejects_unsafe_subfolder(bad_sub):
    cfg = {"day_folder_format": "{YYYYMMDD}", "subfolders": ["AUDIO", bad_sub]}
    errors = mkday._validate_preset("bad", cfg)
    assert len(errors) == 1
    assert "subfolders" in errors[0]


def test_validate_preset_rejects_bad_types():
    cfg = {
        "day_folder_format": 123,
        "prefix_path": ["A", "B"],
        "day_padding": True,
        "subfolders": ["AUDIO", 42],
        "aliases": "not-a-list",
    }
    errors = mkday._validate_preset("bad", cfg)
    assert len(errors) == 5


# ---------------------------------------------------------------------------
# resolve_base_path & create_structure (defense in depth)
# ---------------------------------------------------------------------------


def test_resolve_base_path_normalises_separators(tmp_path):
    base, existed = mkday.resolve_base_path(tmp_path, {"prefix_path": "PROD\\RUSHES"})
    assert base == tmp_path / "PROD" / "RUSHES"
    assert existed is False


@pytest.mark.parametrize("bad_prefix", ["../ESCAPE", "A/../../ESCAPE", "/abs/escape", "C:\\escape"])
def test_resolve_base_path_blocks_escape(tmp_path, bad_prefix):
    with pytest.raises(ValueError, match="prefix_path"):
        mkday.resolve_base_path(tmp_path, {"prefix_path": bad_prefix})


def test_create_structure_creates_day_and_nested_subfolders(tmp_path):
    day_path = mkday.create_structure(tmp_path, "20261129_DAY01", ["AUDIO", "CAMERA/A_CAM", "CAMERA\\B_CAM"])
    assert day_path == tmp_path / "20261129_DAY01"
    assert (day_path / "AUDIO").is_dir()
    assert (day_path / "CAMERA" / "A_CAM").is_dir()
    assert (day_path / "CAMERA" / "B_CAM").is_dir()


def test_create_structure_creates_day_folder_when_subfolders_empty(tmp_path):
    day_path = mkday.create_structure(tmp_path, "20261129_DAY01", [])
    assert day_path.is_dir()


@pytest.mark.parametrize("bad_day", ["", "   ", ".", "..", "2026/11/29", "2026\\11\\29", "C:DAY01", "DAY\x001"])
def test_create_structure_blocks_unsafe_day_folder_name(tmp_path, bad_day):
    with pytest.raises(ValueError, match="day_folder_format"):
        mkday.create_structure(tmp_path, bad_day, ["AUDIO"])
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("bad_sub", ["../ESCAPE", "CAMERA/../../ESCAPE", "/abs/escape", "C:\\escape", "..", ".", ""])
def test_create_structure_blocks_escaping_subfolders_before_creating_anything(tmp_path, bad_sub):
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(ValueError, match="subfolders"):
        mkday.create_structure(dest, "20261129_DAY01", ["AUDIO", bad_sub])
    # Validation must fail before creating day_path or any sibling folder.
    assert list(dest.iterdir()) == []
    assert list(tmp_path.iterdir()) == [dest]


# ---------------------------------------------------------------------------
# _main day_folder_name guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fmt", "expect_sep_hint"),
    [
        ("..", False),
        (".", False),
        ("", False),
        ("{D/M/YYYY}", True),
    ],
)
def test_main_rejects_unsafe_day_folder_format(monkeypatch, tmp_path, fmt, expect_sep_hint):
    preset = {
        "p": {
            "aliases": [],
            "prefix_path": "",
            "day_folder_format": fmt,
            "day_padding": 0,
            "subfolders": ["AUDIO"],
        }
    }
    monkeypatch.setattr(mkday, "load_presets", lambda: preset)
    monkeypatch.setattr(mkday.sys, "argv", ["mkday", "-p", "p", str(tmp_path)])
    with pytest.raises(SystemExit) as excinfo:
        mkday._main()
    msg = str(excinfo.value)
    assert "mkday -E" in msg
    assert ("Use date separators" in msg) is expect_sep_hint
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# Preset lookup, date/day formatting & multi-drive pre-flight
# ---------------------------------------------------------------------------


def test_resolve_preset_matches_key_and_aliases_case_insensitively():
    presets = {
        "example_preset": {"aliases": ["Example", "EX1"]},
        "other": {"aliases": []},
    }
    assert mkday.resolve_preset("EXAMPLE_PRESET", presets) == "example_preset"
    assert mkday.resolve_preset("  ex1 ", presets) == "example_preset"
    with pytest.raises(ValueError, match="Unknown preset"):
        mkday.resolve_preset("missing", presets)


def test_expand_date_tokens_and_build_day_folder_name(monkeypatch):
    fixed = datetime(2026, 5, 4, 9, 30, tzinfo=UTC)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    monkeypatch.setattr(mkday, "datetime", _FixedDatetime)

    assert mkday._expand_date_tokens("{YYYYMMDD}_{YY-M-D}_{unknown}", fixed) == "20260504_26-5-4_{unknown}"

    cfg = {"day_folder_format": "{YYYYMMDD}_DAY{day}", "day_padding": 2}
    assert mkday.build_day_folder_name(cfg, 3) == "20260504_DAY03"
    assert mkday.build_day_folder_name(cfg, 0) == "20260504_DAY00"
    assert mkday.build_day_folder_name({"day_folder_format": "{YYYY-MM-DD}_PREP{day}", "day_padding": 0}, -1) == (
        "2026-05-04_PREP-1"
    )
    assert mkday.build_day_folder_name({"day_folder_format": "{YYYYMMDD}", "day_padding": 2}, None) == "20260504"


def test_create_day_folders_aborts_all_drives_if_any_destination_already_exists(tmp_path):
    drive1 = tmp_path / "drive1"
    drive2 = tmp_path / "drive2"
    drive1.mkdir()
    (drive2 / "PROD" / "20260504_DAY01").mkdir(parents=True)

    cfg = {"prefix_path": "PROD"}
    with pytest.raises(SystemExit) as excinfo:
        mkday._create_day_folders([drive1, drive2], cfg, "prod", "20260504_DAY01", ["AUDIO", "CAMERA"])

    assert "already exists" in str(excinfo.value)
    # Drive 1 must remain completely untouched (no partial run).
    assert list(drive1.iterdir()) == []
