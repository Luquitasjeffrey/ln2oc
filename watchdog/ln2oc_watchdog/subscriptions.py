"""Community admins subscribed to their community's notices (/subscribe, /unsubscribe).

A community's admin is the Telegram username the operator stored in
communities.telegram_username. /subscribe from that username binds its chat id to the
community; the binding is kept in WATCHDOG_COMMUNITY_SUBS_FILE as
{community id: {"name", "username", "chat_id"}}. Before each notice the bot checks that
the DB still names the same username: if the operator changed or removed it, the
subscription is dropped. A subscriber only ever gets the earnings of its own community."""
import json
import os

from ln2oc_watchdog.users import StateError


class Subscriptions:
    def __init__(self, state_file: str):
        self.state_file = state_file
        self.subs: dict[int, dict] = self._load()

    def _load(self) -> dict[int, dict]:
        try:
            with open(self.state_file) as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except ValueError as e:
            raise StateError(f"{self.state_file} is not valid JSON: {e}") from None
        ok = isinstance(data, dict) and all(
            k.isdigit() and isinstance(v, dict) and set(v) == {"name", "username", "chat_id"}
            and isinstance(v["name"], str) and isinstance(v["username"], str) and type(v["chat_id"]) is int
            for k, v in data.items())
        if not ok:
            raise StateError(f"{self.state_file}: expected {{community id: {{name, username, chat_id}}}}")
        return {int(k): v for k, v in data.items()}

    def _save(self) -> None:
        tmp = self.state_file + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({str(k): v for k, v in sorted(self.subs.items())}, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_file)

    def get(self, community_id: int) -> dict | None:
        return self.subs.get(community_id)

    def subscribe(self, communities: list[dict], username: str, chat_id: int) -> list[str]:
        """Binds chat_id to each community ({id, name}); returns the names newly bound."""
        new = []
        for c in communities:
            entry = {"name": c["name"], "username": username, "chat_id": chat_id}
            if self.subs.get(c["id"]) != entry:
                self.subs[c["id"]] = entry
                new.append(c["name"])
        if new:
            self._save()
        return new

    def drop(self, community_id: int) -> dict | None:
        entry = self.subs.pop(community_id, None)
        if entry is not None:
            self._save()
        return entry

    def drop_chat(self, chat_id: int) -> list[str]:
        """Every subscription of chat_id; returns the community names."""
        ids = [k for k, v in self.subs.items() if v["chat_id"] == chat_id]
        names = [self.subs.pop(k)["name"] for k in ids]
        if names:
            self._save()
        return sorted(names)
