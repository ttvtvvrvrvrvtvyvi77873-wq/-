"""
Векторное описание и сравнение лиц (`modules/recognition/matcher.py`).
Строит устойчивый к освещению 200-мерный дескриптор (CLAHE + HOG-lite + контраст + Lab)
и набор из 4 эталонных ракурсов при регистрации человека.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import detector as _det

DESCRIPTOR_VERSION = 2


def _l2_norm(vec: Any) -> Any:
    np = _det.np
    norm = float(np.linalg.norm(vec))
    if norm < 1e-6:
        return np.zeros_like(vec, dtype=np.float32)
    return (vec / norm).astype(np.float32)


def compute_face_descriptor(bgr_crop: Any) -> Optional[List[float]]:
    """200-мерный дескриптор лица (64d яркость + 96d HOG + 16d контраст + 24d Lab)."""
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
    """Строит 4 эталонных вектора (оригинал, зеркало, зум, сдвиг) для стабильного узнавания."""
    if not _det.CV2_OK or not _det.NP_OK or bgr_crop is None or bgr_crop.size == 0:
        return []
    cv2 = _det.cv2
    out: List[List[float]] = []
    h, w = bgr_crop.shape[:2]
    variants = [bgr_crop, cv2.flip(bgr_crop, 1)]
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
