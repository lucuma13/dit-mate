#!/usr/bin/env python3
"""basicmeta — basic metadata utility for sanity-checking original camera files.

`basicmeta` lists the essential metadata that needs to be consistent across all
cameras in a given shooting day: frame rate, resolution and recorded date. It
integrates [Media-Info](https://github.com/mediaarea/mediainfo) and
[ExifTool](https://github.com/exiftool/exiftool) to support all professional
camera acquisition formats (MXF, MOV, MP4, R3D, and BWF WAV audio), as well as
some extra video containers (MKV, AVI, M4V, MTS, FLV, WebM).

Examples:

Check the essential metadata of multiple camera rolls:

```
basicmeta "path/to/rushes/"
```
"""
# Copyright (c) 2026 Luis Gómez Gutiérrez. License: MIT.

import argparse
import importlib.metadata
import json
import os
import re
import shutil
import signal
import sys
import tempfile
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass
from pathlib import Path

from dit_mate._internal import term
from dit_mate._internal.binaries import run_capture, stream_lines
from dit_mate._internal.utils import FieldOrderAction
from dit_mate.update_checker import run_with_update_check

# -----------------------------------------------------------------------------
# Version
# -----------------------------------------------------------------------------

try:
    __version__ = importlib.metadata.version("dit-mate")
except importlib.metadata.PackageNotFoundError:  # pragma: no cover
    __version__ = "unknown"

# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------

#: One parsed media row: ``(fps, resolution, date, serial_number, name)``.
#: Returned per file by ``batch_mediainfo`` and the ``stream_*`` generators,
#: consumed by ``_format_line``.
_MetaRow = tuple[str, str, str, str, str]

#: Extensions that are *always* parsed (genuine camera containers).
CAMERA_VIDEO_EXTS = {"mxf", "mp4", "mov", "insv"}

#: Extensions that are only parsed when the user passes ``-f``.
#: These are common but generic, and seeing them next to camera originals
#: usually indicates the wrong files made it onto a card. The default is to
#: skip them silently; ``-f`` opts in.
OTHER_VIDEO_EXTS = {"mkv", "avi", "m4v", "mts", "flv", "webm"}

#: Union of both video buckets — handled by ``mediainfo`` either way.
MEDIAINFO_EXTS = CAMERA_VIDEO_EXTS | OTHER_VIDEO_EXTS

#: RED clip directory suffix. A ``.RDC`` sometimes bundles a clip's R3D chunks
#: with sidecars, including a ``.wav`` audio reference that belongs to the clip
#: (not a standalone location-sound take). WAVs inside an RDC are skipped so
#: they aren't listed (and consistency-checked) as separate camera originals.
RDC_DIR_EXT = ".rdc"


# ---------------------------------------------------------------------------
# Terminal color setup
# ---------------------------------------------------------------------------

# Emit colour only when stdout is a TTY and ANSI is supported; piping to a
# file or another process drops colour automatically. Codes come from the
# shared palette so every tool renders the same hues.
_COLOR = term.supports_color(sys.stdout)
DIM = term.DIM if _COLOR else ""  # filename suffix
RED = term.RED if _COLOR else ""  # missing / unknown fields
ORANGE = term.ORANGE if _COLOR else ""  # VFR / non-standard fps, sub-HD res
UNDERLINE = term.UNDERLINE if _COLOR else ""  # column headers
RESET = term.RESET if _COLOR else ""

#: Broadcast-standard frame rates. fps strings not in this set are
#: coloured orange as a heads-up that the rate is unusual. Entries must be
#: in _norm_fps's canonical form: trailing zeros stripped.
KNOWN_FPS = {
    "23.976",
    "23.97",
    "24",
    "25",
    "29.97",
    "30",
    "50",
    "59.94",
    "60",
}


# ---------------------------------------------------------------------------
# Column layout constants
# ---------------------------------------------------------------------------

#: DATE always starts at this terminal column (0-indexed visible position).
#: Filename always starts at _COL_FILE. These are the only two fixed anchors;
#: everything to the left of DATE is laid out dynamically using hyphen
#: separators (see ``_render_line``).
_COL_DATE = 25
_COL_FILE = 37  # col of "(" in "  (filename)"

#: Visible (ANSI-stripped) string length — colour codes take no screen space.
_vis = term.visible_len


def _distribute_hyphens(total: int, n_gaps: int) -> list[int]:
    """Split *total* hyphens evenly across *n_gaps* separators.

    Any remainder is given to the leftmost gap. No taper is applied —
    separators are as equal as possible, matching the expected output style
    where both gaps get the same number of hyphens when total is even.
    """
    if n_gaps == 0:
        return []
    if n_gaps == 1:
        return [total]
    base, rem = divmod(total, n_gaps)
    return [base + (1 if i < rem else 0) for i in range(n_gaps)]


def _res_is_low(res_raw: str) -> bool:
    """Return True if resolution is below Full HD (excludes Audio/empty)."""
    FULL_HD_WIDTH = 1920
    FULL_HD_HEIGHT = 1080

    if not res_raw or res_raw == "Audio":
        return False
    try:
        w, h = (int(x.strip()) for x in res_raw.split("x", 1))
        return w < FULL_HD_WIDTH or h < FULL_HD_HEIGHT
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# Compiled regular expressions (compile once at import time)
# ---------------------------------------------------------------------------

#: Matches the leading ``YYYY-MM-DD`` or ``YYYY:MM:DD`` of a date string.
#: Both separators appear in the wild — exiftool emits ``:`` while
#: mediainfo emits ``-``.
EXIF_DATE_RE = re.compile(r"^(\d{4})[:-](\d{2})[:-](\d{2})")

#: Cheap "does this string contain at least one non-zero digit" test, used
#: to skip BWF placeholder dates like ``0000-00-00``.
HAS_NONZERO_DIGIT = re.compile(r"[1-9]")


# ---------------------------------------------------------------------------
# Field normalization
# ---------------------------------------------------------------------------


def _norm_fps(s: str) -> str:
    """Normalize a frame-rate value to the display form used by basicmeta.

    Parses any numeric input, formats with three decimal places, then strips
    trailing zeros (and a dangling ``.``) so every rate collapses to one
    canonical form. Non-numeric input is returned unchanged (apart from
    leading/trailing whitespace). KNOWN_FPS entries must use these same
    shortest forms.

    Args:
        s: raw frame rate as reported by mediainfo or exiftool.

    Returns:
        ``""`` if the input was empty/whitespace, otherwise a clean
        display string like ``"23.976"``, ``"24"``, or ``"29.97"``.
    """
    s = (s or "").strip()
    if not s:
        return ""
    try:
        # Format with 3 decimals, then strip trailing zeros.
        f = float(s)
        return f"{f:.3f}".rstrip("0").rstrip(".")
    except ValueError:
        # Non-numeric values (rare — usually a sentinel like "VFR")
        # pass through, with the same .000 trimming applied textually.
        return s.removesuffix(".000")


