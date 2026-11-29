"""Graceful signal handling for CLI entry points.

Installs clean handlers for SIGINT, SIGTERM, SIGHUP, and SIGPIPE so that:

- Ctrl-C (SIGINT) unwinds cleanly without a Python traceback and exits 130.
- SIGTERM and SIGHUP raise ``SystemExit(128 + signum)`` instead of hard-killing
  the process, so ``finally:`` blocks reap child processes (exiftool, ffprobe,
  mediainfo) and clean up temporary directories.
- SIGPIPE uses OS default termination (``SIG_DFL``) so piping into ``head`` or
  similar exits quietly without ``BrokenPipeError``.

Previous signal handlers are always restored on exit, and non-POSIX signals
are skipped cleanly on Windows.
"""

from __future__ import annotations

import signal
import threading
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType

_T = TypeVar("_T")

# Signals that should trigger a clean stack-unwinding exit (128 + signum).
# SIGHUP does not exist on Windows; resolved via getattr at runtime.
_TERM_SIGNALS: tuple[signal.Signals, ...] = tuple(
    sig for name in ("SIGTERM", "SIGHUP") if (sig := getattr(signal, name, None)) is not None
)


def _handle_termination(signum: int, _frame: FrameType | None) -> None:
    """Restore default disposition (so a second signal kills immediately) and unwind."""
    signal.signal(signum, signal.SIG_DFL)
    raise SystemExit(128 + signum)


def run_gracefully(run: Callable[[], _T]) -> _T:
    """Execute *run* with graceful SIGINT/SIGTERM/SIGHUP/SIGPIPE handling.

    Safe to call from tests or worker threads: signal handlers are only
    modified on the main thread and are always restored in ``finally``.
    """
    saved: list[tuple[int, Any]] = []
    if threading.current_thread() is threading.main_thread():
        sigpipe = getattr(signal, "SIGPIPE", None)
        if sigpipe is not None:
            saved.append((sigpipe, signal.signal(sigpipe, signal.SIG_DFL)))
        saved.extend((sig, signal.signal(sig, _handle_termination)) for sig in _TERM_SIGNALS)

    try:
        return run()
    except KeyboardInterrupt:
        raise SystemExit(128 + signal.SIGINT) from None
    finally:
        for signum, previous in saved:
            signal.signal(signum, previous)
