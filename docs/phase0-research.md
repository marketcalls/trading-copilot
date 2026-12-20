# Trading Copilot: research and Phase 1 plan

Date: 2026-12-20. This was a read-only study. No repo was changed, no secrets, `.env`, `*.db` or vault files were read, and no order, position, funds or trade endpoint was called. Where the installed source and the docs disagree, this write-up follows the source and says so.

---

## (a) Understanding of the system

**What it is.** Trading Copilot is a local, single-user web app for top-down chart analysis. An AI agent reads market data from OpenAlgo, explains the structure in a structured brief, and draws its analysis on the chart. The human reviews and corrects what the agent draws. The agent learns only from material the human explicitly approves. The agent never places orders.

**Runtime and boundaries**
- It is a standalone app at `D:\Quantflow 5\Day15\trading-copilot`, served by FastAPI on 127.0.0.1, port 8100.
- Stack: SQLite, server-rendered Jinja pages with HTMX and Tailwind, and openalgo-charts in the browser.
- Agents are built on Agno, pinned to `>=3.0.5,<4`, in a Python 3.12 uv venv.
- It talks to OpenAlgo at `http://127.0.0.1:5000` only through the openalgo Python SDK, using the user's OpenAlgo API key. The OpenAlgo repo is not modified.
- There is one local user. On first run, a setup screen creates the admin login. After that, every page requires a login.

**Secrets**
- User secrets (the OpenAlgo API key, and later the ChatGPT OAuth record) are entered only through the Settings UI. They are stored encrypted in SQLite and are never shown back; the UI shows a fingerprint only.
- App-level keys (encryption key, pepper, salt) live in `.env`.

**Markets**
- Exchanges: NSE and BSE equities, NSE_INDEX and BSE_INDEX, NFO and BFO, MCX, currency (CDS and BCD), and CRYPTO.
- For derivatives the app shows the underlying plus the current-month contract. There are no continuous futures.

**Chart**
- The default top-down stack is M / W / D / 1H, saved as a preference.
- Data comes from REST history first. Websocket live data comes in a later phase.

**Drawing model**
- Only the agent draws. The human has no drawing tools.
- Phase-one agent tools: rectangle zone, trend line or ray, horizontal line, vertical line, text note, and swing markers (HH, HL, LH, LL).
- The human can select a drawing, drag or resize it, accept or reject it, correct it by chat, or correct it by image.
- Every human change is recorded as a correction event with before and after geometry.
- The snapshot-and-mark-up overlay is dropped for now.

**Agents**
- An Analyst agent works the chart and draws.
- A Research agent answers questions using OpenAlgo data only (no web search).
- Reflection runs only when the human asks the agent to build skills from what it has learned. A Skill-builder then drafts skills.
- There is no background learning.

**Learning and approval**
- Every memory, best practice and skill starts as a proposal and needs human approval before it takes effect.
- A skill must pass a replay test before approval: it is run on the bars it was learned from, and its geometry must match the reference drawings within a tolerance.

**Answer style.** The default is a structured brief.

**Model access**
- The model is reached through the user's ChatGPT plan, using the Sign in with ChatGPT approach studied in OpenAlgo's `/agent/config`.
- Trading Copilot runs its own sign-in and keeps its own encrypted token record.

**Safety: no orders.** "The agent never places orders" is enforced in code, not only in prompts:
- Agents only get a read-only data gateway that allow-lists data methods.
- No order UI is mounted.
- The chart page uses the headless drawing controller, not the widget with order rows.

**Delivery**
- This write-up comes first.
- Git and the public GitHub repo `marketcalls/trading-copilot` are created only after you approve it.
- Work then proceeds phase by phase, with a review at the end of each phase.

---

## (b) Findings that affect the design

### b1. openalgo-charts (source v2.7.5)

**Version and build**
- The version is 2.7.5 (`D:\Quantflow 5\Day15\openalgo-charts\src\version.ts:2`). OpenAlgo's frontend pins the same version (`D:\Quantflow 5\Day15\openalgo\frontend\package.json:65`).
- The local repo has no `dist/` folder, so we must vendor a built 2.7.5 dist (from `npm pack` or a build in a temp copy).
- The CDN docs still show 2.6.0 (`D:\Quantflow 5\Day15\openalgo-charts\website\pages\docs\cdn.mdx:25`).

**Loading without a bundler**
- The ESM tier files are `openalgo-charts.mjs` (base), `openalgo-charts.draw.mjs` (DrawingController, registers 90 tools on import) and `openalgo-charts.indicators.mjs` (registers 113 built-ins on import).
- The tiers import the base by relative path, so serving `dist/` as static files works with no import map (`D:\Quantflow 5\Day15\openalgo-charts\rollup.config.js:61-75`; `D:\Quantflow 5\Day15\openalgo-charts\src\draw\index.ts:55`; `D:\Quantflow 5\Day15\openalgo-charts\src\indicators\index.ts:91`).
- Do not mix the `.mjs` and standalone builds (`D:\Quantflow 5\Day15\openalgo-charts\website\pages\docs\cdn.mdx:96-108`).

**Drawing model**
- A drawing is plain JSON: `{id, tool, points:[{time, price}], style, text?, props?, paneIndex, locked?, policy?, visible?, intervals?, zIndex, ...}`.
- `time` is in UTC seconds.
- `props` is a free JSON bag that is persisted verbatim. We will put agent metadata in `props.copilot` (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\types.ts:36-46,211-270,277-305`).
- We supply our own `id` on `add()`, so DB ids and chart ids match.

**Tool ids for the phase-one set**

| Agent tool | Library tool id |
|---|---|
| Zone | `rectangle` (2 points, fill, label via `text`) |
| Trend line | `trend-line` |
| Ray | `ray` (extendRight) |
| Horizontal line | `horizontal-line` (price tag shown) |
| Vertical line | `vertical-line` |
| Note | `text` |

Line tools render no text label, so a line that needs a label gets a separate `text` drawing (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\tools.ts:142-173,193-246,277-291,751-765`; `D:\Quantflow 5\Day15\openalgo-charts\src\draw\annotation-tools.ts:22-28,804-863`; `D:\Quantflow 5\Day15\openalgo-charts\src\draw\tool-paint.ts:201`).

**Styling**
- An unset colour falls back to `theme.lineColor`, so always set explicit colours from our own palette (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\types.ts:90-159`; `D:\Quantflow 5\Day15\openalgo-charts\src\draw\layer.ts:343`).

**CRUD API**
- `add`, `update(id, patch, {force})`, `updateMany`, `remove`, `removeMany`, `clear`, `drawings`, `get`, `select`, `screenPoints(id)`, `toJSON`, `fromJSON`, `untracked(fn)` (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\controller.ts:592-597,751-763,794-873,901-937,947-977,1354-1398,1732-1748`).
- A plain `add()` is recorded as a user undo step. Wrapping agent operations in `untracked()` makes them host acts (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\controller.ts:751-763,818,1354-1356`).

**Agent-only drawing is achievable**
- The human can only create drawings if the host calls `setTool`, and the controller installs no keyboard listener.
- Modifier gestures are on by default: Alt+drag copies, Ctrl+drag box-selects, Shift+click measures (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\controller.ts:273-291`; `D:\Quantflow 5\Day15\openalgo-charts\src\draw\controller-types.ts:188-216`; `D:\Quantflow 5\Day15\openalgo-charts\src\draw\drawing-drag.ts:116-147`).
- Construct the controller with `gestures:{dragCopy:false, boxSelect:false, measure:false}` and `clipboard:null`, and never call `setTool`.
- `locked` or `policy.editable:false` blocks dragging, so agent drawings the human may correct must stay editable (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\types.ts:175-195,235-241`).

**Widget versus headless (CORRECTION applied)**
- The drawing rail belongs to the widget tier.
- With `rail:false`, the floating drawing toolbar is off by default (`D:\Quantflow 5\Day15\openalgo-charts\website\pages\docs\widget.mdx:618,632`).
- Order rows in the context menu appear only when `onOrder` is supplied, but the widget keymap still exists (`D:\Quantflow 5\Day15\openalgo-charts\src\widget\keymap.ts:1-20`).
- Decision: use `createChart` plus a headless `DrawingController`, which has no UI (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\index.ts:20-23`).

**Events for corrections**
- `draw:add`, `draw:update` and `draw:remove` carry `{drawing}`. `drawing:change` carries `{ids, kind}`.
- A drag emits `draw:preview` on every frame and exactly one `draw:update` when released.
- The payload is the live internal object and has no "before" value (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\events.ts:23-59`; `D:\Quantflow 5\Day15\openalgo-charts\src\draw\drawing-drag.ts:170-175,303-318`; `D:\Quantflow 5\Day15\openalgo-charts\src\draw\controller.ts:874-875`).
- So the page keeps a shadow map of `structuredClone` copies and posts `{before, after}` to the server.
- Our own `updateMany` emits `draw:update` synchronously inside the call, so a re-entrancy flag reliably ignores self-made changes (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\controller.ts:808-844`).

**Accept and reject UI**
- The `drawing:select` event combined with `screenPoints(id)` positions an HTML popover.
- `contextmenu` reports `target.kind==='drawing'` (`D:\Quantflow 5\Day15\openalgo-charts\website\pages\docs\events.mdx:104-112,422-436`).

**Viewport-space hazard**
- A patch that carries `space:'viewport'` turns a drawing into screen-anchored points (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\controller.ts:854-873`).
- The server must reject `space` and `viewportPoints` in client corrections, or a correction could save geometry with no prices in it, which would break replay.

**Serialization**
- `toJSON()` returns `{version: 2|3, drawings, groups?}`. `fromJSON` migrates older formats, clears history and emits `draw:restore`.
- `migrateDrawings` and `sanitizeDrawing` validate untrusted JSON (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\types.ts:318-340`; `D:\Quantflow 5\Day15\openalgo-charts\src\draw\migrate.ts:96,167-178`; `D:\Quantflow 5\Day15\openalgo-charts\src\draw\index.ts:158-176`).
- The server is the source of truth.

