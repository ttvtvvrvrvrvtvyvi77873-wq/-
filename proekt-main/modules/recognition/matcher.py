"""
Векторное описание и сравнение лиц (`modules/recognition/matcher.py`).

Актуальный движок — ONNX ArcFace (insightface + onnxruntime):
- Если установлены `insightface` + `onnxruntime`, эмбеддинги строятся моделью
  ArcFace (512d, точность ~99%, RAM ~800 МБ вместо ~5 ГБ у DeepFace/TensorFlow).
- DeepFace / TensorFlow остаются в закреплённом runtime для совместимости и legacy-функций; основной путь эмбеддингов не зависит от них.
- Fallback без ONNX: лёгкий 200-мерный дескриптор (CLAHE + HOG-lite + контраст + Lab),
  чтобы система сохраняла совместимость при недоступности ONNX.

DESCRIPTOR_VERSION автоматически зависит от активного движка:
  3 = ONNX ArcFace (512d), 2 = классический 200d. Старые эталоны пересчитываются при старте.
"""

from __future__ import annotations

import logging
import math
import os
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import detector as _det

logger = logging.getLogger("matcher")

# ---------------------------------------------------------------------------
# ONNX ArcFace engine (insightface + onnxruntime)
# ---------------------------------------------------------------------------

ONNX_ENGINE_READY = False
_ONNX_LOCK = threading.Lock()
_ONNX_INFERENCE_LOCK = threading.Lock()
_ONNX_MODEL: Any = None
_ONNX_PROBE_DONE = False

# Ограничение потоков onnxruntime/OMP до 2 ядер — стабильный CPU даже на слабых ПК.
os.environ.setdefault("OMP_NUM_THREADS", "2")
os.environ.setdefault("ONNXRUNTIME_NODE_INTER_OP_THREADS", "1")
os.environ.setdefault("KMP_BLOCKTIME", "0")


def _try_init_onnx_engine() -> Any:
    """Ленивая инициализация insightface FaceAnalysis (buffalo_l, ONNX Runtime CPU)."""
    global ONNX_ENGINE_READY, _ONNX_MODEL, _ONNX_PROBE_DONE
    if _ONNX_PROBE_DONE:
        return _ONNX_MODEL
    with _ONNX_LOCK:
        if _ONNX_PROBE_DONE:
            return _ONNX_MODEL
        _ONNX_PROBE_DONE = True
        try:
            from insightface.app import FaceAnalysis  # type: ignore
            import onnxruntime as ort  # type: ignore  # noqa: F401

            app = FaceAnalysis(
                name="buffalo_l",
                allowed_modules=["detection", "recognition"],
                providers=["CPUExecutionProvider"],
            )
            app.prepare(ctx_id=-1, det_size=(320, 320))
            _ONNX_MODEL = app
            ONNX_ENGINE_READY = True
            logger.info("ONNX ArcFace (insightface/buffalo_l, onnxruntime CPU) активен.")
        except Exception as exc:  # insightface/onnxruntime не установлены или модель недоступна
            _ONNX_MODEL = None
            ONNX_ENGINE_READY = False
            logger.info("ONNX-движок недоступен (%s), используется лёгкий 200d-дескриптор.", exc)
    return _ONNX_MODEL


def onnx_engine_status() -> Dict[str, Any]:
    _try_init_onnx_engine()
    return {"ready": ONNX_ENGINE_READY, "engine": "arcface-onnx" if ONNX_ENGINE_READY else "hog-lite-200d"}


DESCRIPTOR_VERSION_CLASSIC = 2
DESCRIPTOR_VERSION_ONNX = 3


def _active_descriptor_version() -> int:
    return DESCRIPTOR_VERSION_ONNX if ONNX_ENGINE_READY else DESCRIPTOR_VERSION_CLASSIC


# Совместимость: статическая константа для старых импортов (обновляется после probe).
DESCRIPTOR_VERSION = DESCRIPTOR_VERSION_CLASSIC


