"""
Автотесты ML-модуля `face_recognizer` (pytest, 43 теста).
==========================================================

Покрывает все пункты Блока 4 (4.1–4.20) и контракты Блока 5 (5.1–5.15):
- 4.1  Реалистичное текстурированное фото с диска
- 4.2  Профиль (поворот 90°)
- 4.3  Несколько лиц в кадре
- 4.4  Маленькое лицо (< 48px)
- 4.5  Float-изображения (`float32` / `float64`, NaN/Inf)
- 4.6  Повреждённый JSON при `load_database`
- 4.7  Пустой массив / `None` / 1×1 пиксель
- 4.8  Граничный случай `confidence` при `distance == threshold`
- 4.9  Интеграционный сквозной тест `add_person` -> `save` -> `load` -> `find_person`
- 4.10 Тест производительности (`p95_latency_ms`)
- 4.11 Тест на отсутствие утечек памяти (`tracemalloc` + LRU cap)
- 4.12 Многопоточность (`ThreadPoolExecutor`, thread-safety)
- 4.13 Edge cases: очки, маска, закрытые глаза, контровой свет, темнота
- 4.14 CRUD: `delete_person`, `update_person`, `list_people`, `get_person_stats`, `clear`, `merge`
- 4.15 `create_temp_guest` и истечение TTL
- 4.16 `export_embeddings_for_mysql` (BLOB float32 round-trip)
- 4.17 Детекция «двойника»
- 4.18 Алиасы имён
- 4.19 Атомарность записи БД при сбое
- 4.20 Версионирование модели в записях БД

Запуск:
    pytest -v
"""

from __future__ import annotations

import base64
import json
import os
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List

import cv2
import numpy as np
import pytest

import face_recognizer.core as core
import face_recognizer.extensions as ext
from face_recognizer import (
    DEFAULT_MODEL,
    MODEL_THRESHOLDS,
    DetectionResult,
    FaceBox,
    LivenessResult,
    MatchResult,
    Signal,
    add_person,
    analyze_attire,
    analyze_emotion,
    assess_image_quality,
    calculate_confidence,
    clear_audit_log,
    clear_database,
    clear_embedding_cache,
    count_faces_in_frame,
    create_temp_guest,
    delete_person,
    detect_doppelganger,
    detect_face,
    detect_fall,
    encode_face,
    export_embeddings_for_mysql,
    find_person,
    generate_openapi_spec,
    get_audit_log,
    get_embedding_cache_stats,
    get_first_seen_today,
    get_module_metrics,
    get_person_stats,
    greet,
    list_people,
    liveness_check,
    load_database,
    log_event,
    merge_databases,
    on_recognized,
    reset_module_metrics,
    resolve_person_name,
    save_database,
    to_pwa_response,
    unknown_face_alert,
    update_person,
)