def _norm_date_iso(s: str) -> str:
    """Extract a YYYY-MM-DD date from a metadata timestamp.

    Accepts both ``YYYY-MM-DD...`` and ``YYYY:MM:DD...`` forms (mediainfo
    uses the former, exiftool the latter). Strips off any trailing time
    portion. Crucially, **rejects all-zero dates** like ``0000-00-00`` or
    ``0-00-00`` which some MXF files carry as a "no data" placeholder —
    the original Bash version displayed those as if they were real dates.

    Args:
        s: raw timestamp string.

    Returns:
        ``"YYYY-MM-DD"`` on success, ``""`` if the input doesn't look like
        a date or represents the all-zero placeholder.
    """
    if not s:
        return ""
    m = EXIF_DATE_RE.match(s)
    if not m:
        return ""
    y, mo, d = m.groups()
    # Reject the all-zero placeholder. The regex's \d{4} matches "0000"
    # so we coerce to int and check explicitly.
    if int(y) == 0 and int(mo) == 0 and int(d) == 0:
        return ""
    return f"{y}-{mo}-{d}"


# ---------------------------------------------------------------------------
# MediaInfo: ONE call for all video files; parse JSON array
# ---------------------------------------------------------------------------


def batch_mediainfo(paths: list[Path]) -> dict[Path, _MetaRow]:
    """Run mediainfo once for every video file and format one line each.

    This is the function that powers the rewrite's headline performance
    win. Instead of invoking mediainfo per file (the original behavior),
    we pass *all* the paths in a single command and let mediainfo emit a
    JSON array — one entry per input — that we then parse in Python.

    The fields we extract:

    - ``General/FrameRate``         -> displayed fps
    - ``General/Encoded_Date``      -> ISO date (zero-dates rejected)
    - ``General/FileNameExtension`` -> filename suffix shown at end of line
    - ``Video/Width``, ``Video/Height`` -> "WIDTH x HEIGHT" resolution

    Args:
        paths: video files to analyze. May be empty; an empty dict is
            returned in that case (no subprocess is launched).

    Returns:
        A dict mapping each input path to a ``_MetaRow`` 5-tuple
        ``(fps, res, date, sn, name)`` — all plain strings for the caller
        to render with the active field list (``sn`` is always ``""``
        here; mediainfo doesn't report serial numbers).
    """
    if not paths:
        return {}

    raw = run_capture(["mediainfo", "--Output=JSON", *map(str, paths)])
    results: dict[Path, _MetaRow] = {}

    # If mediainfo isn't installed or the call failed entirely, we still
    # emit one "Unknown" line per requested path so the user sees that
    # *something* was scanned, rather than silently dropping files.
    if not raw.strip():
        for p in paths:
            results[p] = ("", "", "", "", p.name)
        return results

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        # Malformed output — treat as if the call failed.
        for p in paths:
            results[p] = ("", "", "", "", p.name)
        return results

    # mediainfo returns a single dict for one input but a list of dicts for
    # multiple inputs. Normalize so the rest of the function can iterate.
    entries = parsed if isinstance(parsed, list) else [parsed]

    # Build a fast lookup table from the path mediainfo echoed back ("@ref")
    # to its parsed entry. We normalize via os.path.normpath so that, e.g.,
    # "/foo/./bar.mov" matches "/foo/bar.mov" and Windows backslashes vs
    # forward slashes don't trip us up.
    by_path: dict[str, dict] = {}
    for e in entries:
        ref = e.get("media", {}).get("@ref", "")
        if ref:
            by_path[os.path.normpath(ref)] = e

    # Iterate in *input* order so the output is deterministic regardless
    # of how mediainfo ordered its array internally.
    for p in paths:
        e = by_path.get(os.path.normpath(str(p)))
        if not e:
            # mediainfo didn't return anything for this file (e.g. it
            # couldn't parse the container at all). Emit a placeholder.
            results[p] = ("", "", "", "", p.name)
            continue

        # mediainfo's JSON groups properties under a list of "tracks", each
        # tagged by @type. We need exactly the General and Video tracks.
        tracks = e.get("media", {}).get("track", [])
        gen = next((t for t in tracks if t.get("@type") == "General"), {})
        vid = next((t for t in tracks if t.get("@type") == "Video"), {})

        fps_raw = _norm_fps(gen.get("FrameRate", ""))
        # Use ONLY Encoded_Date — never File_Modified_Date, which is just
        # the filesystem mtime and has nothing to do with the recording.
        date = _norm_date_iso(gen.get("Encoded_Date", ""))

        # mediainfo *usually* emits Width/Height as numeric strings, but
        # version differences sometimes give us numbers. Coerce defensively.
        w_raw = vid.get("Width", "")
        h_raw = vid.get("Height", "")
        w = w_raw.strip() if isinstance(w_raw, str) else str(w_raw).strip()
        h = h_raw.strip() if isinstance(h_raw, str) else str(h_raw).strip()
        res = f"{w} x {h}" if (w and h) else ""

        # FileNameExtension is the bare filename (e.g. "clip_001.mov"), not
        # just the extension — confusing but matches the original tool.
        ext_name = gen.get("FileNameExtension") or p.name

        # Plain strings only — colour is applied at render time by
        # _build_field_cells, and the consistency summary compares these
        # values across handlers.
        results[p] = (fps_raw, res, date, "", ext_name or p.name)

    return results


@dataclass(frozen=True)
class _FieldValues:
    """Raw per-field values for one media file, before colouring/layout.

    ``fps``/``res``/``date`` are plain strings (e.g. ``"23.976"``,
    ``"3840 x 2160"``, ``"2024-06-15"``); ``sn`` is the camera serial
    number. Any field may be ``""`` when absent.
    """

    fps: str = ""
    res: str = ""
    date: str = ""
    sn: str = ""


def _build_field_cells(vals: _FieldValues, fields: list[str], *, audio: bool) -> list[tuple[str, int, str]]:
    """Build ``(coloured_value, visible_width, field_name)`` for each active field.

    Colour is applied here (orange fps/low-res, red Unknown); ``audio``
    renders the ``"resolution"`` field as ``"Audio"``. Unknown field keys
    are skipped.
    """
    cells: list[tuple[str, int, str]] = []
    for field in fields:
        if field == "fps":
            if vals.fps:
                c = ORANGE if vals.fps not in KNOWN_FPS else ""
                val = f"{c}{vals.fps}{RESET if c else ''} fps"
            else:
                val = f"{RED}Unknown{RESET} fps"
        elif field == "resolution":
            if audio:
                val = "Audio"
            elif vals.res:
                c = ORANGE if _res_is_low(vals.res) else ""
                val = f"{c}{vals.res}{RESET if c else ''}"
            else:
                val = f"{RED}Unknown{RESET}"
        elif field == "date":
            val = vals.date or f"{RED}Unknown{RESET}"
        elif field == "sn":
            val = vals.sn or f"{RED}Unknown{RESET}"
        else:
            continue
        cells.append((val, _vis(val), field))
    return cells