**Timeframes on the chart**
- `Drawing.intervals {from?, to?}` limits which timeframes show a drawing (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\types.ts:204-209,250`).
- `M` is not a built-in interval. The source returns null for it, while `custom-intervals.mdx:157-162` says a bare M means minutes; the source wins. Register it explicitly with `registerInterval({code:'M', bucketing:{mode:'calendar', unit:'month'}})` (`D:\Quantflow 5\Day15\openalgo-charts\src\feed\intervals.ts:104-128`).
- Fixed intervals align to the Unix epoch and calendar intervals align to local midnight. There is no session anchor, so 1H buckets would start at :30 IST (`D:\Quantflow 5\Day15\openalgo-charts\src\feed\intervals.ts:25-29,48-58,263-281`).
- Decision: the server sends finished bars and the chart never rebuckets them.

**Swing markers**
- Series markers are hit-testable but cannot be dragged and are not part of `toJSON` (`D:\Quantflow 5\Day15\openalgo-charts\src\primitives\markers.ts:27-60,553-575,669-675`).
- Because the human must be able to drag agent drawings, swings should be a small custom drawing tool registered with `registerDrawingTool({id:'copilot-swing', points:1, draw, distance})` (`D:\Quantflow 5\Day15\openalgo-charts\src\draw\types.ts:439-542`; `D:\Quantflow 5\Day15\openalgo-charts\website\pages\docs\drawing-tools.mdx:1033-1067`).
- Register the tool before `fromJSON`, because a drawing with an unknown tool id does not render.

**Indicators**
- The 113 built-ins compute in the browser and may not match `openalgo.ta`.
- Values computed by the SDK are plotted with `chart.addSeries('line', {paneIndex, style})` and `setData([{time, value}])` (`D:\Quantflow 5\Day15\openalgo-charts\src\core\chart-types.ts:404-438`; `D:\Quantflow 5\Day15\openalgo-charts\src\core\chart-series.ts:242-279`).
- The agent reasons only on values computed by the SDK.

**Data feed**
- `Bar = {time (UTC seconds), open, high, low, close, volume?, oi?}` (`D:\Quantflow 5\Day15\openalgo-charts\src\model\bar.ts:11-39`).
- The built-in `OpenAlgoDataFeed` posts the API key from the browser (`D:\Quantflow 5\Day15\openalgo-charts\src\feed\openalgo-rest.ts:18-29,131-175`), so it must not be used. The page fetches our own `/api/bars` instead.

**Screenshots (relevant to correction by image)**
- `chart.takeScreenshot()` includes the crosshair and selection handles.
- `chart.exportSVG({width, height})` gives a clean image at a fixed size (`D:\Quantflow 5\Day15\openalgo-charts\src\core\chart.ts:1645-1667,2405-2413`; `D:\Quantflow 5\Day15\openalgo-charts\src\core\chart-appearance.ts:128-171`).

**Theming**
- `chart.setTheme(darkTheme|lightTheme)` switches theme at runtime (`D:\Quantflow 5\Day15\openalgo-charts\src\core\chart.ts:1844-1859`).
- On a theme change, the agent palette is re-applied inside `untracked`.

**Prior art in OpenAlgo**
- OpenAlgo's agent already has a one-way chart contract (`D:\Quantflow 5\Day15\openalgo\services\agent\chart_contract.py:1-60,105-125,351-388`; `D:\Quantflow 5\Day15\openalgo\frontend\src\lib\trading\chartContract.ts:1-63,242-277`):
  - Ids are namespaced and built on the client.
  - Shapes carry a semantic tone instead of a colour.
  - At most 24 shapes, with at most 4 points each.
  - Unknown ops are ignored.
  - Agent drawings are replaced as whole groups.
- Group replacement would wipe the human's drags. Our contract needs ids that last and operations on one drawing at a time.
- OpenAlgo's chart tools never accept a price from the model. Anchors are computed from candles by `chart_geometry` (`D:\Quantflow 5\Day15\openalgo\services\agent\tools\chart.py:1-30`; `D:\Quantflow 5\Day15\openalgo\services\agent\chart_geometry.py:1-48`). This bears on question 4.

### b2. openalgo Python SDK 2.4.1 and the indicator library

**Client**
- Signature: `openalgo.api(api_key, host='http://127.0.0.1:5000', version='v1', timeout=120.0, ws_port=None, ws_url=None, verbose=False, auto_reconnect=True)`. It uses one pooled `httpx.Client` per instance and supports `close()` and use as a context manager.
- The class also mixes in OrderAPI, GTTAPI, AccountAPI and OptionsAPI (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\openalgo\__init__.py:31-71`; `D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\openalgo\base.py:14-41,113-124`).
- Design consequence: agents never get the raw object. A read-only `DataGateway` holds it privately and exposes only allow-listed data methods.

**Data methods (CORRECTION applied)**
- These are keyword-only and POST JSON with the apikey: `quotes(*, symbol, exchange)`, `multiquotes(*, symbols)`, `depth(*, symbol, exchange)`, `symbol(*, symbol, exchange)`, `search(*, query, exchange=None)`, `history(*, symbol, exchange, interval, start_date, end_date, source='api')`, `expiry(*, symbol, exchange, instrumenttype)`, `syntheticfuture(*, underlying, exchange, expiry_date)` (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\openalgo\data.py:85,108,152,191,214,248,374,564`).
- Exceptions to that pattern:
  - `instruments(self, *, exchange=None)` takes no `**kwargs` and sends a GET with query parameters (`data.py:399`, GET at about 480 and 514).
  - `intervals(self, **kwargs)` has no keyword-only parameters (`data.py:342`).
  - `interval(self)` takes no arguments and just calls `intervals()` (`data.py:364`).
  - `search` sends `exchange` only when it is truthy (`data.py:236-237`).
- Other useful helpers: `holidays(year)` and `timings(date)` (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\openalgo\utilities.py:84-165`).
- `optiongreeks`, `optionsymbol` and `optionchain` live next to the forbidden order methods in `options.py`. Only those three are allow-listed, and only in a later phase.

**Error contract**
- `_make_request` never raises. It returns `{'status':'error','message','error_type'}`, where `error_type` is one of `timeout_error`, `connection_error`, `http_error`, `api_error`, `json_error` or `unknown_error`.
- `history()` can return that dict instead of a DataFrame, with the extra types `no_data` and `processing_error` (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\openalgo\data.py:19-83,286-340`).
- The gateway therefore checks `isinstance(result, pd.DataFrame)` and `status`.

**history() shape (verified live)**
- Returns a DataFrame indexed by `timestamp`, with columns `close, high, low, oi, open, volume`. `oi` is 0 for equities.
- The raw server timestamp is in epoch seconds.
- For D, W and M the index is tz-naive (the UTC value of the epoch). Every other interval is tz-aware Asia/Kolkata (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\openalgo\data.py:306-332`).
- Live results: RELIANCE NSE D returned 280 rows, and 5m returned 75 bars per session from 09:15 to 15:25 IST. 1h bars start at 09:15 IST, so they are session-anchored.
- The gateway converts everything to integer epoch seconds (UTC) and reorders columns to OHLCV plus oi.

**Intervals**
- The server accepts exactly `1s 5s 10s 15s 30s 45s, 1m 2m 3m 5m 10m 15m 20m 30m, 1h 2h 3h 4h, D W M Q Y`, and returns HTTP 400 for anything else.
- Q and Y work only with `source='db'` (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\openalgo\data.py:256-274,350-353`).
- `intervals()` returns `{'status':'success','data':{seconds, minutes, hours, days, weeks, months}}` (`D:\Quantflow 5\Day15\openalgo-docs\api-documentation\v1\data-api\intervals.md:33-71`; the live answer matched).
- The SDK spells hourly as `1h`. The UI shows `1H`.

**W and M on this install (UNVERIFIED as a general broker fact)**
- The live `intervals()` call listed `D`, `1h` and 1m to 30m, with empty weeks and months.
- W and M with `source='api'` returned HTTP 500 "Unsupported timeframe".
- W with `source='db'` returned 404 because there is no Historify data.
- Plan: resample W and M from cached D bars on our server.

**Rate limits (CORRECTION and critic applied)**
- `.sample.env` ships `API_RATE_LIMIT="100 per second"` (`D:\Quantflow 5\Day15\openalgo\.sample.env:207`). The docs figure of 50 per second is stale (`D:\Quantflow 5\Day15\openalgo-docs\api-documentation\v1\rate-limiting.md:46-48`).
- When the variable is unset, the code falls back to 10 per second for history, quotes, search, symbol, expiry, intervals, depth, multiquotes and instruments (`D:\Quantflow 5\Day15\openalgo\restx_api\history.py:13`, same line in the sibling files, `instruments.py:26`). HTTP 429 is returned when a limit is exceeded.
- More important: OpenAlgo throttles broker history calls process-wide to about 3 per second (`_MIN_HISTORY_INTERVAL = 0.35`). The REST route shares that gate with OpenAlgo's own UI and can answer "busy" (`D:\Quantflow 5\Day15\openalgo\services\history_service.py:25-54,302-310`; `D:\Quantflow 5\Day15\openalgo\restx_api\history.py:8,41`).
- Budget: history calls at least 0.4 s apart, other calls at most 5 per second, and retry with backoff on 429 or "busy".
- `/history` has no range cap of its own; broker plugins split long ranges into chunks (`D:\Quantflow 5\Day15\openalgo\restx_api\ticker.py:68-117`; `D:\Quantflow 5\Day15\openalgo\broker\angel\api\data.py:522-544`).

**Symbols and exchanges**
- Equity: `INFY`. Futures: `BASE+DDMMMYY+FUT`. Options: `BASE+DDMMMYY+STRIKE+CE/PE`.
- Index exchanges are NSE_INDEX and BSE_INDEX.
- Crypto uses the single exchange `CRYPTO` with symbols such as `BTCUSDFUT` and instrument types `PERPFUT, FUT, SPOT, CE, PE`, and runs 24/7 (`D:\Quantflow 5\Day15\openalgo-docs\symbol-format.md:9-73,209-215,293-324`).
- The server's `VALID_EXCHANGES` also includes NCDEX, MCX_INDEX and CRYPTO (`D:\Quantflow 5\Day15\openalgo\utils\constants.py:68-83`). Prefer it over the SDK docstring.
- The live shapes of quotes, symbol, search and expiry are UNVERIFIED as a contract. Example: `expiry(...,'futures')` returned `DD-MMM-YY` strings.

**Current-month contract (critic correction)**
- Do not take `expiry()[0]` blindly.
- OpenAlgo resolves a bare underlying on MCX, NFO, BFO or CDS to its nearest unexpired future.
- The base symbol must match exactly, so GOLD never resolves to GOLDM.
- On expiry day the contract stays the near month until its own session closes (`D:\Quantflow 5\Day15\openalgo\services\agent\tools\near_month.py:1-10,37-38`).
- We reimplement that rule.

**Sessions and holidays (critic)**
- OpenAlgo's calendar defaults, in IST:

  | Exchange | Session |
  |---|---|
  | NSE, BSE | 09:15 to 15:30 |
  | NFO, BFO | 09:15 to 15:45 |
  | CDS, BCD | 09:00 to 17:00 |
  | MCX, NCO | 09:00 to 23:55 |
  | CRYPTO | IST midnight to midnight |

  (`D:\Quantflow 5\Day15\openalgo\database\market_calendar_db.py:55,67,84-92,327-355,672-790`)
- Holiday seed data exists for 2025 and 2026 only (`market_calendar_db.py:164-169,359-364,587-608`).
- Sessions must therefore be derived from the bars actually returned, as `D:\Quantflow 5\Day15\openalgo\services\agent\tools\trading_sessions.py:1-7` does. The calendar is used only as a hint.

**Websocket (later phase)**
- `subscribe_ltp`, `subscribe_quote` and `subscribe_depth`, cached getters, and reconnect replay. The default ws port is 8765.
- The SDK also has `subscribe_orders`, which agents must never reach (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\openalgo\feed.py:140-274,509,932-1256`).

