(function () {
  "use strict";
  const api = window.CerberusAPI;
  const $ = (id) => document.getElementById(id);
  let permissions = [], roles = [];
  const esc = (v) => api.escapeHtml(v == null ? "" : v);
  function alertBox(message, kind) {
    const el = $("roleAlert"); el.className = "alert alert-" + (kind || "info"); el.textContent = message; el.classList.remove("d-none");
  }
  function hideAlert() { $("roleAlert").classList.add("d-none"); }
  function selectedPermissions() { return Array.from(document.querySelectorAll(".permission-check:checked")).map(x => x.value); }
  function renderPermissions(selected) {
    const chosen = new Set(selected || []);
    const groups = {};
    permissions.forEach(p => { const group = p.code.split(":")[0] || "other"; (groups[group] ||= []).push(p); });
    $("permissionGroups").innerHTML = Object.entries(groups).map(([group, items]) =>
      '<div class="col-md-6"><div class="border rounded p-3 h-100"><div class="fw-semibold text-capitalize mb-2">' + esc(group) + '</div>' +
      items.map(p => '<label class="form-check d-flex gap-2 mb-2"><input class="form-check-input permission-check mt-1" type="checkbox" value="' + esc(p.code) + '"' + (chosen.has(p.code) ? " checked" : "") + '><span><span class="d-block">' + esc(p.label || p.code) + '</span><small class="text-muted">' + esc(p.code) + '</small></span></label>').join("") +
      '</div></div>').join("");
  }
  function resetForm() {
    $("roleForm").reset(); $("roleCode").disabled = false; $("formTitle").textContent = "Новая роль";
    renderPermissions([]); hideAlert();
  }
  function editRole(name) {
    const role = roles.find(r => r.name === name); if (!role) return;
    $("roleCode").value = role.name; $("roleCode").disabled = true;
    $("roleLabel").value = role.label || ""; $("roleDescription").value = role.description || "";
    $("formTitle").textContent = "Редактирование: " + role.label;
    renderPermissions(role.permissions || []); hideAlert();
    $("roleForm").scrollIntoView({ behavior: "smooth", block: "start" });
  }
  function renderRoles() {
    $("rolesList").innerHTML = roles.length ? roles.map(r =>
      '<div class="list-group-item"><div class="d-flex justify-content-between gap-2"><div class="min-w-0"><div class="fw-semibold">' + esc(r.label) + '</div><code>' + esc(r.name) + '</code><div class="small text-muted mt-1">' + (r.permissions || []).length + ' разрешений · ' + esc(r.description || "Без описания") + '</div></div><div class="d-flex flex-column gap-1"><button class="btn btn-sm btn-outline-primary" data-edit="' + esc(r.name) + '">Изменить</button>' + (r.name === "manager" ? '<button class="btn btn-sm btn-outline-secondary" disabled>Системная</button>' : '<button class="btn btn-sm btn-outline-danger" data-delete="' + esc(r.name) + '">Удалить</button>') + '</div></div></div>'
    ).join("") : '<div class="p-3 text-muted">Ролей пока нет.</div>';
    $("rolesList").querySelectorAll("[data-edit]").forEach(b => b.addEventListener("click", () => editRole(b.dataset.edit)));
    $("rolesList").querySelectorAll("[data-delete]").forEach(b => b.addEventListener("click", async () => {
      const role = roles.find(r => r.name === b.dataset.delete);
      if (!role || !confirm('Удалить роль «' + role.label + '»?')) return;
      try { await api.deleteRole(role.name); alertBox("Роль удалена.", "success"); await load(); if ($("roleCode").value === role.name) resetForm(); }
      catch (e) { alertBox(e.message, "danger"); }
    }));
  }
  async function load() {
    try {
      const [r, p] = await Promise.all([api.listRoles(), api.listPermissions()]);
      roles = r.roles || []; permissions = p.permissions || [];
      renderRoles(); renderPermissions(selectedPermissions());
    } catch (e) { alertBox(e.message + " Проверьте, что у вашей роли есть roles:manage.", "danger"); }
  }
  $("roleForm").addEventListener("submit", async e => {
    e.preventDefault(); hideAlert();
    const name = $("roleCode").value.trim().toLowerCase();
    const payload = { name, label: $("roleLabel").value.trim(), description: $("roleDescription").value.trim(),
      permissions: selectedPermissions(), pages: Array.from(new Set(selectedPermissions().map(x => x.split(":")[0]))),
      self_scoped: selectedPermissions().includes("attendance:read_self") && !selectedPermissions().includes("attendance:read_all") };
    try { await api.saveRole(payload); alertBox("Роль сохранена.", "success"); await load(); resetForm(); }
    catch (err) { alertBox(err.message, "danger"); }
  });
  $("newRole").addEventListener("click", resetForm); $("resetForm").addEventListener("click", resetForm);
  $("reloadRoles").addEventListener("click", load);
  $("selectAll").addEventListener("click", () => renderPermissions(permissions.map(p => p.code)));
  $("clearAll").addEventListener("click", () => renderPermissions([]));
  load();
})();