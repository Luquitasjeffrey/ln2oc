import logging
import os
import signal
import sys

from ln2oc_watchdog.bot import Watchdog
from ln2oc_watchdog.config import ConfigError, load
from ln2oc_watchdog.macaroon import MacaroonError
from ln2oc_watchdog.users import StateError


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    # PID 1 in the container ignores SIGTERM unless it installs a handler.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        cfg = load()
    except ConfigError as e:
        logging.critical("Invalid configuration: %s", e)
        sys.exit(2)
    try:
        watchdog = Watchdog(cfg)
    except MacaroonError as e:
        logging.critical("Refusing to start: the LND macaroon must be read-only (readonly.macaroon): %s", e)
        sys.exit(2)
    except StateError as e:
        logging.critical("Refusing to start: %s", e)
        sys.exit(2)
    watchdog.run_forever()


if __name__ == "__main__":
    main()