**Packaging**
- openalgo 2.4.1 is an abi3 wheel with `Requires-Python >=3.12`. It requires httpx>=0.27, pandas>=2.2, numpy>=2.0 and websocket-client>=1.8 (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\openalgo-2.4.1.dist-info\WHEEL:1-4`; `...\METADATA`).
- Pin `openalgo==2.4.1`.

**Indicator library (`openalgo.ta`)**
- It is a singleton `TechnicalAnalysis()` backed by a Rust extension. It has 128 public methods: 117 indicator methods (116 distinct, because `ultimate_oscillator` and `uo_oscillator` are the same) plus 11 helpers. All 128 ran on live RELIANCE D data (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\openalgo\indicators\__init__.py:13-40,43-197,1768`).
- There is no metadata registry. The section headers in the source are inconsistent (`__init__.py:200,386,510,681,969,1021,1100,1193,1222,1243,1290,1400,1474`), so the grouping below is curated.
- OpenAlgo's agent registry classifies the same 128 methods as 115 indicators plus 13 utilities. That is a classification difference, not a missing method.
- The same registry marks `vi` and `ulcerindex` as all-NaN on this build. It also records warm-ups, which can be large: `beta` needs 253 bars and `lrslope` 101 (`D:\Quantflow 5\Day15\openalgo\services\agent\indicators\registry.py:1-110,180-210,600-610`).
- Plan:
  - Build the catalogue at startup with `inspect.signature`.
  - Keep a curated JSON with category, output names, overlay or pane, and warm-up.
  - Pad each history fetch by the warm-up.
  - Expose the indicators to the agent through a few generic tools (list, describe, batch compute) rather than 128 tools (`D:\Quantflow 5\Day15\openalgo\services\agent\tools\indicators.py:1-45`).
- In the tables, "data" means the close or source series, and the line numbers refer to `D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\openalgo\indicators\__init__.py`.

**A. Trend and moving averages (20), all overlay**

| Method [line] | Inputs | Output |
|---|---|---|
| sma(data, period) [202] | close | Series |
| ema(data, period) [220] | close | Series |
| wma(data, period) [238] | close | Series |
| dema(data, period) [256] | close | Series |
| tema(data, period) [274] | close | Series |
| hma(data, period) [352] | close | Series |
| vwma(data, volume, period) [356] | close, volume | Series |
| alma(data, period=21, offset=0.85, sigma=6.0) [361] | close | Series |
| kama(data, length=14, fast_length=2, slow_length=30) [366] | close | Series |
| zlema(data, period) [372] | close | Series |
| t3(data, period=21, v_factor=0.7) [376] | close | Series |
| frama(high, low, period=26) [381] | HL | Series |
| trima(data, period=20) [1321] | close | Series |
| mcginley(data, period=14) [1301] | close | Series |
| vidya(data, period=14, alpha=0.2) [1325] | close | Series |
| supertrend(high, low, close, period=10, multiplier=3.0) [292] | HLC | (supertrend, direction: -1 up, +1 down) |
| ichimoku(high, low, close, 9, 26, 52, displacement=26) [319] | HLC | (conversion, base, span_a, span_b, lagging) |
| alligator(data, 13/8, 8/5, 5/3) [1329] | close | (jaw, teeth, lips) |
| ma_envelopes(data, period=20, percentage=2.5, ma_type='SMA') [1333] | close | (upper, middle, lower) |
| ckstop(high, low, close, p=10, x=1.0, q=9) [1186] | HLC | (stop_long, stop_short) |

**B. Momentum (14), all pane**

| Method [line] | Inputs | Output |
|---|---|---|
| rsi(data, period=14) [388] | close | Series 0 to 100 |
| macd(data, 12, 26, 9) [406] | close | (macd, signal, histogram) |
| stochastic(high, low, close, 14, 3, 3) [430] | HLC | (k, d) |
| cci(high, low, close, period=20) [460] | HLC | Series |
| williams_r(high, low, close, period=14) [485] | HLC | Series |
| bop(open_prices, high, low, close) [1195] | OHLC | Series |
| elderray(high, low, close, period=13) [1202] | HLC | (bull_power, bear_power) |
| fisher(high, low, length=9) [1209] | HL | (fisher, trigger) |
| crsi(data, lenrsi=3, lenupdown=2, lenroc=100) [1215] | close | Series |
| mom(data, period=10) [1402] | close | Series |
| rocp(data, period=10) [1406] | close | Series |
| rocr(data, period=10) [1410] | close | Series |
| rocr100(data, period=10) [1414] | close | Series |
| roc(data, length) [1577] | close | ndarray (%) |

**C. Volatility, bands and channels (21)**

| Method [line] | Inputs | Output | Plot |
|---|---|---|---|
| atr(high, low, close, period=14) [512] | HLC | Series | pane |
| natr(high, low, close, period=14) [616] | HLC | Series | pane |
| true_range(high, low, close) [669] | HLC | Series | pane |
| bbands(data, period=20, std_dev=2.0) [537] | close | (upper, middle, lower) | overlay |
| bbpercent(data, 20, 2.0) [1297] | close | Series | pane |
| bbwidth(data, 20, 2.0) [1293] | close | Series | pane |
| keltner(high, low, close, 20, 10, 2.0) [558] | HLC | (upper, middle, lower) | overlay |
| donchian(high, low, period=20) [588] | HL | (upper, middle, lower) | overlay |
| starc(high, low, close, 5, 15, 1.33) [1305] | HLC | (upper, middle, lower) | overlay |
| chandelier_exit(high, low, close, 22, 3.0) [1337] | HLC | (long_exit, short_exit) | overlay |
| chaikin(high, low, 10, 10) [610] | HL | Series (Chaikin volatility) | pane |
| rvi_volatility(data, 10, 14) [627] | close | Series 0 to 100 | pane |
| massindex(high, low, length=10) [675] | HL | Series | pane |
| hv(close, length=10, annual=365, per=1) [1341] | close | Series | pane |
| ulcerindex(data, 14, 14, 52, 'SMA', return_signal=False) [1309] | close | Series or (ulcer, signal). All-NaN on this build | pane |
| stdev(data, period) [1597] | close | ndarray | pane |
| chop(high, low, close, period=14) [1345] | HLC | Series 0 to 100 | pane |
| ultimate_oscillator(high, low, close, 7, 14, 28) [661] | HLC | Series (same as uo_oscillator) | pane |
| rvol(volume, period=20) [623] | volume | Series | pane |
| psar(high, low, 0.02, 0.2, return_trend=False) [1155] | HL | Series or (sar, trend) | overlay dots |
| median_bands(high, low, close, source=None, 3, 14, 2.0) [1084] | HLC | (median, upper, lower, median_ema) | overlay |

**D. Volume (17), all pane except vwap**

| Method [line] | Inputs | Output |
|---|---|---|
| obv(close, volume) [683] | CV | Series |
| obv_smoothed(close, volume, ma_type='None', 20, 20, 2.0) [702] | CV | Series or (obv, bb_upper, bb_lower) |
| vwap(high, low, close, volume, anchor='Session', source='hlc3', ..., timestamps=None) [734] | HLCV plus bar times | Series, overlay. Use anchor None or a longer anchor on D, W and M |
| mfi(high, low, close, volume, period=14) [821] | HLCV | Series |
| adl(high, low, close, volume) [849] | HLCV | Series |
| cmf(high, low, close, volume, period=20) [856] | HLCV | Series |
| emv(high, low, volume, length=14, divisor=10000) [864] | HLV | Series |
| force_index(close, volume, length=13) [871] | CV | Series |
| nvi(close, volume) [877] | CV | Series |
| nvi_with_ema(close, volume, ema_length=255) [882] | CV | (nvi, ema) |
| pvi(close, volume, initial_value=100.0) [888] | CV | Series |
| pvi_with_signal(close, volume, 100.0, 'EMA', 255) [894] | CV | (pvi, signal) |
| volosc(volume, 5, 10, check_volume_validity=True) [902] | volume | Series |
| vroc(volume, period=25) [933] | volume | Series |
| kvo(high, low, close, volume, 13, 34, 55) [937] | HLCV | (kvo, trigger) |
| pvt(close, volume) [1224] | CV | Series |
| cho(high, low, close, volume, 3, 10) [1282] | HLCV | Series (Chaikin oscillator) |

