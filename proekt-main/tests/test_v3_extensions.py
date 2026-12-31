"""
Автотесты надстройки `face_recognizer` v3.0 (мульти-камера, 152-ФЗ, ускорение, Re-ID, MAX-бот, контракты).
===========================================================================================================

Запуск вместе с тестами ядра:
    pytest -v
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pytest

import face_recognizer.core as core
from face_recognizer import (
    BotCommandRouter,
    CameraConfig,
    CameraHealthMonitor,
    CameraRateLimiter,
    CameraRegistry,
    ConsoleAdapter,
    DeduplicationEngine,
    DetectionResult,
    FaceBox,
    FramePrefetcher,
    FrameQueue,
    LiveFaceTracker,
    MatchResult,
    MaxAdapter,
    NoOpEventBus,
    QualityReport,
    ReIDPipeline,
    SecurityIntegrityError,
    SessionTracker,
    SpatialModel,
    TamperEvidentAuditLog,
    build_audit_table_payload,
    build_dashboard_card_payload,
    build_multicam_grid_payload,
    build_pwa_offline_bundle,
    build_reid_map_payload,
    compute_adaptive_threshold,
    compute_file_sha256,
    compute_iou,
    decrypt_database_bytes,
    emergency_purge,
    encode_faces_batch,
    encrypt_database_bytes,
    ensure_env_encryption_key,
    estimate_demographics,
    generate_aes256_key_b64,
    generate_explainability_heatmap,
    load_encrypted_database,
    pin_model_weights,
    save_encrypted_database,
    verify_model_weights,
    warmup_pipeline,
)


def _sharp_frame(seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.integers(70, 190, size=(200, 200, 3), dtype=np.uint8)


# ---------------------------------------------------------------------------
# Мульти-камера (пункты 1–7)
# ---------------------------------------------------------------------------


def test_multicam_registry_health_and_failover() -> None:
    reg = CameraRegistry()
    t0 = datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)
    reg.register_camera(CameraConfig("cam-1", "вход", zone="z1", priority=1, last_heartbeat=t0))
    reg.register_camera(CameraConfig("cam-2", "вход_резерв", zone="z1", priority=2, last_heartbeat=t0))
    spatial = SpatialModel()
    spatial.add_edge("cam-1", "cam-2", avg_travel_sec=15.0)

    monitor = CameraHealthMonitor(reg, spatial, heartbeat_interval_sec=10.0, offline_timeout_sec=30.0)
    # cam-2 отвечает, cam-1 замолчала на 45 секунд
    t1 = t0 + timedelta(seconds=45)
    monitor.heartbeat("cam-2", timestamp=t1)
    report = monitor.check_health(now=t1)

    assert "cam-1" in report["offline_cameras"]
    assert "cam-2" in report["active_cameras"]
    assert report["failover_map"]["cam-1"] == "cam-2"
    assert reg.get_camera("cam-1").is_active is False


def test_multicam_session_tracker_dedup_spatial_and_aggregation() -> None:
    reg = CameraRegistry()
    reg.register_camera(CameraConfig("cam-1", "вход", threshold_pct=82))
    reg.register_camera(CameraConfig("cam-2", "коридор"))
    reg.register_camera(CameraConfig("cam-3", "офис_101"))

    spatial = SpatialModel()
    spatial.add_edge("cam-1", "cam-2", avg_travel_sec=20.0, min_travel_sec=2.0)
    spatial.add_edge("cam-2", "cam-3", avg_travel_sec=20.0, min_travel_sec=2.0)

    tracker = SessionTracker(reg, spatial, DeduplicationEngine(window_sec=30.0), session_timeout_sec=300.0)
    t0 = datetime(2026, 6, 1, 9, 15, tzinfo=timezone.utc)

    r1 = tracker.record_sighting("Константин", "cam-1", 0.92, timestamp=t0)
    assert r1["is_new_session"] is True
    assert r1["deduplicated"] is False
    assert r1["predicted_next_cameras"][0]["camera_id"] == "cam-2"

    # Дубликат через 5 секунд подавляется
    r_dup = tracker.record_sighting("Константин", "cam-1", 0.91, timestamp=t0 + timedelta(seconds=5))
    assert r_dup["deduplicated"] is True

    # Нормальный переход cam-1 -> cam-2 через 60 секунд (та же сессия)
    r2 = tracker.record_sighting("Константин", "cam-2", 0.90, timestamp=t0 + timedelta(seconds=60))
    assert r2["is_new_session"] is False
    assert r2["anomaly"] is None

    # Аномальный прыжок cam-1 -> cam-3 (если вернуться на cam-1 и прыгнуть)
    r3 = tracker.record_sighting("Константин", "cam-1", 0.90, timestamp=t0 + timedelta(seconds=120))
    r_anom = tracker.record_sighting("Константин", "cam-3", 0.90, timestamp=t0 + timedelta(seconds=160))
    assert r_anom["anomaly"] is not None

    agg = tracker.aggregate_sessions("Константин")
    assert len(agg) == 1
    assert agg[0]["sightings_count"] == 5
    assert agg[0]["visited_cameras"] == ["cam-1", "cam-2", "cam-1", "cam-3"]


def test_multicam_frame_queue_drop_oldest_and_workers() -> None:
    fq = FrameQueue(max_per_camera=2)
    assert fq.push_frame("cam-1", "f1") is True
    assert fq.push_frame("cam-1", "f2") is True
    assert fq.push_frame("cam-1", "f3") is False  # Вытеснен самый старый f1

    seen: list[str] = []
    fq.start_workers(lambda item: seen.append(item.frame), num_workers=1)
    import time

    time.sleep(0.12)
    fq.stop_workers()
    assert seen == ["f2", "f3"]
    assert fq.stats()["dropped_total"] == 1


# ---------------------------------------------------------------------------
# Вектор 1: Безопасность (152-ФЗ)
# ---------------------------------------------------------------------------


def test_security_hash_chain_and_hmac_tamper_detection() -> None:
    log = TamperEvidentAuditLog(hmac_secret="test-secret-key")
    log.append("matched", "Александр", 0.95, camera_id="cam-1")
    log.append("unknown", None, 0.0, camera_id="cam-2")
    ok, err = log.verify_integrity()
    assert ok is True and err is None

    # Имитируем подделку истории в середине лога
    log._records[0]["name"] = "Злоумышленник"
    ok2, err2 = log.verify_integrity()
    assert ok2 is False
    assert err2 is not None


def test_security_model_weight_pinning(tmp_path: Path) -> None:
    weights = tmp_path / "arcface.onnx"
    manifest = tmp_path / "weights.sha256.json"
    weights.write_bytes(b"trusted-model-weights-v1")

    pinned = pin_model_weights("ArcFace", weights, manifest)
    assert pinned == compute_file_sha256(weights)
    assert verify_model_weights("ArcFace", weights, manifest) is True

    # Supply-chain подмена файла весов
    weights.write_bytes(b"tampered-model-weights-evil")
    with pytest.raises(SecurityIntegrityError):
        verify_model_weights("ArcFace", weights, manifest)


def test_security_emergency_purge_wipes_file_and_memory(tmp_path: Path) -> None:
    db_file = tmp_path / "faces_db.json"
    db_file.write_text('{"secret": [1, 2, 3]}', encoding="utf-8")
    mem_db: dict[str, Any] = {"Александр": {"embeddings": [np.ones(4, dtype=np.float32)]}}

    res = emergency_purge(db_file, database=mem_db, passes=2)
    assert res["purged"] is True
    assert not db_file.exists()
    assert mem_db == {}


def test_security_rate_limiter_per_camera() -> None:
    limiter = CameraRateLimiter(max_requests_per_sec=2.0, window_sec=1.0)
    assert limiter.allow("cam-1", now_monotonic=10.0) == (True, 0.0)
    assert limiter.allow("cam-1", now_monotonic=10.2) == (True, 0.0)
    allowed, retry = limiter.allow("cam-1", now_monotonic=10.3)
    assert allowed is False and retry > 0.0
    # Другая камера не заблокирована
    assert limiter.allow("cam-2", now_monotonic=10.3) == (True, 0.0)
    # После истечения окна снова разрешено
    assert limiter.allow("cam-1", now_monotonic=11.1) == (True, 0.0)


def test_security_aes256_gcm_roundtrip_and_env_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("cryptography")
    key = generate_aes256_key_b64()
    raw = b'{"people": {"Alex": [0.1, 0.2]}}'
    enc = encrypt_database_bytes(raw, key_b64=key)
    assert b"Alex" not in enc
    assert decrypt_database_bytes(enc, key_b64=key) == raw

    # Неверный ключ должен ломать аутентификацию GCM
    wrong_key = generate_aes256_key_b64()
    with pytest.raises(SecurityIntegrityError):
        decrypt_database_bytes(enc, key_b64=wrong_key)

    enc_path = tmp_path / "faces_db.json.enc"
    db = {"Александр": {"embeddings": [np.array([1.0, 0.0, 0.0], dtype=np.float32)], "model_name": "ArcFace"}}
    save_encrypted_database(db, enc_path, key_b64=key)
    loaded = load_encrypted_database(enc_path, key_b64=key)
    assert "Александр" in loaded

    monkeypatch.delenv("FACECORE_AES_KEY", raising=False)
    env_file = tmp_path / ".env"
    assert ensure_env_encryption_key(env_file) is True
    assert "FACECORE_AES_KEY=" in env_file.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Вектор 2: Производительность
# ---------------------------------------------------------------------------


def test_performance_adaptive_threshold_strict_on_blur() -> None:
    sharp_q = QualityReport(True, laplacian_variance=220.0, brightness=125.0, face_width=140, face_height=140)
    blurry_q = QualityReport(False, laplacian_variance=10.0, brightness=30.0, face_width=40, face_height=40)

    t_sharp = compute_adaptive_threshold(sharp_q, model_name="ArcFace")
    t_blurry = compute_adaptive_threshold(blurry_q, model_name="ArcFace")
    assert t_sharp == pytest.approx(0.68, abs=0.01)
    assert t_blurry < t_sharp
    assert t_blurry >= 0.49


def test_performance_batch_warmup_and_prefetch(monkeypatch: pytest.MonkeyPatch) -> None:
    vec = np.ones(512, dtype=np.float32) / np.sqrt(512.0)

    class _MockOnnx:
        def encode_batch(self, crops: Any) -> list[np.ndarray]:
            return [vec for _ in crops]

        def encode_single(self, crop: Any) -> np.ndarray:
            return vec

    crops = [_sharp_frame(1), _sharp_frame(2), _sharp_frame(3)]
    out = encode_faces_batch(crops, onnx_engine=_MockOnnx())  # type: ignore[arg-type]
    assert len(out) == 3

    warm = warmup_pipeline(onnx_engine=_MockOnnx())  # type: ignore[arg-type]
    assert warm["warmed_up"] is True and warm["engine"] == "onnx"

    prefetched = list(FramePrefetcher(["frame_0", "frame_1", "frame_2"], buffer_size=2))
    assert prefetched == ["frame_0", "frame_1", "frame_2"]


# ---------------------------------------------------------------------------
# Вектор 3: Re-ID, Explainable AI, Age/Gender, MAX-бот, IoU tracking и контракты
# ---------------------------------------------------------------------------


def test_advanced_iou_live_face_tracker() -> None:
    b1 = FaceBox(50, 50, 100, 100)
    b1_moved = FaceBox(58, 52, 100, 100)
    b2 = FaceBox(260, 40, 90, 90)
    assert compute_iou(b1, b1_moved) > 0.7
    assert compute_iou(b1, b2) == 0.0

    tracker = LiveFaceTracker(iou_threshold=0.3, max_missed_frames=2)
    t_frame1 = tracker.update([b1, b2], names=["Константин", None], confidences=[0.9, 0.0])
    assert len(t_frame1) == 2
    first_id = t_frame1[0].track_id

    # На 2-м кадре лицо сдвинулось, но track_id и имя сохранились
    t_frame2 = tracker.update([b1_moved])
    matched = [t for t in t_frame2 if t.track_id == first_id][0]
    assert matched.person_name == "Константин"


def test_advanced_explainability_and_demographics(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _sharp_frame(32)
    box = FaceBox(40, 40, 110, 110)

    heatmap = generate_explainability_heatmap(frame, face_box=box, camera_id="cam-1")
    assert heatmap.overlay_png_b64 is not None
    assert len(heatmap.focus_regions) >= 2

    class _FakeDF:
        def analyze(self, **kwargs: Any) -> list[dict[str, Any]]:
            return [{"age": 19, "dominant_gender": "Man", "gender": {"Man": 98.5, "Woman": 1.5}}]

    monkeypatch.setattr("face_recognizer.advanced.DeepFace", _FakeDF())
    demo = estimate_demographics(frame, face_box=box)
    assert demo.available is True
    assert demo.badge_label == "19, M"


def test_advanced_max_bot_adapter_and_all_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = ConsoleAdapter()
    audit = TamperEvidentAuditLog(hmac_secret="bot-secret")
    audit.append("unknown", None, 0.0, camera_id="cam-1")
    db_file = tmp_path / "bot_db.json"
    db_file.write_text("{}", encoding="utf-8")
    db: dict[str, Any] = {}

    vec = np.ones(512, dtype=np.float32) / np.sqrt(512.0)
    monkeypatch.setattr(core, "detect_face", lambda *a, **kw: DetectionResult(True, [FaceBox(20, 20, 120, 120)]))
    monkeypatch.setattr(core, "encode_face", lambda *a, **kw: vec)

    router = BotCommandRouter(adapter, db, audit, db_path=db_file)
    assert "Зарегистрирован" in router.handle_command("chat-1", "/add Константин", image=_sharp_frame())["text"]
    assert "Константин" in router.handle_command("chat-1", "/people")["text"]
    assert "Статистика" in router.handle_command("chat-1", "/stats")["text"]
    assert "cam-1" in router.handle_command("chat-1", "/unknown")["text"]

    csv_doc = router.handle_command("chat-1", "/export")
    assert csv_doc["type"] == "document" and csv_doc["filename"] == "audit_log.csv"

    # Двухшаговое подтверждение /purge
    warn = router.handle_command("chat-1", "/purge")
    assert "CONFIRM" in warn["text"] and db_file.exists()
    done = router.handle_command("chat-1", "/purge CONFIRM")
    assert "purged=True" in done["text"] and not db_file.exists()

    # Проверка голого MaxAdapter (без live-сети)
    max_adapter = MaxAdapter()
    stub_resp = max_adapter.send_text("chat-max", "Привет из MAX")
    assert stub_resp["adapter"] == "max" and stub_resp["mode"] == "stub"


def test_contracts_reid_pipeline_and_frontend_payloads(monkeypatch: pytest.MonkeyPatch) -> None:
    reg = CameraRegistry()
    reg.register_camera(CameraConfig("cam-1", "вход"))
    reg.register_camera(CameraConfig("cam-2", "коридор"))
    spatial = SpatialModel()
    spatial.add_edge("cam-1", "cam-2", avg_travel_sec=20.0)
    tracker = SessionTracker(reg, spatial)
    audit = TamperEvidentAuditLog(hmac_secret="contract-secret")
    health = CameraHealthMonitor(reg, spatial)
    reid = ReIDPipeline(reg, spatial, tracker, audit, CameraRateLimiter(10.0), health)

    vec = np.ones(512, dtype=np.float32) / np.sqrt(512.0)
    monkeypatch.setattr(core, "detect_face", lambda *a, **kw: DetectionResult(True, [FaceBox(30, 30, 120, 120)]))
    monkeypatch.setattr(core, "encode_face", lambda *a, **kw: vec)
    db = {"Константин": {"embeddings": [vec], "model_name": "ArcFace"}}

    out = reid.process_frame(_sharp_frame(), "cam-1", db, use_adaptive_threshold=False, threshold_override=0.82)
    assert out["status"] == "matched"
    assert out["adaptive_threshold_used"] == pytest.approx(0.82)
    assert out["reid"]["session_id"] is not None

    match = MatchResult(True, "Константин", 0.94, 0.04, 0.68, "matched", camera_id="cam-1", box=FaceBox(30, 30, 120, 120))
    card = build_dashboard_card_payload(match)
    reid_map = build_reid_map_payload(reg, spatial, tracker)
    grid = build_multicam_grid_payload(reg, health)
    audit_tbl = build_audit_table_payload(audit)
    pwa_bundle = build_pwa_offline_bundle(db, audit, reg)

    assert card["identity"]["signal"] == "OPEN"
    assert len(reid_map["cameras"]) == 2 and len(reid_map["sessions"]) == 1
    assert len(grid["grid_cameras"]) == 2
    assert audit_tbl["integrity_verified"] is True
    assert pwa_bundle["offline_capable"] is True

    bus = NoOpEventBus()
    bus.publish("recognition", card)
    assert len(bus.events) == 1
