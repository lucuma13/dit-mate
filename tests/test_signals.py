"""Tests for shared CLI signal handling (SIGINT, SIGTERM, SIGHUP, SIGPIPE)."""

import signal
import threading

import pytest

from dit_mate._internal.signals import run_gracefully


def test_normal_return_passes_through_and_restores_handlers():
    before_term = signal.getsignal(signal.SIGTERM)
    assert run_gracefully(lambda: 42) == 42
    assert signal.getsignal(signal.SIGTERM) == before_term


def test_keyboard_interrupt_exits_130():
    def body():
        raise KeyboardInterrupt

    with pytest.raises(SystemExit) as exc:
        run_gracefully(body)
    assert exc.value.code == 128 + signal.SIGINT


def test_sigterm_unwinds_finally_and_exits_143():
    cleaned_up = False
    before = signal.getsignal(signal.SIGTERM)

    def body():
        nonlocal cleaned_up
        try:
            signal.raise_signal(signal.SIGTERM)
        finally:
            cleaned_up = True

    with pytest.raises(SystemExit) as exc:
        run_gracefully(body)
    assert exc.value.code == 128 + signal.SIGTERM
    assert cleaned_up is True
    assert signal.getsignal(signal.SIGTERM) == before


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="SIGHUP is POSIX-only")
def test_sighup_unwinds_finally_and_exits_129():
    cleaned_up = False
    sighup = signal.SIGHUP
    before = signal.getsignal(sighup)

    def body():
        nonlocal cleaned_up
        try:
            signal.raise_signal(sighup)
        finally:
            cleaned_up = True

    with pytest.raises(SystemExit) as exc:
        run_gracefully(body)
    assert exc.value.code == 128 + sighup
    assert cleaned_up is True
    assert signal.getsignal(sighup) == before


@pytest.mark.skipif(not hasattr(signal, "SIGPIPE"), reason="SIGPIPE is POSIX-only")
def test_sigpipe_is_set_to_default_and_restored():
    sigpipe = signal.SIGPIPE
    before = signal.getsignal(sigpipe)
    inside = []

    run_gracefully(lambda: inside.append(signal.getsignal(sigpipe)))
    assert inside == [signal.SIG_DFL]
    assert signal.getsignal(sigpipe) == before


def test_worker_thread_does_not_fail():
    result = []

    def worker():
        result.append(run_gracefully(lambda: "ok"))

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert result == ["ok"]
