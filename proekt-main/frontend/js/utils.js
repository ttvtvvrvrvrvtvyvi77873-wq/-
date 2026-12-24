/**
 * Общие утилиты фронтенда (`frontend/js/utils.js`).
 */
(function (global) {
  "use strict";

  global.FaceAccessUtils = {
    formatDateRu: function (iso) {
      if (!iso) return "—";
      const parts = String(iso).slice(0, 10).split("-");
      return parts.length === 3 ? parts[2] + "." + parts[1] + "." + parts[0] : iso;
    },
    debounce: function (fn, ms) {
      let timer = null;
      return function () {
        const ctx = this;
        const args = arguments;
        clearTimeout(timer);
        timer = setTimeout(function () {
          fn.apply(ctx, args);
        }, ms || 250);
      };
    },
  };
})(window);
