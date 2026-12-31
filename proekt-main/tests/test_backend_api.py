"""
Автотесты Cerberus v5.0 (`tests/test_backend_api.py`).
========================================================

Проверяют ВСЮ двухуровневую архитектуру (Control Plane + Data Plane + RBAC + модули):
1. `backend/db.py` — хэширование паролей (`scrypt`), заявки на доступ (`pending -> approved -> blocked`),
   динамические роли RBAC из БД, камеры, посещаемость и аудит.
2. `modules/*` — RBAC-матрица, Control Plane Guard, Yandex Cloud YDB / PostgreSQL / SQLite конфиг,
   бэкапы, SecretsVault (ротация AES-256/HMAC + маскирование), PresenceTracker и мониторинг здоровья.
3. `backend/app.py` (Data Plane) —
   - раздача статики (`index.html`, `css/style.css`, `js/main.js`, `manifest.json`) с правильными MIME;
   - блокировка всех админ-изменений с веб-сайта (`403 Control Plane Only`);
   - строгая изоляция по выданным разрешениям;
   - персональная область видимости (`employee` и `staff` видят ТОЛЬКО свои записи).

Запуск:
    pytest -v tests/test_backend_api.py
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

import pytest

from backend.app import (
    build_csv_bytes,
    build_printable_html_report,
    compute_analytics_payload,
    compute_dashboard_stats,
    is_private_lan_ip,
    safe_resolve_static,
)
from backend.config import BackendConfig
from backend.db import Database, hash_password, verify_password
from modules.access_control import (
    CONTROL_PLANE_ONLY_MESSAGE,
    can_perform_action,
    default_landing_page,
    is_self_scoped_role,
)
from modules.cameras import CameraRegistry
from modules.database import (
    CloudDBConfig,
    create_local_backup,
    list_local_backups,
    test_cloud_connection as check_cloud_connection,
)
from modules.database.schedules import infer_base_category
from modules.monitoring import collect_system_health
from modules.recognition import PresenceTracker
from modules.secrets_vault import SecretsVault


def test_infer_base_category_handles_post_inflections_without_false_positives() -> None:
    assert infer_base_category("Пост охраны") == "Охранник"
    assert infer_base_category("Постовой") == "Охранник"
    assert infer_base_category("Постовые") == "Охранник"
    assert infer_base_category("Постового") == "Охранник"
    assert infer_base_category("Постовая смена") == "Охранник"
    assert infer_base_category("на постах") == "Охранник"
    assert infer_base_category("постами") == "Охранник"
    assert infer_base_category("Постоянный персонал") == "Персонал"
    assert infer_base_category("Поставщики") == "Сотрудники"




# ---------------------------------------------------------------------------
# 1. Тесты базы данных, RBAC-ролей и модулей (работают даже без OpenCV/Flask)
# ---------------------------------------------------------------------------


def _grant(db, name, label, perms, pages, landing, self_scoped=False):
    db.upsert_role(name, label, "", landing, pages, perms, self_scoped)


def _demo_roles(db):
    _grant(db, "staff", "Персонал", ["dashboard:self", "attendance:read_self", "profile:self"], ["dashboard", "profile"], "index.html", True)
    _grant(db, "employee", "Сотрудник", ["dashboard:self", "attendance:read_self", "profile:self"], ["dashboard", "attendance", "profile"], "index.html", True)
    _grant(db, "security", "Охранник", ["camera:view", "camera:recognize", "attendance:read_all", "attendance:checkout", "attendance:export", "people:read", "schedule:read", "notifications:read", "profile:self"], ["camera", "attendance", "people", "schedule", "notifications", "profile"], "camera.html", False)
    _grant(db, "analytics_operator", "Начальник", ["dashboard:read", "schedule:read", "schedule:write", "analytics:read", "reports:read", "reports:generate", "attendance:read_all", "attendance:export", "people:read", "notifications:read", "profile:self"], ["dashboard", "schedule", "analytics", "reports", "notifications", "profile"], "index.html", False)


def test_fresh_database_starts_without_bootstrap_roles_or_users(tmp_path: Path) -> None:
    db_path = tmp_path / "fresh.db"
    db = Database(db_path)

    assert db.list_roles() == []
    assert db.has_any_user() is False
    assert not any(item["code"].startswith("roles:") for item in db.list_permissions())

    reopened = Database(db_path)
    assert reopened.list_roles() == []
    assert reopened.has_any_user() is False





def test_legacy_manager_account_survives_role_removal_for_control_plane(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy-manager.db"
    db = Database(db_path)
    db.upsert_role("manager", "Legacy manager", permissions=["dashboard:read"])
    db.create_user(
        "Local", "Administrator", "local-admin@example.test", "LocalAdmin123!",
        role="manager", account_status="approved",
    )
    db.create_user(
        "Blocked", "Administrator", "blocked-admin@example.test", "BlockedAdmin123!",
        role="manager", account_status="blocked",
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "DELETE FROM schema_migrations WHERE version = ?",
            ("legacy_fixed_roles_removed_v1",),
        )

    migrated = Database(db_path)
    admin = next(user for user in migrated.list_users() if user["email"] == "local-admin@example.test")
    assert admin["role"] == ""
    assert admin["account_status"] == "approved"
    blocked_admin = next(user for user in migrated.list_users() if user["email"] == "blocked-admin@example.test")
    assert blocked_admin["role"] == ""
    assert blocked_admin["account_status"] == "blocked"
    assert all(role["name"] != "manager" for role in migrated.list_roles())


def test_presence_tracker_deduplicates_same_person_across_camera_workers() -> None:
    tracker = PresenceTracker(person_cooldown_sec=12.0, unknown_cooldown_sec=20.0)
    # Both camera workers receive the same shared tracker instance.
    assert tracker.should_record("person:42", now_ts=100.0) is True
    assert tracker.should_record("person:42", now_ts=101.0) is False
    assert tracker.should_record("person:42", now_ts=113.0) is True
    # Unknown/spoof cooldowns are scoped per camera so unrelated visitors
    # seen by another camera are not suppressed.
    assert tracker.should_record("__unknown__:1", is_unknown=True, now_ts=200.0) is True
    assert tracker.should_record("__unknown__:2", is_unknown=True, now_ts=201.0) is True
    assert tracker.should_record("__unknown__:1", is_unknown=True, now_ts=202.0) is False


def test_unassigned_local_control_plane_account_cannot_login_to_data_plane(tmp_path: Path) -> None:
    pytest.importorskip("flask")
    app, db = _make_test_app(tmp_path)
    db.create_user(
        "Local", "Administrator", "local-only@example.test", "LocalAdmin123!",
        role="", account_status="approved",
    )
    response = app.test_client().post(
        "/api/auth/login",
        json={"email": "local-only@example.test", "password": "LocalAdmin123!"},
    )
    assert response.status_code == 403
    assert response.get_json()["code"] == "control_plane_only"
    assert "Set-Cookie" not in response.headers


def test_legacy_camera_schema_migrates_individual_settings_columns(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "legacy-camera-schema.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE cameras (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, "
            "zone TEXT NOT NULL DEFAULT 'Главный вход', source TEXT NOT NULL DEFAULT '0', "
            "active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO cameras (name, zone, source, active, created_at) VALUES (?, ?, ?, ?, ?)",
            ("Legacy camera", "Entry", "0", 1, "2026-01-01T00:00:00+00:00"),
        )

    db = Database(db_path)
    camera = db.list_cameras()[0]
    assert camera["name"] == "Legacy camera"
    assert camera["threshold_pct"] == 68
    assert camera["fps"] == 10
    assert camera["resolution"] == "1280x720"


def test_camera_registry_has_no_fixed_count_and_persists_individual_settings(tmp_path: Path) -> None:
    db_path = tmp_path / "camera-settings.db"
    db = Database(db_path)
    cameras = [
        db.add_camera(f"Camera {index}", zone=f"Zone {index % 4}", source=str(index))
        for index in range(24)
    ]
    listed = db.list_cameras()
    assert len(listed) >= 25  # Existing default camera plus all 24 added entries.
    assert len({int(item["id"]) for item in cameras}) == 24

    camera_id = int(cameras[7]["id"])
    updated = db.update_camera_settings(
        camera_id, threshold_pct=87, fps=7, resolution="960x540"
    )
    assert updated is not None
    assert updated["threshold_pct"] == 87
    assert updated["fps"] == 7
    assert updated["resolution"] == "960x540"

    reopened = Database(db_path)
    saved = next(item for item in reopened.list_cameras() if int(item["id"]) == camera_id)
    assert saved["threshold_pct"] == 87
    assert saved["fps"] == 7
    assert saved["resolution"] == "960x540"


def test_access_request_permissions_are_not_granted_and_declined_request_can_resubmit(tmp_path: Path) -> None:
    db = Database(tmp_path / "access-requests.db")
    role = db.upsert_role(
        "camera_viewer", "Оператор просмотра",
        pages=["camera", "profile"],
        permissions=["camera:view", "profile:self"],
    )
    assert role["name"] == "camera_viewer"

    request = db.request_user_access(
        first_name="Ирина",
        last_name="Тестова",
        email="irina@example.test",
        password="InitialPass123!",
        requested_role="Оператор камер",
        requested_permissions=["camera:view", "profile:self"],
    )
    assert request["account_status"] == "pending"
    assert request["role"] == ""
    assert request["permissions"] == []
    assert request["requested_role_label"] == "Оператор камер"
    assert set(request["requested_permissions"]) == {"camera:view", "profile:self"}

    declined = db.decline_user(request["id"])
    assert declined is not None and declined["account_status"] == "declined"

    resubmitted = db.request_user_access(
        first_name="Ирина",
        last_name="Тестова",
        email="irina@example.test",
        password="UpdatedPass123!",
        requested_role="Оператор контроля",
        requested_permissions=["camera:view"],
    )
    assert resubmitted["id"] == request["id"]
    assert resubmitted["account_status"] == "pending"
    assert resubmitted["role"] == ""
    assert resubmitted["requested_role_label"] == "Оператор контроля"
    assert resubmitted["requested_permissions"] == ["camera:view"]

    approved = db.approve_user(request["id"], role="camera_viewer")
    assert approved is not None
    assert approved["account_status"] == "approved"
    assert approved["role"] == "camera_viewer"
    assert approved["permissions"] == ["camera:view", "profile:self"]


def test_scrypt_password_hashing_and_verification() -> None:
    pw_hash = hash_password("SuperSecret123!")
    assert pw_hash.startswith("scrypt$")
    assert verify_password("SuperSecret123!", pw_hash) is True
    assert verify_password("WrongPassword", pw_hash) is False


def test_db_users_pending_approval_and_rbac_roles(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    _demo_roles(db)
    assert db.has_any_user() is False

    # Сотрудник подаёт заявку через веб-портал (Data Plane) -> статус pending
    req = db.request_user_access(
        first_name="Анна",
        last_name="Петрова",
        email="anna@factory.ru",
        password="StrongPass123!",
        requested_role="staff",
        linked_person_name="Анна Петрова",
    )
    assert req["account_status"] == "pending"
    assert "password_hash" not in req

    # До подтверждения в Control Plane логин возвращает статус pending (бэкенд не выдаст сессию)
    auth_pending = db.authenticate_user("anna@factory.ru", "StrongPass123!")
    assert auth_pending is not None and auth_pending["account_status"] == "pending"

    # Админ в локальной консоли Cerberus.exe подтверждает аккаунт с ролью staff
    approved = db.approve_user(req["id"], role="staff")
    assert approved is not None
    assert approved["account_status"] == "approved"
    assert approved["role"] == "staff"

    token = db.create_session(req["id"], remember=True)
    assert db.get_user_by_token(token)["email"] == "anna@factory.ru"

    # Блокировка из Control Plane сразу отзывает активные сессии с причиной blocked
    blocked = db.block_user(req["id"])
    assert blocked is not None and blocked["account_status"] == "blocked"
    assert db.get_user_by_token(token) is None
    assert db.inspect_token_status(token) == (None, "blocked")


def test_db_people_attendance_personal_summary_and_cameras(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    person = db.upsert_person("Константин", "Петров", group_name="Цех №1", email="k@factory.ru")
    assert person["full_name"] == "Константин Петров"
    # Фиксируем ожидаемое время для тестовой группы, не полагаясь на шаблон категории.
    employee_days = {
        key: {**day, "start": "08:30"}
        for key, day in db.get_schedule_for_group("Сотрудники")["days"].items()
    }
    db.upsert_schedule("Цех №1", employee_days, category="employee", configured=True)

    early = db.record_attendance(
        "Константин Петров",
        camera_id="cam-1",
        confidence=0.95,
        work_start_hour=8,
        work_start_minute=30,
        event_dt=datetime(2026, 4, 15, 8, 10),
    )
    assert early["status"] == "Присутствует"
    assert early["is_late"] is False

    late = db.record_attendance(
        "Константин Петров",
        camera_id="cam-1",
        confidence=0.92,
        work_start_hour=8,
        work_start_minute=30,
        event_dt=datetime(2026, 4, 16, 8, 47),
    )
    assert late["status"] == "Опоздал"
    assert late["is_late"] is True

    out = db.mark_checkout(late["id"], checkout_hhmm="15:20")
    assert out is not None and out["check_out"] == "15:20" and out["status"] == "Вышел"

    summary = db.get_personal_attendance_summary("Константин Петров", today_str="2026-04-16")
    assert summary["today_status"] == "Опоздал(а)"
    assert summary["is_late_today"] is True
    assert summary["late_days"] == 1
    assert summary["on_time_days"] == 1

    # Камеры Control Plane
    cams = CameraRegistry(db)
    assert len(cams.list_cameras()) >= 1
    added = cams.add_camera("КПП Запад", "Склад", "1")
    assert added["zone"] == "Склад"
    assert cams.delete_camera(added["id"]) is True


def test_modules_rbac_vault_backup_presence_and_health(tmp_path: Path) -> None:
    db = Database(tmp_path / "rbac.db")
    _demo_roles(db)
    by_name = {r["name"]: r for r in db.list_roles()}
    assert "analytics:read" in by_name["analytics_operator"]["permissions"]
    assert "camera:view" not in by_name["analytics_operator"]["permissions"]
    assert "camera:view" in by_name["security"]["permissions"]
    assert "reports:generate" not in by_name["security"]["permissions"]
    assert by_name["employee"]["self_scoped"] is True
    assert by_name["staff"]["self_scoped"] is True
    assert by_name["security"]["self_scoped"] is False
    assert by_name["staff"]["landing"] == "index.html"
    assert by_name["security"]["landing"] == "camera.html"

    # 2. PresenceTracker (1 раз зашёл -> 2 раз ушёл)
    assert PresenceTracker.next_state(False) == (True, "Зашёл")
    assert PresenceTracker.next_state(True) == (False, "Ушёл")

    # 3. SecretsVault (ротация AES/HMAC + маскирование)
    vault = SecretsVault(tmp_path / ".env")
    st1 = vault.rotate_aes_key()
    st2 = vault.rotate_hmac_key()
    assert st1["aes_configured"] == "1"
    assert st2["hmac_configured"] == "1"
    assert st2["FACECORE_AES_KEY"].startswith("••••••••")
    assert st2["FACECORE_HMAC_KEY"].startswith("••••••••")

    # 4. Облачная БД (SQLite по умолчанию + проверка незаполненного Yandex YDB)
    sqlite_res = check_cloud_connection(CloudDBConfig(backend="sqlite", sqlite_path=tmp_path / "local.db"))
    assert sqlite_res["ok"] is True
    ydb_res = check_cloud_connection(CloudDBConfig(backend="yandex_ydb", sqlite_path=tmp_path / "local.db"))
    assert ydb_res["ok"] is False

    # 5. Бэкап и мониторинг здоровья
    db_file = tmp_path / "cerberus.db"
    db_file.write_bytes(b"SQLite-test")
    bkp = create_local_backup(tmp_path / "backups", db_file, {"people": [], "attendance": []})
    assert Path(bkp["json_path"]).exists()
    assert len(list_local_backups(tmp_path / "backups")) == 1

    health = collect_system_health(repo_root=tmp_path, cv2_ok=False, ml_ok=False, web_running=False)
    assert "cpu_pct" in health and "ram_pct" in health and "disk_free_gb" in health


def test_dashboard_analytics_exports_and_path_traversal(tmp_path: Path) -> None:
    people = [
        {"id": 1, "full_name": "Иван Иванов", "group_name": "10 класс", "active": True},
        {"id": 2, "full_name": "Мария Смирнова", "group_name": "10 класс", "active": True},
    ]
    rows = [
        {"date": "2026-04-16", "name": "Иван Иванов", "group": "10 класс", "check_in": "08:05", "check_out": "—", "status": "Присутствует"},
        {"date": "2026-04-16", "name": "Мария Смирнова", "group": "10 класс", "check_in": "08:45", "check_out": "—", "status": "Опоздал"},
        {"date": "2026-04-15", "name": "Мария Смирнова", "group": "10 класс", "check_in": "08:50", "check_out": "14:00", "status": "Опоздал"},
    ]

    dash = compute_dashboard_stats(people, rows, today_str="2026-04-16")
    assert dash["kpi"]["total_people"] == 2
    assert dash["kpi"]["came_today"] == 2
    assert dash["kpi"]["late_today"] == 1

    analytics = compute_analytics_payload(people, rows)
    assert analytics["clusters"]["larks"]["count"] >= 1
    assert analytics["clusters"]["owls"]["count"] >= 1

    html_report = build_printable_html_report("<script>alert(1)</script>", ["Имя"], [["<b>Иван</b>"]])
    assert "<script>" not in html_report
    assert "&lt;script&gt;" in html_report

    csv_bytes = build_csv_bytes(["Имя"], [["Иван"]], excel_bom=True)
    assert csv_bytes.startswith("\ufeff".encode("utf-8"))

    front = tmp_path / "frontend"
    front.mkdir()
    (front / "index.html").write_text("<h1>OK</h1>", encoding="utf-8")
    assert safe_resolve_static(front, "index.html") is not None
    assert safe_resolve_static(front, "../../etc/passwd") is None


# ---------------------------------------------------------------------------
# 2. Интеграционные HTTP-тесты Data Plane Flask API (RBAC + Control Plane 403)
# ---------------------------------------------------------------------------


class _StubMLService:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.recent_camera_events = []

        class _DummyHealth:
            def heartbeat(self, cam_id: str) -> None:
                return None

        self.health = _DummyHealth()

    def register_person_with_photo(self, first_name: str, last_name: str, frame: Any, **kwargs: Any) -> Dict[str, Any]:
        person = self.db.upsert_person(first_name=first_name, last_name=last_name, group_name=kwargs.get("group_name", "Цех"))
        return {"ok": True, "person": person, "doppelganger_warning": None}

    def recognize_frame(self, frame: Any, camera_id: str = "cam-1", with_extras: bool = False) -> Dict[str, Any]:
        rec = self.db.record_attendance("Иван Иванов", camera_id=camera_id, confidence=0.97)
        ev = {"status": "matched", "name": "Иван Иванов", "confidence": 0.97, "attendance": rec}
        self.recent_camera_events.insert(0, ev)
        return ev

    def remove_person_everywhere(self, person_id: int) -> bool:
        return self.db.delete_person(person_id) is not None

    def get_cameras_grid(self) -> Dict[str, Any]:
        return {"cameras": [{"camera_id": "cam-1", "online": True}]}

    def get_reid_map(self) -> Dict[str, Any]:
        return {"nodes": [], "edges": [], "sessions": []}

    def get_audit_table(self) -> Dict[str, Any]:
        return {"entries": [], "chain_valid": True}

    def get_pwa_sync(self) -> Dict[str, Any]:
        return {"schema_version": "5.0", "known_people": []}

    def export_mysql_blobs(self) -> bytes:
        return b"[]"

    def run_emergency_purge(self) -> Dict[str, Any]:
        self.db.clear_all_people()
        return {"purged": True}

    def get_metrics(self) -> Dict[str, Any]:
        return {"total_requests": 1, "p95_ms": 12.0}


def _make_test_app(tmp_path: Path):
    from backend.app import create_app

    front = tmp_path / "frontend"
    (front / "css").mkdir(parents=True)
    (front / "js").mkdir(parents=True)
    (front / "index.html").write_text("<html>Cerberus</html>", encoding="utf-8")
    (front / "css" / "style.css").write_text("body { margin: 0; }", encoding="utf-8")
    (front / "js" / "main.js").write_text("console.log('ok');", encoding="utf-8")
    (front / "manifest.json").write_text('{"name":"Cerberus"}', encoding="utf-8")

    cfg = BackendConfig(
        project_root=tmp_path,
        frontend_dir=front,
        data_dir=tmp_path,
        host="127.0.0.1",
        port=5000,
        debug=False,
        max_upload_mb=10,
        cors_allowed_origins=["http://127.0.0.1:5000"],
        db_backend="sqlite",
        sqlite_path=tmp_path / "app.db",
        database_url="",
        ydb_endpoint="",
        ydb_database="",
        ydb_access_token="",
        ydb_sa_key_file="",
        mysql_host="127.0.0.1",
        mysql_port=3306,
        mysql_user="",
        mysql_password="",
        mysql_database="cerberus",
        faces_db_path=tmp_path / "faces.json",
        use_aes_encryption=False,
        work_start_hour=8,
        work_start_minute=30,
        max_bot_token="",
        telegram_bot_token="",
        telegram_chat_id="",
        smtp_host="",
        smtp_port=587,
        smtp_user="",
        smtp_password="",
        onnx_model_path="",
    )
    db = Database(cfg.sqlite_path)
    _demo_roles(db)
    app = create_app(config=cfg, db=db, ml=_StubMLService(db))
    return app, db


def test_flask_v5_static_rbac_and_control_plane_isolation(tmp_path: Path) -> None:
    pytest.importorskip("flask")
    app, db = _make_test_app(tmp_path)
    client = app.test_client()

    # 1. Статика CSS/JS/manifest отдаётся 200 OK с корректными MIME-типами
    assert client.get("/").status_code == 200
    css_res = client.get("/css/style.css")
    assert css_res.status_code == 200 and "text/css" in css_res.content_type
    js_res = client.get("/js/main.js")
    assert js_res.status_code == 200 and "javascript" in js_res.content_type
    assert client.get("/manifest.json").status_code == 200
    assert client.get("/api/system/architecture").status_code == 200
    assert client.get("/api/dashboard").status_code == 401

    # 2. Заявка на доступ через сайт -> логин блокируется до одобрения в Cerberus.exe
    r_req = client.post(
        "/api/auth/request-access",
        json={
            "first_name": "Ольга",
            "last_name": "Уборщица",
            "email": "olga@factory.ru",
            "password": "StaffPassword123!",
            "requested_role": "staff",
            "linked_person_name": "Ольга Уборщица",
        },
    )
    assert r_req.status_code == 201
    pending_uid = r_req.get_json()["request"]["id"]

    blocked_login = client.post("/api/auth/login", json={"email": "olga@factory.ru", "password": "StaffPassword123!"})
    assert blocked_login.status_code == 403

    # 3. Заводим людей и записи посещаемости в БД (имитация Control Plane)
    db.upsert_person("Иван", "Иванов", group_name="Цех №1")
    db.upsert_person("Ольга", "Уборщица", group_name="Хозблок")
    db.record_attendance("Иван Иванов", camera_id="КПП-1", confidence=0.95, work_start_hour=8, work_start_minute=30)
    db.record_attendance("Ольга Уборщица", camera_id="КПП-1", confidence=0.96, work_start_hour=8, work_start_minute=30)

    # 4. Одобряем 3 роли через Control Plane (db.approve_user)
    db.approve_user(pending_uid, "staff")
    mgr = db.create_user("Пётр", "Начальник", "boss@factory.ru", "BossPass123!", role="analytics_operator", account_status="approved")
    sec = db.create_user("Сергей", "Охранник", "guard@factory.ru", "GuardPass123!", role="security", account_status="approved")

    # Для проверки нескольких RBAC-ролей используем отдельные Bearer-сессии.
    staff_tok = db.create_session(pending_uid)
    mgr_tok = db.create_session(mgr["id"])
    sec_tok = db.create_session(sec["id"])

    staff_h = {"Authorization": f"Bearer {staff_tok}"}
    mgr_h = {"Authorization": f"Bearer {mgr_tok}"}
    sec_h = {"Authorization": f"Bearer {sec_tok}"}

    # 5. Персонал (Уборщица): видит ТОЛЬКО свой статус /api/my-attendance и свои строки, НЕ видит камеры/аналитику/чужих
    my_att = client.get("/api/my-attendance", headers=staff_h)
    assert my_att.status_code == 200
    assert my_att.get_json()["summary"]["today_status"] in ("Вовремя", "Опоздал(а)")
    own_rows = client.get("/api/attendance?search=Иван", headers=staff_h).get_json()["items"]
    assert all(r["name"] == "Ольга Уборщица" for r in own_rows)
    # dashboard:self даёт доступ только к персональной версии дашборда.
    staff_dashboard = client.get("/api/dashboard", headers=staff_h)
    assert staff_dashboard.status_code == 200
    assert client.get("/api/analytics", headers=staff_h).status_code == 403
    assert client.get("/api/cameras/grid", headers=staff_h).status_code == 403
    assert client.get("/api/people", headers=staff_h).status_code == 403

    # 6. Начальник: видит аналитику и отчёты, НЕ видит живые камеры
    assert client.get("/api/dashboard", headers=mgr_h).status_code == 200
    assert client.get("/api/analytics", headers=mgr_h).status_code == 200
    assert client.post("/api/reports/generate", json={"report_type": "summary"}, headers=mgr_h).status_code == 201
    assert client.get("/api/cameras/grid", headers=mgr_h).status_code == 403

    # 7. Охранник: видит камеры и общий журнал, НЕ видит аналитику и отчёты
    assert client.get("/api/cameras/grid", headers=sec_h).status_code == 200
    assert client.get("/api/attendance", headers=sec_h).status_code == 200
    assert client.get("/api/analytics", headers=sec_h).status_code == 403
    assert client.post("/api/reports/generate", json={"report_type": "summary"}, headers=sec_h).status_code == 403

    # 8. Control Plane Isolation: ЛЮБЫЕ админ-изменения с веб-сайта жёстко блокируются 403!
    for method, url, body in (
        ("PUT", "/api/settings", {"confidenceThreshold": 80}),
        ("POST", "/api/people", {"first_name": "Хакер", "last_name": "Веб"}),
        ("POST", "/api/users", {"first_name": "Хакер", "email": "h@x.ru", "password": "Password123!"}),
        ("POST", "/api/cameras", {"name": "FakeCam", "zone": "X"}),
        ("POST", "/api/emergency/purge", {}),
    ):
        res = client.open(url, method=method, json=body, headers=mgr_h)
        assert res.status_code == 403, f"Expected 403 for {method} {url}, got {res.status_code}"
        assert CONTROL_PLANE_ONLY_MESSAGE in res.get_json().get("error", "")


def test_no_unregistered_login_blocked_kickout_and_wifi_lan_guard(tmp_path: Path) -> None:
    from modules.web_portal.controller import _ip_priority

    # 1. Проверка фильтра подсети Wi-Fi / LAN и приоритета IP-адресов
    assert is_private_lan_ip("127.0.0.1") is True
    assert is_private_lan_ip("192.168.1.42") is True
    assert is_private_lan_ip("192.168.137.1") is True  # Windows Hotspot
    assert is_private_lan_ip("10.0.0.15") is True
    assert is_private_lan_ip("172.16.4.8") is True
    assert is_private_lan_ip("::ffff:192.168.0.12") is True
    assert is_private_lan_ip("8.8.8.8") is False
    assert is_private_lan_ip("93.184.216.34") is False
    assert _ip_priority("192.168.137.1") < _ip_priority("192.168.1.50") < _ip_priority("192.168.56.1")

    pytest.importorskip("flask")
    app, db = _make_test_app(tmp_path)
    client = app.test_client()

    # 2. Вход без регистрации отключён даже на пустой базе
    status_res = client.get("/api/auth/status")
    assert status_res.status_code == 200
    assert status_res.get_json()["needs_setup"] is False

    bypass_res = client.post(
        "/api/auth/setup-admin",
        json={"first_name": "Гость", "email": "guest@site.ru", "password": "Password123!"},
    )
    assert bypass_res.status_code == 403

    # 3. Зарегистрированный -> одобренный -> вошедший -> заблокированный -> мгновенный 401 account_blocked на /api/auth/me!
    req = db.request_user_access("Максим", "Орлов", "max@company.ru", "StrongPass123!", requested_role="employee")
    db.approve_user(req["id"], role="employee")
    login_res = client.post("/api/auth/login", json={"email": "max@company.ru", "password": "StrongPass123!"})
    assert login_res.status_code == 200
    tok = db.create_session(req["id"])
    headers = {"Authorization": f"Bearer {tok}"}

    assert client.get("/api/auth/me", headers=headers).status_code == 200

    # Админ нажимает «Блок» в Cerberus.exe
    db.block_user(req["id"])

    # При обновлении страницы /api/auth/me сразу отдаёт 401 + code=account_blocked
    me_after_block = client.get("/api/auth/me", headers=headers)
    assert me_after_block.status_code == 401
    me_body = me_after_block.get_json()
    assert me_body["code"] == "account_blocked"
    assert me_body["blocked"] is True

    # Повторный вход с паролем тоже возвращает 403 + code=account_blocked
    relogin = client.post("/api/auth/login", json={"email": "max@company.ru", "password": "StrongPass123!"})
    assert relogin.status_code == 403
    assert relogin.get_json()["code"] == "account_blocked"
    assert relogin.get_json()["blocked"] is True


def test_ydb_official_driver_config_and_web_modes(tmp_path: Path, monkeypatch) -> None:
    import types
    from modules.database import providers as db_providers
    from modules.database.providers import (
        DEFAULT_YDB_DATABASE,
        DEFAULT_YDB_ENDPOINT,
        CloudDBConfig,
        _build_ydb_driver_config,
        _clean_pem_private_key,
        _format_ydb_error_ru,
        _mint_yandex_iam_token_via_https,
    )
    from modules.web_portal.controller import WebServerController

    # 0. Проверка очистки заголовка Yandex Cloud перед PEM-ключом
    raw_pem = "PLEASE DO NOT REMOVE THIS LINE! Yandex.Cloud SA Key ID abc\n-----BEGIN PRIVATE KEY-----\nBODY\n-----END PRIVATE KEY-----\n"
    assert _clean_pem_private_key(raw_pem).startswith("-----BEGIN PRIVATE KEY-----")

    # 1. Создаём валидный тестовый key.json сервисного аккаунта Yandex Cloud
    sa_file = tmp_path / "key.json"
    sa_file.write_text(
        json.dumps(
            {
                "id": "ajej9auvfoivqn891hua",
                "service_account_id": "ajeth40omic49kn1fb94",
                "private_key": raw_pem,
            }
        ),
        encoding="utf-8",
    )

    # Мокаем PyJWT + HTTPS-ответ Yandex IAM, чтобы проверить HTTPS-обмен key.json -> iamToken и кэширование
    fake_jwt = types.ModuleType("jwt")
    jwt_calls = []

    def _fake_encode(payload, key, algorithm=None, headers=None):
        jwt_calls.append({"payload": payload, "key": key, "alg": algorithm, "headers": headers})
        return "signed.jwt.token"

    fake_jwt.encode = _fake_encode  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jwt", fake_jwt)

    http_calls = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"iamToken": "t1.fresh_iam_token", "expiresAt": "2099-01-01T00:00:00Z"}).encode("utf-8")

    def _fake_urlopen(req, timeout=None, context=None):
        http_calls.append({"url": req.full_url, "body": json.loads(req.data.decode("utf-8"))})
        return _FakeResp()

    monkeypatch.setattr(db_providers.urllib.request, "urlopen", _fake_urlopen)
    db_providers._IAM_TOKEN_CACHE.clear()

    tok1 = _mint_yandex_iam_token_via_https(sa_file)
    tok2 = _mint_yandex_iam_token_via_https(sa_file)
    assert tok1 == "t1.fresh_iam_token"
    assert tok2 == "t1.fresh_iam_token"
    assert len(http_calls) == 1  # второй вызов взят из кэша!
    assert http_calls[0]["url"] == "https://iam.api.cloud.yandex.net/iam/v1/tokens"
    assert jwt_calls[0]["alg"] == "PS256"
    assert jwt_calls[0]["headers"] == {"kid": "ajej9auvfoivqn891hua"}
    assert jwt_calls[0]["key"].startswith("-----BEGIN PRIVATE KEY-----")

    # 2. Проверяем _build_ydb_driver_config с grpc_options (обход прокси на порту 2135)
    captured: dict = {}

    class _FakeDriverConfig:
        def __init__(self, endpoint, database, credentials=None, root_certificates=None, grpc_options=None):
            captured["endpoint"] = endpoint
            captured["database"] = database
            captured["credentials"] = credentials
            captured["root_certificates"] = root_certificates
            captured["grpc_options"] = grpc_options

    fake_ydb = types.ModuleType("ydb")
    fake_ydb.DriverConfig = _FakeDriverConfig  # type: ignore[attr-defined]
    fake_ydb.load_ydb_root_certificate = lambda: b"FAKE_YDB_ROOT_CERT"  # type: ignore[attr-defined]
    fake_ydb.AccessTokenCredentials = lambda tok: ("access_token_creds", tok)  # type: ignore[attr-defined]
    fake_ydb.credentials_from_env_variables = lambda: ("env_creds", os.environ.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS"))  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "ydb", fake_ydb)

    cfg = CloudDBConfig(
        backend="yandex_ydb",
        sqlite_path=tmp_path / "test.db",
        ydb_endpoint=DEFAULT_YDB_ENDPOINT,
        ydb_database=DEFAULT_YDB_DATABASE,
        ydb_sa_key_file=str(sa_file),
    )
    _build_ydb_driver_config(fake_ydb, cfg)

    assert captured["endpoint"] == DEFAULT_YDB_ENDPOINT
    assert captured["database"] == DEFAULT_YDB_DATABASE
    assert captured["root_certificates"] == b"FAKE_YDB_ROOT_CERT"
    assert captured["credentials"] == ("access_token_creds", "t1.fresh_iam_token")
    assert ("grpc.enable_http_proxy", 0) in (captured["grpc_options"] or [])
    assert os.environ.get("YDB_SERVICE_ACCOUNT_KEY_FILE_CREDENTIALS") == str(sa_file.resolve())

    # 3. Русские подсказки для PERMISSION_DENIED и DEADLINE_EXCEEDED
    assert "ydb.editor" in _format_ydb_error_ru("PERMISSION_DENIED: access denied", DEFAULT_YDB_ENDPOINT)
    assert "2135" in _format_ydb_error_ru("DEADLINE_EXCEEDED:Deadline Exceeded", DEFAULT_YDB_ENDPOINT)

    # 4. Режимы контроллера веб-портала: lan (Одна Wi-Fi сеть) vs public (Для всех)
    ctrl = WebServerController(tmp_path)
    st_lan = ctrl.set_access_mode("lan")
    assert st_lan["access_mode"] == "lan"
    assert st_lan["host"] == "0.0.0.0"

    st_pub = ctrl.set_access_mode("public")
    assert st_pub["access_mode"] == "public"
    assert st_pub["host"] == "0.0.0.0"


def test_camera_sync_from_desktop_app_to_web_portal_and_rbac(tmp_path: Path) -> None:
    import time as _time

    pytest.importorskip("flask")
    app, db = _make_test_app(tmp_path)
    client = app.test_client()

    # Добавляем камеру в общую БД (как делает Cerberus.exe через CameraRegistry)
    camera = db.add_camera("КПП Северный", zone="Северная проходная", source="0")
    camera_id = str(camera["id"])
    camera2 = db.add_camera("КПП Южный", zone="Южная проходная", source="1")
    camera2_id = str(camera2["id"])
    db.record_attendance("Анна Смирнова", camera_id="КПП Северный", confidence=0.93, work_start_hour=8, work_start_minute=30)

    sec = db.create_user("Олег", "Охранник", "sec_cam@factory.ru", "GuardPass123!", role="security", account_status="approved")
    emp = db.create_user("Игорь", "Сотрудник", "emp_cam@factory.ru", "EmpPass123!", role="employee", account_status="approved")

    sec_tok = db.create_session(sec["id"])
    emp_tok = db.create_session(emp["id"])
    sec_h = {"Authorization": f"Bearer {sec_tok}"}
    emp_h = {"Authorization": f"Bearer {emp_tok}"}

    # RBAC: без токена -> 401, сотрудник -> 403, охранник -> 200
    assert client.get("/api/camera/live-state").status_code == 401
    assert client.get("/api/camera/live-frame").status_code == 401
    assert client.get("/api/camera/live-state", headers=emp_h).status_code == 403
    assert client.post("/api/camera/server-start", json={}, headers=emp_h).status_code == 403

    # Имитируем активный поток от Cerberus.exe в desktop_data/live_bridge
    bridge_dir = (Path(__file__).resolve().parent.parent / "desktop_data" / "live_bridge").resolve()
    bridge_dir.mkdir(parents=True, exist_ok=True)
    frame_file = bridge_dir / f"live_web_{camera_id}.jpg"
    meta_file = bridge_dir / f"live_web_meta_{camera_id}.json"
    frame_file2 = bridge_dir / f"live_web_{camera2_id}.jpg"
    meta_file2 = bridge_dir / f"live_web_meta_{camera2_id}.json"
    fake_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    fake_jpg2 = b"\xff\xd8\xff\xe1\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    try:
        frame_file.write_bytes(fake_jpg)
        frame_file2.write_bytes(fake_jpg2)
        meta_file2.write_text(
            json.dumps({
                "active": True, "camera_id": int(camera2_id), "source": "desktop_app",
                "camera_index": 1, "camera_label": "КПП Южный · Южная проходная",
                "faces": 0, "matched_name": "", "matched_action": "",
                "confidence_pct": 0, "latency_ms": 14, "updated_at": _time.time(),
            }),
            encoding="utf-8",
        )
        meta_file.write_text(
            json.dumps(
                {
                    "active": True,
                    "camera_id": int(camera_id),
                    "source": "desktop_app",
                    "camera_index": 0,
                    "camera_label": "КПП Северный · Северная проходная",
                    "faces": 1,
                    "matched_name": "Анна Смирнова",
                    "matched_action": "Зашёл",
                    "confidence_pct": 93,
                    "latency_ms": 19,
                    "updated_at": _time.time(),
                }
            ),
            encoding="utf-8",
        )

        st_res = client.get(f"/api/camera/live-state?camera_id={camera_id}", headers=sec_h)
        assert st_res.status_code == 200
        st = st_res.get_json()
        assert st["active"] is True
        assert st["source"] == "desktop_app"
        assert st["matched_name"] == "Анна Смирнова"
        assert any(c["name"] == "КПП Северный" for c in st["configured_cameras"])

        # Кадр отдаётся напрямую с заголовком Bearer без getUserMedia
        fr_res = client.get(f"/api/camera/live-frame?camera_id={camera_id}", headers=sec_h)
        assert fr_res.status_code == 200
        assert fr_res.mimetype == "image/jpeg"
        assert fr_res.data == fake_jpg

        # Нажатие «Запустить» на сайте при активной камере Cerberus.exe подключается к её потоку
        start_res = client.post("/api/camera/server-start", json={"camera_id": camera_id}, headers=sec_h)
        assert start_res.status_code == 200
        assert start_res.get_json()["active"] is True
        assert start_res.get_json()["source"] == "desktop_app"

        # Второй поток использует собственные кадр и метаданные, не перезаписывая первый.
        st2 = client.get(f"/api/camera/live-state?camera_id={camera2_id}", headers=sec_h).get_json()
        fr2 = client.get(f"/api/camera/live-frame?camera_id={camera2_id}", headers=sec_h)
        assert st2["camera_label"] == "КПП Южный · Южная проходная"
        assert fr2.status_code == 200 and fr2.data == fake_jpg2
        assert fr_res.data == fake_jpg

        # /api/camera/log подтягивает распознавания из общей БД Cerberus.exe
        log_res = client.get("/api/camera/log", headers=sec_h)
        assert log_res.status_code == 200
        assert any(ev["name"] == "Анна Смирнова" for ev in log_res.get_json()["events"])
    finally:
        for p in (frame_file, meta_file, frame_file2, meta_file2):
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass


def test_high_fps_etag_web_photo_sync_and_clean_db_labels(tmp_path: Path, monkeypatch: Any) -> None:
    import time as _time

    pytest.importorskip("flask")
    desktop_dir = tmp_path / "desktop_data"
    monkeypatch.setenv("FACEACCESS_DESKTOP_DATA_DIR", str(desktop_dir))
    monkeypatch.setenv("DB_BACKEND", "sqlite")

    app, db = _make_test_app(tmp_path)
    client = app.test_client()

    sec = db.create_user("Олег", "Охранник", "sec_sync@factory.ru", "GuardPass123!", role="security", account_status="approved")
    emp = db.create_user("Игорь", "Сотрудник", "emp_sync@factory.ru", "EmpPass123!", role="employee", account_status="approved")
    sec_tok = db.create_session(sec["id"])
    emp_tok = db.create_session(emp["id"])
    sec_h = {"Authorization": f"Bearer {sec_tok}"}
    emp_h = {"Authorization": f"Bearer {emp_tok}"}

    # 1. Имитируем HD-кадр от Cerberus.exe и проверяем ETag / 304 Not Modified (высокий FPS без лишнего трафика)
    camera_id = str(db.list_cameras()[0]["id"])
    bridge_dir = desktop_dir / "live_bridge"
    bridge_dir.mkdir(parents=True, exist_ok=True)
    fake_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
    (bridge_dir / f"live_web_{camera_id}.jpg").write_bytes(fake_jpg)
    (bridge_dir / f"live_web_meta_{camera_id}.json").write_text(
        json.dumps(
            {
                "active": True,
                "source": "desktop_app",
                "camera_index": 0,
                "camera_label": "Главный вход HD",
                "frame_width": 1280,
                "frame_height": 720,
                "faces": 1,
                "matched_name": "Иван Иванов",
                "matched_action": "Зашёл",
                "confidence_pct": 95,
                "latency_ms": 14,
                "updated_at": _time.time(),
            }
        ),
        encoding="utf-8",
    )

    r1 = client.get(f"/api/camera/live-frame?camera_id={camera_id}", headers=sec_h)
    assert r1.status_code == 200
    etag = r1.headers.get("ETag")
    assert etag
    r2 = client.get("/api/camera/live-frame", headers={**sec_h, "If-None-Match": etag})
    assert r2.status_code == 304
    assert r2.data == b""

    # 2. Снимок с веб-сайта (`POST /api/camera/server-snap`) сохраняет JPEG и кладёт событие в web_inbox для Cerberus.exe
    snap_res = client.post("/api/camera/server-snap", json={"camera_id": camera_id, "manual": True}, headers=sec_h)
    assert snap_res.status_code == 200
    snap_body = snap_res.get_json()
    assert snap_body["synced_to_desktop"] is True
    assert snap_body["snapshot_url"].startswith("/api/camera/snapshot/web_")

    inbox_files = list((desktop_dir / "web_inbox").glob("*.json"))
    assert len(inbox_files) == 1
    evt = json.loads(inbox_files[0].read_text(encoding="utf-8"))
    assert Path(evt["photo_path"]).is_file()

    # 3. Защита маршрута снимков (RBAC + запрет path traversal)
    assert client.get(snap_body["snapshot_url"]).status_code == 401
    assert client.get(snap_body["snapshot_url"], headers=emp_h).status_code == 403
    assert client.get(snap_body["snapshot_url"], headers=sec_h).status_code == 200
    assert client.get("/api/camera/snapshot/../../etc/passwd", headers=sec_h).status_code == 400

    # 4. Проверяем, что /api/system/about при SQLite не подмешивает поля Yandex YDB
    about_res = client.get("/api/system/about", headers=sec_h)
    assert about_res.status_code == 200
    about_data = about_res.get_json()
    assert about_data["db_backend"] == "sqlite"
    assert "ydb_name" not in about_data


def test_retention_settings_file_default_7_and_custom_31_days(tmp_path: Path) -> None:
    from datetime import timezone
    from modules.database import (
        ensure_retention_settings_file,
        load_retention_settings,
        run_database_retention_cleanup,
    )

    db = Database(tmp_path / "retention.db")
    db.upsert_person("Иван", "Петров", group_name="Цех")
    db.add_camera("КПП", zone="Вход", source="0")

    now_ref = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    # 3 записи: 40 дней назад, 15 дней назад и 2 дня назад
    db.record_attendance("Иван Петров", camera_id="cam-1", event_dt=datetime(2026, 5, 6, 9, 0))
    db.record_attendance("Иван Петров", camera_id="cam-1", event_dt=datetime(2026, 5, 31, 9, 0))
    db.record_attendance("Иван Петров", camera_id="cam-1", event_dt=datetime(2026, 6, 13, 9, 0))

    settings_file = tmp_path / "cerberus_settings.json"
    ensure_retention_settings_file(settings_file)
    default_cfg = load_retention_settings(settings_file)
    assert default_cfg.auto_cleanup_enabled is True
    assert default_cfg.retention_days == 7

    # Меняем в файле срок с 7 на 31 день — 15-дневная запись должна остаться, 40-дневная удалиться
    raw = json.loads(settings_file.read_text(encoding="utf-8"))
    raw["retention_days"] = 31
    settings_file.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")

    res_31 = run_database_retention_cleanup(db, settings_file, now=now_ref)
    assert res_31["retention_days"] == 31
    assert res_31["deleted_attendance"] == 1
    remaining_31 = [r["date"] for r in db.list_attendance(limit=100)]
    assert "2026-05-06" not in remaining_31
    assert "2026-05-31" in remaining_31
    assert "2026-06-13" in remaining_31

    # Возвращаем 7 дней — 15-дневная запись теперь удаляется, а 2-дневная и люди/камеры сохраняются
    raw["retention_days"] = 7
    settings_file.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")

    res_7 = run_database_retention_cleanup(db, settings_file, now=now_ref)
    assert res_7["retention_days"] == 7
    assert res_7["deleted_attendance"] == 1
    remaining_7 = [r["date"] for r in db.list_attendance(limit=100)]
    assert remaining_7 == ["2026-06-13"]
    assert len(db.list_people()) == 1
    assert len(db.list_cameras()) >= 1






# ---------------------------------------------------------------------------
# 3. Усиленная безопасность сессий: хеширование, миграция, cookie, CSRF, HTTPS
# ---------------------------------------------------------------------------


def test_session_tokens_are_hashed_at_rest_and_password_change_revokes_other_sessions(tmp_path: Path) -> None:
    db = Database(tmp_path / "session-security.db")
    user = db.create_user(
        "Мария", "Соколова", "session-security@example.test",
        "InitialPass123!", role="analytics_operator", account_status="approved",
    )
    current_token = db.create_session(user["id"])
    other_token = db.create_session(user["id"])

    with sqlite3.connect(db.sqlite_path) as conn:
        stored = {row[0] for row in conn.execute("SELECT token FROM sessions WHERE user_id = ?", (user["id"],))}
    assert current_token not in stored
    assert other_token not in stored
    assert all(len(value) == 64 for value in stored)

    assert db.change_user_password(
        user["id"], "InitialPass123!", "UpdatedPass123!", current_token=current_token,
    ) is True
    assert db.authenticate_user(user["email"], "UpdatedPass123!") is not None
    assert db.authenticate_user(user["email"], "InitialPass123!") is None
    assert db.get_user_by_token(current_token) is not None
    assert db.get_user_by_token(other_token) is None


def test_existing_plaintext_session_tokens_are_migrated_once(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy-sessions.db"
    raw_token = "legacy-session-token-that-must-not-remain-in-the-database"
    now = datetime.now().astimezone().isoformat()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                first_name TEXT NOT NULL, last_name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE, phone TEXT DEFAULT '',
                role TEXT NOT NULL DEFAULT 'employee',
                account_status TEXT NOT NULL DEFAULT 'approved',
                requested_role TEXT NOT NULL DEFAULT 'employee',
                linked_person_name TEXT DEFAULT '',
                password_hash TEXT NOT NULL, created_at TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE sessions (
                token TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                revoked_reason TEXT NOT NULL DEFAULT ''
            )"""
        )
        conn.execute(
            """INSERT INTO users
            (id, first_name, last_name, email, phone, role, account_status,
             requested_role, linked_person_name, password_hash, created_at)
            VALUES (1, 'Тест', 'Пользователь', 'legacy@example.test', '', 'legacy_role',
                    'approved', 'legacy_role', '', ?, ?)""",
            (hash_password("LegacyPass123!"), now),
        )
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at, expires_at, revoked_reason) VALUES (?, 1, ?, '2099-01-01T00:00:00+00:00', '')",
            (raw_token, now),
        )

    db = Database(db_path)
    assert db.get_user_by_token(raw_token)["email"] == "legacy@example.test"
    with sqlite3.connect(db_path) as conn:
        stored = conn.execute("SELECT token FROM sessions").fetchone()[0]
        migration_count = conn.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version = 'session_tokens_sha256_v1'"
        ).fetchone()[0]
    assert stored != raw_token
    assert len(stored) == 64
    assert migration_count == 1

    # Повторный запуск Database не хеширует отпечаток повторно.
    Database(db_path)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT token FROM sessions").fetchone()[0] == stored


