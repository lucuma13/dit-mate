#!/usr/bin/env python3

# xpandroll - Batch-rename roll directories from a TSV dictionary

"""
`xpandroll` reads a single-column TSV file located in the user configuration
directory and renames every matching directory (top-level only, files are
ignored) inside one or more target directories.

Each row is one expanded roll name. The roll number is one of its '_'-separated
blocks, in any position, e.g. the 'A001' in

    PROJECT_20260714_ALEXA35_A001
    PROJECT_20260714_A001_LGG

The folder to rename is found by scanning the target directory: a folder matches
when its name starts with any block of the expanded name. So each row above
renames a folder called 'A001' - a card volume renamed by hand before offload -
and equally one called 'A001C6T4', named by the camera itself, which appends
characters to the roll number to avoid collisions.

A folder matching more than one row (or a row claimed by more than one folder)
is reported as an error and left alone.

Rows in the TSV starting with '#' are treated as comments and skipped. Blank
lines are also skipped.

Example:

    xpandroll /path/to/day1 /path/to/day1_backup

The script is dry-run safe: pass --dry-run (-n) to preview what would happen
without touching the filesystem.
"""

# Copyright (c) 2026 Luis Gómez Gutiérrez. License: MIT.

import argparse
import importlib.metadata
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dit_mate._internal.config import CONFIG_DIR
from dit_mate._internal.openers import maybe_open_config
from dit_mate._internal.signals import run_gracefully
from dit_mate._internal.utils import resolve_target_dirs
from dit_mate.update_checker import run_with_update_check

# -----------------------------------------------------------------------------
# Version
# -----------------------------------------------------------------------------

try:
    __version__ = importlib.metadata.version("dit-mate")
except importlib.metadata.PackageNotFoundError:  # pragma: no cover
    __version__ = "unknown"

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TSV_FILENAME = "rename_dictionary.tsv"
TSV_PATH = CONFIG_DIR / TSV_FILENAME

# ---------------------------------------------------------------------------
# TSV Lifecycle & Parsing
# ---------------------------------------------------------------------------


def ensure_tsv_exists() -> None:
    """Verify the TSV dictionary exists, or create a blank one if missing."""
    if not TSV_PATH.exists():
        try:
            TSV_PATH.parent.mkdir(parents=True, exist_ok=True)
            TSV_PATH.write_text("", encoding="utf-8")
            print(f"✨  Created new blank dictionary file: {TSV_PATH}")
        except OSError as exc:
            sys.exit(f"❌  Failed to create dictionary file: {exc}")


def _validate_expansion(name: str, lineno: int, seen: dict[str, int]) -> str | None:
    """
    Return an error message for one row, or None if it's valid.

    The roll number can be any '_'-separated block, so it can't be singled out
    at load time; two rows that would match the same folder are caught when
    scanning the directory instead. Here we only reject exact duplicate rows.
    """
    if name in seen:
        return f"  Line {lineno}: duplicate name '{name}' (already used on line {seen[name]})"
    return None


def load_rename_dict() -> list[str]:
    """
    Parse the TSV file into a list of expanded names.

    Each row is one expanded name; the folder it renames is matched against the
    target directory at rename time. Skips blank lines and lines whose first
    non-whitespace character is '#'. Raises SystemExit on any structural error.
    """
    expansions: list[str] = []
    errors: list[str] = []
    seen: dict[str, int] = {}

    try:
        text = TSV_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        sys.exit(f"❌  Cannot read TSV file: {exc}")

    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "\t" in line:
            errors.append(
                f"  Line {lineno}: expected one column (the expanded name), got a tab: {raw!r}\n"
                f"           The old 'old<TAB>new' form is gone - keep only the expanded name."
            )
            continue

        error = _validate_expansion(line, lineno, seen)
        if error:
            errors.append(error)
            continue
        seen[line] = lineno
        expansions.append(line)

    if errors:
        sys.exit(f"❌  Errors in TSV file {TSV_PATH}:\n" + "\n".join(errors))

    if not expansions:
        sys.exit(
            f"❌  TSV file contains no valid entries: {TSV_PATH}\n"
            f"    Run 'xpandroll -O' to add entries to the dictionary."
        )

    return expansions


# ---------------------------------------------------------------------------
# Rename logic
# ---------------------------------------------------------------------------


