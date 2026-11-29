"""No notice is lost: transient Telegram failures are retried in the process, and after
a restart the watchdog reports what happened while it was down."""
import json

import pytest

from conftest import ADMIN, ADMIN2
from ln2oc_watchdog.bot import RETRY_MAX, RETRY_MIN, Watchdog
from ln2oc_watchdog.telegram import TelegramError
from ln2oc_watchdog.users import StateError

TXID = "cd" * 32


def _new(cfg, clock, lnd, sleeps=None):
    return Watchdog(cfg, clock=clock, lnd=lnd, sleep=(sleeps.append if sleeps is not None else None))


def test_restart_reports_what_happened_while_down(cfg, tg, db, clock, lnd):
    a = db.add_swap()
    w = _new(cfg, clock, lnd)
    w.start()
    assert "Sin registro de avisos anteriores: arranco desde el swap #1" in tg.texts()
    w.run_once()
    del w  # "crash"

    db.set(a, status="INVOICE_HOLD")
    db.pay([a], TXID)
    b = db.add_swap(50_000)
    tg.clear()
    w = _new(cfg, clock, lnd)
    w.start()
    w.run_once()
    text = tg.texts()
    assert "Sin registro" not in text
    assert f"🆕 #{b} creado: 50.000 sats" in text
    assert "Payout enviado" in text and TXID in text and f"#{a}:" in text
    assert text == tg.texts(ADMIN2)

    tg.clear()
    w = _new(cfg, clock, lnd)
    w.start()
    w.run_once()
    assert "creado" not in tg.texts() and "Payout" not in tg.texts()  # nothing new: nothing repeated


def test_undelivered_notice_survives_a_crash(bot, tg, db, clock, lnd):
    b = db.add_swap()
    tg.clear()
    tg.fail("sendMessage", 400, "Bad Request: something odd")
    with pytest.raises(TelegramError):  # not transient: the process ends
        bot.run_once()
    assert tg.sent() == []
    w = _new(bot.cfg, clock, lnd)
    w.start()
    w.run_once()
    assert f"🆕 #{b} creado" in tg.texts()


def test_transient_failure_is_retried_without_losing_or_repeating(cfg, tg, db, clock, lnd):
    sleeps = []
    w = _new(cfg, clock, lnd, sleeps)
    w.step()
    b = db.add_swap()
    tg.clear()
    tg.fail("sendMessage", 502, after=1)  # ADMIN gets it, ADMIN2 does not (yet)
    w.step()
    assert sleeps == [RETRY_MIN]
    assert len(tg.sent(ADMIN)) == 1 and tg.sent(ADMIN2) == []
    w.step()
    assert [m["text"] for m in tg.sent(ADMIN)] == [m["text"] for m in tg.sent(ADMIN2)]
    assert f"🆕 #{b} creado" in tg.texts(ADMIN2)
    assert sleeps == [RETRY_MIN]


def test_backoff_and_retry_after(cfg, tg, clock, lnd):
    sleeps = []
    w = _new(cfg, clock, lnd, sleeps)
    for _ in range(6):
        tg.fail("getMe", 502)
    tg.fail("getMe", 429, "Too Many Requests: retry after 90", retry_after=90)
    for _ in range(8):
        w.step()
    assert sleeps == [5, 10, 20, 40, 60, 60, 90]
    assert sum("watchdog arrancó" in m["text"] for m in tg.sent(ADMIN)) == 1
    w.step()
    assert w._retry == RETRY_MIN and len(sleeps) == 7
    assert RETRY_MAX == 60


def test_command_reply_is_not_lost(bot, tg):
    tg.clear()
    tg.push_message(ADMIN, "/status")
    tg.fail("sendMessage", 502)
    bot.step()
    assert tg.sent() == []
    bot.step()
    assert "ln2oc: 🟢" in tg.texts()


def test_other_telegram_errors_end_the_process(cfg, tg, clock, lnd):
    tg.fail("getMe", 401, "Unauthorized")
    with pytest.raises(TelegramError, match="401"):
        _new(cfg, clock, lnd, []).step()


def test_monitor_state_must_match_the_db(cfg, db, clock, lnd):
    db.add_swap()
    with open(cfg.monitor_file, "w") as f:
        json.dump({"last_id": 7, "watched": {}}, f)
    with pytest.raises(StateError, match="#7 but the DB ends at #1"):
        _new(cfg, clock, lnd)
    with open(cfg.monitor_file, "w") as f:
        f.write('{"last_id": 1, "watched": {"x": 1}}')
    with pytest.raises(StateError, match="expected"):
        _new(cfg, clock, lnd)
