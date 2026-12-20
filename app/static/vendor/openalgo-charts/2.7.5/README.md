# openalgo-charts 2.7.5 (vendored)

Source: the published npm package `openalgo-charts@2.7.5` (`npm pack`), files
copied unchanged from its `dist/` folder. License: Apache-2.0 (see LICENSE and
NOTICE in this folder).

Only the two ESM tiers the workspace needs are vendored:

| File | Tier | Why |
|---|---|---|
| `openalgo-charts.mjs` | base | `createChart`, series, themes, interval registry |
| `openalgo-charts.draw.mjs` | draw | headless `DrawingController`, `registerDrawingTool` |

`openalgo-charts.draw.mjs` imports the base tier by the relative path
`./openalgo-charts.mjs`, so both must stay side by side in this folder. No
import map is needed. Do not mix these files with the `.standalone.js` builds.

Not vendored on purpose:

- the indicators tier: chart indicators come from the openalgo SDK through
  `/api/chart/indicators/{id}/series`, never from the browser built-ins;
- the widget tier: the human never draws, so no toolbar or rail is wanted;
- `OpenAlgoDataFeed` is in the base tier but is never used, because it would
  send the OpenAlgo API key from the browser. Bars come from `/api/bars`;
- source maps (`*.mjs.map`): optional. Copy them from the package next to the
  `.mjs` files when debugging; browsers request them only with devtools open.

SHA-256 of the vendored files:

```
bfbe3ebdb2802d6f5c2769ac4ed972bbb21bdeec7d180379ddddf2bcd17cae5e  openalgo-charts.mjs
000147f5bbc3a8774047975329d3f68f41a8ff26dac1521e0f3db5e090325e1e  openalgo-charts.draw.mjs
```

To upgrade: add a new version folder beside this one, update the import paths
in `app/static/js/workspace/lib.js`, and run the workspace page tests.