**E. Oscillators (20), all pane**

| Method [line] | Inputs | Output |
|---|---|---|
| cmo(data, period=14) [971] | close | Series |
| trix(data, length=18) [975] | close | Series |
| uo_oscillator(high, low, close, 7, 14, 28) [979] | HLC | Series |
| awesome_oscillator(high, low, 5, 34) [986] | HL | Series |
| accelerator_oscillator(high, low, period=5) [992] | HL | Series |
| ppo(data, 12, 26, 9) [998] | close | (ppo, signal, histogram) |
| po(data, 10, 20, 'SMA') [1004] | close | Series |
| apo(data, 12, 26, 'SMA') [1426] | close | Series |
| dpo(data, period=21, is_centered=False) [1010] | close | Series |
| aroon_oscillator(high, low, period=14) [1015] | HL | Series |
| stochrsi(data, 14, 14, 3, 3) [1245] | close | (%K, %D) |
| rvi(open_prices, high, low, close, period=10) [1251] | OHLC | (rvi, signal), relative vigor |
| kst(data, 10, 15, 20, 30, 10, 10, 10, 15, 9) [1349] | close | (kst, signal) |
| tsi(data, 25, 13, 13) [1353] | close | (tsi, signal) |
| vi(high, low, close, period=14) [1357] | HLC | (vi_plus, vi_minus). All-NaN on this build |
| stc(data, 23, 50, 10, 3, 3) [1391] | close | Series |
| gator_oscillator(high, low, 13, 8, 5) [1395] | HL | (upper_hist, lower_hist) |
| coppock(data, 10, 14, 11) [1742] | close | Series |
| stochf(high, low, close, 5, 3) [1462] | HLC | (fastk, fastd) |
| rwi(high, low, close, period=14) [1313] | HLC | (rwi_high, rwi_low) |

**F. Directional and hybrid (9)**

| Method [line] | Inputs | Output | Plot |
|---|---|---|---|
| adx(high, low, close, period=14) [1102] | HLC | (+DI, -DI, ADX) | pane |
| dmi(high, low, close, period=14) [1148] | HLC | (+DI, -DI) | pane |
| dx(high, low, close, period=14) [1454] | HLC | Series | pane |
| adxr(high, low, close, period=14) [1458] | HLC | Series | pane |
| plus_dm(high, low, period=14) [1446] | HL | Series | pane |
| minus_dm(high, low, period=14) [1450] | HL | Series | pane |
| aroon(high, low, period=25) [1109] | HL | (aroon_up, aroon_down) | pane |
| pivot_points(high, low, close, anchor=None, timestamps=None) [1115] | HLC plus bar times | (pivot, r1, s1, r2, s2, r3, s3) | overlay |
| fractals(high, low, periods=2) [1317] | HL | (fractal_up, fractal_down) booleans | overlay markers (useful for swing detection) |

**G. Statistics and regression (12)**

| Method [line] | Inputs | Output | Plot |
|---|---|---|---|
| linreg(data, period=14) [1023] | close | Series | overlay |
| tsf(data, period=14) [1076] | close | Series | overlay |
| linregintercept(data, period=14) [1470] | close | Series | overlay |
| lrslope(data, period=100, interval=1) [1027] | close | Series (warm-up 101) | pane |
| linregangle(data, period=14) [1466] | close | Series (degrees) | pane |
| correlation(data1, data2, period=20) [1033] | two series | Series | pane |
| beta(asset, market, period=252) [1039] | two return series | Series (warm-up 253) | pane |
| variance(data, lookback=20, mode='PR', ..., return_components=False) [1045] | close | Series or tuple | pane |
| median(data, period=3) [1080] | close | Series | overlay |
| mode(data, period=20, bins=10) [1095] | close | Series | overlay |
| midpoint(data, period=14) [1418] | close | Series | overlay |
| midprice(high, low, period=14) [1422] | HL | Series | overlay |

**H. Price transforms (4), all overlay**

| Method [line] | Inputs | Output |
|---|---|---|
| avgprice(open_prices, high, low, close) [1430] | OHLC | Series |
| medprice(high, low) [1434] | HL | Series |
| typprice(high, low, close) [1438] | HLC | Series |
| wclprice(high, low, close) [1442] | HLC | Series |

**I. Signal and utility helpers (11), return np.ndarray**

| Method [line] | Output |
|---|---|
| crossover(s1, s2) [1476] | bool |
| crossunder(s1, s2) [1497] | bool |
| cross(s1, s2) [1720] | bool |
| highest(data, period) [1518] | float |
| lowest(data, period) [1538] | float |
| change(data, length=1) [1558] | float |
| exrem(primary, secondary) [1617] | bool |
| flip(primary, secondary) [1638] | bool |
| valuewhen(expr, array, n=1) [1659] | float |
| rising(data, length) [1682] | bool |
| falling(data, length) [1701] | bool |

Category totals: A 20, B 14, C 21, D 17, E 20, F 9, G 12, H 4. That is 117 indicator methods, plus 11 helpers, for 128 methods. The dossier's labels said D was 16 and F was 8, but its own lists contain 17 and 9.

### b3. OpenAlgo /agent/config ChatGPT OAuth

**What is actually implemented (code over docs)**
- It is OpenAI's documented "Sign in with ChatGPT" (SIWC) token-sharing flow for self-hosted tools:
  - a browser PKCE S256 authorization;
  - a loopback callback on 127.0.0.1;
  - a per-install client id that OpenAI issues;
  - a verified ID token;
  - the access token used as the bearer for `https://api.openai.com/v1/responses`.
- It is not the Codex device flow against `chatgpt.com/backend-api/codex` (`D:\Quantflow 5\Day15\openalgo\services\agent\chatgpt_oauth.py:2-8`).
- `D:\Quantflow 5\Day15\openalgo\docs\design\55-agent\README.md:630-640,719-735` still describes the old LiteLLM device flow and is stale.
- `D:\Quantflow 5\Day15\openalgo\docs\design\57-agent-engines\README.md:66-72,213-221,357-370` records the replacement and forbids borrowing another product's OAuth client, originator or user agent.

**Files**
- `services/agent/chatgpt_oauth.py`: runs the flow, holds the tokens, refreshes, revokes, imports and decides billing.
- `chatgpt_plan.py`: the LiteLLM Responses bridge, plus an HTTP handler that enforces the plan request rules.
- `chatgpt_models.py`: the model list (live first, fallback second).
- `chatgpt_transfer.py`: single-use import codes.
- `blueprints/agent.py`: the `/agent/api/chatgpt/*` routes (`D:\Quantflow 5\Day15\openalgo\blueprints\agent.py:2153-2400`).
- `database/agent_db.py`: the `ag_secret` and `ag_setting` tables.
- `database/agent_vault.py`: AES-256-GCM sealing.
- `builder.py:_build_plan_model` wires a plan row into Agno (`D:\Quantflow 5\Day15\openalgo\services\agent\builder.py:740-772`).
- `scripts/chatgpt_sign_in.py`: a stdlib-only sign-in tool for remote installs.
- Frontend: `AgentConfig.tsx`, `ChatGptSubscriptionPanel.tsx`, `chatGptSignIn.ts` and `api/agent.ts` (`D:\Quantflow 5\Day15\openalgo\frontend\src\api\agent.ts:623-641`).
- `engines/codex.py` and `device_login.py` are the separate Codex CLI engine and are unrelated (`D:\Quantflow 5\Day15\openalgo\services\agent\engines\device_login.py:3-10`).

**Flow and endpoints**
1. **Start.** `POST /agent/api/chatgpt/login` refuses any peer that is not loopback and any request carrying forwarding headers. It binds a real socket on 127.0.0.1:1455, falling back to an ephemeral port. The listener lives at most 15 minutes and accepts one valid callback (`D:\Quantflow 5\Day15\openalgo\blueprints\agent.py:2187-2234`; `D:\Quantflow 5\Day15\openalgo\services\agent\chatgpt_oauth.py:1800-1896`).
2. **Authorize.** The browser goes to `https://auth.openai.com/api/accounts/authorize` with these parameters:
   - `client_id`: the stored issued id, or `dynamic_agent_client` on first registration;
   - `ext_agent_host_id=urn:uuid:...`;
   - `agent_name_hint` (first time only), `login_hint` (when reauthorizing), and `prompt=consent` (when the stored scopes lack the direct scope);
   - `response_type=code` and `redirect_uri=http://127.0.0.1:<port>/auth/callback`;
   - `scope=openid profile email offline_access resource.invoke chatgpt.tokens.use.direct`;
   - `resource=https://api.openai.com/v1`, plus `state`, `nonce` and S256 `code_challenge` (`chatgpt_oauth.py:140-152,1842-1864`).

   The frontend re-validates the URL before calling `window.open` (`D:\Quantflow 5\Day15\openalgo\frontend\src\components\agent\config\chatGptSignIn.ts:1-48`; `D:\Quantflow 5\Day15\openalgo\frontend\src\components\agent\config\ChatGptSubscriptionPanel.tsx:694-703`).
