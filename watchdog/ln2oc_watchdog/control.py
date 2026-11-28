"""The only two things the watchdog does outside its own process, neither of which moves
funds: create the HALT file (the red button) and GET ln2oc's /healthz."""
import json
import os
import urllib.request
from datetime import datetime, timezone


def halt_info(path: str) -> str | None:
    """Contents of the HALT file, or None if there is no HALT."""
    try:
        with open(path) as f:
            return f.read(500)
    except FileNotFoundError:
        return None


def request_halt(path: str, user_id: int, username: str | None) -> bool:
    """Creates the HALT file. False if it already existed (kept untouched). ln2oc only
    checks that it exists, so the contents are just a note for the operator."""
    note = json.dumps({"by": user_id, "username": username,
                       "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as f:
        f.write(note + "\n")
        f.flush()
        os.fsync(f.fileno())
    return True


def ln2oc_up(base_url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{base_url}/healthz", timeout=3) as resp:
            return resp.status == 200 and json.loads(resp.read()).get("status") == "ok"
    except Exception:
        return False