def test_browser_login_uses_httponly_cookie_csrf_guard_and_logout(tmp_path: Path) -> None:
    pytest.importorskip("flask")
    app, db = _make_test_app(tmp_path)
    user = db.create_user(
        "Анна", "Тестова", "cookie@example.test",
        "CookiePass123!", role="analytics_operator", account_status="approved",
    )
    other_token = db.create_session(user["id"])
    client = app.test_client()
    origin = "http://127.0.0.1:5000"
    base = {"base_url": origin}

    login = client.post(
        "/api/auth/login",
        json={"email": user["email"], "password": "CookiePass123!", "remember": True},
        **base,
    )
    assert login.status_code == 200
    assert "token" not in login.get_json()
    set_cookie = login.headers.get("Set-Cookie", "")
    assert "HttpOnly" in set_cookie
    assert "SameSite=Strict" in set_cookie
    assert "Max-Age=1209600" in set_cookie

    cookie_token = client.get_cookie("cerberus_session", domain="127.0.0.1")
    assert cookie_token is not None
    with sqlite3.connect(db.sqlite_path) as conn:
        stored = conn.execute(
            "SELECT token FROM sessions WHERE user_id = ?", (user["id"],)
        ).fetchall()
    assert all(row[0] != cookie_token.value for row in stored)

    me = client.get("/api/auth/me", **base)
    assert me.status_code == 200
    assert me.get_json()["user"]["email"] == user["email"]

    csrf = client.post(
        "/api/auth/change-password",
        json={"old_password": "CookiePass123!", "new_password": "ChangedPass123!"},
        **base,
    )
    assert csrf.status_code == 403
    assert csrf.get_json()["code"] == "csrf_rejected"

    changed = client.post(
        "/api/auth/change-password",
        json={"old_password": "CookiePass123!", "new_password": "ChangedPass123!"},
        headers={"Origin": origin},
        **base,
    )
    assert changed.status_code == 200
    assert db.get_user_by_token(other_token) is None
    assert client.get("/api/auth/me", **base).status_code == 200

    logout = client.post("/api/auth/logout", headers={"Origin": origin}, **base)
    assert logout.status_code == 200
    assert "Max-Age=0" in logout.headers.get("Set-Cookie", "")
    assert client.get("/api/auth/me", **base).status_code == 401


