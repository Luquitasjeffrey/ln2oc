import json
import os
import sqlite3

import pytest

from conftest import ADMIN, ADMIN2, OPERATOR, OPERATOR_NAME, STRANGER, TOKEN
from ln2oc_watchdog import format as fmt
from ln2oc_watchdog.bot import HALT_CONFIRM_SECONDS, HALT_EFFECT_SECONDS, Watchdog
from ln2oc_watchdog.config import ConfigError, load
from ln2oc_watchdog.telegram import Telegram
from ln2oc_watchdog.users import StateError


def _halt_nonce(tg):
    markup = tg.sent(ADMIN)[-1]["reply_markup"]
    return markup["inline_keyboard"][0][0]["callback_data"]


# ---------------------------------------------------------------- config & startup

def test_config_requires_token_and_users():
    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN.*TELEGRAM_ALLOWED_USERS.*CONTACT_TELEGRAM"):
        load({})
    for bad in ("lucas_jeffrey", "@abc", "@with-dash", "@" + "x" * 33):
        with pytest.raises(ConfigError, match="neither a numeric"):
            load({"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_USERS": bad, "CONTACT_TELEGRAM": "LucasJeffreyP2P"})
    for bad in ("", "abc", "with-dash", "@"):
        with pytest.raises(ConfigError, match="CONTACT_TELEGRAM"):
            load({"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_USERS": "1", "CONTACT_TELEGRAM": bad})
    cfg = load({"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_ALLOWED_USERS": "1, @LucasJeffreyP2P, 2,",
                "CONTACT_TELEGRAM": "@LucasJeffreyP2P"})
    assert cfg.allowed_ids == {1, 2} and cfg.allowed_usernames == {"lucasjeffreyp2p"}
    assert cfg.operator_contact == "LucasJeffreyP2P"
    assert cfg.community_subs_file == "/control/watchdog-communities.json"
    assert cfg.halt_file == "/control/HALT" and cfg.state_file == "/control/watchdog-users.json"
    assert not cfg.test_env


def test_test_environment_path(tg):
    Telegram(tg.url, TOKEN, test_env=True).get_me()
    assert tg.calls[-1][0] == f"/bot{TOKEN}/test"


def test_startup_tells_every_allowed_user(bot, tg):
    for user in (ADMIN, ADMIN2):
        assert "watchdog arrancó" in tg.texts(user)
        assert "🟢 responde" in tg.texts(user)


def test_refuses_db_with_another_schema(cfg, tmp_path):
    path = tmp_path / "other.db"
    sqlite3.connect(path).execute("CREATE TABLE swaps (id INTEGER)")
    with pytest.raises(Exception, match="lacks columns"):
        Watchdog(cfg.__class__(**{**cfg.__dict__, "db_path": str(path)}), lnd=object())


def test_missing_db_is_not_created(cfg, tmp_path):
    path = tmp_path / "nope.db"
    with pytest.raises(sqlite3.OperationalError):
        Watchdog(cfg.__class__(**{**cfg.__dict__, "db_path": str(path)}), lnd=object())
    assert not path.exists()


def test_db_is_read_only(bot):
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        bot.db.conn.execute("UPDATE swaps SET status = 'SUCCESS'")


# ---------------------------------------------------------------- monitoring

def test_reports_lifecycle(bot, tg, db):
    tg.clear()
    a = db.add_swap(150_000)
    b = db.add_swap(20_000)
    bot.run_once()
    text = tg.texts()
    assert f"🆕 #{a} creado: 150.000 sats" in text and f"🆕 #{b} creado" in text
    assert tg.texts(ADMIN2) == text

    tg.clear()
    db.set(a, status="INVOICE_HOLD")
    db.set(b, status="INVOICE_HOLD")
    bot.run_once()
    assert f"⚡ #{a} pago entrante retenido: 150.000 sats" in tg.texts()

    tg.clear()
    db.pay([a, b], "ab" * 32)
    bot.run_once()
    text = tg.texts()
    assert len(tg.sent(ADMIN)) == 1 and text.count("Payout enviado") == 1  # one tx, one block
    assert f"#{a}: 148.750 sats" in text and "minería cobrada 400 sats @ 3 sat/vB" in text
    assert "⚠️" not in text

    tg.clear()
    bot.run_once()
    assert tg.sent() == []  # nothing new, nothing sent