3. **Callback.** A hand-written reader on the listener socket requires all of the following:
   - GET only;
   - exactly one Host header, equal to `127.0.0.1:<port>`;
   - the path `/auth/callback`;
   - every query parameter single-valued;
   - `state` compared with `hmac.compare_digest`;
   - the flow used only once.

   The issued `client_id` comes back on the callback query. It must not be `dynamic_agent_client`, and it must match the stored id if one exists (`chatgpt_oauth.py:2055-2129`).
4. **Exchange.**
   - The JWKS is fetched from `https://auth.openai.com/.well-known/jwks.json` before the exchange.
   - The code is exchanged at `POST https://auth.openai.com/api/accounts/oauth/token`, form-encoded, with `grant_type=authorization_code, client_id, code, code_verifier, redirect_uri, resource`.
   - The id_token is verified with PyJWT (RS256 or ES256, iss, aud equal to client_id, exp, iat, nonce, 30 s leeway).
   - The token response must be Bearer with `expires_in` in (0, 86400], and the direct scope requires a refresh_token.
   - The sign-in succeeds only if `chatgpt.tokens.use.direct` is granted, and a different subject than the stored one is refused (`chatgpt_oauth.py:786-902,2109-2180`).
5. **Routes.**
   - `GET status` returns booleans and a fingerprint only.
   - `POST login` and `POST cancel`.
   - `DELETE session` revokes and clears.
   - `GET models` returns `{source: live|fallback, data}`.
   - `POST import-code`, and `POST import` (the only route without a session; write-only).
   - `GET sign-in-tool` (`D:\Quantflow 5\Day15\openalgo\blueprints\agent.py:2153-2400`).
   - The frontend polls status until the login state is authorised, failed, expired or cancelled (`chatgpt_oauth.py:131-138`).

**Token handling**
- **Storage.** One JSON record `{client_id, subject, email, host_id, transferred?, tokens{access, refresh, id, scopes, expires_at, earliest_refresh_at?}}` is sealed whole into the `ag_secret` row `oauth:chatgpt_plan` (`D:\Quantflow 5\Day15\openalgo\database\agent_db.py:332-356`).
- **Vault.**
  - AES-256-GCM with a random 32-byte key that is NOT derived from `.env`. The key lives in Windows Credential Manager or the macOS Keychain, or in an owner-only key file.
  - The sealed format is `v1:<kid>:<b64url(nonce+ct)>`.
  - The AAD is `b'openalgo-agent-secret\x00' + name`, so a sealed value moved to another row does not open.
  - Older rows fall back to Fernet under the `.env` pepper (`D:\Quantflow 5\Day15\openalgo\database\agent_vault.py:1-25,55-74,148-221,264-292,444-467`; `agent_db.py:2433-2489,2528-2575`).
- **Refresh.**
  - Refresh is lazy: when fewer than 60 s of the access token remain, one serialised refresh job runs and every caller waits for it.
  - It honours `earliest_refresh_at`, fetches the JWKS first, then sends a form POST to the token endpoint with `grant_type=refresh_token, client_id, refresh_token, resource`.
  - A successor id_token must carry the same `sub`.
  - Refresh tokens rotate on each use and last 30 days; access tokens last about 1 hour.
  - Before spending a refresh token, the code re-reads the DB row and remembers digests of spent tokens.
  - Terminal error codes clear the tokens: `invalid_grant, invalid_refresh_token, token_expired, refresh_token_expired, refresh_token_invalidated, refresh_token_reused` (`chatgpt_oauth.py:155-182,640-670,1045-1110`).
- **Revocation.** On disconnect, the refresh token is revoked at the `revocation_endpoint` read from `/.well-known/openid-configuration`, which must be on the same origin (`chatgpt_oauth.py:1136-1171,1389-1412`).
- **Inference.**
  - Requests go to `POST https://api.openai.com/v1/responses` with only `Authorization: Bearer`, and no ChatGPT-Account-Id or originator header.
  - The rules applied to every request:
    - `store=false` and `stream=true`;
    - leading system messages move into `instructions`;
    - `previous_response_id`, temperature, top_p, max_output_tokens, metadata and the other unsupported fields are dropped;
    - only function, custom and namespace tools are kept;
    - audio is refused.
  - Non-streaming calls are refused (`D:\Quantflow 5\Day15\openalgo\services\agent\chatgpt_plan.py:1-60,174-223,322-426`).
  - Images are not blocked by `enforce()` (`chatgpt_plan.py:39-62,137-143`). Whether the plan endpoint accepts `input_image` is UNVERIFIED; the SIWC docs are silent on images.
- **Model list.**
  - `GET https://api.openai.com/v1/models` with the plan bearer returns `{models:[{slug, display_name, visibility}]}`. Entries with `visibility=='list'` are kept in server order and cached for 5 minutes per token hash; failures are cached for 60 s.
  - Capabilities are not in that answer. OpenAlgo takes them from LiteLLM's `chatgpt/<slug>` entry, or shows None (`D:\Quantflow 5\Day15\openalgo\services\agent\chatgpt_models.py:1-29,114-277`).
  - OpenAI's docs name no default model and no date field (https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference).
- **Vision gating pattern.**
  - A turn that carries an image requires a vision-capable model.
  - Limits: 4 attachments, 4 MB each, 8 MB total.
  - The image type is decided by magic bytes, never the declared MIME type (`D:\Quantflow 5\Day15\openalgo\services\agent\attachments.py:1-40,120-170`; `D:\Quantflow 5\Day15\openalgo\services\agent\builder.py:460,1311-1359`).

**What is OpenAlgo-specific and what is reusable**
- Reusable:
  - the protocol constants;
  - PKCE, state and nonce generation;
  - the callback and token-set validation, and ID-token verification;
  - the refresh state machine and revocation;
  - the `enforce()` request shaping;
  - live model parsing.
- OpenAlgo-specific:
  - the eventlet workarounds (`real_threading`, `run_on_hub`, the original socket);
  - the Flask routes, limiter and `check_session_validity`;
  - the legacy `oauth:chatgpt` migration;
  - the `ag_setting` keys;
  - `agent_name_hint=openalgo`;
  - the LiteLLM cost registration (`chatgpt_oauth.py:1,140-152,173-182,1822-1824`).
- Licensing: `chatgpt_oauth.py` and `chatgpt_models.py` say they are partly ported from OpenMausBot (Apache-2.0), and OpenAlgo itself is AGPL-3.0.

**Can OpenAlgo's sign-in be reused?** No:
- Every `/agent/api/chatgpt/*` route needs OpenAlgo's browser session. An unauthenticated status call returns 302 to `/auth/login`.
- No route, proxy or MCP tool relays tokens or model access (`blueprints\agent.py:2153-2156,2327-2375`).
- Sharing the row fails for three reasons:
  - the key is held in OpenAlgo's keystore entry;
  - the AAD is bound to the row name;
  - two apps rotating one refresh token would race and kill the sign-in (`chatgpt_oauth.py:640-656,1345-1386`).

**Recommendation: re-implement the same SIWC flow as Trading Copilot's own client registration**
- Trading Copilot registers through `dynamic_agent_client` with its own `agent_name_hint` and its own `ext_agent_host_id`.
- It runs its own loopback listener: a plain thread on 127.0.0.1:1455, falling back to an ephemeral port. Port 1455 is also used by OpenAlgo and the Codex CLI, so only one sign-in can hold it at a time.
- Refresh is single-flight, and the refresh token is revoked on disconnect.
- The record is sealed into our `secrets` table with name-bound AAD.
- The code is written fresh from the protocol facts above rather than copied (see question 1).
- An OpenAI API-key fallback is technically simple: the same Responses transport, without the plan rules. Keep it behind the provider interface and add it only if you want it (question 11).
- This is Phase 2 work. Phase 1 builds the encrypted `secrets` table it will use.

### b4. Agno v3 (installed 3.0.5)

**Agent**
- `Agent(model, tools, instructions, db, user_id, session_id, add_history_to_context, num_history_runs, markdown, tool_call_limit, output_schema, skills, learning, memory_manager, enable_agentic_memory, update_memory_on_run, add_memories_to_context, dependencies, telemetry, ...)`. The constructor is keyword-only (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\agno\agent\agent.py:77-400`). Set `telemetry=False`.
- `run(input, stream, user_id, session_id, images=[Image(content=bytes, mime_type)], ...)` (`agent.py:1455-1480`; `D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\agno\media\media.py:185-241`).
- `store_media` defaults to True, which would write screenshots into session storage (`agent.py:223`).

**Usage and metrics**
- `RunOutput` carries `model`, `model_provider`, `metrics` (`input_tokens`, `output_tokens`, `total_tokens`, `reasoning_tokens`, cache tokens) and `metrics.details` per role. It also lists `tools[]` with name, args and result (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\agno\run\agent.py:618-697`; `D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\agno\metrics.py:10-65,278-294`).
- Cost is meaningless on a plan.

**Team and Workflow**
- `Team(members, mode=TeamMode.coordinate|route|broadcast|tasks)` (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\agno\team\team.py:86-120`; `...\team\mode.py:6-25`).
- `Workflow(steps=[Step(...)])`, with `HumanReview` and `@pause` (`...\workflow\workflow.py:659-691`; `...\workflow\step.py:211-226`).
- A "Build skills" workflow can run Reflection, then Skill-builder, then a replay-test step. Approval stays in our own UI.

**Storage**
- `SqliteDb(db_file|db_engine, ...)` creates `agno_sessions`, `agno_runs`, `agno_memories`, `agno_learnings`, `agno_approvals` and more, lazily on first use (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\agno\db\sqlite\sqlite.py:91-120,599-645`; `...\db\base.py:329-360`).
- Decision: a separate `data/agno.db`, so Alembic owns the app DB cleanly.

