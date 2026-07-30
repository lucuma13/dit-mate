"""
Read a WAV file's BWF header fields straight from its RIFF chunks.

A single recorded event can be delivered as several files. iXML calls that group
a family and provides the key directly: the ``iXML`` chunk's ``<FILE_SET>``
object gives every file of one recording the same ``FAMILY_UID`` and declares
how many files the family should hold in ``TOTAL_FILES``.

``bext`` and ``iXML`` overlap on purpose: iXML mirrors the ``bext`` timestamp in
its own ``<BEXT>`` block, so a WAV whose ``bext`` chunk was stripped by a post
tool can still yield a recording time. Both also carry a sample-accurate
time-of-day — ``bext`` TimeReference, and iXML's ``<SPEED>`` timestamp — which
refines the second-resolution clock enough to order files recorded within the
same second.
"""

import re
import struct
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

#: Container magics we accept. RF64 and BW64 are the >4 GB variants of RIFF —
#: their oversized sizes live in a ``ds64`` chunk, but every field we read sits
#: in a small chunk whose own 32-bit size is still valid, so the walk is identical.
_MAGICS = (b"RIFF", b"RF64", b"BW64")

#: Byte offsets of the fields we want inside a ``bext`` chunk body (EBU 3285).
_BEXT_DATE = 320  # 10 bytes, "YYYY-MM-DD" (or "YYYY:MM:DD" on some recorders)
_BEXT_TIME = 330  # 8 bytes, "HH:MM:SS"
_BEXT_TIME_END = 338  # where TimeReference begins
#: TimeReference: samples since midnight, as two u32s (low then high) at the
#: file's own sample rate. Read separately from the date and time so a short
#: chunk still yields a timestamp — a real ``bext`` is 602 bytes, but a
#: truncated one should degrade rather than be discarded.
_BEXT_TIME_REF = _BEXT_TIME_END
_BEXT_TIME_REF_END = 346
_BEXT_MIN_SIZE = _BEXT_TIME_END  # anything shorter cannot hold a full date + time

#: ``fmt `` carries the file sample rate as a u32 after wFormatTag and
#: nChannels (two u16s). TimeReference is meaningless without it.
_FMT_RATE = 4
_FMT_MIN_SIZE = 8

#: Seconds in a day, for folding a sample count back to a time of day.
_SECONDS_PER_DAY = 86400

#: A 64-bit sample count split across two 32-bit halves.
_HI_SHIFT = 32

#: Width of an OriginationDate field and the number of parts it splits into.
_DATE_WIDTH = 10
_DATE_PARTS = 3

#: Parts an ``HH:MM:SS`` OriginationTime splits into.
_TIME_PARTS = 3

#: A RIFF chunk header is a 4-byte id plus a u32 size.
_CHUNK_HEADER_SIZE = 8

#: Guard against a corrupt chunk size sending us on a multi-GB read. The largest
#: legitimate metadata chunk we care about is iXML at a few tens of KB.
_MAX_CHUNK_READ = 1 << 20

#: A 32-bit size field of all-ones means "look in ``ds64``" — how RF64/BW64
#: escape the 4 GB RIFF ceiling. ``ds64`` carries riffSize then dataSize as
#: u64s, so the real data length is 8 bytes into its body.
_SIZE_UNKNOWN = 0xFFFFFFFF
_DS64_DATA_SIZE = 8
_DS64_MIN_SIZE = 16