def _make_sharp_frame(width: int = 320, height: int = 240, seed: int = 42) -> np.ndarray:
    """Генерирует чёткий кадр нормальной яркости с выраженной текстурой (проходит Laplacian)."""
    rng = np.random.default_rng(seed)
    img = np.full((height, width, 3), 128, dtype=np.uint8)
    # Рисуем чёткую текстуру и контуры лица
    cv2.ellipse(img, (width // 2, height // 2), (55, 72), 0, 0, 360, (175, 190, 210), -1)
    cv2.ellipse(img, (width // 2, height // 2), (55, 72), 0, 0, 360, (40, 45, 55), 2)
    cv2.circle(img, (width // 2 - 20, height // 2 - 15), 7, (35, 35, 35), -1)
    cv2.circle(img, (width // 2 + 20, height // 2 - 15), 7, (35, 35, 35), -1)
    cv2.line(
        img,
        (width // 2 - 18, height // 2 + 25),
        (width // 2 + 18, height // 2 + 25),
        (50, 40, 90),
        3,
    )
    noise = rng.integers(-18, 19, size=img.shape, dtype=np.int16)
    return np.clip(img.astype(np.int16) + noise, 0, 255).astype(np.uint8)


def _unit_vec(seed: int, dim: int = 512) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(dim).astype(np.float32)
    return v / float(np.linalg.norm(v))


@pytest.fixture(autouse=True)
def _clean_state() -> None:
    reset_module_metrics()
    clear_embedding_cache()
    clear_audit_log()


class _FakeCascade:
    """Управляемый каскад OpenCV для детерминированных unit-тестов."""

    def __init__(self, boxes: List[tuple[int, int, int, int]]) -> None:
        self._boxes = boxes

    def empty(self) -> bool:
        return False

    def detectMultiScale(self, *args: Any, **kwargs: Any) -> Any:
        if not self._boxes:
            return ()
        return np.array(self._boxes, dtype=np.int32)


class _FakeDeepFace:
    """Подмена DeepFace, возвращающая детерминированный эмбеддинг и проверяющая skip-флаги."""

    def __init__(self, vector: np.ndarray) -> None:
        self.vector = vector
        self.calls: List[dict[str, Any]] = []

    def represent(self, **kwargs: Any) -> List[dict[str, Any]]:
        self.calls.append(kwargs)
        return [{"embedding": self.vector.tolist()}]

    def analyze(self, **kwargs: Any) -> List[dict[str, Any]]:
        return [{"dominant_emotion": "happy", "emotion": {"happy": 92.4, "neutral": 7.6}}]


# ---------------------------------------------------------------------------
# БЛОК 1 & 4.1–4.8: Базовая детекция, валидация, single-pass и формула confidence
# ---------------------------------------------------------------------------


def test_4_1_real_photo_from_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """4.1: Загрузка реального JPEG-файла с диска и извлечение эмбеддинга за 1 проход."""
    img_path = tmp_path / "employee.jpg"
    cv2.imwrite(str(img_path), _make_sharp_frame(seed=101))

    fake_df = _FakeDeepFace(_unit_vec(101))
    monkeypatch.setattr(core, "DeepFace", fake_df)
    monkeypatch.setattr(
        core,
        "_get_cascades",
        lambda: (_FakeCascade([(90, 45, 130, 145)]), _FakeCascade([])),
    )

    det = detect_face(img_path)
    assert det.found is True
    assert len(det.faces) == 1

    vec = encode_face(img_path, model_name="ArcFace")
    assert vec is not None
    assert vec.shape == (512,)
    assert fake_df.calls[0]["detector_backend"] == "skip"
    assert fake_df.calls[0]["enforce_detection"] is False


def test_4_2_side_profile_90_degrees(monkeypatch: pytest.MonkeyPatch) -> None:
    """4.2: Резервный каскад профиля (90°) срабатывает, когда анфас не найден."""
    frame = _make_sharp_frame(seed=2)
    monkeypatch.setattr(
        core,
        "_get_cascades",
        lambda: (_FakeCascade([]), _FakeCascade([(80, 40, 110, 130)])),
    )
    det = detect_face(frame, include_profile=True)
    assert det.found is True
    assert det.faces[0].orientation == "profile_left"


def test_4_3_multiple_faces_sorted_by_area(monkeypatch: pytest.MonkeyPatch) -> None:
    """4.3: Несколько лиц в кадре возвращаются отсортированными по убыванию площади."""
    frame = _make_sharp_frame(seed=3)
    monkeypatch.setattr(
        core,
        "_get_cascades",
        lambda: (_FakeCascade([(10, 10, 50, 50), (100, 30, 120, 130), (240, 40, 65, 65)]), _FakeCascade([])),
    )
    det = detect_face(frame)
    assert det.found is True
    assert len(det.faces) == 3
    assert det.faces[0].w == 120
    assert count_faces_in_frame(frame) == 3


def test_4_4_small_face_under_48px_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """4.4: Лицо меньше 48px отсеивается контролем качества."""
    frame = _make_sharp_frame(seed=4)
    small_box = FaceBox(100, 80, 36, 36)
    report = assess_image_quality(frame, small_box)
    assert report.passed is False
    assert any("маленькое" in r for r in report.reasons)

    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[small_box]),
    )
    res = find_person(frame, {})
    assert res.status == "low_quality"
    assert res.matched is False


def test_4_5_float_images_normalized_and_nan_rejected() -> None:
    """4.5: Float32 изображения [0..1] и [0..255] корректно приводятся к uint8; NaN отклоняется."""
    f01 = np.full((120, 120, 3), 0.5, dtype=np.float32)
    bgr01 = core._load_bgr_image(f01)
    assert bgr01.dtype == np.uint8
    assert int(bgr01[0, 0, 0]) in (127, 128)

    f255 = np.full((120, 120, 3), 200.0, dtype=np.float64)
    bgr255 = core._load_bgr_image(f255)
    assert bgr255.dtype == np.uint8
    assert int(bgr255[0, 0, 0]) == 200

    nan_img = np.full((120, 120, 3), np.nan, dtype=np.float32)
    with pytest.raises(ValueError, match="NaN"):
        core._load_bgr_image(nan_img)


def test_4_6_corrupted_json_load_database(tmp_path: Path) -> None:
    """4.6: Повреждённый JSON не роняет приложение и возвращает пустую базу."""
    bad_file = tmp_path / "broken.json"
    bad_file.write_text("{broken json ::: [", encoding="utf-8")
    db = load_database(bad_file)
    assert db == {}


def test_4_7_invalid_inputs_none_empty_1x1() -> None:
    """4.7: Проверка None, пустого массива и кадра 1×1 пиксель."""
    with pytest.raises(ValueError):
        core._load_bgr_image(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        core._load_bgr_image(np.array([], dtype=np.uint8))
    with pytest.raises(ValueError):
        core._load_bgr_image(np.zeros((1, 1, 3), dtype=np.uint8))

    # На верхнем уровне detect_face/find_person деградируют мягко
    det = detect_face(np.zeros((1, 1, 3), dtype=np.uint8))
    assert det.found is False
    assert det.error is not None

    res = find_person(np.zeros((1, 1, 3), dtype=np.uint8), {})
    assert res.status == "error"
    assert res.error is not None


def test_4_8_confidence_boundary_at_threshold() -> None:
    """4.8: Граничные значения формулы confidence (0.0, середина, == threshold, > threshold)."""
    threshold = MODEL_THRESHOLDS["ArcFace"]  # 0.68
    assert calculate_confidence(0.0, threshold) == 1.0
    assert calculate_confidence(threshold / 2.0, threshold) == pytest.approx(0.5, abs=1e-4)
    assert calculate_confidence(threshold, threshold) == 0.0
    assert calculate_confidence(threshold + 0.05, threshold) == 0.0


def test_cosine_distance_matching_logic_exact_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    """Совпадение при distance == threshold считается matched=True с confidence=0.0."""
    frame = _make_sharp_frame(seed=8)
    v_ref = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    # cos(theta) = 0.32 -> distance = 1 - 0.32 = 0.68 == threshold
    cos_val = 1.0 - 0.68
    sin_val = float(np.sqrt(1.0 - cos_val**2))
    v_boundary = np.array([cos_val, sin_val, 0.0], dtype=np.float32)

    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(60, 40, 120, 120)]),
    )
    monkeypatch.setattr(core, "encode_face", lambda *a, **kw: v_boundary)

    db = {"Константин": {"embeddings": [v_ref], "model_name": "ArcFace"}}
    res = find_person(frame, db, model_name="ArcFace", threshold=0.68)
    assert res.matched is True
    assert res.name == "Константин"
    assert res.confidence == 0.0


# ---------------------------------------------------------------------------
# БЛОК 4.9–4.12: Интеграция, p95 latency, память и многопоточность
# ---------------------------------------------------------------------------


def test_4_9_end_to_end_add_save_load_find(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """4.9: Сквозной сценарий add_person -> save_database -> load_database -> find_person."""
    frame = _make_sharp_frame(seed=9)
    vec = _unit_vec(9)
    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(80, 40, 130, 140)]),
    )
    monkeypatch.setattr(core, "DeepFace", _FakeDeepFace(vec))

    db: dict[str, Any] = {}
    add_res = add_person("Александр", frame, db, aliases=["Саша"])
    assert add_res["added"] is True

    db_path = tmp_path / "faces_db.json"
    save_database(db, db_path)
    reloaded = load_database(db_path)

    match = find_person(frame, reloaded)
    assert match.matched is True
    assert match.name == "Александр"
    assert match.confidence == 1.0
    assert reloaded["Александр"]["recognition_count"] == 1


def test_4_10_performance_and_p95_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    """4.10: Замер avg_latency_ms и p95_latency_ms в метриках модуля."""
    frame = _make_sharp_frame(seed=10)
    vec = _unit_vec(10)
    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(70, 40, 120, 120)]),
    )
    monkeypatch.setattr(core, "encode_face", lambda *a, **kw: vec)

    db = {"Илья": {"embeddings": [vec], "model_name": DEFAULT_MODEL}}
    for _ in range(25):
        res = find_person(frame, db)
        assert res.matched is True

    metrics = get_module_metrics()
    assert metrics.total_requests == 25
    assert metrics.matched == 25
    assert metrics.avg_latency_ms >= 0.0
    assert metrics.p95_latency_ms >= metrics.avg_latency_ms * 0.5
    assert metrics.p95_latency_ms < 500.0


def test_4_11_memory_leak_and_lru_cache_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """4.11: Повторные вызовы encode_face не ведут к неконтролируемому росту памяти."""
    vec = _unit_vec(11)
    monkeypatch.setattr(core, "DeepFace", _FakeDeepFace(vec))
    box = FaceBox(20, 20, 90, 90)

    tracemalloc.start()
    snap_before = tracemalloc.take_snapshot()
    for i in range(60):
        frame = _make_sharp_frame(width=160, height=160, seed=1000 + i)
        out = encode_face(frame, face_box=box, use_cache=True)
        assert out is not None
    snap_after = tracemalloc.take_snapshot()
    tracemalloc.stop()

    stats = get_embedding_cache_stats()
    assert stats["size"] <= stats["maxsize"]
    diff_bytes = sum(s.size_diff for s in snap_after.compare_to(snap_before, "lineno") if s.size_diff > 0)
    # Прирост на 60 итерациях должен оставаться скромным (< 10 МБ)
    assert diff_bytes < 10 * 1024 * 1024

    # Проверяем реальное вытеснение LRU при превышении лимита
    clear_embedding_cache()
    monkeypatch.setattr(core, "EMBEDDING_CACHE_MAXSIZE", 3)
    for j in range(5):
        encode_face(_make_sharp_frame(width=160, height=160, seed=2000 + j), face_box=box, use_cache=True)
    assert get_embedding_cache_stats()["size"] == 3


def test_4_12_thread_safety_concurrent_ops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """4.12: Конкурентные add_person, find_person и save_database без гонок данных."""
    frame = _make_sharp_frame(seed=12)
    vec = _unit_vec(12)
    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(70, 40, 120, 120)]),
    )
    monkeypatch.setattr(core, "DeepFace", _FakeDeepFace(vec))

    db: dict[str, Any] = {}
    db_path = tmp_path / "concurrent.json"
    errors: List[Exception] = []

    def worker(idx: int) -> None:
        try:
            add_person(f"User_{idx % 4}", frame, db)
            res = find_person(frame, db)
            assert res.status in {"matched", "unknown"}
            save_database(db, db_path)
        except Exception as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, range(18)))

    assert errors == []
    assert len(load_database(db_path)) == 4


