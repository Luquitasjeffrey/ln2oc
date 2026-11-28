"""Turns successive reads of the swaps table into events (created / status changed).

Memory stays bounded: only non-terminal swaps are remembered (PENDING and INVOICE_HOLD,
which ln2oc caps at MAX_PENDING_SWAPS, plus MANUAL_REVIEW, which halts ln2oc)."""
from dataclasses import dataclass

from ln2oc_watchdog.db import TERMINAL, ReadOnlyDB

# New swaps read per poll; the rest come in the next polls.
NEW_PER_POLL = 500


@dataclass
class Event:
    kind: str              # "created" | "status"
    swap: dict
    old: str | None = None  # previous status (kind == "status"); None if never seen


class Monitor:
    def __init__(self, db: ReadOnlyDB):
        self.db = db
        self.last_id = db.max_swap_id()
        self.watched: dict[int, str] = {s["id"]: s["status"] for s in db.open_swaps()}

    def _remember(self, swap: dict) -> None:
        if swap["status"] in TERMINAL:
            self.watched.pop(swap["id"], None)
        else:
            self.watched[swap["id"]] = swap["status"]

    def poll(self) -> list[Event]:
        events = []
        for swap in self.db.swaps_to_watch(list(self.watched)):
            if swap["id"] > self.last_id:
                continue  # created since the last poll: reported below
            old = self.watched.get(swap["id"])
            if swap["status"] != old:
                events.append(Event("status", swap, old))
            self._remember(swap)
        for swap in self.db.swaps_after(self.last_id, NEW_PER_POLL):
            events.append(Event("created", swap))
            if swap["status"] != "PENDING":  # it moved before we saw it
                events.append(Event("status", swap, "PENDING"))
            self._remember(swap)
            self.last_id = swap["id"]
        return events