#: iXML leaf elements we read, matched on the raw text. A real parse would buy
#: nothing: these are flat leaf elements written by the recorder, and a regex
#: cannot be tripped by malformed XML the way ElementTree would.
_RE_FAMILY_UID = re.compile(r"<FAMILY_UID>(.*?)</FAMILY_UID>", re.DOTALL)
_RE_TOTAL_FILES = re.compile(r"<TOTAL_FILES>(.*?)</TOTAL_FILES>", re.DOTALL)
_RE_FILE_SET_INDEX = re.compile(r"<FILE_SET_INDEX>(.*?)</FILE_SET_INDEX>", re.DOTALL)
#: ``<BEXT>`` mirrors the bext chunk's timestamp inside the XML.
_RE_BEXT_DATE = re.compile(r"<BWF_ORIGINATION_DATE>(.*?)</BWF_ORIGINATION_DATE>", re.DOTALL)
_RE_BEXT_TIME = re.compile(r"<BWF_ORIGINATION_TIME>(.*?)</BWF_ORIGINATION_TIME>", re.DOTALL)
#: ``<SPEED>`` carries the sample-accurate time of day, split into halves, plus
#: the rate it is counted in — which can differ from the file's own rate under
#: pull-up/pull-down.
_RE_TS_HI = re.compile(r"<TIMESTAMP_SAMPLES_SINCE_MIDNIGHT_HI>(.*?)</TIMESTAMP_SAMPLES_SINCE_MIDNIGHT_HI>", re.DOTALL)
_RE_TS_LO = re.compile(r"<TIMESTAMP_SAMPLES_SINCE_MIDNIGHT_LO>(.*?)</TIMESTAMP_SAMPLES_SINCE_MIDNIGHT_LO>", re.DOTALL)
_RE_TS_RATE = re.compile(r"<TIMESTAMP_SAMPLE_RATE>(.*?)</TIMESTAMP_SAMPLE_RATE>", re.DOTALL)


@dataclass(frozen=True)
class WavHeader:
    """
    The BWF header fields mrl needs from one WAV.

    Attributes:
        origination_date: OriginationDate, normalised to ``YYYY-MM-DD``. Read
            from the ``bext`` chunk, falling back to iXML's ``<BEXT>`` mirror.
            Empty if absent.
        origination_time: OriginationTime (``HH:MM:SS``), same two sources.
            Second resolution; see ``subsecond`` to refine it.
        samples_since_midnight: Sample-accurate time of day — ``bext``
            TimeReference, falling back to iXML ``SPEED``. ``None`` if absent.
            Carries no date and wraps at midnight, so it is only ever a
            refinement of ``origination_time``, never a timestamp on its own.
        sample_rate: The rate ``samples_since_midnight`` is counted in.
            ``None`` if unknown, which makes the sample count unusable.
        family_uid: ``iXML`` FILE_SET/FAMILY_UID — the globally-unique id of
            the file family, shared by every file of one recording. Empty if
            the file has no FILE_SET block. FILE_SET's other member,
            FAMILY_NAME, is not read: it is non-unique and rarely written, so
            mrl derives clip names from filenames instead (see
            ``mrl._family_name``).
        total_files: ``iXML`` FILE_SET/TOTAL_FILES — how many *files* (not
            channels) belong to the family. ``None`` if absent.
        file_set_index: ``iXML`` FILE_SET/FILE_SET_INDEX, kept as written.
            Not always numeric — the spec's convention is 1..n for mono files
            and letters A, B… for multi-poly ones. Empty if absent.
    """

    origination_date: str = ""
    origination_time: str = ""
    family_uid: str = ""
    total_files: int | None = None
    file_set_index: str = ""
    samples_since_midnight: int | None = None
    sample_rate: int | None = None

    @property
    def has_timestamp(self) -> bool:
        """True if the recorder's timestamp is usable as a sort key."""
        return bool(self.origination_date)

    @property
    def subsecond(self) -> float | None:
        """
        Fraction of a second past ``origination_time``, or ``None``.

        Turns the sample count into the sub-second part it contributes, which
        is what separates files a second-resolution clock reports as
        simultaneous.

        The count is only trusted when the whole second it implies agrees with
        OriginationTime. The two fields can come from different clocks — and a
        recorder that writes a TimeReference of 0, or one counting from
        something other than midnight, would otherwise inject a fraction that
        silently reorders files. On any disagreement this returns ``None`` and
        the caller keeps its second-resolution key.
        """
        if self.samples_since_midnight is None or not self.sample_rate:
            return None
        second = _second_of_day(self.origination_time)
        if second is None:
            return None
        whole, remainder = divmod(self.samples_since_midnight, self.sample_rate)
        if whole % _SECONDS_PER_DAY != second:
            return None
        return remainder / self.sample_rate