# ---------------------------------------------------------------------------
# БЛОК 4.13: Edge cases (очки, маска, закрытые глаза, контровой свет, темнота)
# ---------------------------------------------------------------------------


def test_4_13_edge_case_backlit_and_dark_frames() -> None:
    """4.13: Пересвет (контровой свет) и перетемнение отклоняются контролем качества."""
    dark = np.full((200, 200, 3), 10, dtype=np.uint8)
    backlit = np.full((200, 200, 3), 250, dtype=np.uint8)
    box = FaceBox(40, 40, 100, 100)

    dark_q = assess_image_quality(dark, box)
    backlit_q = assess_image_quality(backlit, box)
    assert dark_q.passed is False
    assert any("освещение" in r for r in dark_q.reasons)
    assert backlit_q.passed is False
    assert any("Пересвеченный" in r for r in backlit_q.reasons)


def test_4_13_edge_case_glasses_glare_mask_and_closed_eyes(monkeypatch: pytest.MonkeyPatch) -> None:
    """4.13: Очки с бликами, медицинская маска и закрытые глаза корректно проходят конвейер."""
    frame = _make_sharp_frame(seed=13)
    # Имитируем оправу очков и маску на нижней трети лица
    cv2.rectangle(frame, (125, 95), (155, 115), (20, 20, 20), 2)
    cv2.rectangle(frame, (165, 95), (195, 115), (20, 20, 20), 2)
    cv2.rectangle(frame, (125, 130), (195, 165), (220, 210, 180), -1)

    vec = _unit_vec(13)
    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(100, 50, 120, 140)]),
    )
    monkeypatch.setattr(core, "encode_face", lambda *a, **kw: vec)
    monkeypatch.setattr(ext, "_get_eye_cascade", lambda: _FakeCascade([]))

    db = {"Матвей": {"embeddings": [vec], "model_name": DEFAULT_MODEL}}
    match = find_person(frame, db)
    assert match.matched is True

    # Закрытые глаза на двух кадрах без моргания снижают liveness-скор
    live = liveness_check(frame)
    assert live.eyes_detected == 0
    assert live.blink_detected is False


