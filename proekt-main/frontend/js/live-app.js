/**
 * Главный контроллер живого фронтенда (`frontend/js/live-app.js`).
 * ================================================================
 *
 * Зачем нужен этот файл (простыми словами):
 * Полностью заменяет ВСЕ заглушки Ильи (`DEMO_ATTENDANCE`, `DEMO_PEOPLE`,
 * `DEMO_NOTIFICATIONS`, фейковые числа 156/142, демо-камеру и демо-графики)
 * на НАСТОЯЩИЕ данные из Flask-бэкенда и нейросети `face_recognizer`.
 *
 * Автоматически смотрит на `<body data-page="...">` и запускает нужный модуль:
 * - dashboard      (index.html)
 * - camera         (camera.html)
 * - attendance     (attendance.html)
 * - people         (people.html)
 * - analytics      (analytics.html)
 * - reports        (reports.html)
 * - notifications  (notifications.html)
 * - settings       (settings.html)
 * - profile        (profile.html)
 */

(function () {
  "use strict";

  const API = window.CerberusAPI;
  const esc = API.escapeHtml;
  const toast = API.notify;

  function initialsOf(fullName) {
    const parts = String(fullName || "?")
      .trim()
      .split(/\s+/)
      .filter(Boolean);
    if (parts.length === 0) return "?";
    return parts
      .slice(0, 2)
      .map((p) => p[0].toUpperCase())
      .join("");
  }

  function avatarColor(name) {
    const palette = ["#0d6efd", "#198754", "#6f42c1", "#d63384", "#fd7e14", "#20c997", "#0dcaf0"];
    let hash = 0;
    for (let i = 0; i < String(name).length; i++) {
      hash = (hash * 31 + String(name).charCodeAt(i)) >>> 0;
    }
    return palette[hash % palette.length];
  }

  function statusBadge(status) {
    const map = {
      "Присутствует": "bg-success",
      "Опоздал": "bg-warning text-dark",
      "Вышел": "bg-secondary",
      "Отсутствует": "bg-danger",
    };
    const cls = map[status] || "bg-info";
    return '<span class="badge ' + cls + '">' + esc(status) + "</span>";
  }

  function todayIso() {
    return new Date().toISOString().slice(0, 10);
  }

  function daysAgoIso(days) {
    const d = new Date();
    d.setDate(d.getDate() - days);
    return d.toISOString().slice(0, 10);
  }

  function setText(id, value) {
    const el = document.getElementById(id);
    if (el) el.textContent = String(value);
  }

  // Если на внутренней странице нет токена — отправляем на login.html
  function ensureAuthenticated() {
    const page = document.body.dataset.page;
    if (!page || page === "login") return true;
    if (!API.getCachedUser()) {
      window.location.href = "login.html";
      return false;
    }
    return true;
  }

  // =========================================================================
  // 0. ЕДИНЫЙ ПЕРЕКЛЮЧАТЕЛЬ ТЕМЫ (СВЕТЛАЯ / ТЁМНАЯ) + СИНХРОНИЗАЦИЯ С C++ APP
  // =========================================================================
  function initThemeControls() {
    function normalizeTheme(val) {
      return val === "dark" ? "dark" : "light";
    }

    function updateThemeButtons(mode) {
      const btn = document.getElementById("faLiveThemeToggle");
      if (!btn) return;
      if (mode === "dark") {
        btn.innerHTML = '<i class="bi bi-sun-fill text-warning me-1"></i><span>Светлая тема</span>';
        btn.setAttribute("aria-label", "Переключить на светлую тему");
      } else {
        btn.innerHTML = '<i class="bi bi-moon-stars-fill me-1"></i><span>Тёмная тема</span>';
        btn.setAttribute("aria-label", "Переключить на тёмную тему");
      }
    }

    function applyTheme(mode, syncBackend) {
      const normalized = normalizeTheme(mode);
      document.documentElement.setAttribute("data-bs-theme", normalized);
      document.documentElement.setAttribute("data-theme", normalized);
      try {
        localStorage.setItem("fa-theme", normalized);
        localStorage.setItem("theme", normalized);
      } catch (_) {}
      updateThemeButtons(normalized);
      if (syncBackend && API && API.getCachedUser && API.getCachedUser()) {
        // Тема хранится локально в браузере (настройки сервера меняются только в Cerberus.exe)
      }
    }

    // Приоритет: параметр ?theme=dark|light от C++ приложения -> localStorage -> light
    const urlTheme = new URLSearchParams(window.location.search).get("theme");
    const saved = urlTheme || localStorage.getItem("fa-theme") || localStorage.getItem("theme") || "light";
    applyTheme(saved, false);

    window.toggleTheme = function () {
      const cur = document.documentElement.getAttribute("data-bs-theme") === "dark" ? "dark" : "light";
      applyTheme(cur === "dark" ? "light" : "dark", true);
    };

    // Вставляем заметную кнопку переключения темы в шапку (#topbar) или как компактную кнопку сверху справа
    function mountToggleButton() {
      if (document.getElementById("faLiveThemeToggle")) {
        updateThemeButtons(document.documentElement.getAttribute("data-bs-theme"));
        return;
      }
      const btn = document.createElement("button");
      btn.type = "button";
      btn.id = "faLiveThemeToggle";
      btn.className = "btn btn-outline-secondary btn-sm d-inline-flex align-items-center text-nowrap";
      btn.addEventListener("click", window.toggleTheme);

      const topbar = document.getElementById("topbar");
      if (topbar) {
        const rightGroup = topbar.querySelector(".topbar-actions, .d-flex:last-child");
        if (rightGroup) {
          rightGroup.prepend(btn);
        } else {
          btn.classList.add("ms-auto");
          topbar.appendChild(btn);
        }
      } else {
        btn.className += " position-fixed top-0 end-0 m-3 shadow-sm";
        btn.style.zIndex = "1050";
        document.body.appendChild(btn);
      }
      updateThemeButtons(document.documentElement.getAttribute("data-bs-theme"));
    }

    // Даём main.js Ильи дорисовать #topbar, затем монтируем кнопку
    mountToggleButton();
    setTimeout(mountToggleButton, 120);
  }

  // =========================================================================
  // 1. ДАШБОРД (`index.html`)
  // =========================================================================
  async function initDashboardPage() {
    let weekChart = null;
    let pieChart = null;
    let monthChart = null;
    let cachedDash = null;

    function renderWeekChart(series) {
      const ctx = document.getElementById("attendanceChart");
      if (!ctx || typeof Chart === "undefined") return;
      if (weekChart) weekChart.destroy();
      weekChart = new Chart(ctx, {
        type: "bar",
        data: {
          labels: series.map((d) => d.label + " (" + d.date.slice(5) + ")"),
          datasets: [
            { label: "Вовремя", data: series.map((d) => d.present), backgroundColor: "#198754", borderRadius: 4 },
            { label: "Опоздания", data: series.map((d) => d.late), backgroundColor: "#ffc107", borderRadius: 4 },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          scales: { y: { beginAtZero: true, ticks: { precision: 0 } } },
        },
      });
    }

    function renderPieChart(pie) {
      const ctx = document.getElementById("statusPieChart");
      if (!ctx || typeof Chart === "undefined") return;
      if (pieChart) pieChart.destroy();
      pieChart = new Chart(ctx, {
        type: "doughnut",
        data: {
          labels: ["Присутствуют", "Опоздали", "Не пришли"],
          datasets: [
            {
              data: [pie.present || 0, pie.late || 0, pie.absent || 0],
              backgroundColor: ["#198754", "#ffc107", "#dc3545"],
            },
          ],
        },
        options: { responsive: true, maintainAspectRatio: false },
      });
    }

    function renderMonthChart(series) {
      const ctx = document.getElementById("monthTrendChart");
      if (!ctx || typeof Chart === "undefined") return;
      if (monthChart) monthChart.destroy();
      monthChart = new Chart(ctx, {
        type: "line",
        data: {
          labels: series.map((d) => d.label),
          datasets: [
            {
              label: "Всего проходов",
              data: series.map((d) => d.total),
              borderColor: "#0d6efd",
              backgroundColor: "rgba(13,110,253,0.12)",
              fill: true,
              tension: 0.3,
            },
            {
              label: "Опозданий",
              data: series.map((d) => d.late),
              borderColor: "#ffc107",
              tension: 0.3,
            },
          ],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          scales: { y: { beginAtZero: true, ticks: { precision: 0 } } },
        },
      });
    }

    function renderStaffOrEmployeeView(data) {
      const container = document.querySelector(".page-content");
      if (!container) return;
      const summary = data.my_summary || {};
      const role = data.role || "employee";
      const isLate = Boolean(summary.is_late_today);
      const notMarked = summary.today_status === "Не отмечен(а)";
      const badgeCls = notMarked ? "text-bg-secondary" : isLate ? "text-bg-warning" : "text-bg-success";
      const iconCls = notMarked ? "bi-dash-circle-fill text-secondary" : isLate ? "bi-exclamation-triangle-fill text-warning" : "bi-check-circle-fill text-success";
      const headline = notMarked ? "Сегодня проход ещё не зафиксирован" : isLate ? "Сегодня зафиксировано опоздание" : "Сегодня вы пришли вовремя";

      if (role === "staff") {
        container.innerHTML =
          '<div class="personal-status-card card shadow-sm mx-auto text-center" style="max-width:560px;">' +
          '<div class="mb-3"><i class="bi ' + iconCls + '" style="font-size:3.5rem;"></i></div>' +
          '<span class="badge ' + badgeCls + ' fs-6 px-3 py-2 mb-3">' + esc(summary.today_status || "Не отмечен(а)") + "</span>" +
          '<h2 class="h4 fw-bold mb-2">' + esc(headline) + "</h2>" +
          '<p class="text-muted mb-3">Сотрудник: <strong>' + esc(summary.person_name || "") + "</strong> · Дата: " + esc(summary.date || todayIso()) + "</p>" +
          '<div class="row g-2 mb-4">' +
          '<div class="col-6"><div class="p-3 rounded bg-body-tertiary"><div class="small text-muted">Время входа</div><div class="h4 mb-0">' + esc(summary.check_in_today || "—") + "</div></div></div>" +
          '<div class="col-6"><div class="p-3 rounded bg-body-tertiary"><div class="small text-muted">Время выхода</div><div class="h4 mb-0">' + esc(summary.check_out_today || "—") + "</div></div></div>" +
          "</div>" +
          '<div class="d-flex justify-content-center gap-2">' +
          '<a href="profile.html" class="btn btn-outline-primary btn-sm"><i class="bi bi-key me-1"></i>Сменить свой пароль</a>' +
          "</div></div>";
        return;
      }

      const history = summary.history || [];
      const rowsHtml = history.length
        ? history
            .map(
              (r) =>
                "<tr><td>" + esc(r.date) + "</td><td>" + esc(r.check_in) + "</td><td>" + esc(r.check_out || "—") + "</td><td>" + statusBadge(r.status) + "</td><td>" + esc(r.camera_id || "—") + "</td></tr>"
            )
            .join("")
        : '<tr><td colspan="5" class="text-center text-muted py-4">Личных записей о проходах пока нет.</td></tr>';

      container.innerHTML =
        '<div class="row g-3 mb-4">' +
        '<div class="col-md-4"><div class="card stat-card h-100"><div class="card-body"><div class="text-muted small">Статус сегодня</div><div class="h4 mb-1 mt-1"><span class="badge ' + badgeCls + '">' + esc(summary.today_status || "—") + '</span></div><small class="text-muted">Вход: ' + esc(summary.check_in_today || "—") + "</small></div></div></div>" +
        '<div class="col-md-4"><div class="card stat-card h-100"><div class="card-body"><div class="text-muted small">Приходов вовремя</div><div class="h3 mb-0 text-success">' + (summary.on_time_days ?? 0) + '</div><small class="text-muted">за последние 90 дней</small></div></div></div>' +
        '<div class="col-md-4"><div class="card stat-card h-100"><div class="card-body"><div class="text-muted small">Мои опоздания</div><div class="h3 mb-0 text-warning">' + (summary.late_days ?? 0) + '</div><small class="text-muted">всего отметок: ' + (summary.total_days ?? 0) + "</small></div></div></div>" +
        "</div>" +
        '<div class="card"><div class="card-header d-flex justify-content-between align-items-center"><span><i class="bi bi-clock-history me-2"></i>История моих проходов и опозданий (' + esc(summary.person_name || "") + ')</span><span class="badge text-bg-light border">Личный доступ (152-ФЗ)</span></div>' +
        '<div class="table-responsive"><table class="table table-hover mb-0"><thead class="table-light"><tr><th>Дата</th><th>Вход</th><th>Выход</th><th>Статус</th><th>Камера</th></tr></thead><tbody>' +
        rowsHtml +
        "</tbody></table></div></div>";
    }

    async function loadDashboard() {
      const data = await API.getDashboard();
      if (data.mode === "self") {
        renderStaffOrEmployeeView(data);
        return;
      }
      cachedDash = data;
      const k = data.kpi || {};

      setText("kpiTotalPeople", k.total_people ?? 0);
      setText("kpiCameToday", k.came_today ?? 0);
      setText("kpiCameSub", "из " + (k.total_people ?? 0) + " активных (" + (k.attendance_pct ?? 0) + "%)");
      setText("kpiLateToday", k.late_today ?? 0);
      setText("kpiAbsentToday", k.absent_today ?? 0);
      setText("kpiAvgTime", k.avg_check_in || "—");
      setText("kpiInBuilding", k.in_building ?? 0);
      setText("kpiUpdatedText", "обновлено в " + new Date().toLocaleTimeString("ru-RU").slice(0, 5));

      renderWeekChart(data.weekly_series || []);
      renderPieChart(data.status_pie || {});
      renderMonthChart(data.monthly_series || []);

      // Топ-5 «жаворонков»
      const birdsEl = document.getElementById("earlyBirdsList");
      if (birdsEl) {
        const birds = data.early_birds || [];
        if (birds.length === 0) {
          birdsEl.innerHTML =
            '<div class="list-group-item text-center text-muted py-4 small">Сегодня ещё никто не отмечен. Откройте «Камера» и пройдите распознавание.</div>';
        } else {
          birdsEl.innerHTML = birds
            .map(
              (b, idx) =>
                '<div class="list-group-item d-flex align-items-center gap-2">' +
                '<span class="badge ' + (idx === 0 ? "bg-warning text-dark" : "bg-secondary") + '">' + (idx + 1) + "</span>" +
                '<span class="avatar avatar-sm" style="background:' + avatarColor(b.name) + '">' + esc(initialsOf(b.name)) + "</span>" +
                '<div class="flex-grow-1"><div class="fw-semibold">' + esc(b.name) + '</div><small class="text-muted">' + esc(b.group || "—") + "</small></div>" +
                '<div class="text-end"><div class="fw-semibold">' + esc(b.check_in) + "</div>" + statusBadge(b.status) + "</div>" +
                "</div>"
            )
            .join("");
        }
      }

      // Тепловая карта пиковых часов
      const heatEl = document.getElementById("heatmap");
      if (heatEl) {
        const peaks = data.peak_hours || [];
        const maxCnt = Math.max(1, ...peaks.map((p) => p.count));
        heatEl.innerHTML =
          '<div class="row g-2">' +
          peaks
            .map((p) => {
              const alpha = (0.12 + (p.count / maxCnt) * 0.78).toFixed(2);
              const textCls = p.count / maxCnt > 0.5 ? "text-white" : "text-dark";
              return (
                '<div class="col"><div class="p-3 rounded text-center ' + textCls + '" style="background:rgba(13,110,253,' + alpha + ')">' +
                '<div class="small fw-semibold">' + esc(p.hour) + "</div>" +
                '<div class="h5 mb-0">' + p.count + "</div></div></div>"
              );
            })
            .join("") +
          "</div>";
      }

      // Таблица посещений сегодня
      const tbody = document.getElementById("attendanceTableBody");
      if (tbody) {
        const rows = data.today_attendance || [];
        if (rows.length === 0) {
          tbody.innerHTML =
            '<tr><td colspan="7" class="text-center text-muted py-4">За сегодня посещений пока нет. Добавьте людей на странице «Люди» и включите «Камеру».</td></tr>';
        } else {
          tbody.innerHTML = rows
            .map(
              (r) =>
                "<tr>" +
                '<td><span class="avatar avatar-sm" style="background:' + avatarColor(r.name) + '">' + esc(initialsOf(r.name)) + "</span></td>" +
                '<td class="fw-semibold">' + esc(r.name) + "</td>" +
                '<td class="text-muted">' + esc(r.group || "—") + "</td>" +
                "<td>" + esc(r.check_in) + "</td>" +
                "<td>" + esc(r.check_out || "—") + "</td>" +
                "<td>" + statusBadge(r.status) + "</td>" +
                '<td>' +
                (r.check_out === "—" || !r.check_out
                  ? '<button class="btn btn-sm btn-outline-secondary btn-checkout" data-id="' + r.id + '"><i class="bi bi-box-arrow-right me-1"></i>Выход</button>'
                  : '<span class="text-muted small">Завершено</span>') +
                "</td></tr>"
            )
            .join("");

          tbody.querySelectorAll(".btn-checkout").forEach((btn) => {
            btn.addEventListener("click", async () => {
              await API.markCheckout(Number(btn.dataset.id));
              toast("Выход отмечен", "success");
              loadDashboard();
            });
          });
        }
      }
    }

    const btnCurr = document.getElementById("btnCurrentWeek");
    const btnPrev = document.getElementById("btnPrevWeek");
    if (btnCurr && btnPrev) {
      btnCurr.addEventListener("click", () => {
        btnCurr.classList.add("active");
        btnPrev.classList.remove("active");
        if (cachedDash) renderWeekChart(cachedDash.weekly_series || []);
      });
      btnPrev.addEventListener("click", () => {
        btnPrev.classList.add("active");
        btnCurr.classList.remove("active");
        if (cachedDash) renderWeekChart(cachedDash.prev_weekly_series || []);
      });
    }

    const btnPrint = document.getElementById("btnPrintDash");
    if (btnPrint) btnPrint.addEventListener("click", () => window.print());

    const btnExcel = document.getElementById("btnDashExcel");
    if (btnExcel) {
      btnExcel.addEventListener("click", () =>
        API.downloadFile("/api/attendance/export?format=excel&date=" + todayIso(), "attendance_today_excel.csv")
      );
    }
    const btnPdf = document.getElementById("btnDashPdf");
    if (btnPdf) {
      btnPdf.addEventListener("click", () =>
        API.openPrintableReport("/api/attendance/export?format=pdf&date=" + todayIso())
      );
    }

    await loadDashboard();
  }

  // =========================================================================
  // 2. ЖИВАЯ КАМЕРА И РАСПОЗНАВАНИЕ (`camera.html`)
  // =========================================================================
  async function initCameraPage() {
    const video = document.getElementById("cameraVideo");
    const streamImg = document.getElementById("cameraStreamImg");
    const overlay = document.getElementById("cameraOverlay");
    const placeholder = document.getElementById("cameraPlaceholder");
    const placeholderTitle = document.getElementById("cameraPlaceholderTitle");
    const placeholderSub = document.getElementById("cameraPlaceholderSub");
    const btnStart = document.getElementById("btnStartCamera");
    const btnStop = document.getElementById("btnStopCamera");
    const btnSnap = document.getElementById("btnSnapshot");
    const btnSound = document.getElementById("btnSound");
    const camIdSelect = document.getElementById("cameraIdSelect");
    const resSelect = document.getElementById("cameraResolutionSelect");
    const logEl = document.getElementById("recognitionLog");
    const statusEl = document.getElementById("cameraStatus");
    const voiceGreetingToggle = document.getElementById("voiceGreetingToggle");
    const voiceGoodbyeToggle = document.getElementById("voiceGoodbyeToggle");

    let stream = null;
    let streamMode = "idle"; // "idle" | "desktop_app" | "server_opencv" | "browser"
    let loopTimer = null;
    let frameTimer = null;
    let syncTimer = null;
    let inFlight = false;
    let frameBusy = false;
    let soundOn = true;
    let lastBlobUrl = "";
    let lastFrameEtag = "";
    let currentCameraLabel = "";
    let currentCameraId = "0";
    let fpsCounterFrames = 0;
    let fpsCounterStart = performance.now();
    let currentFps = 0;
    let currentResLabel = "HD";
    let lastLoggedMatchKey = "";
    let userStoppedManually = false;
    const voicePresence = new Map();
    const logThumbUrls = new Map();

    function speakEvent(phrase, enabled) {
      if (!enabled || !("speechSynthesis" in window)) return;
      try {
        const utterance = new SpeechSynthesisUtterance(phrase);
        utterance.lang = "ru-RU";
        utterance.rate = 0.96;
        const russianVoice = window.speechSynthesis.getVoices().find((voice) => voice.lang.toLowerCase().startsWith("ru"));
        if (russianVoice) utterance.voice = russianVoice;
        window.speechSynthesis.speak(utterance);
      } catch (_) {}
    }

    function processVoicePresence(card) {
      const now = Date.now();
      if (card && card.matched && card.name) {
        const name = String(card.name).trim();
        const previous = voicePresence.get(name);
        voicePresence.set(name, now);
        if (!previous && voiceGreetingToggle && voiceGreetingToggle.checked) {
          speakEvent("Здравствуйте, " + name, true);
        }
      }
      for (const [name, lastSeen] of voicePresence.entries()) {
        if (now - lastSeen >= 8000) {
          voicePresence.delete(name);
          if (voiceGoodbyeToggle && voiceGoodbyeToggle.checked) {
            speakEvent("До свидания, " + name, true);
          }
        }
      }
    }

    if (voiceGreetingToggle) {
      voiceGreetingToggle.checked = localStorage.getItem("cerberus.voice.greeting") === "1";
      voiceGreetingToggle.addEventListener("change", () => {
        localStorage.setItem("cerberus.voice.greeting", voiceGreetingToggle.checked ? "1" : "0");
      });
    }
    if (voiceGoodbyeToggle) {
      voiceGoodbyeToggle.checked = localStorage.getItem("cerberus.voice.goodbye") === "1";
      voiceGoodbyeToggle.addEventListener("change", () => {
        localStorage.setItem("cerberus.voice.goodbye", voiceGoodbyeToggle.checked ? "1" : "0");
      });
    }
    const captureCanvas = document.createElement("canvas");

    function revokeFrameUrl() {
      if (lastBlobUrl) {
        URL.revokeObjectURL(lastBlobUrl);
        lastBlobUrl = "";
      }
    }

    function playBeep(ok) {
      if (!soundOn) return;
      try {
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.value = ok ? 880 : 320;
        gain.gain.value = 0.06;
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start();
        osc.stop(ctx.currentTime + 0.12);
      } catch (_) {}
    }

    function drawBoxOnOverlay(card) {
      if (!overlay || !video || !video.videoWidth) return;
      overlay.width = video.videoWidth;
      overlay.height = video.videoHeight;
      const ctx = overlay.getContext("2d");
      ctx.clearRect(0, 0, overlay.width, overlay.height);
      const box = card && card.box;
      if (!box) return;

      const matched = Boolean(card.matched);
      ctx.strokeStyle = matched ? "#198754" : "#dc3545";
      ctx.lineWidth = 3;
      ctx.strokeRect(box.x, box.y, box.w, box.h);

      const label = matched
        ? (card.name || "Узнан") + " (" + Math.round((card.confidence || 0) * 100) + "%)" +
          (card.emotion && card.emotion.dominant_emotion ? " · " + card.emotion.dominant_emotion : "")
        : "Неизвестное лицо";
      ctx.font = "bold 16px system-ui, sans-serif";
      const tw = ctx.measureText(label).width + 14;
      ctx.fillStyle = matched ? "rgba(25,135,84,0.9)" : "rgba(220,53,69,0.9)";
      ctx.fillRect(box.x, Math.max(0, box.y - 28), tw, 26);
      ctx.fillStyle = "#ffffff";
      ctx.fillText(label, box.x + 7, Math.max(18, box.y - 9));
    }

    function renderCameraLog(events) {
      if (!logEl) return;
      if (!events || events.length === 0) {
        logEl.innerHTML =
          '<div class="list-group-item text-muted text-center py-4"><i class="bi bi-camera-video display-6"></i><p class="mt-2 mb-0">События распознавания из Cerberus.exe и сервера появятся здесь автоматически.</p></div>';
        return;
      }
      logEl.innerHTML = events
        .map((ev, idx) => {
          const matched = Boolean(ev.matched);
          const conf = Math.round((ev.confidence || 0) * 100);
          const emo = ev.emotion && ev.emotion.dominant_emotion ? " · эмоция: " + ev.emotion.dominant_emotion : "";
          const badge = matched
            ? '<span class="badge bg-success">' + (conf > 0 ? conf + "%" : esc(ev.status || "Узнан")) + "</span>"
            : '<span class="badge ' + (ev.status === "snapshot_saved" ? "bg-primary" : "bg-danger") + '">' + esc(ev.status === "snapshot_saved" ? "Снимок" : ev.status || "Неизвестный") + "</span>";
          const timeNote = ev.time ? " · " + ev.time : "";
          const thumbHtml = ev.snapshot_url
            ? '<img class="rounded me-2 flex-shrink-0 cam-log-thumb" data-snap-url="' +
              esc(ev.snapshot_url) +
              '" id="camLogThumb_' +
              idx +
              '" alt="Снимок" style="width:42px;height:42px;object-fit:cover;display:none;">'
            : "";
          return (
            '<div class="list-group-item">' +
            '<div class="d-flex align-items-center">' +
            thumbHtml +
            '<div class="flex-grow-1 min-w-0">' +
            '<div class="d-flex justify-content-between align-items-center gap-2">' +
            '<span class="fw-semibold text-truncate">' + esc(matched ? ev.name : (ev.name || "Неизвестное лицо")) + "</span>" +
            badge +
            "</div>" +
            '<div class="small text-muted mt-1">Камера: ' + esc(ev.camera_id || "Cerberus") + esc(emo) +
            (ev.latency_ms ? " · " + Math.round(ev.latency_ms) + " мс" : "") + esc(timeNote) + "</div>" +
            "</div></div></div>"
          );
        })
        .join("");

      logEl.querySelectorAll("img.cam-log-thumb[data-snap-url]").forEach((imgEl) => {
        const snapUrl = imgEl.getAttribute("data-snap-url");
        if (!snapUrl) return;
        const cached = logThumbUrls.get(snapUrl);
        if (cached) {
          imgEl.src = cached;
          imgEl.style.display = "block";
          return;
        }
        API.fetchAuthorizedImageUrl(snapUrl)
          .then((objUrl) => {
            if (!objUrl) return;
            logThumbUrls.set(snapUrl, objUrl);
            imgEl.src = objUrl;
            imgEl.style.display = "block";
          })
          .catch(() => {});
      });
    }

    function populateCameraSelect(configuredCameras) {
      if (!camIdSelect) return;
      const cams = Array.isArray(configuredCameras) ? configuredCameras : [];
      const prevVal = camIdSelect.value;
      const options = [];
      if (cams.length > 0) {
        cams.forEach((c) => {
          const val = String(c.id != null ? c.id : c.name || "0");
          const label =
            (c.name || "Камера") +
            (c.zone ? " (" + c.zone + ")" : "") +
            (c.source != null && c.source !== "" ? " [" + c.source + "]" : "");
          options.push({ val, label });
        });
      } else {
        options.push({ val: "0", label: "Камера #0 (Главный вход)" });
      }

      const sig = options.map((o) => o.val + ":" + o.label).join("|");
      if (camIdSelect.dataset.sig === sig) return;
      camIdSelect.dataset.sig = sig;
      camIdSelect.innerHTML = "";
      options.forEach((o) => {
        const opt = document.createElement("option");
        opt.value = o.val;
        opt.textContent = o.label;
        camIdSelect.appendChild(opt);
      });
      if (prevVal && options.some((o) => o.val === prevVal)) {
        camIdSelect.value = prevVal;
      }
    }

    async function loadCameraStatsAndLog() {
      try {
        const [settingsData, aboutData, logData, camsData] = await Promise.all([
          API.getSettings(),
          API.getSystemAbout(),
          API.getCameraLog(),
          API.getCameras(),
        ]);
        const thr = settingsData.settings && settingsData.settings.recognition && settingsData.settings.recognition.threshold_pct;
        setText("camThreshold", (thr || 85) + "%");
        setText("camAccuracy", aboutData.avg_confidence_pct ? aboutData.avg_confidence_pct + "%" : "—");
        renderCameraLog(logData.events || []);
        populateCameraSelect(camsData && camsData.configured_cameras);
      } catch (err) {
        // Не мешаем работе, если временный сетевой сбой
        console.warn("Camera stats load:", err && err.message);
      }
    }

    function applyLiveStateMetrics(state) {
      if (!state) return;
      if (Array.isArray(state.configured_cameras)) {
        populateCameraSelect(state.configured_cameras);
      }
      if (typeof state.faces === "number") {
        setText("faceCount", state.faces);
      }
      if (state.matched_name) {
        const confTxt = state.confidence_pct ? " (" + state.confidence_pct + "%)" : "";
        const actTxt = state.matched_action ? state.matched_action + ": " : "";
        setText("lastEvent", actTxt + state.matched_name + confTxt);
        const matchKey = state.matched_name + "|" + state.matched_action;
        if (matchKey !== lastLoggedMatchKey) {
          lastLoggedMatchKey = matchKey;
          playBeep(true);
          API.getCameraLog().then((d) => renderCameraLog((d && d.events) || [])).catch(() => {});
        }
      }
    }

    function updateServerStatusBadge() {
      if (!statusEl || (streamMode !== "desktop_app" && streamMode !== "server_opencv")) return;
      const lbl = currentCameraLabel || (streamMode === "desktop_app" ? "Cerberus.exe" : "Серверная камера");
      const fpsTxt = currentFps > 0 ? " · " + currentResLabel + " · " + currentFps + " FPS" : "";
      const badgeText =
        streamMode === "desktop_app"
          ? "Синхронизировано с Cerberus.exe (" + esc(lbl) + ")" + esc(fpsTxt)
          : "Серверный поток активен (" + esc(lbl) + ")" + esc(fpsTxt);
      statusEl.innerHTML = '<span class="live-dot me-2"></span><span class="text-success fw-semibold">' + badgeText + "</span>";
    }

    function scheduleNextLiveFrame(delayMs) {
      if (frameTimer) {
        clearTimeout(frameTimer);
        frameTimer = null;
      }
      if (streamMode !== "desktop_app" && streamMode !== "server_opencv") return;
      frameTimer = setTimeout(pullLiveFrameOnce, delayMs);
    }

    async function pullLiveFrameOnce() {
      if (frameBusy || (streamMode !== "desktop_app" && streamMode !== "server_opencv")) return;
      frameBusy = true;
      let nextDelay = 30;
      try {
        const res = await API.fetchCameraLiveFrameBlob(lastFrameEtag, currentCameraId);
        if (res && res.unchanged) {
          nextDelay = 28;
        } else if (res && res.blob && res.blob.size > 0 && streamImg) {
          lastFrameEtag = res.etag || "";
          const url = URL.createObjectURL(res.blob);
          const preloader = new Image();
          preloader.src = url;
          try {
            if (typeof preloader.decode === "function") {
              await preloader.decode();
            }
          } catch (_) {}
          if (streamMode !== "desktop_app" && streamMode !== "server_opencv") {
            URL.revokeObjectURL(url);
            return;
          }
          if (preloader.naturalWidth && preloader.naturalHeight) {
            currentResLabel = preloader.naturalWidth + "×" + preloader.naturalHeight;
          }
          const prevUrl = lastBlobUrl;
          streamImg.src = url;
          lastBlobUrl = url;
          if (prevUrl) URL.revokeObjectURL(prevUrl);
          streamImg.style.display = "block";
          if (video) video.style.display = "none";
          if (placeholder) placeholder.classList.add("d-none");

          fpsCounterFrames += 1;
          const nowPerf = performance.now();
          if (nowPerf - fpsCounterStart >= 1000) {
            currentFps = Math.round((fpsCounterFrames * 1000) / (nowPerf - fpsCounterStart));
            fpsCounterFrames = 0;
            fpsCounterStart = nowPerf;
            updateServerStatusBadge();
          }
          nextDelay = 16;
        } else {
          nextDelay = 120;
        }
      } catch (_) {
        nextDelay = 180;
      } finally {
        frameBusy = false;
        scheduleNextLiveFrame(nextDelay);
      }
    }

    function enterServerStreamMode(source, cameraLabel) {
      if (stream) {
        stream.getTracks().forEach((t) => t.stop());
        stream = null;
      }
      if (video) {
        video.srcObject = null;
        video.style.display = "none";
      }
      if (streamImg) streamImg.style.display = "block";
      if (placeholder) placeholder.classList.add("d-none");
      if (btnStart) btnStart.disabled = true;
      if (btnStop) btnStop.disabled = false;

      streamMode = source === "desktop_app" ? "desktop_app" : "server_opencv";
      currentCameraLabel = cameraLabel || (streamMode === "desktop_app" ? "Cerberus.exe" : "Серверная камера");
      lastFrameEtag = "";
      fpsCounterFrames = 0;
      fpsCounterStart = performance.now();
      currentFps = 0;
      updateServerStatusBadge();

      if (frameTimer) {
        clearTimeout(frameTimer);
        frameTimer = null;
      }
      pullLiveFrameOnce();

      if (loopTimer) clearInterval(loopTimer);
      loopTimer = setInterval(async () => {
        try {
          const [st, logData] = await Promise.all([API.getCameraLiveState(currentCameraId), API.getCameraLog()]);
          renderCameraLog((logData && logData.events) || []);
          if (!st || !st.active) {
            stopCamera(false);
            return;
          }
          applyLiveStateMetrics(st);
        } catch (_) {}
      }, 2200);
    }

    async function sendCurrentFrame(manual) {
      if (streamMode === "desktop_app" || streamMode === "server_opencv") {
        if (inFlight) return;
        inFlight = true;
        try {
          const camId = camIdSelect ? camIdSelect.value : "";
          const card = await API.snapServerCamera(currentCameraId || camId, Boolean(manual));
          const desktopNote = card.synced_to_desktop ? " · фото отправлено в Cerberus.exe" : "";
          if (card.matched) {
            setText("lastEvent", card.name + " (" + Math.round((card.confidence || 0) * 100) + "%)");
            playBeep(true);
            if (manual) toast("Распознан: " + card.name + desktopNote, "success");
          } else if (card.status === "unknown") {
            setText("lastEvent", "Неизвестное лицо");
            playBeep(false);
            if (manual) toast("Лицо не найдено в базе" + desktopNote, "warning");
          } else if (manual) {
            if (card.synced_to_desktop) {
              setText("lastEvent", "Снимок отправлен в Cerberus.exe");
              toast("Снимок сохранён и отправлен в журнал Cerberus.exe", "success");
            } else {
              toast(card.error || "Лицо в кадре не обнаружено", "info");
            }
          }
          const logData = await API.getCameraLog();
          renderCameraLog((logData && logData.events) || []);
        } catch (err) {
          if (manual) toast(err.message, "warning");
        } finally {
          inFlight = false;
        }
        return;
      }

      if (!stream || !video || !video.videoWidth || inFlight) return;
      inFlight = true;
      try {
        captureCanvas.width = video.videoWidth;
        captureCanvas.height = video.videoHeight;
        captureCanvas.getContext("2d").drawImage(video, 0, 0);
        const camId = camIdSelect ? camIdSelect.value : "0";
        const card = await API.recognizeCanvas(captureCanvas, camId, true, Boolean(manual));
        processVoicePresence(card);

        const hasFace = card.status !== "no_face" && card.status !== "rate_limited";
        setText("faceCount", hasFace ? 1 : 0);
        drawBoxOnOverlay(hasFace ? card : null);

        const desktopNote = card.synced_to_desktop ? " · фото отправлено в Cerberus.exe" : "";
        if (card.matched) {
          setText("lastEvent", card.name + " (" + Math.round((card.confidence || 0) * 100) + "%)");
          playBeep(true);
          if (manual) toast("Распознан: " + card.name + desktopNote, "success");
        } else if (card.status === "unknown") {
          setText("lastEvent", "Неизвестное лицо");
          playBeep(false);
          if (manual) toast("Лицо не найдено в базе" + desktopNote, "warning");
        } else if (manual) {
          if (card.synced_to_desktop) {
            setText("lastEvent", "Снимок отправлен в Cerberus.exe");
            toast("Снимок сохранён и отправлен в журнал Cerberus.exe", "success");
          } else {
            setText("lastEvent", "Лицо не обнаружено");
            toast("Лицо в кадре не обнаружено", "info");
          }
        }

        const logData = await API.getCameraLog();
        renderCameraLog(logData.events || []);
        API.sendHeartbeat(camId).catch(() => {});
      } catch (err) {
        if (manual) toast(err.message, "danger");
      } finally {
        inFlight = false;
      }
    }

    async function startCamera() {
      userStoppedManually = false;
      const selectedCamId = camIdSelect ? camIdSelect.value : "0";
      if (streamMode === "server_opencv" && currentCameraId !== selectedCamId) {
        API.stopServerCamera(currentCameraId).catch(() => {});
      }
      currentCameraId = selectedCamId;

      // Шаг 1: Всегда сначала подключаемся к синхронизированному потоку Cerberus.exe / серверному OpenCV
      // (работает на любых устройствах по HTTP в Wi-Fi без ошибок getUserMedia и без конфликта с Cerberus.exe!)
      try {
        const res = await API.startServerCamera(selectedCamId);
        if (res && res.active) {
          enterServerStreamMode(res.source, res.camera_label);
          toast(res.message || "Поток камеры подключён", "success");
          return;
        }
        // Если на сервере камера сейчас не активна, пробуем браузерную камеру ТОЛЬКО если доступен защищённый контекст
        const canUseBrowserCam =
          Boolean(window.isSecureContext) &&
          Boolean(navigator.mediaDevices && typeof navigator.mediaDevices.getUserMedia === "function");

        if (canUseBrowserCam) {
          const [w, h] = String(resSelect ? resSelect.value : "1280x720")
            .replace("×", "x")
            .split("x")
            .map(Number);
          try {
            stream = await navigator.mediaDevices.getUserMedia({
              video: { width: { ideal: w || 1280 }, height: { ideal: h || 720 }, facingMode: "user" },
              audio: false,
            });
            streamMode = "browser";
            if (streamImg) streamImg.style.display = "none";
            if (video) {
              video.style.display = "block";
              video.srcObject = stream;
              await video.play();
            }
            if (placeholder) placeholder.classList.add("d-none");
            if (btnStart) btnStart.disabled = true;
            if (btnStop) btnStop.disabled = false;
            if (statusEl) {
              statusEl.innerHTML = '<span class="live-dot me-2"></span><span class="text-success fw-semibold">Поток активен (ML live)</span>';
            }
            if (loopTimer) clearInterval(loopTimer);
            loopTimer = setInterval(() => sendCurrentFrame(false), 1400);
            toast("Камера запущена — поток отправляется в ML-модуль", "success");
            return;
          } catch (_) {
            // Без красной ошибки «Нет доступа к веб-камере» — переходим к спокойной подсказке синхронизации
          }
        }

        const hint =
          (res && res.message) ||
          "Включите камеру в приложении Cerberus.exe — видеопоток синхронизируется сюда автоматически.";
        if (placeholderTitle) placeholderTitle.textContent = "Ожидание видеопотока от Cerberus.exe";
        if (placeholderSub) placeholderSub.textContent = hint;
        toast(hint, "info");
      } catch (err) {
        const hint = "Не удалось запустить серверную камеру. Включите её в Cerberus.exe — поток появится автоматически.";
        toast(hint, "info");
      }
    }

    function stopCamera(manualStop) {
      if (manualStop) userStoppedManually = true;
      const prevMode = streamMode;
      streamMode = "idle";
      if (loopTimer) {
        clearInterval(loopTimer);
        loopTimer = null;
      }
      if (frameTimer) {
        clearTimeout(frameTimer);
        frameTimer = null;
      }
      lastFrameEtag = "";
      currentFps = 0;
      if (stream) {
        stream.getTracks().forEach((t) => t.stop());
        stream = null;
      }
      if (video) {
        video.srcObject = null;
        video.style.display = "block";
      }
      if (streamImg) {
        streamImg.style.display = "none";
        streamImg.removeAttribute("src");
      }
      revokeFrameUrl();
      if (overlay) overlay.getContext("2d").clearRect(0, 0, overlay.width, overlay.height);
      if (placeholder) placeholder.classList.remove("d-none");
      if (btnStart) btnStart.disabled = false;
      if (btnStop) btnStop.disabled = true;
      if (statusEl) {
        statusEl.innerHTML = '<span class="text-muted fw-semibold">Камера остановлена</span>';
      }
      setText("faceCount", 0);
      if (prevMode === "server_opencv") {
        API.stopServerCamera(currentCameraId).catch(() => {});
      }
    }

    async function syncLiveBridgeState() {
      try {
        currentCameraId = camIdSelect ? camIdSelect.value : "0";
        const st = await API.getCameraLiveState(currentCameraId);
        if (!st) return;
        applyLiveStateMetrics(st);
        if (st.active && streamMode === "idle" && !userStoppedManually) {
          enterServerStreamMode(st.source, st.camera_label);
        }
      } catch (_) {}
    }

    if (btnStart) btnStart.addEventListener("click", startCamera);
    if (btnStop) btnStop.addEventListener("click", () => stopCamera(true));
    if (btnSnap) btnSnap.addEventListener("click", () => sendCurrentFrame(true));
    if (camIdSelect) {
      camIdSelect.addEventListener("change", () => {
        if (streamMode === "server_opencv" || streamMode === "desktop_app") {
          startCamera();
        }
      });
    }
    if (btnSound) {
      btnSound.addEventListener("click", () => {
        soundOn = !soundOn;
        btnSound.innerHTML = soundOn
          ? '<i class="bi bi-volume-up-fill me-1"></i>Звук: Вкл'
          : '<i class="bi bi-volume-mute-fill me-1"></i>Звук: Выкл';
      });
    }
    window.addEventListener("beforeunload", () => {
      if (syncTimer) clearInterval(syncTimer);
      stopCamera(false);
    });

    await loadCameraStatsAndLog();
    await syncLiveBridgeState();
    // Фоновая автосинхронизация списка камер и статуса потока из Cerberus.exe
    syncTimer = setInterval(syncLiveBridgeState, 3000);
  }

  // =========================================================================
  // 3. ЖУРНАЛ ПОСЕЩЕНИЙ (`attendance.html`)
  // =========================================================================
  async function initAttendancePage() {
    const dateInput = document.getElementById("attDate");
    const searchInput = document.getElementById("attSearch");
    const groupSelect = document.getElementById("attGroup");
    const statusSelect = document.getElementById("attStatus");
    const tbody = document.getElementById("attendanceTableBody");
    const checkAll = document.getElementById("attCheckAll");

    if (dateInput && !dateInput.value) dateInput.value = "";

    function currentParams() {
      const p = {};
      if (dateInput && dateInput.value) p.date = dateInput.value;
      if (searchInput && searchInput.value.trim()) p.search = searchInput.value.trim();
      if (groupSelect && groupSelect.value && groupSelect.value !== "Все") p.group = groupSelect.value;
      if (statusSelect && statusSelect.value && statusSelect.value !== "Все") p.status = statusSelect.value;
      return p;
    }

    async function loadAttendance() {
      const data = await API.getAttendance(currentParams());
      const rows = data.items || [];
      setText("attCount", "Найдено: " + rows.length);
      if (!tbody) return;
      if (rows.length === 0) {
        tbody.innerHTML = '<tr><td colspan="8" class="text-center text-muted py-4">Записей посещений по заданным фильтрам нет.</td></tr>';
        return;
      }
      tbody.innerHTML = rows
        .map(
          (r) =>
            "<tr>" +
            '<td><input type="checkbox" class="form-check-input att-row-cb" value="' + r.id + '"></td>' +
            '<td><span class="avatar avatar-sm" style="background:' + avatarColor(r.name) + '">' + esc(initialsOf(r.name)) + "</span></td>" +
            '<td class="fw-semibold">' + esc(r.name) + '<div class="small text-muted">' + esc(r.date) + "</div></td>" +
            '<td class="text-muted">' + esc(r.group || "—") + "</td>" +
            "<td>" + esc(r.check_in) + "</td>" +
            "<td>" + esc(r.check_out || "—") + "</td>" +
            "<td>" + statusBadge(r.status) + "</td>" +
            '<td class="text-nowrap">' +
            (r.check_out === "—" || !r.check_out
              ? '<button class="btn btn-sm btn-outline-secondary btn-att-out" data-id="' + r.id + '" title="Отметить выход"><i class="bi bi-box-arrow-right"></i></button>'
              : "") +
            "</td></tr>"
        )
        .join("");

      tbody.querySelectorAll(".btn-att-out").forEach((btn) => {
        btn.addEventListener("click", async () => {
          await API.markCheckout(Number(btn.dataset.id));
          toast("Выход отмечен", "success");
          loadAttendance();
        });
      });
    }

    const btnSearch = document.getElementById("btnAttSearch");
    if (btnSearch) btnSearch.addEventListener("click", loadAttendance);
    [dateInput, groupSelect, statusSelect].forEach((el) => el && el.addEventListener("change", loadAttendance));
    if (searchInput) {
      searchInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") loadAttendance();
      });
    }

    if (checkAll) {
      checkAll.addEventListener("change", () => {
        document.querySelectorAll(".att-row-cb").forEach((cb) => {
          cb.checked = checkAll.checked;
        });
      });
    }

    const btnBulkDel = document.getElementById("btnAttBulkDelete");
    if (btnBulkDel) {
      btnBulkDel.classList.add("d-none");
    }
    const curUser = API.getCachedUser();
    if (curUser && (curUser.role === "employee" || curUser.role === "staff")) {
      ["btnAttCsv", "btnAttExcel", "btnAttPdf"].forEach((id) => {
        const el = document.getElementById(id);
        if (el) el.classList.add("d-none");
      });
    }

    const bindExport = (id, fmt, filename) => {
      const el = document.getElementById(id);
      if (!el) return;
      el.addEventListener("click", () => {
        const qs = new URLSearchParams(Object.assign({ format: fmt }, currentParams())).toString();
        if (fmt === "pdf") {
          API.openPrintableReport("/api/attendance/export?" + qs);
        } else {
          API.downloadFile("/api/attendance/export?" + qs, filename);
        }
      });
    };
    bindExport("btnAttCsv", "csv", "attendance.csv");
    bindExport("btnAttExcel", "excel", "attendance_excel.csv");
    bindExport("btnAttPdf", "pdf", "attendance.html");

    await loadAttendance();
  }

  // =========================================================================
  // 4. БАЗА ЛЮДЕЙ + ЗАГРУЗКА ФОТО В ML (`people.html`)
  // =========================================================================
  async function initPeoplePage() {
    const groupFilter = document.getElementById("peopleFilterGroup");
    const statusFilter = document.getElementById("peopleFilterStatus");
    const searchFilter = document.getElementById("peopleFilterSearch");
    const tbody = document.getElementById("peopleTableBody");
    const dropZone = document.getElementById("personDropZone");
    const photoInput = document.getElementById("personPhotoInput");
    const photoPreview = document.getElementById("personPhotoPreview");

    let selectedPhotoFile = null;
    let enrollStream = null;
    const btnStartEnrollCam = document.getElementById("btnEnrollStartCam");
    const btnSnapEnrollCam = document.getElementById("btnEnrollSnapCam");
    const btnStopEnrollCam = document.getElementById("btnEnrollStopCam");
    const enrollCamBox = document.getElementById("enrollCamBox");
    const enrollCamVideo = document.getElementById("enrollCamVideo");

    function stopEnrollCamera() {
      if (enrollStream) {
        enrollStream.getTracks().forEach((t) => t.stop());
        enrollStream = null;
      }
      if (enrollCamVideo) enrollCamVideo.srcObject = null;
      if (enrollCamBox) enrollCamBox.classList.add("d-none");
    }

    if (dropZone && photoInput) {
      dropZone.addEventListener("click", () => photoInput.click());
      photoInput.addEventListener("change", () => {
        selectedPhotoFile = photoInput.files[0] || null;
        if (selectedPhotoFile && photoPreview) {
          photoPreview.textContent = "Выбрано фото: " + selectedPhotoFile.name;
          photoPreview.classList.remove("d-none");
        }
      });
    }

    if (btnStartEnrollCam && enrollCamVideo && enrollCamBox) {
      btnStartEnrollCam.addEventListener("click", async () => {
        if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function") {
          return toast("Добавление фото через камеру выполняется в приложении Cerberus.exe", "info");
        }
        try {
          stopEnrollCamera();
          enrollStream = await navigator.mediaDevices.getUserMedia({
            video: { width: { ideal: 640 }, height: { ideal: 480 }, facingMode: "user" },
            audio: false,
          });
          enrollCamVideo.srcObject = enrollStream;
          await enrollCamVideo.play();
          enrollCamBox.classList.remove("d-none");
        } catch (_) {
          toast("Загрузите фото файлом или сделайте снимок в приложении Cerberus.exe", "info");
        }
      });
    }

    if (btnSnapEnrollCam && enrollCamVideo) {
      btnSnapEnrollCam.addEventListener("click", () => {
        if (!enrollStream || !enrollCamVideo.videoWidth) {
          return toast("Камера ещё не готова", "warning");
        }
        const canvas = document.createElement("canvas");
        canvas.width = enrollCamVideo.videoWidth;
        canvas.height = enrollCamVideo.videoHeight;
        canvas.getContext("2d").drawImage(enrollCamVideo, 0, 0);
        canvas.toBlob(
          (blob) => {
            if (!blob) return toast("Не удалось сделать снимок", "danger");
            selectedPhotoFile = new File([blob], "camera_face_" + Date.now() + ".jpg", {
              type: "image/jpeg",
            });
            if (photoPreview) {
              photoPreview.textContent = "Снимок с камеры готов (" + Math.round(blob.size / 1024) + " КБ)";
              photoPreview.classList.remove("d-none");
            }
            stopEnrollCamera();
            toast("Фото лица снято с камеры — нажмите «Добавить и обучить»", "success");
          },
          "image/jpeg",
          0.92
        );
      });
    }

    if (btnStopEnrollCam) {
      btnStopEnrollCam.addEventListener("click", stopEnrollCamera);
    }

    const addModalEl = document.getElementById("addPersonModal");
    if (addModalEl) {
      addModalEl.addEventListener("hidden.bs.modal", stopEnrollCamera);
    }

    async function loadPeople() {
      const params = {};
      if (groupFilter && groupFilter.value && groupFilter.value !== "Все группы") params.group = groupFilter.value;
      if (statusFilter) {
        if (statusFilter.value === "Активные") params.active = "true";
        if (statusFilter.value === "Деактивированные") params.active = "false";
      }
      if (searchFilter && searchFilter.value.trim()) params.search = searchFilter.value.trim();

      const data = await API.getPeople(params);
      const list = data.items || [];
      setText("peopleTotalBadge", list.length);

      // На веб-портале Data Plane база людей доступна ТОЛЬКО для чтения (биометрия меняется локально в Cerberus.exe)
      document.querySelectorAll('[data-bs-target="#addPersonModal"], #btnPeopleExportMysql').forEach((el) => el.classList.add("d-none"));

      if (!tbody) return;
      if (list.length === 0) {
        tbody.innerHTML =
          '<tr><td colspan="10" class="text-center text-muted py-4">База людей пока пуста. Добавьте сотрудников с фото в приложении Cerberus.exe.</td></tr>';
        return;
      }

      tbody.innerHTML = list
        .map(
          (p) =>
            "<tr>" +
            '<td><span class="avatar avatar-sm position-relative overflow-hidden d-inline-flex align-items-center justify-content-center" style="background:' +
            avatarColor(p.full_name) +
            '">' +
            '<span class="avatar-initials">' + esc(initialsOf(p.full_name)) + "</span>" +
            (p.has_photo && p.photo_url
              ? '<img class="person-photo-img position-absolute top-0 start-0 w-100 h-100" data-photo-url="' +
                esc(p.photo_url) +
                '" alt="' +
                esc(p.full_name) +
                '" style="object-fit:cover;display:none;">'
              : "") +
            "</span></td>" +
            '<td class="fw-semibold">' + esc(p.first_name) + "</td>" +
            "<td>" + esc(p.last_name) + "</td>" +
            '<td class="text-muted">' + esc(p.group_name || "—") + "</td>" +
            "<td>" + (p.email ? '<a href="mailto:' + esc(p.email) + '" class="text-decoration-none">' + esc(p.email) + "</a>" : "—") + "</td>" +
            "<td>" + esc(p.phone || "—") + "</td>" +
            '<td><span class="badge ' + (p.reference_count > 0 ? "bg-info text-dark" : "bg-light text-muted border") + '">' + p.reference_count + " фото</span></td>" +
            '<td><span class="badge bg-' + (p.active ? "success" : "secondary") + '">' + (p.active ? "Активен" : "Деактивирован") + "</span></td>" +
            '<td class="text-muted small">' + esc(p.added || "") + "</td>" +
            '<td class="text-nowrap"><span class="badge bg-light text-muted border" title="Редактирование только в Cerberus.exe">Только чтение</span></td></tr>'
        )
        .join("");

      tbody.querySelectorAll("img.person-photo-img[data-photo-url]").forEach((imgEl) => {
        const photoUrl = imgEl.getAttribute("data-photo-url");
        if (!photoUrl) return;
        API.fetchAuthorizedImageUrl(photoUrl)
          .then((objUrl) => {
            if (!objUrl) return;
            imgEl.src = objUrl;
            imgEl.style.display = "block";
          })
          .catch(() => {});
      });
    }

    const btnSavePerson = document.getElementById("btnSavePerson");
    if (btnSavePerson) {
      btnSavePerson.addEventListener("click", async () => {
        const first = (document.getElementById("personFirstName")?.value || "").trim();
        const last = (document.getElementById("personLastName")?.value || "").trim();
        if (!first) return toast("Введите имя", "warning");

        const fd = new FormData();
        fd.append("first_name", first);
        fd.append("last_name", last);
        fd.append("group_name", (document.getElementById("personGroup")?.value || "10 класс").trim());
        fd.append("email", (document.getElementById("personEmail")?.value || "").trim());
        fd.append("phone", (document.getElementById("personPhone")?.value || "").trim());
        fd.append("notes", (document.getElementById("personNotes")?.value || "").trim());
        fd.append("active", document.getElementById("personActive")?.checked ? "true" : "false");
        if (selectedPhotoFile) fd.append("photo", selectedPhotoFile);

        btnSavePerson.disabled = true;
        try {
          const res = await API.addPersonWithPhoto(fd);
          if (res.doppelganger_warning) {
            toast("Добавлен! Внимание: похож на " + res.doppelganger_warning, "warning");
          } else {
            toast(selectedPhotoFile ? "Человек добавлен и обучен в ML!" : "Карточка создана (без фото)", "success");
          }
          document.getElementById("addPersonForm")?.reset();
          selectedPhotoFile = null;
          if (photoPreview) photoPreview.classList.add("d-none");
          const modalEl = document.getElementById("addPersonModal");
          if (modalEl && window.bootstrap) window.bootstrap.Modal.getOrCreateInstance(modalEl).hide();
          await loadPeople();
        } catch (err) {
          toast(err.message, "danger");
        } finally {
          btnSavePerson.disabled = false;
        }
      });
    }

    const btnExport = document.getElementById("btnPeopleExport");
    if (btnExport) {
      btnExport.addEventListener("click", () => API.downloadFile("/api/people/export", "people_export.csv"));
    }
    const btnMysql = document.getElementById("btnPeopleExportMysql");
    if (btnMysql) {
      btnMysql.addEventListener("click", () => API.downloadFile("/api/people/export-mysql", "embeddings_mysql.json"));
    }

    [groupFilter, statusFilter].forEach((el) => el && el.addEventListener("change", loadPeople));
    if (searchFilter) searchFilter.addEventListener("input", loadPeople);

    await loadPeople();
  }

  // =========================================================================
  // 5. АНАЛИТИКА (`analytics.html`)
  // =========================================================================
  async function initAnalyticsPage() {
    const data = await API.getAnalytics();
    const fc = data.forecast_tomorrow || {};
    const cl = data.clusters || {};

    setText("anForecastExpected", fc.expected_count ?? 0);
    setText("anForecastPct", (fc.expected_pct ?? 0) + "%");
    setText("anForecastDays", fc.basis_days ?? 0);
    setText(
      "anForecastSummary",
      fc.basis_days > 0
        ? "На основе " + fc.basis_days + " дней реальной статистики ожидается явка ~" + fc.expected_count + " чел. (" + fc.expected_pct + "%)."
        : "Пока недостаточно данных — отметьте первые проходы через камеру, чтобы построить прогноз."
    );

    setText("clLarksCount", (cl.larks ? cl.larks.count : 0) + " чел.");
    setText("clOwlsCount", (cl.owls ? cl.owls.count : 0) + " чел.");
    setText("clUnstableCount", (cl.unstable ? cl.unstable.count : 0) + " чел.");

    const anomEl = document.getElementById("anomaliesList");
    if (anomEl) {
      const list = data.anomalies || [];
      if (list.length === 0) {
        anomEl.innerHTML = '<div class="list-group-item text-muted text-center py-3 small">Аномалий не обнаружено — все приходят стабильно.</div>';
      } else {
        anomEl.innerHTML = list
          .map(
            (a) =>
              '<div class="list-group-item d-flex justify-content-between align-items-start">' +
              '<div><div class="fw-semibold">' + esc(a.person) + " — " + esc(a.title) + '</div><small class="text-muted">' + esc(a.details) + "</small></div>" +
              '<span class="badge bg-warning text-dark">Проверить</span></div>'
          )
          .join("");
      }
    }

    if (typeof Chart !== "undefined") {
      const gComp = data.group_comparison || [];
      const cmpCtx = document.getElementById("compareChart");
      if (cmpCtx) {
        new Chart(cmpCtx, {
          type: "bar",
          data: {
            labels: gComp.length ? gComp.map((g) => g.group) : ["Нет данных"],
            datasets: [{ label: "Проходов", data: gComp.length ? gComp.map((g) => g.visits) : [0], backgroundColor: "#0d6efd", borderRadius: 4 }],
          },
          options: { responsive: true, maintainAspectRatio: false, scales: { y: { beginAtZero: true, ticks: { precision: 0 } } } },
        });
      }

      const clCtx = document.getElementById("clusterChart");
      if (clCtx) {
        new Chart(clCtx, {
          type: "doughnut",
          data: {
            labels: ["Жаворонки", "Совы", "Нестабильные"],
            datasets: [
              {
                data: [
                  cl.larks ? cl.larks.count : 0,
                  cl.owls ? cl.owls.count : 0,
                  cl.unstable ? cl.unstable.count : 0,
                ],
                backgroundColor: ["#198754", "#ffc107", "#dc3545"],
              },
            ],
          },
          options: { responsive: true, maintainAspectRatio: false },
        });
      }

      const dyn = data.monthly_dynamics || [];
      const dynCtx = document.getElementById("dynamicsChart");
      if (dynCtx) {
        new Chart(dynCtx, {
          type: "line",
          data: {
            labels: dyn.length ? dyn.map((d) => d.month) : ["Нет данных"],
            datasets: [
              { label: "Всего проходов", data: dyn.length ? dyn.map((d) => d.total_visits) : [0], borderColor: "#0d6efd", tension: 0.3 },
              { label: "Опозданий", data: dyn.length ? dyn.map((d) => d.late_visits) : [0], borderColor: "#ffc107", tension: 0.3 },
            ],
          },
          options: { responsive: true, maintainAspectRatio: false, scales: { y: { beginAtZero: true, ticks: { precision: 0 } } } },
        });
      }
    }
  }

  // =========================================================================
  // 6. ОТЧЁТЫ (`reports.html`)
  // =========================================================================
  async function initReportsPage() {
    const tplEl = document.getElementById("reportTemplate");
    const fromEl = document.getElementById("reportDateFrom");
    const toEl = document.getElementById("reportDateTo");
    const typeEl = document.getElementById("reportType");
    const groupEl = document.getElementById("reportGroup");
    const statusEl = document.getElementById("reportStatus");
    const histEl = document.getElementById("reportsHistoryList");
    const previewBody = document.getElementById("reportPreviewBody");

    let activeReportId = null;

    if (fromEl) fromEl.value = daysAgoIso(7);
    if (toEl) toEl.value = todayIso();

    if (tplEl) {
      tplEl.addEventListener("change", () => {
        if (tplEl.value === "week") fromEl.value = daysAgoIso(7);
        if (tplEl.value === "month") fromEl.value = daysAgoIso(30);
        if (tplEl.value === "semester") fromEl.value = daysAgoIso(120);
        toEl.value = todayIso();
      });
    }

    function renderPreview(rep) {
      activeReportId = rep ? rep.id : null;
      setText("repTotal", rep ? rep.total_records : 0);
      setText("repPct", (rep ? rep.attendance_pct : 0) + "%");
      setText("repLate", rep ? rep.late_count : 0);
      if (!previewBody) return;
      const rows = (rep && rep.rows) || [];
      if (rows.length === 0) {
        previewBody.innerHTML = '<tr><td colspan="4" class="text-center text-muted py-3">В этом отчёте нет записей за выбранный период.</td></tr>';
        return;
      }
      previewBody.innerHTML = rows
        .slice(0, 50)
        .map(
          (r) =>
            "<tr><td>" + esc(r.name) + "</td><td>" + esc(r.group || "—") + "</td><td>" + esc(r.date + " " + r.check_in) + "</td><td>" + statusBadge(r.status) + "</td></tr>"
        )
        .join("");
    }

    async function loadReports() {
      const data = await API.getReports();
      const items = data.items || [];
      if (histEl) {
        if (items.length === 0) {
          histEl.innerHTML = '<div class="list-group-item text-muted text-center py-3 small">Отчёты ещё не формировались. Выберите параметры выше и нажмите «Сгенерировать отчёт».</div>';
        } else {
          histEl.innerHTML = items
            .map(
              (r) =>
                '<div class="list-group-item d-flex justify-content-between align-items-center flex-wrap gap-2">' +
                '<div><div class="fw-semibold">' + esc(r.title) + '</div><small class="text-muted">' + esc(r.date_from) + " — " + esc(r.date_to) + " · записей: " + r.total_records + "</small></div>" +
                '<div class="d-flex gap-2">' +
                '<button class="btn btn-sm btn-outline-primary btn-rep-view" data-id="' + r.id + '">Открыть</button>' +
                '<button class="btn btn-sm btn-outline-danger btn-rep-pdf" data-id="' + r.id + '"><i class="bi bi-file-earmark-pdf"></i> PDF</button>' +
                '<button class="btn btn-sm btn-outline-success btn-rep-xls" data-id="' + r.id + '"><i class="bi bi-file-earmark-excel"></i> Excel</button>' +
                "</div></div>"
            )
            .join("");

          histEl.querySelectorAll(".btn-rep-view").forEach((b) =>
            b.addEventListener("click", () => renderPreview(items.find((x) => x.id === Number(b.dataset.id))))
          );
          histEl.querySelectorAll(".btn-rep-pdf").forEach((b) =>
            b.addEventListener("click", () => API.openPrintableReport("/api/reports/" + b.dataset.id + "/download?format=pdf"))
          );
          histEl.querySelectorAll(".btn-rep-xls").forEach((b) =>
            b.addEventListener("click", () => API.downloadFile("/api/reports/" + b.dataset.id + "/download?format=excel", "report_" + b.dataset.id + ".csv"))
          );
        }
      }
      if (items.length > 0 && !activeReportId) renderPreview(items[0]);
    }

    const btnGen = document.getElementById("btnGenerateReport");
    if (btnGen) {
      btnGen.addEventListener("click", async () => {
        const res = await API.generateReport({
          date_from: fromEl.value,
          date_to: toEl.value,
          report_type: typeEl.value,
          group: groupEl.value,
          status: statusEl.value === "Все" ? null : statusEl.value,
        });
        toast("Отчёт сформирован", "success");
        renderPreview(res.report);
        await loadReports();
      });
    }

    const btnPrevPdf = document.getElementById("btnPreviewPdf");
    if (btnPrevPdf) {
      btnPrevPdf.addEventListener("click", () => {
        if (!activeReportId) return toast("Сначала сформируйте отчёт", "warning");
        API.openPrintableReport("/api/reports/" + activeReportId + "/download?format=pdf");
      });
    }
    const btnPrevXls = document.getElementById("btnPreviewExcel");
    if (btnPrevXls) {
      btnPrevXls.addEventListener("click", () => {
        if (!activeReportId) return toast("Сначала сформируйте отчёт", "warning");
        API.downloadFile("/api/reports/" + activeReportId + "/download?format=excel", "report_" + activeReportId + ".csv");
      });
    }

    await loadReports();
  }

  // =========================================================================
  // 7. УВЕДОМЛЕНИЯ (`notifications.html`)
  // =========================================================================
  async function initNotificationsPage() {
    const typeEl = document.getElementById("filterType");
    const searchEl = document.getElementById("filterSearch");
    const listEl = document.getElementById("notificationsList");

    async function loadNotifs() {
      const data = await API.getNotifications({
        type: typeEl ? typeEl.value : "all",
        search: searchEl ? searchEl.value.trim() : "",
      });
      const list = data.items || [];
      setText("notifCount", (data.unread || 0) + " новых");
      if (!listEl) return;
      if (list.length === 0) {
        listEl.innerHTML = '<div class="list-group-item text-muted text-center py-4 small">Уведомлений пока нет.</div>';
        return;
      }
      listEl.innerHTML = list
        .map(
          (n) =>
            '<div class="list-group-item ' + (n.read ? "opacity-75" : "") + '">' +
            '<div class="d-flex gap-3"><i class="bi ' + esc(n.icon) + " text-" + esc(n.type) + ' fs-4"></i>' +
            '<div class="flex-grow-1"><div class="d-flex justify-content-between"><div class="fw-semibold">' + esc(n.title) + '</div><small class="text-muted">' + esc(n.time) + "</small></div>" +
            '<div class="small text-muted mt-1">' + esc(n.message) + "</div>" +
            (!n.read ? '<span class="badge bg-primary mt-2">Новое</span>' : "") +
            "</div></div></div>"
        )
        .join("");
    }

    async function loadTemplates() {
      const data = await API.getNotificationTemplates();
      const t = data.templates || {};
      const setVal = (id, v) => {
        const el = document.getElementById(id);
        if (el && v != null) el.value = v;
      };
      setVal("tplLate", t.late);
      setVal("tplAbsent", t.absent);
      setVal("tplSystem", t.system);
      setVal("tplUnknown", t.unknown);
    }

    document.getElementById("markAllRead")?.addEventListener("click", async () => {
      await API.markAllNotificationsRead();
      toast("Все уведомления прочитаны", "success");
      loadNotifs();
    });
    document.getElementById("clearAll")?.classList.add("d-none");
    document.getElementById("btnSaveTemplates")?.classList.add("d-none");

    typeEl?.addEventListener("change", loadNotifs);
    searchEl?.addEventListener("input", loadNotifs);
    await Promise.all([loadNotifs(), loadTemplates()]);
  }

  // =========================================================================
  // 8. НАСТРОЙКИ (`settings.html`)
  // =========================================================================
  async function initSettingsPage() {
    // Страница settings.html на сайте показывает только read-only статус Control Plane
    try {
      const about = await API.getSystemAbout();
      const dbBackend = String(about.db_backend || "sqlite");
      const ydbName = String(about.ydb_name || "sql-base-face-id");
      if (dbBackend === "yandex_ydb") {
        setText("settingsDbName", "Yandex Cloud YDB (" + ydbName + ")");
        setText(
          "settingsDbDetail",
          about.ydb_sa_key_used
            ? "Постоянный ключ сервисного аккаунта key.json (автообновление навсегда)"
            : about.ydb_auth_configured
              ? "Подключение к Yandex Cloud YDB активно (РФ, 152-ФЗ)"
              : "Выберите key.json в Cerberus.exe -> Настройки и БД"
        );
      } else if (dbBackend === "postgresql") {
        setText("settingsDbName", "PostgreSQL");
        setText("settingsDbDetail", "Управляется локально через Cerberus.exe");
      } else {
        setText("settingsDbName", "Локальная SQLite");
        setText("settingsDbDetail", "Локальная база данных на диске сервера (управление в Cerberus.exe)");
      }

      const mode = String(about.web_access_mode || "lan");
      if (mode === "public" || mode === "network") {
        setText("settingsWebMode", "Для всех (открытый сетевой доступ)");
        setText("settingsWebDetail", "Портал открыт для всех устройств (Wi-Fi и внешние сети), без доступа к админ-приложению");
      } else if (mode === "lan") {
        setText("settingsWebMode", "Одна Wi-Fi / LAN сеть");
        setText("settingsWebDetail", "Работает у всех устройств в том же Wi-Fi / точке доступа, внешние IP заблокированы");
      } else {
        setText("settingsWebMode", "Только этот ПК (127.0.0.1)");
        setText("settingsWebDetail", "Портал доступен только на этом компьютере");
      }

      const ret = about.retention || {};
      if (ret.auto_cleanup_enabled === false) {
        setText("settingsRetentionValue", "Отключено");
        setText("settingsRetentionDetail", "Измените auto_cleanup_enabled в файле cerberus_settings.json, чтобы включить");
      } else {
        const days = Number(ret.retention_days || 7);
        const mins = Number(ret.cleanup_interval_minutes || 60);
        setText("settingsRetentionValue", "Удалять данные старше " + days + " дн.");
        setText(
          "settingsRetentionDetail",
          "Берётся из файла cerberus_settings.json (проверка каждые " + mins + " мин; сотрудники и камеры не удаляются)"
        );
      }
    } catch (_) {
      setText("settingsDbName", "Управляется в Cerberus.exe");
      setText("settingsWebMode", "Защищённый Data Plane");
      setText("settingsRetentionValue", "По настройкам cerberus_settings.json");
    }
  }

  // =========================================================================
  // 9. ЛИЧНЫЙ ПРОФИЛЬ СОТРУДНИКА (`profile.html`)
  // =========================================================================
  async function initProfilePage() {
    async function loadProfile() {
      const [meRes, auditRes] = await Promise.all([API.me(), API.getProfileAudit()]);
      const u = meRes.user || {};
      setText("profAvatar", initialsOf(u.full_name));
      setText("profFullName", u.full_name || "Сотрудник");
      setText("profRole", u.role_label || "Сотрудник");

      const setVal = (id, v) => {
        const e = document.getElementById(id);
        if (e) e.value = v || "";
      };
      setVal("profFirstName", u.first_name);
      setVal("profLastName", u.last_name);
      setVal("profEmail", u.email);
      setVal("profPhone", u.phone);

      const auditEl = document.getElementById("profileAuditList");
      if (auditEl) {
        const items = auditRes.items || [];
        auditEl.innerHTML = items.length
          ? items
              .map(
                (a) =>
                  '<div class="list-group-item d-flex justify-content-between align-items-center">' +
                  '<div><i class="bi ' + esc(a.icon) + " text-" + esc(a.color) + ' me-2"></i>' + esc(a.action) + "</div>" +
                  '<small class="text-muted">' + esc(a.created_at.replace("T", " ").slice(0, 16)) + "</small></div>"
              )
              .join("")
          : '<div class="list-group-item text-muted text-center py-3 small">История действий пока пуста.</div>';
      }
    }

    document.getElementById("btnSaveProfile")?.addEventListener("click", async () => {
      await API.updateProfile({
        first_name: document.getElementById("profFirstName")?.value || "",
        last_name: document.getElementById("profLastName")?.value || "",
        email: document.getElementById("profEmail")?.value || "",
        phone: document.getElementById("profPhone")?.value || "",
      });
      toast("Профиль обновлён", "success");
      loadProfile();
    });

    document.getElementById("btnChangePassword")?.addEventListener("click", async () => {
      const oldPw = document.getElementById("profOldPass")?.value || "";
      const newPw = document.getElementById("profNewPass")?.value || "";
      const repPw = document.getElementById("profRepeatPass")?.value || "";
      if (newPw !== repPw) return toast("Новые пароли не совпадают", "warning");
      try {
        await API.changePassword(oldPw, newPw);
        toast("Пароль успешно изменён", "success");
        document.getElementById("profOldPass").value = "";
        document.getElementById("profNewPass").value = "";
        document.getElementById("profRepeatPass").value = "";
      } catch (e) {
        toast(e.message, "danger");
      }
    });

    document.getElementById("btnLogout")?.addEventListener("click", async (e) => {
      e.preventDefault();
      await API.logout();
      window.location.href = "login.html";
    });

    await loadProfile();
  }

  // =========================================================================
  // 10. РАСПИСАНИЕ ГРУПП И КАТЕГОРИЙ (`schedule.html`)
  // =========================================================================
  async function initSchedulePage() {
    let state = {
      items: [],
      weekdays: [
        { key: "mon", label: "Понедельник", short: "Пн" },
        { key: "tue", label: "Вторник", short: "Вт" },
        { key: "wed", label: "Среда", short: "Ср" },
        { key: "thu", label: "Четверг", short: "Чт" },
        { key: "fri", label: "Пятница", short: "Пт" },
        { key: "sat", label: "Суббота", short: "Сб" },
        { key: "sun", label: "Воскресенье", short: "Вс" },
      ],
      presets: [],
      canEdit: false,
      selectedGroup: "",
      draftDays: {},
      draftGrace: 0,
    };

    const listEl = document.getElementById("scheduleGroupList");
    const bodyEl = document.getElementById("scheduleDaysBody");
    const alertEl = document.getElementById("scheduleNeedsSetupAlert");
    const unconfText = document.getElementById("scheduleUnconfiguredText");
    const unconfBtns = document.getElementById("scheduleUnconfiguredButtons");
    const roBanner = document.getElementById("scheduleReadOnlyBanner");
    const addBox = document.getElementById("scheduleAddGroupBox");
    const presetBox = document.getElementById("schedulePresetsBox");
    const presetBtns = document.getElementById("schedulePresetButtons");
    const copyBox = document.getElementById("scheduleCopyHelpers");
    const saveBtn = document.getElementById("btnSaveSchedule");
    const delBtn = document.getElementById("btnDeleteSchedule");
    const graceInput = document.getElementById("scheduleGraceMinutes");

    function findSelected() {
      return state.items.find((it) => it.group_name === state.selectedGroup) || state.items[0] || null;
    }

    function summarizeMonday(item) {
      const mon = (item.days && item.days.mon) || { enabled: false, start: "08:00", end: "18:00" };
      if (!mon.enabled) return "Пн: выходной";
      return "Пн: " + mon.start + "–" + mon.end;
    }

    function renderGroupList() {
      setText("scheduleGroupsCount", state.items.length);
      if (!listEl) return;
      if (!state.items.length) {
        listEl.innerHTML = '<div class="list-group-item text-muted text-center py-4 small">Группы не найдены</div>';
        return;
      }
      listEl.innerHTML = state.items
        .map((item) => {
          const isActive = item.group_name === state.selectedGroup;
          const badge = item.needs_setup
            ? '<span class="badge text-bg-warning text-dark">Нужно настроить</span>'
            : '<span class="badge text-bg-success-subtle text-success border border-success-subtle">Настроено</span>';
          const countPill =
            item.members_count > 0
              ? '<span class="badge text-bg-light text-secondary border ms-1">' + item.members_count + " чел.</span>"
              : "";
          return (
            '<button type="button" class="list-group-item list-group-item-action py-2.5 px-3 ' +
            (isActive ? "active" : "") +
            '" data-group="' +
            esc(item.group_name) +
            '">' +
            '<div class="d-flex justify-content-between align-items-center gap-2">' +
            '<span class="fw-semibold text-truncate">' +
            esc(item.group_name) +
            "</span>" +
            '<div class="d-flex align-items-center flex-shrink-0">' +
            badge +
            "</div></div>" +
            '<div class="d-flex justify-content-between align-items-center mt-1 small ' +
            (isActive ? "text-white-50" : "text-muted") +
            '">' +
            "<span>" +
            esc(summarizeMonday(item)) +
            "</span>" +
            countPill +
            "</div></button>"
          );
        })
        .join("");

      listEl.querySelectorAll("button[data-group]").forEach((btn) => {
        btn.addEventListener("click", () => {
          selectGroup(btn.dataset.group || "");
        });
      });
    }

    function renderUnconfiguredAlert() {
      const unconf = state.items.filter((it) => it.needs_setup);
      if (!alertEl) return;
      if (!unconf.length) {
        alertEl.classList.add("d-none");
        return;
      }
      alertEl.classList.remove("d-none");
      if (unconfText) {
        unconfText.textContent = " " + unconf.map((u) => "«" + u.group_name + "»").join(", ");
      }
      if (unconfBtns) {
        unconfBtns.innerHTML = unconf
          .map(
            (u) =>
              '<button type="button" class="btn btn-sm btn-warning" data-jump-group="' +
              esc(u.group_name) +
              '">Настроить «' +
              esc(u.group_name) +
              "»</button>"
          )
          .join("");
        unconfBtns.querySelectorAll("button[data-jump-group]").forEach((b) => {
          b.addEventListener("click", () => selectGroup(b.dataset.jumpGroup || ""));
        });
      }
    }

    function renderEditor() {
      const cur = findSelected();
      if (!cur) return;
      setText("scheduleSelectedTitle", cur.group_name);
      setText("scheduleSelectedDesc", cur.description || "График прихода и ухода по дням недели");

      const badge = document.getElementById("scheduleSelectedBadge");
      if (badge) {
        badge.classList.remove("d-none", "text-bg-warning", "text-dark", "text-bg-success");
        if (cur.needs_setup) {
          badge.classList.add("text-bg-warning", "text-dark");
          badge.textContent = "Требует настройки";
        } else {
          badge.classList.add("text-bg-success");
          badge.textContent = "Настроено";
        }
      }

      if (delBtn) {
        delBtn.classList.toggle("d-none", !state.canEdit || Boolean(cur.is_core));
      }
      if (saveBtn) {
        saveBtn.classList.toggle("d-none", !state.canEdit);
      }
      if (graceInput) {
        graceInput.value = String(state.draftGrace || 0);
        graceInput.disabled = !state.canEdit;
      }

      if (!bodyEl) return;
      bodyEl.innerHTML = state.weekdays
        .map((wd) => {
          const d = state.draftDays[wd.key] || { enabled: false, start: "08:00", end: "18:00" };
          const dis = !state.canEdit || !d.enabled ? "disabled" : "";
          const chkDis = !state.canEdit ? "disabled" : "";
          return (
            '<tr data-day="' +
            esc(wd.key) +
            '">' +
            '<td class="fw-semibold">' +
            esc(wd.label) +
            ' <span class="text-muted small">(' +
            esc(wd.short) +
            ")</span></td>" +
            "<td>" +
            '<div class="form-check form-switch mb-0">' +
            '<input class="form-check-input js-day-enabled" type="checkbox" role="switch" id="sw_' +
            esc(wd.key) +
            '" ' +
            (d.enabled ? "checked " : "") +
            chkDis +
            ">" +
            '<label class="form-check-label small" for="sw_' +
            esc(wd.key) +
            '">' +
            (d.enabled ? "Рабочий / учебный" : "Выходной") +
            "</label></div></td>" +
            '<td><input type="time" class="form-control form-control-sm js-day-start" value="' +
            esc(d.start) +
            '" ' +
            dis +
            "></td>" +
            '<td><input type="time" class="form-control form-control-sm js-day-end" value="' +
            esc(d.end) +
            '" ' +
            dis +
            "></td>" +
            "</tr>"
          );
        })
        .join("");

      bodyEl.querySelectorAll("tr[data-day]").forEach((tr) => {
        const key = tr.dataset.day;
        const sw = tr.querySelector(".js-day-enabled");
        const startIn = tr.querySelector(".js-day-start");
        const endIn = tr.querySelector(".js-day-end");
        const lbl = tr.querySelector("label");
        sw?.addEventListener("change", () => {
          state.draftDays[key].enabled = Boolean(sw.checked);
          if (lbl) lbl.textContent = sw.checked ? "Рабочий / учебный" : "Выходной";
          if (startIn) startIn.disabled = !state.canEdit || !sw.checked;
          if (endIn) endIn.disabled = !state.canEdit || !sw.checked;
        });
        startIn?.addEventListener("change", () => {
          state.draftDays[key].start = startIn.value || "08:00";
        });
        endIn?.addEventListener("change", () => {
          state.draftDays[key].end = endIn.value || "18:00";
        });
      });
    }

    function selectGroup(name) {
      const target = state.items.find((it) => it.group_name === name) || state.items[0];
      if (!target) return;
      state.selectedGroup = target.group_name;
      state.draftDays = JSON.parse(JSON.stringify(target.days || {}));
      state.draftGrace = Number(target.grace_minutes || 0);
      renderGroupList();
      renderEditor();
    }

    function renderPresets() {
      if (!presetBtns) return;
      if (!state.canEdit) {
        presetBox?.classList.add("d-none");
        copyBox?.classList.add("d-none");
        addBox?.classList.add("d-none");
        roBanner?.classList.remove("d-none");
        return;
      }
      presetBox?.classList.remove("d-none");
      copyBox?.classList.remove("d-none");
      addBox?.classList.remove("d-none");
      roBanner?.classList.add("d-none");

      presetBtns.innerHTML = state.presets
        .map((p) => {
          const mon = (p.days && p.days.mon) || { start: "08:00", end: "18:00" };
          return (
            '<button type="button" class="btn btn-outline-primary btn-sm" data-preset="' +
            esc(p.name) +
            '">' +
            esc(p.name) +
            " (" +
            esc(mon.start) +
            "–" +
            esc(mon.end) +
            ")</button>"
          );
        })
        .join("");

      presetBtns.querySelectorAll("button[data-preset]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const pName = btn.dataset.preset;
          const preset = state.presets.find((p) => p.name === pName);
          if (!preset) return;
          state.draftDays = JSON.parse(JSON.stringify(preset.days || {}));
          renderEditor();
          toast("Подставлен шаблон «" + pName + "». Нажмите «Сохранить расписание».", "info");
        });
      });
    }

    function applyResponse(data, keepSelection) {
      state.items = Array.isArray(data.items) ? data.items : [];
      if (Array.isArray(data.weekdays) && data.weekdays.length) {
        state.weekdays = data.weekdays;
      }
      state.presets = Array.isArray(data.presets) ? data.presets : [];
      state.canEdit = Boolean(data.can_edit);
      renderPresets();
      renderUnconfiguredAlert();
      const wanted =
        keepSelection && state.items.some((it) => it.group_name === keepSelection)
          ? keepSelection
          : (state.items[0] && state.items[0].group_name) || "";
      selectGroup(wanted);
    }

    document.getElementById("btnCopyMonWeekdays")?.addEventListener("click", () => {
      const mon = state.draftDays.mon;
      if (!mon) return;
      ["tue", "wed", "thu", "fri"].forEach((k) => {
        state.draftDays[k] = { enabled: Boolean(mon.enabled), start: mon.start, end: mon.end };
      });
      renderEditor();
      toast("Расписание понедельника применено к Пн–Пт", "info");
    });

    document.getElementById("btnCopyMonAll")?.addEventListener("click", () => {
      const mon = state.draftDays.mon;
      if (!mon) return;
      ["tue", "wed", "thu", "fri", "sat", "sun"].forEach((k) => {
        state.draftDays[k] = { enabled: Boolean(mon.enabled), start: mon.start, end: mon.end };
      });
      renderEditor();
      toast("Расписание понедельника применено на всю неделю", "info");
    });

    graceInput?.addEventListener("change", () => {
      state.draftGrace = Math.max(0, Math.min(180, Number(graceInput.value || 0)));
    });

    saveBtn?.addEventListener("click", async () => {
      const cur = findSelected();
      if (!cur) return;
      try {
        const res = await API.saveSchedule({
          group_name: cur.group_name,
          days: state.draftDays,
          grace_minutes: Number(graceInput?.value || 0),
          configured: true,
        });
        applyResponse(res, cur.group_name);
        toast("Расписание для «" + cur.group_name + "» сохранено", "success");
      } catch (e) {
        toast(e.message || "Не удалось сохранить расписание", "danger");
      }
    });

    delBtn?.addEventListener("click", async () => {
      const cur = findSelected();
      if (!cur || cur.is_core) return;
      try {
        const res = await API.deleteSchedule(cur.group_name);
        applyResponse(res, "");
        toast("Группа «" + cur.group_name + "» удалена из расписания", "info");
      } catch (e) {
        toast(e.message || "Не удалось удалить группу", "danger");
      }
    });

    document.getElementById("btnAddScheduleGroup")?.addEventListener("click", async () => {
      const input = document.getElementById("scheduleNewGroupInput");
      const name = String(input?.value || "").trim();
      if (!name) {
        toast("Введите название новой группы, например «10 класс»", "warning");
        return;
      }
      const isSchool = /класс|школ|учен|лице|гимназ|\b\d{1,2}\s*[а-яa-z]?\b/i.test(name);
      const basePreset =
        state.presets.find((p) => p.name === (isSchool ? "Школьники" : "Сотрудники")) || state.presets[0];
      try {
        const res = await API.saveSchedule({
          group_name: name,
          days: (basePreset && basePreset.days) || {},
          grace_minutes: 0,
          configured: false,
        });
        if (input) input.value = "";
        applyResponse(res, name);
        toast("Группа «" + name + "» добавлена — настройте часы и нажмите «Сохранить расписание»", "warning");
      } catch (e) {
        toast(e.message || "Не удалось добавить группу", "danger");
      }
    });

    const initial = await API.getSchedules();
    applyResponse(initial, "");
  }

  // =========================================================================
  // ЗАПУСК НУЖНОГО КОНТРОЛЛЕРА ПО `data-page`
  // =========================================================================
  document.addEventListener("DOMContentLoaded", async () => {
    initThemeControls();
    if (!ensureAuthenticated()) return;
    const page = document.body.dataset.page;
    try {
      const meRes = await API.me();
      const user = meRes && meRes.user;
      if (user) {
        if (window.CerberusNav && typeof window.CerberusNav.render === "function") {
          window.CerberusNav.render(user);
        }
        const allowed = Array.isArray(user.allowed_pages) ? user.allowed_pages : ["dashboard", "profile"];
        if (page && page !== "settings" && page !== "login" && !allowed.includes(page)) {
          toast("Раздел недоступен для роли «" + (user.role_label || user.role) + "»", "warning");
          setTimeout(() => {
            window.location.href = user.landing_page || "index.html";
          }, 350);
          return;
        }
      }
    } catch (err) {
      // Если аккаунт заблокирован или сессия отозвана — api.js уже выполнил редирект на login.html
      if (err && (err.status === 401 || err.code === "account_blocked")) {
        return;
      }
      toast(err.message || "Ошибка проверки прав доступа", "danger");
      return;
    }

    // Фоновая проверка статуса аккаунта: если админ заблокирует пользователя в Cerberus.exe,
    // сайт выкинет его на login.html?reason=blocked даже без ручного F5
    const checkSessionAlive = () => {
      if (document.visibilityState === "hidden") return;
      API.me().catch(() => {});
    };
    setInterval(checkSessionAlive, 8000);
    window.addEventListener("focus", checkSessionAlive);
    document.addEventListener("visibilitychange", checkSessionAlive);

    const handlers = {
      dashboard: initDashboardPage,
      camera: initCameraPage,
      attendance: initAttendancePage,
      people: initPeoplePage,
      schedule: initSchedulePage,
      analytics: initAnalyticsPage,
      reports: initReportsPage,
      notifications: initNotificationsPage,
      settings: initSettingsPage,
      profile: initProfilePage,
    };
    const fn = handlers[page];
    if (fn) {
      fn().catch((err) => toast(err.message || "Ошибка загрузки данных", "danger"));
    }
  });
})();