@dataclass
class Outcome:
    """
    What happened to each folder, as human-readable lines.

    ``unmatched`` is a folder on disk the dictionary doesn't cover; ``skipped``
    is a dictionary entry with no folder on disk. Both are non-events, but the
    first is worth printing without -v - it's an un-expanded roll.
    """

    renamed: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def merge(self, other: "Outcome") -> None:
        self.renamed += other.renamed
        self.already += other.already
        self.skipped += other.skipped
        self.unmatched += other.unmatched
        self.errors += other.errors


def roll_blocks(expanded: str) -> list[str]:
    """
    The '_'-separated blocks of an expanded name, any of which may be the roll.

    ``PROJECT_20260714_ALEXA35_A001`` → ``['PROJECT', '20260714', 'ALEXA35',
    'A001']``. The roll number isn't fixed to a position, so every block is a
    candidate; a name with no underscore is a single block.

    Empty blocks - from a leading, trailing, or doubled underscore - are
    dropped: ``startswith('')`` is true for every folder, so keeping them
    would match the whole directory.
    """
    return [block for block in expanded.split("_") if block]


def _folder_matches(folder: str, expanded: str) -> bool:
    """
    True when ``folder`` is the on-disk roll for ``expanded``.

    Cards are offloaded either from a volume renamed by hand (e.g. ``A001``) or
    from one the camera named itself (e.g. ``A001C6T4``). The roll can be any
    block of the expanded name, so the folder matches when it starts with any of
    them - the prefix test covers both offload styles without knowing how many
    characters the camera adds, or which block is the roll.

    A folder that spuriously prefixes a non-roll block (a date, the project) is
    possible; when that makes the folder match two entries it is reported and
    skipped rather than renamed, so a dry run is the way to catch it.
    """
    return any(folder.startswith(block) for block in roll_blocks(expanded))


def resolve_expansions(directory: Path, expansions: list[str]) -> tuple[list[tuple[str, str]], Outcome]:
    """
    Match the directory's folders against the dictionary's expanded names.

    Returns the resolved (folder, expanded name) pairs and an Outcome recording
    everything that resolved to nothing. Ambiguous matches - one folder matching
    several entries, or several folders matching one entry - are left alone and
    reported as errors: which roll is which can't be settled from the folder
    name, and a wrong expansion isn't recoverable from it either.
    """
    outcome = Outcome()

    try:
        folders = sorted(p.name for p in directory.iterdir() if p.is_dir())
    except OSError as exc:
        outcome.errors.append(f"  ❌  cannot scan {directory}  ({exc})")
        return [], outcome

    expanded_names = set(expansions)
    resolved: list[tuple[str, str]] = []
    claims: dict[str, list[str]] = {}
    already_expanded: set[str] = set()

    for folder in folders:
        if folder in expanded_names:
            already_expanded.add(folder)
            outcome.already.append(f"  ⏭   {folder}  (already expanded in {directory})")
            continue
        hits = [name for name in expansions if _folder_matches(folder, name)]
        if not hits:
            outcome.unmatched.append(f"  ⏭   {folder}  (no dictionary entry in {directory})")
        elif len(hits) > 1:
            outcome.errors.append(f"  ❌  {folder}  (matches {len(hits)} entries: {', '.join(hits)})")
        else:
            claims.setdefault(hits[0], []).append(folder)

    for name, claimants in claims.items():
        if len(claimants) > 1:
            outcome.errors.append(f"  ❌  {name}  (claimed by {len(claimants)} folders: {', '.join(claimants)})")
            continue
        resolved.append((claimants[0], name))

    # Entries the directory has nothing to offer: no folder matched them, and
    # they aren't sitting there already expanded from an earlier run.
    for name in expansions:
        if name not in claims and name not in already_expanded:
            outcome.skipped.append(f"  ⏭   {name}  (no folder in {directory})")

    return resolved, outcome


def _is_case_only_rename(src_path: Path, dst_path: Path, src_name: str, dst_name: str) -> bool:
    """
    True when src and dst are the same directory entry differing only in case.

    On case-insensitive filesystems (macOS APFS/HFS+ defaults, Windows)
    ``dst_path.exists()`` matches the source itself for a case-only rename like
    ``roll_a → ROLL_A``. That rename is valid - ``os.rename`` handles it in
    place - so it must not be reported as a destination collision.
    """
    if src_name == dst_name:
        return False
    try:
        return src_path.samefile(dst_path)
    except OSError:
        return False