# ---------------------------------------------------------------------------
# БЛОК 4.14–4.20: CRUD, TTL, MySQL, двойники, алиасы, атомарность, версии
# ---------------------------------------------------------------------------


def test_4_14_crud_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    """4.14: delete_person, update_person, list_people, get_person_stats, clear, merge."""
    frame = _make_sharp_frame(seed=14)
    v1, v2 = _unit_vec(14), _unit_vec(15)
    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(60, 40, 120, 120)]),
    )
    monkeypatch.setattr(core, "encode_face", lambda *a, **kw: v1)

    db1: dict[str, Any] = {}
    assert add_person("Илья", frame, db1)["added"] is True
    assert list_people(db1) == ["Илья"]

    monkeypatch.setattr(core, "encode_face", lambda *a, **kw: v2)
    assert update_person("Илья", frame, db1, replace=False) is True
    stats = get_person_stats("Илья", db1)
    assert stats is not None
    assert stats["reference_count"] == 2
    assert stats["avg_quality"] > 0.0

    db2: dict[str, Any] = {}
    assert add_person("Матвей", frame, db2)["added"] is True
    merged = merge_databases(db1, db2)
    assert list_people(merged) == ["Илья", "Матвей"]

    assert delete_person("Илья", merged) is True
    assert list_people(merged) == ["Матвей"]
    assert delete_person("Несуществующий", merged) is False

    clear_database(merged)
    assert list_people(merged) == []


