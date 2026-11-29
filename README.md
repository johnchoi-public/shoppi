# shoppi

Shop management for car and truck service shops: one place for the schedule,
customer intake, work orders, bays, the team and their certifications, and
parts — with an assistant that can look things up and draft changes.

**New to the app?** [TUTORIAL.md](TUTORIAL.md) walks through every screen with the demo shop.

## What it does

- **Built-in calendar** (month / week / day / agenda, by mechanic, by bay). No external calendar needed.
- **Scheduling that knows the rules.** Jobs are only offered to mechanics whose certifications are valid on the day, in a bay that fits the vehicle and is open, when parts are on hand or due in. If nothing fits, it says why.
- **Customer intake** as a five-step staff wizard and as a separate customer-facing form (kiosk or link) that lands in a review queue. Each shop chooses which services (up to 12) the wizard offers as checkboxes, and in what order; the rest of the catalog is a dropdown away. A **Diagnosis** service is added automatically when only a concern is entered, so every visit can be scheduled.
- **Customers, vehicles and work orders**, with VIN decoding to fill in the vehicle details the scheduler depends on.
- **Bays** as first-class resources: own hours, size limits, equipment, closures, live status board.
- **Inventory**: stock, reservations for booked jobs, purchase orders, reorder suggestions, parts-catalog search.
- **Team**: certifications with expiry warnings, shifts, time off, apprentice supervision.
- **Phone-call transcripts**: pasted, uploaded or received from a phone system; requests found in a call become drafts in the intake queue.
- **Roles and history.** Owners and advisors can change everything. Mechanics can view, propose changes for approval, or be granted edit rights per area. Every change is recorded: who, what, when.
- **Assistant** (RAG over your documents plus tools over shop data). Any change it suggests is a proposal you confirm.
- **Multi-shop.** Many shops share one deployment; each shop's data is isolated in the database itself.

### What changed from the original prototype

The first version was a single-user calendar chatbot. It has been rebuilt as a platform:

| Before | Now |
|---|---|
| One user, no login | Multi-shop accounts, invites, roles, per-area edit grants |
| SQLite, tables created at start-up | Postgres with row-level security, Alembic migrations |
| Calendar events in a local file or Google | Built-in calendar that unions jobs, shifts, time off, bay closures, deliveries and events; Google is an optional one-way mirror |
| No shop concepts | Intake, customers, vehicles, work orders, bays, team, certifications, shifts, inventory, purchase orders, calls |
| The model wrote straight to the calendar | One command path for every write; assistant changes are proposals; a database trigger records history |
| Chroma document store | pgvector, isolated per shop |
| Plain-JS week view | React + Vite + TypeScript app, plus a login-free customer intake form |
| — | Integration framework: VIN decoding, parts catalogs, signed transcript webhooks, Google Calendar |

Most recent additions: a per-shop choice of the services offered on the intake screen, the Diagnosis option in intake, deleting customers and work orders (owners and advisors only), a ready-made dev login, and sign-in that still works when the browser refuses the session cookie.

## Setup

