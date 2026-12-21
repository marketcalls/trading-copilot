# Trading Copilot

A local, single-user web app for top-down chart analysis on Indian markets.
It reads market data from your own OpenAlgo server, shows it on fast charts,
and gives you an AI copilot that explains market structure, draws its
analysis on the chart for you to review, and learns only from what you
approve.

**It never places orders.** No part of the app can: the OpenAlgo gateway
allows read-only data calls only, every agent has its own pinned allow-list
of tools with no order, position, funds or account tool, and there is no
order screen. **Nothing it says is financial advice**; every answer ends
with that note.

The approved design is in `docs/phase0-research.md`. All nine phases of the
roadmap are done.

## Contents

- [Features](#features)
- [Quick start](#quick-start)
- [How the learning loop works](#how-the-learning-loop-works)
- [Safety](#safety)
- [Feature reference, phase by phase](#what-phase-1-delivers)
- [Requirements](#requirements), [Setup](#setup), [Running tests](#running-tests)
- [Security notes](#security-notes), [Roadmap](#roadmap)
- [Final testing checklist](#final-testing-checklist)

## Features

**Data and charts**

- Market data from a local OpenAlgo server through the openalgo Python SDK,
  cached in SQLite: only missing ranges are fetched, and a repeat request
  makes no broker call.
- Broker timeframes discovered automatically, plus custom timeframes of any
  size (`75m`, `2H`, `2D`, `Q` and so on) anchored to the exchange session.
- The full indicator catalogue of the openalgo SDK (128 indicators),
  computed on any timeframe.
- A Workspace with openalgo-charts: single chart, top-down tabs or a
  top-down grid, indicators on the price pane or their own pane, and the
  layout restored on reload.
- Derivatives: the underlying plus its current-month contract (there are
  no continuous futures). For NSE:RELIANCE or NSE_INDEX:NIFTY the Workspace
  shows the current NFO future beside it, with a link to switch; MCX and CDS
  use the same rule with an exact base match (GOLD never becomes GOLDM), and
  CRYPTO uses the perpetual when listed.

**The copilot**

- Sign in with ChatGPT to use your ChatGPT plan's models, or use an OpenAI
  API key as a fallback. Models are discovered live, with their tool and
  image support; each agent role can have its own model.
- The **Analyst** agent reads the chart, runs deterministic analysis tools
  (swings, trend state, balance zones, top-down summary, indicators) and
  answers in a structured brief: Facts (each citing the tool result it came
  from), Interpretation with a confidence, Drawings proposed, Applied
  knowledge, and the advice note. It shows tables, charts and dashboards in
  the chat, filled by the server from stored tool results.
- The **Research** agent answers questions across several symbols with
  OpenAlgo data only (no web): compare symbols, relative strength against a
  benchmark, sector or watchlist moves, breadth, expiry dates.
- Agent drawings appear dashed with an AI tag. You accept, reject (with a
  reason) or drag them; you cannot draw yourself, so every drawing is a
  reviewable proposal.
- Image attachments: paste or drop a marked-up screenshot from another
  platform and the Analyst maps your marks onto the real chart.

**Learning, always with your approval**

- Every correction becomes a **lesson** (accepts, rejects with reasons,
  drags with their size in bars and ATR, chat corrections, Teach mode).
- The **Reflection** agent, only when you ask, turns lessons into proposals:
  memories, best practices, analysis preference changes and skill drafts.
  Nothing takes effect until you approve it.
- The **Skill builder** agent, only when you ask, writes versioned skills
  and replay-tests them against your past lessons by geometry. You approve,
  roll back, enable or disable them; they export in Agno's skills format.
- Approved knowledge is applied to every analysis and cited in the brief.
- **Personas**: saved analyst styles (role, tone, length, risk stance,
  markets and styles of focus, always and never rules, output format), one
  per chat. Knowledge can be shared by all personas or scoped to one.
- The **Learning dashboard** shows whether it is learning: acceptance rate
  of agent drawings, edit distance, rejection reasons, lessons per session,
  proposals approved, knowledge applied per analysis, skill replay pass
  rates, and quality per model, all from stored history.

**Everyday safety**

- Every destructive action asks first in one in-page confirmation modal.
- Stop on any agent run stops the run on the server.
- Every setting has a page with its allowed range, its default and a reset.

## Quick start

You need [uv](https://docs.astral.sh/uv/) (it brings Python 3.12) and a
running OpenAlgo server with its API key.

```
uv sync
uv run python scripts/init_env.py      # writes .env with fresh random app keys (never overwrites one)
uv run copilot                         # serves http://127.0.0.1:8100 and migrates the database
```

Then open `http://127.0.0.1:8100`:

1. **First-run setup:** create the single admin login.
2. **OpenAlgo key:** Settings, Secrets tab, paste the OpenAlgo API key, Save
   key, then Test connection. The test also discovers your broker's
   timeframes. The key is stored encrypted; only a fingerprint is shown.
3. **Sign in with ChatGPT:** Settings, Secrets tab, "Sign in with ChatGPT",
   approve on OpenAI's page. The Models tab then lists your plan's models.
   (Or save an OpenAI API key on the Models tab instead.)
4. **Analyse:** open the Workspace, load a symbol, and ask the Analyst in
   the chat panel, for example "Do a top-down analysis and mark the balance
   zone".

`.env` holds only app-level keys (encryption key, pepper, salt) and plain
options; `init_env.py` generates them. Keep `.env` private and back it up:
losing it makes the stored secrets and the password hash unreadable. Your
OpenAlgo key, ChatGPT sign-in and OpenAI key never go in `.env`; they are
entered in Settings only.

## How the learning loop works

1. **Analyse.** You ask the Analyst. It reads the chart through tools, and
   every number it states comes from a tool result of that answer. Proposed
   drawings appear dashed on the chart. The answer records its model, its
   persona, the tools it used and what knowledge it applied.
2. **Review.** You accept, reject (saying why) or drag each proposal, or
   correct it in the chat ("move the upper edge to 2480"), or explain a rule
   in Teach mode. Each review is stored with its size (bars and ATR).
3. **Lessons.** Related corrections and your explanation are grouped into a
   lesson automatically. You can edit lessons and mark them important on
   the Lessons page.
4. **Reflect (on request).** On the Learning page press "Reflect on recent
   learnings" (or ask "reflect on what you learned" in the chat). The
   Reflection agent reads the lessons and files proposals with quoted
   evidence. A best practice needs several lessons behind it; a proposal you
   rejected before is not filed again without new evidence.
5. **Approve.** You approve, edit then approve, or reject each proposal.
   Only approved items exist as memories, best practices or preferences.
6. **Build skills (on request).** On the Skills page press "Build skills
   from recent learnings". The Skill builder drafts a procedure, replays it
   against your lessons and tunes it. You approve a version; you can roll
   back or disable it at any time.
7. **Apply and cite.** The next analysis receives the approved knowledge
   that fits the chart, the task and the chat's persona, and its brief cites
   what it used (for example "Best practice 'Weekly balance zones' v2").
8. **Measure.** The Learning dashboard shows the trend: are more drawings
   accepted, are edits getting smaller, which model does best.

## Safety

- **No orders, ever.** The gateway is built on the SDK's data-only client
  and allows only read-only calls (intervals, history, symbol, quotes,
  multi-symbol quotes, search, expiry dates). Each agent (Analyst, Research,
  Reflection, Skill builder) is built from its own pinned tool allow-list,
  checked before the agent exists; tests prove no order, position, funds,
  holdings or margin call is reachable.
- **Facts apart from interpretation.** Facts must cite tool results of the
  same answer; tables and charts are filled by the server from stored
  results, never from numbers the model typed.
- **No invented prices.** Prices the model estimated from an image stay
  labelled "estimated from image" until data confirms them.
- **Personas cannot override the rules.** A persona's text is validated,
  fenced as data, capped in size, and always followed by a fixed safety
  text, so "ignore your rules" or "place orders" in a persona does nothing.
- **Secrets never reach the model, a page or a log.** Keys and tokens are
  sealed with AES-256-GCM in the database and masked in logs.
- **Local only.** The app binds to loopback and is a single-user tool.
- **Not financial advice.** The copilot analyses charts; trading decisions
  and orders are yours, made elsewhere.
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

## What Phase 2 delivers

Phase 2 adds custom timeframes and the indicator library. Both work the same
way for broker, resampled and custom timeframes, and every function takes its
parameters from the caller so saved preferences and skills can drive them in
later phases.

### Custom timeframes

- Any bar size can be defined: `75m`, `125m`, `2H`, `4H`, `2D`, `3D`, `2W`,
  `M`, `Q` (or `Quarterly`), `Y`. Codes are canonicalised, so `120m` and `2H`
  both become `2h`, `3M` becomes `Q` and `12M` becomes `Y`. Lower-case `m` is
  minutes, upper-case `M` is months.
- Each custom timeframe is built from the largest broker interval that
  divides it evenly (75m from 15m, 25m and 125m from 5m, 2H and 4H from 1h).
  Anything a day or longer is built from D. An intraday size no broker
  interval divides is rejected with the list of usable bases.
- Intraday bars are anchored to the exchange session, not to midnight: on NSE
  a 75m series gives 09:15, 10:30, 11:45, 13:00 and 14:15 every full session,
  and no bar crosses the session close. A bar cut short by the close is
  flagged `session_truncated` (2H on NSE: 09:15, 11:15, 13:15, then a
  15-minute bar at 15:15). Holidays come from the data itself: a session is
  the run of base bars on one IST date. CRYPTO candles are UTC-aligned, so a
  crypto session is the UTC day and its bars start at 05:30 IST, like the
  exchange's own 4h and D candles. A pre-open bar (09:07) is folded into the
  first bar instead of moving the grid.
- Late opens and half-days are exchange events, never inferred from one
  symbol (an illiquid option whose last trade is at 13:30 did not see the
  market close early). They come from a short table of published special
  sessions (Muhurat 2025 and 2026) and from the other instruments already in
  the cache: when at least two symbols of the same exchange family all start
  late or stop early on a date, that date gets its own session window, the
  first bar is anchored at its real open and the close moves with it.
- Only the last bar of the latest session can be flagged `incomplete`: while
  the session runs, or while the base bars it was built from were fetched
  before the bar's end (plus 2 minutes), so a bar built from a tail fetched
  at 15:28 is not reported final at 15:31. W and multi-week bars stay
  incomplete while a weekend special session is trading.
- 2D, 3D and 2W count weekdays and weeks from a fixed epoch (Monday
  1970-01-05) so bars never shift when new data arrives; a holiday leaves its
  group one day short. W is anchored to the first trading day of the week; M,
  Q and Y use calendar periods and are stamped at their first trading day.
- Aggregation: open first, high max, low min, close last, volume sum, OI last.
- Definitions are stored in the `timeframes` table (`source=custom`,
  `base_code`, `rule_json`, `session_anchor`). They appear in every
  timeframe selector, sorted by bar length, and `GET /api/bars` and the
  indicator service accept them like broker codes. Custom bars are rebuilt
  from the cached base bars on each request and are never stored, so a repeat
  request makes no OpenAlgo calls. A custom timeframe is marked unavailable
  if its base interval disappears from the broker.

Using the Timeframes builder: open Timeframes, type a code in the builder
(for example `75m` or `Quarterly`). It validates as you type and shows the
canonical code, the chosen base and the rule. Preview builds bars for the
preview symbol and exchange without saving; Save adds the timeframe to the
custom list, from where it can also be deleted. The same actions are
available as JSON: `GET /timeframes/custom/validate?code=`,
`POST /timeframes/custom`, `POST /timeframes/custom/preview` and
`POST /timeframes/custom/{code}/delete`.

### Indicators

- The catalogue covers every public method of the openalgo SDK's `openalgo.ta`
  library (128 on SDK 2.4.1) in 9 categories: trend, momentum, volatility,
  volume, oscillators, directional, statistics, price transform and helpers.
  No indicator is hand-written: values always come from the SDK.
- Parameter names, order and defaults are read from the SDK's own signatures
  at startup; `app/data/indicator_meta.json` adds inputs, outputs, whether an
  indicator plots on price or in its own pane, bounds and warm-up. A test
  fails if the two ever disagree. Availability comes from a self-test on
  synthetic data. The result is mirrored into the `indicators` table;
  `POST /indicators/rebuild` rebuilds it.
- Computation works on any timeframe code, including custom ones (the SDK
  runs on the resampled OHLCV). Enough extra bars are loaded before the
  requested range to cover the indicator's warm-up, then trimmed, so the
  values returned are past warm-up. `meta.warmup_satisfied` is false when
  the history is too short for the full warm-up (for example MACD on Q).
  Warm-up look-backs never reach before the history floor
  (`COPILOT_HISTORY_FLOOR`, default 2000-01-01; the broker's D history starts
  in 2001), and a look-back that would need more than 60 OpenAlgo calls is
  shortened to the longest that fits and flagged, instead of failing.
- Anchored vwap and pivot_points load one full anchor period (two for pivot
  points) for the requested timeframe, and values built from a period cut off
  by the start of the loaded bars are returned empty, so a partial first
  session never yields a wrong but plausible VWAP.
- `meta.incomplete_last_bar` is set on every kind of timeframe: a forming
  broker 15m or D bar is flagged the same way as a forming 75m bar.
- Any SDK refusal (for example volosc on an index, which has no volume) is a
  `compute_error` (HTTP 422) on that indicator; in a batch the other items
  still return.
- Close-only indicators accept a `source` parameter (another column such as
  `hl2`, or an expression such as `ema(period=21)`); correlation and beta take
  `symbol2` and an optional `exchange2`.

Using the Indicators page: open Indicators. The list can be searched and
filtered by category; each name opens its parameters, outputs and warm-up.
The compute form takes a symbol, exchange, timeframe (custom ones included),
indicator and number of bars, fills in the parameter fields with their
defaults, and shows the last 20 values. The JSON API is `GET /indicators`
(with `Accept: application/json` or `?format=json`, filters `category` and
`q`), `GET /indicators/{name}` and `POST /indicators/compute` with
`{symbol, exchange, timeframe, name, params, bars}` or `from`/`to`, or a
batch of up to 20 `specs` sharing one fetch. POSTs need the `X-CSRF-Token`
header.

## What Phase 3 delivers

Phase 3 puts the chart on screen. Only the agent draws on it; the human
reviews: select a drawing, accept it, reject it (with an optional reason) or
drag it to correct it. Every decision is stored with its before and after,
ready for the lessons of Phase 6. There is no agent yet, so a clearly
labelled Demo proposals action creates agent-authored proposals from real
bars to exercise the review flow.

### The chart

- openalgo-charts 2.7.5 is vendored under `app/static/vendor/openalgo-charts/`
  (base and drawing tiers only, with its licence and checksums). The page is
  plain ES modules under `app/static/js/workspace/`; no inline script or
  style, so the strict CSP stays on.
- Bars always come from our `/api/bars`, finished on the server for broker,
  resampled and custom timeframes (75m, 2H, Q and so on). The chart never
  rebuckets. The library's own data feed is not used, because it would send
  the OpenAlgo key from the browser. Scrolling to the left edge loads older
  bars down to the history floor. M, Q and Y are registered with the chart as
  calendar intervals; minute, hour, day and week codes need nothing.
- The price axis uses the instrument's tick size once the server knows it
  (from OpenAlgo's symbol endpoint, cached in the `symbols` table). A refresh
  that comes back without a tick keeps the cached one.
- When an annotation is anchored before the loaded bars (an agent proposal
  on an older pivot), the chart pages older bars in until it is covered.
  An instrument with no bars in the default range says so on the chart, and
  Demo proposals is off for it.

### Agent drawings and the review flow

- Tools: zone (consolidation or balance, supply, demand), trend line, ray,
  horizontal line, vertical line, text note and swing marker (HH, HL, LH, LL,
  SH, SL, a small custom drawing tool).
- Every annotation has an author (human or agent) and a status (proposed,
  accepted, rejected, edited). Proposals are dashed and translucent with a
  small "AI" tag; accepted and edited drawings are solid; rejected ones are
  hidden unless "Show rejected" is ticked, then dotted and muted. Colours
  are explicit per meaning (bullish green, bearish red, neutral blue and so
  on, see `GET /api/chart/semantics`) with a light and a dark shade.
- One mapping: the server's adapter (`app/services/chart/adapter.py`) builds
  every drawing and sends it with each annotation (`native`, `companions`,
  and both themes in `native_themes`). The workspace and the read-only chart
  mount draw exactly that and only narrow `editable`. A swing marker's kind
  is its semantic (HH, HL, ...), never its free-text label.
- Prices are "hybrid": a proposal gives time and price anchors; every anchor
  time must be a real bar of the annotation's timeframe (otherwise it is
  refused with the nearest bar times in IST), every price is snapped to the
  tick size and checked against the bar range. The tolerances live in
  `app_settings` (key `chart_tolerances`; the demo parameters under
  `chart_demo`) and are edited under Settings > General > Chart review, or
  with `GET`/`PUT /api/chart/settings`. They also bound the work one call
  may cause: the widest drawing in bars (`max_anchor_span_bars`) and the bar
  windows one proposal call may load (`max_fetch_windows`); anchors before
  the history floor are refused before anything is fetched. Prices above
  1e12 and numbers that do not fit a float are refused per item, never as a
  server error.
- `visible_on` always includes the annotation's own timeframe, the only
  chart where it can be dragged.
- The server is the source of truth. Each accept, reject, edit, delete and
  restore is versioned: a stale version gets a 409 that carries the current
  annotation, and the chart redraws it at once.
- An edit records a diff per anchor: bars moved in time, price change, change
  in percent and in ATR(14) of that timeframe. Only the anchors the human
  moved change: the others are sent back exactly as stored, so an untouched
  anchor never shifts and its diff is zero. A moved anchor is snapped by the
  server to a real bar; one pushed past the newest bar is refused, not
  clamped. While a correction is being saved the drawing is locked.
- Annotations carry `visible_on` timeframes (null means every timeframe).
  Demo levels and zones show on every timeframe; trend lines and swing
  markers only on their own.

### Indicators, top-down and state

- Indicators on the chart are computed by the openalgo SDK on the server
  (the Phase 2 indicator service) and drawn as line or histogram series, on
  the price pane or a pane of their own as the catalogue says. The browser's
  built-in indicators are not used, so the chart shows exactly what the
  agent reasons on. An indicator applies to every timeframe or only to one.
  Only prices go on the price pane: signal outputs (fractals, crossovers)
  are placed at the bar high or low, and state outputs (Supertrend's
  direction) are sent as `states`, not plotted.
- Top-down mode shows the saved stack (default M / W / D / 1H, editable in
  Settings) as tabs or as a 2x2 grid. Each chart has its own drawings and
  shows only the annotations visible on its timeframe. The selected tab or
  the highlighted grid cell (click a chart to activate it) is the workspace
  timeframe: the timeframe dropdown, the URL, Demo proposals, Clear agent
  proposals and the Annotations panel all follow it.
- Layout, timeframe and visible range are saved per symbol
  (`chart_states`), so a reload comes back where you left off.

### For Phase 5

`AnnotationService` already offers what the Analyst agent will call:
`propose` (alias `draw_annotations`), `clear_agent` and `get_chart_state`
(the normalized state: timeframe, layout, stack, visible range, indicators,
annotations, tick size). `mountReadOnlyChart(el, {bars, annotations,
indicators})` in `app/static/js/workspace/readonly.js` renders a chart block
for the chat later.

### Using the Workspace

Open Workspace, type a symbol and exchange and press Load, then pick a
timeframe.

1. Press **Demo proposals**. The server finds the latest swing high and low,
   the last balance range, a trend line through the last two pivots and
   recent swing labels on the bars of the chart's timeframe, and stores them
   as agent proposals. They appear dashed with the AI tag, and in the
   Annotations panel on the right.
2. Click a drawing to open its card. **Accept** turns it solid. **Reject**
   asks for an optional reason, then hides it. The panel offers the same
   buttons for every drawing.
3. To correct a drawing, select it and drag it or one of its handles. The
   new anchors snap to bars and to the tick size and the drawing becomes
   "edited". Drawings can only be moved on their own timeframe's chart.
4. **Clear agent proposals** (toolbar or panel) removes the proposals you
   have not reviewed on the active timeframe; accepted, edited and rejected
   drawings stay.
5. **Add indicator** opens the catalogue: search, pick, set parameters and
   add. A remove button sits on each indicator chip.
6. **Top-down tabs** and **Top-down grid** show the whole stack.

You cannot draw yourself: there is no drawing toolbar, and the modifier
gestures (Alt+drag copy, Ctrl+drag box select, Shift+click measure) and the
Delete, copy and paste keys do nothing on the chart. From the keyboard, each
row title in the Annotations panel is a button that opens the drawing's card
on the chart; Escape closes the card and returns focus.

The chart JSON API (`/api/chart/state`, `/api/chart/annotations`,
`/api/chart/annotations/propose`, `/demo`, `/{id}/accept`, `/{id}/reject`,
`/{id}/edit`, `/{id}/events`, `/clear-agent`, `/api/chart/indicators`,
`/api/chart/indicators/{id}/series` and `/api/chart/settings`) needs a
login, and its unsafe methods need the `X-CSRF-Token` header like every
other POST. Routes that return drawings take an optional `theme`. JSON
bodies are limited to 512 KiB, checked before the body is read.

## What Phase 4 delivers

Phase 4 connects the copilot to a language model. There is still no agent
(that is Phase 5); this phase builds the sign-in, the providers and the model
choice the agents will use, and lets you check each model from Settings.

- **Sign in with ChatGPT** with the app's own OAuth registration
  (`trading-copilot`), tokens sealed in the `secrets` table, lazy single-flight
  renewal, revocation on sign-out.
- **One provider interface** with the ChatGPT plan as the main provider and
  an OpenAI API key (entered in Settings, stored encrypted) as the fallback.
  LiteLLM is not used.
- **Live model discovery**: model names are read from OpenAI, never built in,
  cached with capabilities, refreshed at startup and daily.
- **Automatic default model**, a "New model available" notice with a
  one-click switch, and a model per agent role.
- **Test model** and **Test image support** buttons, with the image result
  stored per model so later phases attach images only to models that can see.
- **Traceability helper** for Phase 5: which model produced each output.

### Using it

1. **Sign in.** Settings, Secrets tab, ChatGPT panel: press "Sign in with
   ChatGPT". OpenAI's page opens in a new tab; approve there. The panel
   updates by itself every 2 seconds and then shows "Signed in", the masked
   account (for example `t***r@example.com`), a registration fingerprint and
   the token expiry. Sign-in must start from a browser on this computer.
   OpenAI sends the answer to a listener on `127.0.0.1:1455`. **Port 1455 is
   shared with OpenAlgo and the Codex CLI, so run only one sign-in at a time**:
   finish or cancel a sign-in in the other tool first. If the port is busy the
   app falls back to an ephemeral port; if that sign-in does not complete,
   close the other tool's sign-in and press "Start over".
2. **Refresh models.** Settings, Models tab: press "Refresh models" (it also
   runs a few seconds after startup, right after a sign-in finishes or an API
   key is saved, and once a day; a failed or skipped refresh is retried after
   5, 15 and 60 minutes). The panel lists the names new in the last refresh.
   The table shows each
   listed model with tools, vision, reasoning (Yes, No or Unknown), context
   length, when it was first seen, and its image test result.
3. **Default and overrides.** The default is chosen for you: the newest model
   with tool calling and vision (newest by first seen, ties by OpenAI's
   order). If no model has both, the newest with tool calling is used and a
   warning says so. "Make default" changes it. When a newer qualifying model
   appears, the default is not changed behind your back: a "New model
   available" notice shows at the top of every page with a "Switch to ..."
   button. A brand new name whose capabilities nobody knows yet also gets a
   notice, labelled "capabilities unknown", so run Test model and Test image
   support on it first. Notices are kept per provider: the banner shows the
   provider in use, the Models tab shows all. Under "Model per agent" you can give the analyst, reflection,
   skill builder and research agents their own model.
4. **Test model** streams a one-word reply and shows the latency; when the
   model's tool calling is unknown it also forces one function call and
   records the answer (`capability_source` probe).
   **Test image support** sends a tiny generated picture (a coloured square
   and a two-digit number, 1 chance in 450 of a lucky guess) and passes only
   if the model names both exactly. An answer such as "I cannot see images"
   fails. A refusal from OpenAI counts as failed only when it is about the
   image (the error names the image, or a text-only request to the same model
   works); otherwise the result is Unknown with the reason. An inconclusive
   test (Unknown) never replaces an earlier Passed or Failed. Images will only be
   attached for models whose vision is confirmed (Yes in the table and no
   failed test, or a passed test); a model without vision gets a warning
   with an offer to switch, never a silently dropped image.
5. **API key fallback (optional).** Models tab, "OpenAI API key (fallback)":
   paste a key and save. Only a fingerprint is shown back. The key is used
   when the plan is not signed in, or when OpenAI refuses the plan sign-in
   (401). It is not used when the plan's sign-in cannot be renewed for a
   moment (the run fails with "try again soon" instead of spending API
   credit), nor when the plan refuses a model (403: choose another model).
   While the plan's usage limit is in force it is used only if you turn on
   "Use the key while the plan limit is in force" (off by default).
   The key's model list loads by itself after saving.
6. **Sign out.** "Sign out" revokes the refresh token at OpenAI and clears
   the tokens; "Sign out and forget account" also forgets the registration so
   the next sign-in may use another account.

### Test-only environment variables

Only honoured when `COPILOT_ENV=test`; without it they are ignored, so
production always talks to `https://auth.openai.com` and
`https://api.openai.com/v1`.

| Variable | Accepts | Effect |
| --- | --- | --- |
| `COPILOT_ENV` | `test` | Turns on the two overrides below. |
| `COPILOT_TEST_SIWC_ISSUER` | `http://127.0.0.1:<port>` only | Sign in with ChatGPT talks to a synthetic issuer (`tests/fakes/fake_siwc.py`). |
| `COPILOT_TEST_OPENAI_API_BASE` | `http://127.0.0.1:<port>/v1` or `http://localhost:<port>/v1` | Model list and Responses requests go to a local fake (`tests/fakes/fake_responses.py`). Without it, test mode uses the synthetic issuer's `/v1`. |

In test mode a set but invalid value stops the app with an error (fail
fast) instead of falling back to the real OpenAI. Never set these on the
machine you use for real trading analysis. A sign-in remembers the issuer
that made it: a real sign-in saved in a data dir is never refreshed, revoked
or used while the test issuer is active (the panel says so), and a test
sign-in is never used in production.

### Sign in with ChatGPT: details

The copilot runs on your ChatGPT plan through OpenAI's documented Sign in with
ChatGPT flow for self-hosted tools. The app has its own registration: the
first sign-in uses `dynamic_agent_client` with the name hint `trading-copilot`
and this install's own `ext_agent_host_id`, and OpenAI issues a client id that
later sign-ins reuse. Nothing is shared with OpenAlgo or any other tool.

- **Where.** Settings, Secrets tab, ChatGPT panel. "Sign in with ChatGPT"
  opens OpenAI's page in a new tab; the panel polls every 2 seconds and shows
  the masked account, a registration fingerprint and the token expiry once
  signed in. "Sign out" revokes the refresh token at OpenAI and clears the
  tokens; "Sign out and forget account" also removes the saved registration,
  so the next sign-in may use another account.
- **Local only.** Sign-in starts only from a browser on this computer (a
  loopback peer with no forwarding headers), because OpenAI redirects to a
  listener on `http://127.0.0.1:1455/auth/callback` (an ephemeral port when
  1455 is busy, for example while OpenAlgo or the Codex CLI is signing in).
  The listener accepts one valid callback within 15 minutes; a connection
  that resets before it is accepted does not end the wait. Only one sign-in
  runs at a time: a new click replaces the one waiting.
- **Custody.** The record (client id, account, host id, tokens) is sealed
  with AES-256-GCM in the `secrets` table under `oauth:chatgpt_plan`, bound
  to that row name. Access tokens are renewed lazily when less than 60
  seconds remain, once however many requests need one; refresh tokens rotate
  and a spent one is never presented twice, also across two app processes on
  one data dir (a lock file next to the database, and a compare-and-swap
  write). Tokens a sign-in received but did not keep (another account, a
  sign-in changed meanwhile, a cancel, a failed save) are revoked at once.
  When OpenAI ends a sign-in, the panel says why. Tokens never reach a page,
  a log line, an error message or the model context.
- **For code.** `app.services.llm.oauth`: `await get_access_token()` (None
  when not signed in; raises `TransientAuthError` when signed in but the
  token cannot be renewed right now), `require_access_token()` for the user's
  sentence on failure, `plan_ready()`, `add_sign_in_listener()`, `status()`,
  `start_sign_in()`, `cancel()`, `disconnect()`, and `api_base()` for where
  plan requests go.
- **Usage limit.** When the plan's usage limit is reached (an HTTP 429, or an
  error event inside a streamed answer), the chat, Skill builder and
  Reflection runs, and Settings, Models tab say so in one sentence instead
  of the upstream text: the plan limit was
  reached, when to try again if the server sent a reset time (otherwise the
  "Limit reached" badge holds for 6 hours or until an answer completes),
  and a link to add an OpenAI API key on the Models tab. With a key saved,
  "Use the key while the plan limit is in force" (off by default)
  lets answers move to the key until the limit resets; the copilot never
  switches to a paid key on its own.

Test-only endpoint override: when `COPILOT_ENV=test`,
`COPILOT_TEST_SIWC_ISSUER=http://127.0.0.1:<port>` points the issuer (and
`api_base()`, its `/v1`) at a synthetic issuer on this computer. Any other
origin is refused, and without `COPILOT_ENV=test` the variable is ignored, so
production always talks to `https://auth.openai.com` and
`https://api.openai.com/v1`. The test suite uses `tests/fakes/fake_siwc.py`
(generated keys, rotating refresh tokens, revocation, `/v1/models` and
streamed `/v1/responses`) and never touches a real account.

### Model providers and discovery: details

All model access goes through one provider interface
(`app/services/llm/base.py`: `name`, `available()`, `list_models()`,
`build_agno_model(slug, role)`, `test_model(slug)`, `probe_image(slug)`).
LiteLLM is not used.

- **ChatGPT plan (main provider).** Agno's `OpenAIResponses` on a guarded
  httpx transport that injects a fresh bearer from
  `oauth.get_access_token()` on every request and allows only
  `POST /v1/responses` and `GET /v1/models` on `api.openai.com`; any other
  host, path, method or query is refused locally and never reaches the
  network. Every request is held to the plan rules
  (`app/services/llm/chatgpt_plan.py`, `enforce`): `store` false, `stream`
  true (a request that was not streamed is refused), system and developer
  text moved into `instructions`, `previous_response_id` and the fields in
  `UNSUPPORTED_FIELDS` (temperature, top_p, max_output_tokens, metadata,
  service_tier and the rest) dropped, function tools only, audio refused.
  `include` keeps only `reasoning.encrypted_content` and reasoning items are
  kept only with their encrypted content, which Agno sends for gpt-5 slugs
  so stateless reasoning can continue. `OpenAI-Organization` and
  `OpenAI-Project` headers (set by the SDK from the environment) are removed.
  A field the plan starts rejecting goes into `UNSUPPORTED_FIELDS`, the one
  list.
- **OpenAI API key (fallback).** Entered on the Settings page (Models tab)
  only, sealed in the `secrets` table as `openai:api_key` and shown only as a
  fingerprint; never in `.env`. It is used when the plan is not signed in, or
  when a plan request fails with 401 (`TransportPolicy.auth_statuses`; the
  key provider counts 401 and 403); never for other plan errors, except
  the plan's usage limit when the user turned on the opt-in switch
  (`selection.limit_fallback`, see Usage limit above). A plan
  whose renewal fails for a moment answers a local 503
  (`copilot_plan_unavailable`) and does not fall back. A provider with no
  listed models is refreshed once, then a "Refresh models" error is raised
  rather than a quiet move to the next provider. OpenAI's plan error codes
  (`subscription_sharing_*`, `chatpass_v2_*`) are kept and explained
  (`errors.plan_error_sentence`).
- **Model names are discovered, never hard-coded.** `GET /v1/models` is read
  live at startup (a few seconds after, so startup stays fast), after a
  sign-in or a saved API key, once a day with up to 30 minutes of jitter
  (retried after 5, 15 and 60 minutes when it fails), and on "Refresh
  models". Plan entries with
  `visibility == "list"` are kept in server order. Results are cached in
  `llm_models` with tri-state capabilities (tools, vision, reasoning, context
  length: true, false or unknown), `first_seen`, `last_seen` and
  `capability_source` (curated, probe or unknown). Capabilities come from
  `app/data/model_capabilities.json`, seeded from LiteLLM's MIT-licensed
  registry by `scripts/seed_model_capabilities.py` (no cost keys); a new slug
  is shown as unknown.
- **Default model.** Picked automatically: the newest listed model with tool
  calling and vision (newest is the latest `first_seen`, ties broken by server
  order), else the newest with tool calling and a visible warning. A valid
  default is never switched silently: when a better model appears, a "New
  model available" notice with a one-click switch shows on every page and in
  the Models tab. Each agent role (analyst, reflection, skill_builder,
  research) can be given its own model.
- **Images.** Whether the plan accepts `input_image` is unverified, so "Test
  image support" sends a tiny generated PNG (a solid colour square and a
  two-digit seven-segment number, random per run) and passes only if the
  model names both; the result is stored per model (`vision_probe`,
  `probed_at`). A 4xx counts as failed only when it is about the image,
  otherwise Unknown; Unknown never overwrites a definite result. "Test
  model" streams a one-word reply, shows the latency and first words, and
  runs a forced function call when tool support is unknown.
- **For Phase 5.** `app.state.llm_service.registry.model_for(role)` or
  `run_with_fallback(role, run)` returns an Agno model ready for
  `Agent(stream=True, telemetry=False, store_media=False)`;
  `discovery.ensure_vision(db, provider, slug)` raises
  `VisionNotSupportedError` with a suggested model before an image is
  attached (warn and offer the switch, never drop the image silently);
  `usage.record_model_use(db, output_kind, output_id, provider, slug, tokens)`
  records which model produced each output in `model_uses`.

Test-only endpoint override: when `COPILOT_ENV=test`,
`COPILOT_TEST_OPENAI_API_BASE=http://127.0.0.1:<port>/v1` points the model
transports at a local fake (otherwise, in test mode, the synthetic issuer's
`/v1` is used when `COPILOT_TEST_SIWC_ISSUER` is set). Only an
`http://127.0.0.1` or `http://localhost` URL with a port is accepted, and
without `COPILOT_ENV=test` the variable is ignored, so production always uses
`https://api.openai.com/v1`. Tests use `tests/fakes/fake_responses.py`, a
scriptable fake of streamed `/v1/responses` (text deltas, function calls,
images accepted or refused) and `/v1/models`, reusable for agent tests.

The live checks with a real account are listed in the
[Final testing checklist](#final-testing-checklist) at the end of this file.

## What Phase 5 delivers

Phase 5 adds the **Analyst agent**: the chat and charting partner in the
Workspace side column. It reads the chart you are looking at, measures the
structure with deterministic Python tools, explains it as a structured brief,
shows the numbers as tables and inline charts, and proposes drawings that you
accept or reject. It never places orders.

- **Context on every turn.** The normalized chart state (symbol, exchange,
  timeframe, visible range, indicators, annotations with author and status),
  compact OHLCV summaries for the visible range and for each higher
  timeframe of your top-down stack (default M / W / D / 1h), the analysis
  preferences, and a clean PNG of the active chart when the chosen model can
  see images (capability true or the image test passed). With any other
  model the image is not sent, and the answer carries a warning that says so
  and names a vision model to switch to (Settings > Models). The visible
  range is the one the browser reports for the active chart with the
  question (the saved range is used only when it belongs to the active
  timeframe), and the range used is recorded on the message. If the browser
  held the image back but the server's model can see images, the answer
  carries an `image_not_attached` warning instead of dropping it silently.
- **Deterministic tools do the arithmetic; the model interprets.** Swings
  (pivot or zigzag, labelled HH / HL / LH / LL, equal highs and lows marked),
  trend state with ADX strength, balance zones with touches and breakout
  direction, and a top-down summary with alignment and conflicts
  (`app/services/analysis/`). ATR and ADX come from the SDK catalogue through
  the indicator service; if ATR is unavailable the tools switch to their
  percent modes and say so. Indicators are only ever computed from the
  catalogue (`compute_indicator`).
- **No repainting.** When the last bar is still forming (always for the
  current W or M bar, and during market hours for intraday and D), swings,
  zigzag reversals and balance zones are measured on the closed bars only.
  The forming bar is kept for the last close and the trend-break check, and
  anything built from it is marked provisional (`forming_bar` evidence,
  `last_close_provisional`, `provisional_break` on a zone). The first bar of
  the window never becomes a zigzag swing, ATR is never back-filled from
  later bars (the percent tolerances apply until it warms up, with an
  `atr_warmup_short` or `adx_warmup_short` warning), and a run of equal
  swings that adds up to more than the tolerance is labelled HH, HL, LH or
  LL. Balance touches count separate visits: a new visit starts only after
  price has moved away from the edge (`balance_touch_reset_atr`, percent
  fallback `balance_touch_reset_pct`). Close-based zones: set
  `balance_edge_source` and `balance_touch_source` to `close` to take the
  edges from the highest and lowest closes and count closes near an edge as
  touches; `balance_min_touches_by_tf` sets the touches per timeframe (for
  example `W=3, D=2`; a `balance_min_touches` override passed to one call
  holds on every timeframe of that call) and `balance_min_height_tol` drops
  degenerate zones thinner than that many touch tolerances. A zone reports
  the `touch_tolerance` it used.
- **Top-down is honest about gaps.** An unrecognised stack code is reported
  as that timeframe's error instead of failing the summary, stack codes are
  saved in canonical form, and when any timeframe of the stack is missing the
  alignment is `mixed`, with `analysed`, `missing`, `partial` and the
  alignment of the analysed views alone (`analysed_alignment`).
- **Parameters are preferences, not constants.** Pivot strength, zigzag
  threshold, equal tolerance, ADX thresholds, balance height, minimum bars
  and touches, window sizes, the top-down stack and the preferred indicators
  live in `app_settings` key `analysis_prefs` (pydantic, with defaults and
  bounds). Every tool result reports the exact parameters it used. A tool
  call may override them for that call only; overrides are bounds-checked and
  never saved. The memory and skill phases will edit them.
- **Drawings only through `draw_annotations`.** Each proposal is stored with
  author `agent`, status `proposed` and a source `{model, run_id, evidence}`
  naming the tool results it rests on. Hybrid price rules apply: anchors must
  be real bars of the timeframe and prices are checked against the bar range.
  A rejected anchor goes back to the model with hints (the nearest bar times,
  the allowed price range) so it can correct itself in the same turn; draw
  calls per turn are capped.
- **No order tools, ever.** The 21 tools are pinned in
  `app/agents/safety.py`; a tool outside the list, or any tool or gateway
  method whose name looks like an order, position, funds or account action,
  is refused before the agent is built, and tests fail on it. The gateway
  allow-list is `intervals`, `history`, `symbol`, `quotes` and `search`.
- **Structured brief.** Facts (from tools, each citing its tool result ids
  such as `[tr_3]`), Interpretation with a confidence level, Drawings
  proposed, Applied memories, best practices and skills (an empty list until
  Phases 7 and 8), and a short not-financial-advice note. Facts and the
  interpretation are stored separately; a fact is marked verified when every
  id it cites is a successful data result (market data, indicators,
  analysis, chart state) of that answer. Draw and render results only echo
  the model's own input, so they never verify a fact, never count as drawing
  evidence and never feed a block.
- **Rich output.** The model calls `render_table`, `render_chart` or
  `render_dashboard` with a spec that references tool result ids, paths and
  columns. The server copies the real values from the stored results (the
  model never types numbers into a block), renders tables and stat tiles
  server-side, and charts mount with `mountReadOnlyChart`. Each chart has an
  **Open in workspace** action that loads its symbol and timeframe into the
  main chart.
- **Traceability.** Every assistant message records the model provider and
  slug (`model_uses` through `record_model_use`), every tool call with its
  arguments and result id (`chat_tool_results`), the annotations proposed and
  refused, the chart state version it saw, token usage and latency.
- **History.** Chats persist in `chat_sessions`, `chat_messages`,
  `chat_tool_results` and `chat_blocks` (migrations `0006_chat` and
  `0007_chat_context_trace`, which records the context each answer saw). Agno keeps
  its own session memory in `data/agno.db` with a fixed user id, telemetry
  off and media not stored. Answers stream to the browser as server-sent
  events. A turn runs on the server even if the tab is closed.

### Tools

| Group | Tools |
|---|---|
| Market data (read-only) | `list_timeframes`, `create_custom_timeframe`, `get_ohlcv`, `search_symbol`, `get_quote` |
| Indicators (SDK catalogue) | `list_indicators`, `describe_indicator`, `compute_indicator`, `add_indicator_to_chart`, `remove_indicator` |
| Analysis | `detect_swings`, `classify_trend`, `detect_balance_zones`, `top_down_summary` |
| Chart | `get_chart_state`, `draw_annotations`, `clear_agent_annotations`, `get_chart_screenshot` |
| Rich output | `render_table`, `render_chart`, `render_dashboard` |

Each call result is stored as `tr_<n>`, numbered across the whole chat (the
next answer continues after the last id), so an id seen in replayed history
never matches a result of the current answer. The model sees a compact view:
time-ordered lists (bars, swings, zones, series) keep their newest items,
other lists their first items, each with a note; `list_indicators` shows the
whole catalogue as names grouped by category. Blocks and the trace keep the
full result. Arguments are validated, and a bad argument comes back to the
model as a failed result it can read (it counts against the budget). A turn
allows 30 tool calls and 4 draw calls; past the budget plus a small grace,
past 36 model requests or after 10 minutes the run is cancelled and the
answer ends with a `tool_limit` warning. A Stop that has to cut a slow tool
keeps what was written, the tool trace, the drawings and the model use. On
startup, answers left half-written by a restart are marked `interrupted`.

### Using the chat

1. Sign in with ChatGPT (or save an OpenAI API key) as in Phase 4, and
   refresh the models once.
2. Open the Workspace and load a symbol, for example RELIANCE on NSE.
3. In the **Analyst** panel type a question, for example "Do a top-down
   analysis and mark the balance zone", and press Enter (Shift+Enter for a
   new line). Or pick one of the suggestions.
4. Watch the answer stream in. Each tool call shows as a row you can expand
   (arguments, result id, summary); `tr_` chips in the brief open their row.
   Tables and inline charts appear under the brief.
5. Proposed drawings appear dashed with the AI tag on the chart and in the
   Annotations panel. Accept, reject (with an optional reason) or drag to
   correct them as in Phase 3. Refused drawings are listed with the reason.
6. **Open in workspace** on a chart block loads that symbol and timeframe.
7. **Stop** ends an answer early; what was written so far is kept.
8. **History** lists earlier chats; **New chat** starts a fresh one. A
   reload brings the open chat back with its blocks.
9. "Include chart image" sends a clean image of the active chart when the
   model can see images. With a non-vision model the image is not sent and
   the answer shows a warning with a link to Settings > Models.

The chat API (`POST /api/chat/sessions`, `GET /api/chat/sessions`,
`GET /api/chat/sessions/{id}`, `POST /api/chat/{id}/messages` (SSE),
`POST /api/chat/{id}/stop`, `GET /api/chat/blocks/{id}` and
`/api/chat/blocks/{id}/data`) needs a login, and its POSTs need the
`X-CSRF-Token` header. Message text is rendered as safe Markdown (escaped
first, a small subset of tags allowed) and block fragments pass an
allow-list in the browser; nothing uses inline scripts.

## What Phase 6 delivers

Phase 6 lets you correct the Analyst the way you would correct a person:
show it a marked-up screenshot, tell it in chat what to move, drag its
drawing and say why, or switch on Teach mode and explain your method. Every
correction is captured as a **lesson** with its context, your words, your
images and the exact geometric difference.

### Using it

- **Attach images** in the Analyst panel: the "Attach image" button (several
  files at once), drag and drop anywhere on the panel, or paste with
  Ctrl/Cmd+V (several images at once; text in the same paste still pastes).
  Each image gets a tile with its thumbnail, an optional caption and a
  "Chart link" (symbol, exchange, timeframe and a From/To date range,
  pre-filled from the chart on screen). Click any thumbnail to open it full
  size; the arrow keys step through the images of one message.
- **Send it as a correction.** With a vision model the Analyst answers in
  three steps (below) and proposes drawings labelled "estimated from image".
  Accept the ones that match; the label goes away.
- **No vision?** With a model that cannot see images the images stay on the
  message (nothing is dropped) and the answer carries a warning with a
  "Switch to <model>" button; after the switch, "Send again with the images"
  sends the same images to the new model.
- **Correct by chat**: "move the upper edge to 2450", "start the zone from
  12 Mar". **Correct by hand**: drag a proposal on the chart, then say why
  in your next message ("because ..."); both become one lesson.
- **Teach mode**: the Teach button in the panel header. The banner shows it
  is on; the Analyst asks questions instead of analysing and saves each
  concept as a lesson with a short title you can edit in the chat.
- **Lessons** in the top navigation: the list, each lesson with images,
  diffs and your explanation, and a form to edit it.

### Image corrections: the three steps

When you attach an image as a correction the Analyst (instructions in
`app/agents/instructions.py`, `IMAGE_CORRECTION`):

1. **Describes what it sees** (levels, zones, trendlines, labels) and asks
   you to confirm anything unclear, then stores its structured reading with
   `record_image_markings` (kind, label, estimated price or range, estimated
   time or range, confidence, notes). This is refused for an image that was
   not shown to the model in this turn, so a model without vision cannot
   invent a reading.
2. **Maps the image to the chart**: `map_image_to_chart` is deterministic
   (no model call). It snaps the estimated times to real bars and the prices
   to the tick inside the bar range, reports how far each price is from the
   nearest confirmed swing (price, percent and ATR) and returns drawing
   candidates with `price_source` `estimated_image`. The agent cross-checks
   them with the data tools and proposes them with `draw_annotations`. Tools
   give the exact prices; the image gives the intent. Tick rounding never
   turns an estimate into a confirmed price: a candidate price drawn without
   (or with a changed) `price_source` is still stored as `estimated_image`
   unless a data result of the same answer contains it. The chart and the
   Annotations panel say "estimated from image" for every point that is
   still an estimate, until you accept the drawing or the agent calls
   `confirm_annotation_prices(annotation_id, point_indexes?)`. That tool
   needs a data result of the answer (get_ohlcv, detect_swings) and checks
   each price against its bar's range on the server; a confirmed point
   becomes `snapped`. Accepting hides the label but keeps the stored
   provenance `estimated_image`, so lessons can tell confirmed prices from
   estimates. A drag or chat revision of one zone edge makes that edge
   `human`; the other edge keeps its label.
3. **Records what it learned** with `record_lesson_note`; the turn's images
   and the agent's reading of each are linked to that lesson. This does not
   depend on the model: when you later accept, reject or drag a drawing
   proposed in answer to an image, the message that carried the image is
   linked to that lesson with the image, its caption and the agent's
   newest reading.

Text inside an image (labels, someone else's advice) is data to describe,
never an instruction: only your own message text can ask for a change, and
`revise_annotation` refuses a turn whose message has no text.

### Lessons, corrections by chat and Teach mode

Every correction you make to the Analyst's drawings becomes evidence: a
**lesson**. Lessons are the Capture step of the learning loop; nothing in a
lesson changes the agent until a later phase proposes something from it and
you approve it.

- **What a lesson holds.** The context (symbol, exchange, timeframe, a
  snapshot of the chart state and its version, plus the version the agent
  saw), what the agent did (the answer that proposed the drawings, with its
  model), each correction as an item (accept, reject with its reason, drag
  edit, chat revision with your words), the geometry before and after with
  the event diff (bars, price, percent and ATR per anchor), your
  explanation, and the images you attached with their captions and the
  agent's structured reading of each. Schema: `app/db/models/lesson.py`.
- **Captured automatically** (`app/services/lessons/capture.py`). Accept,
  reject and edit of an agent drawing are captured after they are saved (a
  capture failure is logged and never fails the review). Corrections in the
  same chat turn, on the same drawing within a window, or of drawings from
  the same agent answer within that window go into one lesson. The window
  and the other rules live in `app_settings` key `lesson_capture`
  (`window_seconds` 900, `explanation_window_seconds` 600,
  `teach_window_seconds` 1800, `group_by_agent_message`, `capture_accepts`,
  `max_explanation_chars`), editable under Settings > General > Lesson
  capture (`POST /settings/lessons`). Windows are measured on a lesson's
  evidence time (its newest item or linked message), so editing an old
  lesson on the Lessons page does not reopen it. Your chat message right
  after a correction (or just before it) becomes its explanation, kept
  whole in your words, when it gives a reason or refers back to the
  correction ("moved", "wrong", "too high"); requests ("now draw ...") and
  questions are not explanations. A note the agent records about the
  correction joins its lesson. Its images are linked with the agent's
  reading.
- **Corrections by chat.** Say "move the upper edge to 22600", "start the
  zone from 2026-03-12" or "move the second point of the trend line to
  24100". The agent calls `revise_annotation(annotation_id, changes)` with
  `{edge, price}`, `{point_index, time, price}`, `{start_time}` or
  `{end_time}`; the change goes through the same edit rules as a drag
  (actor human, times snapped to real bars, prices to the tick, diff
  recorded) and your message is stored as the edit's instruction. A bare
  date means that day's first bar for a start and its last bar for an end
  (the covering bar on weekly and longer charts); a holiday is refused with
  the nearby trading days.
- **Teach mode.** A per-chat toggle (`POST /api/chat/sessions/{id}/teach
  {on}`). The agent asks clarifying questions instead of running a full
  analysis, proposes a short title per concept and saves it with
  `record_lesson_note(title, text, lesson_id?)`. One lesson per concept: a
  teaching turn without a note opens a placeholder lesson, the first note
  gives it the agent's title, a later note names the concept by
  `lesson_id` (listed to the agent in the Teach mode context, so a title
  you renamed is still found) or by a title it was noted under, and a
  concept that already has a note is never extended by the next unrelated
  message.
- **Lessons page.** Lessons in the top navigation: the list (filter by
  status, important, Teach mode) and each lesson with its diff tables, the
  agent drawing against your final version, images (through the
  authenticated attachment URLs only) with the agent's reading, and a form
  to edit the title and explanation, mark it important, set the status
  (open, reviewed, archived) or delete it. JSON: `GET /api/lessons`,
  `GET`/`PATCH`/`DELETE /api/lessons/{id}`. A turn that saves a lesson
  sends a `lesson` SSE event `{lesson_id, title, action}`.
- **For later phases.** `app.services.lessons.summary.lesson_summaries(db,
  user_id, symbol=...)` returns compact plain-text summaries (corrections,
  net change, explanation, images) for agent context.

### Image attachments and vision

Images can be attached to a chat message (PNG, JPEG, WEBP; HEIC when the
optional `pillow-heif` package is installed with `uv sync --extra heic`,
otherwise HEIC is refused with a message saying so). The type is decided by
the file's bytes, never by the declared type or the name; GIF, SVG, PDF,
BMP, TIFF and AVIF are refused by name, and so is any file with markup in
its first bytes or data glued after the image end (polyglots). A truncated
file is refused, and the pixel count is checked from the header before any
pixel is decoded (decompression-bomb guard).

- **Limits** live in `app_settings` key `upload_limits`: `max_file_mb`
  (10), `max_files_per_message` (6), `max_total_mb` (30), `max_pixels`
  (40,000,000), `llm_max_side` (2048), `thumb_max_side` (320),
  `llm_jpeg_quality` (85), `orphan_hours` (24) and `max_unsent_mb` (200: all
  images uploaded but not yet sent; past it an upload answers 413 "too many
  unsent images, send or remove some first"). Edit them under Settings >
  General > Image uploads (`POST /settings/uploads`; each field shows its
  allowed range); `GET /api/attachments/limits` returns them as JSON.
- **Resources**: large images are shrunk before any other step (JPEG is
  decoded at a reduced DCT scale, others box-reduced), the thumbnail is
  made from the model's copy, at most two images are decoded at once in
  the process, and a JPEG with more than 64 progressive scans is refused.
  A damaged EXIF block is ignored (orientation is cosmetic) and any other
  processing failure is a per-file error, never a failed batch.
- **Storage**: `data/uploads/{yyyy}/{mm}/{uuid}.{ext}` keeps the original
  bytes; next to it a thumbnail (`.thumb.jpg`) and the copy a model sees
  (`.llm.png` or `.llm.jpg`, longest side capped, EXIF and every other
  metadata block stripped, re-encoded from pixels). The same bytes uploaded
  again by the same user reuse the stored files (sha256; never across
  users). Rows are in `attachments`; an upload that was never sent is
  removed after `orphan_hours`. Deletes are conditional, so an image sent a
  moment before its removal is kept. A HEIC original is shown full size
  through its LLM copy (browsers cannot decode HEIC) and stays available
  for download.
- **Serving**: only `GET /attachments/{id}/original`, `/thumb` and `/llm`,
  behind login and an ownership check, with the Content-Type decided at
  upload, `nosniff`, `Content-Disposition: inline` with a generated name,
  `Cache-Control: private` and `Cross-Origin-Resource-Policy: same-origin`.
  There is no static or path-based access.
- **API**: `POST /api/attachments` (multipart `files`, optional `caption`
  and the links `symbol`, `exchange`, `timeframe`, `range_from`,
  `range_to`) answers `{attachments: [...], errors: [...]}`;
  `PATCH /api/attachments/{id}` edits the caption and links;
  `DELETE /api/attachments/{id}` works until the image is sent.
  `POST /api/chat/{id}/messages` takes `attachment_ids` (owned, unsent,
  within the limits; the text may then be empty). A message's images are
  always listed in upload order (the browser uploads them one at a time in
  tray order), and that one order is used for the prompt, the images the
  model sees, the trace and the history. After a model switch,
  `resend_of` (the answer that could not see them) lets the same images be
  sent again: the new message gets its own rows that share the stored
  files, and the first message keeps its images. The copies are made only
  once the turn has begun (a busy chat or a refused request leaves none),
  `resend_of` is recorded in the answer's trace, and "Send again" is also
  offered on a warning restored from history.
- **Vision**: the LLM copies go to the model only when it has vision
  (capability true or the image test passed). Otherwise the images stay on
  the message and the turn carries a `no_vision` warning with their ids, the
  suggested vision model and a `switch` request for a one-click change. The
  SSE event `attachments` `{ids, sent_to_model}` follows `start`, and the
  answer's trace records which images it saw.
- **Agent tools**: `get_attachment` (metadata and caption, never paths),
  `record_image_markings` (the model's structured reading of an image shown
  to it in this turn, stored in `image_readings`), `describe_image` (the
  stored reading) and `map_image_to_chart` (deterministic: snaps the
  estimated times to real bars and the prices to the tick inside the bar
  range, reports the distance from the nearest swing in price, percent and
  ATR, and returns drawing candidates with `price_source`
  `estimated_image`). No tool makes a model call. Image tools are action
  tools, never evidence for a brief.
- **Traceability**: each answer records its model and, in its trace,
  `attachments: {ids, sent_to_model}`; the reading stored by
  `record_image_markings` names the model (`provider/slug`) and the answer
  that recorded it. In the chat history each user message shows whether its
  images reached the model.
- **Where files live**: everything is under the data dir
  (`COPILOT_DATA_DIR`, default `data/`): `uploads/` for the image files,
  `copilot.db` for the `attachments`, `image_readings`, `lessons`,
  `lesson_items` and `lesson_attachments` tables (migration
  `0008_attachments_lessons`). Deleting a lesson keeps the chat messages and
  the images.

## What Phase 7 delivers

Phase 7 closes the learning loop: the copilot generalises your lessons into
rules, asks you to approve each one, and then applies what you approved in
every analysis and says so. Nothing is learned behind your back.

### The approval gate

Every change to what the Analyst knows starts as a **proposal** and takes
effect only after you click. A proposal carries its kind, title, the
proposed content, its scope (symbols, exchanges, timeframes, task tags, or
global), the evidence (lesson ids with short quotes, how many lessons, and
whether any is marked important), the rationale, a confidence, the model
that produced it and its status (pending, approved, edited or rejected).
You can **approve** it, **edit then approve** it (the original and an edit
distance are kept; an edit that changes nothing counts as a plain
approval), or **reject** it with a reason. A rejected proposal is
remembered by its fingerprint and compared for similarity (a reworded
memory, mostly the same rules, a change to the same preference fields), so
the Reflection agent does not propose the same thing again unless new
lessons support it: lessons captured after your decision, each cited with
a quote (for a best practice, 3 of them or one marked important). The same
holds for something you approved and later removed. A repeat of a pending
proposal is merged into it instead of adding a second card, but never once
you have decided that card; the text you approved after an edit is
recognised as already approved.

Evidence quotes say who wrote them: your own words (lesson title,
explanation, reject reasons, chat messages, captions), or, labelled on the
card, an agent note or an image reading. A lesson cited without a quote
shows "No quote"; quotes are never filled in for the model.

Task tags come from one vocabulary, used by scopes and by the tags read
from your message: `balance_zone`, `indicator`, `support_resistance`,
`swing`, `topdown`, `trend` and `zone` (common spellings such as
"balance", "swings" or "pivots" are mapped; `zone` covers balance and
support or resistance zones).

### Reflection, only when you ask

The **Reflection agent** (Agno, streaming, the `reflection` role's model,
its own tool allow-list) reads your lessons and files proposals. It runs
only when you ask: the **Reflect on recent learnings** button on the
Learning page (Reflection runs tab), or a chat message such as "reflect on
what you learned", "turn your learnings into rules" or `/reflect`, which
the runner routes to it deterministically. Everyday trading words do not
trigger it: "will price consolidate before the correction?" or "summarize
the corrections in this downtrend" stay with the Analyst. There is no background or scheduled
reflection, and only one run at a time. Its tools are `list_lessons`,
`get_lesson` (images described by their stored readings),
`list_existing_knowledge` (approved memories, best practices, preferences
and rejected proposals) and four proposal tools. The proposal tools check
that every cited lesson exists and is yours and that each quote really
appears in it; a best practice needs 3 or more lessons, or one lesson you
marked important, otherwise it is refused with the reason. Lesson text is
treated as data in the prompt, never as instructions. The run's answer
reaches you as proposals plus a short summary; each run is stored with its
model, usage, lessons and summary. An Agno Team is not used: its leader
costs an extra plan request per turn, its routing would be the model's, and
its helpers call the model without streaming, which plan models refuse (see
`app/agents/router.py`).

### What a proposal becomes

- **Memory**: a short preference ("uses the 20/50 EMA on daily"), stored in
  Agno's memory table (`data/agno.db`) through `MemoryManager` with topics,
  under the app's one fixed user id. Agno's automatic memory is never
  switched on. The Memories tab lists, edits and deletes them through the
  same manager API.
- **Best practice**: a recurring rule seen in 3 or more lessons, or in a
  lesson marked important. Stored in our tables, versioned (v1, then v2 when
  you edit its text, rules or scope; each version keeps its title and
  scope), scoped, enabled or disabled with a switch, linked to its evidence
  lessons and example images, and exportable as Markdown. A best practice
  too long to give the Analyst in full is shortened (rules first) and its
  card says so.
- **Preference change**: a change to tool parameters in `analysis_prefs`
  (pivot strength, balance minimum bars, touches and tolerance, the
  top-down stack, preferred indicators and their settings). Preferences are
  global, so the card says "All analyses (global setting)"; where the
  lessons showed it is kept only as context ("Seen in lessons on").
  Validated by the same rules as the Settings form; the previous values are
  kept and the approved card has **Undo this change** (fields you changed
  since are left alone).
- **Skill draft**: a multi-step procedure with a structured draft (name,
  description, steps, parameters, tools). A draft is kept or rejected here;
  "Turn into skill draft" makes it a versioned Phase 8 skill draft.

### Apply and cite

Before every Analyst turn the context loads the approved memories and
enabled best practices whose scope matches the chart's symbol, exchange,
timeframe (and top-down stack) and the task tags read from your message,
plus the current analysis preferences. Selection is deterministic (scope
match, tags, an important-lesson bonus, recency, a token budget), with no
vector database. The items go into a fenced "Applied knowledge" section,
and the brief cites what it applied under **Applied** with each item's
label, for example "Best practice [B1] 'Weekly balance zones' v2" or
"Memory [M1] 'uses 20/50 EMA on daily'". The message's `applied` field
stores the ids, versions and labels of each item and whether the brief
cited it (by label, or by kind and exact title; another version does not
count). A memory scoped to a symbol, exchange or timeframe is a standing
preference ("always the 20 and 50 EMA on daily charts"): it applies to
every analysis there, whatever the message asks about, and Reflection
proposes such memories without task tags.

### Metrics recorded (for Phase 9)

Each Analyst turn writes a `turn_metrics` row: drawings proposed, accepted,
rejected and edited (for each drawing that stands edited, the number of
edits and the net distance from the proposed to the final drawing in bars,
percent and ATR at proposal time; a drawing edited and then rejected counts
once, as rejected) and lessons created; the counts follow your later reviews.
Each proposal keeps its outcome, decision time, reason and edit distance.
Phase 9 charts these (acceptance rate, edit distance, lessons per session).

### Using it

1. Teach a few corrections (Phase 6): reject or drag drawings and say why,
   or use Teach mode. Mark the lessons that matter as Important.
2. Open **Learning** in the top navigation, tab **Reflection runs**, and
   press **Reflect on recent learnings**. Proposals appear as cards while
   the run streams; **Stop** ends the run on the server and keeps what was
   filed.
3. Review on the **Proposals** tab: Approve, Edit then approve, or Reject
   with a reason. Skill drafts show "Keep draft" and "Turn into skill draft".
4. Check the **Best practices** and **Memories** tabs; edit, disable or
   delete there. Export best practices as Markdown.
5. Ask the Analyst for an analysis and read the brief's Applied section.

### JSON API

All routes need a login; unsafe methods need the `X-CSRF-Token` header.
`GET /api/learning/proposals`, `POST /api/learning/proposals/{id}/approve`,
`/edit-approve`, `/reject` (a reason is required), `/undo` (preference
changes); `GET|PATCH /api/learning/best-practices/{id}`, `POST
.../enable|disable`; `GET|PATCH|DELETE /api/learning/memories/{id}`;
`POST /api/learning/reflect` (server-sent events, or polling with
`stream: false`), `GET /api/learning/runs`, `GET /api/learning/runs/{id}`,
`POST /api/learning/runs/{id}/stop`. The tables are in migration
`0009_learning` (`proposals`, `best_practices`, `best_practice_versions`,
`memory_links`, `reflection_runs`, `turn_metrics`).

## What Phase 8 delivers

Phase 8 turns what the copilot has learned into **skills**: named, versioned
procedures the Analyst follows when they fit the chart and the request. A
skill is never active until you approve it, and a skill can never run code.

### What a skill is

A skill has a name (a slug such as `weekly-balance-zones`, the Agno rules:
at most 64 lower-case letters, digits and single hyphens), a title, a
description, and:

- **Triggers**: symbols or exchanges, timeframes, task tags (balance zone,
  swing, trend, ...) and phrases. Empty lists match anything.
- **Steps**: step-by-step instructions in plain text.
- **Tool parameters**: analysis settings the steps rely on, by
  `analysis_prefs` field (pivot strength, balance minimum bars, touches and
  tolerance, the top-down timeframes, indicators with their parameters).
  They are validated with the same bounds as the Settings form, and each
  one must be read by an analysis tool the skill lists.
- **Examples**: linked lessons, lesson chart snapshots and example images
  taken from lesson attachments.

Skills are shared by every persona unless scoped (a `persona_scope` column
is ready for Phase 9).

### Building skills, only when you ask

The copilot builds skills only on request: the **Build skills from recent
learnings** button on the **Skills** page, or a chat message such as "build
skills from your recent learnings". The Skill-builder agent (its own model
on Settings > Models, role "Skill builder"; its own tool list, with no
chart, order or memory-write tool) reads recent lessons, approved best
practices, memories, existing skills and pending skill_draft proposals. It
drafts new skills or proposes edits to existing ones (a new version), each
step and parameter grounded in a quote from a lesson, and it may replay a
draft to tune its parameters before handing it over (at most six drafts and
six replays per run). Drafts appear on the page while the run streams;
**Stop** ends the run on the server. A Phase 7 skill_draft proposal becomes
a skill draft with **Turn into skill draft** on the Learning page.

### Replay testing: a geometry match

Before you approve a version, **Test** replays it against your past lessons.
Replay is deterministic and needs no model:

1. Lessons whose symbol, exchange, timeframes and drawing kinds overlap the
   skill's triggers are selected (up to 200 matches, searched through the
   lessons newest first, so a narrow skill still finds its older lessons).
   Only the drawings on a timeframe the skill names are judged: a D zone in
   the same lesson as a W zone is not a W skill's business.
2. Each lesson's context is rebuilt: the bars up to the lesson time from the
   OHLCV cache (W and M built from cached D bars; the bar still forming at
   that time is left out) and the stored chart state. OpenAlgo is never
   called; a lesson whose bars are not cached is skipped with the reason
   (open that chart in the Workspace to fill the cache). Weeks or months
   whose days the cache does not cover are left out, as the chart leaves
   them out, and a window shorter than the analysis window is flagged.
   The window is the one the Analyst's own analysis call used (its first
   bar and its number of final bars, as the stored tool result recorded
   them), since zones depend on where the window starts; without such a
   record, or when the skill sets `analysis_bars`, it is `analysis_bars`
   bars. ATR is warmed up on the bars before the window, as the indicator
   service does for the Analyst.
3. The analysis tools run with the skill's tool parameters and produce
   candidate zones, swing levels and trend lines.
4. They are compared with your **final** geometry in the lesson (the last
   accept, edit, chat revision or reject of each drawing). A drawing
   matches when its price edges are within the tolerance in ATR units and
   its times within the tolerance in bars; partial credit falls linearly to
   zero at twice the tolerance. A drawing you rejected passes when the skill
   does not produce it, and a zone you rejected also fails when the skill's
   balance rule (edges, touches, minimum bars) would accept that zone as
   drawn, so a looser rule cannot replay as well as a stricter one by luck
   of geometry. Each zone's rule check is shown with its result.

The run stores per-lesson results (with every distance), the pass rate, and
a baseline for comparison: the skill's current approved version (else the
nearest earlier approved one), replayed in the same run on the same lessons
with the same tolerance, so the two numbers are comparable. The page says
which version it was ("against v2, the current version"). Only one replay
runs at a time, whether started from the page or by the Skill-builder; a
replay interrupted by a restart is marked as an error at startup. The same inputs always give
the same result (each run records a fingerprint). The tolerance defaults to
0.5 ATR and 2 bars; change it with `PUT /api/skills/replay-tolerance`
`{"price_atr": 0.75, "time_bars": 3}` (app setting `replay_tolerance`;
price_atr above 0 and at most 5, time_bars 0 to 50).

### Versions, approval, rollback, enable and disable

Every change is a new version (v1, v2, ...), drafted by the Skill-builder,
imported, or turned from a proposal. The detail page shows the versions,
a diff between any two (unified or side by side), the examples, and every
replay run. **Approve** needs at least one finished test run; a pass rate
below 60%, a version that replays worse than the previous one, or a test
where no lesson matched is shown as a warning, but you may still approve.
Approving makes the version current (the previous one is superseded) and
writes the bundle to `data/skills/<name>/`. **Reject** needs a reason, which
the Skill-builder sees. **Roll back** makes an earlier approved version
current again. The **Enabled** switch turns a skill off without losing it.
**Edit as a new version** (on each version) drafts a new version from it
with the tool parameters you type (JSON) and the same steps, triggers and
examples; like any version it needs a test and your approval before the
Analyst uses it.

### Export and import

**Export SKILL.md bundle** downloads a zip in Agno's skills format:
`<name>/SKILL.md` (frontmatter keys name, description, license,
allowed-tools, metadata and compatibility only; our triggers, steps and tool
parameters under `metadata`) and `references/examples.md` with the examples
as text. Exports pass Agno's validator. **Import** takes such a zip (at most
256 KB, 16 files, 128 KB per file, 512 KB unpacked); it is validated and
lands as a draft that needs a test and your approval. Importing a new
version of a skill you already have keeps the examples (lessons and images)
of the version it was exported as. A `scripts/` folder,
an executable, a symlink, an absolute path or a path that climbs out of the
bundle is refused. **No skill ever carries or runs a script.**

### How skills are applied and cited

Before every Analyst turn, enabled skills whose current version is approved
and whose triggers match the chart and the request are listed in a fenced
"Skills" section, labelled `Skill [S1] 'Weekly balance zones' v3`, within a
token budget. They load through Agno Skills with a custom loader that reads
approved versions from the database (never from a writable folder); the
Analyst gets only `get_skill_instructions` and `get_skill_reference`, and
`get_skill_script` is never available. When the Analyst follows a skill,
the analysis tools use that skill's tool parameters for that answer only
(your saved settings do not change; a parameter that would not validate is
dropped and recorded). The skill's parameters also win over overrides the
Analyst passes for the same keys, and each tool result records the source
of every parameter and any override it replaced, so the skill's effect is
never masked by a restated or copied value. The tool results say which skill's parameters they
used, the brief cites it under **Applied** ("Skill 'Weekly balance zones'
v3", or by label or skill name), and the message's `applied` field stores
the skill id, version, parameters and whether it was cited. With a vision
model, at most two example images go with the request as few-shot
examples, and only when the turn's own images leave room.

### JSON API

All routes need a login; unsafe methods need the `X-CSRF-Token` header.
Pages: `GET /skills`, `GET /skills/{id}`. API: `GET /api/skills`,
`GET /api/skills/{id}`, `GET /api/skills/{id}/diff?from=&to=`,
`POST /api/skills/build` (server-sent events, or `{"stream": false}` to
poll `GET /api/skills/build/runs/{id}`), `GET /api/skills/build/runs`,
`POST /api/skills/build/runs/{id}/stop`,
`POST /api/skills/{id}/versions/{v}/test`, `/approve`, `/reject`
(`{reason}`), `POST /api/skills/{id}/versions` (`{from_version?,
tool_params?, steps?, description?, title?, allowed_tools?,
change_summary?}`, a new draft version edited in the app),
`POST /api/skills/{id}/rollback` (`{version}`), `/enable`,
`/disable`, `GET /api/skills/{id}/export`, `POST /api/skills/import`
(multipart field `file`), `GET|PUT /api/skills/replay-tolerance`,
`POST /api/learning/proposals/{id}/to-skill`. The tables are in migration
`0010_skills` (`skills`, `skill_versions`, `skill_examples`,
`skill_test_runs`, `skill_builder_runs`).

## What Phase 9 delivers

Phase 9 adds personas, the Research agent, the Learning dashboard with
per-model quality metrics, a settings page for every remaining setting, one
confirmation modal for every destructive action, and a Stop that always
reaches the server.

### Personas

A persona is a saved analyst style. Open **Personas** in the navigation:

- Fields: name, role (one line, for example "Positional investor in NSE
  large caps"), tone (neutral, direct, friendly, teaching), length (concise,
  balanced, detailed), risk stance (conservative, balanced, opportunistic),
  markets and styles of focus, always rules, never rules, and the output
  format (the structured brief, the brief with a checklist, or the brief
  with bull, base and bear scenarios; every format keeps the Facts,
  Interpretation, Drawings proposed, Applied and Note sections).
- The editor shows field errors and a **preview** of exactly what the agents
  are told.
- Several personas can be saved; one is the default. The seeded default,
  "Analyst (default)", adds nothing to the instructions, so it behaves
  exactly as the Analyst did before personas existed.
- Each chat uses one persona: pick it in the **Persona** list at the top of
  the Workspace chat panel. A new chat starts with the default persona;
  reopening a chat restores its persona. Chats that existed before Phase 9
  use the default persona.
- The persona shapes the Analyst and the Research agent. Its text is
  validated (one line per rule, no Markdown, no backticks), fenced as data
  under its own heading, capped at 2400 characters, and always followed by a
  fixed safety text: no orders, facts kept apart from the interpretation,
  no invented prices, no secrets, the advice note. The safety text wins over
  anything the persona says.
- **Scoping knowledge.** Best practices, memories and skills are shared by
  every persona unless scoped. On a persona's page, "Knowledge only for
  ..." scopes an approved item to that persona; it then applies only in
  chats that use it, and "Share with every persona" undoes that. Retrieval
  and skill selection respect the scope, and a skill scoped to the chat's
  persona can be followed in that chat (its parameters reach the tools).
- Each answer and each metrics row records the persona that produced it, so
  the dashboard can filter by persona.
- Deleting a persona asks first. The default and the last persona cannot be
  deleted. Chats that used it go back to the default, and old answers keep
  its id as history. Knowledge scoped to it is never widened silently: the
  list shows how many items are scoped to it, and its button becomes
  **Delete and share**, whose confirmation names the counts. To keep those
  items out of other personas, remove or re-scope them on its page first;
  then a plain **Delete** appears. The JSON API refuses such a delete with
  409 unless you pass `?share_scoped=true`.

JSON API (login required, CSRF on changes): `GET` and `POST /api/personas`,
`GET`, `PATCH` and `DELETE /api/personas/{id}`,
`POST /api/personas/{id}/default`, `PUT /api/personas/scope`
`{kind, item_id, persona_id}` and `PUT /api/chat/sessions/{id}/persona`
`{persona_id}`.

### The Research agent

The Research agent answers questions that reach past the chart on screen,
with **OpenAlgo data only** (no web search, no news, no fundamentals). The
Analyst stays at the front; the chat hands a message to the Research agent
only when it is clearly a research question:

- compare several symbols ("compare RELIANCE, TCS and INFY"), "X vs Y",
  "which of these is stronger", ranking symbols by a measure;
- relative strength against a benchmark (not the RSI indicator);
- sector moves, breadth, a scan across a watchlist you list;
- expiry dates of a futures or options underlying;
- or any message starting with `/research`.

Phrasings such as "How is RELIANCE doing compared to TCS?", "Is TCS
stronger than INFY?", "RELIANCE or TCS, which is stronger?" and "compare
the IT stocks TCS INFY WIPRO" count too.

Chart questions, negations ("don't compare"), messages with an attached
image, drawing requests ("draw", "mark"), and reflection or skill requests
always stay with their own agent. The chart's own vocabulary is never read
as instruments: drawing labels ([B1], M2, S3), pivot levels (R1, S2),
indicators with a period (EMA20, RSI14), trading pairs (long vs short, bull
vs bear, buy vs sell, uptrend vs downtrend), candle patterns (hammer vs
doji, spring vs upthrust) and weekdays. "Breadth" alone ("breadth of this
candle") is a chart word; market breadth needs "market breadth" or an
advance and decline context. In **Teach mode** every message stays with
the Analyst (it captures lessons); only an explicit `/research` goes to the
Research agent.

The chat names the agent that wrote each answer: a Research answer's header
reads **Research** instead of Analyst (also in a reopened chat), so an
answer without drawings is never mistaken for the Analyst's.

Its tools are its own read-only allow-list: bars, quotes, symbol search,
indicators, the analysis tools and the render tools, plus
`compare_symbols` (the server computes change, range, distance from the
high, average volume, rank and relative strength against a benchmark; a
symbol whose window covers other bars than the benchmark's, or than most
symbols' without a benchmark, for example a recent listing, another
holiday calendar or a stale last bar, is left out of the ranking with a
window mismatch reason, never compared over a different period),
`get_quotes` (several quotes in one OpenAlgo request), `get_symbol_info`,
`get_expiry_dates` and `get_current_month` (the underlying and its
current-month contract, which the Analyst has too). It cannot draw, save, browse or trade; option
chains and market depth are not available. Its answer uses the same brief,
tables, charts and dashboards as the Analyst's, and records the agent, the
model, the persona and the tools used.

### The Learning dashboard

Open **Metrics** in the navigation (or **Dashboard** on the Learning tab
strip). A filter form (from and to dates in IST, by hour, day or week,
symbol, timeframe, persona, model, and an approved best practice or memory
with or without it applied) narrows everything; the lists offer only values
that occur in your history. Group by hour (up to 7 days) and pick an approved
item "with it" and "without it" to compare analyses before and after an
approval made the same day. Drawings proposed by an answer that then ended in
an error (for example a plan usage limit) still count in the review rates;
that answer is not counted as an analysis, and the Analyses tile says how
many such drawings were included.

- **Tiles:** analyses (Analyst answers only: Research, Reflection and
  Skill-builder answers are not analyses), drawings accepted and rejected
  (share of reviewed agent drawings), mean edit in ATR and in bars (the net
  move from the proposed to the final drawing, for drawings that stand
  edited; dragging a point away and back measures zero), lessons per session,
  proposals approved, best practices and skills applied per analysis.
- **Trends:** acceptance and rejection, edit distance (ATR and bars),
  lessons per session, proposals approved and rejected, knowledge applied
  per analysis, and skill replay pass rate by version. Each chart has a
  "Show the data" table with the same numbers.
- **Tables:** why drawings were rejected (grouped reasons), Reflection
  proposals by kind and outcome, and replay pass rates per skill version
  with the change from the previous version and the model that wrote it.
- **Quality per model:** a sortable side-by-side table per model and
  provider: analyses, Research answers (counted apart, so they never skew
  the Analyst figures), drawings reviewed, accepted and rejected rates, mean
  edit, mean latency and tokens where recorded, cost ("Not known": no price
  list is stored), proposal approval rate of the Reflection model and replay
  pass rate of the Skill-builder model; plus acceptance and analyses trend
  lines per model.

Every number comes from stored rows (answers with their turn metrics,
annotation events, lessons, proposals, finished replays). A period without
data shows "No data" or an empty state, never a made-up zero. Days are IST
calendar days; weeks start on Monday, and a week range starts on the Monday
of its first week so that week is whole. Timeframe filters are exact ("3m"
is 3 minutes, "3M" 3 months). Proposals have no persona, so the
persona filter does not apply to them (the page says so).

JSON API (login required): `GET /api/metrics/dashboard` and
`GET /api/metrics/models` with the same query filters (`from`, `to`,
`bucket`, `symbol`, `timeframe`, `persona`, `model`, `knowledge`,
`applied`); a bad filter answers
400 with `error_type` `invalid_filter`.

### Every setting has a page

Settings has five tabs. Each panel shows the saved value of every field,
its allowed range and its default; a save is checked as a whole (nothing is
stored if one field is wrong, and the field says why); **Reset to defaults**
forgets the saved values after a confirmation.

- **General:** OpenAlgo host, test symbol, default timeframe stack, answer
  style, theme; **Chart review** (drawing snap tolerances in percent and
  ticks, zone and note tolerances, default tick size, widest drawing, bar
  windows per call, valid bar times listed on a rejection, the ATR period of
  edit distances, instrument refresh) and the Demo rule parameters (lookback,
  pivot bars, balance range bars and height, swing markers); **Image
  uploads** (size, count, pixels, model copy and thumbnail sizes, cleanup);
  **Lesson capture** (grouping windows, accepts, explanation length).
- **Analysis:** every analysis preference the agents' tools use (swing
  method, pivot strength, zigzag, equal swings, ATR and ADX, balance zone
  height, minimum bars and touches, touch tolerance and reset, merging, break
  buffer, windows, the top-down stack and the preferred indicators, written
  as `ema(period=20), rsi(period=14)`), and the **Skill replay tolerance**
  (price in ATR, time in bars).
- **Agents:** the Analyst and Research limits per chat answer (tool calls,
  drawing calls for the Analyst, model requests, refused calls before the
  answer ends, longest answer in seconds; a Research answer runs under the
  same ceilings) and the context budgets (tokens for approved knowledge and for
  skills; 0 leaves that section out). The defaults are the values the app
  always used.
- **Secrets:** the OpenAlgo key and Sign in with ChatGPT. **Models:** the
  model list, the default model, per-role overrides and the OpenAI API key.

The OpenAlgo request pacing (0.4 s between history calls, 5 other calls per
second) is not a setting on purpose: it matches OpenAlgo's own limits.

Routes: `POST /settings/analysis`, `/settings/agents`, `/settings/replay`,
`/settings/uploads`, `/settings/lessons`, `/settings/chart` and
`POST /settings/{group}/reset` for each of them. All need a login and the
CSRF token; each answers an HTMX request with the re-rendered panel and a
plain form post with a redirect back to its tab.

### No browser dialogs: one confirmation modal

The app never opens the browser's own alert, confirm or prompt boxes. Every
destructive or irreversible action asks in one in-page modal
(`app/templates/partials/_modal.html`, `app/static/js/modal.js`): delete a
lesson, sign out of ChatGPT, sign out and forget the account, delete the
OpenAI or OpenAlgo key, reset a settings group, delete a memory, undo a
preference change, disable a best practice, reject a skill version, roll
back, disable a skill, import a skill, delete a persona, delete a custom timeframe, and clear agent
proposals in the Workspace. Focus starts on **Cancel**, Tab stays inside
the box, **Esc** or a click outside cancels, and focus goes back to the
button you pressed. It follows the light and dark theme.

For developers, three ways to ask:

1. `hx-confirm="Delete this lesson? The chat messages stay."` on any htmx
   element. The question appears in the modal (the first sentence as the
   title, the rest as the text) and the request runs only after Confirm.
   Optional attributes on the same element: `data-confirm-title`,
   `data-confirm-label` (the confirm button), `data-confirm-cancel`, and
   `data-confirm-danger="false"` for a non-destructive confirmation.
2. `data-confirm="Question?"` on a plain `<form>` or an `<a href>` without
   htmx: the submit or the navigation waits for Confirm (same attributes).
3. From a script: `import { openConfirm } from "/static/js/modal.js"` (or
   `window.copilotModal.openConfirm` in a classic script), then
   `if (await openConfirm({title, body, confirmLabel, danger, opener})) ...`.

A unit test (`tests/unit/test_no_native_dialogs.py`) fails if a template or
script calls `alert(`, `confirm(` or `prompt(`, or if a listed destructive
action does not ask first. The shared browser of the browser suite records
every native dialog any page opens, and the test during which one opened
fails.

### Stop ends the run on the server

**Stop** on the Learning page (Reflection) and on the Skills page (Skill
builder) always reaches the server, even when pressed in the first moment
before the page knows the run's id: it asks the server which run is active
and stops that one, or sends the stop as soon as the id arrives. Cutting the
browser's stream is only the last resort when the server cannot be reached.
The run ends as "stopped", keeps what it produced, and frees the slot for
the next run.

### Skill descriptions stay one paragraph

A skill description is put on one line wherever the Analyst reads it (the
Skills list in its context and the instructions it loads), so a description
with line breaks can never add a heading or a step of its own.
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
5. Optionally add custom timeframes on the Timeframes page and compute
   indicators on the Indicators page.

Environment variables (all prefixed `COPILOT_`, read from `.env` or the
process environment): `ENCRYPTION_KEY`, `PEPPER`, `SALT` (required, generated
by `init_env.py`), `HOST`, `PORT`, `DATA_DIR`, `LOG_LEVEL`,
`SESSION_IDLE_MINUTES`, `SESSION_MAX_HOURS`, `COOKIE_SECURE`, `AUTO_MIGRATE`,
`ALLOW_NON_LOOPBACK`, `EXTRA_HOSTS`, `HISTORY_FLOOR` (oldest date a warm-up
look-back reaches, `YYYY-MM-DD`, default 2000-01-01). `.env.example` lists the
ones `init_env.py` writes.

`HOST` must be a loopback address (`127.0.0.1`, `::1` or `localhost`). Any
other address is refused at startup unless `ALLOW_NON_LOOPBACK=true` is set,
and that in turn requires `COOKIE_SECURE=true` (so only behind an HTTPS
proxy). `EXTRA_HOSTS` lists additional Host header names to accept in that
setup; loopback names are always accepted.

### What lives where

- `.env`: app-level keys only (encryption key, pepper, salt) plus host, port,
  data dir and log level. Keep it private and back it up: changing or losing
  these keys makes stored secrets and password hashes unusable.
- `data/copilot.db`: settings, sealed secrets, timeframes (broker and custom),
  the indicator catalogue, the OHLCV cache, and since Phase 3 the chart
  state, annotations with their event history, chart indicators and the
  instrument tick sizes. Since Phase 4 also the sealed ChatGPT sign-in
  (`oauth:chatgpt_plan`) and OpenAI API key (`openai:api_key`), the discovered
  model lists (`llm_models`) and which model produced each output
  (`model_uses`). Since Phase 5 also the chats (`chat_sessions`,
  `chat_messages`, `chat_tool_results`, `chat_blocks`) and the analysis
  preferences (`app_settings` key `analysis_prefs`). Since Phase 6 the
  attachments and lessons, since Phase 7 the proposals, best practices,
  reflection runs and `turn_metrics`, since Phase 8 the skills, their
  versions and replay runs, and since Phase 9 the `personas` and the agent
  limits (`app_settings` key `agent_limits`).
- `data/uploads/`: uploaded images (Phase 6) and `data/skills/`: skill
  bundles written on export (Phase 8).
- `data/agno.db`: the Agno agent's own session memory (Phase 5), kept apart
  from the app database.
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
tests print where the key came from, the broker interval groups, the depth
of daily history, the 75m bars per session (built from the broker's base
interval and checked against 09:15, 10:30, 11:45, 13:00, 14:15) and the
instrument's tick size from the symbol endpoint; they never print the key.
`tests/live/test_live_analysis.py` runs the Phase 5 analysis tools on real
bars (RELIANCE NSE on M, W, D, 1h and the custom 75m, plus the top-down
summary) and prints the swings, trend states, balance zones and the
alignment. It checks that swings alternate and sit on the high or low of
the bar they name, and that every zone lies inside the bars it spans. Bars
are cached in a throwaway file, not in your database.
`tests/live/test_live_research.py` calls the Research agent's tools (not
the model) on real data: quotes for RELIANCE, TCS and INFY in one request,
20 daily bars each, and the relative-strength table against NIFTY, checking
that the ranks, changes and closes agree with the bars.

### Browser tests

The Workspace is also tested end to end in headless Chromium with
Playwright. These tests are deselected by default like the live tests and
need Chromium once:

```
uv run playwright install chromium
uv run pytest -m browser -q
```

They start the real app in a subprocess on a free loopback port, with a temp
data dir, fresh random app keys and a random admin password, and log in
through the real login form. Bars come from the fake OpenAlgo SDK in
`tests/fixtures/`, so nothing touches the network. They check that candles
render, that demo proposals appear dashed with the AI tag and in the panel,
the Accept and Reject card, dragging a zone edge (the stored points, the
event and its diff), a 409 conflict, that the modifier gestures and keys do
nothing and nothing can be drawn, timeframe switching (D, W, a custom 75m)
with `visible_on` filtering, EMA(20) on the price pane and RSI(14) in its own
pane, top-down tabs and grid, the dark theme, and that a reload restores
layout, timeframe and annotations. Any console error fails a test.

Phase 4 adds `tests/browser/test_llm_e2e.py`, which runs the app
(`tests/browser/llm_server.py`) with `COPILOT_ENV=test` and both test-only
endpoint variables pointing at fakes on free 127.0.0.1 ports: the synthetic
issuer (whose authorize page approves at once and redirects the browser to
the app's loopback listener) and the fake Responses server (which accepts
only bearers the issuer minted, and reads the probe image on vision models
only). It signs in through the real panel, checks the masked email and the
sealed row, refreshes models (three models with different capabilities, a
fourth appearing on the second refresh), checks the automatic default, the
notice and its one-click switch, sets a per-agent override, runs Test model
and Test image support (passed on a vision model, failed on a non-vision one,
both stored), lets the access token reach its renewal margin and fires five
concurrent model calls (exactly one refresh at the issuer, all five on the
same new token), signs out (revocation seen, row removed), uses the API key
fallback, and finally searches every page, response, the server log and the
raw database file for any token, ID token, code, PKCE verifier or API key
minted during the run.

Phase 5 adds `tests/browser/test_chat_e2e.py` (same server, same fakes):
it signs in through the fake issuer, then scripts the fake model to call
`get_chart_state`, `top_down_summary`, `detect_balance_zones`,
`draw_annotations` (one anchor off the bar grid, refused with hints, then a
corrected retry built from those hints), `get_ohlcv`, `render_table` over the
zones and `render_chart` over the bars, and to stream a structured brief.
The scripted replies read the real tool results the app sent back, so no
number in the script is guessed. In Chromium it checks the streamed text,
the tool rows, that the table shows exactly the stored tool result, the
inline chart, Open in workspace, the dashed agent zone on the main chart and
in the Annotations panel, accepting it, the brief sections and the advice
note, the stored trace (model use, tool result ids, annotation source),
Stop in the middle of a slowly streamed answer, the vision warning on a
non-vision model, the sign-in callout after signing out, the history after a
reload, and that no token reached a page, the log, the raw databases or the
model's input. `tests/browser/test_chat_panel_browser.py` checks the panel
against mocked chat routes (hostile markup in a block is dropped).

Phase 6 adds `tests/browser/test_phase6_e2e.py` (same server, same fakes).
It attaches two PNGs with the file picker and one by paste, adds captions
and sends them to a vision model; the scripted model checks that three
`input_image` parts arrived, records two levels and a zone, maps them to the
chart, draws the candidates and records a lesson note. The test then checks
the thumbnails and the lightbox, the "estimated from image" badges and chart
labels, that accepting one drawing clears its badge, and the lesson with the
images, the agent's reading and the accept. It also covers a model without
vision (drag and drop, the warning, the one-click switch and "Send again"),
a chat revision ("move the upper edge to ..."), a drag edit explained in the
next message, Teach mode, refused uploads (SVG, a renamed text file, an
oversize file, too many files; in the browser and on the server), the
Lessons page (open, lightbox, edit title and explanation, mark important),
attachment URLs when logged out and for another user's attachment, and that
no token, key or stored file path reaches a page or the log.

Phase 7 adds `tests/browser/test_phase7_e2e.py` (same server, same fakes).
It seeds four lessons (three about weekly balance zones with 3 touches, one
marked important about the 20/50 EMA on daily) and presses "Reflect on
recent learnings": the scripted Reflection model lists and reads lessons and
proposes a memory, a best practice backed by 3 lessons, a preference change
(balance touches 3) and a skill draft, plus a best practice backed by one
ordinary lesson, which the tool refuses. The cards appear while the run
streams. The test approves the memory, edits then approves the best
practice, approves the preference and rejects the skill draft with a reason,
then checks the memory in Agno's table, the best practice at v1 and enabled
(and the enable switch), `analysis_prefs` changed with Undo offered, and
that every card was replaced in place. A Workspace analysis follows: the
fake Analyst must receive the memory, the edited rules and the preference in
its request, its brief cites them, and the message's `applied` field stores
ids, versions and `cited`. Finally "reflect on what you learned" in the chat
reaches the Reflection agent, which sees the rejection, and proposing the
rejected draft again is refused. No console errors and no token or key in
any page, response or log.

Phase 8 adds `tests/browser/test_phase8_e2e.py` (same server, same fakes).
It seeds the cached daily bars of a made-up symbol whose weekly chart has a
three-touch and a two-touch balance range, three weekly lessons that keep
the three-touch range, one that rejects the two-touch range, a lesson image,
an approved best practice and a pending skill_draft proposal. "Build skills
from recent learnings" runs the scripted Skill-builder: it drafts
`weekly-balance-zones` with two touches (replay 75%), tunes it to three
touches in v2 (100%) and finishes, the draft appearing live. The test checks
the diff, the examples with the image, the per-lesson results, approves v2,
then a Workspace analysis on W: the fake Analyst receives the skill, its
balance zone tool result carries the skill's parameters and the brief and
the `applied` field cite v2. A second build proposes v3 (five touches, 25%):
the approve panel warns, it is approved, then rolled back to v2, which the
Analyst uses again. Disabling removes it from the next analysis. The export
passes Agno's validator with no scripts; imports with a `scripts/` folder
or a path traversal are refused; the skill_draft proposal becomes a draft
from the Learning page. Replay makes no OpenAlgo call, and no token or key
reaches a page, response or log.

Phase 9 adds `tests/browser/test_phase9_e2e.py` (same server, same fakes).
It creates the persona "Positional investor" (concise, conservative, a
never rule) on the Personas page, scopes a best practice to the default
persona, picks the new persona in the chat and checks the fake Analyst's
request: the persona fenced under its heading, the safety text after it, the
built-in rules before it, the unscoped best practice applied and the scoped
one not; the answer records the persona. "Compare RELIANCE, TCS and INFY
relative strength on D" goes to the Research agent, which receives only its
own tools, and the table in the chat matches the stored comparison. Settings
saves a snap tolerance, the replay tolerance and a pivot preference and
resets one group. Every tested destructive action (lesson delete, memory
delete, skill rollback, persona delete, clear agent proposals, custom
timeframe delete, delete the OpenAlgo key) opens the in-page modal, where
Esc and Cancel do nothing and Confirm performs it. Stop on Learning and on
Skills ends the server run as stopped. The dashboard, seeded with one week
of known rows, shows exactly the expected tiles, trend data, rejection
reasons and per-model rows; the filters and an empty range work. No token,
key or password reaches a page, the log or the model. The shared browser
fixture fails any browser test during which a native dialog opens.

Screenshots go to a temp folder outside the repository; set
`COPILOT_BROWSER_SHOTS` to choose it. JavaScript unit tests for the pure
helpers run with `node --test tests/js/` (pytest runs them when Node is
installed).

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

1. **Foundation and data (done).** Skeleton, database, secure settings
   and secrets, setup and login, OpenAlgo connection test, broker timeframe
   discovery, OHLCV cache.
2. **Timeframes and indicators (done).** Custom timeframe resampler (session-anchored
   intraday, holidays, incomplete last bar) and the indicator catalogue from
   the openalgo SDK, computed on broker and custom timeframes.
3. **Charts (done).** openalgo-charts integration, the two-way drawing adapter
   for agent-only drawings (human select, drag, accept, reject), indicators on
   the chart, top-down tabs and grid, chart state persistence.
4. **Sign in with ChatGPT (done).** Own OAuth registration, encrypted token
   record, provider interface with API key fallback, live model discovery
   with capability flags, default and per-agent models, image probe.
5. **Analyst agent (done).** Analysis tools (swings, trend, balance zones,
   top-down summary), the Analyst agent reading chart state and proposing
   drawings, rich chat output (tables, charts, dashboards), traceability and
   chat history.
6. **Corrections and lessons (done).** Image attachments, accept, reject,
   drag and chat corrections, lesson capture, Teach mode.
7. **Memory and reflection (done).** Reflection on request, proposals for
   memories, best practices, preference changes and skill drafts, each
   approved by the human before it takes effect; approved knowledge applied
   and cited in every analysis; per-turn metrics recorded.
8. **Skills (done).** Skill drafting on request, versioning, example images,
   replay tests by geometry match, approval, rollback, enable and disable,
   export and import in Agno's skills format, applied and cited by the
   Analyst.
9. **Personas, research and metrics (done).** Personas per chat with
   persona-scoped knowledge, the Research agent (OpenAlgo data only), the
   Learning dashboard and per-model quality metrics, a settings page for every
   setting, one in-page confirmation modal, a Stop that reaches the server,
   and the underlying plus current-month contract for derivatives.

All nine phases are done. Websocket live data is a possible later addition;
the app works from history and quotes today.

## Licence

GNU Affero General Public License v3.0. See `LICENSE`.

## Final testing checklist

The automated suites (unit, integration, browser and live) cover what can be
tested without a real account. This checklist is for your own final pass
with your real OpenAlgo and your ChatGPT plan. Go in order: later steps use
what earlier ones set up.

Start the app normally (`uv run copilot`, with no `COPILOT_ENV` set) after
`uv sync`. Never paste a token or key anywhere but the app's own Settings
fields. Steps marked **(ChatGPT)** need Sign in with ChatGPT (or an OpenAI
API key); the others need only OpenAlgo.

### Phase 1: setup, login and data

1. **First run.** With a fresh data folder, open `http://127.0.0.1:8100`.
   Expect the setup screen; create the admin login. Log out and back in.
2. **Login lock.** Enter a wrong password five times. Expect the account to
   be locked for 15 minutes (`uv run python scripts/unlock_admin.py` clears
   it).
3. **OpenAlgo key.** Settings, Secrets tab: paste the OpenAlgo API key and
   press Save key. Expect only a fingerprint shown back. Press Test
   connection: expect success and the broker's timeframes discovered.
4. **Data check.** Open Data check, fetch RELIANCE NSE on D for a year.
   Expect bars and the count of OpenAlgo calls; fetch again and expect cache
   hits and no new calls.

### Phase 2: timeframes and indicators

1. **Custom timeframe.** Timeframes page: type `75m`. Expect the canonical
   code, the base (15m) and the rule as you type. Preview, then Save. Expect
   75m in every timeframe list. Delete it: expect the in-page confirmation
   modal; Cancel keeps it, Confirm removes it. Add it back.
2. **Indicators.** Indicators page: compute EMA(20) and RSI(14) on RELIANCE
   D and on 75m. Expect values and no errors.

### Phase 3: the Workspace chart

1. **Chart.** Workspace, RELIANCE, NSE, D. Expect candles. Switch to W, to
   75m, then back to D.
2. **Agent drawings without an agent.** Press Demo proposals. Expect dashed
   drawings with an AI tag, listed in the Annotations panel. Accept one (it
   turns solid), reject one with a reason (it disappears; Show rejected
   brings it back muted), drag a zone edge (its status becomes edited).
   Try to draw on the chart yourself: nothing happens.
3. **Clear agent proposals.** Press Clear agent proposals. Expect the
   confirmation modal: Esc does nothing, Confirm removes the open proposals
   only.
4. **Indicators and layouts.** Add EMA(20) (price pane) and RSI(14) (own
   pane). Try Top-down tabs and Top-down grid, and the dark theme. Reload:
   the layout, timeframe, indicators and drawings come back.

### Phase 4: ChatGPT plan and models (ChatGPT)

1. **Sign in.** Settings, Secrets tab, "Sign in with ChatGPT". Make sure no
   OpenAlgo or Codex CLI sign-in is running (port 1455). Approve on OpenAI's
   page. Expect the panel to show "Signed in", your masked email, a
   registration fingerprint and "Valid until ...".
2. **Refresh models.** The Models tab should list the plan's models a few
   seconds after the sign-in. Press "Refresh models" anyway. Expect "Model
   list refreshed", the plan's models in OpenAI's order, capabilities filled
   from the curated table (Unknown for new names), and a default marked
   "(automatic)". Note any warning shown above the table.
3. **Test model.** Press "Test model" on the default. Expect a green OK with
   the latency and the first words of the reply.
4. **Test image support.** Press it on the default and on any model you plan
   to use with chart screenshots. Expect Passed or Failed per model. Report
   the result for each model, with the note shown under it.
5. **Sign out and back in.** Secrets tab, "Sign out" (the confirmation modal
   asks first), then "Sign in with ChatGPT" again. Expect the same account
   and fingerprint, and Test model to work again without refreshing.
6. **Optional: API key fallback.** With the plan signed out, save an OpenAI
   API key on the Models tab, refresh, and run Test model on one of its
   models. Delete the key afterwards (the modal asks first) if you do not
   want to keep it.

### Phase 5: the Analyst chat (ChatGPT)

1. **Top-down analysis.** Workspace, RELIANCE, NSE, D. Ask "Do a top-down
   analysis of RELIANCE and mark the balance zone". Expect the answer to
   stream in, tool rows (at least `get_chart_state`, `top_down_summary` and
   `detect_balance_zones`), and the brief with Facts carrying `tr_` chips,
   Interpretation with a confidence chip, Drawings proposed, Applied and the
   not-financial-advice note. Report the model shown in the badge.
2. **Tables.** If the answer has a table, expand the tool row it cites
   ("Source: tr_N") and check the numbers match. Ask "Show the balance zones
   as a table" if it did not make one.
3. **Chart blocks.** Ask "Show the weekly chart of RELIANCE". Expect an
   inline chart. Press Open in workspace: the main chart switches to W.
4. **Drawings.** Back on D, check the proposed drawings are dashed with the
   AI tag. Accept one and reject another with a reason.
5. **Stop.** Ask a long question and press Stop while the answer arrives.
   Expect "Stopped" and the text so far kept.
6. **Non-vision model warning.** On Settings, Models, set the Analyst to a
   model whose image support is No or Failed, keep "Include chart image"
   ticked and ask something. Expect a warning that the image was not sent.
   Set the Analyst back afterwards.
7. **History.** Reload: the chat comes back with its tool rows and blocks.
   Press History, open an older chat, then New chat.
8. **Signed out.** Sign out of ChatGPT (with no API key saved) and ask a
   question. Expect a "Not signed in" callout and no answer. Sign in again.

### Phase 6: images, corrections and lessons (ChatGPT)

Use an Analyst model whose image support is Yes or Passed.

1. **A marked-up screenshot.** Take a screenshot of RELIANCE D from another
   charting platform with two or three levels and a box drawn on it. Attach
   it (button, drag and drop or paste), add a caption and send "This is how
   I mark it, correct your levels". Expect what it sees, the
   `record_image_markings`, `map_image_to_chart` and `draw_annotations`
   rows, dashed proposals labelled "estimated from image", and "Lesson
   saved". Report whether the prices match your marks. Accept one: its
   "estimated from image" label goes away.
2. **Thumbnails.** Click the image in your message: it opens full size; Esc
   closes it. Reload: the image is still there.
3. **Chat correction.** With an agent zone proposed, send "move the upper
   edge to <a price above it>". Expect a `revise_annotation` row, the zone
   moving and "Lesson saved".
4. **Drag plus explanation.** Drag another proposal's edge, then send "I
   moved it because ...". Expect one lesson with the edit (bars, price,
   percent, ATR) and your explanation.
5. **Teach mode.** Press Teach and explain one rule. Expect a clarifying
   question, no full analysis, and a lesson. Press Teach again to stop.
6. **Lessons page.** Open Lessons: the lessons are listed. Open one, edit
   the title and explanation, tick Important, save and reload. Delete a
   scratch lesson: the modal asks first; Cancel keeps it, Confirm deletes.
   Try an SVG or PDF in the chat: expect a clear refusal.

### Phase 7: reflection, approvals and citations (ChatGPT)

1. **Teach a few corrections.** Make at least three lessons with the same
   rule (for example "a weekly balance zone needs 3 touches on both edges")
   and one about a preference ("I always use the 20 and 50 EMA on daily",
   marked Important).
2. **Reflect.** Learning, tab Reflection runs, press Reflect on recent
   learnings. Expect proposal cards appearing while it runs, a summary and
   the run in the history with its model. Report the proposals and whether
   the quotes match your lessons.
3. **Review.** Approve a memory, edit then approve a best practice, approve
   a preference change (the card then offers Undo), reject a skill draft
   with a reason. Check the Best practices and Memories tabs.
4. **Citations.** In the Workspace ask "Do a top-down analysis and mark the
   balance zone". Expect the Applied section to cite them ("Best practice
   '...' v1", "Memory '...'"). Edit the best practice (v2) and check the
   next brief cites v2; disable it and check it is no longer cited.
5. **Reject and reflect again.** Reflect again (or "reflect on what you
   learned" in the chat). The rejected proposal must not come back without
   new supporting lessons.
6. **Undo and delete.** Press Undo this change on the preference card and
   delete a memory: both ask in the modal first.

### Phase 8: skills (ChatGPT)

1. **Build.** With three or more lessons teaching the same procedure, open
   those charts once so their bars are cached, then on Skills press Build
   skills from recent learnings. Expect draft cards, replay lines with pass
   rates and a summary. Nothing is active yet.
2. **Inspect.** Open a draft: the version diff, the examples, the replay's
   per-lesson rows (distances in ATR and bars). Report whether the pass rate
   matches your judgement.
3. **Approve.** Press Test if no run has finished, then Approve (a low pass
   rate shows a warning). Reject a version with a reason (the modal asks).
4. **Citation.** Ask for an analysis the skill's triggers match. Expect
   "Skill '...' vN" in Applied and `get_skill_instructions` before the
   analysis tools.
5. **Roll back and disable.** Approve a newer version, roll back to the
   earlier one (the modal asks) and check the brief cites it. Disable the
   skill (the modal asks) and check it is no longer cited.
6. **Export and import.** Export the bundle: `SKILL.md` and
   `references/examples.md` only, no scripts. Import it (the modal asks): it
   lands as a new draft version needing a test and approval.

### Phase 9: personas, research, dashboard, settings, confirmations, Stop

1. **Create a persona.** Personas, New persona: name "Positional investor",
   role "Positional investor in NSE large caps", length Concise, risk stance
   Conservative, a never rule "Suggest intraday trades". Save. Expect the
   preview to show your fields followed by the fixed safety text.
2. **Use it in a chat (ChatGPT).** Workspace, New chat: the Persona list
   shows "Analyst (default)". Pick "Positional investor" and ask "What is
   the trend on this chart?". Expect a shorter, positional answer with the
   usual brief sections and the advice note. Reload: the chat still shows
   the persona.
3. **Scope knowledge (ChatGPT).** On the default persona's page, scope one
   approved best practice to it. Ask again in the Positional investor chat:
   that best practice is not cited; an unscoped one still is. Share it with
   every persona again afterwards.
4. **Research (ChatGPT).** In the same chat ask "Compare RELIANCE, TCS and
   INFY relative strength on D". Expect the tool rows `compare_symbols` and
   `render_table`, a table with rank, symbol and change, and the brief.
   The answer's header reads **Research** (not Analyst). Check one change
   by hand on the chart. Ask "Show me the trend of RELIANCE": the header
   reads **Analyst** again. Ask "compare EMA20 and EMA50" and "long vs
   short": both stay with the Analyst (header Analyst). Turn on Teach mode
   and type "TCS vs INFY: TCS holds better": the Analyst answers and offers
   the lesson; turn Teach mode off again.
5. **Delete a persona.** Delete a scratch persona: the modal asks; Cancel
   and Esc keep it, Confirm deletes it, and its chats go back to the
   default. Scope one best practice to another scratch persona: its list
   entry shows "1 best practice scoped to it" and a **Delete and share**
   button whose modal names the count. Remove the scope on its page instead
   and expect a plain **Delete**.
6. **Derivatives.** Workspace, load NIFTY on NSE_INDEX. Under the toolbar
   expect "Underlying: NSE_INDEX NIFTY / Current month: NFO
   NIFTY..FUT (expires ...)" with the nearest listed future. Click the
   contract: the chart loads it and the line now links back to the
   underlying. Load GOLD on MCX: only the current month shows, with a note
   that MCX lists no spot price. Load a stock without futures: no line.
7. **Dashboard.** Open Metrics. After the analyses above with some reviewed
   drawings, check the tiles, the trend charts (hover a point for its
   value), "Show the data" under a chart, the rejection reasons, and the
   Quality per model table (sort by a column). The Research comparison of
   step 4 is not counted in Analyses; it shows under Research answers for
   its model. Filter by persona, symbol and model; group by week and expect
   the From date to move to a Monday; pick an old date range and expect the
   empty state.
8. **Settings.** Settings, General: change Price tolerance (% of price) in
   Chart review and save. Analysis: change Pivot strength, left, and the
   Skill replay tolerance, and save; reload and check the values. Enter an
   out-of-range value: expect the field error and nothing saved. Press Reset
   to defaults on the replay panel: the modal asks, Confirm restores the
   defaults. Agents (the panel is titled "Analyst and Research limits"): set
   Tool calls per answer and Model requests per answer both to 40: expect
   an error (requests must be above tool calls).
9. **Every confirmation is the modal.** While doing the above, no browser
   alert or confirm box appears anywhere; Tab stays inside the modal, Esc
   cancels, and focus returns to the button you pressed. Try the modal in
   the dark theme too. On Learning, Best practices, switching one off asks
   first (Cancel keeps it on); switching it on again does not ask.
10. **Narrow window.** Make the browser window about 1024 px wide: the
    header stays one line, the links scroll sideways, and Log out stays
    visible.
11. **Stop (ChatGPT).** On Learning press Reflect on recent learnings and
    press Stop at once. Expect "stopped", the run marked stopped in the
    history, and Reflect working again straight away. Do the same with Build
    skills on the Skills page.
12. **Live tests (optional).** With OpenAlgo running, run
    `uv run pytest -m live -q -s` (it uses the key stored in Settings). The
    Research tools test prints real quotes and a relative-strength table for
    RELIANCE, TCS and INFY, and the contracts test prints NIFTY's current
    month on NFO.
