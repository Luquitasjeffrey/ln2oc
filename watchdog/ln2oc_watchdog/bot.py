"""The watchdog: one thread, one loop. Long-polls Telegram for commands, then reads the
DB for new events, checks ln2oc's /healthz and (every WATCHDOG_LND_CHECK_SECONDS) LND,
and tells the allowed users.

It NEVER moves funds: LND only through a macaroon verified at startup to grant nothing
but "read" (and only GetInfo / WalletBalance / LookupInvoice / GetTransactions), the DB is read-only. The
only thing it can change is creating the HALT file (/halt), which makes ln2oc stop.

Every message goes through an outbox: a message leaves it only once Telegram accepted
it, and what has been reported is saved (monitor.py) only once the outbox is empty, so
no notice is ever lost, not even across a restart (one may be repeated). Telegram
unreachable, 5xx or 429: wait and retry, in the same process (RETRY_MIN..RETRY_MAX s).
Any other error (DB unreadable, a bad token...) ends the process; docker restarts it.

Community admins (communities.telegram_username) are a separate, much smaller audience:
they only have /subscribe and /unsubscribe, and only get, once per turn, how much their
community earned and is owed. Anyone else who is not an operator is told they are not
authorized. A message to anyone who is not an operator that Telegram refuses (e.g. they
blocked the bot) is dropped, never fatal: no outsider can stop the watchdog."""
import logging
import secrets
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from ln2oc_watchdog import format as fmt
from ln2oc_watchdog.config import Config
from ln2oc_watchdog.control import halt_info, ln2oc_up, request_halt
from ln2oc_watchdog.db import ReadOnlyDB
from ln2oc_watchdog.lnd import LndDown, ReadOnlyLnd
from ln2oc_watchdog.monitor import Event, Monitor
from ln2oc_watchdog.subscriptions import Subscriptions
from ln2oc_watchdog.telegram import Telegram, TelegramError
from ln2oc_watchdog.users import Users

logger = logging.getLogger("watchdog")

HALT_CONFIRM_SECONDS = 120   # a /halt button older than this does nothing
HALT_EFFECT_SECONDS = 30     # ln2oc must stop answering within this after a HALT
MAX_SWAPS = 50
STUCK_REPEAT_SECONDS = 600   # a FAILED swap with its invoice still ACCEPTED is repeated this often
FAILED_LOOKBACK = timedelta(hours=24)
FAILED_LIMIT = 200           # FAILED swaps looked up in LND per check
RETRY_MIN, RETRY_MAX = 5, 60  # seconds between retries while Telegram fails (doubling)

_NOT_SET = object()