def refresh_descriptor_version() -> int:
    """Пересчитывает DESCRIPTOR_VERSION по факту доступности ONNX-движка."""
    global DESCRIPTOR_VERSION
    _try_init_onnx_engine()
    DESCRIPTOR_VERSION = _active_descriptor_version()
    return DESCRIPTOR_VERSION


# При импорте один раз пробуем поднять ONNX (быстро падает без пакетов).
refresh_descriptor_version()


def _l2_norm(vec: Any) -> Any:
    np = _det.np
    norm = float(np.linalg.norm(vec))
    if norm < 1e-6:
        return np.zeros_like(vec, dtype=np.float32)
    return (vec / norm).astype(np.float32)


def compute_face_descriptor_onnx(bgr_crop: Any) -> Optional[List[float]]:
    """512d эмбеддинг ArcFace через insightface (потокобезопасный singleton)."""
    model = _try_init_onnx_engine()
    if model is None or not _det.CV2_OK or bgr_crop is None or getattr(bgr_crop, "size", 0) == 0:
        return None
    try:
        with _ONNX_INFERENCE_LOCK:
            rec = getattr(model, "models", {}).get("recognition") if hasattr(model, "models") else None
            emb = None
            if rec is not None:
                try:
                    from insightface.utils import face_align  # type: ignore

                    dets = model.det_model.detect(bgr_crop) if getattr(model, "det_model", None) is not None else None
                    if dets is not None and len(dets) > 0:
                        det = max(dets, key=lambda d: (d[2] - d[0]) * (d[3] - d[1]))
                        aligned = face_align.norm_crop(bgr_crop, landmark=det.landmark.astype("float32"), image_size=112)
                        emb = rec.get_feat(aligned)
                except Exception:
                    emb = None
            if emb is None:
                faces = model.get(bgr_crop)
                if not faces:
                    return None
                best = max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))
                emb = best.normed_embedding
            vec = [round(float(x), 6) for x in list(emb)]
            return vec if vec else None
    except Exception:
        return None


