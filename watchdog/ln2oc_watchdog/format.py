"""Telegram texts (HTML parse mode). Everything that comes from the DB is escaped."""
from html import escape
from itertools import groupby

from ln2oc_watchdog.monitor import Event

MAX_CHARS = 3900          # Telegram's limit is 4096
MAX_MESSAGES = 5          # per batch of events; beyond that, a summary line

STATUS_ES = {
    "PENDING": "esperando pago",
    "INVOICE_HOLD": "pago retenido",
    "SUCCESS": "pagado on-chain",
    "FAILED": "reembolsado",
    "EXPIRED": "expirado",
    "MANUAL_REVIEW": "MANUAL_REVIEW",
}


def sats(n) -> str:
    return "?" if n is None else f"{int(n):,}".replace(",", ".")


def code(s) -> str:
    return f"<code>{escape(str(s))}</code>"


def _short(text, n=300) -> str:
    text = str(text or "")
    return escape(text if len(text) <= n else text[:n] + "…")


def _community(s: dict) -> str:
    return f" · comunidad {code(s['community'])}" if s.get("community") else ""


def split_ok(s: dict) -> bool:
    return s["amount_sat"] == s["gross_sat"] + s["operator_fee_sat"] + s["community_fee_sat"]


def payout_ok(s: dict) -> bool:
    return (s["payout_sat"] is not None and s["actual_fee_sat"] is not None
            and s["payout_sat"] + s["actual_fee_sat"] == s["gross_sat"])


def _warnings(s: dict) -> str:
    w = []
    if not split_ok(s):
        w.append("⚠️ monto ≠ gross + comisiones")
    if s["status"] == "SUCCESS" and not payout_ok(s):
        w.append("⚠️ payout + minería ≠ gross")
    return (" " + " ".join(w)) if w else ""


# ---------------------------------------------------------------- events

def _event_line(e: Event) -> str:
    s = e.swap
    if e.kind == "created":
        return (f"🆕 #{s['id']} creado: {sats(s['amount_sat'])} sats → {code(s['btc_address'])}"
                f"{_community(s)}{_warnings(s)}")
    st = s["status"]
    if st == "INVOICE_HOLD" and e.old == "PENDING":
        return f"⚡ #{s['id']} pago entrante retenido: {sats(s['amount_sat'])} sats"
    if st == "FAILED":
        return f"↩️ #{s['id']} reembolsado (hold invoice cancelada): {_short(s['error'])}"
    if st == "EXPIRED" and e.old == "PENDING":
        return f"⌛ #{s['id']} expiró sin pago"
    if st == "MANUAL_REVIEW":
        return f"🚨 #{s['id']} MANUAL_REVIEW (antes {e.old or '?'}): {_short(s['error'], 800)}"
    return f"✏️ #{s['id']} {e.old or '?'} → {st}{_warnings(s)}"  # anything else: e.g. resolved by hand


def _payout_block(swaps: list[dict]) -> str:
    first = swaps[0]
    lines = [f"₿ <b>Payout enviado</b> {code(first['txid'])}",
             f"   {len(swaps)} pago(s), {sats(sum(s['payout_sat'] or 0 for s in swaps))} sats a usuarios, "
             f"minería cobrada {sats(sum(s['actual_fee_sat'] or 0 for s in swaps))} sats "
             f"@ {first['fee_rate_sat_vb']} sat/vB"]
    for s in swaps:
        lines.append(f"   #{s['id']}: {sats(s['payout_sat'])} sats → {code(s['btc_address'])}{_warnings(s)}")
    return "\n".join(lines)


def event_lines(events: list[Event]) -> list[str]:
    """One entry per event, except the swaps paid in the same tx: one block per tx."""
    paid = [e for e in events if e.kind == "status" and e.swap["status"] == "SUCCESS"
            and e.old in ("INVOICE_HOLD", "PENDING")]
    out = [_event_line(e) for e in events if e not in paid]
    paid.sort(key=lambda e: (e.swap["txid"] or "", e.swap["id"]))
    for _, group in groupby(paid, key=lambda e: e.swap["txid"]):
        out.append(_payout_block([e.swap for e in group]))
    return out


def pack(lines: list[str]) -> list[str]:
    """Lines into at most MAX_MESSAGES messages under Telegram's length limit."""
    messages: list[str] = []
    cur = ""
    for i, line in enumerate(lines):
        line = line if len(line) <= MAX_CHARS else line[:MAX_CHARS] + "…"
        if cur and len(cur) + 1 + len(line) > MAX_CHARS:
            if len(messages) == MAX_MESSAGES - 1:
                messages.append(cur + f"\n… y {len(lines) - i} evento(s) más: /swaps")
                return messages
            messages.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        messages.append(cur)
    return messages


