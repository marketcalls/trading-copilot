// Stop for a server-side run (a Reflection run on the Learning page, a
// Skill-builder run on the Skills page).
//
// Both runs live in their own task on the server, so aborting the browser's
// stream alone never stops them: the run would go on spending model quota
// and write proposals after the user pressed Stop. A stop must reach
// POST .../runs/{id}/stop, which needs the run id. The id arrives with the
// first bytes of the answer (a header or the "start" event), so a Stop
// pressed before that would have nothing to send. RunStopper covers that
// window: it asks the server which run is active, and failing that waits for
// the id and sends the stop as soon as it is known. Aborting the stream is
// only the last resort (the request never reached the server, or the stop
// call failed), never a substitute for the server stop.

export const DEFAULT_WAIT_MS = 5000;

/**
 * @typedef {{
 *   stop: (runId: string) => Promise<any>,
 *   lookupActive?: () => Promise<string | null>,
 *   abort: () => void,
 *   waitMs?: number,
 *   setTimer?: (fn: () => void, ms: number) => any,
 *   clearTimer?: (handle: any) => void,
 * }} StopperOptions
 */

export class RunStopper {
  /** @param {StopperOptions} options */
  constructor(options) {
    this.options = options;
    /** @type {string | null} */
    this.runId = null;
    this.wanted = false;
    this.sent = false;
    this.timer = null;
  }

  /** The run id as soon as the page learns it; sends a stop that was waiting for it. */
  setRunId(id) {
    if (!id || this.runId) return null;
    this.runId = String(id);
    if (this.wanted && !this.sent) return this.send();
    return null;
  }

  /**
   * The user pressed Stop. Resolves to what happened:
   * "stopping" (the server was asked), "finished" (no run was active any more),
   * "waiting" (the id is not known yet; the stop goes out once it is),
   * "aborted" (the stop call failed, so only the stream was cut).
   */
  async request() {
    if (this.wanted) return this.sent ? "stopping" : "waiting";
    this.wanted = true;
    if (!this.runId && this.options.lookupActive) {
      let active = null;
      try {
        active = await this.options.lookupActive();
      } catch {
        active = null;
      }
      if (active && !this.runId) this.runId = String(active);
    }
    if (this.runId) return this.send();
    const setTimer = this.options.setTimer || setTimeout;
    // The request may never have reached the server: then nothing will name
    // a run, and cutting the stream is all that is left to do.
    this.timer = setTimer(() => {
      this.timer = null;
      if (!this.sent) this.options.abort();
    }, this.options.waitMs ?? DEFAULT_WAIT_MS);
    return "waiting";
  }

  async send() {
    this.sent = true;
    this.dispose();
    try {
      const answer = await this.options.stop(/** @type {string} */ (this.runId));
      // {stopped: false}: the run had already ended; its stream ends by itself.
      return answer && answer.stopped === false ? "finished" : "stopping";
    } catch {
      this.options.abort();
      return "aborted";
    }
  }

  /** Forget the fallback timer (the run ended). */
  dispose() {
    if (this.timer === null) return;
    (this.options.clearTimer || clearTimeout)(this.timer);
    this.timer = null;
  }
}

/**
 * The active run id in a runs list answer ({runs, active}), or null.
 * @param {unknown} payload
 */
export function activeRunIdFrom(payload) {
  if (!payload || typeof payload !== "object") return null;
  const active = /** @type {any} */ (payload).active;
  return typeof active === "string" && /^[A-Za-z0-9_-]{1,80}$/.test(active) ? active : null;
}
