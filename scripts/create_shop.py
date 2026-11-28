"""Create a shop and its owner from the command line.

    python scripts/create_shop.py

For servers where sign-up is closed (the default, see SHOPPI_ALLOW_SIGNUP): add a
shop without opening sign-up to everyone who can reach the app. Asks for the
details and the owner's password; nothing is taken from the command line, so the
password doesn't end up in your shell history.
"""

import getpass
import sys

from shoppi.auth import service as auth
from shoppi.core.commands import AppError
from shoppi.starter import install_starter


def main() -> int:
    shop_name = input("Shop name: ").strip()
    name = input("Owner's name: ").strip()
    email = input("Owner's email: ").strip()
    timezone = input("Timezone [America/New_York]: ").strip() or "America/New_York"
    password = getpass.getpass("Password (at least 8 characters): ")
    if password != getpass.getpass("Password again: "):
        print("The passwords don't match.", file=sys.stderr)
        return 1
    starter = input("Start with typical bays and a service catalog? [Y/n]: ").strip().lower() not in ("n", "no")
    try:
        token, _ = auth.signup(shop_name=shop_name, name=name, email=email, password=password, timezone_name=timezone)
        if starter:
            install_starter(auth.resolve_session(token))
        auth.end_session(token)  # the session sign-up starts is for a browser: nobody holds this one
    except AppError as e:
        print(e.message, file=sys.stderr)
        return 1
    print(f"Created {shop_name}. {email} can sign in now.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