def _render_line(vals: _FieldValues, name: str, fields: list[str], *, audio: bool = False) -> str:
    """Assemble one output line from raw field values.

    Columns are anchored by fixed visible-column positions: DATE always starts
    at ``_COL_DATE`` (col 27) and the filename always starts at ``_COL_FILE``
    (col 39). The separators between fields are hyphen runs of the form
    " ----- " whose lengths are computed dynamically so that these anchors
    are always hit, regardless of which fields are active or how wide their
    values are. ANSI colour codes are stripped before measuring widths so
    that coloured values (orange fps, red Unknown) align correctly.

    Args:
        vals:   raw per-field values (fps/res/date/sn).
        name:   filename shown in the trailing dim parens.
        fields: ordered list of field keys to include
                (``"fps"``, ``"resolution"``, ``"date"``, ``"sn"``).
        audio:  when True ``"resolution"`` renders as ``"Audio"``.

    Returns:
        The formatted single-line string ready for printing.
    """
    coloured = _build_field_cells(vals, fields, audio=audio)
    if not coloured:
        return f"{DIM}({name}){RESET}"

    n = len(coloured)

    # Identify the rightmost anchor field: DATE (fixed at _COL_DATE) takes
    # priority; otherwise the rightmost field anchors to _COL_FILE - 2
    # so that "  (name)" starts exactly at _COL_FILE.
    anchor_idx = next((i for i, (_, _, f) in enumerate(coloured) if f == "date"), n - 1)
    anchor_col = _COL_DATE if coloured[anchor_idx][2] == "date" else _COL_FILE - 2 - coloured[anchor_idx][1]

    # Total visible width of all fields to the left of (and including) the anchor.
    left_vals_width = sum(w for _, w, _ in coloured[:anchor_idx])
    n_gaps = anchor_idx  # number of separators to the left of the anchor field
    total_hyphens = anchor_col - left_vals_width - n_gaps * 2

    # Compute hyphens per gap.
    # Minimum is 1 hyphen per gap so there's always visible separation;
    # if even that isn't possible (values too wide) fall back to 2 spaces.
    if n_gaps > 0 and total_hyphens >= n_gaps:
        h = _distribute_hyphens(total_hyphens, n_gaps)
        seps = [" " + "-" * hi + " " for hi in h]
    elif n_gaps > 0:
        # Values too wide to fit anchor — use 2 spaces, let date shift right.
        seps = ["  "] * n_gaps
    else:
        seps = []

    # Assemble left side (up to and including the anchor field).
    result = ""
    for i in range(anchor_idx + 1):
        if i > 0:
            result += seps[i - 1]
        result += coloured[i][0]

    # Append any fields that come after the anchor (e.g. sn after date)
    # with simple two-space separators — these are rare/unanchored.
    for i in range(anchor_idx + 1, n):
        result += "  " + coloured[i][0]

    # Pad to _COL_FILE - 2 so filename always starts at _COL_FILE.
    visible_len = _vis(result)
    pad = _COL_FILE - 2 - visible_len
    result += " " * max(2, pad)

    return result + f"{DIM}({name}){RESET}"


# ---------------------------------------------------------------------------
# Exiftool streaming output parsing
# ---------------------------------------------------------------------------


def _stream_exiftool_records(cmd: list[str]) -> Iterator[dict[str, str]]:
    """
    Run exiftool and yield one record per file as its output block completes.

    With two or more input files exiftool separates each file's output with a
    header line of the form::

        ======== /path/to/the/file.ext

    A record is therefore complete as soon as the *next* header (or EOF)
    arrives, which lets records stream out while exiftool is still working
    through the rest of its argument list. The header path is stashed under the
    synthetic key ``"_file"`` so the caller can map records back to inputs.

    For a *single* file no header is emitted — the output is just the bare
    key/value lines, yielded as one ``"_file"``-less record at EOF.

    Args:
        cmd: full exiftool argv (binary, flags, tags, paths).

    Yields:
        Flat ``{tag: value}`` records, one per file, in the order exiftool
        processed them (its argument order).
    """
    cur: dict[str, str] = {}
    for line in stream_lines(cmd):
        if line.startswith("======== "):
            # A new header completes the previous record. The first
            # iteration's "cur" is empty so nothing is flushed prematurely.
            if cur:
                yield cur
            # exiftool sometimes adds a trailing colon to the path on this
            # line — strip generously.
            cur = {"_file": line[len("======== ") :].strip().rstrip(":")}
        elif ":" in line:
            # exiftool with -s2 emits "Tag: value" lines (no padding).
            # ``partition`` cleanly splits on the *first* colon only,
            # which matters because some values themselves contain colons
            # (e.g. timestamps like "2024:06:15 10:30:00").
            k, _, v = line.partition(":")
            cur[k.strip()] = v.strip()
    # Don't forget the final record after EOF.
    if cur:
        yield cur


def _stream_exiftool_rows(
    paths: list[Path],
    args: list[str],
    build_row: Callable[[dict[str, str], Path], _MetaRow],
) -> Generator[tuple[Path, _MetaRow], None, None]:
    """
    Run one batched exiftool call over *paths* and yield rows progressively.

    All paths go into a single exiftool invocation (one Perl cold-start ~200
    ms), but each file's row is yielded as soon as its output block completes
    rather than after the whole batch finishes — so the user sees results
    trickle in while exiftool is still working.

    exiftool processes its argument list in order, so rows come out in input
    order. Any input exiftool produced no record for (unreadable file) yields a
    placeholder row built from an empty record, in its original position, so
    every requested file gets a line.

    Args:
        paths: files to analyze. May be empty; nothing is spawned then. args:
        exiftool flags and tag selectors (everything between the
            binary name and the paths).
        build_row: converts one parsed record (possibly empty) into a
            ``_MetaRow`` for the given path.

    Yields:
        ``(path, row)`` pairs in input order.
    """
    if not paths:
        return

    pos = {os.path.normpath(str(p)): i for i, p in enumerate(paths)}
    idx = 0  # next input index to yield
    headerless: dict[str, str] | None = None
    for rec in _stream_exiftool_records(["exiftool", *args, *map(str, paths)]):
        f = rec.get("_file")
        if f is None:
            # Single-file invocation: no header to match on. Hold the record and
            # align it positionally after the stream ends.
            headerless = rec
            continue
        i = pos.get(os.path.normpath(f))
        if i is None or i < idx:
            continue
        # Inputs before this one produced no record — emit placeholders.
        while idx < i:
            yield paths[idx], build_row({}, paths[idx])
            idx += 1
        yield paths[i], build_row(rec, paths[i])
        idx += 1

    if headerless is not None and len(paths) == 1 and idx == 0:
        yield paths[0], build_row(headerless, paths[0])
        idx = 1
    while idx < len(paths):
        yield paths[idx], build_row({}, paths[idx])
        idx += 1