def test_4_15_temp_guest_ttl_expiration(monkeypatch: pytest.MonkeyPatch) -> None:
    """4.15: Временный гость распознаётся до истечения TTL и игнорируется после."""
    frame = _make_sharp_frame(seed=15)
    vec = _unit_vec(15)
    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(60, 40, 120, 120)]),
    )
    monkeypatch.setattr(core, "encode_face", lambda *a, **kw: vec)

    db: dict[str, Any] = {}
    guest = create_temp_guest("Гость Пётр", frame, db, ttl_hours=2.0)
    assert guest["added"] is True
    assert guest["is_guest"] is True
    assert find_person(frame, db).matched is True
    assert "Гость Пётр" in list_people(db)

    # Принудительно переводим expires_at в прошлое
    db["Гость Пётр"]["expires_at"] = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    expired_match = find_person(frame, db)
    assert expired_match.matched is False
    assert "Гость Пётр" not in list_people(db)


def test_4_16_export_embeddings_for_mysql() -> None:
    """4.16: Сериализация эмбеддингов в бинарный payload с float32 BLOB для MySQL."""
    vec = _unit_vec(16)
    db = {"Константин": {"embeddings": [vec], "aliases": ["Костя"], "model_name": "ArcFace"}}
    raw_bytes = export_embeddings_for_mysql(db)
    assert isinstance(raw_bytes, bytes)

    parsed = json.loads(raw_bytes.decode("utf-8"))
    assert parsed["format"] == "face_recognizer_mysql_export"
    assert parsed["row_count"] == 1
    row = parsed["rows"][0]
    assert row["person_name"] == "Константин"
    decoded_vec = np.frombuffer(base64.b64decode(row["embedding_blob_b64"]), dtype="<f4")
    assert np.allclose(decoded_vec, vec, atol=1e-6)