def test_https_enforcement_and_security_headers(tmp_path: Path, monkeypatch: Any) -> None:
    pytest.importorskip("flask")
    monkeypatch.setenv("CERBERUS_REQUIRE_HTTPS", "1")
    app, _ = _make_test_app(tmp_path)
    client = app.test_client()

    insecure = client.get("/api/health", base_url="http://127.0.0.1:5000")
    assert insecure.status_code == 426
    assert insecure.get_json()["code"] == "https_required"

    secure = client.get("/api/health", base_url="https://127.0.0.1:5000")
    assert secure.status_code == 200
    assert secure.headers.get("Strict-Transport-Security")
    assert secure.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert secure.headers.get("X-Content-Type-Options") == "nosniff"



def test_login_rate_limit_blocks_repeated_bad_passwords(tmp_path: Path) -> None:
    pytest.importorskip("flask")
    app, db = _make_test_app(tmp_path)
    user = db.create_user(
        "Дмитрий", "Проверка", "ratelimit@example.test",
        "CorrectPass123!", role="analytics_operator", account_status="approved",
    )
    client = app.test_client()
    for _ in range(8):
        failed = client.post(
            "/api/auth/login",
            json={"email": user["email"], "password": "WrongPass123!"},
            base_url="http://127.0.0.1:5000",
        )
        assert failed.status_code == 401

    limited = client.post(
        "/api/auth/login",
        json={"email": user["email"], "password": "CorrectPass123!"},
        base_url="http://127.0.0.1:5000",
    )
    assert limited.status_code == 429
    assert limited.get_json()["code"] == "rate_limited"
    assert limited.headers["Retry-After"] == "900"

    db.clear_login_failures(user["email"], "127.0.0.1", include_ip=True)
    success = client.post(
        "/api/auth/login",
        json={"email": user["email"], "password": "CorrectPass123!"},
        base_url="http://127.0.0.1:5000",
    )
    assert success.status_code == 200
    assert "token" not in success.get_json()



