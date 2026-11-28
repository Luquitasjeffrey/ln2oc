"""Manual HALT (MANUAL_HALT_FILE, written by the watchdog's /halt): the worker stops
between ticks and the service refuses to start. No LND needed: with no swaps, a tick
never calls LND."""
import threading
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import main
from app.db import Base
from app.worker import SwapWorker


class _NoLnd:
    def __getattr__(self, name):
        raise AssertionError(f"LND called ({name}) with no swaps")


def _worker(tmp_path, halt_file, poll_interval=300):
    engine = create_engine(f"sqlite:///{tmp_path / 'halt.db'}", future=True)
    Base.metadata.create_all(engine)
    fatal = threading.Event()
    reasons = []

    def on_fatal(reason):
        reasons.append(reason)
        fatal.set()

    w = SwapWorker(lnd=_NoLnd(), session_factory=sessionmaker(bind=engine, future=True),
                   lock_path=str(tmp_path / "worker.lock"), on_fatal=on_fatal,
                   poll_interval_seconds=poll_interval, halt_file=str(halt_file))
    ticks = []
    real_tick = w.tick
    w.tick = lambda **kw: (ticks.append(1), real_tick(**kw))[1]
    return w, fatal, reasons, ticks


def test_halt_file_before_start_runs_no_tick(tmp_path):
    halt = tmp_path / "HALT"
    halt.write_text("x")
    w, fatal, reasons, ticks = _worker(tmp_path, halt)
    w.start()
    try:
        assert fatal.wait(3)
        assert ticks == []
        assert "manual HALT" in reasons[0]
    finally:
        w.stop()


def test_halt_file_during_wait_stops_within_seconds(tmp_path):
    halt = tmp_path / "HALT"
    w, fatal, reasons, ticks = _worker(tmp_path, halt, poll_interval=300)
    w.start()
    try:
        deadline = time.monotonic() + 3
        while not ticks and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ticks == [1]  # the first poll ran, now it waits 300 s
        halt.write_text("x")
        assert fatal.wait(3)
        assert ticks == [1]
        time.sleep(1.5)
        assert len(reasons) == 1  # on_fatal once, the loop is over
        assert not w.is_alive()
    finally:
        w.stop()


def test_startup_refuses_with_halt_file(tmp_path, monkeypatch):
    halt = tmp_path / "HALT"
    halt.write_text("x")
    monkeypatch.setattr(main.settings, "MANUAL_HALT_FILE", str(halt))
    with pytest.raises(RuntimeError, match="manual HALT"):
        main.startup_checks()


def test_startup_refuses_without_control_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(main.settings, "MANUAL_HALT_FILE", str(tmp_path / "missing" / "HALT"))
    with pytest.raises(RuntimeError, match="directory does not exist"):
        main.startup_checks()
