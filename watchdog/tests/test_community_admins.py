"""Community admins: /subscribe and /unsubscribe, and nothing else. They only get how much
their own community earned and is owed, once per turn. Nothing they do can stop the
watchdog nor reach an operator command."""
import json
import os

from conftest import ADMIN, ADMIN2
from ln2oc_watchdog import format as fmt

LIDER = 5555          # Telegram id of the admin of "mostro"
OTRO = 6666           # admin of "otra"
HASH = "ab" * 32


def _texts(tg, chat_id):
    return [m["text"] for m in tg.sent(chat_id)]


def _subscribed(bot, tg, db, telegram="lider_mostro", chat_id=LIDER):
    cid = db.add_community("mostro", telegram=telegram)
    tg.push_message(chat_id, "/subscribe", username="Lider_Mostro")
    bot.run_once()
    tg.clear()
    return cid


def test_subscribe_and_notice_says_only_earnings_and_owed(bot, tg, db):
    cid = db.add_community("mostro", telegram="lider_mostro")
    tg.clear()
    tg.push_message(LIDER, "/subscribe", username="Lider_Mostro")  # usernames are case-insensitive
    bot.run_once()
    assert "Suscripto a los avisos de <code>mostro</code>" in _texts(tg, LIDER)[0]
    assert "🔔 @lider_mostro (id 5555) se suscribió a los avisos de <code>mostro</code>" in tg.texts(ADMIN)
    tg.clear()

    old = db.add_swap(100_000, community_id=cid, community_fee=100)
    db.pay([old], "aa" * 32)
    db.add_withdrawal(cid, 40)
    bot.run_once()
    s1 = db.add_swap(200_000, community_id=cid, community_fee=200, address="bcrt1qsecretdest")
    s2 = db.add_swap(300_000, community_id=cid, community_fee=300)
    other = db.add_swap(500_000)  # no community
    tg.clear()
    db.pay([s1, s2, other], "cd" * 32)
    bot.run_once()
    (text,) = _texts(tg, LIDER)  # one message for the turn
    assert text == ("✅ Se completaron 2 swaps exitosos en tu comunidad <code>mostro</code>: ganaste "
                    "<b>500 sats</b>. Tu saldo a favor ahora es de <b>560 sats</b>.\n"
                    "Para cobrarlo, contactate con @Operador_LN.")
    for leak in ("cd" * 32, "bcrt1q", "200.000", "#", HASH, "secret-contact"):
        assert leak not in text


def test_single_swap_wording(bot, tg, db):
    cid = _subscribed(bot, tg, db)
    s = db.add_swap(100_000, community_id=cid, community_fee=100)
    db.pay([s], "ef" * 32)
    bot.run_once()
    assert _texts(tg, LIDER) == ["✅ Se completó un swap exitoso en tu comunidad <code>mostro</code>: ganaste "
                                 "<b>100 sats</b>. Tu saldo a favor ahora es de <b>100 sats</b>.\n"
                                 "Para cobrarlo, contactate con @Operador_LN."]


def test_only_their_own_community_and_only_success(bot, tg, db):
    cid = _subscribed(bot, tg, db)
    otra = db.add_community("otra", telegram="admin_otra")
    tg.push_message(OTRO, "/subscribe", username="admin_otra")
    bot.run_once()
    tg.clear()
    mine = db.add_swap(100_000, community_id=cid, community_fee=100)
    theirs = db.add_swap(100_000, community_id=otra, community_fee=100)
    refunded = db.add_swap(100_000, community_id=cid, community_fee=100)
    bot.run_once()
    db.set(refunded, status="FAILED")
    db.pay([theirs], "11" * 32)
    bot.run_once()
    assert _texts(tg, LIDER) == []  # created, refunded, another community: nothing
    assert len(_texts(tg, OTRO)) == 1
    db.pay([mine], "22" * 32)
    bot.run_once()
    assert len(_texts(tg, LIDER)) == 1 and len(_texts(tg, OTRO)) == 1


def test_admin_cannot_use_operator_commands_nor_buttons(bot, tg, db):
    _subscribed(bot, tg, db)
    for cmd in ("/status", "/swaps", "/swap 1", "/communities", "/halt", "/start", "hola"):
        tg.push_message(LIDER, cmd, username="lider_mostro")
    tg.push_button(LIDER, "halt:whatever")
    bot.run_once()
    assert _texts(tg, LIDER) == [fmt.COMMUNITY_HELP] * 7
    assert not os.path.exists(bot.cfg.halt_file)
    assert [c for c in tg.calls if c[1] == "answerCallbackQuery"] == []


