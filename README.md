# Trading Copilot

A local, single-user web app for top-down chart analysis. It reads market data
from a local OpenAlgo server through the openalgo Python SDK. In later phases
an AI copilot explains market structure and draws its analysis on the chart,
and learns only from material the human approves.

The agent never places orders. This is enforced in code: the OpenAlgo gateway
allow-lists data methods only (`intervals` and `history` in Phase 1), and no
order UI exists.

The approved design is in `docs/phase0-research.md`.

## What Phase 1 delivers

Phase 1 is the foundation and the data layer. It has no agents, no chart
drawing and no ChatGPT sign-in yet.

- App skeleton: FastAPI on `127.0.0.1:8100`, Jinja2 templates, Tailwind CSS,
  vendored HTMX, light and dark themes.
- First-run setup creates the single admin login; after that every page needs
  a session. Login throttling locks the account for 15 minutes after 5 failed
  attempts; when the lock runs out the count starts again, and
  `uv run python scripts/unlock_admin.py` clears a lock by hand. All
  state-changing requests are CSRF-protected.
- Settings UI: OpenAlgo host, default top-down stack (M / W / D / 1H), answer
  style, theme and test symbol. The OpenAlgo API key is entered here only and
  stored encrypted.
- OpenAlgo connection test and an optional history probe.
- Broker timeframe discovery into the `timeframes` table. W and M are always
  built by resampling D bars, even when the broker offers them: a broker
  period bar is stamped at the period start, and the running week or month
  would stop being refreshed in the cache. The table is ready for Phase 2
  custom timeframes (`source` of broker, resampled or custom, with
  `base_code`, `rule_json` and `session_anchor`); discovery never overwrites
  a custom row.
- OHLCV cache in SQLite with coverage tracking: only missing ranges are
  fetched, the still-forming tail is refreshed on a schedule, and a repeat
  request makes no OpenAlgo calls. History calls are rate limited.
- Data check page and `GET /api/bars`, which report OpenAlgo calls and cache
  hits per request. If part of a range could not be fetched the response says
  so (`X-Bars-Partial: true`, and a note on the Data check page); resampled
  W and M periods over a missing range are left out rather than served
  half-built.
- SQLite schema managed by Alembic.

Supported exchanges: NSE, BSE, NFO, BFO, CDS, BCD, MCX, NSE_INDEX, BSE_INDEX,
MCX_INDEX, NCDEX, CRYPTO.

## Requirements