def _normalize_bext_date(raw: str) -> str:
    """Return a ``YYYY-MM-DD`` date from a bext OriginationDate field.

    The spec mandates hyphens, but recorders might emit ``YYYY:MM:DD`` and
    ``YYYY/MM/DD``. Anything not date-shaped yields ``""`` rather than a value
    that would sort unpredictably against real dates.
    """
    text = raw.strip().strip("\x00").strip()
    if len(text) != _DATE_WIDTH:
        return ""
    normalized = text.replace(":", "-").replace("/", "-")
    parts = normalized.split("-")
    if len(parts) != _DATE_PARTS or not all(p.isdigit() for p in parts):
        return ""
    return normalized


def _second_of_day(hhmmss: str) -> int | None:
    """Return seconds since midnight for an ``HH:MM:SS`` field, else ``None``."""
    parts = hhmmss.split(":")
    if len(parts) != _TIME_PARTS or not all(p.isdigit() for p in parts):
        return None
    hours, minutes, seconds = (int(p) for p in parts)
    if hours > 23 or minutes > 59 or seconds > 59:  # noqa: PLR2004 - clock bounds
        return None
    return hours * 3600 + minutes * 60 + seconds


def _clean_ascii(raw: bytes) -> str:
    """Decode a fixed-width BWF ASCII field, dropping NUL padding."""
    return raw.decode("ascii", "replace").strip("\x00").strip()


@dataclass(frozen=True)
class _IxmlFields:
    """What we read out of one ``iXML`` chunk. Every field is optional."""

    family_uid: str = ""
    total_files: int | None = None
    file_set_index: str = ""
    origination_date: str = ""
    origination_time: str = ""
    samples_since_midnight: int | None = None
    sample_rate: int | None = None


def _parse_ixml(body: bytes) -> _IxmlFields:
    """
    Pull the fields we use out of an iXML body.

    A missing element is normal rather than an error — every iXML field is
    optional, so each one absent yields the empty or ``None`` default.
    """
    text = body.decode("utf-8", "replace")

    def _text(pattern: re.Pattern[str]) -> str:
        match = pattern.search(text)
        return match.group(1).strip() if match else ""

    def _int(pattern: re.Pattern[str]) -> int | None:
        raw = _text(pattern)
        return int(raw) if raw.isdigit() else None

    total_files = _int(_RE_TOTAL_FILES)
    # The halves are written independently. LO alone is a complete count for
    # any time of day below 2^32 samples, which at 48 kHz is every one of them,
    # so a missing HI means zero rather than an unusable value.
    low = _int(_RE_TS_LO)
    high = _int(_RE_TS_HI)
    samples = None if low is None else (high or 0) << _HI_SHIFT | low

    return _IxmlFields(
        family_uid=_text(_RE_FAMILY_UID),
        total_files=total_files,
        file_set_index=_text(_RE_FILE_SET_INDEX),
        origination_date=_normalize_bext_date(_text(_RE_BEXT_DATE)),
        origination_time=_text(_RE_BEXT_TIME),
        samples_since_midnight=samples,
        sample_rate=_int(_RE_TS_RATE),
    )


