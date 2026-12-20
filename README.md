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
  attempts. All state-changing requests are CSRF-protected.
- Settings UI: OpenAlgo host, default top-down stack (M / W / D / 1H), answer
  style, theme and test symbol. The OpenAlgo API key is entered here only and
  stored encrypted.
- OpenAlgo connection test and an optional history probe.
- Broker timeframe discovery into the `timeframes` table. W and M are built by
  resampling D bars when the broker does not offer them. The table is ready
  for Phase 2 custom timeframes (`source` of broker, resampled or custom, with
  `base_code`, `rule_json` and `session_anchor`).
- OHLCV cache in SQLite with coverage tracking: only missing ranges are
  fetched, the still-forming tail is refreshed on a schedule, and a repeat
  request makes no OpenAlgo calls. History calls are rate limited.
- Data check page and `GET /api/bars`, which report OpenAlgo calls and cache
  hits per request.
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
`SESSION_IDLE_MINUTES`, `SESSION_MAX_HOURS`, `COOKIE_SECURE`, `AUTO_MIGRATE`.
See `.env.example` for the names.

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
They read the key only from an environment variable, so set it for the one
command and do not write it to a file:

```
# PowerShell
$env:COPILOT_LIVE_OPENALGO_KEY = "<your key>"; uv run pytest -m live -q -s; Remove-Item Env:COPILOT_LIVE_OPENALGO_KEY

# bash
COPILOT_LIVE_OPENALGO_KEY="<your key>" uv run pytest -m live -q -s
```

`COPILOT_LIVE_OPENALGO_HOST` overrides the default host
`http://127.0.0.1:5000`. The live tests print the broker interval groups and
the depth of daily history.

## Security notes

- The app binds to loopback (`127.0.0.1`) by default. It is a single-user tool
  and is not meant to be exposed to a network.
- `.env` holds only app-level keys. User secrets such as the OpenAlgo API key
  never go into `.env`, files, logs or the browser session.
- User secrets are entered only through the Settings UI and sealed with
  AES-256-GCM (sub-keys derived with HKDF from the app encryption key, the
  secret name bound as associated data). The database stores only the `v1:`
  ciphertext; pages show only a fingerprint.
- Passwords are hashed with argon2id plus an HMAC pepper from `.env`.
- Sessions use signed, HttpOnly, SameSite=Lax cookies with idle and absolute
  timeouts. Session cookies are signed, not stored server-side, so logout
  clears only the cookie in that browser.
- Log output masks secret values. Error messages from OpenAlgo are redacted
  and shortened before they are shown or logged.
- The OpenAlgo gateway exposes data methods only; a unit test enforces the
  allow-list.

## Roadmap

Phases 1 to 4 follow the design doc; the later phases are indicative and may
be re-cut as the earlier ones land.

1. **Foundation and data (this phase).** Skeleton, secure settings and
   secrets, setup and login, OpenAlgo connection test, timeframe discovery,
   OHLCV cache.
2. **Chart page.** openalgo-charts with the headless drawing controller, the
   top-down M / W / D / 1H stack fed from the cache, custom timeframes.
3. **Drawing model.** Agent drawing tools (zones, trend lines, rays,
   horizontal and vertical lines, notes, swing markers), human select, drag,
   accept and reject, and correction events with before and after geometry.
4. **Model access.** Sign in with ChatGPT, its encrypted token record, and the
   model catalog behind a provider interface.
5. **Agents.** Analyst agent that works the chart and draws, and a Research
   agent that answers from OpenAlgo data only, in the structured brief style.
6. **Learning.** Proposals for memories and best practices, each approved by
   the human before it takes effect. No background learning.
7. **Skills.** Reflection on request, a Skill-builder that drafts skills, and
   replay tests that must pass before a skill is approved.
8. **Live data.** Websocket streaming for the open bar.
9. **Hardening and release.** Packaging, documentation and the public
   repository.

## Licence

GNU Affero General Public License v3.0. See `LICENSE`.