#: exiftool flags + tags for R3D files, in ``stream_r3d``'s single call.
_R3D_ARGS = [
    "-s2",
    "-m",
    "-FrameRate",
    "-DateTimeOriginal",
    "-ImageWidth",
    "-ImageHeight",
    "-SerialNumber",
    "-Filename",
]


def _r3d_row(rec: dict[str, str], p: Path) -> _MetaRow:
    """Convert one R3D exiftool record into a ``_MetaRow``."""
    fps = _norm_fps(rec.get("FrameRate", ""))
    date = _norm_date_iso(rec.get("DateTimeOriginal", ""))
    w = rec.get("ImageWidth", "")
    h = rec.get("ImageHeight", "")
    # exiftool emits "FileName" (capital N); some older versions used
    # "Filename" (lowercase). Accept either.
    name = rec.get("FileName") or rec.get("Filename") or p.name

    sn = rec.get("SerialNumber", "")
    res = f"{w} x {h}" if (w and h) else ""
    return (fps, res, date, sn, name)


def _redline_meta(path: Path) -> dict[str, str]:
    """
    Read one R3D's metadata via RED's ``REDline`` SDK, as a ``{key: value}``
    dict.

    Occasionally, exiftool may not read the full metadata of newer RED cameras.
    It that's the case, ``REDline`` reads RED's own format natively and fills
    those gaps. It is an optional dependency only available on macOS and
    Windows: when the binary is absent — or the path isn't a real file (unit
    tests use synthetic paths) — this returns ``{}`` and the caller keeps
    exiftool's result unchanged.

    ``--printMeta`` emits one ``Key:\\tValue`` line per field; we split on the
    tab so keys that themselves contain a colon (e.g. ``Luma Curve: Mid X``)
    parse correctly, and drop the trailing colon from the key.
    """
    if not path.is_file() or shutil.which("REDline") is None:
        return {}
    out = run_capture(["REDline", "--i", str(path), "--printMeta", "1"])
    meta: dict[str, str] = {}
    for line in out.splitlines():
        key, sep, val = line.partition("\t")
        if sep:
            meta[key.strip().rstrip(":")] = val.strip()
    return meta


def _redline_date(raw: str) -> str:
    """
    Convert REDline's ``YYYYMMDD`` recording date to ISO, or ``""``.

    Routed through ``_norm_date_iso`` so the all-zero placeholder (an unset
    camera clock) is rejected the same way it is for every other handler.
    """
    YYYYMMDD_LEN = 8
    raw = raw.strip()
    if len(raw) == YYYYMMDD_LEN and raw.isdigit():
        return _norm_date_iso(f"{raw[:4]}-{raw[4:6]}-{raw[6:]}")
    return ""


def _fill_r3d_from_redline(row: _MetaRow, path: Path) -> _MetaRow:
    """
    Backfill an R3D row's Unknown fields from REDline.

    Only fields exiftool left empty are touched — a field exiftool did read
    always wins, so the common path is untouched.
    """
    fps, res, date, sn, name = row
    if fps and res and date:
        return row  # exiftool read the directory — serial came with it; skip REDline
    meta = _redline_meta(path)
    if not meta:
        return row
    if not fps:
        fps = _norm_fps(meta.get("FPS", "")) or fps
    if not res:
        w, h = meta.get("Frame Width", ""), meta.get("Frame Height", "")
        if w and h:
            res = f"{w} x {h}"
    if not date:
        date = _redline_date(meta.get("Date", "")) or date
    if not sn:
        sn = meta.get("Camera PIN", "")
    return (fps, res, date, sn, name)


def stream_r3d(paths: list[Path]) -> Generator[tuple[Path, _MetaRow], None, None]:
    """
    Process all R3D files in a single exiftool call, streaming rows.

    R3D is RED Camera's proprietary format, not handled by mediainfo. Exiftool
    reads its tags reliably but, like all Perl-based tools, pays a hefty
    cold-start cost (~200 ms). Batching every R3D file into one invocation
    eliminates N-1 of those startups, and rows are yielded progressively as
    exiftool finishes each file.

    The fields we extract:

    - ``FrameRate``                  -> displayed fps
    - ``DateTimeOriginal``           -> ISO date
    - ``ImageWidth`` / ``ImageHeight`` -> resolution
    - ``Filename``                   -> display name

    When exiftool can't read a clip's metadata directory (newer RED cameras it
    doesn't yet recognise), any resulting Unknown fps/date/resolution is
    backfilled from ``REDline`` SDK if it's installed — see
    ``_fill_r3d_from_redline``. REDline is only consulted for files with a gap,
    so supported cameras pay nothing.

    Args:
        paths: R3D files to analyze. May be empty.

    Yields:
        ``(path, row)`` pairs in input order — a ``_MetaRow`` 5-tuple ``(fps,
        res, date, sn, name)`` for rendering and consistency checking.
    """
    for path, row in _stream_exiftool_rows(paths, _R3D_ARGS, _r3d_row):
        yield path, _fill_r3d_from_redline(row, path)


def _first_fps(rec: dict[str, str], keys: tuple[str, ...]) -> str:
    """Return the first key's value normalised to an fps string, or ``""``."""
    for k in keys:
        v = rec.get(k, "")
        if v:
            fps = _norm_fps(v)
            if fps:
                return fps
    return ""


def _first_date(rec: dict[str, str], keys: tuple[str, ...]) -> str:
    """Return the first key holding a real (non-zero) date, normalised to ISO, or ``""``.

    The non-zero-digit check filters out ``0000-00-00`` placeholders that
    some recorders write when no system clock is set, without paying for a
    full parse on every candidate.
    """
    for k in keys:
        v = rec.get(k, "")
        if v and HAS_NONZERO_DIGIT.search(v):
            d = _norm_date_iso(v)
            if d:
                return d
    return ""


#: exiftool flags + tags for BWF WAV files, in ``stream_wav``'s single call.
_WAV_ARGS = [
    "-s",
    "-s",
    "-m",  # ignore minor warnings (consistent with the R3D / serial calls)
    # Frame-rate aliases, in order of preference. The first non-empty
    # value wins. iXML's BWF tags are the most authoritative for
    # location-sound recordings.
    "-BwfxmlSpeedTimecodeRate",
    "-VideoFrameRate",
    # Date aliases. We probe all of them and take the first that
    # contains real (non-zero) digits, since some recorders write
    # placeholder dates when no system clock is set.
    "-DateTimeOriginal",
    "-DateCreated",
    "-OriginatorReference",
    "-BwfxmlBextBwfOriginationDate",
    "-Filename",
]