def rename_in_directory(directory: Path, expansions: list[str], dry_run: bool) -> Outcome:
    """
    Expand the roll folders inside directory (non-recursive, top-level
    directories only), matching each against the dictionary.
    """
    resolved, outcome = resolve_expansions(directory, expansions)
    renamed, errors = outcome.renamed, outcome.errors

    for src_name, dst_name in resolved:
        src_path = directory / src_name
        dst_path = directory / dst_name

        if dst_path.exists() and not _is_case_only_rename(src_path, dst_path, src_name, dst_name):
            errors.append(f"  ❌  {src_name} → {dst_name}  (destination already exists in {directory})")
            continue

        if dry_run:
            renamed.append(f"  🔍  [dry-run] {src_name} → {dst_name}")
        else:
            try:
                src_path.rename(dst_path)
                renamed.append(f"  ✅  {src_name} → {dst_name}")
            except OSError as exc:
                errors.append(f"  ❌  {src_name} → {dst_name}  ({exc})")

    return outcome


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xpandroll",
        description="Batch-rename rolls from a configuration TSV dictionary.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "directories",
        nargs="*",
        metavar="PATH",
        help=(
            "One or more directories to apply the renames in. If omitted, defaults to the current working directory."
        ),
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="preview what would be renamed without touching the filesystem",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="also print skipped entries (no folder in directory, or already expanded)",
    )
    parser.add_argument(
        "-E",
        "--edit-dict",
        action="store_true",
        dest="edit_dict",
        help="edit the TSV dictionary in your default terminal editor ($EDITOR)",
    )
    parser.add_argument(
        "-O",
        "--open-dict",
        action="store_true",
        dest="open_dict",
        help="open the TSV dictionary in the system default app for text files",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"{__version__}",
    )
    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _print_outcome(outcome: Outcome, *, verbose: bool) -> None:
    for line in outcome.renamed:
        print(line)
    # An unmatched folder is a roll on disk the dictionary doesn't cover - worth
    # seeing without -v, unlike the other kinds of skip.
    for line in outcome.unmatched:
        print(line)
    if verbose:
        for line in [*outcome.already, *outcome.skipped]:
            print(line)
    for line in outcome.errors:
        print(line)


def _print_summary(outcome: Outcome, *, dry_run: bool) -> None:
    verb = "Would rename" if dry_run else "Renamed"
    reasons = [
        (len(outcome.skipped), "no folder"),
        (len(outcome.already), "already expanded"),
        (len(outcome.unmatched), "no dictionary entry"),
    ]
    present = [(count, label) for count, label in reasons if count]
    if len(present) > 1:
        breakdown = "  (" + ", ".join(f"{count} {label}" for count, label in present) + ")"
    elif present:
        breakdown = f"  ({present[0][1]})"
    else:
        breakdown = ""
    skipped = sum(count for count, _ in reasons)
    renamed, errors = len(outcome.renamed), len(outcome.errors)
    print(f"\n{'─' * 48}\n  {verb}:  {renamed}\n  Skipped: {skipped}{breakdown}\n  Errors:  {errors}\n")


def _main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    # -O/-E: open the dictionary in the default app or $EDITOR, then exit.
    # ensure_tsv_exists creates a blank dictionary on first use.
    if maybe_open_config(
        TSV_PATH, open_app=args.open_dict, edit=args.edit_dict, label="rename dictionary", ensure=ensure_tsv_exists
    ):
        return

    # Check and parse file for execution runs
    ensure_tsv_exists()
    if not TSV_PATH.is_file():
        sys.exit(f"❌  Not a file: {TSV_PATH}")

    expansions = load_rename_dict()

    # Resolve target directories
    directories = resolve_target_dirs(args.directories, check_writable=not args.dry_run)

    mode_label = "[DRY RUN] " if args.dry_run else ""
    print(f"\n🎬  xpandroll {mode_label}- {len(expansions)} entries from {TSV_PATH.name}\n")

    total = Outcome()

    for directory in directories:
        print(f"📂  {directory}")
        outcome = rename_in_directory(directory, expansions, dry_run=args.dry_run)
        _print_outcome(outcome, verbose=args.verbose)
        total.merge(outcome)

    _print_summary(total, dry_run=args.dry_run)

    if total.errors:
        sys.exit(1)


def main() -> None:
    run_gracefully(lambda: run_with_update_check("dit-mate", __version__, _main))


if __name__ == "__main__":
    sys.exit(main())
