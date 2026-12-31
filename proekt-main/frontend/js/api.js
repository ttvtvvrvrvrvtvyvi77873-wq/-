/**
 * Единый API-клиент для веб-портала Data Plane (`frontend/js/api.js`, v5.0).
 * =========================================================================
 * Поддерживает:
 * - Авторизацию Bearer и кэширование динамической роли RBAC
 * - Подачу заявки на доступ (`requestAccess`) для подтверждения в локальном Cerberus.exe
 * - Персональную сводку опозданий (`getMyAttendance`) для сотрудников и персонала
 * - Безопасное скачивание отчётов и обработку 401/403 (Control Plane Only)
 */

(function (global) {
  "use strict";

  const API_BASE = (global.FACEACCESS_API_BASE || "").replace(/\/$/, "");
  const TOKEN_KEY = "cerberus_session_token";
  const USER_OBJ_KEY = "fa-user-obj";

  // Сессионный токен хранится только в HttpOnly cookie. Удаляем токены,
  // оставшиеся в Web Storage после обновления со старой версии клиента.
  function getToken() {
    try {
      global.sessionStorage.removeItem(TOKEN_KEY);
      global.localStorage.removeItem(TOKEN_KEY);
    } catch (_) {}
    return "";
  }

  function getCachedUser() {
    try {
      const raw = global.sessionStorage.getItem(USER_OBJ_KEY) || global.localStorage.getItem(USER_OBJ_KEY);
      return raw ? JSON.parse(raw) : null;
    } catch (_) {
      return null;
    }
  }

  function setCachedUser(user, remember) {
    if (user) {
      const str = JSON.stringify(user);
      global.sessionStorage.setItem(USER_OBJ_KEY, str);
      if (remember) {
        global.localStorage.setItem(USER_OBJ_KEY, str);
      } else {
        global.localStorage.removeItem(USER_OBJ_KEY);
      }
      if (user.email) global.localStorage.setItem("fa-user", user.email);
      if (global.CerberusNav && typeof global.CerberusNav.render === "function") {
        global.CerberusNav.render(user);
      }
    } else {
      global.sessionStorage.removeItem(USER_OBJ_KEY);
      global.localStorage.removeItem(USER_OBJ_KEY);
    }
  }

  function setToken(_token, remember, userObj) {
    try {
      global.sessionStorage.removeItem(TOKEN_KEY);
      global.localStorage.removeItem(TOKEN_KEY);
    } catch (_) {}
    if (userObj && typeof userObj === "object") {
      global.localStorage.setItem("fa-auth", "true");
      global.localStorage.setItem("fa-remember", remember ? "true" : "false");
      setCachedUser(userObj, Boolean(remember));
      return;
    }
    global.localStorage.removeItem("fa-auth");
    global.localStorage.removeItem("fa-user");
    global.localStorage.removeItem("fa-remember");
    setCachedUser(null, false);
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function notify(message, type) {
    if (typeof global.showToast === "function") {
      global.showToast(message, type || "info");
    } else {
      console.log("[" + (type || "info") + "]", message);
    }
  }

  const PUBLIC_AUTH_PATHS = new Set([
    "/api/auth/login",
    "/api/auth/request-access",
    "/api/auth/status",
  ]);

  function redirectAfterKick(reason) {
    setToken("");
    if (reason) {
      try {
        global.sessionStorage.setItem("fa-kick-reason", reason);
      } catch (_) {}
    }
    if (!global.location.pathname.endsWith("login.html")) {
      const qs = reason ? "?reason=" + encodeURIComponent(reason) : "";
      global.location.replace("login.html" + qs);
    }
  }

  async function apiRequest(path, options) {
    const opts = Object.assign({ method: "GET", headers: {}, credentials: "same-origin" }, options || {});
    // Браузер автоматически прикладывает HttpOnly cookie; JS не читает токен.
    if (opts.body && !(opts.body instanceof FormData) && !opts.headers["Content-Type"]) {
      opts.headers["Content-Type"] = "application/json";
    }

    const res = await fetch(API_BASE + path, opts);
    const data = await res.json().catch(() => ({}));
    const cleanPath = String(path || "").split("?")[0];
    const isPublicAuth = PUBLIC_AUTH_PATHS.has(cleanPath);
    const isBlocked = Boolean(data.blocked || data.code === "account_blocked");
    const isPending = data.code === "account_pending";

    if (!isPublicAuth && (res.status === 401 || isBlocked)) {
      const reason = isBlocked ? "blocked" : isPending ? "pending" : "";
      redirectAfterKick(reason);
      const err = new Error(
        data.error || (isBlocked ? "Ваш аккаунт заблокирован администратором." : "Требуется вход в систему")
      );
      err.code = data.code || (isBlocked ? "account_blocked" : "unauthorized");
      err.status = res.status;
      throw err;
    }

    if (!res.ok) {
      const err = new Error(data.error || "Ошибка сервера (" + res.status + ")");
      err.code = data.code || "";
      err.status = res.status;
      throw err;
    }
    return data;
  }

  async function downloadFile(path, fallbackFilename) {
    const res = await fetch(API_BASE + path, {
      credentials: "same-origin",
    });
    if (res.status === 401) {
      const data = await res.json().catch(() => ({}));
      redirectAfterKick(data.blocked || data.code === "account_blocked" ? "blocked" : "");
      return;
    }
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.error || "Не удалось скачать файл (" + res.status + ")");
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = fallbackFilename || "export.csv";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  async function openPrintableReport(path) {
    const res = await fetch(API_BASE + path, {
      credentials: "same-origin",
    });
    if (!res.ok) throw new Error("Не удалось сформировать печатный отчёт");
    const htmlText = await res.text();
    const blob = new Blob([htmlText], { type: "text/html;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "cerberus_report.html";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  const CerberusAPI = {
    getToken,
    setToken,
    getCachedUser,
    setCachedUser,
    escapeHtml,
    notify,
    downloadFile,
    openPrintableReport,

    // --- 1. Авторизация, заявки на доступ и профиль ---
    getHealth: () => apiRequest("/api/health"),
    getArchitecture: () => apiRequest("/api/system/architecture"),
    getAuthStatus: () => apiRequest("/api/auth/status"),

    requestAccess: (payload) =>
      apiRequest("/api/auth/request-access", {
        method: "POST",
        body: JSON.stringify(payload),
      }),

    login: async (email, password, remember) => {
      const data = await apiRequest("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ email, password, remember: Boolean(remember) }),
      });
      setToken("", Boolean(remember), data.user);
      return data;
    },

    logout: async () => {
      try {
        await apiRequest("/api/auth/logout", { method: "POST" });
      } catch (_) {
      } finally {
        setToken("");
      }
    },

    me: async () => {
      const data = await apiRequest("/api/auth/me");
      if (data && data.user) {
        setCachedUser(data.user, global.localStorage.getItem("fa-remember") === "true");
      }
      return data;
    },
    updateProfile: (patch) => apiRequest("/api/profile", { method: "PUT", body: JSON.stringify(patch) }),
    changePassword: (oldPassword, newPassword) =>
      apiRequest("/api/auth/change-password", {
        method: "POST",
        body: JSON.stringify({ old_password: oldPassword, new_password: newPassword }),
      }),
    getProfileAudit: () => apiRequest("/api/profile/audit"),

    // --- 2. Персональный кабинет и дашборд ---
    getMyAttendance: () => apiRequest("/api/my-attendance"),
    getDashboard: () => apiRequest("/api/dashboard"),

    // --- 3. Камера и мульти-камера (Охранник) ---
    recognizeCanvas: (canvasElement, cameraId, withExtras, manual) => {
      const imageBase64 = canvasElement.toDataURL("image/jpeg", 0.92);
      return apiRequest("/api/camera/recognize", {
        method: "POST",
        body: JSON.stringify({
          image_base64: imageBase64,
          camera_id: cameraId || "0",
          with_extras: Boolean(withExtras),
          manual: Boolean(manual),
        }),
      });
    },
    getCameraLog: () => apiRequest("/api/camera/log"),
    getCameras: () => apiRequest("/api/cameras"),
    getCameraLiveState: (cameraId) => apiRequest("/api/camera/live-state?camera_id=" + encodeURIComponent(cameraId || "0")),
    startServerCamera: (cameraId) =>
      apiRequest("/api/camera/server-start", {
        method: "POST",
        body: JSON.stringify({ camera_id: cameraId || "" }),
      }),
    stopServerCamera: (cameraId) =>
      apiRequest("/api/camera/server-stop", {
        method: "POST",
        body: JSON.stringify({ camera_id: cameraId || "0" }),
      }),
    snapServerCamera: (cameraId, manual) =>
      apiRequest("/api/camera/server-snap", {
        method: "POST",
        body: JSON.stringify({ camera_id: cameraId || "", manual: manual !== false }),
      }),
    fetchCameraLiveFrameBlob: async (lastEtag, cameraId) => {
      const token = getToken();
      const headers = {};
      if (token) headers["Authorization"] = "Bearer " + token;
      if (lastEtag) headers["If-None-Match"] = lastEtag;
      const res = await fetch(API_BASE + "/api/camera/live-frame?camera_id=" + encodeURIComponent(cameraId || "0"), {
        headers,
        cache: "no-store",
      });
      if (res.status === 401) {
        const data = await res.json().catch(() => ({}));
        redirectAfterKick(data.blocked || data.code === "account_blocked" ? "blocked" : "");
        return null;
      }
      if (res.status === 304) {
        return { unchanged: true, etag: res.headers.get("ETag") || lastEtag || "", blob: null };
      }
      if (res.status === 204 || !res.ok) return null;
      const blob = await res.blob();
      return { unchanged: false, etag: res.headers.get("ETag") || "", blob };
    },
    fetchAuthorizedImageUrl: async (path) => {
      if (!path) return null;
      const token = getToken();
      const res = await fetch(API_BASE + path, {
        headers: token ? { Authorization: "Bearer " + token } : {},
      });
      if (!res.ok) return null;
      const blob = await res.blob();
      if (!blob || blob.size === 0) return null;
      return URL.createObjectURL(blob);
    },
    sendHeartbeat: (cameraId) =>
      apiRequest("/api/cameras/heartbeat", {
        method: "POST",
        body: JSON.stringify({ camera_id: cameraId || "0" }),
      }),
    getReidMap: () => apiRequest("/api/reid/map"),

    // --- 4. База людей (только чтение на веб-портале) ---
    getPeople: (params) => {
      const qs = new URLSearchParams(params || {}).toString();
      return apiRequest("/api/people" + (qs ? "?" + qs : ""));
    },

    // --- 5. Журнал посещений ---
    getAttendance: (params) => {
      const qs = new URLSearchParams(params || {}).toString();
      return apiRequest("/api/attendance" + (qs ? "?" + qs : ""));
    },
    markCheckout: (id) =>
      apiRequest("/api/attendance/" + id + "/checkout", { method: "POST" }),

    // --- 6. Аналитика и отчёты (Начальник) ---
    getAnalytics: () => apiRequest("/api/analytics"),
    getReports: () => apiRequest("/api/reports"),
    generateReport: (payload) =>
      apiRequest("/api/reports/generate", { method: "POST", body: JSON.stringify(payload) }),

    // --- 7. Уведомления ---
    getNotifications: (params) => {
      const qs = new URLSearchParams(params || {}).toString();
      return apiRequest("/api/notifications" + (qs ? "?" + qs : ""));
    },
    markAllNotificationsRead: () =>
      apiRequest("/api/notifications/read-all", { method: "POST" }),
    getNotificationTemplates: () => apiRequest("/api/notifications/templates"),

    // --- 7.5 Расписание групп и категорий ---
    getSchedules: () => apiRequest("/api/schedules"),
    saveSchedule: (payload) =>
      apiRequest("/api/schedules/save", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    resetSchedulePreset: (groupName, presetName) =>
      apiRequest("/api/schedules/reset", {
        method: "POST",
        body: JSON.stringify({ group_name: groupName, preset_name: presetName }),
      }),
    deleteSchedule: (groupName) =>
      apiRequest("/api/schedules/" + encodeURIComponent(groupName), {
        method: "DELETE",
      }),

    // --- 8. Справочная информация ---
    getSettings: () => apiRequest("/api/settings"),
    getSystemAbout: () => apiRequest("/api/system/about"),
    listPermissions: () => apiRequest("/api/permissions"),
    listRoles: () => apiRequest("/api/roles"),
    saveRole: (payload) =>
      apiRequest("/api/roles", { method: "POST", body: JSON.stringify(payload) }),
    deleteRole: (name) =>
      apiRequest("/api/roles/" + encodeURIComponent(name), { method: "DELETE" }),
  };

  global.CerberusAPI = CerberusAPI;
})(window);
