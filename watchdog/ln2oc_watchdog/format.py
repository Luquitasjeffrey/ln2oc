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


def _pct(part: int, whole: int) -> str:
    return f"{part * 100 / whole:.2f}".replace(".", ",") + " %" if whole else "?"


def _split(s: dict) -> str:
    """Where the sats of a swap went."""
    parts = [f"usuario {sats(s['payout_sat'])}", f"minería cobrada {sats(s['actual_fee_sat'])}",
             f"operador {sats(s['operator_fee_sat'])}"]
    if s.get("community"):
        parts.append(f"comunidad {code(s['community'])} {sats(s['community_fee_sat'])}")
    return " · ".join(parts)


def balances_line(bal) -> str:
    """bal: lnd.Balances, or None if LND did not answer."""
    if bal is None:
        return "   Saldos: ❔ LND no respondió"
    pending = f" ({sats(bal.onchain_unconfirmed_sat)} sin confirmar)" if bal.onchain_unconfirmed_sat else ""
    return (f"   Saldos: on-chain {sats(bal.onchain_sat)}{pending} · LN {sats(bal.ln_local_sat)} · "
            f"<b>total {sats(bal.total_sat)}</b> sats")


def _signed(n: int) -> str:
    return ("+" if n >= 0 else "−") + sats(abs(n))


def _payout_block(swaps: list[dict], bal=None, paid_fee: int | None = None) -> list[str]:
    """One entry per line group, so a long payout is split between swaps, never inside one.
    paid_fee: the tx's real miner fee per LND (None: unknown). What the users were charged
    for mining minus that is the operator's, on top of the commission."""
    first = swaps[0]
    charged = sum(s["actual_fee_sat"] or 0 for s in swaps)
    out = [f"₿ <b>Payout enviado</b> {code(first['txid'])}\n"
           f"   {len(swaps)} pago(s), {sats(sum(s['payout_sat'] or 0 for s in swaps))} sats a usuarios, "
           f"minería cobrada {sats(charged)} sats @ {first['fee_rate_sat_vb']} sat/vB"]
    for s in swaps:
        fee = s["operator_fee_sat"] + s["community_fee_sat"]
        out.append(f"   #{s['id']}: {sats(s['payout_sat'])} sats → {code(s['btc_address'])}{_warnings(s)}\n"
                   f"      invoice cobrada: {sats(s['amount_sat'])} sats {code(s['invoice'])}\n"
                   f"      comisión cobrada: {sats(fee)} sats ({_pct(fee, s['amount_sat'])})\n"
                   f"      reparto: {_split(s)}")
    commission = sum(s["operator_fee_sat"] for s in swaps)
    if paid_fee is None:
        out.append(f"   Minería de la tx: pagada ❔ (LND no la informó) · cobrada {sats(charged)}")
        operator = f"operador {sats(commission)} comisión + minería ❔"
        mining = "minería pagada ❔"
    else:
        gain = charged - paid_fee
        out.append(f"   Minería de la tx: pagada {sats(paid_fee)} · cobrada {sats(charged)} · "
                   f"{_signed(gain)} para el operador" + (" ⚠️ pagada > cobrada" if gain < 0 else ""))
        operator = (f"<b>operador {sats(commission + gain)}</b> "
                    f"(comisión {sats(commission)} {'+' if gain >= 0 else '−'} minería {sats(abs(gain))})")
        mining = f"minería pagada {sats(paid_fee)}"
    communities: dict[str, int] = {}
    for s in swaps:
        if s.get("community"):
            communities[s["community"]] = communities.get(s["community"], 0) + s["community_fee_sat"]
    parts = [f"cobrado {sats(sum(s['amount_sat'] for s in swaps))}",
             f"usuarios {sats(sum(s['payout_sat'] or 0 for s in swaps))}", mining, operator]
    parts += [f"comunidad {code(name)} {sats(n)}" for name, n in sorted(communities.items())]
    out.append("   Neto: " + " · ".join(parts))
    out.append(balances_line(bal))
    return out


def has_payout(events: list[Event]) -> bool:
    return any(_is_payout(e) for e in events)


def _is_payout(e: Event) -> bool:
    return e.kind == "status" and e.swap["status"] == "SUCCESS" and e.old in ("INVOICE_HOLD", "PENDING")


def payout_txids(events: list[Event]) -> set[str]:
    return {e.swap["txid"] for e in events if _is_payout(e) and e.swap["txid"]}


def event_lines(events: list[Event], balances=None, tx_fees: dict[str, int] | None = None) -> list[str]:
    """One entry per event, except the swaps paid in the same tx: one block per tx.
    balances: lnd.Balances read right after the payout (None: LND did not answer).
    tx_fees: txid -> real miner fee per LND (None or missing txid: unknown)."""
    paid = [e for e in events if _is_payout(e)]
    out = [_event_line(e) for e in events if e not in paid]
    paid.sort(key=lambda e: (e.swap["txid"] or "", e.swap["id"]))
    for txid, group in groupby(paid, key=lambda e: e.swap["txid"]):
        out += _payout_block([e.swap for e in group], balances, (tx_fees or {}).get(txid))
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


# ---------------------------------------------------------------- community admins
# A community admin sees only this: its community, what it earned, what it is owed.

NOT_AUTHORIZED = "No estás autorizado para realizar esta operación."

COMMUNITY_HELP = """👁 <b>ln2oc</b>: avisos para admins de comunidad.

/subscribe — recibir un aviso cada vez que se completa un swap de tu comunidad
/unsubscribe — dejar de recibirlos"""


def community_subscribed_text(names: list[str]) -> str:
    return (f"✅ Suscripto a los avisos de {', '.join(code(n) for n in names)}: te aviso cada vez que se "
            f"completa un swap exitoso. /unsubscribe para dejar de recibirlos.")


def community_unsubscribed_text(names: list[str]) -> str:
    return f"Listo: ya no recibís avisos de {', '.join(code(n) for n in names)}."


def community_success_text(name: str, swaps: int, earned_sat: int, owed_sat: int, contact: str) -> str:
    what = ("Se completó un swap exitoso" if swaps == 1 else f"Se completaron {swaps} swaps exitosos")
    return (f"✅ {what} en tu comunidad {code(name)}: ganaste <b>{sats(earned_sat)} sats</b>. "
            f"Tu saldo a favor ahora es de <b>{sats(owed_sat)} sats</b>.\n"
            f"Para cobrarlo, contactate con @{escape(contact)}.")


def swap_row(s: dict) -> str:
    return (f"#{s['id']} {s['status']} {sats(s['amount_sat'])} sats → {code(s['btc_address'])}"
            f"{_community(s)} · {escape(str(s['created_at'])[:19])}")


def swap_detail(s: dict) -> str:
    lines = [f"<b>Swap #{s['id']}</b>: {s['status']} ({STATUS_ES.get(s['status'], '?')}){_warnings(s)}",
             f"Destino: {code(s['btc_address'])}",
             f"Monto: {sats(s['amount_sat'])} sats",
             f"Invoice: {code(s['invoice'])}",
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
        admin = f" · admin @{escape(c['telegram_username'])}" if c.get("telegram_username") else ""
        lines.append(f"{code(c['name'])}: <b>{sats(owed)} sats</b> adeudados{flag} · ganado {sats(c['earned_sat'])}, "
                     f"pagado {sats(c['paid_sat'])}, {c['swaps']} swap(s){admin}")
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
