// Trading Copilot page helpers. Plain JavaScript, no build step.
//
// - Keeps the "system" theme in sync with the OS setting.
// - Adds the CSRF token to every HTMX request (belt and braces next to the
//   hx-headers attribute on <body>) and exposes copilot.fetch for scripts.
// - Dismissable flash messages.
(function () {
  "use strict";

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") : "";
  }

  // Theme: follow OS changes only while the preference is "system".
  var root = document.documentElement;
  if (window.matchMedia) {
    var query = window.matchMedia("(prefers-color-scheme: dark)");
    var onChange = function () {
      if ((root.getAttribute("data-theme") || "system") === "system") {
        root.classList.toggle("dark", query.matches);
      }
    };
    if (query.addEventListener) {
      query.addEventListener("change", onChange);
    }
  }

  // HTMX: send the CSRF header on unsafe methods.
  document.addEventListener("htmx:configRequest", function (event) {
    var verb = (event.detail.verb || "get").toUpperCase();
    if (verb !== "GET" && verb !== "HEAD") {
      event.detail.headers["X-CSRF-Token"] = csrfToken();
    }
  });

  // Flash dismiss buttons, including ones swapped in by HTMX later.
  document.addEventListener("click", function (event) {
    var target = event.target;
    if (target instanceof Element && target.matches("[data-dismiss]")) {
      var flash = target.closest("[data-flash]");
      if (flash) {
        flash.remove();
      }
    }
  });

  // A link such as /settings?tab=models#openai-key-panel names a card that
  // HTMX loads after the page: scroll to it once it is swapped in.
  document.addEventListener("htmx:afterSettle", function () {
    var hash = window.location.hash;
    if (!hash || hash.length < 2 || root.getAttribute("data-scrolled-to") === hash) {
      return;
    }
    var target = document.getElementById(decodeURIComponent(hash.slice(1)));
    if (target) {
      root.setAttribute("data-scrolled-to", hash);
      target.scrollIntoView({ block: "start" });
    }
  });

  // fetch wrapper for page scripts: same-origin credentials and CSRF header.
  function copilotFetch(url, options) {
    var opts = Object.assign({ credentials: "same-origin" }, options || {});
    var method = (opts.method || "GET").toUpperCase();
    var headers = new Headers(opts.headers || {});
    if (method !== "GET" && method !== "HEAD") {
      headers.set("X-CSRF-Token", csrfToken());
    }
    opts.headers = headers;
    return fetch(url, opts);
  }

  window.copilot = Object.freeze({ csrfToken: csrfToken, fetch: copilotFetch });
})();