#: Probe order matters: try the most-specific tags first so a recorder
#: that writes both BWF timecode rate and a generic VideoFrameRate ends
#: up with the BWF value (which is the intended audio reference).
_WAV_FPS_KEYS = ("BwfxmlSpeedTimecodeRate", "VideoFrameRate")
_WAV_DATE_KEYS = (
    "DateTimeOriginal",
    "DateCreated",
    "OriginatorReference",
    "BwfxmlBextBwfOriginationDate",
)


def _wav_row(rec: dict[str, str], p: Path) -> _MetaRow:
    """Convert one BWF WAV exiftool record into a ``_MetaRow``."""
    # First non-empty FPS-equivalent tag wins; first date tag with a
    # real (non-zero) value wins. Probe order is significant (see above).
    fps = _first_fps(rec, _WAV_FPS_KEYS)
    date = _first_date(rec, _WAV_DATE_KEYS)

    name = rec.get("FileName") or rec.get("Filename") or p.name
    return (fps, "Audio", date, "", name)


def stream_wav(paths: list[Path]) -> Iterator[tuple[Path, _MetaRow]]:
    """
    Process all WAV files in a single exiftool call, streaming rows.

    Production audio WAVs (BWF — Broadcast Wave Format) carry timecode and date
    info in iXML or BEXT chunks. Different recorders write the same logical
    fields under different tags, so we probe several aliases for both the frame
    rate (timecode rate) and the date, taking the first one that has a usable
    value. Rows are yielded progressively as exiftool finishes each file.

    Args:
        paths: WAV files to analyze. May be empty.

    Yields:
        ``(path, row)`` pairs in input order — a ``_MetaRow`` 5-tuple ``(fps,
        "Audio", date, "", name)`` for rendering and consistency checking.
    """
    return _stream_exiftool_rows(paths, _WAV_ARGS, _wav_row)


# ---------------------------------------------------------------------------
# Serial-number lookup (separate on-demand exiftool call)
# ---------------------------------------------------------------------------


def batch_sn(paths: list[Path]) -> dict[Path, str]:
    """Fetch camera serial numbers via exiftool.

    This is a separate, on-demand exiftool call issued only when the user
    explicitly passes ``--sn`` / ``--serialnumber``. It is never called in
    default mode to avoid the Perl cold-start penalty for a field the user
    didn't ask for.

    For R3D files the serial number is already fetched inside ``stream_r3d``
    as part of its normal exiftool call, so ``batch_sn`` is only invoked
    for mediainfo-handled files (MP4, MOV, MXF) and WAV.

    Args:
        paths: files to probe. May be empty.

    Returns:
        Dict mapping each path to its serial number string (empty string
        when the tag is absent or the file type doesn't carry it).
    """
    if not paths:
        return {}

    # -ee (ExtractEmbedded) is required for cameras that store their serial in
    # a timed-metadata stream rather than a top-level atom: GoPro (GPMF
    # CameraSerialNumber / fdsc SerialNumber) and DJI drones both need it.
    out = run_capture(
        [
            "exiftool",
            "-json",
            "-m",
            "-ee",
            "-CameraSerialNumber",
            "-SerialNumber",
            "-InternalSerialNumber",
            "-BodySerialNumber",
            "-BwfxmlUserTserial",
            *map(str, paths),
        ]
    )

    result: dict[Path, str] = {}
    if out.strip():
        try:
            entries = json.loads(out)
        except json.JSONDecodeError:
            entries = []
        # exiftool always includes "SourceFile" in -json output — use it
        # to key records back to our input paths.
        by_path: dict[str, dict] = {os.path.normpath(e["SourceFile"]): e for e in entries if "SourceFile" in e}
        for p in paths:
            rec = by_path.get(os.path.normpath(str(p)), {})
            sn = (
                rec.get("CameraSerialNumber")
                or rec.get("SerialNumber")
                or rec.get("InternalSerialNumber")
                or rec.get("BodySerialNumber")
                or rec.get("BwfxmlUserTserial")
                or ""
            )
            result[p] = sn

    for p in paths:
        result.setdefault(p, "")

    # ARRI MXFs carry no serial tag exiftool can read — backfill those via
    # art-cmd (ARRI's SDK tool). Only touches ARRI MXFs left blank above.
    _backfill_arri_serials(result, paths)
    return result


# ---------------------------------------------------------------------------
# ARRI serial-number fallback (art-cmd)
# ---------------------------------------------------------------------------

#: Video codec names (mediainfo's Video ``Format``) that are ARRI-proprietary.
#: Used to flag ARRI MXFs whose General ``CompanyName`` isn't "ARRI" — notably
#: HDE clips, which Codex re-wraps so their company field reads "X2X".
_ARRI_VIDEO_FORMATS = ("ARRIRAW", "ARRICORE")


def _arri_mxf_paths(paths: list[Path]) -> list[Path]:
    """
    Return the subset of *paths* mediainfo identifies as ARRI MXF clips.

    ARRI's camera serial isn't exposed under any exiftool/mediainfo tag (it
    lives in an embedded JSON metadata block), so it's read separately via
    ``art-cmd`` for ARRI clips. A file is ARRI when mediainfo's General
    ``CompanyName`` is "ARRI" (covers ARRIRAW/ProRes/ARRICORE) or its video
    codec is an ARRI format (``_ARRI_VIDEO_FORMATS``) — the latter catching HDE
    clips whose Codex re-wrap reports company "X2X".

    One batched mediainfo call covers every candidate; unparsable output just
    yields an empty list (no ARRI probe).
    """
    if not paths:
        return []
    raw = run_capture(["mediainfo", "--Output=JSON", *map(str, paths)])
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        # Covers both empty output and malformed JSON — json.loads("") raises.
        return []
    entries = parsed if isinstance(parsed, list) else [parsed]

    by_path: dict[str, dict] = {}
    for e in entries:
        ref = e.get("media", {}).get("@ref", "")
        if ref:
            by_path[os.path.normpath(ref)] = e

    arri: list[Path] = []
    for p in paths:
        e = by_path.get(os.path.normpath(str(p)))
        if not e:
            continue
        tracks = e.get("media", {}).get("track", [])
        gen = next((t for t in tracks if t.get("@type") == "General"), {})
        vid = next((t for t in tracks if t.get("@type") == "Video"), {})
        company = gen.get("Encoded_Application_CompanyName", "")
        vfmt = vid.get("Format", "")
        if company == "ARRI" or any(f in vfmt for f in _ARRI_VIDEO_FORMATS):
            arri.append(p)
    return arri


