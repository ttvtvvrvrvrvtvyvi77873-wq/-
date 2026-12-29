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
    const mode = "dark";
    document.documentElement.setAttribute("data-bs-theme", mode);
    document.documentElement.setAttribute("data-theme", mode);
  }

  applyStoredTheme();
})(window);
