/**
 * Всплывающие уведомления (`frontend/js/notifications.js`).
 */
(function (global) {
  "use strict";

  function ensureStack() {
    let stack = document.getElementById("faToastStack");
    if (!stack) {
      stack = document.createElement("div");
      stack.id = "faToastStack";
      stack.className = "fa-toast-stack";
      document.body.appendChild(stack);
    }
    return stack;
  }

  global.showToast = function (message, type) {
    const stack = ensureStack();
    const kind = type || "info";
    const bgMap = {
      success: "text-bg-success",
      danger: "text-bg-danger",
      warning: "text-bg-warning",
      info: "text-bg-primary",
    };
    const el = document.createElement("div");
    el.className = "alert shadow-sm py-2 px-3 mb-0 d-flex align-items-center justify-content-between gap-2 border-0 " + (bgMap[kind] || "text-bg-dark");
    el.setAttribute("role", "alert");

    const text = document.createElement("span");
    text.className = "small fw-medium";
    text.textContent = String(message || "");
    el.appendChild(text);

    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "btn-close btn-close-white btn-sm";
    closeBtn.setAttribute("aria-label", "Закрыть");
    closeBtn.addEventListener("click", function () {
      el.remove();
    });
    el.appendChild(closeBtn);

    stack.appendChild(el);
    setTimeout(function () {
      el.remove();
    }, 4200);
  };
})(window);