def _find_camera_serial(obj: object) -> str:
    """
    Recursively pull ``cameraSerialNumber`` out of an art-cmd metadata tree.

    art-cmd nests it under ``descriptiveMetadataSets[].metadataSetPayload``;
    walking the whole tree keeps us robust to layout changes across SUP/tool
    versions. Returns the first non-empty string value found, else ``""``.
    """
    if isinstance(obj, dict):
        v = obj.get("cameraSerialNumber")
        if isinstance(v, str) and v:
            return v
        for val in obj.values():
            found = _find_camera_serial(val)
            if found:
                return found
    elif isinstance(obj, list):
        for val in obj:
            found = _find_camera_serial(val)
            if found:
                return found
    return ""


def _art_cmd_serial(path: Path) -> str:
    """
    Read one ARRI MXF's camera serial via ARRI's ``art-cmd`` tool, or ``""``.

    ``art-cmd export`` writes a metadata JSON (it has no stdout mode), so we
    point it at a throwaway temp file and parse ``cameraSerialNumber`` out.
    Optional dependency: when ``art-cmd`` is absent — or the path isn't a real
    file (unit tests use synthetic paths) — this returns ``""`` and the caller
    leaves the serial Unknown. art-cmd self-rejects non-ARRI containers, so a
    stray call can never produce a wrong serial.
    """
    if not path.is_file() or shutil.which("art-cmd") is None:
        return ""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "meta.json"
        run_capture(["art-cmd", "export", "--input", str(path), "--output", str(out)])
        if not out.is_file():
            return ""
        try:
            data = json.loads(out.read_text())
        except (json.JSONDecodeError, OSError):
            return ""
    return _find_camera_serial(data)


def _backfill_arri_serials(result: dict[Path, str], paths: list[Path]) -> None:
    """
    Fill in ARRI MXF serials exiftool couldn't read, via ``art-cmd``.

    Mutates *result* in place. Only MXFs exiftool left blank are considered,
    and only those mediainfo confirms are ARRI are probed — so the slow
    art-cmd call is confined to clips that both need it and can benefit. Skips
    entirely (no mediainfo probe) when art-cmd isn't installed.
    """
    candidates = [p for p in paths if p.suffix.lower() == ".mxf" and not result.get(p)]
    if not candidates or shutil.which("art-cmd") is None:
        return
    for p in _arri_mxf_paths(candidates):
        sn = _art_cmd_serial(p)
        if sn:
            result[p] = sn


# ---------------------------------------------------------------------------
# Driver: directory walk, dispatch, and output assembly
# ---------------------------------------------------------------------------


def collect_files_by_subdir(
    target: Path,
    force: bool,
) -> list[tuple[Path, list[Path], list[Path], list[Path]]]:
    """Walk ``target`` recursively and bucket files by handler, grouped by subdirectory.

    Each subdirectory encountered (including ``target`` itself) becomes one
    entry in the returned list, ordered depth-first alphabetically. This lets
    ``_batch_groups`` merge lone-clip subdirectories before dispatch.

    Args:
        target: directory to walk. Must already be a directory.
        force: when True, MKV/AVI/M4V/MTS/FLV/WebM files are added to
            the mediainfo bucket. When False they are silently skipped.

    WAV files found inside a RED ``.RDC`` clip directory are skipped — they
    are the clip's audio reference, not standalone location-sound takes.

    Returns:
        A list of 4-tuples ``(subdir, mi_files, r3d_files, wav_files)``
        — one per subdirectory that contained at least one recognised file.
        Each inner list is alphabetically sorted.
    """
    subdirs: list[Path] = []
    for dirpath, dirnames, _ in os.walk(target):
        dirnames.sort()
        subdirs.append(Path(dirpath))

    video_exts = CAMERA_VIDEO_EXTS | (OTHER_VIDEO_EXTS if force else set())

    result: list[tuple[Path, list[Path], list[Path], list[Path]]] = []
    for subdir in subdirs:
        # A ``.wav`` inside a RED ``.RDC`` clip is the clip's audio reference,
        # not a standalone take — skip it so it isn't listed on its own.
        in_rdc = any(p.suffix.lower() == RDC_DIR_EXT for p in (subdir, *subdir.parents))
        mi: list[Path] = []
        r3d: list[Path] = []
        wav: list[Path] = []
        for f in sorted(subdir.iterdir()):
            if not f.is_file():
                continue
            ext = f.suffix.lower().lstrip(".")
            if ext in video_exts:
                mi.append(f)
            elif ext == "r3d":
                r3d.append(f)
            elif ext == "wav" and not in_rdc:
                wav.append(f)
        if mi or r3d or wav:
            result.append((subdir, mi, r3d, wav))

    return result


def _batch_groups(
    groups: list[tuple[Path, list[Path], list[Path], list[Path]]],
) -> list[tuple[list[Path], list[Path], list[Path]]]:
    """Merge lone-clip subdirectories into combined batches per file type.

    Some cameras (e.g. ARRI) nest each clip in its own subdirectory, which
    would otherwise cause one subprocess invocation per clip — defeating the
    batching optimisation entirely. This function collapses runs of
    single-clip subdirectories into one batch per file type, so even deeply
    nested structures pay at most one cold-start per file type per run.

    Each file type (mediainfo, R3D, WAV) is tracked independently: a
    subdir with one MOV and one WAV contributes to both buffers separately.
    A subdir with two MOVs flushes the MOV buffer immediately but does not
    affect the WAV buffer.

    The flush condition per type is "this subdir contributes more than one
    file of this type". Any files remaining in a buffer after the final
    subdir are yielded as a last batch, so lone clips at the end of the
    walk are never dropped.

    Args:
        groups: output of ``collect_files_by_subdir``.

    Returns:
        A flat list of ``(mi_files, r3d_files, wav_files)`` batches ready
        for dispatch. The three lists within each batch are homogeneous —
        no cross-type mixing.
    """
    buf_mi: list[Path] = []
    buf_r3d: list[Path] = []
    buf_wav: list[Path] = []
    batches: list[tuple[list[Path], list[Path], list[Path]]] = []

    def _flush() -> None:
        if buf_mi or buf_r3d or buf_wav:
            batches.append((buf_mi[:], buf_r3d[:], buf_wav[:]))
            buf_mi.clear()
            buf_r3d.clear()
            buf_wav.clear()

    for _subdir, mi, r3d, wav in groups:
        buf_mi.extend(mi)
        buf_r3d.extend(r3d)
        buf_wav.extend(wav)
        # Flush when any type has more than one clip from this subdir —
        # that's a normal (non-lone-clip) subdir, dispatch immediately.
        if len(mi) > 1 or len(r3d) > 1 or len(wav) > 1:
            _flush()

    _flush()  # emit any remaining lone-clip accumulations
    return batches


