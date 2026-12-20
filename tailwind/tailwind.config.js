/** Tailwind config for Trading Copilot (standalone CLI, v3). */
module.exports = {
  // Paths are relative to this file, not the shell's working directory.
  content: {
    relative: true,
    files: [
      "../app/templates/**/*.html",
      "../app/static/js/**/*.js",
      "../app/api/**/*.py",
    ],
  },
  // The shared component classes in input.css are always emitted, so a page
  // using them looks right even before the CSS is rebuilt.
  safelist: [
    {
      pattern:
        /^(page|page-header|page-title|page-subtitle|nav-link|nav-link-active|card|card-header|card-title|card-body|muted|label|help|input|select|textarea|input-error|field-error|checkbox|btn|btn-primary|btn-secondary|btn-danger|btn-ghost|btn-sm|table|num|badge|badge-neutral|badge-success|badge-warning|badge-error|badge-info|alert|alert-info|alert-success|alert-warning|alert-error|kv|spinner|htmx-indicator)$/,
    },
    // Chat panel and server-rendered chat block fragments (input.css).
    { pattern: /^chat-[a-z-]+$/ },
  ],
  // Dark mode follows the "dark" class on <html>, which app.js sets from the
  // theme preference (system, light or dark).
  darkMode: "class",
  theme: {
    extend: {
      fontFamily: {
        sans: [
          "Inter",
          "ui-sans-serif",
          "system-ui",
          "-apple-system",
          "Segoe UI",
          "Roboto",
          "Helvetica Neue",
          "Arial",
          "sans-serif",
        ],
        mono: ["JetBrains Mono", "ui-monospace", "SFMono-Regular", "Consolas", "monospace"],
      },
      colors: {
        // Neutral surface scale plus one accent; trading up/down colours are
        // kept separate so they never collide with UI state colours.
        accent: {
          50: "#eef4ff",
          100: "#d9e6ff",
          200: "#bcd3ff",
          300: "#8eb6ff",
          400: "#598dff",
          500: "#3366ff",
          600: "#1f4ff0",
          700: "#183ddc",
          800: "#1a34b2",
          900: "#1b318c",
        },
        up: { DEFAULT: "#16a34a", dark: "#22c55e" },
        down: { DEFAULT: "#dc2626", dark: "#f87171" },
      },
      fontSize: {
        "2xs": ["0.6875rem", { lineHeight: "1rem" }],
      },
    },
  },
  plugins: [],
};