def test_reports_refund_expiry_and_manual_review(bot, tg, db):
    a, b, c = db.add_swap(), db.add_swap(), db.add_swap()
    bot.run_once()
    db.set(a, status="INVOICE_HOLD")
    bot.run_once()
    tg.clear()
    db.set(a, status="FAILED", error="insufficient on-chain balance")
    db.set(b, status="EXPIRED")
    db.set(c, status="MANUAL_REVIEW", error="[from PENDING] boom")
    bot.run_once()
    text = tg.texts()
    assert f"↩️ #{a} reembolsado" in text and "insufficient on-chain balance" in text
    assert f"⌛ #{b} expiró" in text
    assert f"🚨 #{c} MANUAL_REVIEW (antes PENDING): [from PENDING] boom" in text

    # A FAILED swap whose cancel failed jumps to MANUAL_REVIEW from a terminal status.
    tg.clear()
    db.set(a, status="MANUAL_REVIEW", error="cannot cancel hold invoice")
    bot.run_once()
    assert f"🚨 #{a} MANUAL_REVIEW (antes ?)" in tg.texts()


def test_swap_created_and_moved_between_polls(bot, tg, db):
    tg.clear()
    a = db.add_swap(status="INVOICE_HOLD")
    bot.run_once()
    assert f"🆕 #{a}" in tg.texts() and f"⚡ #{a}" in tg.texts()


def test_warns_when_amounts_do_not_add_up(bot, tg, db):
    tg.clear()
    a = db.add_swap(100_000, gross_sat=99_999)
    bot.run_once()
    assert "⚠️ monto ≠ gross + comisiones" in tg.texts()
    db.set(a, status="SUCCESS", txid="cd" * 32, payout_sat=99_000, actual_fee_sat=1, fee_rate_sat_vb=2)
    tg.clear()
    bot.run_once()
    assert "⚠️ payout + minería ≠ gross" in tg.texts()


def test_health_transitions(bot, tg, ln2oc):
    tg.clear()
    ln2oc.up = False
    bot.run_once()
    assert "🔴 ln2oc dejó de responder" in tg.texts()
    bot.run_once()
    ln2oc.up = True
    bot.run_once()
    assert tg.texts().count("dejó de responder") == 1 and "🟢 ln2oc volvió a responder" in tg.texts()


def test_many_events_are_capped(bot, tg, db):
    tg.clear()
    for _ in range(400):
        db.add_swap(address="bcrt1q" + "x" * 50)
    bot.run_once()
    sent = tg.sent(ADMIN)
    assert len(sent) == fmt.MAX_MESSAGES and all(len(m["text"]) <= 4096 for m in sent)
    assert "evento(s) más" in sent[-1]["text"]


# ---------------------------------------------------------------- authorization

def test_ignores_strangers_and_groups(bot, tg, db):
    db.add_swap()
    tg.clear()
    tg.push_message(STRANGER, "/status")
    tg.push_message(STRANGER, "/halt")
    tg.push_button(STRANGER, "halt:whatever")
    tg.push_message(ADMIN, "/status", chat_type="group")
    bot.run_once()
    assert [m["text"] for m in tg.sent(STRANGER)] == [fmt.NOT_AUTHORIZED] * 2  # the button: nothing
    assert [m for m in tg.sent(ADMIN) if "esperando" in m["text"] or "Órdenes" in m["text"]] == []
    assert not os.path.exists(bot.cfg.halt_file)


# ---------------------------------------------------------------- commands

