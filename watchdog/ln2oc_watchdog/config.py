"""Settings from the environment. Anything missing or out of range: refuse to start."""
import os
import re
from dataclasses import dataclass

from ln2oc_watchdog.users import USERNAME_RE


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    token: str
    allowed_ids: frozenset[int]        # TELEGRAM_ALLOWED_USERS: numeric ids...
    allowed_usernames: frozenset[str]  # ...and @usernames (lowercase, no "@"), bound to an id on first use
    state_file: str                    # username -> id bindings (see users.py)
    monitor_file: str                  # what has been reported (see monitor.py)
    api_url: str          # Bot API base URL (a fake server in the tests)
    test_env: bool        # Telegram's test environment: /bot<token>/test/<method>
    db_path: str          # ln2oc's SQLite, opened read-only
    halt_file: str        # /halt creates it; ln2oc stops while it exists
    ln2oc_url: str        # base URL of the ln2oc API (GET /healthz)
    poll_seconds: int     # long-poll timeout of getUpdates = pace of the DB checks
    held_alert_minutes: int  # a payment held longer than this is reported (once)
    lnd_host: str
    lnd_macaroon_path: str   # must be read-only (checked at startup)
    lnd_tls_cert_path: str
    lnd_tls_server_name: str | None
    lnd_check_seconds: int   # pace of the LND checks
    low_balance_sat: int     # spendable on-chain balance below this is reported (0: off)
    community_subs_file: str  # community admins subscribed to their notices (see subscriptions.py)
    operator_contact: str     # CONTACT_TELEGRAM, without "@": who a community admin asks to get paid


_TOKEN_RE = re.compile(r"\d+:[A-Za-z0-9_-]{20,}")


def load(env=os.environ) -> Config:
    errors = []
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not _TOKEN_RE.fullmatch(token):
        errors.append("TELEGRAM_BOT_TOKEN missing or malformed (expected <id>:<secret> from @BotFather)")

    ids: set[int] = set()
    usernames: set[str] = set()
    for part in env.get("TELEGRAM_ALLOWED_USERS", "").split(","):
        part = part.strip()
        if not part:
            continue
        if part.isdigit():
            ids.add(int(part))
        elif part.startswith("@") and USERNAME_RE.fullmatch(part[1:]):
            usernames.add(part[1:].lower())
        else:
            errors.append(f"TELEGRAM_ALLOWED_USERS: {part!r} is neither a numeric user id nor an @username")
    if not ids and not usernames:
        errors.append("TELEGRAM_ALLOWED_USERS is empty (comma-separated @usernames or numeric user ids)")

    api_url = env.get("TELEGRAM_API_URL", "https://api.telegram.org").rstrip("/")
    if not api_url.startswith(("https://", "http://")):
        errors.append("TELEGRAM_API_URL must be an http(s):// URL")

    test_env = env.get("TELEGRAM_TEST_ENV", "0").strip()
    if test_env not in ("0", "1"):
        errors.append("TELEGRAM_TEST_ENV must be 0 or 1")

    ln2oc_url = env.get("WATCHDOG_LN2OC_URL", "http://ln2oc:8000").rstrip("/")
    if not ln2oc_url.startswith(("https://", "http://")):
        errors.append("WATCHDOG_LN2OC_URL must be an http(s):// URL")

    poll = env.get("WATCHDOG_POLL_SECONDS", "5").strip()
    if not poll.isdigit() or not (1 <= int(poll) <= 60):
        errors.append("WATCHDOG_POLL_SECONDS must be an integer in [1, 60]")

    def _int(name: str, default: int, lo: int, hi: int) -> int:
        raw = env.get(name, str(default)).strip()
        if not raw.isdigit() or not (lo <= int(raw) <= hi):
            errors.append(f"{name} must be an integer in [{lo}, {hi}]")
            return default
        return int(raw)

    held_alert = _int("WATCHDOG_HELD_ALERT_MINUTES", 30, 1, 1440)
    lnd_check = _int("WATCHDOG_LND_CHECK_SECONDS", 60, 10, 3600)
    low_balance = _int("WATCHDOG_LOW_BALANCE_SAT", 200_000, 0, 21_000_000 * 100_000_000)

    contact = env.get("CONTACT_TELEGRAM", "").strip().removeprefix("@")
    if not USERNAME_RE.fullmatch(contact):
        errors.append("CONTACT_TELEGRAM missing or not a Telegram username (the operator's: community admins "
                      "are told to write to it to get paid)")

    halt_file = env.get("WATCHDOG_HALT_FILE", "/control/HALT")
    state_file = env.get("WATCHDOG_STATE_FILE", "/control/watchdog-users.json")
    monitor_file = env.get("WATCHDOG_MONITOR_FILE", "/control/watchdog-monitor.json")
    db_path = env.get("WATCHDOG_DB_PATH", "/data/ln2oc.db")
    if errors:
        raise ConfigError("; ".join(errors))
    return Config(token=token, allowed_ids=frozenset(ids),
                  allowed_usernames=frozenset(usernames), state_file=state_file, monitor_file=monitor_file,
                  api_url=api_url, test_env=test_env == "1",
                  db_path=db_path, halt_file=halt_file, ln2oc_url=ln2oc_url, poll_seconds=int(poll),
                  held_alert_minutes=held_alert,
                  lnd_host=env.get("WATCHDOG_LND_GRPC_HOST", "lnd:10009"),
                  lnd_macaroon_path=env.get("WATCHDOG_LND_MACAROON_PATH", "/lnd/readonly.macaroon"),
                  lnd_tls_cert_path=env.get("WATCHDOG_LND_TLS_CERT_PATH", "/lnd/tls.cert"),
                  lnd_tls_server_name=env.get("WATCHDOG_LND_TLS_SERVER_NAME", "").strip() or None,
                  lnd_check_seconds=lnd_check, low_balance_sat=low_balance,
                  community_subs_file=env.get("WATCHDOG_COMMUNITY_SUBS_FILE", "/control/watchdog-communities.json"),
                  operator_contact=contact)