**Memory semantics**
- `update_memory_on_run` and `enable_agentic_memory` both write straight to `agno_memories`. There is no staging step (`...\agent\_managers.py:168-176`; `...\memory\manager.py:1044-1112`).
- `add_memories_to_context=True` on its own only reads (`...\agent\_messages.py:317-335`).
- On approval we write with `MemoryManager(db).add_user_memory(UserMemory(...), user_id)`. Edit and delete map to `replace_user_memory` and `delete_user_memory` (`...\memory\manager.py:76-111,174-310`; `...\db\schemas\memory.py:9-22`).
- Always pass a fixed user_id, because a missing one falls back to `'default'`.

**LearningMachine (CORRECTION applied)**
- Modes are ALWAYS, AGENTIC, PROPOSE and HITL. HITL is "reserved, unsupported by every store", and PROPOSE is gated only by the prompt (`...\learn\config.py:36-48,95,158,223,290,360,428`; `...\learn\stores\learned_knowledge.py:252-253,325-360`).
- `user_profile`, `user_memory`, `session_context`, `entity_memory` and `decision_log` write to `agno_learnings` (for example `user_memory.py:517`).
- `learned_knowledge` writes to a Knowledge base instead, through `knowledge.insert` (`learned_knowledge.py:950-956,1029`), and needs a vector DB.
- No mode satisfies "approve everything", so we do not enable LearningMachine.

**Vector DB**
- No sqlite-vec adapter exists. LanceDB and Chroma are embedded options, and they default to OpenAI embeddings unless a local embedder such as FastEmbed is configured (`...\learn\config.py:247-290`; `...\vectordb\lancedb\lance_db.py:46-79`).
- Phase one does not need one.

**Skills**
- `Skills(loaders=[...])` loads eagerly, and `reload()` reloads.
- Three tools are added automatically: `get_skill_instructions`, `get_skill_reference` and `get_skill_script`. The script tool can run a subprocess (`...\skills\agent_skills.py:29-62,150-186,282-330`).
- A custom `SkillLoader.load()` can return `Skill(...)` objects built from DB rows, with a placeholder `source_path` (`...\skills\loaders\base.py:7-27`; `...\skills\skill.py:5-65`).
- SKILL.md rules (`...\skills\validator.py:8-277`):
  - only the keys `name, description, license, allowed-tools, metadata, compatibility` are allowed;
  - `name` is at most 64 characters, lowercase letters, digits and single hyphens, and equal to the directory name;
  - `description` is at most 1024 characters.
- Custom fields (tolerance, timeframe) go under `metadata`. Approved skills carry no scripts.

**Human in the loop (CORRECTION applied)**
- `@tool(requires_confirmation=True|requires_user_input=True|external_execution=True)` pauses a run, and the run resumes with `continue_run(run_id, session_id, requirements)` (`...\tools\decorator.py:61-81`; `...\run\requirement.py:109-173`; `...\agent\agent.py:1652-1674`).
- `@approval(type='required')` sets `requires_confirmation=True`. `type='audit'` without a HITL flag raises ValueError, and its record is non-blocking (`...\approval\decorator.py:39-62`).
- Decision: non-pausing `propose_*` tools plus our own queue, which survives restarts.

**Models**
- Agno ships no ChatGPT-plan OAuth (`...\os\mcp_auth_builtin.py:4,26`; `D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\agnoctl\clients\codex.py:1-11`).
- `OpenAIResponses` (`...\models\openai\responses.py`):
  - It caches its client with a key read once, so there is no per-request key hook (`:120-176`). It raises if no key is set (`:130-136`).
  - It honours `store=False` (`:366-377`) and sends `temperature` and `top_p` only when they are not None (`:288-289,341`).
  - It maps system messages to `developer` (`:91-98`).
  - A plan wrapper therefore needs a placeholder key and a custom `http_client` transport that injects a fresh bearer, moves developer and system text into `instructions`, forces stream and no store, strips unsupported fields, and allows only `/v1/responses`.

**Streaming-only consequence (critic)**
- `Model.response` calls `invoke` for calls that are not streamed (`...\models\base.py:239,336`), and plan models only answer streamed calls.
- So every agent runs with `stream=True`, and there is no `output_schema`; OpenAlgo notes that setting one disables streaming (`D:\Quantflow 5\Day15\openalgo\services\agent\builder.py:1342,1431`).
- Geometry is returned through function tool calls.
- Agno helpers that call the model without streaming (MemoryManager extraction, summaries, parser_model) cannot use a plan model.

**Tools**
- Tools are plain functions, `@tool` functions or `Toolkit` subclasses.
- The injected parameters are `agent, team, run_context, images, videos, audios, files`, not `session_state`. Use `run_context.session_state` and `run_context.dependencies` (`...\utils\schema.py:22-50`; `...\run\base.py:16-44`).

**Docs versus source**
- Several doc examples use removed names: `add_history_to_messages`, `response_model`, `enable_user_memories` (`D:\Quantflow 5\Day15\agno docs\other\v3-changelog.md:146`).
- Code against the 3.0.5 names.