def test_swap_details_never_show_secrets(bot, tg, db):
    cid = db.add_community("mostro-test")
    a = db.add_swap(100_000, community_id=cid, community_fee=100)
    tg.clear()
    tg.push_message(ADMIN, f"/swap {a}")
    tg.push_message(ADMIN, "/swaps 5")
    tg.push_message(ADMIN, "/swap 999")
    tg.push_message(ADMIN, "/swap x")
    bot.run_once()
    text = tg.texts()
    assert f"<b>Swap #{a}</b>: PENDING" in text and "600 operador + 100 comunidad" in text
    assert "mostro-test" in text and "No existe ese swap" in text and "Uso: /swap" in text
    assert f"Invoice: <code>lnbcrt100000n1testinvoice" in text  # the bolt11 is not secret
    for secret in ("ab" * 32, "deadbeef", "secret-contact"):
        assert secret not in text


def test_communities_owed(bot, tg, db):
    m = db.add_community("mostro")
    db.add_community("empty")
    s1 = db.add_swap(100_000, community_id=m, community_fee=100)
    s2 = db.add_swap(200_000, community_id=m, community_fee=200)
    db.add_swap(300_000, community_id=m, community_fee=300)  # not SUCCESS: not owed
    db.pay([s1, s2], "ef" * 32)
    db.add_withdrawal(m, 50)
    tg.clear()
    tg.push_message(ADMIN, "/communities")
    bot.run_once()
    text = tg.sent(ADMIN)[0]["text"]
    assert "<code>mostro</code>: <b>250 sats</b> adeudados · ganado 300, pagado 50, 2 swap(s)" in text
    assert "<code>empty</code>: <b>0 sats</b>" in text and "Total adeudado: <b>250 sats</b>" in text
    assert "secret-contact" not in text


def test_status(bot, tg, db):
    db.add_swap(status="INVOICE_HOLD")
    db.add_swap(status="MANUAL_REVIEW", error="x broke")
    tg.clear()
    tg.push_message(ADMIN, "/status")
    bot.run_once()
    text = tg.sent(ADMIN)[0]["text"]
    assert "⚡ Retenidos: 1, 100.000 sats" in text and "MANUAL_REVIEW: x broke" in text
    assert "HALT manual: no" in text


# ---------------------------------------------------------------- /halt

def test_halt_needs_the_button(bot, tg, ln2oc, clock):
    tg.clear()
    tg.push_message(ADMIN, "/halt")
    bot.run_once()
    assert not os.path.exists(bot.cfg.halt_file)  # /halt alone only asks
    nonce = _halt_nonce(tg)

    tg.push_button(ADMIN, nonce)
    bot.run_once()
    assert os.path.exists(bot.cfg.halt_file)
    assert f'"by": {ADMIN}' in open(bot.cfg.halt_file).read()
    assert "HALT manual</b> pedido por" in tg.texts(ADMIN2)  # everyone is told
    assert ("editMessageText" in [m for _, m, _ in tg.calls])

    tg.clear()
    ln2oc.up = False
    bot.run_once()
    assert "✅ HALT efectivo" in tg.texts()

    tg.clear()
    tg.push_message(ADMIN, "/halt")
    bot.run_once()
    assert "Ya hay un HALT manual" in tg.texts()


def test_halt_warns_if_ln2oc_keeps_answering(bot, tg, clock):
    tg.push_message(ADMIN, "/halt")
    bot.run_once()
    tg.push_button(ADMIN, _halt_nonce(tg))
    bot.run_once()
    tg.clear()
    clock.t += HALT_EFFECT_SECONDS + 1
    bot.run_once()
    assert "SIGUE respondiendo" in tg.texts()


