#!/usr/bin/env bash
# Keep the schema owner's database URL where the web app can't read it.
#
#   ./scripts/split_env.sh          # safe to run again; does nothing once it is done
#
# The owner role is exempt from row-level security, so the web process must
# never hold its credentials. This moves SHOPPI_DATABASE_OWNER_URL from .env
# (which the web app loads) to .env.migrate (which only scripts/migrate.py and
# scripts/backup.sh read, and which the systemd sandbox hides from the service),
# and makes both files readable by you alone.
#
# .env is replaced in one step (a finished copy is renamed over it), so a full
# disk or an interruption leaves the original untouched.
set -euo pipefail

cd "$(dirname "$0")/.."
KEY=SHOPPI_DATABASE_OWNER_URL
LINE="^[[:space:]]*(export[[:space:]]+)?${KEY}="
umask 077

setting_in() {  # the last line of a file that sets KEY, exactly as written (minus any "export")
  grep -E "$LINE" "$1" | tail -n 1 | sed -E 's/^[[:space:]]*(export[[:space:]]+)?//; s/[[:space:]]+$//'
}

if [ -f .env ] && grep -Eq "$LINE" .env; then
  ENV_FILE="$(readlink -f .env)"   # if .env is a link, work on the file it points to
  setting="$(setting_in "$ENV_FILE")"
  if [ -f .env.migrate ] && grep -Eq "$LINE" .env.migrate; then
    if [ "$(setting_in .env.migrate)" != "$setting" ]; then
      echo ".env and .env.migrate both set ${KEY}, and not identically." >&2
      echo "Decide which is right, remove the other line by hand, and run this again. Nothing was changed." >&2
      exit 1
    fi
    echo ".env.migrate already has ${KEY}; removing the copy in .env."
  else
    printf '%s\n' "$setting" >> .env.migrate
    echo "Moved ${KEY} from .env to .env.migrate."
  fi

  rest="$(mktemp "$(dirname "$ENV_FILE")/.env.XXXXXX")"
  trap 'rm -f "$rest"' EXIT
  status=0
  grep -Ev "$LINE" "$ENV_FILE" > "$rest" || status=$?
  # grep exits 1 when every line was removed (fine) and 2 or more when it failed.
  if [ "$status" -gt 1 ]; then
    echo "Could not write the new .env (is the disk full?). Nothing in .env was changed." >&2
    exit 1
  fi
  kept=$(wc -l < "$rest")
  expected=$(grep -Evc "$LINE" "$ENV_FILE" || true)
  if [ "$kept" -ne "$expected" ]; then
    echo "The new .env came out incomplete ($kept of $expected lines). Nothing in .env was changed." >&2
    exit 1
  fi
  chmod 600 "$rest"
  mv -f "$rest" "$ENV_FILE"
  trap - EXIT
fi

for f in .env .env.migrate; do
  if [ -f "$f" ]; then chmod 600 "$f"; fi
done
if [ ! -f .env.migrate ]; then
  echo "No ${KEY} found in .env and no .env.migrate yet: migrations will use the local-development default."
fi