# ---------------------------------------------------------------------------
# Verify system dependencies
# ---------------------------------------------------------------------------


#: Manual-download URLs printed when no package manager is available.
_DOWNLOAD_HINTS = {
    "mediainfo": "  Download MediaInfo: https://mediaarea.net/en/MediaInfo",
    "exiftool": "  Download ExifTool: https://exiftool.org/",
}

#: Linux package managers in detection order:
#: (probe binary, install command, distro-specific exiftool package name).
_LINUX_PKG_MANAGERS = (
    ("apt-get", "apt-get install", "libimage-exiftool-perl"),  # Debian-based
    ("yum", "yum install", "perl-Image-ExifTool"),  # RHEL-based
    ("zypper", "zypper install", "exiftool"),  # SUSE-based
    ("pacman", "pacman -S", "exiftool"),  # Arch-based
)


def _print_download_links(missing: list[str]) -> None:
    """Print manual download URLs for any missing deps (no-package-manager fallback)."""
    for dep in missing:
        if dep in _DOWNLOAD_HINTS:
            print(_DOWNLOAD_HINTS[dep], file=sys.stderr)


def _linux_install_help(missing: list[str]) -> None:
    """Print a distro-appropriate install command, falling back to download links."""
    for probe, cmd, p_exif in _LINUX_PKG_MANAGERS:
        if shutil.which(probe):
            args = " ".join(p_exif if d == "exiftool" else d for d in missing)
            print(f"Install the missing tools via {cmd.split()[0]}:", file=sys.stderr)
            print(f"  {cmd} {args}", file=sys.stderr)
            return
    _print_download_links(missing)


def _print_install_help(missing: list[str]) -> None:
    """Print platform-appropriate install instructions to stderr."""
    if sys.platform == "darwin":
        # Homebrew names the MediaInfo CLI "media-info".
        brew_args = " ".join("media-info" if d == "mediainfo" else d for d in missing)
        print("Install via Homebrew:", file=sys.stderr)
        print(f"  brew install {brew_args}", file=sys.stderr)
    elif sys.platform.startswith("linux"):
        _linux_install_help(missing)
    elif sys.platform == "win32":
        # win32 covers both 32-bit and 64-bit Windows.
        print("Install via winget:", file=sys.stderr)
        print(f"  winget install {' '.join(missing)}", file=sys.stderr)
    else:
        # Entirely unsupported platform — point at the download pages.
        _print_download_links(missing)


def _check_dependencies() -> None:
    """Verify required system binaries are available on PATH."""
    deps = ["mediainfo", "exiftool"]
    missing = [d for d in deps if shutil.which(d) is None]
    if not missing:
        return
    # Direct errors to stderr to avoid polluting piped output.
    print(f"Error: Missing system dependencies: {', '.join(missing)}", file=sys.stderr)
    _print_install_help(missing)
    sys.exit(1)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


# "sn" is intentionally excluded from the default set — it triggers an extra
# exiftool call and must only run when explicitly requested.
_DEFAULT_FIELDS = ["fps", "resolution", "date"]
_FIELD_LABELS = {
    "fps": "FPS",
    "resolution": "RESOLUTION",
    "date": "DATE",
    "sn": "S/N",
}


def _build_parser() -> argparse.ArgumentParser:
    """Construct the argument parser for the basicmeta CLI."""
    p = argparse.ArgumentParser(
        prog="basicmeta",
        description="Basic metadata utility for sanity checking original camera files",
    )
    p.set_defaults(field_order=[])
    p.add_argument("paths", nargs="*", help="files or directories to analyse")
    p.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="force analysis of non-camera video containers (MKV, AVI, M4V, MTS, FLV, WebM)",
    )
    p.add_argument("--fps", action=FieldOrderAction, field="fps", help="print frame rate")
    p.add_argument("--resolution", action=FieldOrderAction, field="resolution", help="print resolution")
    p.add_argument("--date", action=FieldOrderAction, field="date", help="print encoded date")
    p.add_argument(
        "--sn",
        "--serial-number",
        dest="sn",
        action=FieldOrderAction,
        field="sn",
        help="print camera serial number",
    )
    p.add_argument("--version", action="version", version=__version__)
    return p


def _format_line(t: _MetaRow, fields: list[str], *, sn_extra: str = "", audio: bool = False) -> str:
    """Format one output line from a batch result tuple ``(fps, res, date, sn, name)``.

    ``sn_extra`` overrides the tuple's serial number for non-R3D files
    (where the serial comes from a separate batch_sn call, not the tuple).
    """
    fps_r, res_r, date_r, sn_r, name = t
    vals = _FieldValues(fps=fps_r, res=res_r, date=date_r, sn=sn_extra or sn_r)
    return _render_line(vals, name, fields, audio=audio)


def _classify_file(target: Path, *, force: bool) -> tuple[list[Path], list[Path], list[Path]] | None:
    """Classify one explicit file argument into ``(mi, r3d, wav)`` buckets.

    Returns ``None`` if the file is an unforced non-camera container or an
    unsupported extension.
    """
    ext = target.suffix.lower().lstrip(".")
    if ext in CAMERA_VIDEO_EXTS or (ext in OTHER_VIDEO_EXTS and force):
        return ([target], [], [])
    if ext == "r3d":
        return ([], [target], [])
    if ext == "wav":
        return ([], [], [target])
    if ext in OTHER_VIDEO_EXTS:
        print(f"Skipped non-camera video container: {target.name} (use -f to analyse it)", file=sys.stderr)
        return None
    print(f"Unsupported file type: {target.name}", file=sys.stderr)
    return None


def _render_single_file(target: Path, fields: list[str], *, force: bool) -> int:
    """Print metadata line(s) for a single file argument; return exit code."""
    classified = _classify_file(target, force=force)
    if classified is None:
        return 1
    mi, r3d, wav = classified
    for line, _raw in _process_batch(mi, r3d, wav, fields):
        print(line)
    return 0