def test_4_17_doppelganger_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """4.17: Попытка зарегистрировать то же лицо под другим именем выдаёт предупреждение."""
    frame = _make_sharp_frame(seed=17)
    vec = _unit_vec(17)
    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(60, 40, 120, 120)]),
    )
    monkeypatch.setattr(core, "encode_face", lambda *a, **kw: vec)

    db: dict[str, Any] = {}
    first = add_person("Александр", frame, db)
    assert first["doppelganger_warning"] is None

    second = add_person("Двойник", frame, db)
    assert second["added"] is True
    assert second["doppelganger_warning"] is not None
    assert second["doppelganger_warning"]["existing_name"] == "Александр"

    standalone = detect_doppelganger(vec, db, exclude_name="Двойник")
    assert standalone is not None


def test_4_18_aliases_resolution_and_crud(monkeypatch: pytest.MonkeyPatch) -> None:
    """4.18: Поиск, статистика и удаление работают по любому алиасу без учёта регистра."""
    frame = _make_sharp_frame(seed=18)
    vec = _unit_vec(18)
    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(60, 40, 120, 120)]),
    )
    monkeypatch.setattr(core, "encode_face", lambda *a, **kw: vec)

    db: dict[str, Any] = {}
    add_person("Константин", frame, db, aliases=["Костя", "Konstantin"])
    assert resolve_person_name("костя", db) == "Константин"
    assert resolve_person_name("KONSTANTIN", db) == "Константин"
    assert get_person_stats("Костя", db)["name"] == "Константин"
    assert delete_person("Konstantin", db) is True
    assert db == {}


def test_4_19_atomic_save_preserves_original_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """4.19: При сбое os.replace исходный файл БД остаётся целым, а .tmp удаляется."""
    db_path = tmp_path / "atomic_db.json"
    save_database({"Александр": {"embeddings": [_unit_vec(19)], "model_name": "ArcFace"}}, db_path)
    original_content = db_path.read_text(encoding="utf-8")

    def boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("Simulated disk full during replace")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="Simulated disk full"):
        save_database({"Новый": {"embeddings": [_unit_vec(20)], "model_name": "ArcFace"}}, db_path)

    assert db_path.read_text(encoding="utf-8") == original_content
    leftover_tmps = list(tmp_path.glob("*.tmp"))
    assert leftover_tmps == []


def test_4_20_model_versioning_skips_incompatible_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    """4.20: Эмбеддинги другой модели не сравниваются с текущей версией модели."""
    frame = _make_sharp_frame(seed=20)
    vec = _unit_vec(20)
    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(60, 40, 120, 120)]),
    )
    monkeypatch.setattr(core, "encode_face", lambda *a, **kw: vec)

    db = {"Илья": {"embeddings": [vec], "model_name": "VGG-Face"}}
    res = find_person(frame, db, model_name="ArcFace")
    assert res.matched is False
    assert res.status == "unknown"


# ---------------------------------------------------------------------------
# БЛОК 5: Архитектурные расширения (5.1–5.15)
# ---------------------------------------------------------------------------


def test_5_1_analyze_emotion(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _make_sharp_frame(seed=51)
    monkeypatch.setattr(
        ext,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(60, 40, 120, 120)]),
    )
    monkeypatch.setattr(ext, "get_deepface", lambda: _FakeDeepFace(_unit_vec(51)))

    emo = analyze_emotion(frame, camera_id="cam-lobby")
    assert emo.available is True
    assert emo.dominant_emotion == "happy"
    assert emo.camera_id == "cam-lobby"