- Windows, macOS or Linux
- [uv](https://docs.astral.sh/uv/) with Python 3.12
- A running OpenAlgo server (default `http://127.0.0.1:5000`) and its API key

## Setup

```
uv sync
uv run python scripts/init_env.py      # creates .env with random app keys; never overwrites an existing .env
uv run alembic upgrade head            # optional: the app also migrates on startup
uv run copilot                         # serves on http://127.0.0.1:8100
```

Then open `http://127.0.0.1:8100`:

1. Create the admin login on the setup screen.
2. In Settings, Secrets tab, paste your OpenAlgo API key and save. Only a
   fingerprint is shown back.
3. Press Test connection. A successful test also discovers the broker's
   timeframes.
4. Open Data check to fetch and inspect bars for a symbol.

Environment variables (all prefixed `COPILOT_`, read from `.env` or the
process environment): `ENCRYPTION_KEY`, `PEPPER`, `SALT` (required, generated
by `init_env.py`), `HOST`, `PORT`, `DATA_DIR`, `LOG_LEVEL`,
`SESSION_IDLE_MINUTES`, `SESSION_MAX_HOURS`, `COOKIE_SECURE`, `AUTO_MIGRATE`,
`ALLOW_NON_LOOPBACK`, `EXTRA_HOSTS`. `.env.example` lists the ones `init_env.py` writes.

`HOST` must be a loopback address (`127.0.0.1`, `::1` or `localhost`). Any
other address is refused at startup unless `ALLOW_NON_LOOPBACK=true` is set,
and that in turn requires `COOKIE_SECURE=true` (so only behind an HTTPS
proxy). `EXTRA_HOSTS` lists additional Host header names to accept in that
setup; loopback names are always accepted.

### What lives where

- `.env`: app-level keys only (encryption key, pepper, salt) plus host, port,
  data dir and log level. Keep it private and back it up: changing or losing
  these keys makes stored secrets and password hashes unusable.
- `data/copilot.db`: settings, sealed secrets, timeframes and the OHLCV cache.
- `data/logs/copilot.log`: rotating log with secret redaction.

## Frontend assets

Templates use Tailwind CSS, built with the standalone CLI (no Node needed),
and a vendored, pinned HTMX at `app/static/js/htmx.min.js`. The built CSS at
`app/static/css/app.css` is committed. Tailwind drops classes that no template
uses, so rebuild after changing templates:

```
uv run python scripts/build_css.py           # downloads the CLI into tools/ if missing
uv run python scripts/build_css.py --watch   # rebuild on change
```

On Windows `scripts/build_css.ps1` does the same. `tools/` is gitignored.

## Running tests

```
uv run ruff check .
uv run ruff format --check .
uv run pytest -q                       # unit and integration tests; no network
uv run pytest -q tests/unit            # unit tests only
uv run pytest -q tests/integration     # integration tests only
```

Live tests talk to your local OpenAlgo server and are deselected by default.
They use the key stored in Settings when there is one: the app's own
settings are loaded (`.env` and `COPILOT_*` variables, so `COPILOT_DATA_DIR`
selects the data dir), the database is opened read-only and the key is
decrypted exactly as the app does it. The host and the test symbol come from
the saved preferences. Nothing is written to the database.

If no usable key is stored, they fall back to an environment variable. Set
it for the one command and do not write it to a file:

```
# PowerShell
$env:COPILOT_LIVE_OPENALGO_KEY = "<your key>"; uv run pytest -m live -q -s; Remove-Item Env:COPILOT_LIVE_OPENALGO_KEY

# bash
COPILOT_LIVE_OPENALGO_KEY="<your key>" uv run pytest -m live -q -s
```

With the fallback, `COPILOT_LIVE_OPENALGO_HOST` overrides the default host
`http://127.0.0.1:5000` and the test symbol is RELIANCE on NSE. The live
tests print where the key came from, the broker interval groups and the
depth of daily history; they never print the key.

## Security notes

- The app binds to loopback (`127.0.0.1`) and refuses a non-loopback bind
  unless explicitly allowed (see above). It is a single-user tool and is not
  meant to be exposed to a network.
- Only requests whose Host header names this app (`127.0.0.1`, `localhost`,
  `[::1]`) are answered; anything else gets 400. Binding to loopback alone
  does not stop DNS rebinding, where a website points its own name at
  127.0.0.1; the Host check does.
- Unsafe requests must carry the CSRF token, and if the browser says where
  they come from (`Origin` or `Referer`) it must be this app's own origin.
- Every response sends `X-Frame-Options: DENY`, a Content Security Policy
  (`frame-ancestors 'none'`, scripts, styles and forms from this origin only),
  `Referrer-Policy: same-origin` and `X-Content-Type-Options: nosniff`, so
  another local page cannot frame the app.
- The data endpoints that may call OpenAlgo (`/api/*`, `/data-check/result`)
  refuse requests a browser marks as cross-site or same-site
  (`Sec-Fetch-Site`), so a page on another local port cannot spend broker
  quota with `<img>` tags.
- `.env` holds only app-level keys. User secrets such as the OpenAlgo API key
  never go into `.env`, files, logs or the browser session.
- User secrets are entered only through the Settings UI and sealed with
  AES-256-GCM (sub-keys derived with HKDF from the app encryption key, the
  secret name bound as associated data). The OpenAlgo API key is also bound
  to the OpenAlgo host it was entered for (`v2:` tokens), so it can never be
  decrypted to be sent to another host, and changing the host in Settings
  deletes the stored key. The database stores only ciphertext; pages show
  only a fingerprint.
- Passwords are hashed with argon2id plus an HMAC pepper from `.env`.
- Sessions use signed, HttpOnly, SameSite=Lax cookies with idle and absolute
  timeouts. Each cookie carries the user's session epoch; logout increments
  it, so every cookie issued before (including a copy taken from the browser
  profile) stops working.
- Login attempts are serialised and counted atomically, so parallel guesses
  cannot get past the 5-attempt lock.
- Log output masks secret values. Error messages from OpenAlgo are redacted
  and shortened before they are shown or logged.
- The OpenAlgo gateway is built on the SDK's data-only client
  (`openalgo.data.DataAPI`, which has no order methods), keeps the client and
  credentials private and exposes only allow-listed data methods; unit tests
  enforce all of this.

## Roadmap

The project is built in nine phases, with a review after each one.

1. **Foundation and data (this phase).** Skeleton, database, secure settings
   and secrets, setup and login, OpenAlgo connection test, broker timeframe
   discovery, OHLCV cache.
2. **Timeframes and indicators.** Custom timeframe resampler (session-anchored
   intraday, holidays, incomplete last bar) and the indicator catalogue from
   the openalgo SDK, computed on broker and custom timeframes.
3. **Charts.** openalgo-charts integration, the two-way drawing adapter for
   agent-only drawings (human select, drag, accept, reject), indicators on the
   chart, chart state persistence.
4. **Sign in with ChatGPT.** Own OAuth registration, encrypted token record,
   provider interface, model discovery with capability flags, image probe.
5. **Analyst agent.** Analysis tools (swings, trend, balance zones, top-down
   summary), the Analyst agent reading chart state and proposing drawings,
   rich chat output (tables, charts, dashboards).
6. **Corrections and lessons.** Image attachments, accept, reject, drag and
   chat corrections, lesson capture, Teach mode.
7. **Memory and reflection.** Reflection on request, proposals for memories
   and best practices, each approved by the human before it takes effect.
8. **Skills.** Skill drafting, versioning, example images, replay tests by
   geometry match, approval and rollback.
9. **Personas and metrics.** Persona settings, Learning dashboard, per-model
   quality metrics.

Websocket live data and the Research agent (OpenAlgo data only) are added in
later phases once the history-based flow is reviewed.

## Licence

GNU Affero General Public License v3.0. See `LICENSE`.
