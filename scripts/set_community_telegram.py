"""Changes (or removes) the Telegram username of a community's admin, interactively: the
one the watchdog lets /subscribe to the community's notices. Runs inside the ln2oc
container: scripts/set_community_telegram.sh."""
import sys

from app.community import TELEGRAM_RULE, CommunityError, get_by_name, set_telegram_username
from app.db import SessionLocal, verify_schema


def main() -> int:
    verify_schema()
    name = input("name de la comunidad: ").strip()
    with SessionLocal() as db:
        community = get_by_name(db, name)
        if community is None:
            print(f"Error: no existe la comunidad {name!r}", file=sys.stderr)
            return 1
        print(f"\n  comunidad: {community.name}\n  telegram:  {community.telegram_username or '(ninguno)'}\n")
        telegram = input(f"nuevo telegram_username (vacío = ninguno; {TELEGRAM_RULE}): ").strip()
        if input(f"¿Guardar {telegram or '(ninguno)'!s}? [s/N]: ").strip().lower() != "s":
            print("Cancelado, no se cambió nada.")
            return 1
        try:
            community = set_telegram_username(db, name, telegram)
        except CommunityError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
    print(f"Guardado: {community.name} → {community.telegram_username or '(ninguno)'}. "
          f"Una suscripción del username anterior deja de recibir avisos.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
