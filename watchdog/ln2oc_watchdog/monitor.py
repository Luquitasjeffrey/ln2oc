"""Turns successive reads of the swaps table into events (created / status changed).

Memory stays bounded: only non-terminal swaps are remembered (PENDING and INVOICE_HOLD,
which ln2oc caps at MAX_PENDING_SWAPS, plus MANUAL_REVIEW, which halts ln2oc).

What has been reported (last swap id seen, status of each open swap) is kept in
WATCHDOG_MONITOR_FILE and saved only after its messages were delivered: after a restart
the watchdog picks up where it left off and reports, one by one, everything that
happened while it was down (a message may be repeated, never skipped). Without the file
(first run) it starts from the DB as it is."""
import json
import logging
import os
from dataclasses import dataclass

from ln2oc_watchdog.db import TERMINAL, ReadOnlyDB
from ln2oc_watchdog.users import StateError

logger = logging.getLogger("watchdog.monitor")

# New swaps read per poll; the rest come in the next polls.
NEW_PER_POLL = 500


@dataclass
class Event:
    kind: str              # "created" | "status"
    swap: dict
    old: str | None = None  # previous status (kind == "status"); None if never seen


class Monitor:
    def __init__(self, db: ReadOnlyDB, state_file: str):
        self.db = db
        self.state_file = state_file
        state = self._load()
        self.resumed = state is not None
        if state is None:
            self.last_id = db.max_swap_id()
            self.watched: dict[int, str] = {s["id"]: s["status"] for s in db.open_swaps()}
            logger.warning("No %s: starting from the DB as it is (swaps up to #%d are not reported)",
                           state_file, self.last_id)
        else:
            self.last_id, self.watched = state
            if self.last_id > db.max_swap_id():
                raise StateError(f"{state_file} has seen swap #{self.last_id} but the DB ends at "
                                 f"#{db.max_swap_id()}: a different DB? Delete the file to start over")
        self._saved = None if state is None else self._snapshot()
        self.save()  # first run: from here on, nothing is skipped

    def _load(self) -> tuple[int, dict[int, str]] | None:
        try:
            with open(self.state_file) as f:
                data = json.load(f)
        except FileNotFoundError:
            return None
        except ValueError as e:
            raise StateError(f"{self.state_file} is not valid JSON: {e}") from None
        if not (isinstance(data, dict) and type(data.get("last_id")) is int and isinstance(data.get("watched"), dict)
                and all(k.isdigit() and isinstance(v, str) for k, v in data["watched"].items())):
            raise StateError(f"{self.state_file}: expected {{last_id: int, watched: {{id: status}}}}")
        return data["last_id"], {int(k): v for k, v in data["watched"].items()}

    def _snapshot(self) -> dict:
        return {"last_id": self.last_id, "watched": {str(k): v for k, v in sorted(self.watched.items())}}

    def save(self) -> None:
        """Call only once the events polled so far were delivered."""
        snap = self._snapshot()
        if snap == self._saved:
            return
        tmp = self.state_file + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(snap, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_file)
        self._saved = snap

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
