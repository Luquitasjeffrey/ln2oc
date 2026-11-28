"""Who may use the bot.

TELEGRAM_ALLOWED_USERS takes numeric ids and/or @usernames. A bot cannot message a
username (only a chat id), and a username can change hands, so a username is bound to
the id of the first account that writes with it (trust on first use) and the binding
is kept in WATCHDOG_STATE_FILE. Later, that username from another id is ignored (and
reported); the bound id stays authorized even if its owner renames. To rebind, delete
the state file."""
import json
import logging
import os
import re

logger = logging.getLogger("watchdog.users")

# Telegram usernames: 5-32 characters, letters, digits and underscores; case-insensitive.
USERNAME_RE = re.compile(r"[A-Za-z0-9_]{5,32}")


class StateError(Exception):
    pass


class Users:
    def __init__(self, ids: frozenset[int], usernames: frozenset[str], state_file: str):
        self.ids = ids
        self.usernames = usernames  # lowercase, without "@"
        self.state_file = state_file
        self.bound: dict[str, int] = self._load()
        self._reported: set[tuple[str, int]] = set()  # bounded by the configured usernames' impostors

    def _load(self) -> dict[str, int]:
        try:
            with open(self.state_file) as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except ValueError as e:
            raise StateError(f"{self.state_file} is not valid JSON: {e}") from None
        if not (isinstance(data, dict) and all(isinstance(k, str) and type(v) is int for k, v in data.items())):
            raise StateError(f"{self.state_file}: expected {{username: id}}")
        return data

    def _save(self) -> None:
        tmp = self.state_file + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.bound, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_file)

    def _bound_ids(self) -> set[int]:
        return {self.bound[u] for u in self.usernames if u in self.bound}

    def recipients(self) -> list[int]:
        return sorted(self.ids | self._bound_ids())

    def unbound(self) -> list[str]:
        return sorted(u for u in self.usernames if u not in self.bound)

    def authorize(self, user: dict) -> tuple[bool, str | None]:
        """(allowed, notice for the operators or None). Binds a configured username on
        its first message."""
        uid = user.get("id")
        if type(uid) is not int:
            return False, None
        if uid in self.ids or uid in self._bound_ids():
            return True, None
        name = (user.get("username") or "").lower()
        if name not in self.usernames:
            return False, None
        if name not in self.bound:
            self.bound[name] = uid
            self._save()
            logger.warning("Bound @%s to Telegram id %s", name, uid)
            return True, f"🔗 @{name} quedó vinculado al id {uid}"
        if (name, uid) in self._reported:
            return False, None
        self._reported.add((name, uid))
        logger.warning("@%s wrote from id %s but is bound to id %s: ignored", name, uid, self.bound[name])
        return False, (f"⚠️ @{name} escribió desde el id {uid}, pero está vinculado al id {self.bound[name]}: "
                       f"lo ignoro. Si cambiaste de cuenta, borrá {self.state_file}")
