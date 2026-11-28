"""The watchdog: one thread, one loop. Long-polls Telegram for commands, then reads the
DB for new events and checks ln2oc's /healthz, and tells the allowed users.

It NEVER moves funds: no LND access at all (no macaroon, no gRPC), the DB is read-only.
The only thing it can change is creating the HALT file (/halt), which makes ln2oc stop.

Any error that is not a bad command (Telegram unreachable, DB unreadable...) ends the
process; docker restarts it and the startup message summarizes the current state."""
import logging
import secrets
import time

from ln2oc_watchdog import format as fmt
from ln2oc_watchdog.config import Config
from ln2oc_watchdog.control import halt_info, ln2oc_up, request_halt
from ln2oc_watchdog.db import ReadOnlyDB
from ln2oc_watchdog.monitor import Monitor
from ln2oc_watchdog.telegram import Telegram

logger = logging.getLogger("watchdog")

HALT_CONFIRM_SECONDS = 120   # a /halt button older than this does nothing
HALT_EFFECT_SECONDS = 30     # ln2oc must stop answering within this after a HALT
MAX_SWAPS = 50

_NOT_SET = object()


class Watchdog:
    def __init__(self, cfg: Config, tg: Telegram | None = None, clock=time.monotonic):
        self.cfg = cfg
        self.tg = tg or Telegram(cfg.api_url, cfg.token, cfg.test_env)
        self.clock = clock
        self.db = ReadOnlyDB(cfg.db_path)
        self.monitor = Monitor(self.db)
        self.offset: int | None = None
        self.up: bool | None = None
        self.halt = _NOT_SET  # contents of the HALT file last seen (None: no HALT)
        self._halt_nonce: tuple[str, float] | None = None
        self._halted_at: float | None = None

    # ---------------------------------------------------------------- loop

    def start(self) -> None:
        me = self.tg.get_me()
        logger.info("Telegram bot @%s (id %s), %d allowed user(s), test_env=%s",
                    me.get("username"), me.get("id"), len(self.cfg.allowed_users), self.cfg.test_env)
        self.up = ln2oc_up(self.cfg.ln2oc_url)
        self.halt = halt_info(self.cfg.halt_file)
        self.broadcast("👁 <b>watchdog arrancó</b> (solo mira, nunca mueve fondos)\n" + self._status())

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

        for message in fmt.pack(lines):
            self.broadcast(message)

    def broadcast(self, text: str) -> None:
        for user_id in sorted(self.cfg.allowed_users):
            self.tg.send(user_id, text)

    # ---------------------------------------------------------------- updates

    def handle(self, update: dict) -> None:
        if "callback_query" in update:
            cb = update["callback_query"]
            user = cb.get("from", {})
            if user.get("id") not in self.cfg.allowed_users:
                logger.warning("Ignoring button from unauthorized user id %s", user.get("id"))
                return
            self._on_button(cb, user)
            return
        msg = update.get("message")
        if not msg:
            return
        user = msg.get("from", {})
        if user.get("id") not in self.cfg.allowed_users or msg.get("chat", {}).get("type") != "private":
            logger.warning("Ignoring message from unauthorized user id %s (chat %s)",
                           user.get("id"), msg.get("chat", {}).get("id"))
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
        return fmt.status_text(self.up, halt, self.db.status_totals(), self.db.open_swaps(), self.db.last_payout())