def _utcnow() -> datetime:
    """Naive UTC, like the timestamps ln2oc stores."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Watchdog:
    def __init__(self, cfg: Config, tg: Telegram | None = None, clock=time.monotonic, lnd=None, now=_utcnow,
                 sleep=time.sleep):
        self.cfg = cfg
        self.sleep = sleep
        self.tg = tg or Telegram(cfg.api_url, cfg.token, cfg.test_env)
        self.clock = clock
        self.now = now
        # Refuses to start with a macaroon that grants anything but "read".
        self.lnd = lnd or ReadOnlyLnd(cfg.lnd_host, cfg.lnd_macaroon_path, cfg.lnd_tls_cert_path,
                                      cfg.lnd_tls_server_name)
        self.users = Users(cfg.allowed_ids, cfg.allowed_usernames, cfg.state_file)
        self.db = ReadOnlyDB(cfg.db_path)
        self.monitor = Monitor(self.db, cfg.monitor_file)
        self.subs = Subscriptions(cfg.community_subs_file)
        # (chat id, text, reply markup, to an operator?)
        self.outbox: deque[tuple[int, str, dict | None, bool]] = deque()
        self._booted = False
        self._retry = RETRY_MIN
        self.offset: int | None = None
        self.up: bool | None = None
        self.halt = _NOT_SET  # contents of the HALT file last seen (None: no HALT)
        self._halt_nonce: tuple[str, float] | None = None
        self._halted_at: float | None = None
        self.lnd_state: str | None = None   # "ok" | "unsynced" | "down"
        self.lnd_detail = ""
        self.spendable_sat: int | None = None
        self._low_balance: bool | None = None
        self._next_lnd_check = 0.0
        self._held_alerted: set[int] = set()          # bounded: only swaps still held
        self._stuck_alerted: dict[int, float] = {}    # bounded: FAILED_LIMIT

    # ---------------------------------------------------------------- loop

    def start(self) -> None:
        self._boot()
        self._flush()

    def _boot(self) -> None:
        me = self.tg.get_me()
        logger.info("Telegram bot @%s (id %s), %d allowed user(s), test_env=%s",
                    me.get("username"), me.get("id"), len(self.cfg.allowed_ids) + len(self.cfg.allowed_usernames),
                    self.cfg.test_env)
        for name in self.users.unbound():
            logger.warning("@%s is not bound yet: waiting for its first message to the bot", name)
        self.up = ln2oc_up(self.cfg.ln2oc_url)
        self.halt = halt_info(self.cfg.halt_file)
        lines = self._lnd_lines()
        if not self.monitor.resumed:
            lines.append(f"Sin registro de avisos anteriores: arranco desde el swap #{self.monitor.last_id} "
                         f"(lo anterior no se avisa uno por uno)")
        self.broadcast("\n".join(["👁 <b>watchdog arrancó</b> (solo mira, nunca mueve fondos)", self._status(),
                                  *lines]))
        self._booted = True

    def run_forever(self) -> None:
        while True:
            self.step()

    def step(self) -> None:
        """One turn; a transient Telegram failure waits and lets the next turn retry."""
        try:
            if not self._booted:
                self._boot()
            self.run_once()
        except TelegramError as e:
            if not e.transient:
                raise
            wait = max(self._retry, e.retry_after or 0)
            logger.warning("Telegram failed (%s): %d message(s) waiting, retrying in %d s", e, len(self.outbox), wait)
            self.sleep(wait)
            self._retry = min(self._retry * 2, RETRY_MAX)
            return
        self._retry = RETRY_MIN

    def run_once(self) -> None:
        self._flush()
        for update in self.tg.get_updates(self.offset, self.cfg.poll_seconds):
            self.offset = update["update_id"] + 1
            self.handle(update)
        self.check()

    def check(self) -> None:
        events = self.monitor.poll()
        balances = tx_fees = None
        if fmt.has_payout(events):
            try:
                balances = self.lnd.balances()
            except LndDown:
                pass  # the payout is still reported; the balances line says LND did not answer
            try:
                tx_fees = self.lnd.tx_fees(fmt.payout_txids(events))
            except LndDown:
                pass  # same: the miner fee paid shows as unknown
        lines = fmt.event_lines(events, balances, tx_fees)

        halt = halt_info(self.cfg.halt_file)
        if halt != self.halt:
            lines.append(f"🔴 HALT manual presente: {fmt.code(halt.strip())}" if halt is not None
                         else "🟢 HALT manual levantado (se borró el archivo)")
            self.halt = halt

        up = ln2oc_up(self.cfg.ln2oc_url)
        if up != self.up:
            lines.append("🟢 ln2oc volvió a responder" if up else "🔴 ln2oc dejó de responder (/healthz)")
            self.up = up
        if self._halted_at is not None:
            if not up:
                lines.append("✅ HALT efectivo: ln2oc ya no responde")
                self._halted_at = None
            elif self.clock() - self._halted_at > HALT_EFFECT_SECONDS:
                lines.append(f"⚠️ ln2oc SIGUE respondiendo {HALT_EFFECT_SECONDS} s después del HALT: "
                             f"¿tiene MANUAL_HALT_FILE y el volumen de control montado? Frenalo a mano "
                             f"(docker compose stop ln2oc)")
                self._halted_at = None

        lines += self._held_lines()
        lines += self._lnd_lines()
        for message in fmt.pack(lines):
            self.broadcast(message)
        self._community_notices(events)
        self._flush()
        self.monitor.save()  # everything polled so far was delivered

    def _held_lines(self) -> list[str]:
        """Each payment held longer than WATCHDOG_HELD_ALERT_MINUTES, once."""
        held = self.db.held_swaps()
        self._held_alerted &= {s["id"] for s in held}
        limit = timedelta(minutes=self.cfg.held_alert_minutes)
        now = self.now()
        out = []
        for s in held:
            age = now - datetime.fromisoformat(str(s["updated_at"]))
            if s["id"] not in self._held_alerted and age >= limit:
                self._held_alerted.add(s["id"])
                out.append(f"⏳ #{s['id']} retenido hace {int(age.total_seconds() // 60)} min "
                           f"(umbral {self.cfg.held_alert_minutes}): {fmt.sats(s['amount_sat'])} sats. "
                           f"¿La wallet tiene una tx sin confirmar? (/status)")
        return out

    def _lnd_lines(self) -> list[str]:
        """LND up and synced, low on-chain balance, FAILED swaps whose invoice is still
        ACCEPTED (the payer's HTLC stays stuck). Read-only: reports, never fixes."""
        if self.clock() < self._next_lnd_check:
            return []
        self._next_lnd_check = self.clock() + self.cfg.lnd_check_seconds
        out = []
        stuck = None
        try:
            snap = self.lnd.snapshot()
            state, detail = ("ok" if snap.synced else "unsynced"), f"bloque {snap.block_height}"
            self.spendable_sat = snap.spendable_sat
            since = (self.now() - FAILED_LOOKBACK).strftime("%Y-%m-%d %H:%M:%S")
            stuck = [s for s in self.db.recent_failed(since, FAILED_LIMIT)
                     if self.lnd.invoice_state(s["payment_hash"]) == "ACCEPTED"]
        except LndDown as e:
            state, detail = "down", str(e)[:300]
        if state != self.lnd_state:
            if self.lnd_state is not None:  # the startup message shows it in the status
                out.append({"ok": "🟢 LND responde y está sincronizado",
                            "unsynced": "🟠 LND responde pero NO está sincronizado",
                            "down": f"🔴 LND no responde: {fmt.code(detail)}"}[state])
            self.lnd_state = state
        self.lnd_detail = detail

        if state != "down" and self.cfg.low_balance_sat:
            low = self.spendable_sat < self.cfg.low_balance_sat
            if low != self._low_balance and (low or self._low_balance is not None):
                out.append(f"🪫 Saldo on-chain gastable bajo: {fmt.sats(self.spendable_sat)} sats "
                           f"(umbral {fmt.sats(self.cfg.low_balance_sat)}). Reponer a mano." if low else
                           f"🔋 Saldo on-chain repuesto: {fmt.sats(self.spendable_sat)} sats")
            self._low_balance = low

        if stuck is not None:
            ids = {s["id"] for s in stuck}
            self._stuck_alerted = {k: v for k, v in self._stuck_alerted.items() if k in ids}
            for s in stuck:
                last = self._stuck_alerted.get(s["id"])
                if last is None or self.clock() - last >= STUCK_REPEAT_SECONDS:
                    self._stuck_alerted[s["id"]] = self.clock()
                    out.append(f"⚠️ #{s['id']} FAILED con la invoice ACCEPTED: el HTLC del pagador sigue trabado. "
                               f"Cancelala a mano: {fmt.code('lncli cancelinvoice ' + s['payment_hash'])}")
        return out

    def _community_notices(self, events: list[Event]) -> None:
        """One message per subscribed community per turn: how many of its swaps succeeded,
        what it earned on them and what it is owed now. Nothing else about the swaps."""
        earned: dict[int, list[int]] = {}
        for e in events:
            s = e.swap
            if e.kind == "status" and s["status"] == "SUCCESS" and s["community_id"] is not None:
                n = earned.setdefault(s["community_id"], [0, 0])
                n[0] += 1
                n[1] += s["community_fee_sat"] or 0
        for cid, (swaps, sats) in sorted(earned.items()):
            sub = self.subs.get(cid)
            if sub is None:
                continue
            row = self.db.community_balance(cid)
            if row is None or row["telegram_username"] != sub["username"]:
                self.subs.drop(cid)
                logger.warning("Community %s: admin is no longer @%s, subscription dropped", sub["name"], sub["username"])
                self.broadcast(f"🔕 @{fmt.escape(sub['username'])} ya no es admin de {fmt.code(sub['name'])}: "
                               f"se dio de baja su suscripción")
                continue
            self._send(sub["chat_id"], fmt.community_success_text(sub["name"], swaps, sats, row["owed_sat"],
                                                                  self.cfg.operator_contact), operator=False)

    def broadcast(self, text: str) -> None:
        for user_id in self.users.recipients():
            self._send(user_id, text)

    def _send(self, chat_id: int, text: str, reply_markup: dict | None = None, operator: bool = True) -> None:
        self.outbox.append((chat_id, text, reply_markup, operator))

    def _flush(self) -> None:
        """In order; a message leaves the outbox only once Telegram accepted it. To anyone
        who is not an operator, a refusal (not a transient failure) drops the message and
        that chat's subscriptions: an outsider blocking the bot must not stop it."""
        while self.outbox:
            chat_id, text, markup, operator = self.outbox[0]
            try:
                self.tg.send(chat_id, text, markup)
            except TelegramError as e:
                if operator or e.transient:
                    raise
                self.outbox.popleft()
                names = self.subs.drop_chat(chat_id)
                logger.warning("Telegram refused a message to %s (%s): dropped%s", chat_id, e,
                               f", unsubscribed from {names}" if names else "")
                if names:
                    self.broadcast(f"🔕 No le pude escribir al admin de {', '.join(fmt.code(n) for n in names)} "
                                   f"({fmt.code(str(e)[:200])}): se dio de baja su suscripción")
                continue
            self.outbox.popleft()

    def _authorize(self, user: dict) -> bool:
        """Allowed? A username bound right now gets the current status; any notice
        (a binding, an impostor) goes to every allowed user."""
        allowed, notice = self.users.authorize(user)
        if notice:
            self.broadcast(notice)
            if allowed:
                self._send(user["id"], "👁 <b>ln2oc watchdog</b>\n" + self._status())
        return allowed

    # ---------------------------------------------------------------- updates

    def handle(self, update: dict) -> None:
        if "callback_query" in update:
            cb = update["callback_query"]
            user = cb.get("from", {})
            if not self._authorize(user):
                logger.warning("Ignoring button from unauthorized user id %s (@%s)", user.get("id"), user.get("username"))
                return
            self._on_button(cb, user)
            return
        msg = update.get("message")
        if not msg:
            return
        user = msg.get("from", {})
        if msg.get("chat", {}).get("type") != "private" or type(user.get("id")) is not int:
            logger.warning("Ignoring message from user id %s (@%s), chat %s",
                           user.get("id"), user.get("username"), msg.get("chat", {}).get("id"))
            return
        text = (msg.get("text") or "").strip()
        if not self._authorize(user):
            self._community_command(user, text)
            return
        if not text.startswith("/"):
            self._send(msg["chat"]["id"], fmt.HELP)
            return
        cmd, *args = text.split()
        cmd = cmd.split("@")[0].lower()
        self._send(msg["chat"]["id"], *self._command(cmd, args))

    def _community_command(self, user: dict, text: str) -> None:
        """Everyone who is not an operator. Only /subscribe and /unsubscribe exist here, and
        only for a community's admin; to anyone else: not authorized."""
        chat_id = user["id"]  # a private chat
        username = (user.get("username") or "").lower()
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        admin_of = self.db.communities_of_admin(username) if username else []
        logger.info("Message from non-operator %s (@%s): %r, admin of %s", chat_id, username, cmd,
                    [c["name"] for c in admin_of])
        if cmd == "/unsubscribe":
            names = self.subs.drop_chat(chat_id)
            if names:
                self._send(chat_id, fmt.community_unsubscribed_text(names), operator=False)
                self.broadcast(f"🔕 @{fmt.escape(username or str(chat_id))} se dio de baja de los avisos de "
                               f"{', '.join(fmt.code(n) for n in names)}")
            else:
                self._send(chat_id, "No estabas suscripto." if admin_of else fmt.NOT_AUTHORIZED, operator=False)
            return
        if not admin_of:
            self._send(chat_id, fmt.NOT_AUTHORIZED, operator=False)
            return
        if cmd == "/subscribe":
            new = self.subs.subscribe(admin_of, username, chat_id)
            self._send(chat_id, fmt.community_subscribed_text([c["name"] for c in admin_of]), operator=False)
            if new:
                self.broadcast(f"🔔 @{fmt.escape(username)} (id {chat_id}) se suscribió a los avisos de "
                               f"{', '.join(fmt.code(n) for n in new)}")
            return
        self._send(chat_id, fmt.COMMUNITY_HELP, operator=False)

    def _command(self, cmd: str, args: list[str]) -> tuple[str, dict | None] | tuple[str]:
        if cmd in ("/start", "/help"):
            return (fmt.HELP,)
        if cmd == "/status":
            return (self._status(),)
        if cmd == "/swaps":
            n = int(args[0]) if args and args[0].isdigit() else 10
            rows = self.db.recent_swaps(max(1, min(n, MAX_SWAPS)))
            return ("\n".join(fmt.swap_row(s) for s in rows) or "No hay swaps.",)
        if cmd == "/swap":
            if len(args) != 1 or not args[0].lstrip("#").isdigit():
                return ("Uso: /swap &lt;id&gt;",)
            swap = self.db.swap(int(args[0].lstrip("#")))
            return (fmt.swap_detail(swap) if swap else "No existe ese swap.",)
        if cmd == "/communities":
            return (fmt.communities_text(self.db.communities()),)
        if cmd == "/halt":
            if halt_info(self.cfg.halt_file) is not None:
                return ("🔴 Ya hay un HALT manual: " + fmt.code(halt_info(self.cfg.halt_file).strip()),)
            nonce = secrets.token_hex(8)
            self._halt_nonce = (nonce, self.clock())
            return (f"¿Frenar ln2oc? El worker termina la vuelta en curso (nunca corta un payout) y el proceso "
                    f"se cierra; no vuelve a arrancar hasta que se borre el archivo de HALT.\n"
                    f"El botón vence en {HALT_CONFIRM_SECONDS} s.",
                    {"inline_keyboard": [[{"text": "🔴 HALT", "callback_data": f"halt:{nonce}"},
                                          {"text": "Cancelar", "callback_data": "cancel"}]]})
        return ("Comando desconocido.\n\n" + fmt.HELP,)

    def _on_button(self, cb: dict, user: dict) -> None:
        data = cb.get("data") or ""
        message = cb.get("message") or {}
        pending, self._halt_nonce = self._halt_nonce, None  # every button is single-use
        if data.startswith("halt:") and pending and data == f"halt:{pending[0]}" \
                and self.clock() - pending[1] <= HALT_CONFIRM_SECONDS:
            created = request_halt(self.cfg.halt_file, user["id"], user.get("username"))
            self.tg.answer_callback(cb["id"], "HALT escrito" if created else "Ya había un HALT")
            self._edit(message, "🔴 HALT confirmado." if created else "🔴 Ya había un HALT.")
            if created:
                logger.critical("Manual HALT requested by Telegram user %s", user["id"])
                self._halted_at = self.clock()
                self.halt = halt_info(self.cfg.halt_file)
                self.broadcast(f"🔴 <b>HALT manual</b> pedido por {fmt.code(user.get('username') or user['id'])}. "
                               f"Espero que ln2oc deje de responder (≤ {HALT_EFFECT_SECONDS} s).")
            return
        self.tg.answer_callback(cb["id"], "Cancelado" if data == "cancel" else "Botón vencido: mandá /halt de nuevo")
        self._edit(message, "Cancelado." if data == "cancel" else "Botón vencido.")

    def _edit(self, message: dict, text: str) -> None:
        if message.get("message_id") and message.get("chat", {}).get("id"):
            self.tg.edit(message["chat"]["id"], message["message_id"], text)

    def _status(self) -> str:
        halt = halt_info(self.cfg.halt_file)
        return fmt.status_text(self.up, halt, self.db.status_totals(), self.db.open_swaps(), self.db.last_payout(),
                               self.lnd_state, self.lnd_detail, self.spendable_sat)