def compute_face_descriptor(bgr_crop: Any) -> Optional[List[float]]:
    """Эмбеддинг лица: ONNX ArcFace (512d) если доступен, иначе лёгкий 200d (CLAHE+HOG+Lab)."""
    if ONNX_ENGINE_READY:
        onnx_vec = compute_face_descriptor_onnx(bgr_crop)
        if onnx_vec is not None:
            return onnx_vec
    if not _det.CV2_OK or not _det.NP_OK or bgr_crop is None or bgr_crop.size == 0:
        return None
    cv2 = _det.cv2
    np = _det.np
    h, w = bgr_crop.shape[:2]
    if h < 20 or w < 20:
        return None

    mx = int(w * 0.12)
    my = int(h * 0.08)
    inner = bgr_crop[my : max(my + 16, h - my), mx : max(mx + 16, w - mx)]
    if inner.size == 0:
        inner = bgr_crop

    face_64 = cv2.resize(inner, (64, 64), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(face_64, cv2.COLOR_BGR2GRAY)

    clahe = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(4, 4))
    norm_gray = clahe.apply(gray)
    blur = cv2.GaussianBlur(norm_gray, (3, 3), 0)

    grid8 = cv2.resize(blur, (8, 8), interpolation=cv2.INTER_AREA).astype(np.float32).flatten()
    grid8 = grid8 - float(np.mean(grid8))
    f_app = _l2_norm(grid8) * 0.35

    gx = cv2.Sobel(blur, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(blur, cv2.CV_32F, 0, 1, ksize=3)
    mag = np.sqrt(gx * gx + gy * gy)
    ang = (np.arctan2(gy, gx) + math.pi) % math.pi
    bins = np.clip((ang / math.pi * 6.0).astype(np.int32), 0, 5)

    hog_list: List[float] = []
    contrast_list: List[float] = []
    cell = 16
    for cy in range(4):
        for cx in range(4):
            m_cell = mag[cy * cell : (cy + 1) * cell, cx * cell : (cx + 1) * cell]
            b_cell = bins[cy * cell : (cy + 1) * cell, cx * cell : (cx + 1) * cell]
            g_cell = norm_gray[cy * cell : (cy + 1) * cell, cx * cell : (cx + 1) * cell]
            hist = np.zeros(6, dtype=np.float32)
            for k in range(6):
                hist[k] = float(np.sum(m_cell[b_cell == k]))
            hist = _l2_norm(hist)
            hog_list.extend(hist.tolist())
            contrast_list.append(float(np.std(g_cell)))

    f_hog = _l2_norm(np.array(hog_list, dtype=np.float32)) * 0.50
    f_con = _l2_norm(np.array(contrast_list, dtype=np.float32)) * 0.10

    lab = cv2.cvtColor(face_64, cv2.COLOR_BGR2LAB)
    ha = cv2.calcHist([lab], [1], None, [12], [96, 176]).flatten().astype(np.float32)
    hb = cv2.calcHist([lab], [2], None, [12], [96, 176]).flatten().astype(np.float32)
    f_col = _l2_norm(np.concatenate([ha, hb])) * 0.25

    full = _l2_norm(np.concatenate([f_app, f_hog, f_con, f_col]))
    if float(np.linalg.norm(full)) < 1e-6:
        return None
    return [round(float(x), 5) for x in full.tolist()]


def compute_enrollment_descriptors(bgr_crop: Any) -> List[List[float]]:
    """Строит эталонные векторы (оригинал, зеркало, +зум/сдвиг для классики) для узнавания.

    Для ONNX ArcFace хватает 2 ракурсов (модель сама делает alignment 112x112),
    классический 200d-движок использует 4 геометрических варианта.
    """
    if not _det.CV2_OK or not _det.NP_OK or bgr_crop is None or bgr_crop.size == 0:
        return []
    cv2 = _det.cv2
    out: List[List[float]] = []
    h, w = bgr_crop.shape[:2]
    variants = [bgr_crop, cv2.flip(bgr_crop, 1)]
    if ONNX_ENGINE_READY:
        for v in variants:
            d = compute_face_descriptor(v)
            if d is not None:
                out.append(d)
        return out
    if h >= 40 and w >= 40:
        dx = max(2, int(w * 0.06))
        dy = max(2, int(h * 0.06))
        variants.append(bgr_crop[dy : h - dy, dx : w - dx])
        variants.append(bgr_crop[0 : h - dy, dx : w])
    for v in variants:
        d = compute_face_descriptor(v)
        if d is not None:
            out.append(d)
    return out


def cosine_sim(a: Sequence[float], b: Sequence[float]) -> float:
    """Косинусное сходство двух нормализованных векторов в диапазоне [0, 1]."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na < 1e-9 or nb < 1e-9:
        return 0.0
    return max(0.0, min(1.0, dot / (na * nb)))


def match_against_people(
    people: Sequence[Dict[str, Any]],
    desc: List[float],
    desc_flip: Optional[List[float]],
    threshold_pct: int,
) -> Tuple[Optional[Dict[str, Any]], int]:
    """Сравнивает вектор лица со всеми активными людьми и возвращает лучшего кандидата."""
    threshold = max(0.45, min(0.96, threshold_pct / 100.0))
    best_person = None
    best_score = 0.0
    for p in people:
        if not p.get("active", True):
            continue
        refs: List[List[float]] = []
        if isinstance(p.get("descriptors"), list) and p["descriptors"]:
            refs = p["descriptors"]
        elif isinstance(p.get("descriptor"), list) and p["descriptor"]:
            refs = [p["descriptor"]]
        if not refs:
            continue
        for ref in refs:
            s1 = cosine_sim(desc, ref)
            if s1 > best_score:
                best_score = s1
                best_person = p
            if desc_flip is not None:
                s2 = cosine_sim(desc_flip, ref)
                if s2 > best_score:
                    best_score = s2
                    best_person = p
    pct = int(round(best_score * 100))
    if best_person is not None and best_score >= threshold:
        return best_person, pct
    return None, pct