def test_halt_button_expires_and_is_single_use(bot, tg, clock):
    tg.push_message(ADMIN, "/halt")
    bot.run_once()
    nonce = _halt_nonce(tg)
    clock.t += HALT_CONFIRM_SECONDS + 1
    tg.push_button(ADMIN, nonce)
    bot.run_once()
    assert not os.path.exists(bot.cfg.halt_file)

    tg.push_message(ADMIN, "/halt")
    bot.run_once()
    nonce = _halt_nonce(tg)
    tg.push_button(ADMIN, "cancel")
    tg.push_button(ADMIN, nonce)  # canceled: the old button no longer works
    bot.run_once()
    assert not os.path.exists(bot.cfg.halt_file)

    tg.push_message(ADMIN, "/halt")
    bot.run_once()
    old = _halt_nonce(tg)
    tg.push_message(ADMIN2, "/halt")
    bot.run_once()
    tg.push_button(ADMIN, old)  # superseded by the newer /halt
    bot.run_once()
    assert not os.path.exists(bot.cfg.halt_file)


def test_halt_file_removed_by_hand_is_reported(bot, tg):
    tg.push_message(ADMIN, "/halt")
    bot.run_once()
    tg.push_button(ADMIN, _halt_nonce(tg))
    bot.run_once()
    tg.clear()
    os.remove(bot.cfg.halt_file)
    bot.run_once()
    assert "HALT manual levantado" in tg.texts()


# ---------------------------------------------------------------- @username

def test_username_is_bound_on_first_message(bot, tg, cfg, lnd, clock):
    assert tg.sent(OPERATOR) == []  # unbound: no chat id to write to yet
    tg.clear()
    tg.push_message(OPERATOR, "/swaps", username=OPERATOR_NAME.lower())
    bot.run_once()
    assert "🔗 @op_user quedó vinculado al id 3333" in tg.texts(ADMIN)
    assert "vinculado" in tg.texts(OPERATOR) and "HALT manual: no" in tg.texts(OPERATOR)
    assert "No hay swaps" in tg.texts(OPERATOR)  # and the command itself is answered
    assert json.load(open(cfg.state_file)) == {"op_user": OPERATOR}

    # The binding survives a restart: the startup message reaches it.
    tg.clear()
    Watchdog(cfg, clock=clock, lnd=lnd).start()
    assert "watchdog arrancó" in tg.texts(OPERATOR)


def test_bound_username_from_another_id_is_ignored(bot, tg, cfg):
    tg.push_message(OPERATOR, "/start", username=OPERATOR_NAME)
    bot.run_once()
    tg.clear()
    tg.push_message(STRANGER, "/status", username=OPERATOR_NAME)  # took over the username
    tg.push_message(STRANGER, "/halt", username=OPERATOR_NAME)
    tg.push_button(STRANGER, "halt:x")
    bot.run_once()
    assert [m["text"] for m in tg.sent(STRANGER)] == [fmt.NOT_AUTHORIZED] * 2  # the button: nothing
    assert tg.texts(ADMIN).count("escribió desde el id 9999") == 1  # reported once
    assert not os.path.exists(cfg.halt_file)
    assert json.load(open(cfg.state_file)) == {"op_user": OPERATOR}

    # The bound account keeps access after renaming itself.
    tg.clear()
    tg.push_message(OPERATOR, "/status", username="new_name")
    bot.run_once()
    assert "HALT manual" in tg.texts(OPERATOR)


def test_username_is_not_bound_from_a_group(bot, tg, cfg):
    tg.push_message(OPERATOR, "/status", chat_type="group", username=OPERATOR_NAME)
    bot.run_once()
    assert not os.path.exists(cfg.state_file)


def test_corrupt_state_file_refuses_to_start(cfg, lnd):
    with open(cfg.state_file, "w") as f:
        f.write('{"op_user": "3333"}')
    with pytest.raises(StateError):
        Watchdog(cfg, lnd=lnd)


# ---------------------------------------------------------------- payout details