Requirements: Python 3.11, Node 26.13.1 (Vite 8 will not run on anything
older than 20.19 / 22.12), PostgreSQL 15+ with the
[pgvector](https://github.com/pgvector/pgvector) extension, and (for the
assistant) a language model — [Ollama](https://ollama.com) by default.

```bash
# macOS example
brew install postgresql@17 pgvector node && brew services start postgresql@17

# Linux (Debian/Ubuntu) example: setup_db.sh runs psql as 'postgres' via sudo.
# Ubuntu 24.04's own repo stops at Postgres 16, so add the PostgreSQL apt repo (PGDG) for 17:
sudo apt install -y postgresql-common && sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh
sudo apt install postgresql-17 postgresql-17-pgvector && sudo systemctl start postgresql
```

```bash
python3.11 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
python -m shoppi.integrations.credentials   # prints a key: put it in .env as SHOPPI_TOKEN_KEY

./scripts/setup_db.sh            # roles, databases (shoppi, shoppi_test) and extensions
python scripts/migrate.py        # tables, row-level security, triggers

(cd web && npm install && npm run build)   # builds the UI into the Python package

ollama pull nemotron-3.5-lightning          # chat model (any tool-calling model works)
ollama pull nomic-embed-text                # embeddings for document search
```

```bash
python scripts/run_web.py        # http://127.0.0.1:8000 (SHOPPI_HOST / SHOPPI_PORT to change)
```

Open the app and choose **Create an account** to set up your own shop, or load the demo shop.
(Sign-up is open only until the first account exists; after that people join by invite,
and `python scripts/create_shop.py` adds another shop. See [Accounts](#accounts).)

```bash
python scripts/seed_demo.py        # demo shop "Northside Auto & Truck": prints its logins and an intake link
python scripts/create_dev_login.py # an extra owner login in the demo shop, for testing
```

Both scripts print the email addresses. The passwords are local throwaway
defaults set at the top of each script (override with `SHOPPI_DEMO_PASSWORD` /
`SHOPPI_DEV_PASSWORD`). Never run either against a real deployment.

Ollama is only needed for the assistant, document search and turning phone calls into intake drafts. Everything else works without it.

For UI development run `npm run dev` in `web/` (port 5173, proxies `/api` to the Python server).
After changing anything under `web/src`, run `npm run build` again for the Python server to serve it.

`docker-compose.yml` runs Postgres with pgvector if you prefer Docker to a local install:
`docker compose up -d db`, then the same `setup_db.sh` / `migrate.py` steps with `PGHOST=localhost`.

### After pulling new code

```bash
pip install -e ".[dev]"
python scripts/migrate.py
(cd web && npm install && npm run build)
```

`migrate.py` is safe to run every time: it applies new migrations and re-applies the security policies and triggers.

## Configuration

Everything is set through `SHOPPI_*` environment variables (see `.env.example`).

| Setting | Meaning |
|---|---|
| `DATABASE_URL` | The app's database role, which row-level security applies to |
| `DATABASE_OWNER_URL` | The schema owner, for `migrate.py` and `backup.sh` only. The web app never loads it; on a server it lives in `.env.migrate` (see [Deploying](#deploying)) |
| `BASE_URL` | Public address, used in invite links, intake links, emailed links and OAuth redirects |
| `COOKIE_SECURE` | Set to `true` when served over HTTPS (also turns on HSTS) |
| `ALLOW_SIGNUP` | `true` lets anyone who can reach the app create a shop. Default `false`: only the first account can sign up |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_FROM` / `SMTP_SECURITY` | Optional outgoing email: sign-up confirmation and password-reset links |
| `PASSWORD_LOG_N` | scrypt cost for passwords (N = 2^n, default 17). Raising it upgrades each hash at that person's next sign-in |
| `CHAT_RETENTION_DAYS` | Assistant conversations are deleted after this long without a message (default 90; 0 keeps them) |
| `FRAME_ANCESTORS` | Who may show the app in a frame (default `'none'`) |
| `TOKEN_KEY` | Fernet key that encrypts integration credentials |
| `LLM_PROVIDER` / `LLM_MODEL` / `LLM_BASE_URL` | Chat model. Any LangChain provider: `ollama`, `anthropic`, `openai` (also vLLM and other OpenAI-compatible servers via `LLM_BASE_URL`) |
| `EMBEDDING_PROVIDER` / `EMBEDDING_MODEL` / `EMBEDDING_DIM` | Embedding model for document search, and its vector width |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Optional: enables "Sign in with Google" and the Google Calendar mirror |
| `UPLOAD_DIR` | Where uploaded documents are kept (default `data/uploads`) |

**Changing the language model** is a config change only: `src/shoppi/llm/factory.py` is the one place a provider is chosen. For a hosted model install its LangChain package (e.g. `pip install langchain-anthropic`) and set the provider, model and API key.

## How it is put together

```
src/shoppi/
  db/            models, tenant_tx (the only way to get a session), row-level security, migrations
  auth/          users, shops, memberships, sessions, invites
  core/          commands.py (the single write path), permissions.py, actor.py
  domain/        one module per feature area: commands and queries
  scheduling/    engine.py (pure rules: certifications, bays, shifts, parts) + service.py (loads data)
  integrations/  interfaces + registry; VIN decoding, parts catalogs, transcripts, Google
  knowledge/     document store on pgvector
  agent/         the assistant: prompt, and tools generated from the command registry
  web/           FastAPI app; serves the built React UI from web/dist
  starter.py     default bays and service catalog for a new shop
web/             React + Vite + TypeScript source
scripts/         setup_db.sh, migrate.py, run_web.py, create_shop.py, reset_password.py, seed_demo.py, create_dev_login.py
tests/           runs against a real Postgres (shoppi_test)
```

Four ideas hold it together:

1. **Isolation is enforced by the database.** Every shop table carries `shop_id` and a row-level security policy; the app connects as a role that cannot bypass it. A query that forgets a filter still only sees its own shop. `tests/test_isolation.py` fails if a table is added without a policy.
2. **One write path.** Every change is a registered *command* (`core/commands.py`). Screens, the assistant, the public intake form and integrations all go through `execute()`, which checks permissions, turns a view-only user's edit into a change request, and is the only caller of handlers.
3. **History is written by a trigger**, not by application code, so no path can skip it. Secrets are excluded, and a history row is shown only to people who may view the area its record belongs to.
4. **The scheduler is deterministic code**, not the language model (`scheduling/engine.py`). The assistant asks it for options like any screen does.

### Permissions

| | Owner / Advisor | Mechanic |
|---|---|---|
| Everything | edit | view (except shop settings, integrations and — unless enabled — phone calls) |
| Changing something | applied immediately | sent as a change request for an owner or advisor to approve |
| Edit rights for one area | — | can be requested or granted, optionally time-limited (Requests → Edit access) |
| Own scheduled jobs | — | can mark started / paused / finished |
| Deleting a customer or work order | yes | never: not with edit rights, not as a change request |
| History | everything | only for areas they can view (not settings, members, access grants, other people's requests or, unless enabled, phone calls) |

Owners and advisors differ in one thing: **who the owners are**. Only an owner can invite an owner, make someone an owner, or demote or disable one, and a shop always keeps at least one active owner.

A legally required certification (EV high-voltage, EPA 609, inspector licences, CDL) can never be overridden when scheduling. Other rules can be overridden by an owner or advisor with a reason, which is kept in the history. The override is recorded with the rules it covered: if anything else about the job later stops being true (or a legally required certification lapses), the job is flagged for reassignment like any other. Confirming a proposal is not an override: a mechanic who confirms their own assistant proposal, or approves a colleague's request in an area they can edit, does not lend it a manager's authority.

The assistant acts with the signed-in person's permissions, its changes always wait for confirmation, and it has no tools for deleting customers or work orders.

### Deleting records

- **Work order:** removes its lines, scheduled jobs and part reservations, freeing the mechanic, bay and parts. Refused while a job is in progress or paused.
- **Customer:** removes their vehicles, work orders, phone calls and transcripts. The dialog lists what will go and asks for the customer's name.
- **Phone call** (deleted by hand, with its customer, or by the shop's retention setting): removes the call, its transcript and the copy indexed for search.
- **Deleting a customer or a call also clears the copies.** History keeps the fact of each change (who, what kind, when) but its contents are blanked, and a change request about the deleted record is closed with its details removed. A work order deleted on its own stays readable in History.
- **Kept either way:** parts already used stay deducted from stock, uploaded documents stay (unfiled), and intake submissions stay in the queue (unlinked, still showing what the customer entered).
- To stop work but keep the record, **Cancel** the work order instead.
- **Assistant conversations** hold what the assistant looked up. One is deleted when its user deletes it, when that member is disabled, or after `CHAT_RETENTION_DAYS` without a message.

### Accounts

- **Passwords** are hashed with scrypt. An unknown address gets the same answer, after the same amount of work, as a wrong password.
- **Sign-in attempts are limited three ways:** 30 attempts per 5 minutes from one client (trying one password on many accounts), 10 wrong passwords per 15 minutes from one client on one account, and 100 wrong passwords per hour on one account from everywhere (many clients sharing the guessing). Only the last can keep the account's real owner out, and no single client can reach it; a password reset clears it.
- **Sign-up is closed by default.** The first account on a new server can always be created; after that people join by invite. Set `SHOPPI_ALLOW_SIGNUP=true` to open it, or add a shop with `python scripts/create_shop.py`.
- **With outgoing email** (`SHOPPI_SMTP_*`): signing up creates nothing until the emailed link is opened *and* the password chosen at sign-up is entered again. The link shows the person reads that mailbox; the password shows they are the one who filled in the form, so signing up with someone else's address gets nowhere. The form answers the same way whether or not the address already has an account, and **Forgot password?** emails a one-time link.
- **Without it:** sign-up is immediate, and a password is reset by whoever runs the server: `python scripts/reset_password.py someone@example.com` prints a one-time link to hand over (`--set` to choose the password there).
- **Settings → Your account:** change your password (which signs out your other devices), sign out everywhere else, connect Google.
- **Google sign-in** finds an account by the Google identity linked to it. The same email address is only enough to link one when the account's address has been confirmed by an emailed link; otherwise the owner of the account connects Google from Settings while signed in. An address somebody merely typed into a form is never trusted.

### Sign-in sessions

A session is an opaque random token in an HttpOnly, SameSite=Lax cookie. Every sign-in route also returns the token, and the API accepts it as `Authorization: Bearer <token>`. The web UI uses that only when the browser refuses to keep the cookie (cookies blocked or restricted by privacy settings): it then keeps the token for the current tab and shows a notice saying so. Without the fallback, sign-in succeeded on the server and failed silently in the browser, with `401` on `GET /api/auth/me`.

### Request limits and headers

`web/security.py` sits in front of every route. Request bodies are capped before they are read (64 KB for sign-in and the public form, 4 MB for the API, 2 MB for webhooks, 20 MB for uploads), an upload is refused before any of it is read unless the sender is signed in, and uploaded files are parsed off the event loop (PDFs in a separate, time- and memory-limited process). Every response carries a Content-Security-Policy that allows only the app's own scripts and forbids framing, plus `nosniff`, `Referrer-Policy: no-referrer` and, over HTTPS, HSTS.

### HTTP API

The API is deliberately thin, so nothing can bypass permissions or history:

| Endpoint | Purpose |
|---|---|
| `POST /api/q/<query name>` | Read |
| `POST /api/cmd/<command name>` | Write, or propose a change if the caller only has view access |
| `POST /api/chat` | Assistant, streamed as server-sent events |
| `/api/public/intake/<token>` | The customer intake form (no login; can only create a pending submission) |
| `POST /api/integrations/<key>/webhook/<shop hook id>` | Signed inbound webhooks, e.g. call transcripts |

State-changing requests must carry the header `X-Requested-With: shoppi`. Times are shop-local with no UTC offset (`2026-11-06T15:00:00`); the server attaches the shop's timezone.

## Integrations

Settings → Integrations. Nothing in the app depends on them.

| Integration | What it does | Connect |
|---|---|---|
| VIN decoding (NHTSA) | Fills in year, make, model, engine, fuel type and weight class. Only the VIN is sent. | On by default |
| Supplier price file (CSV) | Upload a price list and search it like a catalog | Upload under Inventory → Find parts |
| Demo parts catalog | Sample data for trying out search and ordering | Switch on |
| Call transcripts (signed webhook) | Receives finished call transcripts; drafts go to the intake queue | Connect, copy the secret and URL into your phone system |
| Google Calendar | One-way mirror of the shop calendar | Connect (needs the Google OAuth client configured) |

### Adding an integration

Subclass `Integration` plus a capability interface from `src/shoppi/integrations/base.py`, and register an instance in `registry.py`:

- `VinDecoder.decode(vin)`
- `PartsCatalogProvider.search(...)`, optional `place_order(...)` (set `supports_ordering = True`)
- `TranscriptSource.verify_webhook(...)` and `parse(payload)` — the provider then posts to `/api/integrations/<key>/webhook/<shop hook id>`
- `CalendarMirror.sync(...)`

Declare `connect = "api_key"` with `fields` for a credentials form, or `"oauth"` and implement `oauth_url` / `oauth_exchange`. Credentials arrive decrypted in `creds`; the rest of the app never talks to a vendor directly, so nothing else changes.

Call transcripts in the normalised JSON shape (sign the raw body with HMAC-SHA256, hex, in `X-Shoppi-Signature`):

```json
{"external_id": "abc123", "from_number": "+15552017788", "started_at": "2026-11-12T14:03:00Z",
 "duration_s": 95, "consent_noted": true,
 "segments": [{"speaker": "Customer", "text": "My brakes are grinding."}]}
```

Call-recording consent rules differ by state. The app records whether consent was noted; your phone system must give whatever notice your state requires.

## Tests

```bash
pytest
```

150 tests covering shop isolation, permissions and change requests, the scheduling rules, each feature area, the web layer, and the security behaviour (request limits, accounts and sign-in throttling, overrides, who sees history, deletion, response headers). They need the `shoppi_test` database from `scripts/setup_db.sh` (row-level security and booking constraints can't be exercised on anything but Postgres). They don't need Ollama, Google or network access.

## Deploying

The app runs as a systemd service bound to `127.0.0.1:8000`, and
[Tailscale](https://tailscale.com) publishes it over HTTPS. **Serve** shares it
only with devices on your tailnet; **Funnel** puts the same URL on the public
internet (needed for customer intake links). There's no router port-forwarding,
no domain to buy and no certificate to manage.

```
browser ──HTTPS──▶ tailscaled (serve / funnel) ──▶ 127.0.0.1:8000 shoppi ──▶ Postgres, Ollama (localhost)
```

### One-time setup

```bash
# 1. Ollama as a service (listens on 127.0.0.1:11434), plus the models
curl -fsSL https://ollama.com/install.sh | sh
ollama pull nemotron-3.5-lightning && ollama pull nomic-embed-text

# 2. Real database passwords (setup_db.sh created the roles with dev defaults)
sudo -u postgres psql -c "ALTER ROLE shoppi_app PASSWORD '<app password>'" \
                      -c "ALTER ROLE shoppi_owner PASSWORD '<owner password>'"

# 3. Tailscale admin console → DNS: turn on MagicDNS and HTTPS Certificates. Then find the name:
tailscale status --json | jq -r .Self.DNSName      # e.g. myhost.tail1234.ts.net.
```

Then set these in `.env`:

```bash
SHOPPI_BASE_URL=https://myhost.tail1234.ts.net     # no trailing dot or slash
SHOPPI_COOKIE_SECURE=true
SHOPPI_TOKEN_KEY=<one non-empty key>                # only one line for it
SHOPPI_DATABASE_URL=postgresql+psycopg://shoppi_app:<app password>@localhost:5432/shoppi
SHOPPI_DATABASE_OWNER_URL=postgresql+psycopg://shoppi_owner:<owner password>@localhost:5432/shoppi
```

Then, with the app's Python environment active (`conda activate shoppi` or `source .venv/bin/activate`):

```bash
SKIP_PULL=1 ./scripts/deploy.sh         # install, migrate, build the UI
./scripts/install_service.sh            # installs + starts shoppi.service and the nightly backup timer
sudo tailscale serve --bg http://127.0.0.1:8000    # private: tailnet devices only
```

`install_service.sh` also locks the deployment down, and is safe to run again:

- **The owner URL leaves `.env`.** `scripts/split_env.sh` moves `SHOPPI_DATABASE_OWNER_URL` into `.env.migrate` and makes both files readable by you only. The owner role is exempt from row-level security, so the web app must never be able to read it; `migrate.py` and `backup.sh` look in `.env.migrate` first.
- **The service runs in a sandbox** (`deploy/shoppi-hardening.conf`, installed as a systemd drop-in). It sees a read-only filesystem and an empty `/home` containing only this folder (read-only), its Python environment (read-only) and `data/` (writable). `.env.migrate`, `.git` and `secrets/` are hidden from it. Check it with `systemd-analyze security shoppi`.
- If the service won't start inside the sandbox on your system, the script shows the log, takes the sandbox back out so the app stays up, and exits with an error. `SHOPPI_NO_HARDENING=1` installs without it.
- A custom `SHOPPI_UPLOAD_DIR` outside `data/` needs adding to `BindPaths=` and `ReadWritePaths=` in that file.

Install Tailscale on each phone or laptop that needs the app and open the `SHOPPI_BASE_URL` address.
Keep the machine awake (`sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target`).

### Releasing

```bash
./scripts/deploy.sh      # git pull → pip install → migrate.py → npm build → restart → health check
```

`migrate.py` re-applies the security policies every time, so a new table can't ship unprotected.

### Backups

`shoppi-backup.timer` runs `scripts/backup.sh` nightly at 03:30. It writes a `pg_dump` of the database plus a tarball of the uploads to `~/shoppi-backups` and keeps the newest 14 of each.
To restore, run `pg_restore --clean --if-exists -d <owner url> <dump>` and then `python scripts/migrate.py`.

### Going public

1. **Remove known-password logins first.** `seed_demo.py` and `create_dev_login.py` create logins with published default passwords. Use a database that never had them, or delete the demo shop and its users.
   Sign-up stays closed unless you set `SHOPPI_ALLOW_SIGNUP=true`; if you open it, configure `SHOPPI_SMTP_*` too, so an account only exists once its email address is confirmed.
2. In the Tailscale admin console, allow Funnel for this machine (the `funnel` node attribute).
3. `sudo tailscale serve reset && sudo tailscale funnel --bg http://127.0.0.1:8000`. The URL stays the same, so `SHOPPI_BASE_URL`, existing sessions and intake links keep working.
4. If Google sign-in or Calendar is configured, register `<SHOPPI_BASE_URL>/api/auth/google/callback` and `<SHOPPI_BASE_URL>/api/integrations/google_calendar/callback`.
5. Want your own domain later? Point a Cloudflare Tunnel (or Caddy with ports 80 and 443 forwarded) at `127.0.0.1:8000` and change `SHOPPI_BASE_URL`. Nothing else changes.

### Notes

- Keep the app on the restricted `shoppi_app` role; only migrations and backups use the owner, from `.env.migrate`.
- Rate limits use the client address from `X-Forwarded-For`. uvicorn trusts that header only from `127.0.0.1`, which is where tailscaled connects from. The limits live in process memory (bounded), so stay on one worker or add a shared limiter at the proxy. IPv6 clients are counted by their /64. See [Accounts](#accounts) for the sign-in limits; the account-wide one (100 wrong passwords an hour) is the only way outsiders can keep an owner out, and it takes many client addresses working together.
- `SHOPPI_MAX_CONNECTIONS` (default 200) caps simultaneous connections; extra ones get a 503.
- Never run `seed_demo.py` or `create_dev_login.py` against a deployment.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| The page doesn't load at `localhost:8000` | The server isn't running: `python scripts/run_web.py` |
| The UI looks out of date after a code change | Rebuild it: `(cd web && npm run build)` |
| Errors about a missing column or table | Run `python scripts/migrate.py` |
| There is no **Create an account** link on the sign-in page | Sign-up is closed once the first account exists. Invite people from Settings → Members, add a shop with `python scripts/create_shop.py`, or set `SHOPPI_ALLOW_SIGNUP=true` |
| Someone forgot their password and there's no reset email | Outgoing email isn't configured: run `python scripts/reset_password.py their@email` and give them the link it prints |
| "Too many attempts" when signing in | Ten wrong passwords from one browser pause sign-in to that account from there for 15 minutes. Wait, reset the password (which clears it), or restart the service to clear every counter |
| A notice says you're signed in "for this tab only" | The browser isn't keeping the session cookie. The app still works; allow cookies for the site to stay signed in across tabs |
| The assistant doesn't answer, or a document shows as not indexed | Ollama isn't running or the models aren't pulled (`ollama pull …` above). The document is kept and can be indexed later |
| "Demo data not created" from `seed_demo.py` | The demo shop already exists; the script only runs once per database |
| Connecting an integration fails | `SHOPPI_TOKEN_KEY` isn't set in `.env` |
