// The 'copilot-swing' drawing tool: a one-anchor swing marker (HH, HL, LH,
// LL, SH, SL). Series markers cannot be dragged and are not part of the
// drawing document, so swings are a small drawing tool instead, which the
// human can drag to correct like any other agent drawing.
//
// It must be registered before any swing drawing is added or restored: a
// drawing whose tool id is unknown does not render.
//
// The drawing comes from the server's adapter: props.swing is the canonical
// swing label (from the semantic, so the side always matches the bar high or
// low the server checked the price against) and props.ai marks a proposal.

import { hasDrawingTool, registerDrawingTool } from "./lib.js";
import { SWING_HIGHS, swingOf } from "./native.js";

export const SWING_TOOL_ID = "copilot-swing";

// Media px: triangle half-width, gap between the bar price and the marker,
// and the font size of the label.
const SIZE = 5;
const GAP = 8;
const FONT = 11;

function isHigh(drawing) {
  return SWING_HIGHS.has(swingOf(drawing));
}

/** Centre of the triangle, in whatever pixel space `pt` and `scale` share. */
function markerCentre(pt, high, scale) {
  const offset = (GAP + SIZE) * scale;
  return { x: pt.x, y: high ? pt.y - offset : pt.y + offset };
}

function draw({ ctx, pts, drawing, style, rc, selected }) {
  const pt = pts[0];
  if (!pt) return;
  const dpr = rc.dpr;
  const high = isHigh(drawing);
  const c = markerCentre(pt, high, dpr);
  const s = SIZE * dpr;
  const dashed = style.lineStyle === "dashed";
  ctx.save();
  ctx.lineWidth = Math.max(1, (style.lineWidth || 1)) * dpr;
  ctx.strokeStyle = style.color;
  ctx.fillStyle = style.color;
  ctx.beginPath();
  // A high points down at its bar, a low points up at its bar.
  if (high) {
    ctx.moveTo(c.x - s, c.y - s);
    ctx.lineTo(c.x + s, c.y - s);
    ctx.lineTo(c.x, c.y + s);
  } else {
    ctx.moveTo(c.x - s, c.y + s);
    ctx.lineTo(c.x + s, c.y + s);
    ctx.lineTo(c.x, c.y - s);
  }
  ctx.closePath();
  // Proposals are outlined (the translucent, dashed family); accepted are solid.
  if (dashed) ctx.stroke();
  else ctx.fill();
  if (selected) {
    ctx.beginPath();
    ctx.arc(pt.x, pt.y, 3 * dpr, 0, Math.PI * 2);
    ctx.fill();
  }
  const props = drawing.props || {};
  const text = props.ai ? `AI ${swingOf(drawing)}` : swingOf(drawing);
  ctx.font = `600 ${FONT * dpr}px ui-sans-serif, system-ui, sans-serif`;
  ctx.textAlign = "center";
  ctx.textBaseline = high ? "bottom" : "top";
  const ty = high ? c.y - s - 2 * dpr : c.y + s + 2 * dpr;
  ctx.fillText(text, c.x, ty);
  ctx.restore();
}

function distance(x, y, { pts, drawing }) {
  const pt = pts[0];
  if (!pt) return null;
  // Hit area: the triangle plus its label, which sit on one side of the bar.
  const c = markerCentre(pt, isHigh(drawing), 1);
  const d = Math.hypot(x - c.x, y - c.y) - (SIZE + 2);
  return d <= 0 ? 0 : d;
}

export function registerSwingTool() {
  if (hasDrawingTool(SWING_TOOL_ID)) return;
  registerDrawingTool({
    id: SWING_TOOL_ID,
    name: "Swing marker",
    points: 1,
    defaultStyle: { lineWidth: 1.5 },
    draw,
    distance,
  });
}