def test_strangers_are_not_authorized(bot, tg, db):
    db.add_community("mostro", telegram="lider_mostro")
    tg.clear()
    for cmd in ("/subscribe", "/unsubscribe", "/start", "/halt"):
        tg.push_message(LIDER, cmd, username="impostor")
    tg.push_message(OTRO, "/subscribe", username=None)  # no username at all
    bot.run_once()
    assert _texts(tg, LIDER) == [fmt.NOT_AUTHORIZED] * 4
    assert bot.subs.subs == {}


def test_unsubscribe(bot, tg, db):
    cid = _subscribed(bot, tg, db)
    tg.push_message(LIDER, "/unsubscribe", username="lider_mostro")
    tg.push_message(LIDER, "/unsubscribe", username="lider_mostro")
    bot.run_once()
    assert _texts(tg, LIDER) == ["Listo: ya no recibís avisos de <code>mostro</code>.", "No estabas suscripto."]
    assert "se dio de baja de los avisos de <code>mostro</code>" in tg.texts(ADMIN)
    tg.clear()
    s = db.add_swap(100_000, community_id=cid, community_fee=100)
    db.pay([s], "33" * 32)
    bot.run_once()
    assert _texts(tg, LIDER) == []


def test_changing_the_admin_in_the_db_drops_the_subscription(bot, tg, db):
    cid = _subscribed(bot, tg, db)
    db.set_community_admin(cid, "nuevo_admin")
    s = db.add_swap(100_000, community_id=cid, community_fee=100)
    db.pay([s], "44" * 32)
    bot.run_once()
    assert _texts(tg, LIDER) == []
    assert "@lider_mostro ya no es admin de <code>mostro</code>" in tg.texts(ADMIN)
    assert bot.subs.subs == {}


def test_admin_blocking_the_bot_never_stops_it(bot, tg, db):
    cid = _subscribed(bot, tg, db)
    tg.fail("sendMessage", 403, "Forbidden: bot was blocked by the user", chat_id=LIDER)
    s = db.add_swap(100_000, community_id=cid, community_fee=100)
    db.pay([s], "55" * 32)
    bot.run_once()  # does not raise
    assert bot.subs.subs == {} and not bot.outbox
    assert "No le pude escribir al admin de <code>mostro</code>" in tg.texts(ADMIN)
    assert "Forbidden" in tg.texts(ADMIN2)
    # a stranger who blocks the bot right after writing: same
    tg.fail("sendMessage", 403, "Forbidden: bot was blocked by the user", chat_id=OTRO)
    tg.push_message(OTRO, "/halt", username="cualquiera")
    bot.run_once()
    assert not bot.outbox


def test_operator_refusal_is_still_fatal(bot, tg):
    import pytest
    from ln2oc_watchdog.telegram import TelegramError
    tg.fail("sendMessage", 403, "Forbidden: bot was blocked by the user", chat_id=ADMIN)
    tg.push_message(ADMIN, "/status")
    with pytest.raises(TelegramError):
        bot.run_once()


def test_subscriptions_survive_a_restart(bot, tg, db, cfg, clock, lnd):
    from ln2oc_watchdog.bot import Watchdog
    cid = _subscribed(bot, tg, db)
    with open(cfg.community_subs_file) as f:
        assert json.load(f) == {str(cid): {"name": "mostro", "username": "lider_mostro", "chat_id": LIDER}}
    tg.updates.clear()  # already confirmed to the real Telegram (getUpdates offset)
    w = Watchdog(cfg, clock=clock, lnd=lnd)
    w.start()
    s = db.add_swap(100_000, community_id=cid, community_fee=100)
    db.pay([s], "66" * 32)
    w.run_once()
    assert len(_texts(tg, LIDER)) == 1


def test_operators_see_the_admin_in_communities(bot, tg, db):
    db.add_community("mostro", telegram="lider_mostro")
    tg.clear()
    tg.push_message(ADMIN, "/communities")
    bot.run_once()
    assert "admin @lider_mostro" in tg.texts(ADMIN)