# ---------------------------------------------------------------- commands

HELP = """👁 <b>ln2oc watchdog</b>: solo mira, nunca mueve fondos.

/status — estado del servicio, HALT, totales por estado
/swaps [n] — últimos n swaps (10 por defecto, máx. 50)
/swap &lt;id&gt; — detalle de un swap
/communities — comunidades y montos adeudados
/halt — 🔴 frenar ln2oc (pide confirmación)"""


def swap_row(s: dict) -> str:
    return (f"#{s['id']} {s['status']} {sats(s['amount_sat'])} sats → {code(s['btc_address'])}"
            f"{_community(s)} · {escape(str(s['created_at'])[:19])}")


def swap_detail(s: dict) -> str:
    lines = [f"<b>Swap #{s['id']}</b>: {s['status']} ({STATUS_ES.get(s['status'], '?')}){_warnings(s)}",
             f"Destino: {code(s['btc_address'])}",
             f"Monto: {sats(s['amount_sat'])} sats",
             f"Comisión: {sats(s['operator_fee_sat'])} operador + {sats(s['community_fee_sat'])} comunidad"
             + (f" ({code(s['community'])})" if s.get("community") else ""),
             f"Gross (payout + minería): {sats(s['gross_sat'])} sats"]
    if s["txid"] or s["payout_sat"] is not None:
        lines += [f"Payout: {sats(s['payout_sat'])} sats, minería cobrada {sats(s['actual_fee_sat'])} sats "
                  f"@ {s['fee_rate_sat_vb']} sat/vB",
                  f"txid: {code(s['txid'])}"]
    lines += [f"payment_hash: {code(s['payment_hash'])}",
              f"Creado: {escape(str(s['created_at'])[:19])} UTC · actualizado: {escape(str(s['updated_at'])[:19])} UTC"]
    if s["error"]:
        lines.append(f"Error: {_short(s['error'], 1500)}")
    return "\n".join(lines)


def communities_text(rows: list[dict]) -> str:
    if not rows:
        return "No hay comunidades registradas."
    lines = ["<b>Comunidades</b> (adeudado = ganado en SUCCESS − pagado)"]
    total = 0
    for c in rows:
        owed = c["earned_sat"] - c["paid_sat"]
        total += owed
        flag = " ⚠️ NEGATIVO" if owed < 0 else ""
        lines.append(f"{code(c['name'])}: <b>{sats(owed)} sats</b> adeudados{flag} · ganado {sats(c['earned_sat'])}, "
                     f"pagado {sats(c['paid_sat'])}, {c['swaps']} swap(s)")
    lines.append(f"Total adeudado: <b>{sats(total)} sats</b>")
    return "\n".join(lines)


def status_text(up: bool | None, halt: str | None, totals: list[dict], open_swaps: list[dict],
                last_payout: dict | None, lnd_state: str | None = None, lnd_detail: str = "",
                spendable_sat: int | None = None) -> str:
    lnd = {"ok": f"🟢 sincronizado ({escape(lnd_detail)})", "unsynced": f"🟠 NO sincronizado ({escape(lnd_detail)})",
           "down": f"🔴 NO responde: {code(lnd_detail)}"}.get(lnd_state, "❔ sin chequear")
    lines = [f"ln2oc: {'🟢 responde' if up else '🔴 NO responde' if up is False else '❔ sin chequear'}",
             f"LND: {lnd}" + (f" · saldo on-chain gastable {sats(spendable_sat)} sats"
                              if spendable_sat is not None and lnd_state != "down" else ""),
             f"HALT manual: {'🔴 SÍ ' + code(halt.strip()) if halt is not None else 'no'}"]
    if totals:
        lines.append("Swaps: " + ", ".join(f"{t['status']} {t['n']} ({sats(t['amount_sat'])} sats)"
                                             for t in totals))
    else:
        lines.append("Swaps: ninguno")
    held = [s for s in open_swaps if s["status"] == "INVOICE_HOLD"]
    if held:
        lines.append(f"⚡ Retenidos: {len(held)}, {sats(sum(s['amount_sat'] for s in held))} sats")
    review = [s for s in open_swaps if s["status"] == "MANUAL_REVIEW"]
    for s in review:
        lines.append(f"🚨 #{s['id']} MANUAL_REVIEW: {_short(s['error'])}")
    if last_payout:
        lines.append(f"Último payout: {code(last_payout['txid'])} ({last_payout['n']} pago(s), "
                     f"{sats(last_payout['payout_sat'])} sats, {escape(str(last_payout['at'])[:19])} UTC)")
    return "\n".join(lines)