# ---------------------------------------------------------------------------
# 4. Regression tests: dynamic permission scopes must override role metadata
# ---------------------------------------------------------------------------


def test_dynamic_rbac_enforces_data_scope_from_permissions_not_role_flags(tmp_path: Path) -> None:
    pytest.importorskip("flask")
    app, db = _make_test_app(tmp_path)
    db.record_attendance("Alice Example", event_dt=datetime(2026, 1, 5, 8, 15))
    db.record_attendance("Bob Example", event_dt=datetime(2026, 1, 5, 8, 45))

    # self_scoped=False не должен расширять read_self до доступа ко всему журналу.
    db.upsert_role(
        "self_reader", "Личный просмотр", pages=["dashboard", "attendance", "profile"],
        permissions=["dashboard:self", "attendance:read_self", "attendance:export", "profile:self"],
        self_scoped=False,
    )
    alice = db.create_user(
        "Alice", "Example", "alice@example.test", "AlicePass123!",
        role="self_reader", account_status="approved", linked_person_name="Alice Example",
    )
    alice_headers = {"Authorization": "Bearer " + db.create_session(alice["id"])}
    client = app.test_client()

    journal = client.get("/api/attendance", headers=alice_headers)
    assert journal.status_code == 200
    assert {row["name"] for row in journal.get_json()["items"]} == {"Alice Example"}
    assert journal.get_json()["self_scoped"] is True

    dashboard = client.get("/api/dashboard", headers=alice_headers)
    assert dashboard.status_code == 200
    assert dashboard.get_json()["mode"] == "self"

    exported = client.get("/api/attendance/export", headers=alice_headers)
    assert exported.status_code == 200
    export_text = exported.get_data(as_text=True)
    assert "Alice Example" in export_text
    assert "Bob Example" not in export_text

    # self_scoped=True не должен урезать роль с явным attendance:read_all.
    db.upsert_role(
        "org_reader", "Общий просмотр", pages=["dashboard", "attendance"],
        permissions=["dashboard:read", "attendance:read_all", "attendance:export"],
        self_scoped=True,
    )
    org_reader = db.create_user(
        "Carol", "Operator", "carol@example.test", "CarolPass123!",
        role="org_reader", account_status="approved",
    )
    org_reader_headers = {"Authorization": "Bearer " + db.create_session(org_reader["id"])}
    all_rows = client.get("/api/attendance", headers=org_reader_headers)
    assert all_rows.status_code == 200
    assert {row["name"] for row in all_rows.get_json()["items"]} == {"Alice Example", "Bob Example"}
    assert all_rows.get_json()["self_scoped"] is False
    org_dashboard = client.get("/api/dashboard", headers=org_reader_headers)
    assert org_dashboard.status_code == 200
    assert org_dashboard.get_json()["mode"] == "organization"

    # Наличие входа само по себе не даёт доступ к посещаемости.
    db.upsert_role("profile_only", "Только профиль", pages=["profile"], permissions=["profile:self"])
    profile_user = db.create_user(
        "Dave", "User", "dave@example.test", "DavePass123!",
        role="profile_only", account_status="approved",
    )
    profile_headers = {"Authorization": "Bearer " + db.create_session(profile_user["id"])}
    assert client.get("/api/attendance", headers=profile_headers).status_code == 403
    assert client.get("/api/my-attendance", headers=profile_headers).status_code == 403
    assert client.get("/api/dashboard", headers=profile_headers).status_code == 403
    assert client.get("/api/settings", headers=profile_headers).status_code == 403
    pwa = client.get("/api/pwa/sync", headers=profile_headers)
    assert pwa.status_code == 403
    assert pwa.get_json()["control_plane_only"] is True



