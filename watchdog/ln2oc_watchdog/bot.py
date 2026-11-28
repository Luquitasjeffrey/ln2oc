"""The watchdog: one thread, one loop. Long-polls Telegram for commands, then reads the
DB for new events, checks ln2oc's /healthz and (every WATCHDOG_LND_CHECK_SECONDS) LND,
and tells the allowed users.

It NEVER moves funds: LND only through a macaroon verified at startup to grant nothing
but "read" (and only GetInfo / WalletBalance / LookupInvoice), the DB is read-only. The
only thing it can change is creating the HALT file (/halt), which makes ln2oc stop.

Any error that is not a bad command (Telegram unreachable, DB unreadable...) ends the
process; docker restarts it and the startup message summarizes the current state."""
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone

from ln2oc_watchdog import format as fmt
from ln2oc_watchdog.config import Config
from ln2oc_watchdog.control import halt_info, ln2oc_up, request_halt
from ln2oc_watchdog.db import ReadOnlyDB
from ln2oc_watchdog.lnd import LndDown, ReadOnlyLnd
from ln2oc_watchdog.monitor import Monitor
from ln2oc_watchdog.telegram import Telegram
from ln2oc_watchdog.users import Users

logger = logging.getLogger("watchdog")

HALT_CONFIRM_SECONDS = 120   # a /halt button older than this does nothing
HALT_EFFECT_SECONDS = 30     # ln2oc must stop answering within this after a HALT
MAX_SWAPS = 50
STUCK_REPEAT_SECONDS = 600   # a FAILED swap with its invoice still ACCEPTED is repeated this often
FAILED_LOOKBACK = timedelta(hours=24)
FAILED_LIMIT = 200           # FAILED swaps looked up in LND per check

_NOT_SET = object()


def _utcnow() -> datetime:
    """Naive UTC, like the timestamps ln2oc stores."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Watchdog:
    def __init__(self, cfg: Config, tg: Telegram | None = None, clock=time.monotonic, lnd=None, now=_utcnow):
        self.cfg = cfg
        self.tg = tg or Telegram(cfg.api_url, cfg.token, cfg.test_env)
        self.clock = clock
        self.now = now
        # Refuses to start with a macaroon that grants anything but "read".
        self.lnd = lnd or ReadOnlyLnd(cfg.lnd_host, cfg.lnd_macaroon_path, cfg.lnd_tls_cert_path,
                                      cfg.lnd_tls_server_name)
        self.users = Users(cfg.allowed_ids, cfg.allowed_usernames, cfg.state_file)
        self.db = ReadOnlyDB(cfg.db_path)
        self.monitor = Monitor(self.db)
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
        me = self.tg.get_me()
        logger.info("Telegram bot @%s (id %s), %d allowed user(s), test_env=%s",
                    me.get("username"), me.get("id"), len(self.cfg.allowed_ids) + len(self.cfg.allowed_usernames),
                    self.cfg.test_env)
        for name in self.users.unbound():
            logger.warning("@%s is not bound yet: waiting for its first message to the bot", name)
        self.up = ln2oc_up(self.cfg.ln2oc_url)
        self.halt = halt_info(self.cfg.halt_file)
        lines = self._lnd_lines()
        self.broadcast("\n".join(["👁 <b>watchdog arrancó</b> (solo mira, nunca mueve fondos)", self._status(),
                                  *lines]))

    def run_forever(self) -> None:
        self.start()
        while True:
            self.run_once()

    def run_once(self) -> None:
        for update in self.tg.get_updates(self.offset, self.cfg.poll_seconds):
            self.offset = update["update_id"] + 1
            self.handle(update)
        self.check()

    def check(self) -> None:
        lines = fmt.event_lines(self.monitor.poll())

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

    def broadcast(self, text: str) -> None:
        for user_id in self.users.recipients():
            self.tg.send(user_id, text)

    def _authorize(self, user: dict) -> bool:
        """Allowed? A username bound right now gets the current status; any notice
        (a binding, an impostor) goes to every allowed user."""
        allowed, notice = self.users.authorize(user)
        if notice:
            self.broadcast(notice)
            if allowed:
                self.tg.send(user["id"], "👁 <b>ln2oc watchdog</b>\n" + self._status())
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
        if msg.get("chat", {}).get("type") != "private" or not self._authorize(user):
            logger.warning("Ignoring message from user id %s (@%s), chat %s",
                           user.get("id"), user.get("username"), msg.get("chat", {}).get("id"))
            return
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            self.tg.send(msg["chat"]["id"], fmt.HELP)
            return
        cmd, *args = text.split()
        cmd = cmd.split("@")[0].lower()
        self.tg.send(msg["chat"]["id"], *self._command(cmd, args))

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
