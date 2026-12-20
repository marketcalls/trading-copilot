// A clean image of the workspace chart for vision models.
//
// The image is captured unless the model is known to be blind: the last
// 'start' event's model.vision, or the capability lookup (the model field of
// GET /api/chat/sessions) before the first turn. When image support is
// unknown (a failed lookup, nothing cached yet) the image is still captured
// and the server decides: it sends it only to a model that accepts images
// and otherwise answers with a no_vision warning. With a model known to be
// blind nothing is captured; the request says the image was wanted
// (image_requested), and the server warns either way, so the user's choice
// is never dropped silently.
//
// Why takeScreenshot and not exportSVG: exportSVG gives the cleanest picture
// (no crosshair, no hover), but it is an SVG string, and vision models take
// PNG or JPEG. Rasterising it needs an <img> loading a data: or blob: URL,
// which the page's CSP (default-src 'self', so img-src 'self') blocks.
// takeScreenshot composites the chart's own canvases into one canvas, which
// becomes a PNG with no image load at all. The chat composer has focus when
// a turn is sent, so the pointer is not on the chart and no crosshair or
// hover state is drawn. A drawing the user has selected keeps its handles:
// clearing it would close the correction popover they may be working in.
//
// The workspace module answers the synchronous "copilot:workspace-context"
// event with the active chart and the chart state the user is looking at, so
// this module never reaches into the workspace's internals.

/** Longest side of the attached image, in pixels: enough to read the chart, small enough to send. */
export const MAX_IMAGE_SIDE = 1600;
/** Largest base64 payload we attach (about 3 MB of image). */
export const MAX_IMAGE_BASE64 = 4_000_000;

/**
 * Ask the workspace page for its current chart and state.
 * @param {Document} [doc]
 * @returns {{symbol?: string, exchange?: string, timeframe?: string, visible_range?: {from: number, to: number} | null, layout?: string, chart?: any}}
 */
export function workspaceContext(doc = document) {
  const detail = {};
  doc.body.dispatchEvent(new CustomEvent("copilot:workspace-context", { detail }));
  return detail;
}

/**
 * True only for a model positively known to accept images.
 * @param {{vision?: boolean | null} | null | undefined} model
 */
export function modelHasVision(model) {
  return Boolean(model && model.vision === true);
}

/**
 * True only for a model positively known not to accept images.
 * @param {{vision?: boolean | null} | null | undefined} model
 */
export function modelIsBlind(model) {
  return Boolean(model && model.vision === false);
}

/**
 * Size that fits within `max` on its longer side, keeping the aspect ratio.
 * @param {number} width
 * @param {number} height
 * @param {number} [max]
 */
export function scaledSize(width, height, max = MAX_IMAGE_SIDE) {
  const w = Math.max(1, Math.round(width));
  const h = Math.max(1, Math.round(height));
  const longest = Math.max(w, h);
  if (longest <= max) return { width: w, height: h };
  const k = max / longest;
  return { width: Math.max(1, Math.round(w * k)), height: Math.max(1, Math.round(h * k)) };
}

/**
 * The request's image field from a data URL ("data:image/png;base64,...").
 * @param {string} dataUrl
 * @returns {{mime_type: string, data: string} | null}
 */
export function dataUrlToPayload(dataUrl) {
  const m = /^data:(image\/(?:png|jpeg));base64,([A-Za-z0-9+/=]+)$/.exec(String(dataUrl || ""));
  if (!m) return null;
  return { mime_type: m[1], data: m[2] };
}

/**
 * Capture the chart as a PNG (JPEG when the PNG is too large).
 * @param {any} chart an openalgo-charts chart
 * @param {Document} [doc]
 * @returns {{mime_type: string, data: string, width: number, height: number}}
 */
export function captureChartImage(chart, doc = document) {
  if (!chart || typeof chart.takeScreenshot !== "function" || chart.isDestroyed) {
    throw new Error("no chart to capture");
  }
  const shot = chart.takeScreenshot();
  const size = scaledSize(shot.width, shot.height);
  let canvas = shot;
  if (size.width !== shot.width || size.height !== shot.height) {
    canvas = doc.createElement("canvas");
    canvas.width = size.width;
    canvas.height = size.height;
    const g = canvas.getContext("2d");
    if (!g) throw new Error("canvas unavailable");
    g.drawImage(shot, 0, 0, size.width, size.height);
  }
  let payload = dataUrlToPayload(canvas.toDataURL("image/png"));
  if (payload && payload.data.length > MAX_IMAGE_BASE64) {
    payload = dataUrlToPayload(canvas.toDataURL("image/jpeg", 0.85));
  }
  if (!payload || payload.data.length > MAX_IMAGE_BASE64) throw new Error("chart image too large");
  return { ...payload, width: size.width, height: size.height };
}

/**
 * The image for a turn, or a reason why there is none.
 * @param {{vision?: boolean | null} | null} model
 * @param {boolean} wanted the user's "include chart image" choice
 * @param {Document} [doc]
 * @returns {{image: {mime_type: string, data: string, width: number, height: number} | null, reason: string | null}}
 */
export function snapshotForTurn(model, wanted, doc = document) {
  if (!wanted) return { image: null, reason: null };
  if (modelIsBlind(model)) return { image: null, reason: "no_vision" };
  try {
    const ctx = workspaceContext(doc);
    return { image: captureChartImage(ctx.chart, doc), reason: null };
  } catch (err) {
    return { image: null, reason: `capture_failed: ${String((err && err.message) || err).slice(0, 120)}` };
  }
}