def test_data_plane_accepts_freeform_access_request_but_blocks_role_administration(tmp_path: Path) -> None:
    pytest.importorskip("flask")
    app, db = _make_test_app(tmp_path)
    client = app.test_client()

    response = client.post(
        "/api/auth/request-access",
        json={
            "first_name": "Новая",
            "last_name": "Пользователь",
            "email": "new-access@example.test",
            "password": "NewAccess123!",
            "requested_role": "Оператор проходной",
            "requested_permissions": ["camera:view", "attendance:read_self"],
        },
    )
    assert response.status_code == 201
    request_data = response.get_json()["request"]
    assert request_data["account_status"] == "pending"
    assert request_data["role"] == ""
    assert request_data["permissions"] == []
    assert request_data["requested_role_label"] == "Оператор проходной"
    assert set(request_data["requested_permissions"]) == {"camera:view", "attendance:read_self"}

    assert client.get("/api/roles").status_code == 403
    assert client.post("/api/roles", json={"name": "not_allowed", "label": "Not allowed"}).status_code == 403
    assert client.get("/api/permissions").status_code == 403
    assert client.get("/api/permissions/public").status_code == 200


def test_public_access_request_cannot_choose_another_person_attendance_identity(tmp_path: Path) -> None:
    pytest.importorskip("flask")
    app, db = _make_test_app(tmp_path)
    db.upsert_role(
        "employee", "Сотрудник", pages=["dashboard", "attendance"],
        permissions=["dashboard:self", "attendance:read_self"], self_scoped=True,
    )
    client = app.test_client()
    response = client.post(
        "/api/auth/request-access",
        json={
            "first_name": "Новый",
            "last_name": "Сотрудник",
            "email": "new-employee@example.test",
            "password": "NewEmployee123!",
            "requested_role": "employee",
            "linked_person_name": "Director Secret",
        },
    )
    assert response.status_code == 201
    user = next(u for u in db.list_users() if u["email"] == "new-employee@example.test")
    assert user["linked_person_name"] == "Новый Сотрудник"

def test_group_schedule_category_supports_english_names_and_exact_post_token():
    assert infer_base_category("Security") == "Охранник"
    assert infer_base_category("Manager") == "Начальник"
    assert infer_base_category("Staff") == "Персонал"
    assert infer_base_category("Employee") == "Сотрудники"
    assert infer_base_category("Пост охраны") == "Охранник"
    assert infer_base_category("Постоянный персонал") == "Персонал"
