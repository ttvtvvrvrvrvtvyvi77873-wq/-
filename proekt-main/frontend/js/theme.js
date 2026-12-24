/**
 * Инициализация светлой/тёмной темы (`frontend/js/theme.js`).
 */
(function (global) {
  "use strict";

  function applyStoredTheme() {
    let urlTheme = null;
    try {
      urlTheme = new URLSearchParams(global.location.search).get("theme");
    } catch (_) {}
    const saved = urlTheme || global.localStorage.getItem("fa-theme") || global.localStorage.getItem("theme") || "light";
    const mode = saved === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-bs-theme", mode);
    document.documentElement.setAttribute("data-theme", mode);
  }

  applyStoredTheme();
})(window);
