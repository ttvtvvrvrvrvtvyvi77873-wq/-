(function () {
  "use strict";
  const alert = document.getElementById("roleAlert");
  if (alert) {
    alert.className = "alert alert-info";
    alert.textContent = "Управление ролями доступно только в локальном приложении Cerberus Control Plane.";
    alert.classList.remove("d-none");
  }
  document.querySelectorAll("#roleForm input, #roleForm textarea, #roleForm button, #newRole, #reloadRoles")
    .forEach(function (element) { element.disabled = true; });
  const list = document.getElementById("rolesList");
  if (list) list.textContent = "Откройте раздел управления доступом в локальном Control Plane.";
  const groups = document.getElementById("permissionGroups");
  if (groups) groups.textContent = "Каталог разрешений управляется локально.";
})();
