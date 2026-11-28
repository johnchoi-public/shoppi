"""Reset someone's password from the server.

    python scripts/reset_password.py someone@example.com          # print a one-time link to give them
    python scripts/reset_password.py someone@example.com --set    # choose the new password here

For when there is no outgoing email (no SHOPPI_SMTP_HOST), or someone can't get
to their mailbox. The link works once, for an hour, and lets them choose their
own password. Either way the account is signed out everywhere.

Being able to run this means being able to take over any account: it needs the
app's database credentials, which is what protects it.
"""

import getpass
import sys

from shoppi.auth import service as auth
from shoppi.config import get_settings
from shoppi.core.commands import AppError


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    if len(args) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    found = auth.begin_password_reset(args[0], emailed=False)
    if found is None:
        print(f"No account uses {args[0]}.", file=sys.stderr)
        return 1
    email, token = found
    if "--set" not in argv:
        # The token is in the fragment, which the browser never sends: it won't appear in the server's access log.
        print(f"Give this link to {email}. It works once and expires in {auth.RESET_LINK_MINUTES} minutes:\n")
        print(f"  {get_settings().base_url}/reset#{token}\n")
        return 0
    password = getpass.getpass(f"New password for {email} (at least 8 characters): ")
    if password != getpass.getpass("Again: "):
        print("The passwords don't match.", file=sys.stderr)
        return 1
    try:
        auth.reset_password(token, password)
    except AppError as e:
        print(e.message, file=sys.stderr)
        return 1
    print(f"Password changed. {email} has been signed out everywhere.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