def _iter_chunks(fh: BinaryIO) -> Iterator[tuple[bytes, int, int]]:
    """
    Yield ``(chunk_id, body_offset, size)`` for every metadata chunk.

    The file position is restored from ``body_offset`` after each step, so a
    consumer is free to read a body — or not — without disturbing the walk. The
    walk ends at the first truncated header, so a damaged file stops the
    iteration.

    ``data`` is stepped over rather than treated as the end: RIFF does not fix
    chunk order, so a metadata chunk may sit behind the audio, and files that
    do this exist. Skipping is a seek, not a read, so passing a multi-GB
    payload costs nothing. The one case we cannot skip is an RF64 ``data``
    whose real length never arrived in a ``ds64``; there the walk stops.
    """
    data_size: int | None = None
    while True:
        header = fh.read(_CHUNK_HEADER_SIZE)
        if len(header) < _CHUNK_HEADER_SIZE:
            return
        chunk_id = header[:4]
        size = struct.unpack("<I", header[4:])[0]
        offset = fh.tell()
        if chunk_id == b"ds64":
            body = fh.read(min(size, _MAX_CHUNK_READ))
            if len(body) >= _DS64_MIN_SIZE:
                (data_size,) = struct.unpack_from("<Q", body, _DS64_DATA_SIZE)
        elif chunk_id == b"data":
            skip = data_size if size == _SIZE_UNKNOWN else size
            if skip is None:
                return
            fh.seek(offset + skip + (skip & 1))
            continue
        else:
            yield chunk_id, offset, size
        # RIFF chunks are word-aligned; seek absolutely so a consumer having
        # read part of the body doesn't matter.
        fh.seek(offset + size + (size & 1))


def read_header(path: Path) -> WavHeader | None:
    """
    Return the BWF fields of ``path``, or ``None`` if it isn't a RIFF WAV.

    Reads ``fmt ``, ``bext`` and ``iXML`` as the walk passes them. RIFF fixes no
    chunk order, so the three are collected first and reconciled afterwards
    rather than as they arrive. A truncated or malformed file yields whatever
    was parsed before the damage: callers treat a partial header the same as a
    missing one.
    """
    date = time = ""
    bext_samples: int | None = None
    file_rate: int | None = None
    ixml = _IxmlFields()
    seen_bext = seen_ixml = False

    try:
        with path.open("rb") as fh:
            if fh.read(12)[:4] not in _MAGICS:
                return None
            for chunk_id, _offset, size in _iter_chunks(fh):
                if chunk_id == b"fmt " and size >= _FMT_MIN_SIZE:
                    body = fh.read(_FMT_MIN_SIZE)
                    (file_rate,) = struct.unpack_from("<I", body, _FMT_RATE)
                elif chunk_id == b"bext" and size >= _BEXT_MIN_SIZE:
                    body = fh.read(min(size, _MAX_CHUNK_READ))
                    date = _normalize_bext_date(_clean_ascii(body[_BEXT_DATE:_BEXT_TIME]))
                    time = _clean_ascii(body[_BEXT_TIME:_BEXT_TIME_END])
                    if len(body) >= _BEXT_TIME_REF_END:
                        low, high = struct.unpack_from("<II", body, _BEXT_TIME_REF)
                        bext_samples = high << _HI_SHIFT | low
                    seen_bext = True
                elif chunk_id == b"iXML" and size <= _MAX_CHUNK_READ:
                    ixml = _parse_ixml(fh.read(size))
                    seen_ixml = True
                if seen_bext and seen_ixml and file_rate is not None:
                    break
    except (OSError, struct.error):
        return None

    # bext is the more direct source, so it wins wherever it spoke; iXML's
    # mirrors cover the file whose bext was stripped or truncated.
    if bext_samples is not None:
        samples, rate = bext_samples, file_rate
    else:
        # SPEED counts in its own declared rate, which is the file's only when
        # no pull-up/pull-down is in play.
        samples, rate = ixml.samples_since_midnight, ixml.sample_rate or file_rate

    return WavHeader(
        origination_date=date or ixml.origination_date,
        origination_time=time or ixml.origination_time,
        family_uid=ixml.family_uid,
        total_files=ixml.total_files,
        file_set_index=ixml.file_set_index,
        samples_since_midnight=samples,
        sample_rate=rate,
    )