def test_payout_details_and_balances(bot, tg, db, lnd):
    cid = db.add_community("mostro")
    a = db.add_swap(1_000_000, community_id=cid, community_fee=1_000)  # fee 7.000: operador 6.000
    b = db.add_swap(100_000)
    bot.run_once()
    db.set(a, status="INVOICE_HOLD")
    db.set(b, status="INVOICE_HOLD")
    bot.run_once()
    tg.clear()
    lnd.fees["5d" * 32] = 7_650  # real fee: 9.180 charged - 7.650 = 1.530 for the operator
    db.pay([a, b], "5d" * 32, share=4_590)
    bot.run_once()
    text = tg.texts()
    assert len(tg.sent(ADMIN)) == 1
    assert "2 pago(s), 1.083.120 sats a usuarios, minería cobrada 9.180 sats @ 3 sat/vB" in text
    assert f"#{a}: 988.410 sats → <code>bcrt1qdest{a}</code>" in text
    assert "invoice cobrada: 1.000.000 sats <code>lnbcrt1000000n1testinvoice" in text
    assert "comisión cobrada: 7.000 sats (0,70 %)" in text
    assert ("reparto: usuario 988.410 · minería cobrada 4.590 · operador 6.000 · comunidad <code>mostro</code> 1.000"
            in text)
    assert "reparto: usuario 94.710 · minería cobrada 4.590 · operador 700\n" in text + "\n"  # no community
    assert "Minería de la tx: pagada 7.650 · cobrada 9.180 · +1.530 para el operador\n" in text
    # adds up: 1.083.120 + 7.650 + 8.230 + 1.000 = 1.100.000
    assert ("Neto: cobrado 1.100.000 · usuarios 1.083.120 · minería pagada 7.650 · "
            "<b>operador 8.230</b> (comisión 6.700 + minería 1.530) · comunidad <code>mostro</code> 1.000") in text
    assert ("Saldos: on-chain 1.850.000 (850.000 sin confirmar) · LN 2.500.000 · <b>total 4.350.000</b> sats"
            in text)


def test_payout_is_reported_when_lnd_is_down(bot, tg, db, lnd):
    a = db.add_swap(status="INVOICE_HOLD")
    bot.run_once()
    lnd.down = True
    tg.clear()
    db.pay([a], "ee" * 32)
    bot.run_once()
    assert "Payout enviado" in tg.texts() and "Saldos: ❔ LND no respondió" in tg.texts()
    assert "Minería de la tx: pagada ❔ (LND no la informó) · cobrada 200" in tg.texts()
    assert "operador 700 comisión + minería ❔" in tg.texts()


def test_single_payout_shows_net_and_a_loss_is_flagged(bot, tg, db, lnd):
    a = db.add_swap(100_000, status="INVOICE_HOLD")
    bot.run_once()
    tg.clear()
    lnd.fees["cc" * 32] = 250  # can't happen (ln2oc's _verify forbids it), but must be loud
    db.pay([a], "cc" * 32)
    bot.run_once()
    text = tg.texts()
    assert "Minería de la tx: pagada 250 · cobrada 200 · −50 para el operador ⚠️ pagada > cobrada" in text
    assert "<b>operador 650</b> (comisión 700 − minería 50)" in text


def test_big_payout_is_split_between_swaps(bot, tg, db):
    ids = [db.add_swap(status="INVOICE_HOLD") for _ in range(30)]
    bot.run_once()
    tg.clear()
    db.pay(ids, "ff" * 32)
    bot.run_once()
    sent = tg.sent(ADMIN)
    assert 1 < len(sent) <= fmt.MAX_MESSAGES
    for m in sent:  # every message is whole HTML: no tag cut in half
        assert len(m["text"]) <= 4096 and m["text"].count("<code>") == m["text"].count("</code>")


def test_same_bot_in_two_instances_is_a_clear_error(tg):
    from ln2oc_watchdog.telegram import TelegramError
    tg.fail("getUpdates", 409, "Conflict: terminated by other getUpdates request")
    with pytest.raises(TelegramError, match="Another instance is using this bot token") as e:
        Telegram(tg.url, TOKEN).get_updates(None, 0)
    assert not e.value.transient