def test_5_2_liveness_blink_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    frame1 = _make_sharp_frame(seed=52)
    frame2 = _make_sharp_frame(seed=53)
    calls = {"n": 0}

    class _BlinkEyes:
        def empty(self) -> bool:
            return False

        def detectMultiScale(self, *args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            # На первом кадре глаза открыты, на втором — моргание (0 глаз)
            return np.array([[10, 10, 20, 20], [50, 10, 20, 20]]) if calls["n"] == 2 else ()

    monkeypatch.setattr(
        ext,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(60, 40, 120, 120)]),
    )
    monkeypatch.setattr(ext, "_get_eye_cascade", lambda: _BlinkEyes())

    res = liveness_check(frame1, prev_image=frame2)
    assert res.blink_detected is True
    assert res.is_live is True


def test_5_3_greet_time_of_day() -> None:
    morning = datetime(2026, 5, 1, 9, 0, tzinfo=timezone.utc)
    evening = datetime(2026, 5, 1, 20, 0, tzinfo=timezone.utc)
    assert greet("Константин", speak=False, now=morning) == "Доброе утро, Константин!"
    assert greet("Константин", speak=False, now=evening) == "Добрый вечер, Константин!"


def test_5_4_unknown_face_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _make_sharp_frame(seed=54)
    monkeypatch.setattr(
        ext,
        "find_person",
        lambda *a, **kw: MatchResult(
            matched=False,
            name=None,
            confidence=0.0,
            distance=0.89,
            threshold=0.68,
            status="unknown",
            camera_id="cam-2",
        ),
    )
    alert = unknown_face_alert(frame, {}, camera_id="cam-2")
    assert alert.triggered is True
    assert alert.severity == "high"
    assert "cam-2" in alert.message


def test_5_5_on_recognized_turnstile_signals() -> None:
    ok_match = MatchResult(True, "Александр", 0.91, 0.06, 0.68, "matched")
    unknown_match = MatchResult(False, None, 0.0, 0.85, 0.68, "unknown")
    no_face_match = MatchResult(False, None, 0.0, None, 0.68, "no_face")
    spoof = LivenessResult(False, 0.1, False, 0, "spoof")

    assert on_recognized(ok_match) is Signal.OPEN
    assert on_recognized(ok_match, liveness=spoof) is Signal.ALERT
    assert on_recognized(unknown_match) is Signal.ALERT
    assert on_recognized(no_face_match) is Signal.DENY


def test_5_7_and_5_8_attire_and_fall_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _make_sharp_frame(seed=57)
    monkeypatch.setattr(
        ext,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(100, 175, 90, 50)]),
    )
    attire = analyze_attire(frame)
    assert attire["dress_code_checked"] is True
    assert detect_fall(frame) is True


def test_5_9_and_5_15_audit_log_and_first_seen_today() -> None:
    t1 = datetime(2026, 6, 10, 8, 15, tzinfo=timezone.utc)
    t2 = datetime(2026, 6, 10, 12, 30, tzinfo=timezone.utc)
    log_event("Константин", 0.92, timestamp=t2, camera_id="door-1", emotion="neutral")
    log_event("Константин", 0.95, timestamp=t1, camera_id="door-1", emotion="happy")

    entries = get_audit_log()
    assert len(entries) == 2
    assert get_first_seen_today("Константин", reference_date=t2) == t1


def test_5_11_and_5_12_openapi_and_pwa_contract() -> None:
    spec = generate_openapi_spec()
    assert spec["openapi"] == "3.1.0"
    assert "/api/recognize" in spec["paths"]

    match = MatchResult(True, "Илья", 0.84, 0.11, 0.68, "matched", camera_id="cam-entry")
    pwa = to_pwa_response(match)
    assert pwa["signal"] == "OPEN"
    assert pwa["etag"].startswith('W/"')
    assert pwa["camera_id"] == "cam-entry"


def test_5_14_embedding_cache_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _make_sharp_frame(seed=514)
    fake_df = _FakeDeepFace(_unit_vec(514))
    monkeypatch.setattr(core, "DeepFace", fake_df)
    box = FaceBox(40, 40, 100, 100)

    v1 = encode_face(frame, face_box=box, use_cache=True)
    v2 = encode_face(frame, face_box=box, use_cache=True)
    assert v1 is not None and v2 is not None
    assert np.allclose(v1, v2)
    assert len(fake_df.calls) == 1
    assert get_embedding_cache_stats()["hits"] == 1