**Dependencies**
- Python `>=3.9,<4`. Extras: `agno[sqlite]` and `agno[openai]` (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\agno-3.0.5.dist-info\METADATA:223-235,485-498`).
- Behaviour was verified on the OpenAlgo venv (Python 3.14), so the new 3.12 venv needs its own smoke test.

### b5. LiteLLM (installed 1.112.2)

**Its built-in `chatgpt` provider is unsuitable**
- It uses the Codex client id and the Codex backend at `https://chatgpt.com/backend-api/codex` (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\litellm\llms\chatgpt\common_utils.py:30-39`).
- Sign-in is a console device flow that prints the code to stdout. It can start implicitly and block for up to 15 minutes when no token exists (`...\litellm\llms\chatgpt\authenticator.py:96-129,192-338`; `...\litellm\litellm_core_utils\get_llm_provider_logic.py:158-167`).
- Tokens are stored as plaintext JSON at `~/.config/litellm/chatgpt/auth.json` (`authenticator.py:84-91,157-173,384-395`).
- Refresh has no lock (`authenticator.py:340-382`).
- It imitates the Codex CLI's originator and user agent, and prepends a Codex system prompt to every request (`common_utils.py:45-127,230-268`; `...\llms\chatgpt\responses\transformation.py:128-181`).
- This conflicts with encrypted storage, with the SIWC rules, and with our instructions.

**Agno's LiteLLM class (CORRECTION applied)**
- It always sends temperature 0.7 and top_p 1.0 unless they are set to None, and hard-codes `tool_choice='auto'` (`D:\Quantflow 5\Day15\openalgo\.venv\Lib\site-packages\agno\models\litellm\chat.py:36-86,205-256`).
- Images on any role, including tool messages, are attached as `image_url` parts when the content is a string. They are dropped only when the content is not a string (`chat.py:147-154,190-191`).
- `LiteLLMOpenAI` is imported eagerly inside try/except, not lazily (`...\agno\models\litellm\__init__.py`).

**Capability data (CORRECTION applied)**
- The bundled map has exactly 25 entries with `litellm_provider 'chatgpt'`. All have mode `responses` and no cost keys.
- They are scattered through `...\litellm\model_prices_and_context_window_backup.json` (for example 35528-35547, 84664, 86957, 89724, 89835, 108995, 109105, 109185).
- Some entries lack fields:
  - `gpt-rosalind-discovery` has no token or capability fields;
  - `gpt-5.3-codex-spark` and `gpt-5.3-instant` lack `supports_reasoning`.
- `supports_vision` and the other `supports_*` checks return False on any error and fall back to the bare-name entry (`...\litellm\utils.py:3738-3830,8020-8060`), so read `model_cost` directly for a tri-state answer.
- Importing litellm fetches the cost map from GitHub unless `LITELLM_LOCAL_MODEL_COST_MAP=True` (`...\litellm\__init__.py:413-416`; `...\litellm_core_utils\get_model_cost_map.py:1-10`).
- `get_valid_models` has no chatgpt discovery branch (`utils.py:9425-9520`).

**Recommendation**
- No LiteLLM dependency in Phase 1 or Phase 2 for plan-only use.
- Transport: Agno `OpenAIResponses` with a custom httpx transport (b4).
- Capabilities: a small curated table keyed by slug, seeded by hand from LiteLLM's MIT-licensed registry, with "unknown" for new slugs.
- Revisit LiteLLM only if multi-provider API-key models join the roadmap. Then pin it, set `LITELLM_LOCAL_MODEL_COST_MAP=True`, always pass `api_key`, and never use the `chatgpt/` prefix.

---

## (c) Questions for the user

Each question carries a recommended default. If you reply "defaults", every question is resolved with its default.

1. **Licence for the public repo.** AGPL-compatible or permissive? This decides whether OpenAlgo-derived logic (OAuth, chart contract, near-month, indicator registry) may be ported or must be re-derived from the protocol facts.
   - Default: AGPL-3.0, to match OpenAlgo. We still write our own modules, and keep Apache-2.0 notices wherever OpenMausBot-derived logic is followed closely.
2. **Encryption key location.** OpenAlgo deliberately keeps its vault key out of `.env`, so that a copy of the DB plus `.env` cannot decrypt the secrets.
   - Default: keep your decision (master key in `.env`), with HKDF sub-keys and name-bound AAD.
   - Add an optional Windows Credential Manager backend later, behind the same interface.
3. **W and M source and bar labels.**
   - Default: resample from cached D bars on our server.
   - Weekly bars cover Monday to Friday, and monthly bars cover the calendar month. Each is stamped with the time of its first trading day.
   - Historify is not required.
   - Phase 1 measures how many years of D bars the broker returns. If the history is too short for M, we revisit.
4. **Price provenance for agent drawings.** Should the agent supply raw `{time, price}` anchors, or only choose structures (swing, pivot, zone) that the server computes from bars, as OpenAlgo does?
   - Default: hybrid. The agent supplies anchors, but each anchor time must be an existing bar time on the drawing's timeframe, and prices are snapped to the tick size and checked against the bar range.
   - Helper tools (find swings, fit trend line, find zone) compute candidates from bars, so the agent usually cites computed values.
5. **Replay tolerance for skills.**
   - Default: every anchor within 1 bar in time on the skill's timeframe, and within max(2 ticks, 0.1 x ATR(14) of that timeframe) in price. Zones compare both edges.
   - Tolerances are stored in SKILL.md `metadata`.
6. **Accepted drawings: draggable or locked?**
   - Default: they stay draggable.
   - Dragging an accepted drawing records a correction and keeps it accepted.
   - An optional "lock accepted" toggle can come later.
7. **Rejected drawings.**
   - Default: removed from the chart at once. They are kept in the DB with status `rejected` and an optional reason, as learning material.
8. **Swing markers.**
   - Default: a small custom draggable tool, `copilot-swing` (HH, HL, LH, LL), persisted with the other drawings, rather than read-only series markers.
9. **Visibility across timeframes.**
   - Default: a drawing made on a higher timeframe shows on that timeframe and every lower one in the stack. A drawing made on 1H shows only on 1H.
10. **Approval UX.**
    - Default: one app-owned proposals queue, with Approve, Edit and Reject buttons inline in the chat and on a Review page.
    - No Agno run pauses.
11. **Model access fallback.**
    - Default: ChatGPT plan only in Phase 2, behind a provider interface. Add an OpenAI API-key fallback only if you ask for it.
12. **Vision for correction by image.** Image input on the plan endpoint is UNVERIFIED, and live model entries carry no vision flag.
    - Default: a curated capability table. Unknown slugs fail closed (image attach disabled), with a per-model "allow images" override in Settings.
    - Plus a one-time opt-in live probe with your plan early in Phase 2.
13. **Default model rule.** OpenAI gives no default model and no dates.
    - Default: the first `visibility:"list"` entry in server order, unless you pin one in Settings.
14. **agent_name_hint.** This name is shown on OpenAI's consent page and in ChatGPT settings.
    - Default: `trading-copilot`.
15. **Current-month contract on CRYPTO and MCX.**
    - Default for CRYPTO: use the perpetual (PERPFUT) when it exists, otherwise the nearest dated future.
    - Default for MCX and CDS: the same rule as NFO, with an exact base-symbol match (GOLD never becomes GOLDM) and an expiry-day rollover only after that contract's session closes.
16. **Storing chart images sent for correction.**
    - Default: Agno `store_media=False`. The PNG is saved under `data/uploads/` and linked to its correction event, and is kept until you delete it.
17. **Semantic search over approved best practices.**
    - Default: none in phase one. Approved items live in SQLite and are injected into instructions (with plain keyword filtering if the list grows). No vector DB or embedder.
18. **Skills in git.**
    - Default: SQLite is the source of truth. An "Export" button writes `skills/<name>/SKILL.md` so you can commit versions when you choose.

---

## (d) Folder structure and Phase 1 plan

### Folder structure

```
D:\Quantflow 5\Day15\trading-copilot\
  pyproject.toml              uv project, Python 3.12, pinned deps
  uv.lock
  .python-version             3.12
  .env.example                names only: COPILOT_ENCRYPTION_KEY, COPILOT_PEPPER, COPILOT_SALT, COPILOT_HOST, COPILOT_PORT, COPILOT_DATA_DIR, COPILOT_LOG_LEVEL
  .env                        gitignored, generated by scripts/init_env.py
  .gitignore                  .env, data/, .venv/, __pycache__/, node_modules/
  README.md
  LICENSE                     per question 1
  alembic.ini
  alembic/
    env.py                    render_as_batch=True for SQLite
    script.py.mako
    versions/
      0001_phase1_core.py
  scripts/
    init_env.py               creates .env with random keys if absent, never overwrites
    build_css.ps1             Tailwind standalone CLI build (no Node needed)
  tailwind/
    input.css
    tailwind.config.js
  app/
    __init__.py
    main.py                   create_app(), lifespan (open/close gateway), middleware
    config.py                 pydantic-settings; fails fast on missing or short keys
    logging.py                structured logs with a redaction filter (apikey, token, password)
    core/
      crypto.py               HKDF sub-keys, AES-256-GCM seal/open, v1:<kid>:<b64>, name-bound AAD, fingerprint
      security.py             argon2id password hashing with HMAC pepper
      sessions.py             signed session cookie, idle timeout
      csrf.py                 per-session CSRF token for forms and HTMX
    api/
      deps.py                 db session, current_user, csrf check, require_setup_done
      routes/
        setup.py              GET/POST /setup (first run only)
        auth.py               /login, /logout
        pages.py              dashboard shell, data check page
        settings.py           general prefs, OpenAlgo host, API key (write-only)
        connection.py         POST /settings/openalgo/test
        timeframes.py         GET /timeframes (page and JSON), POST rediscover
        bars.py               GET /api/bars, GET /api/coverage
        health.py             GET /healthz (no secrets)
        (later) chat.py, drawings.py, proposals.py, skills.py, models.py, chatgpt_oauth.py
    db/
      base.py                 DeclarativeBase, naming convention
      session.py              engine with WAL, foreign_keys=ON, busy_timeout
      models/
        user.py
        app_setting.py
        secret.py
        timeframe.py
        ohlcv.py              OhlcvBar, OhlcvCoverage, FetchLog
        (later) drawing.py, drawing_event.py, proposal.py, best_practice.py, skill.py, model_catalog.py, attachment.py
      repositories/
        users.py, settings.py, secrets.py, timeframes.py, ohlcv.py
    services/
      setup_service.py
      settings_service.py     typed prefs (default stack M/W/D/1H, answer style, theme)
      secrets_service.py      put/get/delete sealed secrets, fingerprint only to UI
      connection_service.py
      timeframe_service.py    flatten intervals(), upsert, add resampled W/M
      ohlcv_service.py        cache read, gap fetch, tail refresh
      ranges.py               interval arithmetic: gaps, merge
      resample.py             D -> W/M with pandas
    adapters/
      openalgo/
        gateway.py            read-only DataGateway (allow-list), one client per key
        normalise.py          DataFrame -> epoch-second rows, column order
        ratelimit.py          token buckets (history >= 0.4 s apart, others <= 5/s), backoff
        errors.py             GatewayError(error_type, message)
        exchanges.py          VALID_EXCHANGES and the accepted interval list
      chatgpt/                (Phase 2) oauth.py, loopback.py, transport.py, models.py, capabilities.json
    agents/                   (Phase 2+) factory.py, analyst.py, research.py, reflection.py, skill_builder.py, prompts/
    tools/                    (Phase 2+) drawing_tools.py, geometry.py, data_tools.py, indicator_tools.py, propose_tools.py
    templates/
      base.html
      setup.html, login.html
      dashboard.html
      settings/index.html, settings/_openalgo.html, settings/_prefs.html
      timeframes.html
      data_check.html
      partials/_flash.html, _bars_table.html, _coverage.html, _conn_result.html
    static/
      css/app.css             built Tailwind output (committed)
      js/htmx.min.js          vendored, pinned
      js/app.js               CSRF header wiring, small helpers
      vendor/openalgo-charts/2.7.5/   (Phase 2)
      js/chart/copilot-draw.js        (Phase 2)
  tests/
    conftest.py               temp data dir, temp DB, test keys, app client
    fixtures/                 intervals_sample.json, history_D.json, history_5m.json (synthetic, no secrets)
    unit/
    integration/
    live/                     opt-in (pytest -m live): intervals + history only
  data/                       gitignored
    copilot.db
    agno.db                   (Phase 2)
    uploads/                  (Phase 2)
    logs/
```

**Planned dependencies**
- Runtime: fastapi, uvicorn[standard], jinja2, python-multipart, sqlalchemy>=2, alembic, pydantic-settings, cryptography, argon2-cffi, itsdangerous, httpx, pandas, `openalgo==2.4.1`.
- `agno[sqlite,openai]>=3.0.5,<4`: pinned already in Phase 1 to catch httpx, numpy or pandas conflicts early. It is only import-smoke-tested in Phase 1.
- Dev: pytest, respx, hypothesis, ruff.

### Phase 1 scope

Phase 1 covers:
- the skeleton;
- the DB models and Alembic;
- the Settings UI, with the OpenAlgo API key stored encrypted and the app keys in `.env`;
- first-run admin setup and login;
- the OpenAlgo connection test;
- broker timeframe discovery into the `timeframes` table;
- the OHLCV cache with missing-range fetch.

Phase 1 has no agents, no chart drawing and no ChatGPT sign-in.

### Concrete steps

1. **Scaffold.**
   - `uv init` on Python 3.12, with the dependencies pinned as above.
   - Ruff config, and an app factory serving on 127.0.0.1:8100 (loopback bind by default).
2. **Keys and config.**
   - `scripts/init_env.py` writes `.env` with three random values (a 32-byte encryption key, a pepper and a salt, all base64), only if `.env` does not exist.
   - `config.py` refuses to start if a key is missing or too short.
   - The OpenAlgo host is a DB setting, not `.env`. Its default is `http://127.0.0.1:5000`.
3. **Crypto.**
   - HKDF-SHA256(master key, salt) derives separate sub-keys for secrets and for session signing.
   - Secrets are sealed with AES-256-GCM in the format `v1:<kid>:<b64url(nonce12+ct)>`, with `AAD = b'trading-copilot-secret\x00' + name`.
   - The fingerprint is the last 4 characters plus a truncated sha256, for display only.
4. **DB.**
   - SQLAlchemy 2 models and Alembic migration `0001_phase1_core`.
   - SQLite uses WAL, foreign keys and a busy timeout.
5. **First-run setup and auth.**
   - Middleware redirects every route to `/setup` while `users` is empty.
   - `/setup` creates the admin atomically and returns 404 once a user exists.
   - Passwords are hashed with argon2id over HMAC(pepper, password).
   - Session cookie: signed, HttpOnly, SameSite=Lax, with an idle timeout.
   - CSRF tokens protect all POSTs, including HTMX requests through `hx-headers`.
   - Failed logins are throttled.
6. **Settings UI.**
   - The General tab holds the OpenAlgo host, the default timeframe stack (M / W / D / 1H), answer style (structured brief), theme and the connection-test symbol (default RELIANCE on NSE).
   - The Secrets tab holds the OpenAlgo API key as a write-only field. The page shows the fingerprint and the last-used time, with Replace and Delete.
   - A ChatGPT section is shown disabled and labelled "Phase 2".
7. **OpenAlgo adapter.**
   - `DataGateway` wraps one `openalgo.api` instance per stored key in a private attribute.
   - It exposes only `intervals` and `history` in Phase 1. Later additions are `quotes, multiquotes, depth, symbol, search, expiry, instruments, holidays, timings`.
   - SDK calls run in a threadpool.
   - Every result is mapped to data or to a `GatewayError(error_type)`.
   - Rate limits: history calls at least 0.4 s apart, other calls at most 5 per second, and up to 3 retries with backoff on 429 or "busy".
   - The client is rebuilt when the key or host changes, and closed on shutdown.
8. **Connection test.**
   - `POST /settings/openalgo/test` calls `intervals()`.
   - On success it shows the interval groups and then runs timeframe discovery. On failure it shows the `error_type` and message.
   - An optional "history probe" button fetches the last 10 sessions of the test symbol on D.
   - The result and time are stored in `app_settings`.
   - No other endpoint is called.
9. **Timeframe discovery.**
   - The `intervals()` answer is flattened into ordered rows (seconds, minutes, hours, days, weeks, months) and validated against the accepted interval list.
   - Rows are upserted as `source='broker'`. Rows no longer offered are marked unavailable.
   - Rows `W` and `M` with `source='resampled', base_code='D'` are added when the broker lacks them.
   - Internal codes follow the SDK (`1h`). The display label is `1H`.
   - The saved default stack is checked against the available rows, with a warning if an entry is missing.
10. **OHLCV cache.** `ohlcv_service.get_bars(symbol, exchange, interval, from, to)` works as follows:
    - It validates the exchange and interval.
    - For resampled intervals, it widens the range to period boundaries, loads D bars through the same path, and resamples them.
    - For broker intervals, it reads coverage, computes the missing ranges, and fetches only those, in chunks (365 days for D, 30 days for intraday).
    - Rows are normalised to integer epoch seconds (UTC). Each chunk is upserted and coverage is merged in one transaction, and every call is logged to `fetch_log`.
    - A `no_data` answer for a past gap still records coverage, so holidays are not refetched.
    - The tail range (today and the last session) is marked `is_final=false` and refetched when older than 5 minutes for intraday, or after the session close for D.
    - Sessions are taken from the bars, not from the holiday calendar.
11. **Endpoints and pages.**
    - `GET /api/bars` returns `[{time, open, high, low, close, volume, oi}]`; it is the future chart feed.
    - `GET /api/coverage` and `GET /timeframes` (JSON and page).
    - A Data Check page has a form (symbol, exchange, timeframe, range). An HTMX partial shows the last 50 bars, the coverage spans, and "OpenAlgo calls: n, cache hits: m" for the request.
12. **Logging.**
    - A redaction filter strips `apikey`, `token`, `password` and `ciphertext` values from logs. Request ids are attached.
13. **Tests and README.** The README covers setup: `uv sync`, `uv run python scripts/init_env.py`, `uv run alembic upgrade head`, `uv run copilot` (or uvicorn), and the CSS build.

### Tables

| Created in Phase 1 | Purpose |
|---|---|
| `users` | id, username (unique), password_hash, created_at, last_login_at, failed_logins, locked_until |
| `app_settings` | key (PK), value_json, updated_at: openalgo_host, default_tf_stack, answer_style, theme, test_symbol, last_connection_check |
| `secrets` | id, name (unique), ciphertext, kid, fingerprint, created_at, updated_at, last_used_at: `openalgo_api_key` now, `oauth:chatgpt` in Phase 2 |
| `timeframes` | id, code (unique), display, unit, multiplier, source (broker or resampled), base_code, sort_order, available, discovered_at |
| `ohlcv_bars` | PK (symbol, exchange, interval, ts); open, high, low, close, volume, oi, fetched_at |
| `ohlcv_coverage` | id, symbol, exchange, interval, start_ts, end_ts, is_final, fetched_at; indexed by key |
| `fetch_log` | id, at, symbol, exchange, interval, start_ts, end_ts, rows, status, error_type, duration_ms |
| `alembic_version` | migration state |

Deliberate additions made while building Phase 1 (after review):
- `fetch_log.request_id` (indexed): the server-generated id of the HTTP request that caused the call, for matching log lines and fetch rows. Client-supplied `X-Request-ID` values are ignored. The Data check counter does not use it; it shows the count the cache service returns for that one request.
- `users.session_epoch` (migration 0002): stored in the session cookie at login and incremented on logout, so a cookie copied before logout stops working.
- `secrets` tokens for the OpenAlgo key use format `v2`, which also binds the OpenAlgo host into the AES-GCM associated data. Changing the host in Settings deletes the stored key.
- `timeframes`: W and M are always stored as `resampled` from D, even when the broker lists them, because a broker period bar stamped at the period start stops being refreshed by the cache tail. Discovery never overwrites a `custom` row.

Tables created later:
- **Phase 2:** chart page and agent drawing.
  - `drawings` (native Drawing JSON plus status, tf, source proposal);
  - `drawing_events` (agent ops and human corrections, with before and after, and an optional image reference);
  - `attachments`, `chat_sessions` and `model_catalog` (curated capabilities and the selected model);
  - the ChatGPT record as a row in `secrets`;
  - the Agno tables, created lazily in `data/agno.db`.
- **Phase 3:** learning.
  - `proposals` (memory, best practice, skill; pending, approved, rejected, edited);
  - `best_practices`, `skills`, `skill_versions` and `skill_replay_runs`;
  - `reflection_runs`.
  - Approved memories go to `agno_memories` through MemoryManager.
- **Phase 4:** websocket live (no new core tables expected).

### Tests

**Unit**
- Seal and open roundtrip.
- Opening fails with the wrong key, with a tampered ciphertext, and with a different AAD name.
- The fingerprint never contains the full secret.
- Password hash and verify, including with the pepper changed.
- Flattening `intervals()` from the docs-sample fixture.
- Normalising history for the D index (naive) and the 5m index (IST-aware) to identical epoch semantics.
- Range gap and merge logic, including property-based tests with hypothesis.
- D to W and M resampling: OHLC aggregation, the first-trading-day stamp, partial current week and month.
- The rate limiter's timing.
- Mapping every SDK `error_type`.

**Gateway safety**
- The gateway has no attribute matching order, position, funds, trade or GTT names, so `placeorder` and similar raise AttributeError.
- The raw client is not reachable through public attributes.
- A source scan asserts that no module outside the deny-list test calls an order method.

**Integration (HTTP mocked with respx)**
- A first-run redirect, setup works once, then 404.
- Every route requires login.
- CSRF is enforced.
- Saving the API key stores ciphertext only, and the page shows only the fingerprint.
- The connection test succeeds and fails as expected and fills `timeframes`.
- A repeated `/api/bars` request makes zero OpenAlgo calls.
- Extending the range fetches only the missing part.
- Tail refresh works.
- `no_data` gaps are recorded.
- 429 and "busy" are retried.
- `alembic upgrade head` and `downgrade base` run on a temp DB.
- An import smoke test of agno 3.x on Python 3.12.

**Live (opt-in, `-m live`)**
- Uses the key stored in Settings.
- Calls only `intervals()` and `history()`, on D and 1h, for the test symbol.
- Records the depth of D history the broker returns (an input to question 3).

### Acceptance criteria

1. Setup and startup:
   - `uv sync` succeeds on Python 3.12.
   - `alembic upgrade head` creates exactly the Phase 1 tables.
   - The app serves on 127.0.0.1:8100.
2. First run and login:
   - A fresh DB redirects to `/setup`.
   - After the admin is created, `/setup` is gone, and login and logout work.
3. Settings:
   - The OpenAlgo key is saved encrypted. The DB holds only a `v1:` ciphertext and a fingerprint.
   - No log line or page contains the key.
4. Connection test:
   - It shows success with the broker's interval groups, or a clear `error_type` message.
   - It never calls any endpoint other than intervals (and history for the optional probe).
5. Timeframes:
   - `timeframes` lists the broker intervals plus resampled W and M where the broker lacks them.
   - The default stack M / W / D / 1H resolves to available rows (1H to `1h`).
6. Bars cache:
   - `/api/bars` returns sorted, de-duplicated bars with integer UTC-second times.
   - A second identical request makes 0 OpenAlgo calls, as shown by `fetch_log` and the page counter.
   - A request with a wider range fetches only the missing ranges.
   - W and M bars are derived from cached D bars.
7. Quality:
   - All unit and integration tests pass, and ruff is clean.
   - The gateway safety tests pass.

### What will be shown for review at the end of Phase 1

- A short walkthrough with screenshots:
  - the setup screen, login, Settings (fingerprint only), and connection test success and failure;
  - the Timeframes page;
  - the Data Check page showing the cache counters on the first and second requests and on a range extension.
- The pytest report, plus the live smoke-test output (interval groups and D history depth, with no secrets).
- The Alembic migration file and a schema dump (structure only, no values).
- A `fetch_log` extract showing gap-only fetching and the rate-limit spacing.
- The README and `.env.example` (names only).
- A short note of anything learned that changes Phase 2, for example the D history depth.

### Repository

No git repository and no GitHub repo will be created until you approve this write-up. After approval:
- `git init` in `D:\Quantflow 5\Day15\trading-copilot`, with `.gitignore` covering `.env` and `data/` before the first commit;
- `gh repo create marketcalls/trading-copilot --public`;
- an initial commit, and the push.

The OpenAlgo repo stays untouched throughout.