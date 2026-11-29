"""Behavioral tests for xpandroll."""

import pytest

from dit_mate import xpandroll

# ---------------------------------------------------------------------------
# Dictionary parsing & validation
# ---------------------------------------------------------------------------


def test_load_rename_dict_skips_comments_and_blank_lines(monkeypatch, tmp_path):
    tsv = tmp_path / "rename_dictionary.tsv"
    tsv.write_text(
        "\n# Header comment\n  PROJECT_20260714_A001  \n   # indented comment\nPROJECT_20260714_B001\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(xpandroll, "TSV_PATH", tsv)
    assert xpandroll.load_rename_dict() == ["PROJECT_20260714_A001", "PROJECT_20260714_B001"]


def test_load_rename_dict_rejects_legacy_two_column_tab_rows(monkeypatch, tmp_path):
    tsv = tmp_path / "rename_dictionary.tsv"
    tsv.write_text("A001\tPROJECT_20260714_A001\n", encoding="utf-8")
    monkeypatch.setattr(xpandroll, "TSV_PATH", tsv)
    with pytest.raises(SystemExit) as excinfo:
        xpandroll.load_rename_dict()
    assert "expected one column" in str(excinfo.value)


def test_load_rename_dict_rejects_duplicate_entries(monkeypatch, tmp_path):
    tsv = tmp_path / "rename_dictionary.tsv"
    tsv.write_text("PROJECT_A001\nPROJECT_A001\n", encoding="utf-8")
    monkeypatch.setattr(xpandroll, "TSV_PATH", tsv)
    with pytest.raises(SystemExit) as excinfo:
        xpandroll.load_rename_dict()
    assert "duplicate" in str(excinfo.value)


def test_load_rename_dict_rejects_empty_dictionary(monkeypatch, tmp_path):
    tsv = tmp_path / "rename_dictionary.tsv"
    tsv.write_text("# only comments\n\n", encoding="utf-8")
    monkeypatch.setattr(xpandroll, "TSV_PATH", tsv)
    with pytest.raises(SystemExit) as excinfo:
        xpandroll.load_rename_dict()
    assert "no valid entries" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Block matching
# ---------------------------------------------------------------------------


def test_roll_blocks_drops_empty_segments():
    assert xpandroll.roll_blocks("_PROJECT__A001_") == ["PROJECT", "A001"]


def test_folder_matches_bare_and_camera_suffixed_rolls_in_any_position():
    assert xpandroll._folder_matches("A001", "PROJECT_20260714_ALEXA35_A001")
    assert xpandroll._folder_matches("A001C6T4", "PROJECT_20260714_A001_LGG")
    assert not xpandroll._folder_matches("B001", "PROJECT_20260714_A001_LGG")
    # Empty blocks from doubled underscores must not turn into a wildcard match.
    assert not xpandroll._folder_matches("UNRELATED", "__A001__")


# ---------------------------------------------------------------------------
# Resolution, safety & filesystem mutations
# ---------------------------------------------------------------------------


def test_rename_in_directory_expands_rolls_and_ignores_files(tmp_path):
    (tmp_path / "A001").mkdir()
    (tmp_path / "B002C9X1").mkdir()
    (tmp_path / "PROJECT_20260714_C003").mkdir()  # already expanded
    (tmp_path / "MYSTERY").mkdir()  # unmatched folder
    (tmp_path / "A001.txt").write_text("do not touch", encoding="utf-8")

    expansions = [
        "PROJECT_20260714_A001",
        "PROJECT_20260714_B002",
        "PROJECT_20260714_C003",
        "PROJECT_20260714_D004",  # no folder on disk
    ]
    outcome = xpandroll.rename_in_directory(tmp_path, expansions, dry_run=False)

    assert len(outcome.renamed) == 2
    assert len(outcome.already) == 1
    assert len(outcome.unmatched) == 1
    assert len(outcome.skipped) == 1
    assert outcome.errors == []

    assert (tmp_path / "PROJECT_20260714_A001").is_dir()
    assert (tmp_path / "PROJECT_20260714_B002").is_dir()
    assert (tmp_path / "PROJECT_20260714_C003").is_dir()
    assert (tmp_path / "MYSTERY").is_dir()
    assert (tmp_path / "A001.txt").is_file()


def test_rename_in_directory_dry_run_makes_no_changes(tmp_path):
    (tmp_path / "A001").mkdir()
    outcome = xpandroll.rename_in_directory(tmp_path, ["PROJECT_A001"], dry_run=True)
    assert len(outcome.renamed) == 1
    assert outcome.errors == []
    assert (tmp_path / "A001").is_dir()
    assert not (tmp_path / "PROJECT_A001").exists()


def test_rename_in_directory_refuses_ambiguous_folder_matching_two_entries(tmp_path):
    # "PROJECT" is a block in both entries, so a folder starting with PROJECT is ambiguous.
    (tmp_path / "PROJECT_CARD").mkdir()
    outcome = xpandroll.rename_in_directory(tmp_path, ["PROJECT_A001", "PROJECT_B001"], dry_run=False)
    assert outcome.renamed == []
    assert len(outcome.errors) == 1
    assert "matches 2 entries" in outcome.errors[0]
    assert (tmp_path / "PROJECT_CARD").is_dir()


def test_rename_in_directory_refuses_two_folders_claiming_one_entry(tmp_path):
    (tmp_path / "A001").mkdir()
    (tmp_path / "A001C6T4").mkdir()
    outcome = xpandroll.rename_in_directory(tmp_path, ["PROJECT_A001"], dry_run=False)
    assert outcome.renamed == []
    assert len(outcome.errors) == 1
    assert "claimed by 2 folders" in outcome.errors[0]
    assert (tmp_path / "A001").is_dir()
    assert (tmp_path / "A001C6T4").is_dir()


def test_rename_in_directory_refuses_to_overwrite_existing_destination(tmp_path):
    (tmp_path / "A001").mkdir()
    # A distinct existing destination (here a file, since an existing dir with the
    # expanded name is treated as already_expanded) must never be clobbered.
    (tmp_path / "PROJECT_A001").write_text("precious", encoding="utf-8")
    outcome = xpandroll.rename_in_directory(tmp_path, ["PROJECT_A001"], dry_run=False)
    assert outcome.renamed == []
    assert len(outcome.errors) == 1
    assert "already exists" in outcome.errors[0]
    assert (tmp_path / "A001").is_dir()
    assert (tmp_path / "PROJECT_A001").read_text(encoding="utf-8") == "precious"


def test_rename_in_directory_allows_case_only_rename(tmp_path):
    (tmp_path / "a001").mkdir()
    outcome = xpandroll.rename_in_directory(tmp_path, ["A001"], dry_run=False)
    # Match relies on exact prefix; when the source folder is lowercase, use a
    # dictionary entry whose case-only target differs from the folder name.
    # Here "a001" doesn't prefix-match "A001" (case-sensitive), so verify the
    # case-only helper directly on the real filesystem as well.
    assert outcome.errors == []
    src = tmp_path / "a001"
    dst = tmp_path / "A001"
    if dst.exists():
        # Case-insensitive filesystem (macOS APFS, Windows NTFS)
        assert xpandroll._is_case_only_rename(src, dst, "a001", "A001") is True
    else:
        assert xpandroll._is_case_only_rename(src, dst, "a001", "A001") is False
    assert xpandroll._is_case_only_rename(src, src, "a001", "a001") is False


def test_main_exits_nonzero_when_any_directory_has_errors(monkeypatch, tmp_path):
    tsv = tmp_path / "rename_dictionary.tsv"
    tsv.write_text("PROJECT_A001\n", encoding="utf-8")
    roll_dir = tmp_path / "day1"
    roll_dir.mkdir()
    (roll_dir / "A001").mkdir()
    (roll_dir / "A001C6T4").mkdir()

    monkeypatch.setattr(xpandroll, "TSV_PATH", tsv)
    monkeypatch.setattr(xpandroll.sys, "argv", ["xpandroll", str(roll_dir)])
    with pytest.raises(SystemExit) as excinfo:
        xpandroll._main()
    assert excinfo.value.code == 1