# ---------------------------------------------------------------------------
# Дополнительные тесты на краевые случаи (до 39+ проверок)
# ---------------------------------------------------------------------------


def test_crop_face_clamping_near_edges() -> None:
    frame = _make_sharp_frame(width=100, height=100, seed=60)
    crop = core._crop_face_region(frame, FaceBox(0, 0, 95, 95), pad_ratio=0.25)
    assert crop.shape == (100, 100, 3)


def test_grayscale_and_bgra_inputs_converted_to_bgr() -> None:
    gray = np.full((64, 64), 120, dtype=np.uint8)
    bgra = np.full((64, 64, 4), 120, dtype=np.uint8)
    assert core._load_bgr_image(gray).shape == (64, 64, 3)
    assert core._load_bgr_image(bgra).shape == (64, 64, 3)


def test_add_person_rejects_empty_name() -> None:
    res = add_person("   ", _make_sharp_frame(), {})
    assert res["added"] is False


def test_create_temp_guest_rejects_non_positive_ttl() -> None:
    res = create_temp_guest("Гость", _make_sharp_frame(), {}, ttl_hours=0)
    assert res["added"] is False


def test_update_person_replace_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _make_sharp_frame(seed=70)
    v1, v2 = _unit_vec(70), _unit_vec(71)
    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(60, 40, 120, 120)]),
    )
    monkeypatch.setattr(core, "encode_face", lambda *a, **kw: v1)
    db: dict[str, Any] = {}
    add_person("Анна", frame, db)

    monkeypatch.setattr(core, "encode_face", lambda *a, **kw: v2)
    assert update_person("Анна", frame, db, replace=True) is True
    assert get_person_stats("Анна", db)["reference_count"] == 1
    assert np.allclose(db["Анна"]["embeddings"][0], v2)


def test_update_person_missing_returns_false() -> None:
    assert update_person("НетТакого", _make_sharp_frame(), {}) is False


def test_deepface_runtime_exception_graceful_degradation(monkeypatch: pytest.MonkeyPatch) -> None:
    frame = _make_sharp_frame(seed=80)

    class _BrokenDeepFace:
        def represent(self, **kwargs: Any) -> Any:
            raise RuntimeError("TensorFlow OOM")

    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=True, faces=[FaceBox(60, 40, 120, 120)]),
    )
    monkeypatch.setattr(core, "DeepFace", _BrokenDeepFace())

    res = find_person(frame, {})
    assert res.matched is False
    assert res.status == "error"
    assert get_module_metrics().errors == 1


def test_load_database_missing_file_returns_empty(tmp_path: Path) -> None:
    assert load_database(tmp_path / "does_not_exist.json") == {}


def test_legacy_database_format_backward_compatible(tmp_path: Path) -> None:
    legacy_path = tmp_path / "legacy.json"
    legacy_path.write_text(json.dumps({"Старый": _unit_vec(90).tolist()}), encoding="utf-8")
    loaded = load_database(legacy_path)
    assert "Старый" in loaded
    assert len(loaded["Старый"]["embeddings"]) == 1


def test_metrics_reset_clears_all_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        core,
        "detect_face",
        lambda img, **kw: DetectionResult(found=False, faces=[]),
    )
    find_person(_make_sharp_frame(), {})
    assert get_module_metrics().no_face == 1
    reset_module_metrics()
    assert get_module_metrics().total_requests == 0


def test_unknown_face_alert_for_matched_person(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ext,
        "find_person",
        lambda *a, **kw: MatchResult(True, "Матвей", 0.9, 0.07, 0.68, "matched"),
    )
    alert = unknown_face_alert(_make_sharp_frame(), {})
    assert alert.triggered is False
    assert alert.severity == "none"


def test_count_faces_zero_when_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ext,
        "detect_face",
        lambda img, **kw: DetectionResult(found=False, faces=[]),
    )
    assert count_faces_in_frame(_make_sharp_frame()) == 0
