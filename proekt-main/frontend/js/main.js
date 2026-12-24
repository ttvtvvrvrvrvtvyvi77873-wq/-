/**
 * Динамический сайдбар и верхняя панель с поддержкой RBAC (`frontend/js/main.js`).
 * ================================================================================
 *
 * Принцип наименьших привилегий (Data Plane):
 * - Рендерит ТОЛЬКО те разделы меню, которые разрешены роли текущего сотрудника!
 * - Административная вкладка «Настройки сервера» физически отсутствует в меню сайта,
 *   поскольку управление сервером, камерами и ключами происходит локально в FaceAccess.exe.
 */
(function (global) {
  "use strict";

  const ALL_NAV_ITEMS = [
    { page: "dashboard", href: "index.html", icon: "bi-grid-1x2-fill", label: "Главная", staffLabel: "Мой статус", employeeLabel: "Мои опоздания" },
    { page: "camera", href: "camera.html", icon: "bi-camera-video-fill", label: "Камеры (Live)" },
    { page: "attendance", href: "attendance.html", icon: "bi-journal-check", label: "Журнал проходов", employeeLabel: "История проходов" },
    { page: "people", href: "people.html", icon: "bi-people-fill", label: "База людей" },
    { page: "schedule", href: "schedule.html", icon: "bi-calendar-week-fill", label: "Расписание" },
    { page: "analytics", href: "analytics.html", icon: "bi-graph-up-arrow", label: "Аналитика" },
    { page: "reports", href: "reports.html", icon: "bi-file-earmark-bar-graph-fill", label: "Отчёты" },
    { page: "notifications", href: "notifications.html", icon: "bi-bell-fill", label: "Уведомления" },
    { page: "profile", href: "profile.html", icon: "bi-person-badge-fill", label: "Мой профиль" },
  ];

  const PAGE_TITLES = {
    dashboard: "Рабочая панель",
    camera: "Видеонаблюдение и проходы",
    attendance: "Журнал посещений",
    people: "Справочник сотрудников (чтение)",
    schedule: "Расписание групп и категорий",
    analytics: "Аналитика и прогнозы",
    reports: "Отчёты",
    notifications: "Уведомления",
    profile: "Мой профиль и пароль",
    settings: "Консоль администратора (Control Plane)",
  };

  function getCachedUser() {
    try {
      const raw = global.sessionStorage.getItem("fa-user-obj") || global.localStorage.getItem("fa-user-obj");
      return raw ? JSON.parse(raw) : null;
    } catch (_) {
      return null;
    }
  }

  function renderNavigation(user) {
    const sidebar = document.getElementById("sidebar");
    const topbar = document.getElementById("topbar");
    const backdrop = document.getElementById("sidebarBackdrop");
    const currentPage = document.body.dataset.page || "dashboard";

    const role = (user && user.role) || "employee";
    const roleLabel = (user && user.role_label) || "Сотрудник";
    const fullName = (user && (user.full_name || user.email)) || global.localStorage.getItem("fa-user") || "Гость";
    const allowedPages = Array.isArray(user && user.allowed_pages) && user.allowed_pages.length
      ? user.allowed_pages
      : ["dashboard", "profile"];

    if (sidebar) {
      sidebar.innerHTML = "";

      const header = document.createElement("div");
      header.className = "sidebar-header";
      header.innerHTML =
        '<div class="sidebar-brand-icon"><i class="bi bi-shield-check"></i></div>' +
        '<div><div class="fw-bold text-white lh-sm">FaceAccess</div>' +
        '<div class="small text-secondary" style="font-size:0.72rem;">Веб-портал · Data Plane</div></div>';
      sidebar.appendChild(header);

      const nav = document.createElement("nav");
      nav.className = "sidebar-nav";

      const labelEl = document.createElement("div");
      labelEl.className = "sidebar-section-label";
      labelEl.textContent = "Доступные разделы";
      nav.appendChild(labelEl);

      ALL_NAV_ITEMS.forEach(function (item) {
        if (!allowedPages.includes(item.page)) return;
        const a = document.createElement("a");
        a.href = item.href;
        a.className = "sidebar-link" + (currentPage === item.page ? " active" : "");

        const icon = document.createElement("i");
        icon.className = "bi " + item.icon;
        a.appendChild(icon);

        const span = document.createElement("span");
        if (role === "staff" && item.staffLabel) {
          span.textContent = item.staffLabel;
        } else if (role === "employee" && item.employeeLabel) {
          span.textContent = item.employeeLabel;
        } else {
          span.textContent = item.label;
        }
        a.appendChild(span);
        nav.appendChild(a);
      });

      sidebar.appendChild(nav);

      const footer = document.createElement("div");
      footer.className = "sidebar-footer";
      footer.innerHTML =
        '<div class="d-flex align-items-center gap-2 mb-2"><i class="bi bi-lock-fill text-success"></i><span>Управление сервером — только в <strong>FaceAccess.exe</strong></span></div>' +
        '<button type="button" class="btn btn-outline-light btn-sm w-100" id="btnSidebarLogout"><i class="bi bi-box-arrow-left me-1"></i>Выйти</button>';
      sidebar.appendChild(footer);

      const logoutBtn = footer.querySelector("#btnSidebarLogout");
      if (logoutBtn) {
        logoutBtn.addEventListener("click", async function () {
          if (global.FaceAccessAPI && global.FaceAccessAPI.logout) {
            await global.FaceAccessAPI.logout();
          }
          global.location.href = "login.html";
        });
      }
    }

    if (topbar) {
      topbar.innerHTML = "";
      const left = document.createElement("div");
      left.className = "d-flex align-items-center gap-2";

      const menuBtn = document.createElement("button");
      menuBtn.type = "button";
      menuBtn.className = "btn btn-outline-secondary btn-sm d-lg-none";
      menuBtn.innerHTML = '<i class="bi bi-list"></i>';
      menuBtn.addEventListener("click", function () {
        if (sidebar) sidebar.classList.toggle("open");
        if (backdrop) backdrop.classList.toggle("show");
      });
      left.appendChild(menuBtn);

      const titleEl = document.createElement("h1");
      titleEl.className = "h5 mb-0 fw-semibold";
      titleEl.textContent = PAGE_TITLES[currentPage] || "FaceAccess";
      left.appendChild(titleEl);
      topbar.appendChild(left);

      const right = document.createElement("div");
      right.className = "topbar-actions d-flex align-items-center gap-2";

      const roleBadge = document.createElement("span");
      roleBadge.className = "badge text-bg-primary";
      roleBadge.textContent = roleLabel;
      right.appendChild(roleBadge);

      const userLink = document.createElement("a");
      userLink.href = "profile.html";
      userLink.className = "btn btn-sm btn-outline-secondary d-none d-sm-inline-flex align-items-center gap-1";
      const userIcon = document.createElement("i");
      userIcon.className = "bi bi-person-circle";
      const userSpan = document.createElement("span");
      userSpan.textContent = fullName;
      userLink.appendChild(userIcon);
      userLink.appendChild(userSpan);
      right.appendChild(userLink);

      topbar.appendChild(right);
    }

    if (backdrop) {
      backdrop.onclick = function () {
        if (sidebar) sidebar.classList.remove("open");
        backdrop.classList.remove("show");
      };
    }
  }

  global.FaceAccessNav = {
    render: renderNavigation,
    getCachedUser: getCachedUser,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      renderNavigation(getCachedUser());
    });
  } else {
    renderNavigation(getCachedUser());
  }
})(window);
