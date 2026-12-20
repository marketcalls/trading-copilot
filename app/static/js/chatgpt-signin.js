// Sign in with ChatGPT on the Settings page. Plain JavaScript, no build step.
//
// The server builds and checks the authorize URL; this file checks it again
// before window.open, so nothing but OpenAI's authorize page (with PKCE S256,
// the plan scope and a single 127.0.0.1 callback) is ever opened. Under the
// test-only issuer override the panel names a 127.0.0.1 origin instead.
// The URL is kept in memory only, for the "open again" button.
(function () {
  "use strict";

  var PRODUCTION_ORIGIN = "https://auth.openai.com";
  var AUTHORIZE_PATH = "/api/accounts/authorize";
  var DIRECT_SCOPE = "chatgpt.tokens.use.direct";
  var lastUrl = null;

  function panel() {
    return document.querySelector("[data-chatgpt-panel]");
  }

  function allowedOrigin() {
    var element = panel();
    var test = element ? element.getAttribute("data-test-issuer") : null;
    if (test && /^http:\/\/127\.0\.0\.1:\d{1,5}$/.test(test)) {
      return test;
    }
    return PRODUCTION_ORIGIN;
  }

  function single(params, name) {
    var values = params.getAll(name);
    return values.length === 1 ? values[0] : null;
  }

  function isLoopbackCallback(value) {
    if (!value) {
      return false;
    }
    var url;
    try {
      url = new URL(value);
    } catch (error) {
      return false;
    }
    return (
      url.protocol === "http:" &&
      url.hostname === "127.0.0.1" &&
      url.port !== "" &&
      url.pathname === "/auth/callback" &&
      url.search === "" &&
      !url.username &&
      !url.password
    );
  }

  // The authorize URL, or null when it is anything else.
  function validAuthorizeUrl(value) {
    if (typeof value !== "string") {
      return null;
    }
    var url;
    try {
      url = new URL(value);
    } catch (error) {
      return null;
    }
    if (url.origin !== allowedOrigin() || url.pathname !== AUTHORIZE_PATH) {
      return null;
    }
    if (url.username || url.password || url.hash) {
      return null;
    }
    var params = url.searchParams;
    if (single(params, "code_challenge_method") !== "S256" || !single(params, "code_challenge")) {
      return null;
    }
    var scope = single(params, "scope") || "";
    if (scope.split(" ").indexOf(DIRECT_SCOPE) === -1) {
      return null;
    }
    if (!single(params, "state") || !single(params, "nonce")) {
      return null;
    }
    if (!isLoopbackCallback(single(params, "redirect_uri"))) {
      return null;
    }
    return url.href;
  }

  function showError(message) {
    var element = document.querySelector("[data-chatgpt-error]");
    if (!element) {
      return;
    }
    element.textContent = message || "";
    element.hidden = !message;
  }

  function refreshPanel() {
    if (window.htmx && panel()) {
      window.htmx.ajax("GET", "/settings/chatgpt/status", {
        target: "#chatgpt-panel",
        swap: "outerHTML",
      });
    }
  }

  function openPage(url) {
    // noopener and noreferrer: the OpenAI tab gets no handle on this page and
    // no Referer from it.
    window.open(url, "_blank", "noopener,noreferrer");
  }

  function startSignIn(button) {
    showError("");
    button.disabled = true;
    window.copilot
      .fetch("/settings/chatgpt/login", {
        method: "POST",
        headers: { Accept: "application/json" },
      })
      .then(function (response) {
        return response
          .json()
          .catch(function () {
            return {};
          })
          .then(function (body) {
            return { ok: response.ok, body: body };
          });
      })
      .then(function (result) {
        if (!result.ok) {
          var sentence = result.body && typeof result.body.error === "string" ? result.body.error : "";
          showError(sentence || "The ChatGPT sign-in could not start. Try again.");
          button.disabled = false;
          return;
        }
        var url = validAuthorizeUrl(result.body.authorize_url);
        if (!url) {
          showError("The app did not get a valid OpenAI sign-in page back, so nothing was opened. Try again.");
          window.copilot.fetch("/settings/chatgpt/cancel", {
            method: "POST",
            headers: { Accept: "application/json" },
          });
          button.disabled = false;
          return;
        }
        lastUrl = url;
        openPage(url);
        refreshPanel();
      })
      .catch(function () {
        showError("The app could not be reached. Check that it is still running and try again.");
        button.disabled = false;
      });
  }

  document.addEventListener("click", function (event) {
    var target = event.target;
    if (!(target instanceof Element)) {
      return;
    }
    var start = target.closest("[data-chatgpt-signin]");
    if (start) {
      event.preventDefault();
      startSignIn(start);
      return;
    }
    if (target.closest("[data-chatgpt-reopen]")) {
      event.preventDefault();
      var url = validAuthorizeUrl(lastUrl);
      if (url) {
        openPage(url);
      } else {
        showError("The sign-in page address is no longer available. Use Start over.");
      }
    }
  });
})();
