// The one place that names the vendored openalgo-charts build.
//
// Every workspace module imports the chart library from here, so an upgrade
// changes one path. Only the base and draw tiers are loaded: indicators come
// from the openalgo SDK on the server, and the human never draws, so the
// indicators and widget tiers are not needed. OpenAlgoDataFeed (base tier) is
// deliberately not re-exported: it would send the OpenAlgo key from the browser.

export {
  createChart,
  darkTheme,
  lightTheme,
  registerInterval,
  tryResolveInterval,
  isKnownInterval,
} from "/static/vendor/openalgo-charts/2.7.5/openalgo-charts.mjs";

export {
  DrawingController,
  registerDrawingTool,
  hasDrawingTool,
} from "/static/vendor/openalgo-charts/2.7.5/openalgo-charts.draw.mjs";
