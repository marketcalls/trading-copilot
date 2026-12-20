// Applies the theme before first paint to avoid a light flash in dark mode.
// Loaded synchronously in <head>; kept tiny and free of dependencies.
(function () {
  "use strict";
  var root = document.documentElement;
  var pref = root.getAttribute("data-theme") || "system";
  var dark =
    pref === "dark" ||
    (pref === "system" && window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  root.classList.toggle("dark", dark);
})();