def _build_header(active_labels: list[tuple[str, str]]) -> str:
    """Build the column header line, anchored exactly like ``_render_line``.

    Uses plain label strings with space separators (not hyphens) so header
    columns land at the same fixed positions (``_COL_DATE``, ``_COL_FILE``)
    as the data rows.
    """
    underline = UNDERLINE
    hdr_parts = [(label, len(label), f) for f, label in active_labels]

    n = len(hdr_parts)
    anchor_idx = next((i for i, (_, _, f) in enumerate(hdr_parts) if f == "date"), n - 1)
    anchor_col = _COL_DATE if hdr_parts[anchor_idx][2] == "date" else _COL_FILE - 2 - hdr_parts[anchor_idx][1]
    left_w = sum(w for _, w, _ in hdr_parts[:anchor_idx])
    n_gaps = anchor_idx
    space_budget = anchor_col - left_w  # total spaces for all gaps
    if n_gaps > 0:
        # Distribute spaces evenly (headers use spaces, not hyphens).
        base_sp, rem_sp = divmod(space_budget, n_gaps)
        sp = [base_sp + (1 if i < rem_sp else 0) for i in range(n_gaps)]
    else:
        sp = []

    hdr_line = ""
    for i in range(anchor_idx + 1):
        if i > 0:
            hdr_line += " " * sp[i - 1]
        hdr_line += f"{DIM}{underline}{hdr_parts[i][0]}{RESET}"
    for i in range(anchor_idx + 1, n):
        hdr_line += "  " + f"{DIM}{underline}{hdr_parts[i][0]}{RESET}"
    # Pad to _COL_FILE - 2 then append (FILENAME).
    vis_len = _vis(hdr_line)
    hdr_line += " " * max(2, _COL_FILE - 2 - vis_len)
    hdr_line += f"{DIM}{underline}(FILENAME){RESET}"
    return hdr_line


def _process_batch(
    mi: list[Path],
    r3d: list[Path],
    wav: list[Path],
    fields: list[str],
) -> Iterator[tuple[str, tuple[str, str, str, str]]]:
    """
    Run the metadata tools for one batch, yielding (line, raw fields) pairs.

    mediainfo rows arrive in one blocking call (it buffers its whole JSON
    document internally); exiftool rows for R3D and WAV stream out progressively
    as each file completes. ``batch_sn`` is only called when ``--sn`` was
    requested; for R3D the serial number is already inside the streamed row.
    """
    sn_mi = batch_sn(mi) if "sn" in fields else {}
    sn_wav = batch_sn(wav) if "sn" in fields else {}

    mi_out = batch_mediainfo(mi)
    for p in mi:
        t = mi_out[p]
        sn = sn_mi.get(p, "")
        yield _format_line(t, fields, sn_extra=sn), (t[0], t[1], t[2], sn)
    for _p, t in stream_r3d(r3d):
        yield _format_line(t, fields), (t[0], t[1], t[2], t[3])
    for p, t in stream_wav(wav):
        sn = sn_wav.get(p, "")
        yield _format_line(t, fields, sn_extra=sn, audio=True), (t[0], t[1], t[2], sn)


def _collect_target_groups(
    targets: list[Path], *, force: bool
) -> tuple[list[tuple[Path, list[Path], list[Path], list[Path]]], bool]:
    """Collect ``(subdir, mi, r3d, wav)`` groups across file and directory
    targets.

    Returns ``(groups, had_error)``, where ``had_error`` is True if any explicit
    file argument was skipped or unsupported.
    """
    groups: list[tuple[Path, list[Path], list[Path], list[Path]]] = []
    had_error = False
    for target in targets:
        if target.is_dir():
            groups.extend(collect_files_by_subdir(target, force))
        else:
            classified = _classify_file(target, force=force)
            if classified is None:
                had_error = True
            else:
                mi, r3d, wav = classified
                groups.append((target.parent, mi, r3d, wav))
    return groups, had_error


def _emit_groups(
    groups: list[tuple[Path, list[Path], list[Path], list[Path]]], fields: list[str]
) -> list[tuple[str, str, str, str]]:
    """
    Batch *groups*, print the header + one line per file, return raw field
    tuples.

    Files are batched by ``_batch_groups``, which merges lone-clip subdirs and
    adjacent file arguments so cameras nesting one clip per folder don't pay a
    cold-start per clip. Lines print progressively — exiftool-handled files
    (R3D, WAV) stream out one by one within each batch; mediainfo-handled files
    land per batch.
    """
    active_labels = [(f, _FIELD_LABELS[f]) for f in fields if f in _FIELD_LABELS]

    batches = _batch_groups(groups)
    all_raw: list[tuple[str, str, str, str]] = []
    if not batches:
        return all_raw

    if active_labels:
        print(_build_header(active_labels))

    for mi, r3d, wav in batches:
        for line, raw in _process_batch(mi, r3d, wav, fields):
            print(line)
            all_raw.append(raw)
    return all_raw


def _print_summary(all_raw: list[tuple[str, str, str, str]], fields: list[str]) -> None:
    """Print the cross-file consistency summary."""
    if not all_raw:
        return
    if len(set(all_raw)) == 1:
        print("\n🎯 All the files scanned have the same frame rate, resolution and encoded date")
        return

    # (field key, tuple index, human label, value to skip when collecting).
    checks = (
        ("fps", 0, "frame rate", None),
        ("resolution", 1, "resolution", "Audio"),
        ("date", 2, "encoded date", None),
        ("sn", 3, "serial number", None),
    )
    mismatched = [
        label
        for key, idx, label, skip in checks
        if key in fields and len({r[idx] for r in all_raw if r[idx] and r[idx] != skip}) > 1
    ]
    if not mismatched:
        return
    summary_fields = mismatched[0] if len(mismatched) == 1 else ", ".join(mismatched[:-1]) + f" and {mismatched[-1]}"
    print(f"\n\U0001f440 Manual check required, some files have a different {summary_fields}")


def _main(argv: list[str] | None = None) -> int:
    """CLI entry point.

    Args:
        argv: argument list excluding the program name. ``None`` (the
            default) means use ``sys.argv[1:]`` — the normal case.
            Passing an explicit list is useful for testing.

    Returns:
        Process exit code: 0 on success, 1 if the path argument doesn't
        exist or argument parsing failed.
    """
    # On Unix, restore default SIGPIPE handling. By default Python catches
    # SIGPIPE and turns it into BrokenPipeError; restoring SIG_DFL lets
    # the process die quietly when piped into something like ``head``.
    # Windows has no SIGPIPE so we guard with hasattr.
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)

    parser = _build_parser()
    effective_argv = sys.argv[1:] if argv is None else argv
    if not effective_argv:
        parser.print_help()
        return 0
    args = parser.parse_args(argv)
    if not args.paths:
        parser.error("the following arguments are required: paths")
    fields = args.field_order or _DEFAULT_FIELDS[:]

    targets: list[Path] = []
    for raw_path in args.paths:
        target = Path(raw_path).resolve()
        if not target.is_file() and not target.is_dir():
            print(f"Error: '{target}' is not a valid file or directory.", file=sys.stderr)
            return 1
        targets.append(target)

    if len(targets) == 1 and targets[0].is_file():
        return _render_single_file(targets[0], fields, force=args.force)

    groups, had_error = _collect_target_groups(targets, force=args.force)
    all_raw = _emit_groups(groups, fields)
    _print_summary(all_raw, fields)
    return 1 if had_error else 0


def main(argv: list[str] | None = None) -> int:
    return run_with_update_check("dit-mate", __version__, lambda: _main(argv))


if __name__ == "__main__":
    sys.exit(main())
